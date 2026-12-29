"""Single-prompt streaming and repeated requests for `narwhal fleet ask`."""

from __future__ import annotations

import asyncio
import os
import shutil
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx

from ..deployment.kubernetes.objects import HAPROXY, HAPROXY_PORT, ROUTER_PODS
from ..dev import ask as dev_ask
from .explain import kubernetes_port_forward
from .routers import NoController, RouterClient

API_KEY_ENV = "NARWHAL_API_KEY"
DEFAULT_MAX_TOKENS = 128
DEFAULT_TIMEOUT_S = dev_ask.REQUEST_TIMEOUT_S


def _auth_headers(env: Mapping[str, str]) -> dict[str, str]:
    """Build the bearer `Authorization` header from `NARWHAL_API_KEY` in `env`."""
    api_key = env.get(API_KEY_ENV, "").strip()
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


async def _discover_model(
    client: httpx.AsyncClient,
    url: str,
) -> str:
    """Fetch `/v1/models` from `url` and return the first listed model ID."""
    response = await client.get(url.rstrip("/") + "/v1/models")
    response.raise_for_status()
    items = response.json().get("data") or []
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]:
            return str(item["id"])
    raise ValueError(f"no model listed at {url}/v1/models")


async def ask_remote(
    urls: Sequence[str],
    *,
    prompt: str | None = None,
    repeat: int | None = None,
    concurrency: int = 1,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    model: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    api_headers: Mapping[str, str] | None = None,
    control_headers: Mapping[str, str] | None = None,
    sockets: Mapping[str, Path] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    on_text: Callable[[str], None] | None = None,
    require_ready: bool = False,
) -> dict[str, Any]:
    """Send one prompt or repeated requests to a remote router URL or Unix socket."""
    if prompt is None and repeat is None:
        raise ValueError("give a prompt, --repeat for the built-in prompts, or both")
    if (repeat is not None and repeat < 1) or concurrency < 1 or max_tokens < 1:
        raise ValueError("--repeat, --concurrency and --max-tokens must be positive")
    active_url = urls[0].rstrip("/")
    headers = dict(api_headers or {})
    if len(urls) > 1 and transport is None:
        probe_timeout = min(timeout_s, 10.0)
        async with RouterClient(
            urls,
            timeout_s=probe_timeout,
            headers={},
            sockets=sockets,
        ) as router:
            response = await router.read("/ready", time.monotonic() + probe_timeout)
            if response.status_code != 200:
                raise NoController(f"no router is ready (HTTP {response.status_code})")
            active_url = router.url
    client_transport = transport
    if client_transport is None and sockets and active_url in sockets:
        client_transport = httpx.AsyncHTTPTransport(uds=os.fspath(sockets[active_url]))
    resolved_model = model
    async with httpx.AsyncClient(
        timeout=timeout_s,
        headers=headers,
        transport=client_transport,
        trust_env=False,
        limits=httpx.Limits(max_connections=max(1, concurrency)),
    ) as client:
        if require_ready:
            ready = await client.get(active_url + "/ready", timeout=min(timeout_s, 10.0))
            if ready.status_code != 200:
                raise NoController(f"{active_url} is not ready (HTTP {ready.status_code})")
        if not resolved_model:
            resolved_model = await _discover_model(client, active_url)
    extra: dict[str, Any] = {"temperature": 0} if repeat is None else {}
    prompts = (
        [prompt or ""]
        if repeat is None
        else [prompt or dev_ask.PROMPTS[i % len(dev_ask.PROMPTS)] for i in range(repeat)]
    )
    bodies = [dev_ask._body(resolved_model, text, max_tokens, extra) for text in prompts]
    callback = on_text if repeat is None else None
    answers, seconds = await dev_ask._many(
        active_url,
        bodies,
        concurrency,
        client_transport,
        on_text=callback,
        headers=headers,
        timeout_s=timeout_s,
    )
    if repeat is None:
        answer = answers[0]
        if not answer.ok:
            raise RuntimeError(f"the request failed: {answer.error}")
        return {
            "status": "answered",
            "router": active_url,
            "model": resolved_model,
            "reply": answer.text,
            "ttft_s": dev_ask._round(answer.ttft_s, 4),
            "output_tokens": answer.output_tokens,
            "tokens_per_second": dev_ask._round(
                None if not answer.tpot_s else 1 / answer.tpot_s, 1
            ),
            "engines": {"prefill": None, "decode": None},
        }
    served = [answer for answer in answers if answer.ok]
    failed = len(answers) - len(served)
    counts = [answer.output_tokens for answer in served if answer.output_tokens is not None]
    return {
        "status": "completed",
        "router": active_url,
        "model": resolved_model,
        "requests": len(answers),
        "failed": failed,
        "concurrency": concurrency,
        "seconds": round(seconds, 4),
        "requests_per_second": dev_ask._round(len(served) / seconds if seconds > 0 else None, 2),
        "output_tokens_per_second": dev_ask._round(
            sum(counts) / seconds if seconds > 0 and counts else None, 1
        ),
        "ttft_s": dev_ask._spread([a.ttft_s for a in served if a.ttft_s is not None]),
        "tpot_s": dev_ask._spread([a.tpot_s for a in served if a.tpot_s is not None]),
        "errors": [answer.error for answer in answers if not answer.ok][:10],
    }


def ask_kubernetes(
    namespace: str,
    *,
    prompt: str | None = None,
    repeat: int | None = None,
    concurrency: int = 1,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    api_headers: Mapping[str, str] | None = None,
    forward: Callable[[str, str, int], Any] | None = None,
    runner: Callable[..., dict[str, Any]] | None = None,
    on_text: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Send one or more prompts to a Kubernetes fleet through a temporary port-forward."""
    binary = os.environ.get("NARWHAL_KUBECTL") or shutil.which("kubectl") or "kubectl"
    if forward is not None:
        open_forward = forward
        targets: Sequence[str] = ROUTER_PODS
    else:

        def open_forward(ns: str, target: str, port: int) -> Any:
            return kubernetes_port_forward(ns, target, port, kubectl=binary)

        targets = (f"svc/{HAPROXY}", *ROUTER_PODS)
    last_error: Exception | None = None
    for target in targets:
        try:
            with open_forward(namespace, target, HAPROXY_PORT) as url:
                if runner is not None:
                    return runner(url)
                return asyncio.run(
                    ask_remote(
                        [url],
                        prompt=prompt,
                        repeat=repeat,
                        concurrency=concurrency,
                        max_tokens=max_tokens,
                        timeout_s=timeout_s,
                        api_headers=api_headers,
                        on_text=on_text,
                        require_ready=True,
                    )
                )
        except (NoController, OSError, TimeoutError, httpx.HTTPError) as exc:
            last_error = exc
    raise RuntimeError(f"cannot reach router in namespace {namespace}: {last_error}")


def api_headers_from(env: Mapping[str, str]) -> dict[str, str]:
    """Return bearer `Authorization` headers when `NARWHAL_API_KEY` is set in `env`."""
    return _auth_headers(env)
