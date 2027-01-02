"""Node.js binary discovery and optional `nodejs-wheel-binaries` installer."""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path

OLDEST = 22
REQUIREMENT = "nodejs-wheel-binaries>=22,<25"
INSTALL = "pip install 'narwhal-inference[app]'"
HEAP = ("--max-old-space-size=32", "--max-semi-space-size=1", "--optimize-for-size")


def _packaged() -> Path | None:
    spec = importlib.util.find_spec("nodejs_wheel")
    for location in (spec.submodule_search_locations or ()) if spec is not None else ():
        for name in ("bin/node", "node.exe"):
            path = Path(location) / name
            if path.is_file():
                return path
    return None


def _program(node: Path) -> Path | None:
    try:
        shown = subprocess.run(
            [str(node), "-p", "process.version + ' ' + process.execPath"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    found = re.fullmatch(r"v(\d+)\.\S+ (.+)", shown)
    return Path(found[2]) if found and int(found[1]) >= OLDEST else None


def find() -> Path | None:
    """Executable path of a packaged or system Node.js 22+ binary, or None."""
    on_path = shutil.which("node")
    for node in (_packaged(), Path(on_path) if on_path else None):
        if node is not None and (program := _program(node)) is not None:
            return program
    return None


def install() -> bool:
    """Install `nodejs-wheel-binaries` via `pip` and return whether it succeeded."""
    if importlib.util.find_spec("pip") is None:
        return False
    done = subprocess.run([sys.executable, "-m", "pip", "install", REQUIREMENT], check=False)
    importlib.invalidate_caches()
    return done.returncode == 0
