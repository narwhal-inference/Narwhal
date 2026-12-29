"""KV fabric peer release timings and address bind checks."""

from __future__ import annotations

from typing import ClassVar

from ..runtime import listeners


class FabricLifecycle:
    """KV fabric peer-release schedule and engine listener bind validation for a backend."""

    release_after_s: ClassVar[tuple[float, ...]] = ()
    release_retry_s: ClassVar[float] = 0.0
    fabric_dual_stack: ClassVar[bool] = False

    def check_engine_bind(self, host: str, port: int, *, fabric: bool = False) -> None:
        """Verify that the local host can bind the engine listener address and port."""
        listeners.check_engine_bind(host, port, dual_stack=fabric and self.fabric_dual_stack)
