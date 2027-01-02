"""Tests for Measure & Diagnose forms, CLI parity, background jobs, and persistent settings."""

from __future__ import annotations

import http.server
import json
import shutil
import socketserver
import stat
import threading
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from narwhal import command
from narwhal.app import host
from narwhal.app import measure as app_measure
from narwhal.profiling.card import load_profile_card
from narwhal.profiling.model import Profile
from narwhal.profiling.store import ProfileStore
from narwhal.simulation.cards import _catalog_entries
from narwhal.terminal import console
from narwhal.terminal import settings as user_settings


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _write_measured_store(directory: Path, *iids: str) -> Path:
    """Write a valid `ProfileStore` and sample sidecar in `directory`."""
    directory.mkdir(parents=True, exist_ok=True)
    store = ProfileStore(directory / "profiles.json", load=False)
    engines: dict[str, Any] = {}
    for iid in iids:
        prof = Profile(
            iid=iid,
            generation_digest="sha256:" + "0" * 64,
            ttft_a=1e-8,
            ttft_b=1e-4,
            ttft_c=0.01,
            tpot_slope=1e-6,
            tpot_intercept=0.01,
            tpot_request_slope=1e-3,
            kv_capacity_tokens=100_000,
            decode_min_requests=1,
            decode_max_requests=32,
            decode_min_kv_tokens=100,
            decode_max_kv_tokens=50_000,
            decode_fit_mape=0.01,
            decode_cv_mape=0.02,
        )
        store.put(prof)
        engines[iid] = {"profile": asdict(prof)}
    (directory / "profiles.samples.json").write_text(
        json.dumps({"engines": engines}), encoding="utf-8"
    )
    return store.path


def test_settings_persist_mode_0600_and_cli_env_override_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("NARWHAL_THEME", raising=False)
    monkeypatch.delenv("NARWHAL_DENSITY", raising=False)
    monkeypatch.delenv("NARWHAL_WINDOW", raising=False)
    monkeypatch.delenv("NARWHAL_FLEET", raising=False)

    saved_path = user_settings.save(
        user_settings.UserSettings(
            theme="light",
            density="compact",
            window_s=300,
            default_fleet="prod-eu",
        )
    )
    assert saved_path.is_file()
    assert stat.S_IMODE(saved_path.stat().st_mode) == 0o600
    loaded = user_settings.load()
    assert loaded == user_settings.UserSettings(
        theme="light",
        density="compact",
        window_s=300,
        default_fleet="prod-eu",
    )

    # Saved settings take effect when CLI and env are unset
    eff_default = user_settings.effective()
    assert eff_default["effective"]["theme"] == "light"
    assert eff_default["effective"]["density"] == "compact"
    assert eff_default["effective"]["window_s"] == 300
    assert eff_default["effective"]["default_fleet"] == "prod-eu"
    assert eff_default["overrides"] == {}
    assert (
        console.resolve_theme_kind("auto", environ={"XDG_CONFIG_HOME": str(tmp_path / "xdg")})
        == "light"
    )

    # Environment variables override saved settings
    monkeypatch.setenv("NARWHAL_THEME", "dark")
    monkeypatch.setenv("NARWHAL_DENSITY", "comfortable")
    monkeypatch.setenv("NARWHAL_WINDOW", "10")
    monkeypatch.setenv("NARWHAL_FLEET", "staging")
    eff_env = user_settings.effective()
    assert eff_env["effective"] == {
        "theme": "dark",
        "density": "comfortable",
        "window_s": 10,
        "default_fleet": "staging",
    }
    assert set(eff_env["overrides"]) == {"theme", "density", "window_s", "default_fleet"}

    # Explicit CLI flags override both environment variables and saved settings
    tok_theme = console.set_theme_mode("light")
    tok_exp = console.set_theme_explicit(True)
    try:
        eff_cli = user_settings.effective(
            cli_theme=console.theme_mode(),
            cli_theme_explicit=console.theme_explicit(),
            cli_fleet="cli-override",
        )
        assert eff_cli["effective"]["theme"] == "light"
        assert eff_cli["effective"]["default_fleet"] == "cli-override"
        assert eff_cli["overrides"]["default_fleet"] == "cli (--fleet)"
    finally:
        console.reset_theme_explicit(tok_exp)
        console.reset_theme_mode(tok_theme)


