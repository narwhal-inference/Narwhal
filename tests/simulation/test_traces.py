"""Tests for streaming trace readers, session prefix chaining, shapes, and domain checks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from narwhal.simulation.traces import (
    check_request_domain,
    filter_in_domain,
    generate_shape,
    parse_shape,
    parse_window,
    read_trace,
    request_domain_violation,
)


def test_read_journal_sorts_completion_ordered_rows_and_recovers_refused_wanted_len(tmp_path: Path):
    journal = tmp_path / "journal.jsonl"
    rows = [
        {"meta": {"schema": "narwhal.journal", "schema_version": 1}},
        {
            "schema": "narwhal.journal",
            "schema_version": 1,
            "event": "controller_decision",
            "at": 100.5,
            "prefill": 2,
            "decode": 2,
        },
        {
            "schema": "narwhal.journal",
            "schema_version": 1,
            "rid": "r-refused",
            "client_rid": "c-2",
            "arrived": 102.0,
            "input_len": 4096,
            "wanted_len": 512,
            "output_len": None,
            "status": 429,
            "terminal": "refused",
        },
        {
            "schema": "narwhal.journal",
            "schema_version": 1,
            "rid": "r-slow",
            "client_rid": "c-1",
            "arrived": 100.0,
            "input_len": 1024,
            "wanted_len": 2048,
            "output_len": 1500,
            "status": 200,
            "terminal": "completed",
        },
    ]
    journal.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    arrivals = list(read_trace(journal, "journal"))

    assert [(a.request_id, a.at_s, a.input_tokens, a.output_tokens) for a in arrivals] == [
        ("c-1", 0.0, 1024, 1500),
        ("c-2", 2.0, 4096, 512),
    ]


def test_read_block_trace_preserves_hash_ids_and_applies_window_and_rate_scale(tmp_path: Path):
    trace = tmp_path / "block.jsonl"
    rows = [
        {"timestamp": 1000, "input_length": 256, "output_length": 64, "hash_ids": [1, 2, 3, 4]},
        {"timestamp": 3000, "input_length": 512, "output_length": 128, "hash_ids": [1, 2, 5, 6]},
        {"timestamp": 7000, "input_length": 384, "output_length": 96, "hash_ids": [7, 8]},
        {"timestamp": 11000, "input_length": 128, "output_length": 32, "hash_ids": [9]},
    ]
    trace.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    arrivals = list(read_trace(trace, "block-trace", window=(2.0, 8.0), rate_scale=2.0))

    assert len(arrivals) == 2
    assert arrivals[0].at_s == pytest.approx(0.0)
    assert arrivals[0].hash_ids == (1, 2, 5, 6)
    assert arrivals[1].at_s == pytest.approx(2.0)
    assert arrivals[1].hash_ids == (7, 8)


def test_read_usage_jsonl_chains_synthetic_prefix_hashes_across_session_turns(tmp_path: Path):
    usage = tmp_path / "usage.jsonl"
    rows = [
        {
            "timestamp": 10.0,
            "session_id": "s-alpha",
            "prompt_tokens": 256,
            "completion_tokens": 64,
            "prompt_tokens_details": {"cached_tokens": 0},
        },
        {
            "timestamp": 12.0,
            "conversation_id": "s-beta",
            "usage": {
                "prompt_tokens": 256,
                "completion_tokens": 64,
                "prompt_tokens_details": {"cached_tokens": 0},
            },
        },
        {
            "timestamp": 15.0,
            "session_id": "s-alpha",
            "prompt_tokens": 384,
            "completion_tokens": 96,
            "prompt_tokens_details": {"cached_tokens": 256},
        },
        {
            "timestamp": 18.0,
            "conversation_id": "s-beta",
            "prompt_tokens": 320,
            "completion_tokens": 48,
            "prompt_tokens_details": {"cached_tokens": 128},
        },
    ]
    usage.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    t0, t1, t2, t3 = list(read_trace(usage, "usage-jsonl", block_size=64))

    assert len(t0.hash_ids) == 4
    assert len(t2.hash_ids) == 6
    assert t2.hash_ids[:4] == t0.hash_ids
    assert len(set(t2.hash_ids[4:]) & set(t0.hash_ids)) == 0
    assert set(t0.hash_ids).isdisjoint(t1.hash_ids)
    assert t3.hash_ids[:2] == t1.hash_ids[:2]
    assert t3.hash_ids[2:] != t1.hash_ids[2:]


@pytest.mark.parametrize(
    ("fmt", "content", "expected"),
    [
        (
            "azure-csv",
            "TIMESTAMP,ContextTokens,GeneratedTokens\n"
            "2026-05-01T12:00:00Z,512,128\n"
            "2026-05-01T12:00:02.500000Z,1024,256\n",
            [(0.0, 512, 128), (2.5, 1024, 256)],
        ),
        (
            "burst-csv",
            "Timestamp,Request tokens,Response tokens\n10.0,300,60\n13.5,600,120\n",
            [(0.0, 300, 60), (3.5, 600, 120)],
        ),
    ],
)
def test_read_csv_traces_parses_azure_and_burst_formats(tmp_path: Path, fmt, content, expected):
    path = tmp_path / f"{fmt}.csv"
    path.write_text(content, encoding="utf-8")

    arrivals = list(read_trace(path, fmt))

    assert [(a.at_s, a.input_tokens, a.output_tokens) for a in arrivals] == expected


def test_read_journal_accepts_prefix_hashes_alias(tmp_path: Path) -> None:
    journal = tmp_path / "journal-prefix.jsonl"
    journal.write_text(
        json.dumps(
            {
                "arrived": 5.0,
                "rid": "r1",
                "input_len": 256,
                "output_len": 32,
                "prefix_hashes": [11, 22, 33, 44],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    [item] = list(read_trace(journal, "journal"))
    assert item.hash_ids == (11, 22, 33, 44)


def test_generate_shape_supports_multiphase_specs_dsl_strings_and_session_prefixes():
    shape = parse_shape(
        "warmup=1024/256@4:5:uniform -> agent=2048/128@6:5:poisson:prefix=1024:sessions=2",
        seed=7,
    )
    assert [p.name for p in shape.phases] == ["warmup", "agent"]

    arrivals = list(generate_shape(shape, block_size=64))
    warmup = [a for a in arrivals if a.phase == "warmup"]
    agent = [a for a in arrivals if a.phase == "agent"]

    assert len(warmup) == 20
    assert agent
    by_session: dict[str, list[tuple[int, ...]]] = {}
    for item in agent:
        assert item.session_id is not None
        by_session.setdefault(item.session_id, []).append(item.hash_ids)
    for hashes in by_session.values():
        if len(hashes) >= 2:
            assert hashes[0][:16] == hashes[1][:16]
            assert hashes[0][16:] != hashes[1][16:]


def test_parse_window_and_domain_validation_flag_out_of_domain_without_extrapolating(
    make_sim_profile,
):
    assert parse_window("30s") == (0.0, 30.0)
    assert parse_window("10:45") == (10.0, 45.0)

    profile = make_sim_profile(
        prefill_max_tokens=2048,
        decode_max_kv_tokens=4096,
        kv_capacity_tokens=6144,
    )
    assert check_request_domain(profile, 1024, 512).in_domain is True
    assert request_domain_violation(profile, 3000, 100) == "prefill_max_tokens"
    assert request_domain_violation(profile, 2000, 2500) == "decode_max_kv_tokens"

    tighter_kv = make_sim_profile(
        prefill_max_tokens=8192,
        decode_max_kv_tokens=4096,
        kv_capacity_tokens=4096,
    )
    assert request_domain_violation(tighter_kv, 3000, 2000) == "kv_capacity_tokens"

    sample = list(
        generate_shape(
            [
                {
                    "name": "mix",
                    "duration_s": 2.0,
                    "rate_rps": 2.0,
                    "input_tokens": 4096,
                    "output_tokens": 128,
                    "arrival": "uniform",
                }
            ]
        )
    )
    tagged = list(filter_in_domain(sample, profile))
    assert all(reason == "prefill_max_tokens" for _, reason in tagged)


def test_parse_shape_presets_json_file_mappings_and_kv_dsl(tmp_path: Path):
    from narwhal.simulation.traces import PhaseSpec, WorkloadShape

    preset = parse_shape("phase_shift", seed=11)
    assert len(preset.phases) == 3
    assert parse_shape(preset) is preset

    shape_file = tmp_path / "shape.json"
    shape_file.write_text(
        json.dumps(
            {
                "seed": 9,
                "phases": [
                    {"name": "p0", "duration_s": 2.0, "rps": 2.0, "in": 256, "out": 32},
                ],
            }
        ),
        encoding="utf-8",
    )
    from_path = parse_shape(shape_file)
    from_str_path = parse_shape(str(shape_file))
    assert from_path == from_str_path
    assert from_path.seed == 9

    from_json_str = parse_shape(
        '{"name": "solo", "duration_s": 2.0, "rate_rps": 1.0, "in": 128, "out": 16}'
    )
    assert from_json_str.phases[0].name == "solo"

    from_seq = parse_shape([PhaseSpec("s0", 2.0, 1.0, 128, 16)])
    assert from_seq.phases[0].name == "s0"

    kv_shape = parse_shape(
        "name=kv_phase,duration=3s,rps=2,in=512,out=64,prefix=128,sessions=2,arrival=uniform; "
        "opt=512/64@2rps:duration=2s:arrival=uniform:prefix=128:sessions=2"
    )
    arrivals = list(generate_shape(kv_shape, block_size=64, window=(0.5, 4.5)))
    assert arrivals
    assert arrivals[0].input_len == 512
    assert arrivals[0].output_len == 64

    with pytest.raises(ValueError, match="invalid phase name"):
        PhaseSpec("bad name!", 1.0, 1.0, 64, 16)
    with pytest.raises(ValueError, match="prefix_tokens"):
        PhaseSpec("p", 1.0, 1.0, 64, 16, prefix_tokens=64)
    with pytest.raises(ValueError, match="arrival"):
        PhaseSpec("p", 1.0, 1.0, 64, 16, arrival="bursty")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="at least one phase"):
        WorkloadShape(())
    with pytest.raises(ValueError, match="duplicate phase name"):
        WorkloadShape((PhaseSpec("dup", 1.0, 1.0, 64, 16), PhaseSpec("dup", 1.0, 1.0, 64, 16)))


def test_session_block_trace_and_usage_jsonl_variants(tmp_path: Path):
    session_trace = tmp_path / "sessions.jsonl"
    session_rows = [
        "",
        json.dumps(
            {
                "id": "sess-1",
                "requests": [
                    {"t": 0.0, "in": 256, "out": 32, "hash_ids": [1, 2, 3]},
                    {
                        "type": "subagent",
                        "requests": [
                            {"t": 1.5, "in": 128, "out": 24, "hash_ids": [1, 2]},
                        ],
                    },
                ],
            }
        ),
    ]
    session_trace.write_text("\n".join(session_rows) + "\n", encoding="utf-8")
    s_arrivals = list(read_trace(session_trace, "block-trace"))
    assert len(s_arrivals) == 2
    assert s_arrivals[1].request_id == "sess-1-sub-1"

    usage_trace = tmp_path / "usage_variants.jsonl"
    u_rows = [
        "",
        json.dumps(
            {
                "id": "u-0",
                "timestamp_ms": 1000,
                "metadata": {"session_id": "m-1"},
                "prompt_tokens": 192,
                "completion_tokens": 32,
                "prompt_tokens_details": {"cached_tokens": 128},
            }
        ),
        json.dumps(
            {
                "id": "u-1",
                "created_at": "1970-01-01T00:00:03+00:00",
                "metadata": {"session_id": "m-1"},
                "prompt_tokens": 256,
                "completion_tokens": 32,
            }
        ),
        json.dumps(
            {
                "prompt_tokens": 16,
                "completion_tokens": 8,
            }
        ),
        json.dumps(
            {
                "prompt_tokens": 0,
                "completion_tokens": 8,
            }
        ),
    ]
    usage_trace.write_text("\n".join(u_rows) + "\n", encoding="utf-8")
    u_arrivals = list(read_trace(usage_trace, "usage-jsonl", block_size=64))
    assert len(u_arrivals) == 3
    assert u_arrivals[0].hash_ids[:2] == u_arrivals[1].hash_ids[:2]
    assert u_arrivals[2].hash_ids == ()


def test_window_formats_and_trace_validation_errors(tmp_path: Path, make_sim_profile):
    assert parse_window(None) is None
    assert parse_window("  ") is None
    assert parse_window(12.0) == (0.0, 12.0)
    assert parse_window((4.0, None)) == (4.0, None)
    assert parse_window("5..15") == (5.0, 15.0)
    assert parse_window(":10s") == (0.0, 10.0)
    assert parse_window("5s:") == (5.0, None)

    with pytest.raises(ValueError, match="window"):
        parse_window((10.0, 5.0))
    with pytest.raises(ValueError, match="window"):
        parse_window("10..5")
    with pytest.raises(ValueError, match="window"):
        parse_window("0s")
    with pytest.raises(ValueError, match="window"):
        parse_window([1, 2])  # type: ignore[arg-type]

    from types import SimpleNamespace

    assert request_domain_violation(make_sim_profile(), 0, 10) == "nonpositive_tokens"
    bare_kv = SimpleNamespace(
        prefill_max_tokens=None,
        decode_max_kv_tokens=None,
        kv_capacity_tokens=1024,
    )
    assert request_domain_violation(bare_kv, 800, 400) == "kv_capacity_tokens"  # type: ignore[arg-type]

    bad_file = tmp_path / "bad.jsonl"
    bad_file.write_text("{not-json}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unknown trace format"):
        list(read_trace(bad_file, "unknown"))
    with pytest.raises(ValueError, match="malformed JSON"):
        list(read_trace(bad_file, "journal"))

    bad_file.write_text("[1, 2, 3]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        list(read_trace(bad_file, "block-trace"))

    bad_file.write_text('{"input_length": 64, "output_length": 16}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="requires timestamp"):
        list(read_trace(bad_file, "block-trace"))

    bad_file.write_text(
        '{"timestamp": 1, "input_length": 64, "output_length": 16, "hash_ids": ["x"]}\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="hash_ids"):
        list(read_trace(bad_file, "block-trace"))

    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text("WrongHeader\n1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing required columns"):
        list(read_trace(bad_csv, "burst-csv"))

    bad_csv.write_text(
        "Timestamp,Request tokens,Response tokens\nnot_a_float,10,10\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="unreadable timestamp"):
        list(read_trace(bad_csv, "burst-csv"))

    with pytest.raises(ValueError, match="nonempty"):
        parse_shape("   ")
    with pytest.raises(ValueError, match="unrecognized shape clause"):
        parse_shape("not-a-valid-clause")
    with pytest.raises(ValueError, match="unknown shape option"):
        parse_shape("p=512/64@2:bogus=1")
