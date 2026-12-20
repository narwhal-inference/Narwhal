"""Atheris fuzzer for the router's completion request body parser."""

# Atheris installs only on some interpreters, so `main` imports it lazily.

from __future__ import annotations

import asyncio
import json
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from starlette.requests import Request

from narwhal import backends
from narwhal.serving.app import _completion_body
from narwhal.serving.policy import ServingPolicy

if TYPE_CHECKING:
    from starlette.types import Message

    from narwhal.serving.router.routing import NarwhalRouter

PATHS = ("/v1/completions", "/v1/chat/completions")


class UnexpectedOutcome(Exception):
    """Parser result that is neither an accepted body nor a 4xx refusal."""


def _routers() -> dict[str, NarwhalRouter]:
    # The parser reads only the body limit and the engine dialect from the router.
    if not backends.names():
        raise RuntimeError("no backend is installed: install the project with its entry points")
    return {
        name: cast(
            "NarwhalRouter",
            SimpleNamespace(
                cfg=SimpleNamespace(serving=ServingPolicy()),
                engines=SimpleNamespace(dialect=backends.load(name).dialect),
            ),
        )
        for name in backends.names()
    }


def _request(path: str, body: bytes) -> Request:
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {"type": "http", "method": "POST", "path": path, "headers": [], "query_string": b""}
    return Request(scope, receive)


def _encoded(body: dict[str, Any]) -> bytes:
    # narwhal.engines.wire encodes a body this way before it sends it to an engine.
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


async def _check(body: bytes, routers: dict[str, NarwhalRouter]) -> None:
    for name, router in routers.items():
        for path in PATHS:
            where = f"{path} with the {name} dialect"
            try:
                parsed = await _completion_body(router, _request(path, body))
                if isinstance(parsed, dict):
                    _encoded(parsed)
                    continue
            except Exception as exc:
                raise UnexpectedOutcome(f"{where} raised {exc!r}") from exc
            if not 400 <= parsed.status_code < 500:
                raise UnexpectedOutcome(f"{where} answered {parsed.status_code}")


def check(body: bytes) -> None:
    """Raise UnexpectedOutcome unless every parser accepts or refuses the body with a 4xx status."""
    asyncio.run(_check(body, _routers()))


def main() -> None:
    """Fuzz the parser with Atheris, with the libFuzzer options and corpus of the command line."""
    import atheris

    routers = _routers()
    runner = asyncio.Runner()
    atheris.instrument_all()
    atheris.Setup(sys.argv, lambda body: runner.run(_check(body, routers)))
    atheris.Fuzz()


if __name__ == "__main__":
    main()
