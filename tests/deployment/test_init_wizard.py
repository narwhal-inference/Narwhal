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


def test_ssh_wizard_optional_warm_standby_autoscaling_and_node_pins(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    out = io.StringIO()
    stream = KeyStream(
        [
            "DOWN",
            "ENTER",  # target: ssh
            "ENTER",  # name
            "ENTER",  # hosts (2 default hosts)
            "ENTER",  # known_hosts
            "ENTER",  # model
            "ENTER",  # backend
            "ENTER",  # transport
            "ENTER",  # router_mode
            "ENTER",  # ttft
            "ENTER",  # tpot
            "DOWN",
            "DOWN",
            "DOWN",
            "ENTER",  # ssh_confirm -> configure warm standby, autoscaling, or node pins
            "DOWN",
            "ENTER",  # warm standby -> enabled
            f"{PASTE_PREFIX}128Gi",
            "ENTER",  # sizeLimit
            f"{PASTE_PREFIX}/mnt/narwhal-warm-standby",
            "ENTER",  # tmpfsPath
            f"{PASTE_PREFIX}48",
            "ENTER",  # minHostRamReserveGib
            "DOWN",
            "ENTER",  # autoscaling -> enabled
            "2",
            "ENTER",  # minEngines
            "4",
            "ENTER",  # maxEngines
            f"{PASTE_PREFIX}0.8",
            "ENTER",  # targetUtilization
            f"{PASTE_PREFIX}180",
            "ENTER",  # scaleDownStabilizationS
            f"{PASTE_PREFIX}10",
            "ENTER",  # pollIntervalS
            f"{PASTE_PREFIX}gpu1",
            "ENTER",  # swingShapes
            "DOWN",
            "ENTER",  # per-node roles and pins -> configure
            "DOWN",
            "ENTER",  # engine 1 role -> prefill
            "DOWN",
            "ENTER",  # engine 1 pin -> true
            "DOWN",
            "DOWN",
            "ENTER",  # engine 2 role -> decode
            "ENTER",  # engine 2 pin -> false
            "ENTER",  # final confirm -> offline draft manifest
        ]
    )

    code = init_wizard.run_init_wizard(keys=stream, out_stream=out, cwd=tmp_path)

    assert code == 0
    manifest = tmp_path / "narwhal-fleet.yaml"
    doc = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    assert fleet_spec.check_document(doc, target="ssh") == []
    assert doc["spec"]["engines"]["warmStandby"] == {
        "enabled": True,
        "sizeLimit": "128Gi",
        "tmpfsPath": "/mnt/narwhal-warm-standby",
        "minHostRamReserveGib": 48,
    }
    assert doc["spec"]["autoscaling"] == {
        "enabled": True,
        "minEngines": 2,
        "maxEngines": 4,
        "targetUtilization": "0.8",
        "scaleDownStabilizationS": "180",
        "pollIntervalS": "10",
        "swingShapes": ["gpu1"],
    }
    assert doc["spec"]["engines"]["nodes"] == [
        {"node": "host-1", "role": "prefill", "pin": True},
        {"node": "host-2", "role": "decode"},
    ]
    assert command.main(["config", "validate", "--fleet", str(manifest)]) == 0


def test_ssh_wizard_advanced_opt_out_omits_optional_blocks(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    out = io.StringIO()
    stream = KeyStream(
        [
            "DOWN",
            "ENTER",  # ssh
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "ENTER",
            "DOWN",
            "DOWN",
            "DOWN",
            "ENTER",  # configure advanced
            "ENTER",  # warm standby -> disabled
            "ENTER",  # autoscaling -> disabled
            "ENTER",  # per-node -> skip
            "ENTER",  # final confirm -> write offline draft
        ]
    )

    code = init_wizard.run_init_wizard(keys=stream, out_stream=out, cwd=tmp_path)

    assert code == 0
    doc = yaml.safe_load((tmp_path / "narwhal-fleet.yaml").read_text(encoding="utf-8"))
    assert "warmStandby" not in doc["spec"]["engines"]
    assert "autoscaling" not in doc["spec"]
    assert doc["spec"]["engines"]["nodes"] == [{"node": "host-1"}, {"node": "host-2"}]
    assert fleet_spec.check_document(doc, target="ssh") == []


def test_kubernetes_wizard_optional_warm_standby_autoscaling_and_nodes(tmp_path: Path):
    k8s_dir = tmp_path / "k8s-elastic"
    k8s_dir.mkdir()
    out = io.StringIO()
    stream = KeyStream(
        [
            "DOWN",
            "DOWN",
            "ENTER",  # kubernetes
            "ENTER",  # namespace
            "ENTER",  # model
            "ENTER",  # claim
            "ENTER",  # backend
            "3",
            "ENTER",  # engines
            "2",
            "ENTER",  # gpus per engine
            "ENTER",  # transport
            "ENTER",  # ttft
            "ENTER",  # tpot
            "DOWN",
            "DOWN",
            "ENTER",  # k8s_confirm -> configure advanced
            "DOWN",
            "ENTER",  # warm standby -> enabled
            f"{PASTE_PREFIX}96Gi",
            "ENTER",  # sizeLimit
            "ENTER",  # tmpfsPath blank
            "ENTER",  # reserve default 32 (omitted)
            "DOWN",
            "ENTER",  # autoscaling -> enabled
            "2",
            "ENTER",  # minEngines
            "3",
            "ENTER",  # maxEngines
            "ENTER",  # targetUtilization 0.75
            "ENTER",  # scaleDownStabilizationS 300
            "ENTER",  # pollIntervalS 15
            "ENTER",  # swingShapes blank
            "DOWN",
            "ENTER",  # per-node -> configure
            f"{PASTE_PREFIX}gpu-a,gpu-b,gpu-c",
            "ENTER",  # explicit node names
            "DOWN",
            "ENTER",  # engine 1 role -> prefill
            "ENTER",  # engine 1 pin -> false
            "DOWN",
            "DOWN",
            "ENTER",  # engine 2 role -> decode
            "ENTER",  # engine 2 pin -> false
            "ENTER",  # engine 3 role -> auto
            "ENTER",  # engine 3 pin -> false
            "ENTER",  # final confirm -> write
        ]
    )

    code = init_wizard.run_init_wizard(keys=stream, out_stream=out, cwd=k8s_dir)

    assert code == 0
    manifest = k8s_dir / "narwhal-fleet.yaml"
    doc = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    assert fleet_spec.check_document(doc, target="kubernetes") == []
    assert "nodeCount" not in doc["spec"]["engines"]
    assert doc["spec"]["engines"]["warmStandby"] == {"enabled": True, "sizeLimit": "96Gi"}
    assert doc["spec"]["autoscaling"]["enabled"] is True
    assert doc["spec"]["autoscaling"]["minEngines"] == 2
    assert doc["spec"]["autoscaling"]["maxEngines"] == 3
    assert doc["spec"]["engines"]["nodes"] == [
        {"node": "gpu-a", "role": "prefill"},
        {"node": "gpu-b", "role": "decode"},
        {"node": "gpu-c"},
    ]
    assert command.main(["config", "validate", "--fleet", str(manifest)]) == 0


def test_cli_deploy_init_kubernetes_warm_standby_autoscale_and_node_flags(
    tmp_path: Path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    out_file = tmp_path / "elastic-k8s.yaml"

    code = command.main(
        [
            "deploy",
            "init",
            "--target",
            "kubernetes",
            "--fleet",
            str(out_file),
            "--gpus-per-engine",
            "2",
            "--warm-standby",
            "--warm-standby-size-limit",
            "96Gi",
            "--warm-standby-tmpfs-path",
            "/mnt/narwhal-warm-standby",
            "--warm-standby-min-ram-reserve-gib",
            "40",
            "--autoscale",
            "--min-engines",
            "2",
            "--max-engines",
            "4",
            "--target-utilization",
            "0.7",
            "--scale-down-stabilization",
            "120",
            "--autoscale-poll-interval",
            "10",
            "--swing-shape",
            "gpu2",
            "--node",
            "node-1,node-2,node-3",
            "--node-role",
            "1=prefill",
            "--node-role",
            "2=decode",
        ]
    )
    capsys.readouterr()

    assert code == 0
    doc = yaml.safe_load(out_file.read_text(encoding="utf-8"))
    assert fleet_spec.check_document(doc, target="kubernetes") == []
    assert doc["spec"]["engines"]["warmStandby"] == {
        "enabled": True,
        "sizeLimit": "96Gi",
        "tmpfsPath": "/mnt/narwhal-warm-standby",
        "minHostRamReserveGib": 40,
    }
    assert doc["spec"]["autoscaling"] == {
        "enabled": True,
        "minEngines": 2,
        "maxEngines": 4,
        "targetUtilization": "0.7",
        "scaleDownStabilizationS": "120",
        "pollIntervalS": "10",
        "swingShapes": ["gpu2"],
    }
    assert doc["spec"]["engines"]["nodes"] == [
        {"node": "node-1", "role": "prefill"},
        {"node": "node-2", "role": "decode"},
        {"node": "node-3"},
    ]

    bad_ws = command.main(["deploy", "init", "--target", "kubernetes", "--warm-standby"])
    assert bad_ws == 2
    assert "--warm-standby-size-limit" in capsys.readouterr().err

    bad_auto = command.main(["deploy", "init", "--target", "kubernetes", "--autoscale"])
    assert bad_auto == 2
    assert "--min-engines" in capsys.readouterr().err

    bad_local = command.main(
        [
            "deploy",
            "init",
            "--target",
            "local",
            "--warm-standby",
            "--warm-standby-size-limit",
            "64Gi",
        ]
    )
    assert bad_local == 2
    assert "does not apply to --target local" in capsys.readouterr().err


def test_wizard_shift_tab_from_advanced_back_to_base_write_drops_advanced_values(
    tmp_path: Path, monkeypatch
):
    ssh_dir = tmp_path / "ssh-back"
    ssh_dir.mkdir()
    monkeypatch.chdir(ssh_dir)
    ssh_stream = KeyStream(
        [
            "DOWN",
            "ENTER",  # ssh
            "ENTER",  # name
            "ENTER",  # hosts
            "ENTER",  # router mode
            "ENTER",  # known_hosts
            "ENTER",  # model
            "ENTER",  # backend
            "ENTER",  # transport
            "ENTER",  # ttft
            "ENTER",  # tpot
            "DOWN",
            "DOWN",
            "DOWN",
            "ENTER",  # ssh_confirm -> configure advanced
            "DOWN",
            "ENTER",  # warm standby -> enabled
            f"{PASTE_PREFIX}128Gi",
            "ENTER",  # sizeLimit
            "BACKTAB",  # back to sizeLimit
            "BACKTAB",  # back to warm standby toggle
            "BACKTAB",  # back to ssh_confirm
            "UP",
            "UP",
            "UP",
            "ENTER",  # ssh_confirm -> offline draft manifest
        ]
    )
    assert init_wizard.run_init_wizard(keys=ssh_stream, out_stream=io.StringIO(), cwd=ssh_dir) == 0
    ssh_doc = yaml.safe_load((ssh_dir / "narwhal-fleet.yaml").read_text(encoding="utf-8"))
    assert "warmStandby" not in ssh_doc["spec"]["engines"]
    assert "autoscaling" not in ssh_doc["spec"]
    assert fleet_spec.check_document(ssh_doc, target="ssh") == []

    k8s_dir = tmp_path / "k8s-back"
    k8s_dir.mkdir()
    k8s_stream = KeyStream(
        [
            "DOWN",
            "DOWN",
            "ENTER",  # kubernetes
            "ENTER",  # namespace
            "ENTER",  # model
            "ENTER",  # claim
            "ENTER",  # backend
            "ENTER",  # engines
            "ENTER",  # gpus per engine
            "ENTER",  # transport
            "ENTER",  # ttft
            "ENTER",  # tpot
            "DOWN",
            "DOWN",
            "ENTER",  # k8s_confirm -> configure advanced
            "DOWN",
            "ENTER",  # warm standby -> enabled
            f"{PASTE_PREFIX}96Gi",
            "ENTER",  # sizeLimit
            "BACKTAB",  # back to sizeLimit
            "BACKTAB",  # back to warm standby toggle
            "BACKTAB",  # back to k8s_confirm
            "UP",
            "UP",
            "ENTER",  # k8s_confirm -> write
        ]
    )
    assert init_wizard.run_init_wizard(keys=k8s_stream, out_stream=io.StringIO(), cwd=k8s_dir) == 0
    k8s_doc = yaml.safe_load((k8s_dir / "narwhal-fleet.yaml").read_text(encoding="utf-8"))
    assert "warmStandby" not in k8s_doc["spec"]["engines"]
    assert "autoscaling" not in k8s_doc["spec"]
    assert fleet_spec.check_document(k8s_doc, target="kubernetes") == []


def test_cli_deploy_init_local_rejects_falsy_zero_flags(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    for flag in (
        "--min-engines",
        "--max-engines",
        "--warm-standby-min-ram-reserve-gib",
        "--engines",
    ):
        code = command.main(["deploy", "init", "--target", "local", flag, "0"])
        assert code == 2
        assert f"{flag} does not apply to --target local" in capsys.readouterr().err


def test_wizard_validators_reject_non_finite_and_out_of_range_decimals():
    for bad in ("nan", "inf", "-inf", "10000000", "1e8"):
        assert init_wizard._validate_nonnegative_float(bad, label="scaleDownStabilizationS")
    assert init_wizard._validate_nonnegative_float("0", label="scaleDownStabilizationS") is None
    assert (
        init_wizard._validate_nonnegative_float("9999999", label="scaleDownStabilizationS") is None
    )
