"""Tests for `narwhal completion {bash,zsh,fish}`."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from narwhal import command


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish"])
def test_completion_emits_scripts_covering_commands_and_choices(capsys, shell):
    status = command.main(["completion", shell])
    out = capsys.readouterr().out
    assert status == 0
    flag = "-l color" if shell == "fish" else "--color"
    theme_flag = "-l theme" if shell == "fish" else "--theme"
    for expected in (
        "config",
        "deploy",
        "fleet",
        "dev",
        "what-if",
        "completion",
        "restart",
        "bash",
        flag,
        theme_flag,
    ):
        assert expected in out
    if shell == "bash" and shutil.which("bash"):
        subprocess.run(["bash", "-n"], input=out, text=True, check=True)
    if shell == "zsh":
        assert 'if [[ "$cur" != -* ]]; then' in out
    if shell == "fish":
        assert "; and " in out
        assert "not __fish_seen_subcommand_from" in out
        assert " fleet and __fish_seen_subcommand_from" not in out


def test_completion_supports_json_output(capsys):
    status = command.main(["completion", "bash", "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert status == 0
    assert payload["status"] == "success"
    assert payload["data"]["shell"] == "bash"
    assert "_narwhal_completion" in payload["data"]["script"]
