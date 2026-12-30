"""Tests for target-agnostic `narwhal fleet ask`."""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import contextmanager
from pathlib import Path

import httpx

from narwhal import command
from narwhal.fleet import ask as fleet_ask


def _sse_transport(chunks: list[str]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "demo-model"}]})
        if request.url.path == "/v1/chat/completions":
            body = "".join(
                f"data: {json.dumps({'choices': [{'delta': {'content': text}}]})}\n\n"
                for text in chunks
            )
            usage = json.dumps({"choices": [], "usage": {"completion_tokens": len(chunks)}})
            body += f"data: {usage}\n\ndata: [DONE]\n\n"
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=body,
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_ask_remote_streams_single_prompt_and_discovers_model():
    streamed: list[str] = []
    result = asyncio.run(
        fleet_ask.ask_remote(
            ["http://127.0.0.1:18000"],
            prompt="Say hi",
            transport=_sse_transport(["Hello", " world"]),
            on_text=streamed.append,
        )
    )

    assert streamed == ["Hello", " world"]
    assert result["status"] == "answered"
    assert result["model"] == "demo-model"
    assert result["reply"] == "Hello world"
    assert result["output_tokens"] == 2


def test_ask_remote_repeat_returns_spread_summary():
    result = asyncio.run(
        fleet_ask.ask_remote(
            ["http://127.0.0.1:18000"],
            repeat=3,
            concurrency=2,
            model="demo-model",
            transport=_sse_transport(["ok", "!", ""]),
        )
    )

    assert result["status"] == "completed"
    assert result["requests"] == 3
    assert result["failed"] == 0
    assert result["concurrency"] == 2


