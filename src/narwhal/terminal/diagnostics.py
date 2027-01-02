"""Frameless left-gutter error diagnostics with YAML and JSON source snippets and redaction."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

import yaml
from rich.console import Group, RenderableType
from rich.text import Text

from ..redaction import REDACTED, Redactor, credential_field
from .console import NarwhalTheme, active_theme, color_mode, osc8_link, render_console

SITE = "https://docs.narwhal-inference.com/"
_MAX_SNIPPET_FILE_BYTES = 1_048_576
_MAX_DISPLAY_LINE = 104
_MAX_SPANS = 4

_SECRET_REFERENCE_KEYS = frozenset(
    {
        "secretsFile",
        "apiKeySecret",
        "controlTokenSecret",
        "tokenSecret",
        "routerToken",
        "engineKey",
        "attestationKey",
        "modelToken",
    }
)
_SECRET_FILE_RE = re.compile(r"(?:secret|token|passwd|password|credential)", re.I)
_KEY_VALUE_LINE_RE = re.compile(
    r"""^\s*(?:-\s*)?["']?([A-Za-z0-9_.-]+)["']?\s*:\s*(.+?)\s*,?\s*$"""
)
_YAML_LINE_RE = re.compile(r"\bis not valid YAML at line (\d+)\b")
_UNKNOWN_SECTION_KEY_RE = re.compile(r"\bunknown ([A-Za-z0-9_.\[\]]+) key '([^']+)'")
_UNKNOWN_TOP_KEY_RE = re.compile(r"\bunknown key '([^']+)'")
_NO_FIELD_RE = re.compile(r"^([A-Za-z0-9_.\[\]=-]+) is no field of\b")
_REMOVE_FIELD_RE = re.compile(r"^remove ([A-Za-z0-9_.\[\]=-]+)\b")
_NOT_APPLY_RE = re.compile(r"^([A-Za-z0-9_.\[\]=-]+) does not apply\b")
_MISSING_REQ_KEY_RE = re.compile(r"\bmissing required key '([^']+)'")
_IS_MISSING_KEY_RE = re.compile(r"^([A-Za-z0-9_.\[\]=-]+) is missing '([^']+)'")
_SET_FIELD_RE = re.compile(
    r"^set (?:both )?([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+|\[[^\]]+\])*)\b"
)
_DOTTED_PATH_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*|\[[^\]]+\])+)")
_TOP_FIELD_RE = re.compile(
    r"^(apiVersion|kind|metadata|spec|status|schema|schema_version|model|engines|slo|"
    r"controller|serving|engine|recovery|profiles|engine_contract|hardware|autoscaling)\b"
)
_PROBLEM_SPLIT_RE = re.compile(
    r"; (?=(?:unknown |missing required key |set |remove |"
    r"[A-Za-z_][A-Za-z0-9_.\[\]=-]*(?:: |\s+(?:must|is|cannot|exceeds|permits|plus|requires|"
    r"needs|holds|does not apply))|"
    r"shared_device group |backend ))"
)
_PATH_TOKEN_RE = re.compile(r"([^\s:;,'\"]+\.(?:yaml|yml|json))", re.I)


@dataclass(frozen=True)
class SourceSpan:
    """One-based line and column range for a diagnostic highlight in a source file."""

    path: Path
    line: int
    column: int
    length: int
    label: str = ""