def test_loads_fleet_flags_every_traffic_generating_form():
    assert app_measure.loads_fleet("trial prepare", {}) is True
    assert app_measure.loads_fleet("trial run", {}) is True
    assert app_measure.loads_fleet("profile sweep", {}) is True
    assert app_measure.loads_fleet("check preflight", {"no_kv": False}) is True
    assert app_measure.loads_fleet("check preflight", {"no_kv": True}) is False
    assert app_measure.loads_fleet("check calibrate", {}) is True
    assert app_measure.loads_fleet("check output", {}) is True

    for offline in (
        "what-if",
        "profile refit",
        "profile merge",
        "profile copy",
        "card list",
        "card verify",
        "card export",
        "doctor",
        "check verify-evidence",
    ):
        assert app_measure.loads_fleet(offline, {}) is False, offline


@pytest.mark.slow
@pytest.mark.timeout(60)
def test_forms_match_cli_against_simulated_fleet_and_keep_background_results(
    tmp_path: Path, capsys
):
    bundled_slug, bundled_file = _catalog_entries()[0]
    card_path = tmp_path / "sample.card.json"
    shutil.copyfile(bundled_file, card_path)
    assert load_profile_card(card_path) is not None

    class SimHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path in ("/health", "/ready"):
                body = b'{"status":"ok"}'
            elif self.path.startswith("/v1/models"):
                body = json.dumps({"data": [{"id": "sim-model"}]}).encode()
            elif self.path.startswith("/narwhal/state"):
                body = json.dumps(
                    {
                        "schema": "narwhal.state",
                        "pools": {"prefill": ["e0"], "decode": ["e1"]},
                        "admission": {
                            "inflight": 0,
                            "queued": 0,
                            "waiting_prefill": 0,
                            "waiting_decode": 0,
                        },
                        "serving": {"http_retained": 0},
                        "resident": {
                            "e0": {"prefill": 0, "decode": 0},
                            "e1": {"prefill": 0, "decode": 0},
                        },
                        "ejected": [],
                        "draining": [],
                    }
                ).encode()
            elif self.path.startswith("/metrics"):
                body = b"narwhal_served_total 5\nnarwhal_failed_total 0\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            req = json.loads(raw.decode() or "{}")
            want_toks = int(req.get("max_tokens") or 8)
            if req.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for idx in range(want_toks):
                    chunk = {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "ok "},
                                "text": "ok ",
                                "token_ids": [100 + idx],
                                "finish_reason": "length" if idx + 1 == want_toks else None,
                            }
                        ],
                    }
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                usage_chunk = {
                    "choices": [],
                    "usage": {"prompt_tokens": 32, "completion_tokens": want_toks},
                }
                self.wfile.write(f"data: {json.dumps(usage_chunk)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return
            reply = {
                "id": "cmpl-1",
                "model": "sim-model",
                "choices": [
                    {
                        "index": 0,
                        "text": "tok " * want_toks,
                        "token_ids": list(range(100, 100 + want_toks)),
                        "prompt_token_ids": list(range(200, 232)),
                        "message": {"role": "assistant", "content": "tok " * want_toks},
                        "finish_reason": "length",
                    }
                ],
                "usage": {
                    "prompt_tokens": 32,
                    "completion_tokens": want_toks,
                    "total_tokens": 32 + want_toks,
                },
            }
            body = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = _ThreadedHTTPServer(("127.0.0.1", 0), SimHandler)
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()

    try:
        prof_a_path = _write_measured_store(tmp_path / "src-e0", "e0")
        prof_b_path = _write_measured_store(tmp_path / "src-e1", "e1")

        fleet_json = tmp_path / "fleet.json"
        fleet_json.write_text(
            json.dumps(
                {
                    "schema": "narwhal.fleet",
                    "schema_version": 2,
                    "model": "sim-model",
                    "slo": {"ttft_s": 2.0, "tpot_s": 0.1},
                    "profiles": {"path": str(prof_a_path)},
                    "engines": [
                        {"iid": "e0", "url": base_url, "role": "prefill"},
                        {"iid": "e1", "url": base_url, "role": "decode"},
                    ],
                }
            ),
            encoding="utf-8",
        )

        jobs = app_measure.JobManager(host._command)
        updates: list[list[dict[str, Any]]] = []

        def run_form_and_wait(form: str, params: dict[str, Any]) -> dict[str, Any]:
            done = threading.Event()
            latest_box: list[dict[str, Any]] = []

            def on_update(jobs_list: list[dict[str, Any]], latest: dict[str, Any]) -> None:
                updates.append(jobs_list)
                if latest.get("state") in ("done", "failed", "cancelled"):
                    latest_box.append(latest)
                    done.set()

            jobs.start(form, params, on_update=on_update)
            assert done.wait(30.0), f"{form} timed out"
            return latest_box[-1]

        # 1. what-if form vs CLI
        wi_params = {
            "card": bundled_slug,
            "shape": "steady",
            "engines": "4",
            "ttft_s": "2.0",
            "tpot_s": "0.045",
        }
        wi_job = run_form_and_wait("what-if", wi_params)
        assert wi_job["state"] == "done", wi_job
        assert (
            command.main(["--format", "json", *app_measure.build_form_argv("what-if", wi_params)])
            == 0
        )
        wi_cli = json.loads(capsys.readouterr().out)
        assert wi_job["data"]["winner"]["strategy_id"] == wi_cli["data"]["winner"]["strategy_id"]

        # 2. card list & card verify forms vs CLI
        cl_job = run_form_and_wait("card list", {})
        assert cl_job["state"] == "done", cl_job
        assert command.main(["--format", "json", "card", "list"]) == 0
        cl_cli = json.loads(capsys.readouterr().out)
        assert len(cl_job["data"]["cards"]) == len(cl_cli["data"]["cards"])

        cv_params = {"card": str(card_path)}
        cv_job = run_form_and_wait("card verify", cv_params)
        assert cv_job["state"] == "done", cv_job
        assert (
            command.main(
                ["--format", "json", *app_measure.build_form_argv("card verify", cv_params)]
            )
            == 0
        )
        cv_cli = json.loads(capsys.readouterr().out)
        assert cv_job["data"] == cv_cli["data"]

        # 3. profile copy & profile merge forms vs CLI
        copy_form_out = tmp_path / "copied-form.json"
        copy_cli_out = tmp_path / "copied-cli.json"
        cp_job = run_form_and_wait(
            "profile copy",
            {
                "fleet": str(fleet_json),
                "copy_from": "e0",
                "to_engine": "e1",
                "out": str(copy_form_out),
            },
        )
        cp_cli_code = command.main(
            [
                "--format",
                "json",
                *app_measure.build_form_argv(
                    "profile copy",
                    {
                        "fleet": str(fleet_json),
                        "copy_from": "e0",
                        "to_engine": "e1",
                        "out": str(copy_cli_out),
                    },
                ),
            ]
        )
        cp_cli = json.loads(capsys.readouterr().out)
        assert cp_job["exit_code"] == cp_cli_code
        assert cp_job["status"] == cp_cli["status"]

        merge_form_out = tmp_path / "merged-form.json"
        merge_cli_out = tmp_path / "merged-cli.json"
        mg_job = run_form_and_wait(
            "profile merge",
            {
                "fleet": str(fleet_json),
                "stores": f"{prof_a_path},{prof_b_path}",
                "out": str(merge_form_out),
            },
        )
        assert mg_job["state"] == "done", mg_job
        assert (
            command.main(
                [
                    "--format",
                    "json",
                    *app_measure.build_form_argv(
                        "profile merge",
                        {
                            "fleet": str(fleet_json),
                            "stores": f"{prof_a_path},{prof_b_path}",
                            "out": str(merge_cli_out),
                        },
                    ),
                ]
            )
            == 0
        )
        capsys.readouterr()
        assert len(ProfileStore(merge_form_out)) == len(ProfileStore(merge_cli_out)) == 2

        # 4. trial prepare & trial run against simulated fleet vs CLI
        prep_form_dir = tmp_path / "trial-prep-form"
        prep_cli_dir = tmp_path / "trial-prep-cli"
        tp_job = run_form_and_wait(
            "trial prepare",
            {
                "base": base_url,
                "out": str(prep_form_dir),
                "input_tokens": "32",
                "output_tokens": "8",
            },
        )
        assert tp_job["state"] == "done", tp_job
        assert (
            command.main(
                [
                    "--format",
                    "json",
                    *app_measure.build_form_argv(
                        "trial prepare",
                        {
                            "base": base_url,
                            "out": str(prep_cli_dir),
                            "input_tokens": "32",
                            "output_tokens": "8",
                        },
                    ),
                ]
            )
            == 0
        )
        tp_cli = json.loads(capsys.readouterr().out)
        assert tp_job["data"]["model"] == tp_cli["data"]["model"] == "sim-model"

        run_form_dir = tmp_path / "trial-run-form"
        run_cli_dir = tmp_path / "trial-run-cli"
        tr_job = run_form_and_wait(
            "trial run",
            {
                "base": base_url,
                "workload": str(prep_form_dir / "workload.json"),
                "out": str(run_form_dir),
                "rate": "20",
                "requests": "4",
                "ttft": "2.0",
                "tpot": "0.5",
                "attainment": "0.5",
            },
        )
        assert tr_job["state"] == "done", tr_job
        assert (
            command.main(
                [
                    "--format",
                    "json",
                    *app_measure.build_form_argv(
                        "trial run",
                        {
                            "base": base_url,
                            "workload": str(prep_cli_dir / "workload.json"),
                            "out": str(run_cli_dir),
                            "rate": "20",
                            "requests": "4",
                            "ttft": "2.0",
                            "tpot": "0.5",
                            "attainment": "0.5",
                        },
                    ),
                ]
            )
            == 0
        )
        tr_cli = json.loads(capsys.readouterr().out)
        assert tr_job["data"].get("completed") == tr_cli["data"].get("completed")

        # 5. doctor form vs CLI
        doc_job = run_form_and_wait("doctor", {"target": "local", "fix": "false"})
        assert (
            command.main(["--format", "json", "doctor", "--target", "local"])
            == doc_job["exit_code"]
        )
        doc_cli = json.loads(capsys.readouterr().out)
        assert len(doc_job["data"]["checks"]) == len(doc_cli["data"]["checks"])

        # 6. Exact CLI command preview & argv builder cover every remaining form cleanly
        for form_id, sample_params in (
            ("profile sweep", {"fleet": str(fleet_json), "out": str(tmp_path / "sw.json")}),
            (
                "profile refit",
                {
                    "fleet": str(fleet_json),
                    "samples": str(tmp_path / "src-e0" / "profiles.samples.json"),
                    "out": str(tmp_path / "rf.json"),
                },
            ),
            (
                "card export",
                {
                    "fleet": str(fleet_json),
                    "only": "e0",
                    "gpu_model": "A100",
                    "out": str(tmp_path / "exp.card.json"),
                },
            ),
            ("check preflight", {"fleet": str(fleet_json), "no_kv": True}),
            (
                "check calibrate",
                {
                    "fleet": str(fleet_json),
                    "input_tokens": "128,256",
                    "observation_timeout_s": "10",
                    "out": str(tmp_path / "cal.json"),
                },
            ),
            (
                "check output",
                {
                    "fleet": str(fleet_json),
                    "router_url": base_url,
                    "journal": str(tmp_path / "journal.jsonl"),
                },
            ),
            (
                "check verify-evidence",
                {"fleet": str(fleet_json), "evidence": str(tmp_path / "ev.json")},
            ),
        ):
            argv = app_measure.build_form_argv(form_id, sample_params)
            preview = app_measure.cli_command_text(argv)
            assert preview.startswith(f"narwhal {form_id}")

        # Background job history stays retained in snapshot across navigation
        snap = jobs.snapshot()
        assert len(snap) >= 8
        assert all(j["state"] in ("done", "failed") for j in snap)
        jobs.close_all()
    finally:
        server.shutdown()
        server.server_close()


def test_settings_parse_window_accepts_minutes_and_seconds_suffixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    eff = user_settings.effective(
        environ={"XDG_CONFIG_HOME": str(tmp_path / "xdg"), "NARWHAL_WINDOW": "5m"}
    )
    assert eff["effective"]["window_s"] == 300
    assert eff["overrides"]["window_s"] == "env (NARWHAL_WINDOW)"
    checked = user_settings.validate(
        theme="dark", density="compact", window_s="5m", default_fleet="alpha"
    )
    assert checked.window_s == 300.0


def test_build_form_argv_rejects_leading_dash_flag_injection_and_job_summary_redacts_secrets(
    tmp_path: Path,
):
    for form_id, bad_params in (
        ("what-if", {"card": "--cliff"}),
        ("what-if", {"trace": "--fleet-out=/tmp/evil"}),
        ("trial prepare", {"out": "--help"}),
        ("trial run", {"workload": "-w", "out": str(tmp_path / "o")}),
        ("profile sweep", {"fleet": "--overwrite"}),
        ("profile merge", {"fleet": "fleet.json", "stores": "ok.json,--evil", "out": "out.json"}),
        ("doctor", {"fleet": "--fix"}),
        ("check preflight", {"fleet": "--no-kv"}),
    ):
        with pytest.raises(ValueError, match="must not start with '-'"):
            app_measure.build_form_argv(form_id, bad_params)

    import sys

    secret = "ef" * 32
    done_ev = threading.Event()
    updates: list[dict[str, Any]] = []
    jobs = app_measure.JobManager(lambda _argv: [sys.executable, "-c", "print('{}')"])
    initial = jobs.start(
        "card verify",
        {"card": f"/tmp/{secret}/model.card.json"},
        secrets=(secret,),
        on_update=lambda _all, latest: (
            updates.append(latest),
            done_ev.set() if latest.get("state") != "running" else None,
        ),
    )
    assert done_ev.wait(5.0)
    assert secret not in initial["summary"]
    assert secret not in initial["command"]
    jobs.close_all()