def test_fleet_ask_ssh_json_and_text(monkeypatch, capsys):
    async def fake_ask_remote(urls, **kwargs):
        if kwargs.get("repeat") is None:
            if kwargs.get("on_text"):
                kwargs["on_text"]("Hi there")
            return {
                "status": "answered",
                "router": urls[0],
                "model": "demo-model",
                "reply": "Hi there",
                "ttft_s": 0.12,
                "output_tokens": 2,
                "tokens_per_second": 40.0,
                "engines": {"prefill": "e1", "decode": "e2"},
            }
        return {
            "status": "completed",
            "router": urls[0],
            "model": "demo-model",
            "requests": kwargs["repeat"],
            "failed": 0,
            "concurrency": kwargs["concurrency"],
            "seconds": 0.5,
            "requests_per_second": 4.0,
            "output_tokens_per_second": 80.0,
            "ttft_s": {"p50": 0.1, "p95": 0.2},
            "tpot_s": {"p50": 0.02, "p95": 0.03},
            "errors": [],
        }

    monkeypatch.setattr(fleet_ask, "ask_remote", fake_ask_remote)
    assert (
        command.main(
            [
                "fleet",
                "ask",
                "hello",
                "--target",
                "ssh",
                "--router",
                "http://127.0.0.1:18000",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "Hi there" in out
    assert "e1" in out

    assert (
        command.main(
            [
                "fleet",
                "ask",
                "--repeat",
                "2",
                "--target",
                "ssh",
                "--router",
                "http://127.0.0.1:18000",
                "--format",
                "json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["data"]["requests"] == 2


def test_fleet_ask_kubernetes_uses_port_forward():
    seen: list[str] = []

    @contextmanager
    def fake_forward(namespace: str, pod: str, port: int):
        seen.append(f"{namespace}/{pod}:{port}")
        yield "http://127.0.0.1:19999"

    result = fleet_ask.ask_kubernetes(
        "demo",
        prompt="hi",
        forward=fake_forward,
        runner=lambda url: {"status": "answered", "router": url, "reply": "ok"},
    )
    assert seen == ["demo/router-0:8000"]
    assert result["router"] == "http://127.0.0.1:19999"


def test_fleet_ask_local_delegates_to_dev_ask(tmp_path: Path, monkeypatch, capsys):
    from narwhal.dev import ask as dev_ask

    run_dir = tmp_path / "run-abc"
    run_dir.mkdir()
    (tmp_path / "instance.json").write_text(
        json.dumps(
            {
                "schema": "narwhal.dev-instance",
                "schema_version": 1,
                "python_executable": sys.executable,
                "router_url": "http://127.0.0.1:18000",
                "engine_count": 2,
                "start": "direct",
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "lifecycle.json").write_text(
        json.dumps({"schema_version": 1, "phase": "ready", "run": str(run_dir), "processes": []}),
        encoding="utf-8",
    )
    token_path = tmp_path / "router-token"
    token_path.write_text("a" * 64 + "\n", encoding="utf-8")
    token_path.chmod(0o600)

    monkeypatch.setattr(
        dev_ask,
        "run",
        lambda root, **kw: {
            "status": "answered",
            "reply": "local-ok",
            "ttft_s": 0.05,
            "output_tokens": 1,
            "tokens_per_second": 20.0,
            "engines": {"prefill": "p1", "decode": "d1"},
        },
    )
    code = command.main(["fleet", "ask", "hi", "--target", "local", "--run", str(tmp_path)])
    out = capsys.readouterr().out
    assert code == 0
    assert "local-ok" in out


def test_fleet_ask_requires_prompt_or_repeat(capsys):
    code = command.main(["fleet", "ask", "--target", "local"])
    assert code == 2
    assert "prompt" in capsys.readouterr().err


def test_ask_remote_probes_ready_for_primary_and_forwards_api_headers_and_timeout(monkeypatch):
    seen_paths: list[str] = []
    seen_many: dict[str, object] = {}

    class _FakeRouterClient:
        def __init__(self, urls, *, timeout_s, headers=None, sockets=None):
            assert headers == {}
            self.url = urls[1]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def read(self, path, deadline):
            seen_paths.append(path)
            return httpx.Response(200, json={"ready": True})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(fleet_ask, "RouterClient", _FakeRouterClient)
    monkeypatch.setattr(
        fleet_ask.httpx,
        "AsyncClient",
        lambda **kw: real_client(
            transport=_sse_transport(["ok"]),
            timeout=kw.get("timeout"),
            headers=kw.get("headers"),
        ),
    )

    async def fake_many(
        url, bodies, concurrency, transport, on_text=None, *, headers=None, timeout_s=300.0
    ):
        assert url == "http://127.0.0.1:18002"
        seen_many["headers"] = dict(headers or {})
        seen_many["timeout_s"] = timeout_s
        return [
            fleet_ask.dev_ask.Answer(True, text="ok", ttft_s=0.1, tpot_s=0.02, output_tokens=1)
        ], 0.1

    monkeypatch.setattr(fleet_ask.dev_ask, "_many", fake_many)
    result = asyncio.run(
        fleet_ask.ask_remote(
            ["http://127.0.0.1:18001", "http://127.0.0.1:18002"],
            prompt="hi",
            model="demo-model",
            timeout_s=45.0,
            api_headers={"Authorization": "Bearer api-key"},
        )
    )
    assert seen_paths == ["/ready"]
    assert seen_many == {"headers": {"Authorization": "Bearer api-key"}, "timeout_s": 45.0}
    assert result["router"] == "http://127.0.0.1:18002"


def test_ask_remote_forwards_authorization_header_to_chat_completions():
    seen_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization"))
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "demo-model"}]})
        if request.url.path == "/v1/chat/completions":
            if request.headers.get("authorization") != "Bearer top-secret-key":
                return httpx.Response(401, json={"error": "unauthorized"})
            body = (
                f"data: {json.dumps({'choices': [{'delta': {'content': 'hi'}}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)
        return httpx.Response(404)

    result = asyncio.run(
        fleet_ask.ask_remote(
            ["http://127.0.0.1:18000"],
            prompt="Say hi",
            api_headers={"Authorization": "Bearer top-secret-key"},
            transport=httpx.MockTransport(handler),
        )
    )
    assert result["reply"] == "hi"
    assert seen_auth == ["Bearer top-secret-key", "Bearer top-secret-key"]


def test_ask_kubernetes_fails_over_when_router_0_is_standby(monkeypatch):
    probed: list[str] = []

    @contextmanager
    def fake_forward(namespace: str, pod: str, port: int):
        yield f"http://{pod}.local:{port}"

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        probed.append(f"{host}{request.url.path}")
        if request.url.path == "/ready":
            return httpx.Response(503 if host == "router-0.local" else 200)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "demo-model"}]})
        if request.url.path == "/v1/chat/completions":
            body = (
                f"data: {json.dumps({'choices': [{'delta': {'content': 'ok'}}]})}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)
        return httpx.Response(404)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        fleet_ask.httpx,
        "AsyncClient",
        lambda **kw: real_client(
            transport=httpx.MockTransport(handler),
            timeout=kw.get("timeout"),
            headers=kw.get("headers"),
        ),
    )
    monkeypatch.setattr(
        fleet_ask.dev_ask.httpx,
        "AsyncClient",
        lambda **kw: real_client(
            transport=httpx.MockTransport(handler),
            timeout=kw.get("timeout"),
            headers=kw.get("headers"),
        ),
    )

    single = fleet_ask.ask_kubernetes("demo", prompt="hi", forward=fake_forward)
    assert single["router"].startswith("http://router-1.local:")
    assert single["reply"] == "ok"

    batch = fleet_ask.ask_kubernetes("demo", repeat=2, forward=fake_forward)
    assert batch["router"].startswith("http://router-1.local:")
    assert batch["requests"] == 2
    assert batch["failed"] == 0
    assert "router-0.local/ready" in probed
    assert "router-1.local/ready" in probed


def test_fleet_ask_ssh_uses_forwarded_router_urls_even_with_load_balancer(
    tmp_path: Path, monkeypatch
):
    from narwhal.fleet import cli as fleet_cli

    fleet_yaml = tmp_path / "narwhal-fleet.yaml"
    fleet_yaml.write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\nkind: NarwhalFleet\nspec:\n  ssh: {}\n",
        encoding="utf-8",
    )
    seen: dict[str, object] = {}

    monkeypatch.setattr(
        fleet_cli,
        "_loaded",
        lambda args: {
            "NARWHAL_LOAD_BALANCER_URL": "http://192.0.2.13:8080",
            "NARWHAL_ROUTER_URL": "http://192.0.2.11:8000",
            "NARWHAL_STANDBY_ROUTER_URL": "http://192.0.2.12:8000",
            "NARWHAL_ENGINE_MODEL_NAME": "demo-model",
        },
    )

    @contextmanager
    def fake_forwarded(env, logs):
        yield type(
            "Reach",
            (),
            {
                "sockets": {
                    "http://192.0.2.11:8000": tmp_path / "r0.sock",
                    "http://192.0.2.12:8000": tmp_path / "r1.sock",
                }
            },
        )()

    async def fake_ask_remote(urls, **kwargs):
        seen["urls"] = list(urls)
        seen["sockets"] = dict(kwargs.get("sockets") or {})
        return {
            "status": "answered",
            "router": urls[0],
            "model": "demo-model",
            "reply": "ok",
            "ttft_s": 0.1,
            "output_tokens": 1,
            "tokens_per_second": 10.0,
            "engines": {"prefill": None, "decode": None},
        }

    monkeypatch.setattr(fleet_cli, "forwarded", fake_forwarded)
    monkeypatch.setattr(fleet_ask, "ask_remote", fake_ask_remote)
    assert command.main(["fleet", "ask", "hi", "--fleet", str(fleet_yaml), "--format", "json"]) == 0
    assert seen["urls"] == ["http://192.0.2.11:8000", "http://192.0.2.12:8000"]
    assert all(url in seen["sockets"] for url in seen["urls"])


