"""Execution contexts for out-of-stage live checks, fleet requests, and key checks."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...pipeline import run_record

KEY_CHECK = "key-check"


@dataclass
class LiveContext:
    """Execution context for live-check Jobs stored under the `live` subdirectory."""

    run_directory: Path
    stage: str = "live"
    instance: str = ""
    attempt: int = 0
    resumed: bool = False
    previous: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        self.directory = self.run_directory / "live"
        self.run_id = str(run_record.read(self.run_directory)["run_id"])
        self.attempt = 0


@dataclass
class FleetContext(LiveContext):
    """Execution context for fleet-request Jobs stored under the `fleet` subdirectory."""

    stage: str = "fleet"

    def __post_init__(self) -> None:
        super().__post_init__()
        self.directory = self.run_directory / "fleet"


@dataclass
class KeyContext:
    """Execution context for a standalone `key-check` or state-volume Job."""

    directory: Path
    stage: str = KEY_CHECK
    instance: str = ""
