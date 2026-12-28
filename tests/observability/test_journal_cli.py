"""Tests for `narwhal journal summary` and `narwhal journal tail`."""

from __future__ import annotations

import json
from pathlib import Path

from narwhal import command
from narwhal.observability import journal_cli


def _write_lines(path: Path, rows: list[object]) -> None:
    lines = [row if isinstance(row, str) else json.dumps(row) for row in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _sample_journal(directory: Path) -> Path:
    rotated = directory / "journal.jsonl.1"
    active = directory / "journal.jsonl"
    _write_lines(
        rotated,
        [
            {"meta": {"schema": "narwhal.journal", "schema_version": 1}},
            {"event": "role_change", "iid": "e2", "to": "prefill"},
            {
                "rid": "req-0001",
                "terminal": "completed",
                "input_len": 100,
                "output_len": 40,
                "ttft_s": 0.4,
                "tpot_s": 0.02,
                "duration_s": 1.2,
                "attempts": 1,
                "attempt_failures": [],
                "prefill_iid": "e1",
                "prefill_role": "prefill",
                "decode_iid": "e2",
                "single_leg": False,
                "cached_tokens": {"e1": 50},
                "cache_placement": {"placed_cached_tokens": 50},
            },
        ],
    )
    _write_lines(
        active,
        [
            {"meta": {"schema": "narwhal.journal", "schema_version": 1}},
            {
                "rid": "req-0002",
                "terminal": "completed",
                "input_len": 100,
                "output_len": 20,
                "ttft_s": 2.5,
                "tpot_s": 0.04,
                "duration_s": 3.3,
                "attempts": 2,
                "attempt_failures": [{"phase": "decode", "reason": "timeout"}],
                "prefill_iid": "e2",
                "prefill_role": "decode",
                "decode_iid": "e3",
                "single_leg": False,
                "cached_tokens": {},
                "cache_placement": {"placed_cached_tokens": 0},
            },
            {
                "rid": "req-0003",
                "terminal": "failed",
                "input_len": 50,
                "output_len": None,
                "ttft_s": None,
                "tpot_s": None,
                "duration_s": 0.5,
                "attempts": 1,
                "attempt_failures": [{"phase": "prefill", "reason": "engine_error"}],
                "prefill_iid": "e1",
                "prefill_role": "prefill",
                "decode_iid": None,
                "single_leg": False,
                "cached_tokens": {},
            },
            {
                "rid": "req-0004",
                "terminal": "completed",
                "input_len": 40,
                "output_len": 2,
                "ttft_s": 0.2,
                "tpot_s": 0.01,
                "duration_s": 0.25,
                "attempts": 1,
                "attempt_failures": [],
                "prefill_iid": "e2",
                "prefill_role": "decode",
                "decode_iid": "e2",
                "single_leg": True,
                "cached_tokens": {},
            },
            "{truncated-json",
        ],
    )
    return active


def test_journal_summary_reads_rotated_files_and_warns_on_malformed(tmp_path: Path, capsys):
    journal = _sample_journal(tmp_path)

    code = command.main(["journal", "summary", "--journal", str(journal), "--format", "json"])
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    data = payload["data"]

    assert code == 0
    assert "skipped 1 malformed line" in captured.err
    assert data["requests"] == 4
    assert data["events"] == 1
    assert data["malformed_lines"] == 1
    assert data["outcomes"] == {"completed": 3, "failed": 1}
    assert data["slo"]["met"] == 2
    assert data["prefix_cache"]["hit_requests"] == 1
    assert data["lending"]["requests"] == 1
    assert data["single_leg"] == 1
    assert data["retries"]["requests"] == 2
    assert data["retries"]["causes"] == {"decode:timeout": 1, "prefill:engine_error": 1}
    assert data["handoffs"] == {"e1 -> e2": 1, "e2 -> e3": 1}
    assert data["what_if_command"] == f"narwhal what-if --trace {journal.resolve()} --engines 3"


def test_journal_summary_strict_fails_on_malformed_lines(tmp_path: Path, capsys):
    journal = _sample_journal(tmp_path)

    code = command.main(["journal", "summary", "--journal", str(journal), "--strict"])
    captured = capsys.readouterr()

    assert code == 1
    assert "skipped 1 malformed line" in captured.err
    assert "narwhal journal summary" in captured.out


def test_journal_summary_resolves_run_directory_and_text_output(tmp_path: Path, capsys):
    journal = _sample_journal(tmp_path)
    journal.write_text(
        "\n".join(line for line in journal.read_text().splitlines() if line != "{truncated-json")
        + "\n",
        encoding="utf-8",
    )

    code = command.main(["journal", "summary", "--run", str(tmp_path)])
    out = capsys.readouterr().out

    assert code == 0
    assert "Requests: 4" in out
    assert "Decode lending: 1" in out
    assert "narwhal what-if --trace" in out


def test_journal_tail_filters_rows(tmp_path: Path, capsys):
    journal = _sample_journal(tmp_path)

    assert (
        command.main(
            [
                "journal",
                "tail",
                "--journal",
                str(journal),
                "--slow-ms",
                "2000",
                "--format",
                "json",
            ]
        )
        == 0
    )
    slow_rows = json.loads(capsys.readouterr().out)["data"]["rows"]
    assert [r["rid"] for r in slow_rows] == ["req-0002"]

    assert (
        command.main(["journal", "tail", "--journal", str(journal), "--failed", "--format", "json"])
        == 0
    )
    failed_rows = json.loads(capsys.readouterr().out)["data"]["rows"]
    assert [r["rid"] for r in failed_rows] == ["req-0003"]

    assert (
        command.main(
            ["journal", "tail", "--journal", str(journal), "--retries", "--format", "json"]
        )
        == 0
    )
    retry_rows = json.loads(capsys.readouterr().out)["data"]["rows"]
    assert [r["rid"] for r in retry_rows] == ["req-0002", "req-0003"]

    assert (
        command.main(
            ["journal", "tail", "--journal", str(journal), "--lending", "--format", "json"]
        )
        == 0
    )
    lending_rows = json.loads(capsys.readouterr().out)["data"]["rows"]
    assert [r["rid"] for r in lending_rows] == ["req-0002"]


def test_journal_tail_rejects_follow_with_json(tmp_path: Path, capsys):
    journal = _sample_journal(tmp_path)

    code = command.main(
        ["journal", "tail", "--journal", str(journal), "--follow", "--format", "json"]
    )
    captured = capsys.readouterr()

    assert code == 2
    assert "--follow" in captured.out


def test_journal_tail_follow_handles_append_and_rotation(tmp_path: Path):
    journal = tmp_path / "journal.jsonl"
    _write_lines(
        journal,
        [
            {"rid": "r1", "terminal": "completed", "ttft_s": 0.1, "duration_s": 0.2},
        ],
    )
    seen: list[str] = []
    step = 0

    def fake_sleep(seconds: float) -> None:
        nonlocal step
        step += 1
        if step == 1:
            with journal.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {"rid": "r2", "terminal": "completed", "ttft_s": 0.1, "duration_s": 0.2}
                    )
                    + "\n"
                )
        elif step == 2:
            journal.replace(tmp_path / "journal.jsonl.1")
            _write_lines(
                journal,
                [{"rid": "r3", "terminal": "failed", "ttft_s": None, "duration_s": 0.5}],
            )

    rows, malformed = journal_cli.tail_journal(
        journal,
        limit=10,
        follow=True,
        sleep=fake_sleep,
        max_polls=2,
        on_row=lambda row: seen.append(row["rid"]),
    )

    assert malformed == 0
    assert seen == ["r1", "r2", "r3"]
    assert [row["rid"] for row in rows] == ["r1", "r2", "r3"]


