"""Bundled profile cards verified from raw samples for offline fleet simulation."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any, NoReturn

from narwhal.profiling.card import ProfileCard, verify_profile_card

CARD_SUFFIX = ".card.json"
SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def _reject_constant(name: str) -> NoReturn:
    raise ValueError(f"non-finite JSON constant {name}")


def _cards_root(root: Traversable | Path | None = None) -> Traversable | Path:
    return resources.files(__name__) if root is None else root


def _is_ignored_entry(name: str) -> bool:
    return name in ("__init__.py", "__pycache__") or name.endswith((".pyc", ".pyo"))


@dataclass(frozen=True)
class BundledCard:
    """Verified bundled profile card paired with its catalog slug and filename."""

    slug: str
    filename: str
    card: ProfileCard

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable summary of the card's environment and bounds."""
        env = self.card.environment
        prof = self.card.profile
        return {
            "slug": self.slug,
            "filename": self.filename,
            "gpu_model": env.gpu_model,
            "gpu_memory_gib": env.gpu_memory_gib,
            "tp_size": env.tp_size,
            "backend": env.backend,
            "backend_version": env.backend_version,
            "connector": env.connector,
            "model": env.model,
            "dtype": env.dtype,
            "kv_cache_dtype": env.kv_cache_dtype,
            "kv_capacity_tokens": prof.kv_capacity_tokens,
            "prefill_min_tokens": prof.prefill_min_tokens,
            "prefill_max_tokens": prof.prefill_max_tokens,
            "decode_min_requests": prof.decode_min_requests,
            "decode_max_requests": prof.decode_max_requests,
            "handoff_transport": None if self.card.handoff is None else self.card.handoff.transport,
        }


def card_slug(name: str | Path) -> str:
    """Validate and return the lowercase catalog slug without any `.card.json` suffix."""
    raw = name.name if isinstance(name, Path) else str(name).strip()
    if "/" in raw or "\\" in raw:
        raise ValueError(f"invalid bundled card slug {raw!r}")
    candidate = raw[: -len(CARD_SUFFIX)] if raw.endswith(CARD_SUFFIX) else raw
    if not SLUG_PATTERN.fullmatch(candidate):
        raise ValueError(
            f"bundled card slug {raw!r} must be lowercase kebab-case "
            f"matching {SLUG_PATTERN.pattern}"
        )
    return candidate


def _catalog_entries(
    root: Traversable | Path | None = None,
) -> list[tuple[str, Traversable | Path]]:
    directory = _cards_root(root)
    entries: dict[str, Traversable | Path] = {}
    for entry in directory.iterdir():
        name = entry.name
        if _is_ignored_entry(name):
            continue
        if not entry.is_file() or not name.endswith(CARD_SUFFIX):
            raise ValueError(f"unexpected file in bundled card catalog: {name!r}")
        slug = card_slug(name)
        entries[slug] = entry
    if not entries:
        raise ValueError("bundled profile card catalog is empty")
    return sorted(entries.items())


def _verify_entry(entry: Traversable | Path) -> ProfileCard:
    if isinstance(entry, Path):
        return verify_profile_card(entry)
    raw_text = entry.read_text(encoding="utf-8")
    parsed = json.loads(raw_text, parse_constant=_reject_constant)
    if not isinstance(parsed, Mapping):
        raise ValueError(f"bundled card {entry.name!r} must contain a JSON object")
    return verify_profile_card(parsed)


def bundled_card_slugs(*, root: Traversable | Path | None = None) -> tuple[str, ...]:
    """Return sorted catalog slugs for all bundled profile cards."""
    return tuple(slug for slug, _ in _catalog_entries(root))


def bundled_card_paths(*, root: Path | None = None) -> tuple[Path, ...]:
    """Return sorted filesystem paths for all bundled profile card files."""
    resolved_root = Path(str(resources.files(__name__))) if root is None else Path(root)
    return tuple(Path(str(entry)) for _, entry in _catalog_entries(resolved_root))


def list_bundled_cards(*, root: Traversable | Path | None = None) -> tuple[BundledCard, ...]:
    """Load and verify all bundled profile cards, sorted by catalog slug."""
    return tuple(
        BundledCard(slug=slug, filename=entry.name, card=_verify_entry(entry))
        for slug, entry in _catalog_entries(root)
    )


def load_bundled_card(slug: str, *, root: Traversable | Path | None = None) -> ProfileCard:
    """Load and verify the bundled profile card for `slug`."""
    wanted = card_slug(slug)
    entries = dict(_catalog_entries(root))
    entry = entries.get(wanted)
    if entry is None:
        available = ", ".join(sorted(entries))
        raise ValueError(f"unknown bundled profile card {wanted!r}; available: {available}")
    return _verify_entry(entry)
