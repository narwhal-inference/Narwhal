"""Check that the image has each pinned distribution at its exact release."""

# Usage: python3 check_packages.py NAME==VERSION ...
# Local version labels (such as +cu130) match their release; exits 1 on mismatch or missing package.

from __future__ import annotations

import sys
from importlib.metadata import PackageNotFoundError, version


def main(pins: list[str]) -> int:
    """Verify every NAME==VERSION pin against installed package metadata."""
    failed = False
    for pin in pins:
        name, _, release = pin.partition("==")
        try:
            installed = version(name)
        except PackageNotFoundError:
            installed = "missing"
        print(f"{name}=={installed}")
        if installed.split("+", 1)[0] != release:
            print(f"{name} must be {release}", file=sys.stderr)
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