_SSH_KEY_NAMES = frozenset({"id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "authorized_keys"})
_NON_SECRET_LITERALS = frozenset(
    {"0", "1", "true", "false", "True", "False", "{}", "[]", "null", "None", "~", "|", ">"}
)
_BLOCK_HEADER_RE = re.compile(r"""^(\s*)(?:-\s*)?["']?([A-Za-z0-9_.-]+)["']?\s*:\s*(?:#.*)?$""")
_LIST_SCALAR_RE = re.compile(r"""^\s*-\s+(.+?)\s*,?\s*$""")


def _is_secret_name(candidate: Path) -> bool:
    """Return True when `candidate` has a secret filename, suffix, or `.ssh` parent."""
    name = candidate.name
    lower = name.lower()
    if lower.startswith(".env") or lower in ("engine.env", "router-token", *_SSH_KEY_NAMES):
        return True
    if candidate.suffix.lower() in (".secrets", ".key", ".pem"):
        return True
    if ".ssh" in (part.lower() for part in candidate.parts[:-1]):
        return True
    return bool(_SECRET_FILE_RE.search(name))


def _is_secret_file(path: Path) -> bool:
    """Return True when `path` or its resolved target names a private secret or key file."""
    if _is_secret_name(path):
        return True
    try:
        resolved = path.resolve()
    except OSError:
        return False
    return _is_secret_name(resolved)


def _clean_secret_scalar(raw_val: str) -> str:
    """Extract a non-boolean scalar candidate from `raw_val`, or return `''`."""
    stripped = raw_val.strip()
    if not stripped:
        return ""
    if stripped[0] in ("'", '"'):
        quote = stripped[0]
        end_quote = stripped.find(quote, 1)
        candidate = stripped[1:end_quote] if end_quote > 1 else stripped.strip("\"'")
    else:
        candidate = stripped.split(" #", 1)[0].rstrip(",").strip()
        if candidate in _NON_SECRET_LITERALS:
            return ""
    return "" if candidate in _NON_SECRET_LITERALS else candidate


def _collect_all_scalars(item: Any, redactor: Redactor) -> None:
    """Collect every non-boolean string scalar nested inside `item` into `redactor.secrets`."""
    if isinstance(item, str):
        if item and item not in _NON_SECRET_LITERALS:
            redactor.secrets.add(item)
    elif isinstance(item, Mapping):
        for nested_val in item.values():
            _collect_all_scalars(nested_val, redactor)
    elif isinstance(item, list | tuple):
        for nested_item in item:
            _collect_all_scalars(nested_item, redactor)


def _collect_reference_secrets(value: Any, redactor: Redactor) -> None:
    """Collect values under credential keys and `_SECRET_REFERENCE_KEYS` into `redactor`."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_str = str(key)
            if key_str in _SECRET_REFERENCE_KEYS:
                if isinstance(item, str) and item and item not in _NON_SECRET_LITERALS:
                    redactor.secrets.add(item)
                elif isinstance(item, Mapping):
                    secret_name = item.get("name")
                    if isinstance(secret_name, str) and len(secret_name) >= 4:
                        redactor.secrets.add(secret_name)
            elif credential_field(key_str) and isinstance(item, Mapping | list | tuple):
                _collect_all_scalars(item, redactor)
            else:
                _collect_reference_secrets(item, redactor)
    elif isinstance(value, list | tuple):
        for item in value:
            _collect_reference_secrets(item, redactor)


def _build_redactor(text: str = "", extra: Redactor | None = None) -> Redactor:
    """Build a `Redactor` seeded with environment, parsed, and line-level secrets in `text`."""
    redactor = Redactor(extra.secrets if extra is not None else ())
    redactor.secrets -= _NON_SECRET_LITERALS
    if not text:
        return redactor
    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError:
        parsed = None
    if isinstance(parsed, Mapping | list):
        redactor.references(parsed)
        _collect_reference_secrets(parsed, redactor)
        redactor.secrets -= _NON_SECRET_LITERALS
    secret_block_indent: int | None = None
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if secret_block_indent is not None and indent <= secret_block_indent:
            secret_block_indent = None
        header = _BLOCK_HEADER_RE.match(raw_line)
        if header is not None:
            h_key = header[2]
            if credential_field(h_key) or h_key in _SECRET_REFERENCE_KEYS:
                secret_block_indent = len(header[1])
            continue
        match = _KEY_VALUE_LINE_RE.match(raw_line)
        if match is not None:
            key, raw_val = match[1], match[2]
            if (
                secret_block_indent is not None
                or credential_field(key)
                or key in _SECRET_REFERENCE_KEYS
            ) and (candidate := _clean_secret_scalar(raw_val)):
                redactor.secrets.add(candidate)
            continue
        if (
            secret_block_indent is not None
            and (list_match := _LIST_SCALAR_RE.match(raw_line))
            and (candidate := _clean_secret_scalar(list_match[1]))
        ):
            redactor.secrets.add(candidate)
    return redactor


def _read_source_file(path: Path | None) -> str | None:
    """Read UTF-8 source text from `path` when it is a safe non-secret regular file."""
    if path is None or _is_secret_file(path):
        return None
    try:
        if not path.is_file() or path.stat().st_size > _MAX_SNIPPET_FILE_BYTES:
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def infer_source_path(*texts: str) -> Path | None:
    """Extract the first existing non-secret `.yaml`, `.yml`, or `.json` path from `texts`."""
    for text in texts:
        if not text:
            continue
        for match in _PATH_TOKEN_RE.finditer(text):
            candidate = Path(match[1])
            if not _is_secret_file(candidate) and candidate.is_file():
                return candidate
    return None


def _token_length(line: str, col0: int) -> int:
    """Estimate the highlight width of the token starting at 0-based `col0` on `line`."""
    if col0 >= len(line):
        return 1
    rest = line[col0:]
    if rest[0] in ('"', "'"):
        quote = rest[0]
        end = rest.find(quote, 1)
        if end != -1:
            return end + 1
    token = re.match(r"[^\s,\[\]{}#]+", rest)
    return max(1, len(token[0]) if token is not None else 1)


def _split_path_segments(field_path: str) -> list[str]:
    """Split dotted and bracketed path `field_path` into traversal segments."""
    return re.findall(r"\[[^\]]+\]|[^.\[\]]+", field_path)


def _node_span(path: Path, lines: list[str], node: yaml.Node, label: str) -> SourceSpan:
    """Build a 1-based `SourceSpan` from a PyYAML AST `node`."""
    line1 = node.start_mark.line + 1
    col0 = node.start_mark.column
    if node.end_mark.line == node.start_mark.line and node.end_mark.column > col0:
        length = node.end_mark.column - col0
    elif 1 <= line1 <= len(lines):
        length = _token_length(lines[line1 - 1], col0)
    else:
        length = 1
    return SourceSpan(path=path, line=line1, column=col0 + 1, length=max(1, length), label=label)


def _match_sequence_item(seq_node: yaml.SequenceNode, selector: str) -> yaml.Node | None:
    """Match `[0]`, `[0..1]`, `[key=val]`, or `[name]` inside a `yaml.SequenceNode`."""
    inner = selector[1:-1].strip()
    if ".." in inner:
        inner = inner.split("..", 1)[0].strip()
    if inner.isdigit():
        idx = int(inner)
        return seq_node.value[idx] if 0 <= idx < len(seq_node.value) else None
    if "=" in inner:
        match_key, _, match_val = inner.partition("=")
        candidates: tuple[str, ...] = (match_key.strip(),)
        wanted = match_val.strip()
    else:
        candidates = ("name", "iid", "engine")
        wanted = inner
    for item in seq_node.value:
        if not isinstance(item, yaml.MappingNode):
            continue
        for k_node, v_node in item.value:
            if (
                isinstance(k_node, yaml.ScalarNode)
                and k_node.value in candidates
                and isinstance(v_node, yaml.ScalarNode)
                and str(v_node.value) == wanted
            ):
                return item
    return None


def _walk_yaml_path(
    root: yaml.Node,
    segments: Sequence[str],
    *,
    prefer_key: bool,
) -> yaml.Node | None:
    """Walk `root` along `segments` and return the target or closest parent `yaml.Node`."""
    current: yaml.Node = root
    last_matched: yaml.Node = root
    for idx, seg in enumerate(segments):
        is_last = idx == len(segments) - 1
        if seg.startswith("["):
            if not isinstance(current, yaml.SequenceNode):
                return last_matched
            matched = _match_sequence_item(current, seg)
            if matched is None:
                return last_matched
            current = matched
            last_matched = matched
            continue
        if not isinstance(current, yaml.MappingNode):
            return last_matched
        found_pair: tuple[yaml.Node, yaml.Node] | None = None
        for k_node, v_node in current.value:
            if isinstance(k_node, yaml.ScalarNode) and str(k_node.value) == seg:
                found_pair = (k_node, v_node)
                break
        if found_pair is None:
            if idx == 0:
                # Handle `<iid>.hardware.*` or `<iid>: shared_device` paths on FleetConfig engines.
                for k_node, v_node in current.value:
                    if (
                        isinstance(k_node, yaml.ScalarNode)
                        and k_node.value == "engines"
                        and isinstance(v_node, yaml.SequenceNode)
                    ):
                        by_iid = _match_sequence_item(v_node, f"[iid={seg}]")
                        if by_iid is not None:
                            current = by_iid
                            last_matched = by_iid
                            break
                else:
                    return last_matched
                continue
            return last_matched
        key_node, val_node = found_pair
        if is_last:
            if prefer_key or isinstance(val_node, yaml.MappingNode | yaml.SequenceNode):
                if (
                    not prefer_key
                    and isinstance(val_node, yaml.MappingNode | yaml.SequenceNode)
                    and val_node.start_mark.line == val_node.end_mark.line
                    and val_node.end_mark.column > val_node.start_mark.column
                ):
                    return val_node
                return key_node
            return val_node
        current = val_node
        last_matched = key_node
    return current


def _extract_field_query(problem: str, source_path: Path | None) -> tuple[str | None, bool]:
    """Extract `(field_path, prefer_key)` from a validation `problem` message."""
    cleaned = problem.strip()
    if source_path is not None:
        for prefix in (f"{source_path}: ", f"{source_path.resolve()}: ", f"{source_path.name}: "):
            if cleaned.startswith(prefix):
                cleaned = cleaned[len(prefix) :].strip()
                break
    if cleaned.startswith("spec.ssh.secretsFile:"):
        return "spec.ssh.secretsFile", False
    if match := _UNKNOWN_SECTION_KEY_RE.search(cleaned):
        return f"{match[1]}.{match[2]}", True
    if match := _UNKNOWN_TOP_KEY_RE.search(cleaned):
        return match[1], True
    for pattern in (_NO_FIELD_RE, _REMOVE_FIELD_RE, _NOT_APPLY_RE):
        if match := pattern.search(cleaned):
            return match[1], True
    if match := _MISSING_REQ_KEY_RE.search(cleaned):
        return match[1], True
    if match := _IS_MISSING_KEY_RE.search(cleaned):
        return f"{match[1]}.{match[2]}", True
    if match := _SET_FIELD_RE.search(cleaned):
        return match[1], False
    if "declares no engines" in cleaned or "repeats an instance id" in cleaned:
        return "engines", False
    if match := _DOTTED_PATH_RE.search(cleaned):
        candidate = match[1]
        if (
            not candidate.endswith((".yaml", ".yml", ".json", ".md"))
            and "://" not in cleaned[max(0, match.start() - 8) : match.end()]
        ):
            return candidate, False
    if match := _TOP_FIELD_RE.search(cleaned):
        return match[1], False
    if ":" in cleaned:
        head = cleaned.split(":", 1)[0].strip()
        if re.fullmatch(r"[A-Za-z0-9_-]+", head):
            return f"engines[iid={head}]", False
    return None, False


def _split_problems(detail: str, error: BaseException | None) -> list[str]:
    """Return individual validation problem messages from `error` or `detail`."""
    explicit = getattr(error, "problems", None)
    if isinstance(explicit, list | tuple) and explicit:
        return [str(item) for item in explicit if str(item).strip()]
    parts = [part.strip() for part in _PROBLEM_SPLIT_RE.split(detail) if part.strip()]
    return parts or [detail]


def locate_spans(
    path: Path,
    problems: Sequence[str],
    *,
    error: BaseException | None = None,
    text: str | None = None,
    max_spans: int | None = _MAX_SPANS,
    dedupe_coords: bool = True,
) -> list[SourceSpan]:
    """Locate 1-based `SourceSpan` highlights in `path` for syntax or field `problems`."""
    raw_text = _read_source_file(path) if text is None else text
    if not raw_text:
        return []
    lines = raw_text.splitlines()
    if not lines:
        return []

    if isinstance(error, json.JSONDecodeError):
        line1 = min(max(1, error.lineno), len(lines))
        col0 = max(0, min(error.colno - 1, max(0, len(lines[line1 - 1]))))
        return [
            SourceSpan(
                path=path,
                line=line1,
                column=col0 + 1,
                length=_token_length(lines[line1 - 1], col0),
                label=error.msg,
            )
        ]

    try:
        composed = yaml.compose(raw_text, Loader=yaml.SafeLoader)
    except yaml.YAMLError as yerr:
        mark = getattr(error, "problem_mark", None) or getattr(yerr, "problem_mark", None)
        problem_msg = getattr(yerr, "problem", None) or (
            problems[0] if problems else "syntax error"
        )
        if mark is not None:
            if mark.line >= len(lines):
                line1 = len(lines)
                while line1 > 1 and not lines[line1 - 1].strip():
                    line1 -= 1
                col0 = max(0, len(lines[line1 - 1].rstrip()) - 1)
                span_len = 1
            else:
                line1 = max(1, mark.line + 1)
                col0 = max(0, min(mark.column, max(0, len(lines[line1 - 1]))))
                span_len = _token_length(lines[line1 - 1], col0)
            return [
                SourceSpan(
                    path=path,
                    line=line1,
                    column=col0 + 1,
                    length=span_len,
                    label=str(problem_msg),
                )
            ]
        joined = " ".join(problems)
        if line_match := _YAML_LINE_RE.search(joined):
            line1 = min(max(1, int(line_match[1])), len(lines))
            stripped = len(lines[line1 - 1]) - len(lines[line1 - 1].lstrip())
            return [
                SourceSpan(
                    path=path,
                    line=line1,
                    column=stripped + 1,
                    length=_token_length(lines[line1 - 1], stripped),
                    label=problems[0],
                )
            ]
        return []

    if composed is None:
        return [SourceSpan(path=path, line=1, column=1, length=max(1, len(lines[0])), label="")]

    spans: list[SourceSpan] = []
    seen_coords: set[tuple[int, int]] = set()
    for problem in problems:
        field_path, prefer_key = _extract_field_query(problem, path)
        clean_label = problem
        for prefix in (f"{path}: ", f"{path.resolve()}: ", f"{path.name}: "):
            if clean_label.startswith(prefix):
                clean_label = clean_label[len(prefix) :]
                break
        if field_path is None:
            if "is not a NarwhalFleet document" in problem:
                span = _node_span(path, lines, composed, clean_label)
                coords = (span.line, span.column)
                if not dedupe_coords or coords not in seen_coords:
                    seen_coords.add(coords)
                    spans.append(span)
            continue
        segments = _split_path_segments(field_path)
        target_node = _walk_yaml_path(composed, segments, prefer_key=prefer_key)
        if target_node is None:
            continue
        span = _node_span(path, lines, target_node, clean_label)
        coords = (span.line, span.column)
        if not dedupe_coords or coords not in seen_coords:
            seen_coords.add(coords)
            spans.append(span)
        if max_spans is not None and len(spans) >= max_spans:
            break
    return spans


def diagnose_problems(
    path: Path,
    problems: Sequence[str] | None = None,
    *,
    detail: str = "",
    error: BaseException | None = None,
) -> list[dict[str, Any]]:
    """Redacted line-numbered diagnostics for validation or syntax problems in `path`."""
    raw_text = "" if _is_secret_file(path) else (_read_source_file(path) or "")
    redactor = _build_redactor(raw_text)
    items = (
        [str(item) for item in problems if str(item).strip()]
        if problems
        else _split_problems(detail or str(error or ""), error)
    )
    lines = raw_text.splitlines()
    entries: list[dict[str, Any]] = []
    for item in items:
        clean_msg = item.strip()
        for prefix in (f"{path}: ", f"{path.resolve()}: ", f"{path.name}: "):
            if clean_msg.startswith(prefix):
                clean_msg = clean_msg[len(prefix) :].strip()
                break
        spans = (
            locate_spans(
                path,
                [item],
                error=error,
                text=raw_text,
                max_spans=1,
                dedupe_coords=False,
            )
            if raw_text
            else []
        )
        if spans:
            span = spans[0]
            raw_line = lines[span.line - 1] if 1 <= span.line <= len(lines) else ""
            entries.append(
                {
                    "line": span.line,
                    "column": span.column,
                    "message": redactor.text(clean_msg or span.label),
                    "code": redactor.text(raw_line.strip()),
                }
            )
        else:
            entries.append(
                {
                    "line": None,
                    "column": None,
                    "message": redactor.text(clean_msg),
                    "code": "",
                }
            )
    return entries


def _redact_line_and_span(
    raw_line: str,
    col1: int,
    length: int,
    redactor: Redactor,
) -> tuple[str, int, int]:
    """Redact `raw_line` and adjust 1-based `(col1, length)` so carets align without leaking."""
    safe_line = redactor.text(raw_line)
    col0 = max(0, col1 - 1)
    if safe_line == raw_line:
        clamped_col = min(col0, max(0, len(safe_line)))
        max_len = max(1, len(safe_line) - clamped_col) if clamped_col < len(safe_line) else 1
        return safe_line, clamped_col + 1, max(1, min(length, max_len))
    safe_prefix = redactor.text(raw_line[:col0])
    safe_token = redactor.text(raw_line[col0 : col0 + max(1, length)])
    if safe_token and safe_line.startswith(safe_prefix + safe_token):
        return safe_line, len(safe_prefix) + 1, len(safe_token)
    approx_col0 = min(len(safe_prefix), max(0, len(safe_line) - 1))
    redacted_idx = safe_line.find(REDACTED, max(0, approx_col0 - 2))
    if redacted_idx != -1 and redacted_idx <= approx_col0 + 2:
        return safe_line, redacted_idx + 1, len(REDACTED)
    max_len = max(1, len(safe_line) - approx_col0)
    return safe_line, approx_col0 + 1, max(1, min(len(safe_token) or length, max_len))


def _window_code_line(
    safe_line: str,
    col1: int,
    length: int,
    max_width: int = _MAX_DISPLAY_LINE,
    *,
    ascii_only: bool = False,
) -> tuple[str, int, int]:
    """Crop ultra-long single-line JSON/YAML around `col1` while keeping `^` carets aligned."""
    if len(safe_line) <= max_width:
        return safe_line, col1, length
    marker = "." if ascii_only else "…"
    col0 = max(0, col1 - 1)
    half = max_width // 2
    start = max(0, min(col0 - half // 2, len(safe_line) - max_width))
    end = min(len(safe_line), start + max_width)
    window = safe_line[start:end]
    shifted_col0 = col0 - start
    if start > 0:
        window = marker + window[1:]
        shifted_col0 = max(1, shifted_col0)
    if end < len(safe_line):
        window = window[:-1] + marker
    clamped_len = max(1, min(length, max(1, len(window) - shifted_col0)))
    return window, shifted_col0 + 1, clamped_len


def _doc_url_for(
    command: str,
    operation: str,
    source_path: Path | None,
    detail: str,
) -> str:
    """Select the published documentation URL matching the failing command or manifest."""
    if source_path is not None and source_path.suffix.lower() in (".yaml", ".yml"):
        return f"{SITE}reference/configuration/narwhalfleet/"
    if (
        source_path is not None
        and source_path.suffix.lower() == ".json"
        and ("config " in operation or "fleet" in operation or "narwhal.fleet" in detail)
    ):
        return f"{SITE}reference/configuration/router-fleet-file/"
    if command != "narwhal" and command.startswith("narwhal-"):
        return f"{SITE}reference/cli/{command}/"
    head = operation.split()[0] if operation.split() else ""
    if head in ("deploy", "fleet", "dev", "profile", "check", "trial", "journal", "what-if"):
        return f"{SITE}reference/cli/{head}/"
    return f"{SITE}reference/cli/narwhal/"


def _fix_hint_for(
    command: str,
    operation: str,
    detail: str,
    source_path: Path | None,
    error: BaseException | None,
) -> str:
    """Build an actionable one-line `Fix` command or remediation hint."""
    lower = detail.lower()
    if start := re.search(r"start (?:one|it) with (narwhal .+)$", detail):
        return start[1]
    if "belong to different fleets" in lower:
        return "Pass --router only for the routers of one fleet"
    if "name the fleet with --fleet" in lower:
        if "--router" in lower:
            return "Pass --fleet FILE, or --router URL for each router"
        return "Pass --fleet FILE, --namespace NAME, or --run DIR"
    if (
        "write one with narwhal deploy init" in lower
        or "write it with narwhal deploy init" in lower
    ):
        if "--target local" in lower:
            return "narwhal deploy init --target local"
        return "narwhal deploy init"
    if (
        isinstance(error, FileNotFoundError)
        or "no such file or directory" in lower
        or ("does not exist" in lower and source_path is not None and not source_path.exists())
    ):
        if "deploy" in operation or (
            source_path is not None and source_path.name == "narwhal-fleet.yaml"
        ):
            return "Create a manifest with narwhal deploy init, or pass --fleet FILE"
        return "Check the file path, or initialize a manifest with narwhal deploy init"
    if "chmod 600" in lower and source_path is not None:
        return "Restrict the secrets file permissions to mode 0600, then retry"
    if isinstance(error, json.JSONDecodeError):
        target = f" --fleet {source_path}" if source_path is not None else ""
        return (
            f"Repair the JSON syntax at line {error.lineno}, "
            f"then run narwhal config validate{target}"
        )
    if "is not valid yaml" in lower and source_path is not None:
        return (
            f"Repair the YAML syntax in {source_path}, "
            f"then run narwhal config validate --fleet {source_path}"
        )
    if "cannot diff" in lower:
        return (
            "Pass two JSON router-fleet files or two YAML NarwhalFleet manifests "
            "to narwhal config diff"
        )
    if source_path is not None and source_path.is_file():
        return (
            f"Update {source_path}, then verify with narwhal config validate --fleet {source_path}"
        )
    if operation.startswith("doctor") or "prerequisite" in lower or "docker" in lower:
        return "narwhal doctor"
    if operation.startswith("fleet"):
        return "narwhal deploy status"
    if command == "narwhal" and operation:
        family = operation.split()[0]
        return f"narwhal {family} --help"
    return f"{command} --help"


def _build_snippet_lines(
    raw_text: str,
    spans: Sequence[SourceSpan],
    redactor: Redactor,
    theme: NarwhalTheme,
    *,
    max_width: int | None = None,
    ascii_only: bool = False,
) -> list[Text]:
    """Render frameless left-gutter (`│`) source snippet lines with `^` caret spans."""
    raw_lines = raw_text.splitlines()
    if not raw_lines or not spans:
        return []
    bar = "|" if ascii_only else "│"
    ellipsis = "..." if ascii_only else "…"
    max_line_no = min(len(raw_lines), max(span.line + 1 for span in spans))
    num_width = max(2, len(str(max_line_no)))
    pad_gutter = " " * num_width
    gutter_cols = num_width + 4
    code_limit = (
        max(20, min(_MAX_DISPLAY_LINE, max_width - gutter_cols))
        if max_width is not None
        else _MAX_DISPLAY_LINE
    )
    gutter_style = theme.rule if not theme.no_color else ""
    caret_style = theme.bad if not theme.no_color else ""
    loc_style = theme.muted if not theme.no_color else ""

    rendered: list[Text] = []
    for index, span in enumerate(spans):
        if index > 0:
            rendered.append(Text(f" {pad_gutter} {bar}", style=gutter_style))
        loc_row = Text.assemble(
            (f" {pad_gutter}--> ", gutter_style),
            (f"{span.path}:{span.line}:{span.column}", loc_style),
        )
        loc_row.overflow = "fold"
        rendered.append(loc_row)
        rendered.append(Text(f" {pad_gutter} {bar}", style=gutter_style))
        start_line = max(1, span.line - 1)
        end_line = min(len(raw_lines), span.line + 1)
        for line_no in range(start_line, end_line + 1):
            orig_code = raw_lines[line_no - 1]
            raw_code = orig_code.expandtabs(2)
            if line_no == span.line:
                col0 = max(0, min(span.column - 1, len(orig_code)))
                end0 = min(len(orig_code), col0 + max(1, span.length))
                exp_col1 = len(orig_code[:col0].expandtabs(2)) + 1
                exp_len = max(1, len(orig_code[:end0].expandtabs(2)) - (exp_col1 - 1))
                safe_code, safe_col1, safe_len = _redact_line_and_span(
                    raw_code,
                    exp_col1,
                    exp_len,
                    redactor,
                )
                shown_code, shown_col1, shown_len = _window_code_line(
                    safe_code,
                    safe_col1,
                    safe_len,
                    max_width=code_limit,
                    ascii_only=ascii_only,
                )
                rendered.append(
                    Text.assemble(
                        (
                            f" {line_no:>{num_width}} {bar} ",
                            theme.strong if not theme.no_color else "",
                        ),
                        (shown_code, ""),
                    )
                )
                carets = " " * max(0, shown_col1 - 1) + "^" * max(1, shown_len)
                safe_label = redactor.text(span.label)
                if max_width is not None and safe_label:
                    avail_label = max_width - gutter_cols - len(carets) - 1
                    if avail_label <= len(ellipsis):
                        safe_label = ""
                    elif len(safe_label) > avail_label:
                        safe_label = safe_label[: avail_label - len(ellipsis)] + ellipsis
                caret_row = Text.assemble(
                    (f" {pad_gutter} {bar} ", gutter_style),
                    (carets, caret_style),
                )
                if safe_label:
                    caret_row.append(f" {safe_label}", style=caret_style)
                rendered.append(caret_row)
            else:
                safe_context = redactor.text(raw_code)
                if len(safe_context) > code_limit:
                    safe_context = safe_context[: code_limit - len(ellipsis)] + ellipsis
                rendered.append(
                    Text.assemble(
                        (f" {line_no:>{num_width}} {bar} ", gutter_style),
                        (safe_context, theme.muted if not theme.no_color else ""),
                    )
                )
    rendered.append(Text(f" {pad_gutter} {bar}", style=gutter_style))
    return rendered


def has_source_diagnostic(
    *,
    detail: str,
    operation: str = "",
    error: BaseException | None = None,
    source_path: Path | None = None,
) -> bool:
    """Return True when `source_path` or error text yields a YAML/JSON source snippet."""
    resolved = source_path or infer_source_path(detail, operation)
    raw_text = _read_source_file(resolved)
    if raw_text is None or resolved is None:
        return False
    problems = _split_problems(detail, error)
    return bool(locate_spans(resolved, problems, error=error, text=raw_text))


def _compose_diagnostic_rows(
    *,
    command: str,
    operation: str,
    detail: str,
    error: BaseException | None,
    source_path: Path | None,
    problems: Sequence[str] | None,
    theme: NarwhalTheme,
    include_hints: bool,
    max_width: int | None,
    ascii_only: bool,
) -> list[Text]:
    """Assemble redacted headline, source snippet, and remediation `Text` rows."""
    resolved_path = source_path if source_path is not None else infer_source_path(detail, operation)
    if resolved_path is not None and _is_secret_file(resolved_path):
        resolved_path = None
    raw_text = _read_source_file(resolved_path) or ""
    redactor = _build_redactor(raw_text)

    problem_list = (
        [str(item) for item in problems if str(item).strip()]
        if problems
        else _split_problems(detail, error)
    )
    spans = (
        locate_spans(resolved_path, problem_list, error=error, text=raw_text)
        if resolved_path is not None and raw_text
        else []
    )

    rows: list[Text] = []
    safe_command = redactor.text(command)
    safe_operation = redactor.text(operation)
    headlines = [redactor.text(item) for item in (problems if problems else [detail])]
    for headline in headlines:
        line = Text(overflow="fold")
        prefix = f"{safe_command}: {safe_operation}: " if safe_operation else f"{safe_command}: "
        line.append(prefix, style=theme.bad if not theme.no_color else "")
        line.append(headline)
        rows.append(line)

    if spans:
        rows.extend(
            _build_snippet_lines(
                raw_text,
                spans,
                redactor,
                theme,
                max_width=max_width,
                ascii_only=ascii_only,
            )
        )

    if include_hints:
        bar = "|" if ascii_only else "│"
        gutter_pad = (
            " " * max(2, len(str(max((s.line + 1 for s in spans), default=1)))) if spans else " "
        )
        gutter_prefix = f" {gutter_pad} {bar} " if spans else f"  {bar} "
        gutter_style = theme.rule if not theme.no_color else ""
        fix_text = redactor.text(_fix_hint_for(command, operation, detail, resolved_path, error))
        doc_url = _doc_url_for(command, operation, resolved_path, detail)
        fix_row = Text.assemble(
            (gutter_prefix, gutter_style),
            ("Fix:  ", theme.strong if not theme.no_color else ""),
            (fix_text, theme.command if not theme.no_color else ""),
            overflow="fold",
        )
        docs_row = Text.assemble(
            (gutter_prefix, gutter_style),
            ("Docs: ", theme.strong if not theme.no_color else ""),
            osc8_link(doc_url, doc_url, theme=theme, no_color=theme.no_color),
            overflow="fold",
        )
        rows.extend([fix_row, docs_row])
    return rows


def build_diagnostic_renderable(
    *,
    command: str,
    operation: str,
    detail: str,
    error: BaseException | None = None,
    source_path: Path | None = None,
    problems: Sequence[str] | None = None,
    theme: NarwhalTheme | None = None,
    width: int | None = None,
    ascii_only: bool = False,
    include_hints: bool = True,
) -> RenderableType:
    """Build a frameless left-gutter diagnostic renderable with redacted source snippets."""
    resolved = active_theme() if theme is None else theme
    rows = _compose_diagnostic_rows(
        command=command,
        operation=operation,
        detail=detail,
        error=error,
        source_path=source_path,
        problems=problems,
        theme=resolved,
        include_hints=include_hints,
        max_width=width,
        ascii_only=ascii_only,
    )
    return Group(*rows)


def render_diagnostic(
    *,
    command: str,
    operation: str,
    detail: str,
    error: BaseException | None = None,
    source_path: Path | None = None,
    problems: Sequence[str] | None = None,
    file: TextIO | None = None,
    width: int | None = None,
    include_hints: bool = True,
) -> None:
    """Render a frameless left-gutter (`│`) diagnostic with redacted source snippets to `file`."""
    stream = sys.stderr if file is None else file
    console = render_console(file=stream, width=width)
    theme = active_theme()
    if not console.is_terminal and color_mode() != "always":
        from .console import NO_COLOR_THEME

        theme = NO_COLOR_THEME
    rows = _compose_diagnostic_rows(
        command=command,
        operation=operation,
        detail=detail,
        error=error,
        source_path=source_path,
        problems=problems,
        theme=theme,
        include_hints=include_hints,
        max_width=width,
        ascii_only=bool(console.options.ascii_only),
    )
    soft_wrap = width is None
    for row in rows:
        console.print(row, soft_wrap=soft_wrap)
