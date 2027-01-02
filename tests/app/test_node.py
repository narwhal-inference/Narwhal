"""Tests for the choice of the Node binary."""

from __future__ import annotations

from pathlib import Path

import pytest

from narwhal.app import node


@pytest.fixture
def binary(tmp_path):
    """Write a fake `node` executable reporting a given version and resolved path."""

    def write(name, version):
        path = tmp_path / name / "node"
        path.parent.mkdir()
        path.write_text(f"#!/bin/sh\necho {version} /opt/{name}/node\n")
        path.chmod(0o755)
        return path

    return write


@pytest.mark.parametrize(
    ("packaged", "on_path", "expected"),
    [
        ("v24.1.0", "v22.0.0", "packaged"),
        (None, "v22.0.0", "path"),
        (None, "v20.19.0", None),
        ("v18.0.0", "v23.0.0", "path"),
        (None, "nonsense", None),
        (None, None, None),
    ],
    ids=["packaged", "path", "too-old", "old-package", "not-node", "none"],
)
def test_find_gives_the_program_behind_the_newest_usable_command(
    monkeypatch, binary, packaged, on_path, expected
):
    found = {
        "packaged": binary("packaged", packaged) if packaged else None,
        "path": binary("path", on_path) if on_path else None,
        None: None,
    }
    monkeypatch.setattr(node, "_packaged", lambda: found["packaged"])
    monkeypatch.setattr(node.shutil, "which", lambda _: found["path"] and str(found["path"]))

    assert node.find() == (None if expected is None else Path(f"/opt/{expected}/node"))


def test_install_without_pip_changes_nothing(monkeypatch):
    monkeypatch.setattr(node.importlib.util, "find_spec", lambda _: None)
    monkeypatch.setattr(node.subprocess, "run", lambda *_, **__: pytest.fail("ran a command"))

    assert not node.install()