def test_ask_kubernetes_defaults_to_svc_haproxy_and_uses_narwhal_kubectl(monkeypatch):
    seen_calls: list[tuple[str, str, int, str]] = []

    @contextmanager
    def fake_pf(namespace: str, target: str, port: int, *, kubectl: str = "kubectl"):
        seen_calls.append((namespace, target, port, kubectl))
        yield "http://127.0.0.1:18999"

    monkeypatch.setenv("NARWHAL_KUBECTL", "/custom/kubectl")
    monkeypatch.setattr(fleet_ask, "kubernetes_port_forward", fake_pf)
    result = fleet_ask.ask_kubernetes(
        "narwhal-e2e",
        prompt="hi",
        runner=lambda url: {"status": "answered", "router": url, "reply": "ok"},
    )
    assert result["reply"] == "ok"
    assert seen_calls == [("narwhal-e2e", "svc/haproxy", 8000, "/custom/kubectl")]


def test_ask_remote_streams_reasoning_and_attaches_control_token_without_overwriting_api_key():
    seen_headers: list[dict[str, str]] = []
    reasoning_pieces: list[str] = []
    text_pieces: list[str] = []
    router_token = "ab" * 32

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "reasoning-model"}]})
        if request.url.path == "/v1/chat/completions":
            seen_headers.append({k.lower(): v for k, v in request.headers.items()})
            events = [
                {"choices": [{"delta": {"reasoning_content": "Step 1. "}}]},
                {"choices": [{"delta": {"reasoning_content": "Step 2."}}]},
                {"choices": [{"delta": {"content": "Answer: "}}]},
                {"choices": [{"delta": {"content": "42"}}]},
                {
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 128,
                        "completion_tokens": 4,
                        "completion_tokens_details": {"reasoning_tokens": 2},
                    },
                    "narwhal": {
                        "engines": {"prefill": "prefill-0", "decode": "decode-1"},
                        "prefix_cache": {
                            "cached_tokens": 64,
                            "prompt_tokens": 128,
                            "hit_rate": 0.5,
                        },
                    },
                },
            ]
            body = "".join(f"data: {json.dumps(ev)}\n\n" for ev in events) + "data: [DONE]\n\n"
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)
        return httpx.Response(404)

    result = asyncio.run(
        fleet_ask.ask_remote(
            ["http://127.0.0.1:18000"],
            prompt="Compute 6*7",
            api_headers={"Authorization": "Bearer public-api-key"},
            control_headers={"Authorization": f"Bearer {router_token}"},
            transport=httpx.MockTransport(handler),
            on_text=text_pieces.append,
            on_reasoning=reasoning_pieces.append,
        )
    )

    assert seen_headers == [
        {
            "host": "127.0.0.1:18000",
            "accept": "*/*",
            "accept-encoding": "gzip, deflate",
            "connection": "keep-alive",
            "user-agent": seen_headers[0]["user-agent"],
            "content-length": seen_headers[0]["content-length"],
            "content-type": "application/json",
            "authorization": "Bearer public-api-key",
            "x-narwhal-control-token": router_token,
        }
    ]
    assert reasoning_pieces == ["Step 1. ", "Step 2."]
    assert text_pieces == ["Answer: ", "42"]
    assert result["reply"] == "Answer: 42"
    assert result["reasoning"] == "Step 1. Step 2."
    assert result["reasoning_tokens"] == 2
    assert result["engines"] == {"prefill": "prefill-0", "decode": "decode-1"}
    assert result["prefix_cache"] == {
        "cached_tokens": 64,
        "prompt_tokens": 128,
        "hit_rate": 0.5,
    }


