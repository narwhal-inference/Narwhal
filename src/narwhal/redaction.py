"""Credential detection and redaction for text and nested data structures."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

REDACTED = "[REDACTED]"

_CREDENTIAL_NAME = re.compile(r"KEY|TOKEN|PASSWORD|PASSWD|SECRET|CREDENTIAL|AUTHORIZATION", re.I)
_CREDENTIAL_WORD = (
    r"(?:password[s]?|passwd|secret|token|api[_-]?key|authorization|priority[_-]?auth|"
    r"private[_-]?key|credential[s]?|access[_-]?key|engine[_-]?key)"
)
_CREDENTIAL_FIELD = re.compile(rf"(?:^|[_-]){_CREDENTIAL_WORD}$", re.I)
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_URL_CREDENTIALS = re.compile(r"(?i)(https?://)[^/@\s]+@")
_BEARER = re.compile(r"(?i)\b(bearer\s+)[^\s\"']+")
_BASIC = re.compile(
    r"(?i:(\bauthorization[\"']?\s*[:=,]\s*[\"']?basic\s+))[^\s\"']+"
    r"|(\b(?:Basic|BASIC)[ \t]+)[^\s\"']+"
)
_QUERY = re.compile(r"(?i)([?&](?:api[_-]?key|token|password|secret|credential)=)[^&\s\"']+")
_ASSIGNED = re.compile(
    r"(?i)(?<![\w-])([\w-]*?(?:key|token|passwords?|passwd|secret|credentials?|authorization)=)"
    r"((?:\"(?:[^\"\\]|\\.)*\"|'[^']*'|[^\s\"']|[\"'])+)"
)
_QUOTED = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'[^']*'")
_NUMBER = re.compile(r"\d+\.\d+")
_CLOSING = re.compile(r"[)\]},;]*")
_SHORT = 4


def credential_name(name: str) -> bool:
    """Return True when environment variable `name` matches a credential pattern."""
    return bool(_CREDENTIAL_NAME.search(name))


def credential_field(name: str) -> bool:
    """Return True when field `name` ends with a credential keyword."""
    return bool(_CREDENTIAL_FIELD.search(_CAMEL_BOUNDARY.sub("_", name)))


def _assigned(match: re.Match[str]) -> str:
    """Redact the value in a `key=value` regex match while preserving decimals and quotes."""
    value = match[2]
    if _NUMBER.fullmatch(value):
        return match[0]
    quoted = _QUOTED.match(value)
    if quoted and _CLOSING.fullmatch(value[quoted.end() :]):
        return f"{match[1]}{value[0]}{REDACTED}{value[0]}{value[quoted.end() :]}"
    return match[1] + REDACTED


def _basic(match: re.Match[str]) -> str:
    return (match[1] or match[2]) + REDACTED


class Redactor:
    """Credential redactor for known secret values and inline auth patterns."""

    every_env_reference = False
    every_field_type = False

    def __init__(self, extra: Iterable[str] = ()) -> None:
        self.secrets = {
            value for name, value in os.environ.items() if value and credential_name(name)
        }
        self.secrets |= {value for value in extra if value}

    def references(self, value: Any) -> None:
        """Collect secret values from credential fields and `*_env` references in `value`."""
        if isinstance(value, Mapping):
            for key, item in value.items():
                if str(key).endswith("_env") and isinstance(item, str):
                    named = self.every_env_reference or credential_field(str(key)[:-4])
                    if named and (secret := os.environ.get(item)):
                        self.secrets.add(secret)
                        if secret.lstrip().startswith("{"):
                            try:
                                parsed = json.loads(secret)
                            except ValueError:
                                parsed = None
                            if isinstance(parsed, dict):
                                self.secrets.update(k for k in parsed if isinstance(k, str) and k)
                elif credential_field(str(key)) and isinstance(item, str) and item:
                    self.secrets.add(item)
                self.references(item)
        elif isinstance(value, list | tuple):
            for item in value:
                self.references(item)

    def text(self, value: str, extra: Iterable[str] = ()) -> str:
        """Replace known secrets and credential patterns in `value` with `[REDACTED]`."""
        secrets = self.secrets | {secret for secret in extra if secret}
        for secret in sorted(secrets, key=len, reverse=True):
            if len(secret) < _SHORT:
                pattern = r"(?<![\w-])" + re.escape(secret) + r"(?![\w-])"
                value = re.sub(pattern, REDACTED, value)
            else:
                value = value.replace(secret, REDACTED)
        value = _URL_CREDENTIALS.sub(r"\1" + REDACTED + "@", value)
        value = _BEARER.sub(r"\1" + REDACTED, value)
        value = _BASIC.sub(_basic, value)
        value = _QUERY.sub(r"\1" + REDACTED, value)
        return _ASSIGNED.sub(_assigned, value)

    def value(self, value: Any, keep: Callable[[str, str], bool] | None = None) -> Any:
        """Return a copy of `value` with credential fields, CLI flags, and strings redacted."""
        if isinstance(value, Mapping):
            result = {}
            for key, item in value.items():
                if isinstance(item, str) and (
                    str(key).endswith("_env") or (keep is not None and keep(str(key), item))
                ):
                    result[key] = item
                elif credential_field(str(key)) and (
                    self.every_field_type or not isinstance(item, float | bool | None)
                ):
                    result[key] = REDACTED
                else:
                    result[key] = self.value(item, keep)
            return result
        if isinstance(value, list | tuple):
            items: list[Any] = []
            hide_next = False
            for item in value:
                items.append(REDACTED if hide_next else self.value(item, keep))
                hide_next = (
                    not hide_next
                    and isinstance(item, str)
                    and item.startswith("--")
                    and credential_field(item.removeprefix("--"))
                )
            return items
        return self.text(value) if isinstance(value, str) else value


def redact_secrets(text: str, extra: Iterable[str] = ()) -> str:
    """Redact environment credentials and `extra` secrets from `text`."""
    return Redactor(extra).text(text)
