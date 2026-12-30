"""Priority class extraction and credential verification for incoming requests."""

from __future__ import annotations

import hmac
import json
import os
from collections.abc import Mapping
from typing import Any

from ..types import PRIORITIES, PRIORITY_RANK
from .policy import ServingPolicy

_VALID = frozenset(PRIORITIES)


def _bearer_token(headers: Mapping[str, str]) -> str:
    for name, value in headers.items():
        if name.lower() == "authorization":
            scheme, _, token = value.strip().partition(" ")
            return token.strip() if scheme.lower() == "bearer" else ""
    return ""


def _header_priority(headers: Mapping[str, str], header_name: str) -> str | None:
    if not header_name:
        return None
    target = header_name.lower()
    for name, value in headers.items():
        if name.lower() == target:
            candidate = value.strip().upper()
            return candidate if candidate in _VALID else None
    return None


def _body_priority(body: Mapping[str, Any] | None) -> str | None:
    if not body:
        return None
    value = body.get("narwhal_priority")
    return value if isinstance(value, str) and value in _VALID else None


def _lower_priority(first: str, second: str | None) -> str:
    if second is None:
        return first
    return second if PRIORITY_RANK[second] > PRIORITY_RANK[first] else first


def _credential_priority(token: str, raw: str) -> tuple[bool, str | None]:
    if not token or not raw:
        return False, None
    token_bytes = token.encode()
    stripped = raw.strip()
    if stripped.startswith("{"):
        try:
            mapping = json.loads(stripped)
        except ValueError:
            return False, None
        if not isinstance(mapping, dict):
            return False, None
        matched: str | None = None
        for secret, level in mapping.items():
            if (
                isinstance(secret, str)
                and secret
                and isinstance(level, str)
                and level.upper() in _VALID
                and hmac.compare_digest(token_bytes, secret.encode())
            ):
                matched = level.upper()
        return (matched is not None), matched
    return hmac.compare_digest(token_bytes, stripped.encode()), None


def classify_priority(
    headers: Mapping[str, str],
    policy: ServingPolicy,
    body: Mapping[str, Any] | None = None,
) -> str:
    """Resolve the priority class (`P0`, `P1`, or `P2`) for a request under `policy`."""
    if not policy.priority_header and not policy.priority_auth_env:
        return "P0"
    requested = _header_priority(headers, policy.priority_header) or _body_priority(body)
    if not policy.priority_auth_env:
        return requested or "P0"
    raw = os.environ.get(policy.priority_auth_env, "")
    ok, bound = _credential_priority(_bearer_token(headers), raw)
    if not ok:
        return "P0"
    if bound is not None:
        return _lower_priority(bound, requested)
    return requested or "P0"
