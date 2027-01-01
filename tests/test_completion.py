"""Tests for `narwhal completion` script generation, dynamic workspace candidates, and install."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from narwhal import command, completion

STANDALONE_COMMANDS = (
    "narwhal-serve",
    "narwhal-check",
    "narwhal-profile",
    "narwhal-engine",
    "narwhal-attest",
    "narwhal-witness",
)


def _populate_workspace(base: Path) -> None:
    ssh_limits = base / ".narwhal" / "runs" / "prod-ssh" / "stages" / "fleet-limits" / "attempt-1"
    ssh_limits.mkdir(parents=True)
    (ssh_limits / "fleet.json").write_text(
        json.dumps({"engines": [{"iid": "ssh-eng-a"}, {"iid": "ssh-eng-b"}]}),
        encoding="utf-8",
    )
    (base / ".narwhal" / "runs" / "prod-ssh" / "run.json").write_text(
        json.dumps(
            {
                "target": "ssh",
                "stages": {
                    "engine-start[engine-5]": {"status": "passed"},
                    "router-start[router-0]": {"status": "passed"},
                },
            }
        ),
        encoding="utf-8",
    )
    k8s_run = base / ".narwhal" / "runs" / "k8s-ns"
    k8s_run.mkdir(parents=True)
    (k8s_run / "run.json").write_text(
        json.dumps({"target": "kubernetes", "stages": {"roles[engine-3]": {"status": "passed"}}}),
        encoding="utf-8",
    )
    local_run = base / "runs" / "dev" / "run-01"
    local_run.mkdir(parents=True)
    (local_run / "fleet.json").write_text(
        json.dumps({"engines": [{"iid": "local-e0"}]}, indent=2),
        encoding="utf-8",
    )
    (base / "custom-template.json").write_text("{}", encoding="utf-8")


def _run_bash_complete(script_path: Path, cwd: Path, words: list[str]) -> set[str]:
    quoted_words = " ".join(json.dumps(word) for word in words)
    cword = len(words) - 1
    harness = (
        f"source {json.dumps(str(script_path))}\n"
        f"COMP_WORDS=({quoted_words})\n"
        f"COMP_CWORD={cword}\n"
        "COMPREPLY=()\n"
        "_narwhal_completion\n"
        'printf "%s\\n" "${COMPREPLY[@]}"\n'
    )
    proc = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", harness],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return {line for line in proc.stdout.splitlines() if line}


@pytest.mark.timeout(20)
@pytest.mark.parametrize("shell", list(completion.SHELLS))
def test_completion_emits_scripts_covering_commands_standalone_binaries_and_choices(capsys, shell):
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
        "cordon",
        "restore",
        "autoscale",
        "bash",
        "powershell",
        "install",
        flag,
        theme_flag,
        *STANDALONE_COMMANDS,
        "inspect-host",
    ):
        assert expected in out

    if shell == "bash" and shutil.which("bash"):
        subprocess.run(["bash", "-n"], input=out, text=True, check=True)
    if shell == "zsh":
        assert "#compdef narwhal " in out
        assert "_describe -t commands 'command' subcommands" in out
        assert "_describe -t options 'option' options" in out
        assert "'deploy:Deploy a fleet to SSH hosts, Kubernetes, or this workstation'" in out
        assert 'if [[ "$cur" != -* ]]; then' in out
        if shutil.which("zsh"):
            subprocess.run(["zsh", "-n"], input=out, text=True, check=True)
    if shell == "fish":
        assert "; and " in out
        assert "not __fish_seen_subcommand_from" in out
        assert " fleet and __fish_seen_subcommand_from" not in out
        assert " -d " in out
    if shell == "powershell":
        assert "Register-ArgumentCompleter -Native -CommandName" in out
        assert "[System.Management.Automation.CompletionResult]::new" in out
        assert "'--fleet' { return }" in out
        if shutil.which("pwsh"):
            subprocess.run(
                [
                    "pwsh",
                    "-NoLogo",
                    "-NoProfile",
                    "-Command",
                    "$errors = $null; "
                    "[void][System.Management.Automation.Language.Parser]::ParseInput("
                    "[Console]::In.ReadToEnd(), [ref]$null, [ref]$errors); "
                    "if ($errors) { exit 1 }",
                ],
                input=out,
                text=True,
                check=True,
            )


@pytest.mark.parametrize("shell", list(completion.SHELLS))
def test_completion_supports_json_output_for_every_shell(capsys, shell):
    status = command.main(["completion", shell, "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert status == 0
    assert payload["status"] == "success"
    assert payload["data"]["shell"] == shell
    assert "narwhal-engine" in payload["data"]["script"]


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")
def test_bash_completion_resolves_workspace_runs_engines_stages_roles_templates_and_standalone(
    tmp_path, capsys
):
    _populate_workspace(tmp_path)
    assert command.main(["completion", "bash"]) == 0
    script_file = tmp_path / "narwhal.bash"
    script_file.write_text(capsys.readouterr().out, encoding="utf-8")

    run_replies = _run_bash_complete(
        script_file, tmp_path, ["narwhal", "deploy", "logs", "--run", ""]
    )
    assert {".narwhal/runs/prod-ssh", ".narwhal/runs/k8s-ns", "runs/dev"} <= run_replies

    reuse_replies = _run_bash_complete(
        script_file, tmp_path, ["narwhal", "deploy", "run", "--reuse-from", ""]
    )
    assert {".narwhal/runs/prod-ssh", ".narwhal/runs/k8s-ns"} <= reuse_replies

    drain_replies = _run_bash_complete(script_file, tmp_path, ["narwhal", "fleet", "drain", ""])
    assert {"ssh-eng-a", "ssh-eng-b", "local-e0"} <= drain_replies

    fleet_log_replies = _run_bash_complete(script_file, tmp_path, ["narwhal", "fleet", "logs", ""])
    assert {
        "routers",
        "engines",
        "all",
        "router",
        "standby-router",
        "load-balancer",
        "witness",
        "engine-5",
        "engine-3",
        "router-0",
        "ssh-eng-a",
        "local-e0",
    } <= fleet_log_replies

    stage_replies = _run_bash_complete(
        script_file, tmp_path, ["narwhal", "deploy", "logs", "--stage", ""]
    )
    assert {"discover", "fleet-limits", "router-start", "package", "verify"} <= stage_replies

    role_replies = _run_bash_complete(
        script_file, tmp_path, ["narwhal", "deploy", "logs", "--role", ""]
    )
    assert {
        "router",
        "standby-router",
        "load-balancer",
        "witness",
        "engine-5",
        "engine-3",
        "router-0",
    } <= role_replies

    restart_roles = _run_bash_complete(
        script_file, tmp_path, ["narwhal", "fleet", "restart", "--role", ""]
    )
    assert restart_roles == {"router", "standby-router"}

    tpl_replies = _run_bash_complete(
        script_file, tmp_path, ["narwhal", "deploy", "init", "--template", ""]
    )
    assert {"reference-v1", "reference-v1.json", "custom-template.json"} <= tpl_replies

    engine_cmds = _run_bash_complete(script_file, tmp_path, ["narwhal-engine", ""])
    assert {"inspect-host", "prepare", "check", "start", "probe", "logs"} <= engine_cmds

    engine_prep = _run_bash_complete(script_file, tmp_path, ["narwhal-engine", "prepare", "--"])
    assert {"--out", "--backend"} <= engine_prep

    serve_opts = _run_bash_complete(script_file, tmp_path, ["/usr/local/bin/narwhal-serve", "--"])
    assert {"--fleet", "--host", "--port", "--lease-url"} <= serve_opts

    check_opts = _run_bash_complete(script_file, tmp_path, ["narwhal-check", "--"])
    assert {"--fleet", "--ring", "--calibrate-first-token"} <= check_opts

    profile_opts = _run_bash_complete(script_file, tmp_path, ["narwhal-profile", "--"])
    assert {"--fleet", "--export-card", "--verify-card"} <= profile_opts

    attest_opts = _run_bash_complete(script_file, tmp_path, ["narwhal-attest", "--"])
    assert {"--document", "--engine-base", "--hca"} <= attest_opts

    witness_opts = _run_bash_complete(script_file, tmp_path, ["narwhal-witness", "--"])
    assert {"--state", "--host", "--port", "--max-ttl"} <= witness_opts

    until_replies = _run_bash_complete(
        script_file, tmp_path, ["narwhal", "deploy", "run", "--until", ""]
    )
    assert "router-start" in until_replies
    assert "package" not in until_replies
    assert "verify" not in until_replies

    whatif_cards = _run_bash_complete(script_file, tmp_path, ["narwhal", "what-if", "--card", ""])
    assert len(whatif_cards) >= 1

    verify_cards = _run_bash_complete(
        script_file, tmp_path, ["narwhal", "card", "verify", "--card", "custom-"]
    )
    assert verify_cards == {"custom-template.json"}

    marker = tmp_path / "pwned.txt"
    hazard_json = tmp_path / f"$(touch {marker.name}).json"
    spaced_json = tmp_path / "template with space.json"
    hazard_json.write_text("{}", encoding="utf-8")
    spaced_json.write_text("{}", encoding="utf-8")
    safe_tpls = _run_bash_complete(
        script_file, tmp_path, ["narwhal", "deploy", "init", "--template", ""]
    )
    assert not marker.exists()
    assert hazard_json.name in safe_tpls
    assert spaced_json.name in safe_tpls


def test_completion_install_dry_run_custom_path_and_default_home_paths(
    tmp_path, monkeypatch, capsys
):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("ZDOTDIR", raising=False)
    monkeypatch.setenv("SHELL", "/bin/zsh")

    status = command.main(["completion", "install", "--dry-run"])
    out = capsys.readouterr().out
    expected_zsh = home / ".zfunc" / "_narwhal"
    assert status == 0
    assert "Would install zsh completions" in out
    assert str(expected_zsh) in out
    assert "fpath" in out
    assert not expected_zsh.exists()

    status_json = command.main(
        ["completion", "install", "--shell", "powershell", "--dry-run", "--format", "json"]
    )
    payload = json.loads(capsys.readouterr().out)
    expected_ps = home / ".config" / "powershell" / "narwhal-completion.ps1"
    assert status_json == 0
    assert payload["data"] == {
        "shell": "powershell",
        "path": str(expected_ps),
        "installed": False,
        "dry_run": True,
    }
    assert not expected_ps.exists()

    custom_dest = tmp_path / "completions" / "narwhal.fish"
    install_code = command.main(
        [
            "completion",
            "install",
            "--shell",
            "fish",
            "--path",
            str(custom_dest),
            "--format",
            "json",
        ]
    )
    install_payload = json.loads(capsys.readouterr().out)
    assert install_code == 0
    assert install_payload["status"] == "success"
    assert install_payload["data"] == {
        "shell": "fish",
        "path": str(custom_dest),
        "installed": True,
        "dry_run": False,
    }
    assert install_payload["artifacts"] == [
        {"kind": "completion", "path": str(custom_dest), "state": "created"}
    ]
    assert custom_dest.is_file()
    assert "complete -c narwhal" in custom_dest.read_text(encoding="utf-8")

    monkeypatch.setenv("SHELL", "/bin/bash")
    bash_code = command.main(["completion", "install"])
    bash_out = capsys.readouterr().out
    expected_bash = home / ".local" / "share" / "bash-completion" / "completions" / "narwhal"
    assert bash_code == 0
    assert "Installed bash completions" in bash_out
    assert "source" in bash_out
    assert expected_bash.is_file()

    real_home = tmp_path / "real-home"
    real_home.mkdir()
    linked_home = tmp_path / "linked-home"
    os.symlink(real_home, linked_home)
    monkeypatch.setenv("HOME", str(linked_home))
    linked_home_code = command.main(["completion", "install", "--shell", "fish"])
    capsys.readouterr()
    assert linked_home_code == 0
    assert (real_home / ".config" / "fish" / "completions" / "narwhal.fish").is_file()


def test_completion_install_refuses_symlinks_and_rejects_misplaced_flags(
    tmp_path, monkeypatch, capsys
):
    victim = tmp_path / "victim.txt"
    victim.write_text("do-not-overwrite", encoding="utf-8")
    link = tmp_path / "symlink-target"
    os.symlink(victim, link)

    code = command.main(
        ["completion", "install", "--shell", "bash", "--path", str(link), "--format", "json"]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["status"] == "invalid_input"
    assert any("symbolic link" in err["message"] for err in payload["errors"])
    assert victim.read_text(encoding="utf-8") == "do-not-overwrite"

    dry_code = command.main(
        ["completion", "install", "--shell", "bash", "--path", str(link), "--dry-run"]
    )
    capsys.readouterr()
    assert dry_code == 2
    assert victim.read_text(encoding="utf-8") == "do-not-overwrite"

    real_dir = tmp_path / "real-dir"
    real_sub = real_dir / "sub"
    real_sub.mkdir(parents=True)
    dir_link = tmp_path / "linked-dir"
    os.symlink(real_sub, dir_link)
    nested_via_link = dir_link / "nested" / "narwhal"
    parent_link_code = command.main(
        ["completion", "install", "--shell", "bash", "--path", str(nested_via_link)]
    )
    capsys.readouterr()
    assert parent_link_code == 2
    assert not (real_sub / "nested").exists()

    dotdot_via_link = f"{dir_link}/../escaped"
    dotdot_code = command.main(
        ["completion", "install", "--shell", "bash", "--path", dotdot_via_link]
    )
    capsys.readouterr()
    assert dotdot_code == 2
    assert not (real_dir / "escaped").exists()

    monkeypatch.delenv("SHELL", raising=False)
    monkeypatch.delenv("PSModulePath", raising=False)
    undetected = command.main(["completion", "install", "--format", "json"])
    undetected_payload = json.loads(capsys.readouterr().out)
    assert undetected == 2
    assert undetected_payload["status"] == "invalid_input"

    misplaced = command.main(["completion", "bash", "--dry-run", "--format", "json"])
    misplaced_payload = json.loads(capsys.readouterr().out)
    assert misplaced == 2
    assert misplaced_payload["status"] == "invalid_input"
