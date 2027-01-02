"""Tests for the guided Deploy form, manifest parity with `deploy init`, and stage resume."""

from __future__ import annotations

import json
import secrets
import stat
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
import yaml

from narwhal import command
from narwhal.app import deploy as app_deploy
from narwhal.app import host
from narwhal.app.fleets import Board
from narwhal.backends import DEFAULT_BACKEND
from narwhal.deployment.spec import deploy_init, release_manifest
from narwhal.dev import lifecycle
from narwhal.dev import target as local_target
from narwhal.fleet import names
from tests.deployment.spec.conftest import manifest, observed


def test_app_defaults_derives_start_note_from_installed_setup_default_template(monkeypatch):
    defaults = app_deploy.app_defaults()
    installed_map = local_target.installed()
    spec = installed_map[defaults["default_template"]]
    expected_model = spec["model"]["served_name"]
    expected_engines = int(spec["allocation"]["engine_count"])

    assert defaults["served_name"] == expected_model
    assert defaults["engine_count"] == expected_engines
    assert defaults["start_note"] == f"{expected_model} on {expected_engines} engines"
    assert defaults["start_note"] != "a small model on four engines"

    def custom_installed() -> dict[str, dict[str, Any]]:
        base = dict(spec)
        base["model"] = {**spec["model"], "served_name": "custom-qwen-1.5b"}
        base["allocation"] = {**spec["allocation"], "engine_count": 6}
        return {**installed_map, defaults["default_template"]: base}

    monkeypatch.setattr(local_target, "installed", custom_installed)
    updated = app_deploy.app_defaults()
    assert updated["start_note"] == "custom-qwen-1.5b on 6 engines"


