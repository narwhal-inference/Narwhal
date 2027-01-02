"""Command areas and runnable actions exposed to the terminal app."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

Argv = tuple[str, ...]


@dataclass(frozen=True)
class Area:
    """Grouped command family shown in the terminal app."""

    id: str
    title: str
    note: str
    commands: tuple[str, ...]


AREAS = (
    Area(
        "fleets",
        "Fleets",
        "watch and manage",
        (
            "fleet status",
            "fleet watch",
            "fleet explain",
            "fleet logs",
            "fleet console",
            "fleet drain",
            "fleet readmit",
            "fleet join",
            "fleet remove",
            "fleet restart",
            "fleet reset",
            "fleet cordon",
            "fleet restore",
            "fleet autoscale",
            "dev watch",
            "deploy status",
            "deploy logs",
            "fleets add",
            "fleets list",
            "fleets forget",
            "fleets endpoint up",
            "fleets endpoint status",
            "fleets endpoint down",
        ),
    ),
    Area(
        "deploy",
        "Deploy a fleet",
        "set up, start, upgrade",
        (
            "deploy init",
            "deploy plan",
            "deploy run",
            "deploy down",
            "deploy roll",
            "deploy discover",
            "deploy access",
            "deploy transfer-measure",
            "deploy cache-groups",
            "deploy fabric",
        ),
    ),
    Area(
        "requests",
        "Ask and requests",
        "chat, load, journal",
        ("fleet ask", "dev ask", "dev demo", "journal summary", "journal tail"),
    ),
    Area(
        "measure",
        "Measure",
        "load tests, what-if",
        (
            "what-if",
            "trial prepare",
            "trial run",
            "profile sweep",
            "profile refit",
            "profile merge",
            "profile copy",
            "card export",
            "card verify",
            "card list",
        ),
    ),
    Area(
        "diagnose",
        "Diagnose",
        "checks and bundles",
        (
            "doctor",
            "check preflight",
            "check calibrate",
            "check output",
            "check verify-evidence",
            "diagnostics collect",
        ),
    ),
    Area(
        "tools",
        "Tools",
        "files, monitoring, tunnels",
        (
            "config validate",
            "config inspect",
            "config diff",
            "observe up",
            "observe status",
            "observe down",
            "observe targets",
            "deploy tunnel",
            "deploy shell",
            "completion",
        ),
    ),
)

PLAIN = (
    "fleet status",
    "fleet watch",
    "fleet explain",
    "fleet console",
    "fleet reset",
    "fleet cordon",
    "fleet restore",
    "fleet autoscale",
    "dev watch",
    "deploy status",
    "deploy logs",
    "deploy init",
    "deploy plan",
    "deploy run",
    "deploy down",
    "deploy roll",
    "deploy access",
    "deploy tunnel",
    "fleets list",
    "fleets endpoint up",
    "fleets endpoint status",
    "fleets endpoint down",
    "fleet ask",
    "dev ask",
    "dev demo",
    "journal summary",
    "journal tail",
    "what-if",
    "card list",
    "doctor",
    "observe up",
    "observe status",
    "observe down",
)
CHANGES = frozenset(
    {
        "fleet reset",
        "fleet cordon",
        "fleet restore",
        "fleet autoscale",
        "deploy run",
        "deploy down",
        "deploy roll",
        "observe up",
        "observe down",
        "fleets endpoint up",
        "fleets endpoint down",
    }
)
RUNS: dict[str, tuple[Argv, ...]] = {
    **{name: (tuple(name.split()),) for name in PLAIN},
    "start local": (
        ("deploy", "init", "--target", "local"),
        ("deploy", "run", "--target", "local"),
    ),
}


def describe(summaries: dict[str, str]) -> list[dict[str, Any]]:
    """Area definitions annotated with one-sentence command summaries and flags."""
    return [
        {
            "id": area.id,
            "title": area.title,
            "note": area.note,
            "commands": [
                {
                    "name": name,
                    "summary": summaries.get(name, ""),
                    "runs": name in RUNS,
                    "changes": name in CHANGES,
                }
                for name in area.commands
            ],
        }
        for area in AREAS
    ]
