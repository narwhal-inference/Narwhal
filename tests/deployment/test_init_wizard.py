"""Tests for the zero-flag interactive `narwhal deploy init` wizard."""

from __future__ import annotations

import io
import stat
from pathlib import Path

from narwhal import command
from narwhal.deployment.spec import init_wizard
from narwhal.terminal.keys import KeyStream


def test_wizard_eligible_only_without_init_flags():
    assert init_wizard.wizard_eligible(["deploy", "init"]) is True
    assert init_wizard.wizard_eligible(["--color", "never", "deploy", "init"]) is False
    assert init_wizard.wizard_eligible(["deploy", "init", "--target", "local"]) is False
    assert init_wizard.wizard_eligible(["deploy", "init", "--hosts", "a,b"]) is False
    assert init_wizard.wizard_eligible(None) is False


def test_local_wizard_writes_fleet_yaml(tmp_path: Path):
    out = io.StringIO()
    stream = KeyStream(
        [
            "ENTER",  # local (first choice)
            "ENTER",  # default template
            "ENTER",  # 4 engines
            "ENTER",  # 18000 port base
            "ENTER",  # auto accelerator
            "ENTER",  # write
        ]
    )

    code = init_wizard.run_init_wizard(keys=stream, out_stream=out, cwd=tmp_path)

    assert code == 0
    written = tmp_path / "runs" / "dev" / "fleet.yaml"
    assert written.is_file()
    text = written.read_text(encoding="utf-8")
    assert "engineCount: 4" in text
    assert "portBase: 18000" in text
    assert "narwhal doctor --target local" in out.getvalue()
    assert command.main(["config", "validate", "--fleet", str(written)]) == 0


def test_ssh_wizard_warns_under_three_hosts_and_writes_0600_secrets(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    out = io.StringIO()
    stream = KeyStream(
        [
            "DOWN",
            "ENTER",  # ssh
            "ENTER",  # default name
            "ENTER",  # default 2 hosts
            "ENTER",  # default known_hosts
            "ENTER",  # default model
            "ENTER",  # default backend
            "ENTER",  # auto transport
            "DOWN",
            "ENTER",  # router-pair (triggers < 3 host warning)
            "ENTER",  # TTFT 2.0
            "ENTER",  # TPOT 0.05
            "ENTER",  # offline draft manifest
        ]
    )

    code = init_wizard.run_init_wizard(keys=stream, out_stream=out, cwd=tmp_path)

    assert code == 0
    rendered = out.getvalue()
    assert "requires at least 3 hosts" in rendered
    assert "router-pair disabled" in rendered
    manifest = tmp_path / "narwhal-fleet.yaml"
    secrets_file = tmp_path / "narwhal-fleet-secrets.yaml"
    assert manifest.is_file()
    assert secrets_file.is_file()
    mode = stat.S_IMODE(secrets_file.stat().st_mode)
    assert mode == 0o600
    assert "routerToken:" in secrets_file.read_text(encoding="utf-8")
    assert "narwhal-inference.com/v1alpha1" in manifest.read_text(encoding="utf-8")
    assert command.main(["config", "validate", "--fleet", str(manifest)]) == 0

    import pytest

    from narwhal.deployment.spec import fleet_spec

    loaded = fleet_spec.load(manifest, target="ssh", environ={})
    assert loaded.env["NARWHAL_ROUTER_TOKEN"]
    with pytest.raises(FileExistsError):
        init_wizard._write_ssh_draft(
            tmp_path,
            name="first-fleet",
            hosts=["deploy@host-a.example.com", "deploy@host-b.example.com"],
            known_hosts="ssh.known_hosts",
            model="/srv/models/served-model",
            backend="vllm",
            transport="auto",
            router_pair=False,
            ttft_s="2.0",
            tpot_s="0.05",
        )


def test_wizard_esc_cancels_without_writing_files(tmp_path: Path):
    out = io.StringIO()
    stream = KeyStream(["ENTER", "ESC"])

    code = init_wizard.run_init_wizard(keys=stream, out_stream=out, cwd=tmp_path)

    assert code == 130
    assert list(tmp_path.iterdir()) == []
    assert "Cancelled. No files written." in out.getvalue()


def test_non_tty_zero_flag_deploy_init_uses_standard_exit_two(capsys):
    code = command.main(["deploy", "init"])
    err = capsys.readouterr().err
    assert code == 2
    assert "--hosts" in err


def test_ssh_wizard_draft_hf_source_sets_placeholder_revision(tmp_path: Path):
    manifest, _ = init_wizard._write_ssh_draft(
        tmp_path,
        name="hf-fleet",
        hosts=["deploy@host-a.example.com", "deploy@host-b.example.com"],
        known_hosts="ssh.known_hosts",
        model="hf://org/demo-model",
        backend="vllm",
        transport="auto",
        router_pair=False,
        ttft_s="2.0",
        tpot_s="0.05",
    )
    assert command.main(["config", "validate", "--fleet", str(manifest)]) == 0
