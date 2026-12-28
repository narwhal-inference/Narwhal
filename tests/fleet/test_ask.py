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
