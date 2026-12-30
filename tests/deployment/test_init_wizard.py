"""Tests for the interactive frameless `narwhal deploy init` stepper and Kubernetes init."""

from __future__ import annotations

import io
import json
import re
import stat
from pathlib import Path

import pytest
import yaml
from rich.console import Console

from narwhal import command
from narwhal.backends import DEFAULT_BACKEND, names
from narwhal.deployment.kubernetes import cli as kubernetes_cli
from narwhal.deployment.spec import deploy_init, fleet_spec, init_wizard
from narwhal.terminal.console import (
    DARK_THEME,
    LIGHT_THEME,
    NO_COLOR_THEME,
    reset_theme_mode,
    set_theme_mode,
)
from narwhal.terminal.keys import PASTE_PREFIX, RESIZE_KEY, KeyStream
from narwhal.terminal.stepper import FramelessStepper, Step, TextBuffer

ANSI_CSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
ANSI_SGR = re.compile(r"\x1b\[[0-9;]*m")
BOX_CORNERS = ("╭", "╮", "╰", "╯", "┌", "┐", "└", "┘")


def _plain(raw: str) -> str:
    """Strip ANSI CSI control sequences from `raw` terminal output."""
    return ANSI_CSI.sub("", raw)


def test_wizard_eligible_only_without_init_flags():
    assert init_wizard.wizard_eligible(["deploy", "init"]) is True
    assert init_wizard.wizard_eligible(["--color", "never", "deploy", "init"]) is False
    assert init_wizard.wizard_eligible(["deploy", "init", "--target", "local"]) is False
    assert init_wizard.wizard_eligible(["deploy", "init", "--hosts", "a,b"]) is False
    assert init_wizard.wizard_eligible(None) is False


def test_local_wizard_writes_fleet_yaml(tmp_path: Path):
    out = io.StringIO()
    stream = KeyStream(["ENTER", "ENTER", "ENTER", "ENTER", "ENTER", "ENTER"])

    code = init_wizard.run_init_wizard(keys=stream, out_stream=out, cwd=tmp_path)

    assert code == 0
    written = tmp_path / "runs" / "dev" / "fleet.yaml"
    assert written.is_file()
    text = written.read_text(encoding="utf-8")
    assert "engineCount: 4" in text
    assert "portBase: 18000" in text
    rendered = _plain(out.getvalue())
    assert "narwhal doctor --target local" in rendered
    assert not any(corner in rendered for corner in BOX_CORNERS)
    assert command.main(["config", "validate", "--fleet", str(written)]) == 0


