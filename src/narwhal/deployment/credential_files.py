"""Container credential mounts and shell loader for environment export."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import Any

MOUNT = "/narwhal-credentials"
VOLUME = "narwhal-credentials"
VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Appending x keeps the trailing newlines that command substitution strips.
LOADER = """required=$1
shift
loaded=:
for path in "$0"/*; do
  name=${path##*/}
  case $name in [!A-Za-z_]* | *[!A-Za-z0-9_]*) continue ;; esac
  test -f "$path" || continue
  value=$(cat -- "$path" && printf x) || exit 1
  export "$name=${value%x}"
  test -n "${value%x}" && loaded=$loaded$name:
done
while test -n "$required"; do
  name=${required%%:*}
  case $required in *:*) required=${required#*:} ;; *) required= ;; esac
  case $loaded in *":$name:"*) ;; *)
    echo "credential file $0/$name is missing or empty" >&2
    exit 1 ;;
  esac
done
exec "$@"
"""


def prefix(required: Iterable[str] = ()) -> tuple[str, ...]:
    """Build the shell loader prefix that verifies non-empty required credential files."""
    names = sorted(set(required))
    for name in names:
        if not VARIABLE.fullmatch(name):
            raise ValueError(f"invalid credential variable name {name!r}")
    return ("/bin/sh", "-c", LOADER, MOUNT, ":".join(names))


def command(argv: Sequence[str], required: Iterable[str] = ()) -> list[str]:
    """Build a command that exports mounted credential files and executes `argv`."""
    return [*prefix(required), *argv]


def secret_volume(name: str, files: Sequence[tuple[str, str, str]]) -> dict[str, Any]:
    """Build a projected Kubernetes volume that maps Secret keys to variable-named files."""
    return {
        "name": name,
        "projected": {
            "defaultMode": 0o444,
            "sources": [
                {"secret": {"name": secret, "items": [{"key": key, "path": variable}]}}
                for variable, secret, key in files
            ],
        },
    }


def mount(volume: str = VOLUME) -> dict[str, Any]:
    """Build a read-only container volume mount at the credential path."""
    return {"name": volume, "mountPath": MOUNT, "readOnly": True}
