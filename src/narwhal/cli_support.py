"""Shared CLI arguments and failure reporting for Narwhal commands."""

from __future__ import annotations

import argparse
import math
import os
import subprocess
import sys
from importlib import metadata

import httpx

from . import command_results as results
from . import provenance
from .observability.tools import METRICS_URL_ENV, listen_address
from .redaction import Redactor
from .terminal.console import color_mode
from .terminal.diagnostics import has_source_diagnostic, render_diagnostic

SITE = "https://docs.narwhal-inference.com/"


def documentation(page: str) -> str:
    """Return the help epilog line linking to a command's reference page."""
    return f"Documentation: {SITE}{page.removesuffix('.md')}/"


def add_version_argument(parser: argparse.ArgumentParser) -> None:
    """Add `--version` to print the installed distribution version."""
    try:
        version = provenance.installed_version() + provenance.install_commit()
    except metadata.PackageNotFoundError:
        version = "unknown (distribution metadata unavailable)"
    parser.add_argument(
        "--version",
        action="version",
        version=f"narwhal-inference {version}",
        help="print the version of the installed narwhal-inference distribution and exit",
    )


def positive_seconds(value: str) -> float:
    """Parse a finite positive duration in seconds (below `10**7`) from a CLI argument."""
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Use a number of seconds") from None
    if not (math.isfinite(seconds) and 0 < seconds < 10**7):
        raise argparse.ArgumentTypeError("Use a positive number of seconds")
    return seconds


def add_tool_metrics_argument(parser: argparse.ArgumentParser) -> None:
    """Add `--metrics-url` for tools that expose progress over HTTP metrics."""
    parser.add_argument(
        "--metrics-url",
        help="http://host:port address of a metrics listener. Its /metrics route reports the "
        "operation, its engines and its progress while the operation runs (default: "
        f"${METRICS_URL_ENV}, or no listener when it is unset)",
    )


def tool_metrics_url(parser: argparse.ArgumentParser, url: str | None) -> str | None:
    """Resolve and validate the tool metrics listen URL from `--metrics-url` or the environment."""
    source = "--metrics-url"
    if url is None:
        url, source = os.environ.get(METRICS_URL_ENV) or None, METRICS_URL_ENV
    if url:
        try:
            listen_address(url, source)
        except ValueError as exc:
            parser.error(str(exc))
    return url


def failure(command: str, operation: str, error: Exception, status: int) -> int:
    """Write a formatted command error to stderr and return `status`."""
    detail = str(error) or type(error).__name__
    if isinstance(error, httpx.HTTPError):
        try:
            request = error.request
        except RuntimeError:
            pass
        else:
            detail = f"{request.method} {request.url}: {detail}"
    elif isinstance(error, subprocess.TimeoutExpired):
        executable = error.cmd[0] if isinstance(error.cmd, (list, tuple)) else error.cmd
        detail = f"{executable} timed out after {error.timeout} seconds"
    source_path = getattr(error, "source_path", None)
    if not results.json_mode() and (
        has_source_diagnostic(
            detail=detail,
            operation=operation,
            error=error,
            source_path=source_path,
        )
        or sys.stderr.isatty()
        or color_mode() == "always"
    ):
        render_diagnostic(
            command=command,
            operation=operation,
            detail=detail,
            error=error,
            source_path=source_path,
            file=sys.stderr,
        )
        return status
    redactor = Redactor()
    print(
        f"{redactor.text(command)}: {redactor.text(operation)}: {redactor.text(detail)}",
        file=sys.stderr,
    )
    return status
