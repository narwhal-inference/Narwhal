"""Tests for the log handlers that write from a thread."""

from __future__ import annotations

import logging
import threading

import pytest

from narwhal.observability.log_writer import DeferredHandler, defer_handlers


class BlockedHandler(logging.Handler):
    """Handler whose writes wait until the test releases them, as a full pipe does."""

    def __init__(self) -> None:
        super().__init__()
        self.writable = threading.Event()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Wait for the release, then keep the message."""
        self.writable.wait()
        self.messages.append(record.getMessage())


class FailingHandler(logging.Handler):
    """Handler that raises on emit or handleError and records handled errors."""

    def __init__(self, *, fail_emit: bool = True, fail_error: bool = False) -> None:
        super().__init__()
        self.fail_emit = fail_emit
        self.fail_error = fail_error
        self.errors: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Raise when configured to fail on emit."""
        if self.fail_emit:
            raise RuntimeError("emit failed")

    def handleError(self, record: logging.LogRecord) -> None:
        """Record the failed message, or raise when configured to fail."""
        self.errors.append(record.getMessage())
        if self.fail_error:
            raise OSError("stderr closed")


def test_a_logging_call_returns_while_the_handler_cannot_write():
    logger = logging.getLogger("narwhal.test.blocked")
    logger.propagate = False
    target = BlockedHandler()
    logger.handlers = [target]
    writer = defer_handlers([logger])

    logger.warning("first %s", 1)
    logger.warning("second %s", 2)
    assert target.messages == []

    target.writable.set()
    writer.stop()

    assert target.messages == ["first 1", "second 2"]
    assert logger.handlers == [target]


def test_stop_gives_the_loggers_their_handlers_back_and_runs_once():
    logger = logging.getLogger("narwhal.test.restored")
    logger.propagate = False
    target = BlockedHandler()
    target.writable.set()
    logger.handlers = [target]
    writer = defer_handlers([logger])
    assert isinstance(logger.handlers[0], DeferredHandler)

    writer.stop()
    writer.stop()
    logger.warning("after stop")

    assert logger.handlers == [target]
    assert target.messages == ["after stop"]


def _broken_filter(record: logging.LogRecord) -> bool:
    raise ValueError(f"bad record: {record.getMessage()}")


@pytest.mark.parametrize("mode", ["handler", "filter", "handle_error"])
def test_drain_continues_after_handler_or_filter_raises(mode: str) -> None:
    logger = logging.getLogger(f"narwhal.test.raising.{mode}")
    logger.propagate = False
    failing = FailingHandler(
        fail_emit=mode != "filter",
        fail_error=mode == "handle_error",
    )
    if mode == "filter":
        failing.addFilter(_broken_filter)
    healthy = BlockedHandler()
    healthy.writable.set()
    logger.handlers = [failing, healthy]
    writer = defer_handlers([logger])

    logger.warning("first")
    logger.warning("second")
    writer.stop()

    assert not writer._thread.is_alive()
    assert writer._records.empty()
    assert healthy.messages == ["first", "second"]
    assert failing.errors == ["first", "second"]
    assert logger.handlers == [failing, healthy]
