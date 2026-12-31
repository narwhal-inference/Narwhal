"""Tests for vLLM host-RAM KV offloading MultiConnector plans and attestation."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from narwhal.backends import load
from narwhal.backends.vllm import captures, inspections, probe_reader
from narwhal.backends.vllm.attestation import (
    capture_transfer_mode,
    check_startup_connector,
    resolved_connectors,
)
from narwhal.backends.vllm.inspections import HANDSHAKE_POLICY_TAG, inspection
from narwhal.backends.vllm.plan import nixl_config
from narwhal.backends.vllm.runtime import LAUNCHER
from narwhal.deployment.attestation_contract.document import AttestationContext
from narwhal.deployment.launch_engine.check import CheckContext
from narwhal.profiling.probe.warm import has_host_kv_tier

STARTUP_LOG = Path(__file__).parents[2] / "data" / "vllm-0.30.0-nixl-startup.log"
PLAN_HASH = "11" * 32
PROCESS = {"pid": 4242, "start_ticks": 7}
SERVE = {"model": "/model", "served_name": "m", "host": "0.0.0.0", "port": 8000}


def vllm_launcher() -> Any:
    """Return the vLLM engine launcher."""
    return load("vllm").engine_launcher()


def serve_vllm(
    runtime_record: dict[str, Any], *, evict_peers: bool = False
) -> tuple[list[str], dict[str, Any]]:
    """Validate `runtime_record` and build vLLM serving arguments and connector config."""
    launcher = vllm_launcher()
    launcher.validate_runtime(runtime_record)
    record = {"runtime": runtime_record, "tensor_parallel_size": 2}
    return launcher.serve(record, **SERVE, kv_events=None, evict_peers=evict_peers)


def fake_vllm_site(
    site: Path,
    *,
    fail_offloading: bool = False,
    offloading_class_name: str = "OffloadingConnector",
    multi_class_name: str = "MultiConnector",
) -> Path:
    """Install minimal fake `vllm` and `transformers` packages into `site` for runtime probes."""
    recorded = site / "queried_connectors.json"
    vllm_dir = site / "vllm"
    (vllm_dir / "distributed" / "kv_transfer" / "kv_connector").mkdir(parents=True)
    (vllm_dir / "engine").mkdir(parents=True)
    (vllm_dir / "utils").mkdir(parents=True)
    (vllm_dir / "__init__.py").write_text("")
    (vllm_dir / "version.py").write_text('__version__ = "0.30.0"\n')
    (vllm_dir / "config.py").write_text(
        "class KVTransferConfig:\n"
        "    def __init__(self, **kwargs):\n"
        "        self.kv_connector = kwargs.get('kv_connector')\n"
        "        self.kv_role = kwargs.get('kv_role')\n"
        "        self.kv_connector_extra_config = kwargs.get('kv_connector_extra_config', {})\n"
    )
    (vllm_dir / "distributed" / "__init__.py").write_text("")
    (vllm_dir / "distributed" / "kv_transfer" / "__init__.py").write_text("")
    (vllm_dir / "distributed" / "kv_transfer" / "kv_connector" / "__init__.py").write_text("")
    (vllm_dir / "distributed" / "kv_transfer" / "kv_connector" / "factory.py").write_text(
        f"import json\nfrom pathlib import Path\nRECORD = Path({str(recorded)!r})\n"
        "class NixlPullConnector:\n    pass\n"
        f"class {multi_class_name}:\n    pass\n"
        f"class {offloading_class_name}:\n    pass\n"
        "class KVConnectorFactory:\n"
        "    @staticmethod\n"
        "    def get_connector_class(config):\n"
        "        seen = json.loads(RECORD.read_text()) if RECORD.exists() else []\n"
        "        seen.append(config.kv_connector)\n"
        "        RECORD.write_text(json.dumps(seen))\n"
        "        if config.kv_connector == 'NixlConnector':\n"
        "            return NixlPullConnector\n"
        "        if config.kv_connector == 'MultiConnector':\n"
        f"            return {multi_class_name}\n"
        f"        if config.kv_connector == 'OffloadingConnector' and not {fail_offloading!r}:\n"
        f"            return {offloading_class_name}\n"
        "        raise ValueError(f'unknown connector: {config.kv_connector}')\n"
    )
    (vllm_dir / "utils" / "__init__.py").write_text("")
    (vllm_dir / "utils" / "argparse_utils.py").write_text(
        "import argparse\nclass FlexibleArgumentParser(argparse.ArgumentParser):\n    pass\n"
    )
    (vllm_dir / "engine" / "__init__.py").write_text("")
    (vllm_dir / "engine" / "arg_utils.py").write_text(
        "from types import SimpleNamespace\n"
        "class EngineArgs:\n"
        "    @staticmethod\n"
        "    def add_cli_args(parser):\n"
        "        parser.add_argument('--model')\n"
        "        parser.add_argument('--served-model-name')\n"
        "        parser.add_argument('--tensor-parallel-size', type=int)\n"
        "        parser.add_argument('--dtype')\n"
        "        parser.add_argument('--kv-cache-dtype')\n"
        "        parser.add_argument('--block-size', type=int)\n"
        "        parser.add_argument('--kv-transfer-config')\n"
        "        return parser\n"
        "    @classmethod\n"
        "    def from_cli_args(cls, args):\n"
        "        return cls()\n"
        "    def create_engine_config(self):\n"
        "        return SimpleNamespace(\n"
        "            cache_config=SimpleNamespace(enable_prefix_caching=True),\n"
        "            kv_events_config=None,\n"
        "        )\n"
    )
    transformers_dir = site / "transformers"
    transformers_dir.mkdir()
    (transformers_dir / "__init__.py").write_text(
        "class AutoTokenizer:\n"
        "    @staticmethod\n"
        "    def from_pretrained(*args, **kwargs):\n"
        "        return object()\n"
    )
    return recorded


def multi_attempt(
    tmp_path: Path,
    plan_connector: dict[str, Any],
    plan_args: list[str],
    *,
    configured_connector: str = "MultiConnector",
    startup_connector: str = "MultiConnector",
) -> AttestationContext:
    """Write vLLM attestation capture records for `plan_connector` and return the context."""
    run = tmp_path / "run"
    attempt = tmp_path / "attempt"
    run.mkdir(exist_ok=True)
    attempt.mkdir(exist_ok=True)
    bound = {"plan_sha256": PLAN_HASH, "image": "engine:1"}
    process = {"plan_sha256": PLAN_HASH, "process": PROCESS}
    ranks = [
        {"rank": rank, "kv_cache_layout": "LBHNC", "layers": [{"kind": "FullAttentionSpec"}]}
        for rank in (0, 1)
    ]
    (run / "cache-layout.json").write_text(
        json.dumps(
            {
                **bound,
                "model_config_sha256": "m",
                "launch_config_sha256": "l",
                "ranks": ranks,
            }
        )
    )
    (run / "native-start.json").write_text(json.dumps({"process_start_time_seconds": 1700000000.0}))
    (attempt / "cache-registration.json").write_text(
        json.dumps({**bound, "kv_cache_layout": "LBHNC", "cross_layers_blocks": False})
    )
    (attempt / "nixl-connector-version.json").write_text(
        json.dumps({**process, "nixl_connector_version": 2})
    )
    (attempt / "transfer-mode.json").write_text(
        json.dumps(
            {
                **process,
                "transfer_mode": "pull",
                "configured_connector": configured_connector,
                "kv_role": plan_connector.get("kv_role", "kv_both"),
                "resolved_connector": "v.NixlPullConnector",
            }
        )
    )
    (attempt / "handshake-policy.json").write_text(
        json.dumps({**bound, "enforce_handshake_compat": True, "connector_config": plan_connector})
    )
    (attempt / "version.json").write_text(json.dumps({"version": "0.30.0"}))
    (attempt / "metrics.txt").write_text("process_start_time_seconds 1700000000.0\n")
    startup_text = STARTUP_LOG.read_text().replace(
        "name: NixlPullConnector", f"name: {startup_connector}"
    )
    (attempt / "startup.log").write_text(startup_text)
    plan = {
        "backend": "native",
        "image": "engine:1",
        "model_config_sha256": "m",
        "launch_sha256": "l",
        "connector": plan_connector,
        "args": plan_args,
    }
    checked = {"ucx_version": "1.22.0", "peer_release": True}
    return AttestationContext(run, attempt, plan, checked, PLAN_HASH, PROCESS, {})


@pytest.mark.parametrize(
    "extra_args",
    [
        ["--kv-offloading-size", "64"],
        ["--kv-offloading-size", "0.5"],
        ["--kv-offloading-size", "64", "--kv-offloading-backend", "native"],
        ["--kv-offloading-backend", "native", "--kv-offloading-size", "32"],
    ],
)
def test_vllm_validate_runtime_accepts_kv_offloading_options(runtime, extra_args):
    vllm_launcher().validate_runtime(runtime("vllm", extra_args=extra_args))


@pytest.mark.parametrize(
    ("extra_args", "problem"),
    [
        pytest.param(
            ["--kv-offloading-size", "0"], "--kv-offloading-size must be positive", id="zero"
        ),
        pytest.param(
            ["--kv-offloading-size", "-4"], "--kv-offloading-size must be positive", id="negative"
        ),
        pytest.param(
            ["--kv-offloading-size", "nan"], "--kv-offloading-size must be positive", id="nan"
        ),
        pytest.param(
            ["--kv-offloading-size", "inf"], "--kv-offloading-size must be positive", id="inf"
        ),
        pytest.param(
            ["--kv-offloading-size", "-inf"], "--kv-offloading-size must be positive", id="neg-inf"
        ),
        pytest.param(
            ["--kv-offloading-size", "abc"],
            "--kv-offloading-size must be positive",
            id="non-numeric",
        ),
        pytest.param(
            ["--kv-offloading-size"],
            "unsupported or incomplete runtime option: --kv-offloading-size",
            id="missing-size",
        ),
        pytest.param(
            ["--kv-offloading-backend", "native"],
            "--kv-offloading-backend requires --kv-offloading-size",
            id="backend-without-size",
        ),
        pytest.param(
            ["--kv-offloading-size", "64", "--kv-offloading-backend", "lmcache"],
            "--kv-offloading-backend must be native",
            id="unsupported-backend",
        ),
        pytest.param(
            ["--kv-offloading-size", "32", "--kv-offloading-size", "64"],
            "repeats --kv-offloading-size",
            id="duplicate-size",
        ),
        pytest.param(
            [
                "--kv-offloading-size",
                "32",
                "--kv-offloading-backend",
                "native",
                "--kv-offloading-backend",
                "native",
            ],
            "repeats --kv-offloading-backend",
            id="duplicate-backend",
        ),
    ],
)
def test_vllm_validate_runtime_rejects_invalid_kv_offloading_options(runtime, extra_args, problem):
    with pytest.raises(ValueError, match=problem):
        vllm_launcher().validate_runtime(runtime("vllm", extra_args=extra_args))


def test_vllm_validate_runtime_rejects_kv_offloading_without_prefix_caching(runtime):
    record = runtime(
        "vllm",
        prefix_caching=False,
        kv_events=False,
        extra_args=["--kv-offloading-size", "64"],
    )
    with pytest.raises(ValueError, match="--kv-offloading-size requires prefix caching"):
        vllm_launcher().validate_runtime(record)


def test_vllm_serve_without_kv_offloading_emits_nixl_connector_unchanged(runtime):
    args, connector = serve_vllm(runtime("vllm", extra_args=["--gpu-memory-utilization", "0.9"]))

    assert connector["kv_connector"] == "NixlConnector"
    assert has_host_kv_tier({"launch": {"args": args}}, None) is False


@pytest.mark.parametrize(
    ("offload_arg", "expected_bytes"),
    [
        ("64", 64 * (1 << 30)),
        ("0.5", 1 << 29),
        ("1e-12", 1),
    ],
)
def test_vllm_serve_composes_multiconnector_and_strips_offloading_cli_flags(
    runtime, offload_arg, expected_bytes
):
    extra = [
        "--gpu-memory-utilization",
        "0.85",
        "--kv-offloading-size",
        offload_arg,
        "--kv-offloading-backend",
        "native",
    ]
    args, connector = serve_vllm(runtime("vllm", kv_lease_s=45, extra_args=extra), evict_peers=True)

    assert "--kv-offloading-size" not in args
    assert "--kv-offloading-backend" not in args
    assert args[args.index("--gpu-memory-utilization") + 1] == "0.85"
    expected_nixl = {
        "kv_connector": "NixlConnector",
        "kv_role": "kv_both",
        "kv_load_failure_policy": "fail",
        "kv_connector_extra_config": {
            "backends": ["UCX"],
            "enforce_handshake_compat": True,
            "kv_lease_duration": 45,
            "engine_ttl": 60,
        },
    }
    assert connector == {
        "kv_connector": "MultiConnector",
        "kv_role": "kv_both",
        "kv_load_failure_policy": "fail",
        "kv_connector_extra_config": {
            "connectors": [
                expected_nixl,
                {
                    "kv_connector": "OffloadingConnector",
                    "kv_role": "kv_both",
                    "kv_connector_extra_config": {
                        "cpu_bytes_to_use": expected_bytes,
                        "self_describing_kv_events": True,
                    },
                },
            ],
        },
    }
    assert json.loads(args[args.index("--kv-transfer-config") + 1]) == connector
    assert has_host_kv_tier({"launch": {"args": args}}, None) is True


@pytest.mark.parametrize(
    "helper",
    [nixl_config, inspections.nixl_config, probe_reader.nixl_config],
    ids=["plan", "inspections", "probe_reader"],
)
def test_nixl_config_returns_direct_or_unique_multiconnector_child(runtime, helper):
    _, direct = serve_vllm(runtime("vllm"))
    _, multi = serve_vllm(runtime("vllm", extra_args=["--kv-offloading-size", "16"]))

    assert helper(direct) == direct
    assert helper(multi) == direct
    assert helper({"kv_connector": "OffloadingConnector"}) is None
    assert helper({"kv_connector_extra_config": {}}) is None
    assert helper({"kv_connector": "MultiConnector"}) is None
    assert (
        helper(
            {
                "kv_connector": "MultiConnector",
                "kv_connector_extra_config": {
                    "connectors": [{"kv_connector": "OffloadingConnector"}]
                },
            }
        )
        is None
    )
    assert (
        helper(
            {
                "kv_connector": "MultiConnector",
                "kv_connector_extra_config": {"connectors": [direct, direct]},
            }
        )
        is None
    )


def test_vllm_runtime_probe_resolves_nixl_and_validates_multiconnector_children(
    tmp_path, runtime, distribution
):
    site = distribution("vllm", "0.30.0")
    recorded = fake_vllm_site(site)
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(json.dumps({"layer_types": ["attention"]}))
    args, connector = serve_vllm(runtime("vllm", extra_args=["--kv-offloading-size", "8"]))
    plan = {
        "model_dir": str(model_dir),
        "expected_packages": {"vllm": "0.30.0"},
        "connector": connector,
        "args": args,
    }
    context = CheckContext(tmp_path, plan, "image-check.log", {}, "/tok", False)

    argv = vllm_launcher().runtime_probe(context)
    assert json.loads(argv[3]) == nixl_config(connector)
    result = subprocess.run(
        [sys.executable, *argv],
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(site)},
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(recorded.read_text()) == [
        "NixlConnector",
        "MultiConnector",
        "NixlConnector",
        "OffloadingConnector",
    ]
    log = json.dumps({"check_attempt": 1, "plan_sha256": PLAN_HASH}) + "\n" + result.stdout
    assert resolved_connectors(log, PLAN_HASH) == {
        "vllm.distributed.kv_transfer.kv_connector.factory.NixlPullConnector"
    }


def test_vllm_runtime_probe_fails_when_multiconnector_child_fails_factory_lookup(
    tmp_path, runtime, distribution
):
    site = distribution("vllm", "0.30.0")
    fake_vllm_site(site, fail_offloading=True)
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(json.dumps({"layer_types": ["attention"]}))
    args, connector = serve_vllm(runtime("vllm", extra_args=["--kv-offloading-size", "8"]))
    plan = {
        "model_dir": str(model_dir),
        "expected_packages": {"vllm": "0.30.0"},
        "connector": connector,
        "args": args,
    }
    context = CheckContext(tmp_path, plan, "image-check.log", {}, "/tok", False)

    argv = vllm_launcher().runtime_probe(context)
    result = subprocess.run(
        [sys.executable, *argv],
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(site)},
        check=False,
    )

    assert result.returncode != 0
    assert "OffloadingConnector" in result.stderr


def test_vllm_runtime_probe_fails_when_multiconnector_child_resolves_wrong_class(
    tmp_path, runtime, distribution
):
    site = distribution("vllm", "0.30.0")
    fake_vllm_site(site, offloading_class_name="WrongChildConnector")
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(json.dumps({"layer_types": ["attention"]}))
    args, connector = serve_vllm(runtime("vllm", extra_args=["--kv-offloading-size", "8"]))
    plan = {
        "model_dir": str(model_dir),
        "expected_packages": {"vllm": "0.30.0"},
        "connector": connector,
        "args": args,
    }
    context = CheckContext(tmp_path, plan, "image-check.log", {}, "/tok", False)

    argv = vllm_launcher().runtime_probe(context)
    result = subprocess.run(
        [sys.executable, *argv],
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(site)},
        check=False,
    )

    assert result.returncode != 0
    assert "OffloadingConnector did not resolve" in result.stderr


def test_vllm_runtime_probe_rejects_plan_without_nixl_connector(tmp_path):
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(json.dumps({"layer_types": ["attention"]}))
    plan = {
        "model_dir": str(model_dir),
        "expected_packages": {"vllm": "0.30.0"},
        "connector": {"kv_connector": "OffloadingConnector"},
        "args": ["-m", "api"],
    }
    context = CheckContext(tmp_path, plan, "image-check.log", {}, "/tok", False)

    with pytest.raises(ValueError, match="NixlConnector"):
        vllm_launcher().runtime_probe(context)


def test_handshake_inspection_and_capture_unwrap_nixl_from_multiconnector(
    runtime, launch_dir, monkeypatch
):
    args, connector = serve_vllm(runtime("vllm", extra_args=["--kv-offloading-size", "32"]))
    launcher_sha = hashlib.sha256(LAUNCHER.read_bytes()).hexdigest()
    plan_input = {
        "image": "engine:1",
        "expected_packages": {"vllm": "0.30.0"},
        "revision": "r1",
        "model_config_sha256": "m",
        "launcher_sha256": launcher_sha,
        "cache_capture_sha256": "c",
        "name": "engine-1",
        "launch_sha256": "l",
        "connector": connector,
        "args": args,
    }
    run, plan = launch_dir(plan_input)
    expected_nixl = nixl_config(connector)

    argv = inspection(plan, "sha", "handshake-policy")
    assert json.loads(argv[2]) == expected_nixl

    seen_args: list[list[str]] = []

    def fake_runtime_script(_run, _plan, _script, image_arguments, _log):
        seen_args.append(image_arguments)
        return HANDSHAKE_POLICY_TAG + json.dumps({"enforce_handshake_compat": True}) + "\n"

    monkeypatch.setattr(captures, "run_runtime_script", fake_runtime_script)
    attempt = run / "attempt"
    attempt.mkdir()
    captures.handshake_policy(run, plan, attempt)

    assert len(seen_args) == 1
    assert json.loads(seen_args[0][0]) == expected_nixl
    recorded = json.loads((attempt / "handshake-policy.json").read_text())
    assert recorded["connector_config"] == connector


def test_handshake_inspection_rejects_multiconnector_without_nixl():
    bad = {"kv_connector": "MultiConnector", "kv_connector_extra_config": {"connectors": []}}
    plan = {"connector": bad, "args": ["--kv-transfer-config", json.dumps(bad)]}

    with pytest.raises(ValueError, match="NixlConnector"):
        inspection(plan, "sha", "handshake-policy")


@pytest.mark.parametrize(("evict_peers", "expected_release"), [(True, True), (False, False)])
def test_probe_reader_unwraps_engine_ttl_from_multiconnector(
    runtime, evict_peers, expected_release
):
    _, connector = serve_vllm(
        runtime("vllm", extra_args=["--kv-offloading-size", "16"]),
        evict_peers=evict_peers,
    )
    output = "\n".join(
        [
            'NARWHAL_IMAGE_RUNTIME={"vllm_api_version": "0.30.0", "ucx_version": "1.22.0"}',
            "NARWHAL_TOKENIZER_READY=1",
            'NARWHAL_CACHE_SETTINGS={"prefix_caching": true, "kv_events": null}',
        ]
    )
    result = vllm_launcher().probe_reader.probe_result(
        {"connector": connector, "cuda_ipc_peers": True}, {}, output
    )

    assert result["fields"]["peer_release"] is expected_release


def test_probe_reader_rejects_connector_without_nixl():
    output = "\n".join(
        [
            'NARWHAL_IMAGE_RUNTIME={"vllm_api_version": "0.30.0", "ucx_version": "1.22.0"}',
            "NARWHAL_TOKENIZER_READY=1",
            'NARWHAL_CACHE_SETTINGS={"prefix_caching": true, "kv_events": null}',
        ]
    )
    bad = {"connector": {"kv_connector": "OffloadingConnector", "kv_connector_extra_config": {}}}

    with pytest.raises(ValueError, match="NixlConnector"):
        vllm_launcher().probe_reader.probe_result(bad, {}, output)


def test_vllm_identity_kv_lease_unwraps_multiconnector(runtime):
    args, _ = serve_vllm(runtime("vllm", kv_lease_s=42, extra_args=["--kv-offloading-size", "64"]))
    identity = load("vllm").identity

    assert identity.kv_lease({"launch": {"args": args}}) == 42
    no_nixl = json.dumps(
        {
            "kv_connector": "MultiConnector",
            "kv_connector_extra_config": {"connectors": [{"kv_connector": "OffloadingConnector"}]},
        }
    )
    assert identity.kv_lease({"launch": {"args": ["--kv-transfer-config", no_nixl]}}) is None


def test_startup_connector_and_attestation_evidence_verify_multiconnector(
    tmp_path, runtime, monkeypatch
):
    args, connector = serve_vllm(runtime("vllm", extra_args=["--kv-offloading-size", "64"]))
    context = multi_attempt(tmp_path, connector, args)
    (context.run / "runtime-check.log").write_text(
        json.dumps({"check_attempt": 1, "plan_sha256": PLAN_HASH})
        + "\n"
        + json.dumps(
            {
                "connector": (
                    "vllm.distributed.kv_transfer.kv_connector.v1.nixl_connector.NixlPullConnector"
                )
            }
        )
        + "\n"
    )
    monkeypatch.setattr(
        "narwhal.backends.vllm.attestation.checked_plan",
        lambda _run: (context.plan, context.checked, PLAN_HASH),
    )
    monkeypatch.setattr(
        "narwhal.backends.vllm.attestation.live_identity",
        lambda _run, _plan, _checked: PROCESS,
    )
    (context.attempt / "transfer-mode.json").unlink()
    capture_transfer_mode(context.run, context.attempt)

    check_startup_connector(context.attempt)
    evidence = vllm_launcher().attestation_evidence(context)

    assert evidence.contract["connector"] == load("vllm").connector("nixl").contract_name
    assert evidence.contract["connector"] == "NixlConnector"
    assert evidence.contract["kv_role"] == "kv_both"


def test_startup_connector_rejects_mismatch_for_multiconnector(tmp_path, runtime):
    args, connector = serve_vllm(runtime("vllm", extra_args=["--kv-offloading-size", "64"]))
    context = multi_attempt(tmp_path, connector, args, startup_connector="OffloadingConnector")

    with pytest.raises(
        ValueError, match="creating OffloadingConnector, not the resolved MultiConnector"
    ):
        check_startup_connector(context.attempt)


def test_attestation_evidence_rejects_plan_without_nixl_connector(tmp_path, runtime):
    args, _ = serve_vllm(runtime("vllm"))
    bad = {"kv_connector": "OffloadingConnector", "kv_role": "kv_both"}
    context = multi_attempt(tmp_path, bad, args, configured_connector="OffloadingConnector")
    shutil.copy(STARTUP_LOG, context.attempt / "startup.log")

    with pytest.raises(ValueError, match="NixlConnector"):
        vllm_launcher().attestation_evidence(context)
