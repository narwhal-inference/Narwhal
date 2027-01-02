"""Persistent operator settings in `XDG_CONFIG_HOME/narwhal/settings.json`."""

from __future__ import annotations

import json
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..files import replace_private

THEMES: tuple[str, ...] = ("auto", "dark", "light")
DENSITIES: tuple[str, ...] = ("auto", "comfortable", "compact")
WINDOWS_S: tuple[float, ...] = (10.0, 30.0, 300.0)
THEME_ENV = "NARWHAL_THEME"
DENSITY_ENV = "NARWHAL_DENSITY"
WINDOW_ENV = "NARWHAL_WINDOW"
FLEET_ENV = "NARWHAL_FLEET"


@dataclass(frozen=True)
class UserSettings:
    """Saved terminal appearance, rolling window, and default fleet preferences."""

    theme: str = "auto"
    density: str = "auto"
    window_s: float = 30.0
    default_fleet: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize settings to a JSON-compatible mapping."""
        return {
            "theme": self.theme,
            "density": self.density,
            "window_s": int(self.window_s) if self.window_s.is_integer() else self.window_s,
            "default_fleet": self.default_fleet,
        }


def path(environ: Mapping[str, str] | None = None) -> Path:
    """Return `XDG_CONFIG_HOME/narwhal/settings.json` or `~/.config/narwhal/settings.json`."""
    env = os.environ if environ is None else environ
    xdg = env.get("XDG_CONFIG_HOME", "").strip()
    root = Path(xdg) if xdg else Path.home() / ".config"
    return root / "narwhal" / "settings.json"


def _parse_window(raw: Any) -> float | None:
    """Parse a positive rolling window value matching `WINDOWS_S`."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, str):
        stripped = raw.strip().lower()
        scale = 60.0 if stripped.endswith("m") else 1.0
        cleaned = stripped[:-1] if stripped.endswith(("m", "s")) else stripped
        if not cleaned:
            return None
        try:
            value = float(cleaned) * scale
        except ValueError:
            return None
    elif isinstance(raw, int | float):
        value = float(raw)
    else:
        return None
    if not math.isfinite(value):
        return None
    for allowed in WINDOWS_S:
        if abs(value - allowed) < 1e-6:
            return allowed
    return None


def _clean_fleet(raw: Any) -> str | None:
    """Validate a default fleet string without control characters."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned) or len(cleaned) > 256:
        return None
    return cleaned


def validate(
    *,
    theme: Any = "auto",
    density: Any = "auto",
    window_s: Any = 30.0,
    default_fleet: Any = "",
) -> UserSettings:
    """Validate settings fields and return a normalized `UserSettings` instance."""
    clean_theme = str(theme).strip().lower() if isinstance(theme, str) else ""
    if clean_theme not in THEMES:
        raise ValueError(f"theme must be one of {', '.join(THEMES)}")
    clean_density = str(density).strip().lower() if isinstance(density, str) else ""
    if clean_density not in DENSITIES:
        raise ValueError(f"density must be one of {', '.join(DENSITIES)}")
    parsed_window = _parse_window(window_s)
    if parsed_window is None:
        choices = ", ".join(f"{int(w)}s" for w in WINDOWS_S)
        raise ValueError(f"window_s must be one of {choices}")
    clean_default = _clean_fleet(default_fleet)
    if clean_default is None:
        raise ValueError("default_fleet must be a valid fleet name or path")
    return UserSettings(
        theme=clean_theme,
        density=clean_density,
        window_s=parsed_window,
        default_fleet=clean_default,
    )


def load(environ: Mapping[str, str] | None = None, *, strict: bool = False) -> UserSettings:
    """Load `UserSettings` from `settings.json`, returning defaults when absent."""
    target = path(environ)
    if not target.is_file():
        return UserSettings()
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(parsed, Mapping):
            raise ValueError("settings.json must hold a JSON object")
        return validate(
            theme=parsed.get("theme", "auto"),
            density=parsed.get("density", "auto"),
            window_s=parsed.get("window_s", 30.0),
            default_fleet=parsed.get("default_fleet", ""),
        )
    except (OSError, ValueError):
        if strict:
            raise
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return UserSettings()
        if not isinstance(raw, Mapping):
            return UserSettings()
        raw_theme = str(raw.get("theme", "")).strip().lower()
        raw_density = str(raw.get("density", "")).strip().lower()
        return UserSettings(
            theme=raw_theme if raw_theme in THEMES else "auto",
            density=raw_density if raw_density in DENSITIES else "auto",
            window_s=_parse_window(raw.get("window_s")) or 30.0,
            default_fleet=_clean_fleet(raw.get("default_fleet")) or "",
        )


def save(settings: UserSettings, environ: Mapping[str, str] | None = None) -> Path:
    """Atomically write validated `settings` to `settings.json` with mode `0600`."""
    checked = validate(
        theme=settings.theme,
        density=settings.density,
        window_s=settings.window_s,
        default_fleet=settings.default_fleet,
    )
    target = path(environ)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    replace_private(target, json.dumps(checked.to_dict(), indent=2, sort_keys=True) + "\n")
    return target


def effective(
    *,
    cli_theme: str | None = None,
    cli_theme_explicit: bool = False,
    cli_density: str | None = None,
    cli_window_s: float | None = None,
    cli_fleet: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Compute effective settings with `CLI > environment > saved settings > default` precedence."""
    env = os.environ if environ is None else environ
    saved = load(env)
    overrides: dict[str, str] = {}

    if cli_theme and (cli_theme_explicit or cli_theme != "auto") and cli_theme in THEMES:
        eff_theme = cli_theme
        overrides["theme"] = "cli (--theme)"
    elif (env_theme := env.get(THEME_ENV, "").strip().lower()) in THEMES:
        eff_theme = env_theme
        overrides["theme"] = f"env ({THEME_ENV})"
    else:
        eff_theme = saved.theme

    if cli_density and cli_density in DENSITIES:
        eff_density = cli_density
        overrides["density"] = "cli"
    elif (env_density := env.get(DENSITY_ENV, "").strip().lower()) in DENSITIES:
        eff_density = env_density
        overrides["density"] = f"env ({DENSITY_ENV})"
    else:
        eff_density = saved.density

    if cli_window_s is not None and (parsed_cli_win := _parse_window(cli_window_s)) is not None:
        eff_window = parsed_cli_win
        overrides["window_s"] = "cli"
    elif (parsed_env_win := _parse_window(env.get(WINDOW_ENV))) is not None:
        eff_window = parsed_env_win
        overrides["window_s"] = f"env ({WINDOW_ENV})"
    else:
        eff_window = saved.window_s

    if cli_fleet and (clean_cli_fleet := _clean_fleet(cli_fleet)):
        eff_fleet = clean_cli_fleet
        overrides["default_fleet"] = "cli (--fleet)"
    elif clean_env_fleet := _clean_fleet(env.get(FLEET_ENV, "")):
        eff_fleet = clean_env_fleet
        overrides["default_fleet"] = f"env ({FLEET_ENV})"
    else:
        eff_fleet = saved.default_fleet

    resolved = UserSettings(
        theme=eff_theme,
        density=eff_density,
        window_s=eff_window,
        default_fleet=eff_fleet,
    )
    return {
        "path": str(path(env)),
        "saved": saved.to_dict(),
        "effective": resolved.to_dict(),
        "overrides": overrides,
    }
