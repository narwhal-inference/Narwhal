"""Fixtures for the app tests: router answers, fleet sources and a stand-in for Node."""

from __future__ import annotations

import dataclasses
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from narwhal.app import host
from narwhal.app.fleets import Board, Source

TOKEN = "ab" * 32
ASK = ("fleet", "ask", "--target", "local", "--run", "/runs/a")


def answer(
    served: float = 10, prefill: tuple[str, ...] = ("n1",), **state: Any
) -> tuple[dict[str, Any], str]:
    """Router state and metrics of a fleet with one decode engine."""
    return (
        {"pools": {"prefill": list(prefill), "decode": ["n9"]}, **state},
        f"narwhal_served_total {served}\nnarwhal_output_tokens_total {served * 10}\n",
    )


class Scripted:
    """Connection that gives prepared answers and signals its use."""

    paced = False

    def __init__(self, *answers: Any, repeat: bool = False) -> None:
        self.answers, self.repeat = list(answers), repeat
        self.about: dict[str, Any] = {}
        self.asked, self.closed = threading.Event(), threading.Event()

    def fetch(self) -> tuple[dict[str, Any], str]:
        """Give or raise the next answer."""
        self.asked.set()
        found = self.answers[0] if self.repeat else self.answers.pop(0)
        if isinstance(found, Exception):
            raise found
        return found

    def close(self) -> None:
        """Signal that the connection closed."""
        self.closed.set()


@pytest.fixture
def source() -> Callable[..., Source]:
    """Build a fleet source with a router token."""

    def build(name: str = "a", tokens: tuple[str, ...] = (TOKEN,), port: int = 1) -> Source:
        return Source(name, f"/runs/{name}", f"http://127.0.0.1:{port}", tokens, "tiny", 8)

    return build


@pytest.fixture
def stand_in(tmp_path: Path) -> Callable[[str], Path]:
    """Write an executable that takes the place of Node and runs Python code."""

    def write(code: str) -> Path:
        path = tmp_path / "node"
        path.write_text(
            f"#!{sys.executable} -S\nimport json, os, sys\n"
            "reads = os.fdopen(int(os.environ['NARWHAL_APP_IN']))\n"
            "writes = os.fdopen(int(os.environ['NARWHAL_APP_OUT']), 'w', buffering=1)\n" + code
        )
        path.chmod(0o755)
        return path

    return write


@pytest.fixture
def with_fleet(source: Callable[..., Source], monkeypatch: pytest.MonkeyPatch) -> Any:
    """Host of an app that follows one fleet, and the commands that it ran."""
    line = Scripted(answer(), repeat=True)
    src = dataclasses.replace(source(), reach=ASK[2:])
    board = Board(lambda: [src], connect=lambda _: line)
    board.refresh()
    assert line.asked.wait(5)
    tracker = board.tracker(src.location)
    assert tracker is not None
    assert tracker.poll()
    ran: list[Any] = []
    monkeypatch.setattr(host.Host, "_call", lambda _, argv: ran.append(argv) or 0)
    monkeypatch.setattr("builtins.input", lambda *_: "")
    yield host.Host(None, board), ran  # type: ignore[arg-type]
    board.stop()