def test_write_fleet_from_form_matches_deploy_init_byte_for_byte_across_targets(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(local_target, "fetch", lambda *a, **kw: {"downloaded": []})
    monkeypatch.setattr(release_manifest, "verify", lambda *a, **kw: None)
    # 1. Local target parity (with asset fetch stubbed offline)
    form_local_dir = tmp_path / "form-local" / "runs" / "dev"
    cli_local_dir = tmp_path / "cli-local" / "runs" / "dev"
    app_deploy.write_fleet_from_form(
        {
            "target": "local",
            "run": str(form_local_dir),
            "template": "reference-v1.json",
            "engine_count": "4",
            "port_base": "18400",
        }
    )
    assert (
        command.main(
            [
                "deploy",
                "init",
                "--target",
                "local",
                "--run",
                str(cli_local_dir),
                "--template",
                "reference-v1.json",
                "--engine-count",
                "4",
                "--port-base",
                "18400",
            ]
        )
        == 0
    )
    assert (form_local_dir / "fleet.yaml").read_bytes() == (
        cli_local_dir / "fleet.yaml"
    ).read_bytes()

    # 2. SSH target parity (with deterministic token_hex and offline host probe)
    monkeypatch.setattr(secrets, "token_hex", lambda n=32: "ab" * n)
    rel_file = tmp_path / release_manifest.FILE_NAME
    rel_file.write_bytes(manifest().encode())

    def fake_inspect(
        env: Any, hosts: Any, model_dir: Any, logs: Any, release: Any, step: Any = None
    ) -> dict[str, deploy_init.Inspected]:
        _ = (env, model_dir, logs, release, step)
        ckpt = {
            "model_tree_sha256": "a" * 64,
            "files": [{"path": "config.json", "sha256": "a" * 64}],
        }
        model_cfg = {"max_position_embeddings": 32768, "torch_dtype": "bfloat16"}
        return {
            h.id: deploy_init.Inspected(
                observed(f"192.0.2.{10 + idx}", gpus=2, model=model_cfg),
                "/home/deploy",
                ckpt,
            )
            for idx, h in enumerate(hosts)
        }

    monkeypatch.setattr(deploy_init, "inspect_hosts", fake_inspect)
    known_hosts = tmp_path / "ssh.known_hosts"
    known_hosts.write_text("192.0.2.10 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey\n")

    form_ssh_dir = tmp_path / "form-ssh"
    cli_ssh_dir = tmp_path / "cli-ssh"
    form_ssh_dir.mkdir()
    cli_ssh_dir.mkdir()

    monkeypatch.chdir(form_ssh_dir)
    _, _, ssh_data = app_deploy.write_fleet_from_form(
        {
            "target": "ssh",
            "out": "narwhal-fleet.yaml",
            "hosts": "deploy@192.0.2.10,deploy@192.0.2.11,deploy@192.0.2.12",
            "known_hosts": str(known_hosts),
            "model": "/srv/models/qwen",
            "name": "parity-ssh",
            "backend": DEFAULT_BACKEND,
            "transport": "ucx_tcp",
            "gpus_per_engine": "2",
            "router_pair": True,
            "warm_standby": True,
            "warm_standby_size_limit": "96Gi",
            "autoscale": True,
            "min_engines": "2",
            "max_engines": "6",
            "release_manifest": str(rel_file),
            "skip_signature_check": True,
        }
    )
    secrets_file = Path(ssh_data["secrets"]["file"])
    assert secrets_file.is_file()
    assert stat.S_IMODE(secrets_file.stat().st_mode) == 0o600

    monkeypatch.chdir(cli_ssh_dir)
    assert (
        command.main(
            [
                "deploy",
                "init",
                "--target",
                "ssh",
                "--out",
                "narwhal-fleet.yaml",
                "--hosts",
                "deploy@192.0.2.10,deploy@192.0.2.11,deploy@192.0.2.12",
                "--known-hosts",
                str(known_hosts),
                "--model",
                "/srv/models/qwen",
                "--name",
                "parity-ssh",
                "--backend",
                DEFAULT_BACKEND,
                "--transport",
                "ucx_tcp",
                "--gpus-per-engine",
                "2",
                "--router-pair",
                "--warm-standby",
                "--warm-standby-size-limit",
                "96Gi",
                "--autoscale",
                "--min-engines",
                "2",
                "--max-engines",
                "6",
                "--release-manifest",
                str(rel_file),
                "--skip-signature-check",
            ]
        )
        == 0
    )
    assert (form_ssh_dir / "narwhal-fleet.yaml").read_bytes() == (
        cli_ssh_dir / "narwhal-fleet.yaml"
    ).read_bytes()
    form_sec = yaml.safe_load((form_ssh_dir / "narwhal-fleet-secrets.yaml").read_text())
    cli_sec = yaml.safe_load((cli_ssh_dir / "narwhal-fleet-secrets.yaml").read_text())
    assert set(form_sec) == set(cli_sec) == {"attestationKey", "routerToken"}

    # 3. Kubernetes target parity
    form_k8s = tmp_path / "form-k8s.yaml"
    cli_k8s = tmp_path / "cli-k8s.yaml"
    app_deploy.write_fleet_from_form(
        {
            "target": "kubernetes",
            "out": str(form_k8s),
            "namespace": "serving-prod",
            "model": "hf://org/model-v1",
            "model_claim": "shared-models",
            "backend": DEFAULT_BACKEND,
            "transport": "ucx_rdma",
            "gpus_per_engine": "4",
            "warm_standby": True,
            "warm_standby_size_limit": "128Gi",
            "autoscale": True,
            "min_engines": "2",
            "max_engines": "4",
            "nodes": "gpu-node-1,gpu-node-2,gpu-node-3",
            "node_roles": "1=prefill,2=decode",
            "release_manifest": str(rel_file),
            "skip_signature_check": True,
        }
    )
    assert (
        command.main(
            [
                "deploy",
                "init",
                "--target",
                "kubernetes",
                "--out",
                str(cli_k8s),
                "--namespace",
                "serving-prod",
                "--model",
                "hf://org/model-v1",
                "--model-claim",
                "shared-models",
                "--backend",
                DEFAULT_BACKEND,
                "--transport",
                "ucx_rdma",
                "--gpus-per-engine",
                "4",
                "--warm-standby",
                "--warm-standby-size-limit",
                "128Gi",
                "--autoscale",
                "--min-engines",
                "2",
                "--max-engines",
                "4",
                "--node",
                "gpu-node-1,gpu-node-2,gpu-node-3",
                "--node-role",
                "1=prefill",
                "--node-role",
                "2=decode",
                "--release-manifest",
                str(rel_file),
                "--skip-signature-check",
            ]
        )
        == 0
    )
    assert form_k8s.read_bytes() == cli_k8s.read_bytes()


def test_deploy_plan_does_not_start_any_process(tmp_path: Path, monkeypatch):
    started: list[Path] = []
    monkeypatch.setattr(local_target, "run", lambda *a, **kw: started.append(tmp_path))
    mgr = app_deploy.DeployManager(host._command)

    local_run = tmp_path / "runs" / "dev"
    res = mgr.execute(
        "plan",
        {
            "target": "local",
            "run": str(local_run),
            "template": "reference-v1.json",
            "engine_count": "2",
            "port_base": "18500",
        },
    )
    assert res["ok"] is True
    assert started == []
    assert not (local_run / "lifecycle.json").exists()


def test_deploy_manager_starts_fails_reports_stage_log_and_resumes_local_fleet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    local_run = tmp_path / "runs" / "local-a"
    attempts = 0

    def fake_local_run(
        fleet: Any,
        root: Path,
        *,
        alongside: bool = False,
        get: Any = None,
        observer: Any = None,
    ) -> dict[str, Any]:
        nonlocal attempts
        _ = (fleet, alongside, get)
        attempts += 1
        logs_dir = root / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        if observer is not None:
            observer.started("prepare", "", 1)
            observer.ended("prepare", "", "passed")
        if attempts == 1:
            (logs_dir / "engine-1.log").write_text(
                "binding 127.0.0.1:18601\nOSError: Address 127.0.0.1:18601 already in use\n",
                encoding="utf-8",
            )
            if observer is not None:
                observer.started("engines", "", 1)
            raise lifecycle.LifecycleOperationError(
                "engine-1 exited during startup: address 127.0.0.1:18601 already in use"
            )
        if observer is not None:
            observer.started("engines", "", 1)
            observer.ended("engines", "", "passed")
            observer.started("router", "", 1)
            observer.ended("router", "", "passed")
        (root / "instance.json").write_text(
            json.dumps(
                {
                    "schema": "narwhal.dev-instance",
                    "schema_version": 1,
                    "start": "direct",
                    "router_url": "http://127.0.0.1:18600",
                    "ports": {
                        "router": 18600,
                        "engine_first": 18601,
                        "attestation_first": 18701,
                        "side_channel_first": 18801,
                    },
                    "engine_count": 2,
                    "python_executable": sys.executable,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (root / "template.json").write_text(
            json.dumps({"model": {"served_name": "tiny"}, "runtime": {"slots": 4}, "request": {}}),
            encoding="utf-8",
        )
        (root / "lifecycle.json").write_text(
            json.dumps({"phase": "ready", "run": str(root), "processes": []}) + "\n",
            encoding="utf-8",
        )
        return {"router": "http://127.0.0.1:18600", "status": "ready"}

    monkeypatch.setattr(local_target, "run", fake_local_run)
    board = Board(discover_s=60.0)
    mgr = app_deploy.DeployManager(host._command)

    # 1. First run fails on stage 'engines' -> reports cause, stage_log, and can_resume=True
    progress_events: list[dict[str, Any]] = []
    done_event = threading.Event()
    final_failed: list[dict[str, Any]] = []

    mgr.start_run(
        {
            "target": "local",
            "run": str(local_run),
            "template": "reference-v1.json",
            "fleet_name": "local-alpha",
        },
        on_progress=progress_events.append,
        on_done=lambda msg: (final_failed.append(msg), done_event.set()),
    )
    assert done_event.wait(5.0)
    failed_msg = final_failed[0]
    assert failed_msg["ok"] is False
    assert failed_msg["can_resume"] is True
    assert "127.0.0.1:18601 already in use" in failed_msg["failure_cause"]
    assert any("127.0.0.1:18601" in line for line in failed_msg["stage_log"])

    # 2. Resume succeeds -> saves 'local-alpha' under XDG_CONFIG_HOME and refreshes Board
    done_resume = threading.Event()
    final_ok: list[dict[str, Any]] = []
    mgr.start_run(
        {
            "target": "local",
            "run": str(local_run),
            "template": "reference-v1.json",
            "fleet_name": "local-alpha",
            "resume": True,
        },
        on_progress=progress_events.append,
        on_done=lambda msg: (final_ok.append(msg), done_resume.set()),
    )
    assert done_resume.wait(5.0)
    ok_msg = final_ok[0]
    assert ok_msg["ok"] is True
    assert "http://127.0.0.1:18600" in ok_msg["router"]
    saved = names.load()
    assert "local-alpha" in saved

    board.refresh()
    snap = board.snapshot()
    board.stop()
    assert any(item["name"] == "local-alpha" for item in snap["fleets"])


def test_deploy_manager_fleets_registry_and_endpoint_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    run_dir = tmp_path / "runs" / "dev"
    run_dir.mkdir(parents=True)
    (run_dir / "fleet.yaml").write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\nkind: NarwhalFleet\nspec:\n  local: {}\n",
        encoding="utf-8",
    )

    mgr = app_deploy.DeployManager(host._command)

    added = mgr.execute("fleets_add", {"name": "alpha", "location": str(run_dir)})
    assert added["ok"] is True
    listed = mgr.execute("fleets_list", {})
    assert listed["ok"] is True
    assert any(item["name"] == "alpha" for item in listed["data"]["fleets"])

    ep = mgr.execute("endpoint_status", {})
    assert ep["ok"] is True

    forgot = mgr.execute("fleets_forget", {"name": "alpha"})
    assert forgot["ok"] is True
    assert names.load() == {}


@pytest.mark.timeout(25)
def test_deploy_rejects_flag_injection_redacts_secrets_rewrites_on_start_and_forwards_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    mgr = app_deploy.DeployManager(host._command)

    # 1. Flag injection rejected across deploy ops
    for op, bad_params in (
        ("plan", {"target": "ssh", "fleet": "--until=router-up"}),
        ("status", {"target": "kubernetes", "fleet": "f.yaml", "namespace": "--help"}),
        ("logs", {"target": "ssh", "fleet": "f.yaml", "stage": "--role=router"}),
        ("down", {"target": "ssh", "fleet": "--delete"}),
        ("roll", {"target": "ssh", "fleet": "f.yaml", "run": "--yes"}),
    ):
        res = mgr.execute(op, bad_params)
        assert res["ok"] is False
        assert "must not start with '-'" in res["error"], (op, res)

    # 2. Local stage failure redacts router-token in failure_cause
    local_run = tmp_path / "runs" / "redact-local"
    local_run.mkdir(parents=True)
    secret_tok = "9a" * 32
    (local_run / "router-token").write_text(secret_tok + "\n", encoding="utf-8")
    (local_run / "router-token").chmod(0o600)

    def fail_with_secret(fleet_obj: Any, root: Path, **kw: Any) -> dict[str, Any]:
        _ = (fleet_obj, root, kw)
        raise RuntimeError(f"router rejected token {secret_tok}")

    monkeypatch.setattr(local_target, "run", fail_with_secret)
    done_ev = threading.Event()
    local_failed: list[dict[str, Any]] = []
    mgr.start_run(
        {"target": "local", "run": str(local_run), "template": "reference-v1.json"},
        on_progress=lambda _: None,
        on_done=lambda msg: (local_failed.append(msg), done_ev.set()),
    )
    assert done_ev.wait(5.0)
    assert secret_tok not in local_failed[0]["failure_cause"]
    assert all(secret_tok not in str(st.get("detail", "")) for st in local_failed[0]["stages"])

    # 3. Start rewrites edited local Setup fields even when fleet.yaml already exists,
    #    and untouched pending stages map to 'skipped' instead of 'passed'
    def succeed_only_prepare(fleet_obj: Any, root: Path, **kw: Any) -> dict[str, Any]:
        _ = root
        obs = kw.get("observer")
        if obs is not None:
            first_stage = next(iter(fleet_obj.graph.order()))
            obs.started(first_stage, "local", 1)
            obs.passed(first_stage, "local")
        return {"router": "http://127.0.0.1:19100", "status": "ready"}

    monkeypatch.setattr(local_target, "run", succeed_only_prepare)
    done_rewrite = threading.Event()
    rewritten_msgs: list[dict[str, Any]] = []
    mgr.start_run(
        {
            "target": "local",
            "run": str(local_run),
            "template": "reference-v1.json",
            "port_base": 19100,
        },
        on_progress=lambda _: None,
        on_done=lambda msg: (rewritten_msgs.append(msg), done_rewrite.set()),
    )
    assert done_rewrite.wait(5.0)
    assert rewritten_msgs[0]["ok"] is True
    doc_after = local_target.read_document(local_run / "fleet.yaml")
    assert doc_after["spec"]["local"]["portBase"] == 19100
    stage_states = [s["state"] for s in rewritten_msgs[0]["stages"]]
    assert stage_states[0] == "passed"
    assert "skipped" in stage_states[1:]

    # 4. Kubernetes deploy run forwards namespace to names.add and redacts remote failure secrets
    k8s_fleet = tmp_path / "k8s-fleet.yaml"
    k8s_fleet.write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\n"
        "kind: NarwhalFleet\n"
        "metadata:\n"
        "  name: prod\n"
        "  namespace: custom-ns\n"
        "spec:\n"
        "  engines:\n"
        "    backend: vllm\n",
        encoding="utf-8",
    )
    remote_secret = "7b" * 32
    calls = {"n": 0}

    def fake_cli_json(argv: tuple[str, ...]) -> tuple[int, dict[str, Any], str]:
        _ = argv
        calls["n"] += 1
        if calls["n"] == 1:
            return (
                4,
                {"errors": [{"stage": "apply", "message": f"auth failed with {remote_secret}"}]},
                f"stderr leak {remote_secret}",
            )
        return (0, {"data": {"stages": [{"stage": "apply", "ran": True}]}}, "")

    monkeypatch.setattr(mgr, "_run_cli_json", fake_cli_json)
    rem_fail_ev = threading.Event()
    rem_fail: list[dict[str, Any]] = []
    mgr.start_run(
        {
            "target": "kubernetes",
            "out": str(k8s_fleet),
            "namespace": "custom-ns",
            "fleet_name": "k8s-prod",
            "resume": True,
        },
        secrets=(remote_secret,),
        on_progress=lambda _: None,
        on_done=lambda msg: (rem_fail.append(msg), rem_fail_ev.set()),
    )
    assert rem_fail_ev.wait(5.0)
    assert remote_secret not in rem_fail[0]["failure_cause"]
    assert all(remote_secret not in line for line in rem_fail[0]["stage_log"])

    rem_ok_ev = threading.Event()
    rem_ok: list[dict[str, Any]] = []
    mgr.start_run(
        {
            "target": "kubernetes",
            "out": str(k8s_fleet),
            "namespace": "custom-ns",
            "fleet_name": "k8s-prod",
            "resume": True,
        },
        secrets=(remote_secret,),
        on_progress=lambda _: None,
        on_done=lambda msg: (rem_ok.append(msg), rem_ok_ev.set()),
    )
    assert rem_ok_ev.wait(5.0)
    assert rem_ok[0]["ok"] is True
    saved_k8s = names.load()["k8s-prod"]
    assert saved_k8s.target == "kubernetes"
    assert saved_k8s.fleet == str(k8s_fleet.resolve())

    # Namespace-only registration (when no manifest file exists) forwards namespace to names.add
    ns_ok_ev = threading.Event()
    ns_ok: list[dict[str, Any]] = []
    missing_fleet = tmp_path / "nonexistent-k8s.yaml"
    monkeypatch.setattr(
        app_deploy,
        "write_fleet_from_form",
        lambda *_a, **_kw: ("noop", [], {}),
    )
    mgr.start_run(
        {
            "target": "kubernetes",
            "out": str(missing_fleet),
            "namespace": "custom-ns",
            "fleet_name": "k8s-ns-only",
        },
        on_progress=lambda _: None,
        on_done=lambda msg: (ns_ok.append(msg), ns_ok_ev.set()),
    )
    assert ns_ok_ev.wait(5.0)
    assert ns_ok[0]["ok"] is True
    assert names.load()["k8s-ns-only"].namespace == "custom-ns"
