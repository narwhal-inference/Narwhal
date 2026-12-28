"""Log handlers that move output I/O to a background thread."""

from __future__ import annotations

import contextlib
import logging
import queue
import threading
from collections.abc import Iterable

STOP_TIMEOUT_S = 5.0


class DeferredHandler(logging.Handler):
    """Log handler that queues each record for a target handler on the writer thread."""

    def __init__(self, target: logging.Handler, writer: LogWriter) -> None:
        super().__init__(target.level)
        self.target = target
        self.writer = writer

    def emit(self, record: logging.LogRecord) -> None:
        """Queue the record for the target handler."""
        self.writer.put(self.target, record)


class LogWriter:
    """Writer thread that delivers deferred log records in queue order."""

    def __init__(self, loggers: Iterable[logging.Logger]) -> None:
        self._records: queue.SimpleQueue[tuple[logging.Handler, logging.LogRecord] | None] = (
            queue.SimpleQueue()
        )
        self._thread = threading.Thread(target=self._drain, name="log-writer", daemon=True)
        self._loggers = list(loggers)
        self._thread.start()
        for logger in self._loggers:
            logger.handlers = [DeferredHandler(handler, self) for handler in logger.handlers]

    def put(self, handler: logging.Handler, record: logging.LogRecord) -> None:
        """Queue a record for a handler."""
        self._records.put((handler, record))

    def stop(self) -> None:
        """Restore the original handlers and wait for the writer thread to drain queued records."""
        for logger in self._loggers:
            logger.handlers = [
                handler.target if isinstance(handler, DeferredHandler) else handler
                for handler in logger.handlers
            ]
        if self._thread.is_alive():
            self._records.put(None)
            self._thread.join(STOP_TIMEOUT_S)

    def _drain(self) -> None:
        while (item := self._records.get()) is not None:
            handler, record = item
            try:
                handler.handle(record)
            except Exception:
                with contextlib.suppress(Exception):
                    handler.handleError(record)


def defer_handlers(loggers: Iterable[logging.Logger]) -> LogWriter:
    """Wrap each logger's handlers so one background thread writes their records until `stop`."""
    return LogWriter(loggers)