def test_ssh_wizard_warns_under_three_hosts_and_writes_0600_secrets(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    out = io.StringIO()
    stream = KeyStream(
        [
            "DOWN",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "DOWN",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
        ]
    )

    code = init_wizard.run_init_wizard(keys=stream, out_stream=out, cwd=tmp_path)

    assert code == 0
    rendered = _plain(out.getvalue())
    assert "requires at least 3 hosts" in rendered
    assert "router-pair disabled" in rendered
    assert not any(corner in rendered for corner in BOX_CORNERS)
    manifest = tmp_path / "narwhal-fleet.yaml"
    secrets_file = tmp_path / "narwhal-fleet-secrets.yaml"
    assert manifest.is_file()
    assert secrets_file.is_file()
    mode = stat.S_IMODE(secrets_file.stat().st_mode)
    assert mode == 0o600
    secrets_doc = yaml.safe_load(secrets_file.read_text(encoding="utf-8"))
    assert "routerToken" in secrets_doc
    assert secrets_doc["routerToken"] not in rendered
    assert "narwhal-inference.com/v1alpha1" in manifest.read_text(encoding="utf-8")
    assert command.main(["config", "validate", "--fleet", str(manifest)]) == 0

    loaded = fleet_spec.load(manifest, target="ssh", environ={})
    assert loaded.env["NARWHAL_ROUTER_TOKEN"]
    with pytest.raises(FileExistsError):
        init_wizard._write_ssh_draft(
            tmp_path,
            name="first-fleet",
            hosts=["deploy@host-a.example.com", "deploy@host-b.example.com"],
            known_hosts="ssh.known_hosts",
            model="/srv/models/served-model",
            backend=DEFAULT_BACKEND,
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
    assert "Cancelled. No files written." in _plain(out.getvalue())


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
        backend=DEFAULT_BACKEND,
        transport="auto",
        router_pair=False,
        ttft_s="2.0",
        tpot_s="0.05",
    )
    assert command.main(["config", "validate", "--fleet", str(manifest)]) == 0


def test_idle_timeouts_produce_zero_duplicate_frames(tmp_path: Path):
    out_direct = io.StringIO()
    code_direct = init_wizard.run_init_wizard(
        keys=KeyStream(["ENTER", "ESC"]),
        out_stream=out_direct,
        cwd=tmp_path,
    )
    out_idle = io.StringIO()
    code_idle = init_wizard.run_init_wizard(
        keys=KeyStream([None, None, None, None, "ENTER", None, None, None, "ESC"]),
        out_stream=out_idle,
        cwd=tmp_path,
    )

    assert code_direct == code_idle == 130
    assert out_idle.getvalue() == out_direct.getvalue()
    assert not any(corner in out_idle.getvalue() for corner in BOX_CORNERS)

    buf = io.StringIO()
    con = Console(file=buf, force_terminal=True, no_color=True, color_system=None)
    stepper = FramelessStepper(
        con,
        KeyStream([None, None, None, "DOWN", None, None, "ENTER"]),
        lambda _vals: [Step(key="t", title="Target", kind="choice", options=("local", "ssh"))],
        theme=NO_COLOR_THEME,
    )
    outcome = stepper.run()
    assert not outcome.cancelled
    assert outcome.values == {"t": "ssh"}
    assert outcome.renders == 2


def test_text_buffer_cursor_editing_word_erase_line_erase_and_paste():
    buf = TextBuffer()
    for token in (f"{PASTE_PREFIX}19999\r\n", "LEFT", "LEFT", "DELETE", "0"):
        assert buf.handle_key(token) is True
    assert buf.text == "19909"

    for token in ("HOME", "DELETE", "2", "RIGHT", "RIGHT", "END", "BACKSPACE", "5"):
        assert buf.handle_key(token) is True
    assert buf.text == "29905"

    buf.set_text("alpha beta   gamma")
    assert buf.handle_key("\x17") is True
    assert buf.text == "alpha beta   "
    assert buf.handle_key("\x17") is True
    assert buf.text == "alpha "

    assert buf.handle_key("\x15") is True
    assert (buf.text, buf.cursor) == ("", 0)
    assert buf.handle_key("LEFT") is False
    assert buf.handle_key("RIGHT") is False
    assert buf.handle_key("BACKSPACE") is False
    assert buf.handle_key("DELETE") is False

    assert buf.handle_key("TAB", default="narwhal-ns") is True
    assert buf.text == "narwhal-ns"
    for token in ("é", "🐋"):
        assert buf.handle_key(token) is True
    assert buf.text.endswith("é🐋")


def test_wizard_cursor_editing_and_backtab_navigation_across_steps(tmp_path: Path):
    out = io.StringIO()
    stream = KeyStream(
        [
            "DOWN",
            "ENTER",
            "BACKTAB",
            "UP",
            "ENTER",
            "ENTER",
            "6",
            "ENTER",
            "BACKTAB",
            "ENTER",
            f"{PASTE_PREFIX}28999",
            "LEFT",
            "LEFT",
            "DELETE",
            "0",
            "HOME",
            "DELETE",
            "1",
            "END",
            "BACKSPACE",
            "5",
            "ENTER",
            "DOWN",
            "ENTER",
            "BACKTAB",
            "ENTER",
            "ENTER",
        ]
    )

    code = init_wizard.run_init_wizard(keys=stream, out_stream=out, cwd=tmp_path)

    assert code == 0
    written = tmp_path / "runs" / "dev" / "fleet.yaml"
    doc = yaml.safe_load(written.read_text(encoding="utf-8"))
    assert doc["spec"]["local"]["engineCount"] == 6
    assert doc["spec"]["local"]["portBase"] == 18905
    assert doc["spec"]["local"]["accelerator"] == "none"
    assert command.main(["config", "validate", "--fleet", str(written)]) == 0


def test_wizard_inline_validation_rejects_bad_ports_and_counts_then_advances(tmp_path: Path):
    out = io.StringIO()
    stream = KeyStream(
        [
            "ENTER",
            "ENTER",
            "1",
            "ENTER",
            "\x15",
            "9",
            "ENTER",
            "\x15",
            "4",
            "ENTER",
            "0",
            "ENTER",
            "\x15",
            "7",
            "0",
            "0",
            "0",
            "0",
            "ENTER",
            "BACKSPACE",
            "ENTER",
            "ENTER",
            "ENTER",
        ]
    )

    code = init_wizard.run_init_wizard(keys=stream, out_stream=out, cwd=tmp_path)

    assert code == 0
    rendered = _plain(out.getvalue())
    assert "from 2 to 8" in rendered
    assert "from 1 to 65535" in rendered
    written = tmp_path / "runs" / "dev" / "fleet.yaml"
    doc = yaml.safe_load(written.read_text(encoding="utf-8"))
    assert doc["spec"]["local"]["engineCount"] == 4
    assert doc["spec"]["local"]["portBase"] == 7000
    assert command.main(["config", "validate", "--fleet", str(written)]) == 0


def test_ssh_wizard_inline_validation_rejects_invalid_hosts_and_slos(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    out = io.StringIO()
    stream = KeyStream(
        [
            "DOWN",
            "ENTER",
            "ENTER",
            " ",
            "ENTER",
            "\x15",
            f"{PASTE_PREFIX}-bad-flag",
            "ENTER",
            "\x15",
            f"{PASTE_PREFIX}bad host",
            "ENTER",
            "\x15",
            f"{PASTE_PREFIX}deploy@host-a.example.com,deploy@host-a.example.com",
            "ENTER",
            "\x17",
            f"{PASTE_PREFIX}deploy@node-1.example.com",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "0",
            "ENTER",
            "\x15",
            f"{PASTE_PREFIX}-1.5",
            "ENTER",
            "\x15",
            f"{PASTE_PREFIX}1.75",
            "ENTER",
            f"{PASTE_PREFIX}-0.02",
            "ENTER",
            "\x15",
            f"{PASTE_PREFIX}0.04",
            "ENTER",
            "ENTER",
        ]
    )

    code = init_wizard.run_init_wizard(keys=stream, out_stream=out, cwd=tmp_path)

    assert code == 0
    rendered = _plain(out.getvalue())
    assert "Enter at least one SSH host destination." in rendered
    assert "must be unique" in rendered
    assert "greater than 0" in rendered
    manifest = tmp_path / "narwhal-fleet.yaml"
    doc = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    assert doc["spec"]["slo"] == {"ttftS": "1.75", "tpotS": "0.04"}
    assert len(doc["spec"]["engines"]["nodes"]) == 2
    assert command.main(["config", "validate", "--fleet", str(manifest)]) == 0


def test_yaml_preview_and_ctrl_c_or_cancel_choice_leave_disk_clean(tmp_path: Path):
    out_ctrl_c = io.StringIO()
    stream_ctrl_c = KeyStream(
        [
            "DOWN",
            "DOWN",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "\x03",
        ]
    )
    code = init_wizard.run_init_wizard(keys=stream_ctrl_c, out_stream=out_ctrl_c, cwd=tmp_path)
    preview_rendered = _plain(out_ctrl_c.getvalue())
    assert code == 130
    assert "apiVersion: narwhal-inference.com/v1alpha1" in preview_rendered
    assert "kind: NarwhalFleet" in preview_rendered
    assert "persistentVolumeClaim:" in preview_rendered
    assert "Cancelled. No files written." in preview_rendered
    assert list(tmp_path.iterdir()) == []

    class _InterruptingReader:
        def read_key(self, timeout_s: float = 0.25) -> str | None:
            _ = timeout_s
            raise KeyboardInterrupt

    out_exc = io.StringIO()
    assert (
        init_wizard.run_init_wizard(keys=_InterruptingReader(), out_stream=out_exc, cwd=tmp_path)
        == 130
    )
    assert list(tmp_path.iterdir()) == []

    out_cancel_choice = io.StringIO()
    stream_cancel_choice = KeyStream(
        [
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "DOWN",
            "ENTER",
        ]
    )
    assert (
        init_wizard.run_init_wizard(
            keys=stream_cancel_choice, out_stream=out_cancel_choice, cwd=tmp_path
        )
        == 130
    )
    assert list(tmp_path.iterdir()) == []


def test_kubernetes_wizard_writes_schema_valid_manifests(tmp_path: Path):
    second_backend = sorted(names())[-1]
    k8s_dir = tmp_path / "k8s-pvc"
    k8s_dir.mkdir()
    out = io.StringIO()
    stream = KeyStream(
        [
            "DOWN",
            "DOWN",
            "ENTER",
            f"{PASTE_PREFIX}Bad_Namespace",
            "ENTER",
            "\x15",
            f"{PASTE_PREFIX}prod-serving",
            "ENTER",
            f"{PASTE_PREFIX}hf://org/demo-weights",
            "ENTER",
            f"{PASTE_PREFIX}shared-weights",
            "ENTER",
            "ENTER",
            "4",
            "ENTER",
            "2",
            "ENTER",
            "DOWN",
            "DOWN",
            "ENTER",
            f"{PASTE_PREFIX}1.5",
            "ENTER",
            f"{PASTE_PREFIX}0.03",
            "ENTER",
            "ENTER",
        ]
    )

    code = init_wizard.run_init_wizard(keys=stream, out_stream=out, cwd=k8s_dir)

    assert code == 0
    manifest = k8s_dir / "narwhal-fleet.yaml"
    assert manifest.is_file()
    doc = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    assert doc["metadata"] == {"name": "fleet", "namespace": "prod-serving"}
    assert doc["spec"]["engines"]["nodeCount"] == 4
    assert doc["spec"]["engines"]["gpusPerEngine"] == 2
    assert doc["spec"]["engines"]["resources"]["rdma"] == "rdma/hca"
    assert doc["spec"]["engines"]["model"]["fetch"]["source"] == "hf://org/demo-weights"
    assert len(doc["spec"]["engines"]["model"]["fetch"]["revision"]) == 40
    assert doc["spec"]["engines"]["modelVolume"]["persistentVolumeClaim"]["claimName"] == (
        "shared-weights"
    )
    assert command.main(["config", "validate", "--fleet", str(manifest)]) == 0
    built = kubernetes_cli.prepare(doc, {})
    assert built.dropped == ()

    staged_dir = tmp_path / "k8s-staged"
    staged_dir.mkdir()
    written_staged = deploy_init.kubernetes_init(
        staged_dir / "narwhal-fleet.yaml",
        namespace="narwhal",
        model="served-model",
        model_claim="models",
        engines=2,
        gpus_per_engine=1,
        backend=second_backend,
        transport="ucx_tcp",
        ttft_s="2.0",
        tpot_s="0.05",
    )
    assert command.main(["config", "validate", "--fleet", str(written_staged.out)]) == 0


def test_cli_deploy_init_target_kubernetes_flags_force_and_json(
    tmp_path: Path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)

    code_default = command.main(["deploy", "init", "--target", "kubernetes"])
    out_default = capsys.readouterr().out
    default_manifest = tmp_path / "narwhal-fleet.yaml"
    assert code_default == 0
    assert default_manifest.is_file()
    assert "narwhal deploy plan --target kubernetes" in out_default
    assert command.main(["config", "validate", "--fleet", str(default_manifest)]) == 0
    capsys.readouterr()

    assert command.main(["deploy", "init", "--target", "kubernetes"]) == 2
    assert "exists" in capsys.readouterr().err

    custom_path = tmp_path / "cluster-fleet.yaml"
    code_json = command.main(
        [
            "--format",
            "json",
            "deploy",
            "init",
            "--target",
            "kubernetes",
            "--fleet",
            str(custom_path),
            "--namespace",
            "team-alpha",
            "--model",
            "s3://models-bucket/checkpoints/model-v1",
            "--model-claim",
            "models-pvc",
            "--backend",
            DEFAULT_BACKEND,
            "--transport",
            "ucx_rdma",
            "--engines",
            "3",
            "--gpus-per-engine",
            "4",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code_json == 0
    assert payload["status"] == "success"
    assert payload["data"]["target"] == "kubernetes"
    assert payload["data"]["secrets"]["file"] is None
    assert "narwhal-router-token" in payload["data"]["secrets"]["names"]
    assert command.main(["config", "validate", "--fleet", str(custom_path)]) == 0
    capsys.readouterr()

    code_force = command.main(
        [
            "deploy",
            "init",
            "--target",
            "kubernetes",
            "--fleet",
            str(custom_path),
            "--namespace",
            "team-beta",
            "--model",
            "served-v2",
            "--force",
        ]
    )
    capsys.readouterr()
    assert code_force == 0
    overwritten = yaml.safe_load(custom_path.read_text(encoding="utf-8"))
    assert overwritten["metadata"] == {"name": "fleet", "namespace": "team-beta"}
    assert overwritten["spec"]["engines"]["model"] == {"name": "served-v2"}
    assert command.main(["config", "validate", "--fleet", str(custom_path)]) == 0


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--target", "kubernetes", "--hosts", "deploy@a"], "--hosts applies to --target ssh only"),
        (
            ["--target", "kubernetes", "--port-base", "19000"],
            "--port-base applies to --target local only",
        ),
        (["--target", "kubernetes", "--engines", "0"], "--engines 0"),
        (["--target", "kubernetes", "--namespace", "Bad_NS"], "--namespace Bad_NS"),
        (
            ["--target", "local", "--namespace", "prod"],
            "--namespace does not apply to --target local",
        ),
        (["--target", "ssh", "--namespace", "prod"], "--namespace applies to --target kubernetes"),
    ],
)
def test_cli_deploy_init_rejects_mismatched_target_flags(
    tmp_path: Path, monkeypatch, capsys, argv: list[str], expected: str
):
    monkeypatch.chdir(tmp_path)
    code = command.main(["deploy", "init", *argv])
    err = capsys.readouterr().err
    assert code == 2
    assert expected in err


def test_stepper_respects_themes_no_color_and_sigwinch_resize(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    out_no_color = io.StringIO()
    code = init_wizard.run_init_wizard(
        keys=KeyStream(["ENTER", RESIZE_KEY, "ESC"]),
        out_stream=out_no_color,
        cwd=tmp_path,
    )
    assert code == 130
    assert ANSI_SGR.findall(out_no_color.getvalue()) == []

    monkeypatch.delenv("NO_COLOR", raising=False)
    tok = set_theme_mode("light")
    try:
        buf_light = io.StringIO()
        con_light = Console(file=buf_light, width=90, force_terminal=True, color_system="truecolor")
        stepper_light = FramelessStepper(
            con_light,
            KeyStream([RESIZE_KEY, "ESC"]),
            lambda _vals: [Step(key="t", title="Target", kind="choice", options=("local", "ssh"))],
            theme=LIGHT_THEME,
        )
        con_light.width = 64
        outcome_light = stepper_light.run()
        assert outcome_light.cancelled is True
        assert outcome_light.renders == 2
    finally:
        reset_theme_mode(tok)

    buf_dark = io.StringIO()
    con_dark = Console(file=buf_dark, width=90, force_terminal=True, color_system="truecolor")
    stepper_dark = FramelessStepper(
        con_dark,
        KeyStream(["ESC"]),
        lambda _vals: [Step(key="t", title="Target", kind="choice", options=("local", "ssh"))],
        theme=DARK_THEME,
    )
    stepper_dark.run()
    assert buf_light.getvalue() != buf_dark.getvalue()


def test_wizard_ssh_online_mode_calls_ssh_init_and_text_step_eof_cancels(
    tmp_path: Path, monkeypatch
):
    from narwhal.terminal.stepper import validate_host_specs

    assert validate_host_specs("deploy@host-a:2222") is not None
    assert validate_host_specs("ssh://deploy@host-a:2222") is None
    assert validate_host_specs(",".join(f"host-{i}" for i in range(65))) is not None

    con = Console(file=io.StringIO(), width=90, force_terminal=True)
    eof_stepper = FramelessStepper(
        con,
        KeyStream(["a", "b"]),
        lambda _vals: [Step(key="name", title="Name", kind="text", default="prod")],
    )
    eof_outcome = eof_stepper.run()
    assert eof_outcome.cancelled is True

    called: list[dict[str, object]] = []

    def fake_ssh_init(out: Path, hosts, model, **kwargs):
        called.append({"out": out, "hosts": list(hosts), "model": model, **kwargs})
        sec = tmp_path / "narwhal-fleet-secrets.yaml"
        out.write_text("apiVersion: narwhal-inference.com/v1alpha1\n", encoding="utf-8")
        sec.write_text("routerToken: ok\n", encoding="utf-8")
        return deploy_init.Written(
            target="ssh",
            out=out,
            secrets=sec,
            secret_names=["routerToken"],
            values=[],
            notes=[],
            next_steps=["narwhal deploy plan"],
        )

    monkeypatch.setattr(deploy_init, "ssh_init", fake_ssh_init)
    keys = KeyStream(
        [
            "DOWN",
            "ENTER",
            "ENTER",
            *list("deploy@host-a,deploy@host-b"),
            "ENTER",
            "ENTER",
            *list("/srv/models/demo"),
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "DOWN",
            "ENTER",
        ]
    )
    code = init_wizard.run_init_wizard(keys=keys, out_stream=io.StringIO(), cwd=tmp_path)
    assert code == 0
    assert len(called) == 1
    assert called[0]["hosts"] == ["deploy@host-a", "deploy@host-b"]
    assert called[0]["transport"] is None
    assert called[0]["ttft_s"] == "2.0"
    assert called[0]["tpot_s"] == "0.05"
