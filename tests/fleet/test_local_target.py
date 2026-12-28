"""Tests for `narwhal fleet --target local` against a mock local router."""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from narwhal import command


def _start_router() -> tuple[HTTPServer, str, list[str]]:
    seen: list[str] = []
    drained: set[str] = set()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return None

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            seen.append(f"GET {self.path}")
            if self.path == "/ready":
                self._send_json(200, {"ready": True, "reason": ""})
                return
            if self.path == "/metrics":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/narwhal/state":
                self._send_json(
                    200,
                    {
                        "pools": {"prefill": ["e1"], "decode": ["e2"]},
                        "resident": {
                            "e1": {"prefill": 0, "decode": 0},
                            "e2": {"prefill": 0, "decode": 0},
                        },
                        "draining": sorted(drained),
                        "ejected": [],
                        "quarantined": [],
                        "ha": {"epoch": 1, "holder": "r1"},
                        "flips": [],
                    },
                )
                return
            if self.path == "/narwhal/engines":
                self._send_json(
                    200,
                    {
                        "generation": 1,
                        "engines": [
                            {"iid": "e1", "role": "prefill"},
                            {"iid": "e2", "role": "decode"},
                        ],
                        "leaving": [],
                    },
                )
                return
            if self.path == "/narwhal/lifecycle":
                self._send_json(
                    200,
                    {
                        "engines": {
                            iid: {
                                "state": "drained" if iid in drained else "active",
                                "accepts_new": iid not in drained,
                            }
                            for iid in ("e1", "e2")
                        }
                    },
                )
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            seen.append(f"POST {self.path}")
            if self.path == "/narwhal/lifecycle/drain":
                engine = str(body.get("iid") or body.get("engine") or "e2")
                drained.add(engine)
                self._send_json(202, {"status": "draining", "iid": engine})
                return
            if self.path == "/narwhal/lifecycle/readmit":
                engine = str(body.get("iid") or body.get("engine") or "e2")
                drained.discard(engine)
                self._send_json(200, {"status": "active", "iid": engine})
                return
            self._send_json(404, {"error": "not found"})

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}", seen


def _make_local_run(root: Path, url: str) -> None:
    run_dir = root / "run-abc"
    run_dir.mkdir(parents=True)
    (root / "instance.json").write_text(
        json.dumps(
            {
                "schema": "narwhal.dev-instance",
                "schema_version": 1,
                "python_executable": sys.executable,
                "router_url": url,
                "engine_count": 2,
                "start": "direct",
            }
        ),
        encoding="utf-8",
    )
    (root / "lifecycle.json").write_text(
        json.dumps({"schema_version": 1, "run": str(run_dir), "phase": "ready", "processes": []}),
        encoding="utf-8",
    )
    (root / "router-token").write_text("a" * 64 + "\n", encoding="utf-8")
    (root / "router-token").chmod(0o600)
    (run_dir / "fleet.json").write_text(
        json.dumps({"engines": [{"iid": "e1"}, {"iid": "e2"}]}),
        encoding="utf-8",
    )


def test_local_fleet_status_drain_readmit_reset_and_watch_once(tmp_path, capsys):
    server, url, seen = _start_router()
    try:
        _make_local_run(tmp_path, url)
        assert command.main(["fleet", "status", "--target", "local", "--run", str(tmp_path)]) == 0
        out = capsys.readouterr().out
        assert "e1" in out
        assert "e2" in out

        assert (
            command.main(["fleet", "drain", "e2", "--target", "local", "--run", str(tmp_path)]) == 0
        )
        assert "drain e2" in capsys.readouterr().out

        assert command.main(["fleet", "reset", "--target", "local", "--run", str(tmp_path)]) == 0
        assert "readmit e2" in capsys.readouterr().out

        assert (
            command.main(["fleet", "drain", "e2", "--target", "local", "--run", str(tmp_path)]) == 0
        )
        capsys.readouterr()

        assert (
            command.main(["fleet", "readmit", "e2", "--target", "local", "--run", str(tmp_path)])
            == 0
        )
        assert "readmit e2" in capsys.readouterr().out

        assert (
            command.main(
                [
                    "fleet",
                    "watch",
                    "--target",
                    "local",
                    "--run",
                    str(tmp_path),
                    "--once",
                    "--interval",
                    "0.01",
                ]
            )
            == 0
        )
        assert "narwhal fleet watch" in capsys.readouterr().out
        assert "POST /narwhal/lifecycle/drain" in seen
        assert "POST /narwhal/lifecycle/readmit" in seen
    finally:
        server.shutdown()
        server.server_close()


def test_local_fleet_rejects_namespace_and_router(tmp_path, capsys):
    assert (
        command.main(
            ["fleet", "status", "--target", "local", "--run", str(tmp_path), "--namespace", "ns"]
        )
        == 2
    )
    assert "--namespace" in capsys.readouterr().err

    assert (
        command.main(
            [
                "fleet",
                "status",
                "--target",
                "local",
                "--run",
                str(tmp_path),
                "--router",
                "http://127.0.0.1:8000",
            ]
        )
        == 2
    )
    assert "--router" in capsys.readouterr().err

    assert (
        command.main(["fleet", "restart", "e1", "--target", "local", "--run", str(tmp_path)]) == 2
    )
    err = capsys.readouterr().err
    assert "narwhal deploy down --target local" in err
    assert "narwhal deploy run --target local" in err
