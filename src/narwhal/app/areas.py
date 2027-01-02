"""Command areas, screen mappings, and runnable actions exposed to the terminal app."""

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

SCREEN_OF_COMMAND: dict[str, dict[str, Any]] = {
    "fleet status": {"page": "fleet", "tab": 0, "command": "fleet status"},
    "fleet watch": {"page": "fleet", "tab": 0, "command": "fleet watch"},
    "fleet explain": {"page": "fleet", "tab": 1, "command": "fleet explain"},
    "fleet logs": {"page": "fleet", "tab": 2, "command": "fleet logs"},
    "fleet console": {"page": "fleet", "tab": 0, "command": "fleet console"},
    "fleet drain": {"page": "fleet", "tab": 0, "action": "drain", "command": "fleet drain"},
    "fleet readmit": {"page": "fleet", "tab": 0, "action": "readmit", "command": "fleet readmit"},
    "fleet join": {"page": "fleet", "tab": 0, "action": "join", "command": "fleet join"},
    "fleet remove": {"page": "fleet", "tab": 0, "action": "remove", "command": "fleet remove"},
    "fleet restart": {"page": "fleet", "tab": 0, "action": "restart", "command": "fleet restart"},
    "fleet reset": {"page": "fleet", "tab": 0, "action": "reset", "command": "fleet reset"},
    "fleet cordon": {"page": "fleet", "tab": 0, "action": "cordon", "command": "fleet cordon"},
    "fleet restore": {"page": "fleet", "tab": 0, "action": "restore", "command": "fleet restore"},
    "fleet autoscale": {
        "page": "fleet",
        "tab": 0,
        "action": "autoscale",
        "command": "fleet autoscale",
    },
    "dev watch": {"page": "fleet", "tab": 0, "command": "dev watch"},
    "deploy status": {"page": "deploy", "section": "stages", "command": "deploy status"},
    "deploy logs": {"page": "deploy", "section": "stages", "command": "deploy logs"},
    "fleets add": {"page": "add", "command": "fleets add"},
    "fleets list": {"page": "deploy", "section": "endpoint", "command": "fleets list"},
    "fleets forget": {"page": "deploy", "section": "endpoint", "command": "fleets forget"},
    "fleets endpoint up": {
        "page": "deploy",
        "section": "endpoint",
        "command": "fleets endpoint up",
    },
    "fleets endpoint status": {
        "page": "deploy",
        "section": "endpoint",
        "command": "fleets endpoint status",
    },
    "fleets endpoint down": {
        "page": "deploy",
        "section": "endpoint",
        "command": "fleets endpoint down",
    },
    "deploy init": {"page": "deploy", "section": "setup", "command": "deploy init"},
    "deploy plan": {"page": "deploy", "section": "stages", "command": "deploy plan"},
    "deploy run": {"page": "deploy", "section": "stages", "command": "deploy run"},
    "deploy down": {"page": "deploy", "section": "stages", "command": "deploy down"},
    "deploy roll": {"page": "deploy", "section": "ops", "command": "deploy roll"},
    "deploy discover": {"page": "deploy", "section": "ops", "command": "deploy discover"},
    "deploy access": {"page": "deploy", "section": "ops", "command": "deploy access"},
    "deploy transfer-measure": {
        "page": "deploy",
        "section": "ops",
        "command": "deploy transfer-measure",
    },
    "deploy cache-groups": {"page": "deploy", "section": "ops", "command": "deploy cache-groups"},
    "deploy fabric": {"page": "deploy", "section": "ops", "command": "deploy fabric"},
    "fleet ask": {"page": "ask", "mode": "chat", "command": "fleet ask"},
    "dev ask": {"page": "ask", "mode": "chat", "command": "dev ask"},
    "dev demo": {"page": "ask", "mode": "demo", "command": "dev demo"},
    "journal summary": {"page": "requests", "filter": "summary", "command": "journal summary"},
    "journal tail": {"page": "requests", "filter": "recent", "command": "journal tail"},
    "what-if": {"page": "measure", "form": "what-if", "command": "what-if"},
    "trial prepare": {"page": "measure", "form": "trial prepare", "command": "trial prepare"},
    "trial run": {"page": "measure", "form": "trial run", "command": "trial run"},
    "profile sweep": {"page": "measure", "form": "profile sweep", "command": "profile sweep"},
    "profile refit": {"page": "measure", "form": "profile refit", "command": "profile refit"},
    "profile merge": {"page": "measure", "form": "profile merge", "command": "profile merge"},
    "profile copy": {"page": "measure", "form": "profile copy", "command": "profile copy"},
    "card export": {"page": "measure", "form": "card export", "command": "card export"},
    "card verify": {"page": "measure", "form": "card verify", "command": "card verify"},
    "card list": {"page": "measure", "form": "card list", "command": "card list"},
    "doctor": {"page": "diagnose", "form": "doctor", "command": "doctor"},
    "check preflight": {
        "page": "diagnose",
        "form": "check preflight",
        "command": "check preflight",
    },
    "check calibrate": {
        "page": "diagnose",
        "form": "check calibrate",
        "command": "check calibrate",
    },
    "check output": {"page": "diagnose", "form": "check output", "command": "check output"},
    "check verify-evidence": {
        "page": "diagnose",
        "form": "check verify-evidence",
        "command": "check verify-evidence",
    },
    "diagnostics collect": {
        "page": "tools",
        "section": "bundle",
        "command": "diagnostics collect",
    },
    "config validate": {"page": "tools", "section": "files", "command": "config validate"},
    "config inspect": {"page": "tools", "section": "files", "command": "config inspect"},
    "config diff": {"page": "tools", "section": "files", "command": "config diff"},
    "observe up": {"page": "tools", "section": "monitor", "command": "observe up"},
    "observe status": {"page": "tools", "section": "monitor", "command": "observe status"},
    "observe down": {"page": "tools", "section": "monitor", "command": "observe down"},
    "observe targets": {"page": "tools", "section": "monitor", "command": "observe targets"},
    "deploy tunnel": {"page": "tools", "section": "tunnels", "command": "deploy tunnel"},
    "deploy shell": {"page": "tools", "section": "shell", "command": "deploy shell"},
    "completion": {"page": "tools", "section": "completion", "command": "completion"},
}

SCREEN_OF_AREA: dict[str, dict[str, Any]] = {
    "fleets": {"page": "home"},
    "deploy": {"page": "deploy", "section": "setup"},
    "requests": {"page": "requests", "filter": "recent"},
    "measure": {"page": "measure", "form": "what-if"},
    "diagnose": {"page": "diagnose", "form": "doctor"},
    "tools": {"page": "tools", "section": "files"},
}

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
}


def screen_for(command_name: str) -> dict[str, Any]:
    """Return a shallow copy of the app screen `Place` mapping for `command_name`."""
    return dict(SCREEN_OF_COMMAND[command_name])


def describe(summaries: dict[str, str]) -> list[dict[str, Any]]:
    """Area definitions annotated with one-sentence command summaries, flags, and screen targets."""
    return [
        {
            "id": area.id,
            "title": area.title,
            "note": area.note,
            "place": dict(SCREEN_OF_AREA[area.id]),
            "commands": [
                {
                    "name": name,
                    "summary": summaries.get(name, ""),
                    "runs": name in RUNS,
                    "changes": name in CHANGES,
                    "place": dict(SCREEN_OF_COMMAND[name]),
                }
                for name in area.commands
            ],
        }
        for area in AREAS
    ]