def test_ask_remote_extracts_non_streaming_message_reasoning_and_attribution():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "reasoning_content": "Checked cache.",
                                "content": "Ready.",
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 40, "completion_tokens": 3},
                    "narwhal": {
                        "engines": {"prefill": "p1", "decode": "d2"},
                        "prefix_cache": {
                            "cached_tokens": 20,
                            "prompt_tokens": 40,
                            "hit_rate": 0.5,
                        },
                    },
                },
            )
        return httpx.Response(404)

    result = asyncio.run(
        fleet_ask.ask_remote(
            ["http://127.0.0.1:18000"],
            prompt="Status?",
            model="demo-model",
            transport=httpx.MockTransport(handler),
        )
    )

    assert result["reply"] == "Ready."
    assert result["reasoning"] == "Checked cache."
    assert result["engines"] == {"prefill": "p1", "decode": "d2"}
    assert result["prefix_cache"]["hit_rate"] == 0.5


def test_ask_kubernetes_sends_k8s_router_token_and_populates_engines(monkeypatch):
    router_token = "ef" * 32
    seen_control: list[str | None] = []

    @contextmanager
    def fake_forward(namespace: str, pod: str, port: int):
        yield f"http://{pod}.local:{port}"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ready":
            return httpx.Response(200)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "demo-model"}]})
        if request.url.path == "/v1/chat/completions":
            seen_control.append(request.headers.get("x-narwhal-control-token"))
            chunk = {
                "choices": [{"delta": {"content": "k8s-ok"}}],
                "narwhal": {
                    "engines": {"prefill": "k8s-p0", "decode": "k8s-d0"},
                    "prefix_cache": {"cached_tokens": 16, "prompt_tokens": 32, "hit_rate": 0.5},
                },
            }
            body = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n"
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)
        return httpx.Response(404)

    real_client = httpx.AsyncClient
    for target_mod in (fleet_ask.httpx, fleet_ask.dev_ask.httpx):
        monkeypatch.setattr(
            target_mod,
            "AsyncClient",
            lambda **kw: real_client(
                transport=httpx.MockTransport(handler),
                timeout=kw.get("timeout"),
                headers=kw.get("headers"),
            ),
        )

    result = fleet_ask.ask_kubernetes(
        "prod-ns",
        prompt="hello",
        forward=fake_forward,
        token_reader=lambda ns: router_token if ns == "prod-ns" else "",
    )

    assert seen_control == [router_token]
    assert result["engines"] == {"prefill": "k8s-p0", "decode": "k8s-d0"}
    assert result["prefix_cache"] == {"cached_tokens": 16, "prompt_tokens": 32, "hit_rate": 0.5}