def test_journal_tail_follow_waits_for_complete_newline(tmp_path: Path):
    journal = tmp_path / "journal.jsonl"
    journal.write_text("", encoding="utf-8")
    seen: list[str] = []
    step = 0
    partial = json.dumps({"rid": "half-1", "terminal": "completed", "ttft_s": 0.1})

    def fake_sleep(seconds: float) -> None:
        nonlocal step
        step += 1
        if step == 1:
            with journal.open("a", encoding="utf-8") as fh:
                fh.write(partial[:20])
        elif step == 2:
            with journal.open("a", encoding="utf-8") as fh:
                fh.write(partial[20:] + "\n")

    rows, malformed = journal_cli.tail_journal(
        journal,
        limit=10,
        follow=True,
        sleep=fake_sleep,
        max_polls=2,
        on_row=lambda row: seen.append(row["rid"]),
    )

    assert malformed == 0
    assert seen == ["half-1"]
    assert [row["rid"] for row in rows] == ["half-1"]


def test_journal_summary_text_redacts_failure_reason_credentials(tmp_path: Path):
    import io

    journal = tmp_path / "journal.jsonl"
    _write_lines(
        journal,
        [
            {
                "rid": "r1",
                "terminal": "failed",
                "ttft_s": None,
                "duration_s": 0.2,
                "attempts": 1,
                "attempt_failures": [
                    {"reason": "upstream https://user:secretpass@host/api?token=xyz"}
                ],
            }
        ],
    )
    summary = journal_cli.summarize(journal)
    buf = io.StringIO()
    journal_cli.render_summary(summary, file=buf)
    rendered = buf.getvalue()
    assert "secretpass" not in rendered
    assert "token=xyz" not in rendered
    assert "[REDACTED]" in rendered
