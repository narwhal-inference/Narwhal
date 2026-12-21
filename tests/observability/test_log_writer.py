"""Tests for the log handlers that write from a thread."""

from __future__ import annotations

import logging
import threading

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


class RaisingHandler(logging.Handler):
    """Handler that fails on the writer thread like a broken filter or custom handler."""

    def emit(self, record: logging.LogRecord) -> None:
        """Raise for every record."""
        raise RuntimeError("handler failed")


class UnreportableHandler(RaisingHandler):
    """Raising handler whose error reporting also raises."""

    def handleError(self, record: logging.LogRecord) -> None:
        """Raise again from the error path."""
        raise RuntimeError("error reporting failed")


def test_a_raising_handler_does_not_stop_later_records():
    logger = logging.getLogger("narwhal.test.raising")
    logger.propagate = False
    healthy = BlockedHandler()
    healthy.writable.set()
    logger.handlers = [RaisingHandler(), healthy]
    writer = defer_handlers([logger])

    logger.warning("first")
    logger.warning("second")
    writer.stop()

    assert healthy.messages == ["first", "second"]
    assert isinstance(logger.handlers[0], RaisingHandler)


def test_a_raising_error_path_does_not_stop_later_records():
    logger = logging.getLogger("narwhal.test.unreportable")
    logger.propagate = False
    healthy = BlockedHandler()
    healthy.writable.set()
    logger.handlers = [UnreportableHandler(), healthy]
    writer = defer_handlers([logger])

    logger.warning("first")
    logger.warning("second")
    writer.stop()

    assert healthy.messages == ["first", "second"]