def test_fleet_ask_tty_renders_reasoning_and_markdown_without_right_borders_and_raw_disables_it(
    monkeypatch, capsys
):
    markdown_reply = (
        "Here is **bold** code:\n\n```python\ndef greet() -> str:\n    return 'hi'\n```"
    )

    async def fake_ask_remote(urls, **kwargs):
        if kwargs.get("on_reasoning"):
            kwargs["on_reasoning"]("First check types.\n")
            kwargs["on_reasoning"]("Then format code.")
        if kwargs.get("on_text"):
            kwargs["on_text"](markdown_reply)
        return {
            "status": "answered",
            "router": urls[0],
            "model": "demo-model",
            "reply": markdown_reply,
            "reasoning": "First check types.\nThen format code.",
            "reasoning_tokens": 14,
            "reasoning_seconds": 1.8,
            "ttft_s": 0.08,
            "output_tokens": 18,
            "tokens_per_second": 55.0,
            "engines": {"prefill": "p0", "decode": "d0"},
            "prefix_cache": {"cached_tokens": 64, "prompt_tokens": 128, "hit_rate": 0.5},
        }

    monkeypatch.setattr(fleet_ask, "ask_remote", fake_ask_remote)
    monkeypatch.setenv("TERM", "xterm-256color")

    code_tty = command.main(
        [
            "--color",
            "always",
            "fleet",
            "ask",
            "Write greet",
            "--target",
            "ssh",
            "--router",
            "http://127.0.0.1:18000",
        ]
    )
    import re

    tty_out = capsys.readouterr().out
    tty_plain = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", tty_out)
    assert code_tty == 0
    assert "⎿" in tty_plain
    assert "Thought for 1.8 s (14 tokens)" in tty_plain
    assert "def greet() -> str:" in tty_plain
    assert "cache 64/128 (50%)" in tty_plain
    assert "\x1b[" in tty_out
    assert not any(ch in tty_plain for ch in ("┐", "┘", "┤", "╮", "╯"))

    code_raw = command.main(
        [
            "--color",
            "always",
            "fleet",
            "ask",
            "--raw",
            "Write greet",
            "--target",
            "ssh",
            "--router",
            "http://127.0.0.1:18000",
        ]
    )
    raw_out = capsys.readouterr().out
    assert code_raw == 0
    assert "**bold**" in raw_out
    assert "```python" in raw_out
    assert "⎿" not in raw_out
    assert "\x1b[" not in raw_out


