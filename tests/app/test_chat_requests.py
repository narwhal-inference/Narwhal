"""Tests for Ask chat streaming, live cancellation, rotated journals, and remote fallback."""

from __future__ import annotations

import http.server
import json
import socketserver
import threading
from pathlib import Path
from typing import Any

from narwhal.app.chat import ChatManager
from narwhal.app.fleets import Board, Source, _saved
from narwhal.fleet.names import SavedFleet

from .conftest import Scripted, answer


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def test_chat_manager_streams_reply_and_reasoning_and_reports_turn_telemetry(tmp_path: Path):
    def make_handler():
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path.startswith("/v1/models"):
                    body = json.dumps({"data": [{"id": "qwen-tiny"}]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:
                _ = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("x-narwhal-prefill-engine", "n1")
                self.send_header("x-narwhal-decode-engine", "n2")
                self.end_headers()
                events = [
                    {"choices": [{"delta": {"reasoning_content": "checking cache "}}]},
                    {"choices": [{"delta": {"content": "Hello "}}]},
                    {"choices": [{"delta": {"content": "operator!"}}]},
                    {
                        "choices": [],
                        "usage": {
                            "prompt_tokens": 120,
                            "completion_tokens": 2,
                            "prompt_tokens_details": {"cached_tokens": 90},
                        },
                        "narwhal": {
                            "engines": {"prefill": "n1", "decode": "n2"},
                            "prefix_cache": {"cached_tokens": 90, "prompt_tokens": 120},
                        },
                    },
                ]
                for ev in events:
                    self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        return Handler

    server = _ThreadedHTTPServer(("127.0.0.1", 0), make_handler())
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        src = Source(
            name="alpha",
            location=str(tmp_path),
            address=f"http://127.0.0.1:{port}",
            tokens=(),
            model="qwen-tiny",
            slots=8,
        )
        board = Board(lambda: [src], connect=lambda _: Scripted(answer(), repeat=True))
        board.refresh()
        chat = ChatManager(board)
        received: list[dict[str, Any]] = []
        done = threading.Event()

        def on_msg(msg: dict[str, Any]) -> None:
            received.append(msg)
            if msg.get("type") == "ask_done":
                done.set()

        chat.start_turn(
            turn_id="t1",
            fleet_key=str(tmp_path),
            messages=[{"role": "user", "content": "Say hello"}],
            max_tokens=32,
            send=on_msg,
        )
        assert done.wait(5.0)
        chat.close_all()
        board.stop()
    finally:
        server.shutdown()
        server.server_close()

    chunks = [m for m in received if m["type"] == "ask_chunk"]
    assert any(c["kind"] == "reasoning" and "checking cache" in c["text"] for c in chunks)
    assert "".join(c["text"] for c in chunks if c["kind"] == "text") == "Hello operator!"

    final = next(m for m in received if m["type"] == "ask_done")
    assert final["cancelled"] is False
    assert final["error"] == ""
    assert final["reply"] == "Hello operator!"
    assert final["engines"] == {"prefill": "n1", "decode": "n2"}
    assert final["ttft_s"] is not None
    assert final["cache_share"] == "90/120 (75%)"


def test_chat_manager_cancels_inflight_reply_mid_stream(tmp_path: Path):
    release_server = threading.Event()

    class SlowHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            _ = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            first = {"choices": [{"delta": {"content": "Partial stream..."}}]}
            self.wfile.write(f"data: {json.dumps(first)}\n\n".encode())
            self.wfile.flush()
            release_server.wait(5.0)

    server = _ThreadedHTTPServer(("127.0.0.1", 0), SlowHandler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        src = Source(
            name="alpha",
            location=str(tmp_path),
            address=f"http://127.0.0.1:{port}",
            tokens=(),
            model="qwen-tiny",
            slots=8,
        )
        board = Board(lambda: [src], connect=lambda _: Scripted(answer(), repeat=True))
        board.refresh()
        chat = ChatManager(board)
        first_chunk = threading.Event()
        finished = threading.Event()
        events: list[dict[str, Any]] = []

        def on_msg(msg: dict[str, Any]) -> None:
            events.append(msg)
            if msg.get("type") == "ask_chunk":
                first_chunk.set()
            elif msg.get("type") == "ask_done":
                finished.set()

        chat.start_turn(
            turn_id="t-cancel",
            fleet_key=str(tmp_path),
            messages=[{"role": "user", "content": "Long story"}],
            max_tokens=128,
            send=on_msg,
        )
        assert first_chunk.wait(5.0)
        chat.cancel_turn("t-cancel")
        assert finished.wait(5.0)
        release_server.set()
        chat.close_all()
        board.stop()
    finally:
        release_server.set()
        server.shutdown()
        server.server_close()

    done_msg = next(m for m in events if m["type"] == "ask_done")
    assert done_msg["cancelled"] is True
    assert "Partial stream..." in done_msg["reply"]


def test_query_journal_reads_rotated_files_filters_and_expands_timings(tmp_path: Path):
    run_dir = tmp_path / "runs" / "local-j"
    run_dir.mkdir(parents=True)

    # Rotated journal.jsonl.1 holds an older slow+retried request and a failed request
    rotated_rows = [
        {"schema": "narwhal.journal", "version": 1, "run": "j1", "started": 100.0},
        {
            "rid": "req-rot-slow-retry",
            "arrived": 101.0,
            "input_len": 1024,
            "output_len": 64,
            "terminal": "completed",
            "prefill_iid": "n1",
            "decode_iid": "n2",
            "prefill_role": "prefill",
            "placed_cached_tokens": 512,
            "ttft_s": 2.4,
            "tpot_s": 0.025,
            "duration_s": 4.0,
            "attempts": 2,
            "attempt_failures": [{"phase": "decode", "iid": "n3", "reason": "socket_closed"}],
            "slo_ttft_s": 1.0,
            "slo_tpot_s": 0.04,
            "ttft_met": False,
            "tpot_met": True,
        },
        {
            "rid": "req-rot-failed",
            "arrived": 102.0,
            "input_len": 256,
            "output_len": 0,
            "terminal": "failed",
            "prefill_iid": "n1",
            "decode_iid": "-",
            "ttft_s": None,
            "tpot_s": None,
            "duration_s": 0.4,
            "attempts": 1,
            "error": "prefill engine overloaded",
        },
    ]
    (run_dir / "journal.jsonl.1").write_text(
        "\n".join(json.dumps(r) for r in rotated_rows) + "\n", encoding="utf-8"
    )

    # Active journal.jsonl holds a recent fast request
    current_rows = [
        {
            "rid": "req-cur-fast",
            "arrived": 105.0,
            "input_len": 512,
            "output_len": 32,
            "terminal": "completed",
            "prefill_iid": "n2",
            "decode_iid": "n4",
            "prefill_role": "prefill",
            "placed_cached_tokens": 256,
            "ttft_s": 0.12,
            "tpot_s": 0.015,
            "duration_s": 0.6,
            "attempts": 1,
            "slo_ttft_s": 1.0,
            "slo_tpot_s": 0.04,
            "ttft_met": True,
            "tpot_met": True,
        }
    ]
    (run_dir / "journal.jsonl").write_text(
        "\n".join(json.dumps(r) for r in current_rows) + "\n", encoding="utf-8"
    )

    src = Source(
        name="local-j",
        location=str(run_dir),
        address="http://127.0.0.1:18000",
        tokens=(),
        model="tiny",
        slots=8,
    )
    board = Board(lambda: [src], connect=lambda _: Scripted(answer(), repeat=True))
    board.refresh()
    chat = ChatManager(board)

    recent = chat.query_journal(fleet_key=str(run_dir), filter_mode="recent")
    assert recent["mode"] == "file"
    assert len(recent["files"]) == 2
    assert [r["rid"] for r in recent["requests"]] == [
        "req-cur-fast",
        "req-rot-failed",
        "req-rot-slow-retry",
    ]

    slow = chat.query_journal(fleet_key=str(run_dir), filter_mode="slow", slow_ms=1000.0)
    assert [r["rid"] for r in slow["requests"]] == ["req-rot-slow-retry"]
    detail = slow["requests"][0]
    assert detail["prefill_iid"] == "n1"
    assert detail["decode_iid"] == "n2"
    assert detail["timings"]["ttft_s"] == 2.4
    assert detail["attempt_failures"][0]["reason"] == "socket_closed"

    failed = chat.query_journal(fleet_key=str(run_dir), filter_mode="failed")
    assert [r["rid"] for r in failed["requests"]] == ["req-rot-failed"]

    retried = chat.query_journal(fleet_key=str(run_dir), filter_mode="retried")
    assert [r["rid"] for r in retried["requests"]] == ["req-rot-slow-retry"]
    board.stop()


def test_query_journal_handles_out_of_reach_remote_journal_with_router_figures():
    remote_saved = SavedFleet(
        target="local",
        host="ops@192.0.2.55",
        run="runs/prod",
    )
    remote_src = _saved("remote-prod", remote_saved)
    board = Board(lambda: [remote_src], connect=lambda _: Scripted(answer(served=84), repeat=True))
    board.refresh()
    tracker = board.tracker(remote_src.location)
    assert tracker is not None
    tracker.poll()
    tracker.poll()

    chat = ChatManager(board)
    res = chat.query_journal(fleet_key=remote_src.location, filter_mode="recent")
    board.stop()

    assert res["mode"] == "remote"
    assert "ops@192.0.2.55" in res["notice"]
    assert "out of direct reach" in res["notice"]
    assert res["router_figures"] is not None
    assert res["router_figures"]["reachable"] is True
    assert res["router_figures"]["served"] == 84


def test_ephemeral_endpoint_chat_streams_x_narwhal_fleet_attribution():
    class EphemeralEndpointHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/ready":
                body = b'{"ready": true}'
            elif self.path.startswith("/v1/models"):
                body = json.dumps({"data": [{"id": "shared-model"}]}).encode()
            else:
                body = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            _ = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("X-Narwhal-Fleet", "prod-west")
            self.end_headers()
            chunk = {
                "choices": [{"delta": {"content": "Balanced reply"}}],
                "narwhal": {
                    "engines": {"prefill": "p1", "decode": "d2"},
                    "prefix_cache": {"hit_tokens": 64, "prompt_tokens": 128},
                },
                "usage": {"prompt_tokens": 128, "completion_tokens": 2},
            }
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

        def log_message(self, fmt: str, *args: Any) -> None:
            _ = (fmt, args)

    server = _ThreadedHTTPServer(("127.0.0.1", 0), EphemeralEndpointHandler)
    port = server.server_address[1]
    ep_url = f"http://127.0.0.1:{port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        board = Board(lambda: [], discover_s=60.0)
        chat = ChatManager(
            board,
            endpoint_override={"url": ep_url, "model": "shared-model", "fleets": ["prod-west"]},
        )
        done = threading.Event()
        events: list[dict[str, Any]] = []

        def collect(msg: dict[str, Any]) -> None:
            events.append(msg)
            if msg.get("type") == "ask_done":
                done.set()

        chat.start_turn(
            turn_id="ep-1",
            fleet_key="@endpoint",
            messages=[{"role": "user", "content": "ping endpoint"}],
            max_tokens=32,
            send=collect,
        )
        assert done.wait(5.0)
        final = events[-1]
        assert final["error"] == ""
        assert final["reply"] == "Balanced reply"
        assert final["fleet"] == "prod-west"
        assert final["engines"] == {"prefill": "p1", "decode": "d2"}
        board.stop()
    finally:
        server.shutdown()
        server.server_close()


def test_endpoint_start_demo_sends_two_phase_load_to_endpoint_and_redacts_errors():
    secret_tok = "cd" * 32
    seen_posts = 0

    class FailingEndpointDemoHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal seen_posts
            seen_posts += 1
            _ = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            body = f'{{"error": "upstream token {secret_tok} rejected"}}'.encode()
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: Any) -> None:
            _ = (fmt, args)

    server = _ThreadedHTTPServer(("127.0.0.1", 0), FailingEndpointDemoHandler)
    port = server.server_address[1]
    ep_url = f"http://127.0.0.1:{port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        src = Source(
            name="alpha",
            location="/runs/alpha",
            address="http://127.0.0.1:19999",
            tokens=(secret_tok,),
            model="shared-model",
        )
        board = Board(lambda: [src], connect=lambda _: Scripted(answer(), repeat=True))
        board.refresh()
        chat = ChatManager(
            board,
            endpoint_override={"url": ep_url, "model": "shared-model", "fleets": ["alpha"]},
        )
        done = threading.Event()
        statuses: list[dict[str, Any]] = []

        def collect(msg: dict[str, Any]) -> None:
            statuses.append(msg)
            if msg.get("type") == "demo_status" and not msg.get("running"):
                done.set()

        chat.start_demo(
            fleet_key="@endpoint",
            phase_seconds=1.0,
            concurrency=1,
            send=collect,
        )
        assert done.wait(5.0)
        assert seen_posts >= 1
        final = statuses[-1]
        assert secret_tok not in final["error"]
        board.stop()
    finally:
        server.shutdown()
        server.server_close()


def test_query_journal_for_tracked_fleet_without_journal_does_not_leak_cwd_journal(
    tmp_path: Path, monkeypatch: Any
):
    other_run = tmp_path / "runs" / "dev"
    other_run.mkdir(parents=True)
    (other_run / "journal.jsonl").write_text(
        json.dumps(
            {
                "rid": "req-wrong-fleet",
                "arrived": 1.0,
                "input_len": 16,
                "output_len": 8,
                "terminal": "completed",
                "ttft_s": 0.05,
                "tpot_s": 0.01,
                "duration_s": 0.1,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    empty_fleet_dir = tmp_path / "runs" / "fresh-fleet"
    empty_fleet_dir.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)

    src = Source(
        name="fresh-fleet",
        location=str(empty_fleet_dir),
        address="http://127.0.0.1:18100",
        tokens=(),
        model="tiny",
        slots=4,
    )
    board = Board(lambda: [src], connect=lambda _: Scripted(answer(), repeat=True))
    board.refresh()
    chat = ChatManager(board)
    res = chat.query_journal(fleet_key=str(empty_fleet_dir), filter_mode="recent")
    board.stop()

    assert res["mode"] == "empty"
    assert res["requests"] == []
