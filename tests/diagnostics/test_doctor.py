"""Tests for `narwhal doctor` preflight diagnostics and secret safety."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from narwhal import command
from narwhal.diagnostics import doctor


def _fake_ok(argv):
    return subprocess.CompletedProcess(list(argv), 0, stdout="GPU 0: test\n", stderr="")


def _fake_missing(argv):
    return subprocess.CompletedProcess(list(argv), 1, stdout="", stderr="not found\n")


def test_doctor_local_all_pass_exit_zero(tmp_path: Path, monkeypatch, capsys):
    fleet = tmp_path / "fleet.yaml"
    fleet.write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\n"
        "kind: NarwhalFleet\n"
        "metadata:\n  name: fleet\n"
        "spec:\n  local:\n"
        "    template: direct-ernie45-03b-v1.json\n"
        "    engineCount: 2\n    portBase: 19000\n",
        encoding="utf-8",
    )
    checks = doctor.run_checks(
        target="local",
        fleet=fleet,
        cwd=tmp_path,
        which=lambda name: f"/usr/bin/{name}",
        run_cmd=_fake_ok,
        environ={},
        disk_usage=lambda path: (100 * 1024**3, 10 * 1024**3, 50 * 1024**3),
        port_free=lambda port: True,
    )
    assert all(item.status == "pass" for item in checks)

    monkeypatch.setattr(doctor, "run_checks", lambda **kw: checks)
    code = command.main(["doctor", "--target", "local", "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["status"] == "success"
    assert payload["data"]["counts"]["fail"] == 0
    assert payload["data"]["counts"]["warn"] == 0


def test_doctor_warnings_only_returns_exit_three_degraded(monkeypatch, capsys):
    warn_only = [
        doctor.CheckResult("python", "pass", "ok"),
        doctor.CheckResult("manifest", "warn", "none", fix="narwhal deploy init"),
    ]
    monkeypatch.setattr(doctor, "run_checks", lambda **kw: warn_only)
    code = command.main(["doctor", "--target", "local", "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 3
    assert payload["status"] == "degraded"


def test_doctor_failure_returns_exit_one_failed_gate(monkeypatch, capsys):
    failing = [
        doctor.CheckResult("ssh_client", "fail", "missing ssh", fix="Install OpenSSH"),
    ]
    monkeypatch.setattr(doctor, "run_checks", lambda **kw: failing)
    code = command.main(["doctor", "--target", "ssh", "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["status"] == "failed_gate"


def test_doctor_never_discloses_token_values_or_lengths(tmp_path: Path, monkeypatch, capsys):
    hf_canary = "hf_super_secret_canary_999"
    rt_canary = "rt_super_secret_canary_888"
    monkeypatch.setenv("HF_TOKEN", hf_canary)
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", rt_canary)

    code_text = command.main(["doctor", "--target", "local"])
    captured_text = capsys.readouterr()
    combined_text = captured_text.out + captured_text.err
    assert code_text in (0, 1, 3)
    assert hf_canary not in combined_text
    assert rt_canary not in combined_text
    assert f"len={len(hf_canary)}" not in combined_text
    assert "HF_TOKEN=set" in combined_text
    assert "NARWHAL_ROUTER_TOKEN=set" in combined_text

    code_json = command.main(["doctor", "--target", "local", "--format", "json"])
    captured_json = capsys.readouterr()
    combined_json = captured_json.out + captured_json.err
    assert code_json in (0, 1, 3)
    assert hf_canary not in combined_json
    assert rt_canary not in combined_json


def test_doctor_ssh_flags_world_readable_secrets_without_reading(tmp_path: Path):
    secrets_file = tmp_path / "secrets.env"
    secrets_file.write_text("NARWHAL_ROUTER_TOKEN=secret_value_never_read\n", encoding="utf-8")
    secrets_file.chmod(0o644)
    fleet = tmp_path / "narwhal-fleet.yaml"
    fleet.write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\n"
        "kind: NarwhalFleet\n"
        "metadata:\n  name: demo\n"
        "spec:\n  ssh:\n    secretsFile: secrets.env\n",
        encoding="utf-8",
    )

    checks = doctor.run_checks(
        target="ssh",
        fleet=fleet,
        cwd=tmp_path,
        which=lambda name: f"/usr/bin/{name}",
        run_cmd=_fake_ok,
        environ={},
        disk_usage=lambda path: (100 * 1024**3, 0, 50 * 1024**3),
    )
    by_name = {item.name: item for item in checks}
    assert by_name["secrets_permissions"].status == "fail"
    assert "chmod 600" in (by_name["secrets_permissions"].fix or "")
    assert "secret_value_never_read" not in by_name["secrets_permissions"].detail


def test_doctor_kubernetes_checks_narwhal_inference_crd():
    seen: list[list[str]] = []

    def fake_run(argv):
        seen.append(list(argv))
        return _fake_ok(argv)

    checks = doctor.run_checks(
        target="kubernetes",
        namespace="prod",
        which=lambda name: "/usr/bin/kubectl" if name == "kubectl" else None,
        run_cmd=fake_run,
        environ={},
        disk_usage=lambda path: (100 * 1024**3, 0, 50 * 1024**3),
    )
    by_name = {item.name: item for item in checks}
    assert by_name["kubectl"].status == "pass"
    assert by_name["cluster_crd"].status == "pass"
    assert by_name["cluster_namespace"].status == "pass"
    assert seen[0][1:] == ["get", "crd", "narwhalfleets.narwhal-inference.com"]
    assert seen[1][1:] == ["-n", "prod", "get", "narwhalfleets"]

    checks_missing = doctor.run_checks(
        target="kubernetes",
        which=lambda name: "/usr/bin/kubectl" if name == "kubectl" else None,
        run_cmd=_fake_missing,
        environ={},
        disk_usage=lambda path: (100 * 1024**3, 0, 50 * 1024**3),
    )
    assert {c.name: c for c in checks_missing}["cluster_crd"].status == "warn"


def test_doctor_kubernetes_uses_manifest_namespace_and_redacts_stderr(tmp_path: Path):
    fleet = tmp_path / "narwhal-fleet.yaml"
    fleet.write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\n"
        "kind: NarwhalFleet\n"
        "metadata:\n"
        "  name: fleet\n"
        "  namespace: staging-ns\n"
        "spec:\n"
        "  engines:\n"
        f"    image: registry.example.com/engine@sha256:{'b' * 64}\n"
        "    model:\n"
        "      name: demo-model\n"
        "    modelVolume:\n"
        "      nfs:\n"
        "        server: 192.0.2.20\n"
        "        path: /models\n"
        "    nodeCount: 2\n"
        "  controlTokenSecret:\n"
        "    name: router-token\n"
        "    key: token\n"
        "  slo:\n"
        "    ttftS: '2.0'\n"
        "    tpotS: '0.05'\n",
        encoding="utf-8",
    )
    seen: list[list[str]] = []

    def fake_run(argv):
        seen.append(list(argv))
        if "-n" in argv:
            return subprocess.CompletedProcess(
                argv,
                1,
                stdout="",
                stderr="error: connect https://user:superpass@cluster.local/api?token=abc",
            )
        return _fake_ok(argv)

    checks = doctor.run_checks(
        target="kubernetes",
        fleet=fleet,
        cwd=tmp_path,
        which=lambda name: "/usr/bin/kubectl" if name == "kubectl" else None,
        run_cmd=fake_run,
        environ={},
        disk_usage=lambda path: (100 * 1024**3, 0, 50 * 1024**3),
    )
    by_name = {item.name: item for item in checks}
    assert by_name["manifest"].status == "pass"
    assert ["-n", "staging-ns", "get", "narwhalfleets"] in [cmd[1:] for cmd in seen]
    assert "cluster_namespace" in by_name
    assert "superpass" not in by_name["cluster_namespace"].detail
    assert "token=abc" not in by_name["cluster_namespace"].detail