def test_fleet_ask_repl_multiturn_history_slash_commands_and_ctrl_o():
    import io

    from rich.console import Console

    from narwhal.dev import cli as dev_cli
    from narwhal.fleet import explain as fleet_explain
    from narwhal.terminal.ask_stream import run_chat_repl
    from narwhal.terminal.keys import KeyStream

    sent_calls: list[tuple[list[dict[str, str]], int]] = []
    state_payload = {
        "pools": {"prefill": ["p0", "p1"], "decode": ["d0", "d1"]},
        "ha": {"role": "active", "epoch": 4, "holder": "r0", "blocked": False},
        "min_prefill": 1,
        "min_decode": 1,
        "control": {
            "advisory": False,
            "decisions": 2,
            "flips": 1,
            "flips_refused": 0,
            "flip_inflight": False,
            "last_decision": {
                "result": "applied",
                "applied": True,
                "by": "reactive",
                "current_prefill": 1,
                "current_decode": 3,
                "prefill": 2,
                "decode": 2,
                "reason": "sustained prefill demand",
                "projected_ttft_s": 0.48,
                "candidate_projected_ttft_s": 0.22,
                "projected_ttft_improvement_s": 0.26,
                "current_decode_ratio": 0.55,
                "candidate_decode_ratio": 0.78,
                "decode_capacity_safe": True,
                "role_floors_safe": True,
                "source_pressure_safe": True,
                "evidence_blocked_gate": None,
            },
        },
        "flips": [{"iid": "p1", "to": "prefill"}],
    }

    def send_turn(messages, max_tokens, on_text, on_reasoning):
        sent_calls.append(([dict(m) for m in messages], max_tokens))
        turn_no = len(sent_calls)
        if on_reasoning is not None:
            on_reasoning(f"Internal thought {turn_no} line A\nInternal thought {turn_no} line B")
        reply = f"Reply {turn_no}"
        if on_text is not None:
            on_text(reply)
        return {
            "status": "answered",
            "reply": reply,
            "reasoning": f"Internal thought {turn_no} line A\nInternal thought {turn_no} line B",
            "reasoning_tokens": 9,
            "reasoning_seconds": 1.4,
            "ttft_s": 0.05,
            "output_tokens": 4,
            "tokens_per_second": 80.0,
            "engines": {"prefill": "p0", "decode": "d1"},
            "prefix_cache": {"cached_tokens": 32, "prompt_tokens": 64, "hit_rate": 0.5},
        }

    script: list[str | None] = [
        *list("/system Be concise."),
        "ENTER",
        *list("/system"),
        "ENTER",
        *list("Hello model"),
        "ENTER",
        None,
        None,
        "\x0f",
        "\x0f",
        *list("/max-tokens"),
        "ENTER",
        *list("/max-tokens invalid"),
        "ENTER",
        *list("/max-tokens 0"),
        "ENTER",
        *list("/max-tokens 64"),
        "ENTER",
        *list("Follow up"),
        "ENTER",
        *list("/split"),
        "ENTER",
        *list("/explain"),
        "ENTER",
        *list("/clear"),
        "ENTER",
        *list("/system clear"),
        "ENTER",
        *list("Fresh start"),
        "ENTER",
        *list("/exit"),
        "ENTER",
    ]
    out = io.StringIO()
    console = Console(file=out, width=96, no_color=True, color_system=None)

    exit_code = run_chat_repl(
        send_turn=send_turn,
        print_footer=lambda res, st: dev_cli.print_ask_footer(res, st, raw=True, file=out),
        fetch_state=lambda: ("http://127.0.0.1:18000", state_payload, None),
        explain_builder=lambda doc, url: fleet_explain.build_explanation(
            doc, router=url, target="ssh"
        ),
        max_tokens=128,
        title="narwhal fleet ask",
        console=console,
        keys=KeyStream(script),
        stdout=out,
    )

    rendered = out.getvalue()
    assert exit_code == 0
    assert len(sent_calls) == 3
    assert sent_calls[0] == (
        [
            {"role": "system", "content": "Be concise."},
            {"role": "user", "content": "Hello model"},
        ],
        128,
    )
    assert sent_calls[1] == (
        [
            {"role": "system", "content": "Be concise."},
            {"role": "user", "content": "Hello model"},
            {"role": "assistant", "content": "Reply 1"},
            {"role": "user", "content": "Follow up"},
        ],
        64,
    )
    assert all("reasoning_content" not in msg for msgs, _ in sent_calls for msg in msgs)
    assert sent_calls[2] == ([{"role": "user", "content": "Fresh start"}], 64)
    assert "System prompt: Be concise." in rendered
    assert "│ Internal thought 1 line A" in rendered
    assert "Ctrl+O to collapse" in rendered
    assert "max_tokens must be a positive integer" in rendered
    assert "max_tokens: 64" in rendered
    assert "[2 prefill][2 decode]" in rendered
    assert "32/64 (50%)" in rendered
    assert "sustained prefill demand" in rendered
    assert "Cleared conversation history" in rendered
    assert "System prompt cleared." in rendered
    assert not any(ch in rendered for ch in ("┐", "┘", "┤", "╮", "╯"))


def test_fleet_ask_repl_explain_without_control_token_prints_diagnostic():
    import io

    from rich.console import Console

    from narwhal.terminal.ask_stream import run_chat_repl
    from narwhal.terminal.keys import KeyStream

    out = io.StringIO()
    console = Console(file=out, width=88, no_color=True, color_system=None)
    code = run_chat_repl(
        send_turn=lambda *_: {},
        print_footer=lambda *_: None,
        fetch_state=lambda: (
            "http://127.0.0.1:18000",
            None,
            "set NARWHAL_ROUTER_TOKEN to read /narwhal/state",
        ),
        explain_builder=lambda doc, url: {},
        console=console,
        keys=KeyStream([*list("/explain"), "ENTER", "\x04"]),
        stdout=out,
    )

    rendered = out.getvalue()
    assert code == 0
    assert "Controller explanation unavailable: set NARWHAL_ROUTER_TOKEN" in rendered


def test_fleet_ask_repl_ctrl_c_cancels_inflight_turn_and_exits_130_at_prompt():
    import io

    from rich.console import Console

    from narwhal.terminal.ask_stream import run_chat_repl
    from narwhal.terminal.keys import KeyStream

    calls: list[list[dict[str, str]]] = []

    def send_turn(messages, max_tokens, on_text, on_reasoning):
        calls.append([dict(m) for m in messages])
        if len(calls) == 1 and on_text is not None:
            on_text("Partial...")
        elif on_text is not None:
            on_text("Completed second")
        return {"status": "answered", "reply": "Completed second", "engines": {}}

    out = io.StringIO()
    console = Console(file=out, width=80, no_color=True, color_system=None)
    code = run_chat_repl(
        send_turn=send_turn,
        print_footer=lambda *_: None,
        console=console,
        keys=KeyStream(
            [
                *list("Cancel me"),
                "ENTER",
                "\x03",
                *list("Keep going"),
                "ENTER",
                None,
                "\x03",
            ]
        ),
        stdout=out,
    )

    assert code == 130
    assert calls == [
        [{"role": "user", "content": "Cancel me"}],
        [{"role": "user", "content": "Keep going"}],
    ]
    assert "Interrupted." in out.getvalue()


def test_fleet_ask_zero_prompt_json_exits_2_even_on_tty(monkeypatch, capsys):
    import io

    class _Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", _Tty())
    code = command.main(
        [
            "--format",
            "json",
            "fleet",
            "ask",
            "--target",
            "ssh",
            "--router",
            "http://127.0.0.1:18000",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["status"] == "invalid_input"


def test_ask_repl_eof_wide_utf8_paste_and_delta_reasoning():
    import io
    import os

    from rich.console import Console

    from narwhal.dev import ask as dev_ask
    from narwhal.terminal.ask_stream import run_chat_repl
    from narwhal.terminal.keys import PASTE_PREFIX, KeyStream, PosixKeyReader

    text, thought, has_out = dev_ask._pieces(
        {"choices": [{"delta": {"reasoning": "step-by-step", "content": "42"}}]}
    )
    assert (text, thought, has_out) == ("42", "step-by-step", True)

    out_nonempty = io.StringIO()
    con_nonempty = Console(file=out_nonempty, width=80, no_color=True, color_system=None)
    assert (
        run_chat_repl(
            send_turn=lambda *_: {},
            print_footer=lambda *_: None,
            console=con_nonempty,
            keys=KeyStream(["h", "i"]),
            stdout=out_nonempty,
        )
        == 0
    )

    r_fd, w_fd = os.pipe()
    os.write(w_fd, b"partial")
    os.close(w_fd)
    with os.fdopen(r_fd, "r", encoding="utf-8") as pipe_in:
        out_posix = io.StringIO()
        con_posix = Console(file=out_posix, width=80, no_color=True, color_system=None)
        assert (
            run_chat_repl(
                send_turn=lambda *_: {},
                print_footer=lambda *_: None,
                console=con_posix,
                keys=PosixKeyReader(pipe_in),
                stdout=out_posix,
            )
            == 0
        )

    sent: list[str] = []

    def capture_turn(messages, _max_tokens, _on_text, _on_reasoning):
        sent.append(messages[-1]["content"])
        return {"status": "answered", "reply": "ok", "engines": {}}

    out_edit = io.StringIO()
    con_edit = Console(file=out_edit, width=80, no_color=True, color_system=None)
    assert (
        run_chat_repl(
            send_turn=capture_turn,
            print_footer=lambda *_: None,
            console=con_edit,
            keys=KeyStream(
                [
                    "日",
                    "本",
                    "LEFT",
                    f"{PASTE_PREFIX}A\r\n\x1b[31mB\x07\tC",
                    "ENTER",
                ]
            ),
            stdout=out_edit,
        )
        == 0
    )
    assert sent == ["日A [31mB C本"]
    assert "\x1b[2D" in out_edit.getvalue()
    assert "\x07" not in out_edit.getvalue()
    assert "\x1b[31m" not in out_edit.getvalue()
