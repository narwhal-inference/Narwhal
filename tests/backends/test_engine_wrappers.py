"""Tests for the launch wrappers that run inside the engine images."""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import logging
import os
import sys
import tempfile
from types import SimpleNamespace

import pytest

from narwhal.backends.sglang import runtime as sglang
from narwhal.backends.trtllm import runtime as trtllm
from narwhal.backends.vllm import runtime as vllm

MIB = 1024**2
INDEX = json.dumps(
    {"weight_map": {"a": "s1.safetensors", "b": "s1.safetensors", "c": "s2.safetensors"}}
)
SGLANG_SOURCES = {
    "srt/disaggregation/mooncake/conn.py": """import threading
class MooncakeKVManager:
    def __init__(self, regions):
        self.regions, self.registered, self.engine = regions, [], self
        self.connection_pool, self.connection_lock = {"peer": 1}, threading.Lock()
    def batch_register(self, pointers, lengths):
        self.registered.append((pointers, lengths))
    def _registerable_regions(self):
        return self.regions
    def register_buffer_to_engine(self):
        raise AssertionError
    def deregister_buffer_to_engine(self):
        raise AssertionError
""",
    "srt/disaggregation/common/conn.py": """import threading
from types import SimpleNamespace

zmq = SimpleNamespace(EVENT_DISCONNECTED=512)

class FakeMonitor:
    def __init__(self):
        self.disconnected = False
        self.closed = False
    def poll(self, timeout=0):
        return 1 if self.disconnected else 0
    def close(self, linger=0):
        self.closed = True

class FakeSocket:
    def __init__(self, endpoint):
        self.endpoint = endpoint
        self.closed = False
        self.monitor = None
        self.monitor_calls = 0
    def get_monitor_socket(self, events):
        self.monitor_calls += 1
        self.monitor = FakeMonitor()
        return self.monitor
    def close(self, linger=0):
        self.closed = True

class CommonKVManager:
    def __init__(self):
        self.connection_pool = {}
        self.connection_lock = threading.Lock()
        self.heartbeats = []
    def _on_heartbeat_success(self, bootstrap_addr):
        self.heartbeats.append(bootstrap_addr)

class CommonKVReceiver:
    _socket_cache = {}
    _socket_locks = {}
    _global_lock = threading.Lock()

    def __init__(self, kv_mgr, bootstrap_addr, prefill_dp_rank=0, target_tp_rank=0):
        self.kv_mgr = kv_mgr
        self.bootstrap_addr = bootstrap_addr
        self.prefill_dp_rank = prefill_dp_rank
        self.target_cp_ranks = [0]
        self.target_tp_rank = target_tp_rank
        self.fetches = 0
        self.route_port = 40001
        self.bootstrap_infos = []

    @classmethod
    def _connect(cls, endpoint, is_ipv6=False):
        with cls._global_lock:
            if endpoint not in cls._socket_cache:
                cls._socket_cache[endpoint] = FakeSocket(endpoint)
                cls._socket_locks[endpoint] = threading.Lock()
            return cls._socket_cache[endpoint], cls._socket_locks[endpoint]

    @classmethod
    def disconnect_endpoint(cls, endpoint):
        with cls._global_lock:
            sock = cls._socket_cache.pop(endpoint, None)
            cls._socket_locks.pop(endpoint, None)
        if sock:
            sock.close()

    @classmethod
    def close_all_sockets(cls):
        with cls._global_lock:
            socks = list(cls._socket_cache.values())
            cls._socket_cache.clear()
            cls._socket_locks.clear()
        for sock in socks:
            sock.close()

    def _setup_bootstrap_infos(self):
        key = f"{self.bootstrap_addr}_{self.prefill_dp_rank}_0_{self.target_tp_rank}"
        with self.kv_mgr.connection_lock:
            cached = self.kv_mgr.connection_pool.get(key)
        if cached is None:
            self.fetches += 1
            info = {"rank_ip": "10.0.0.2", "rank_port": self.route_port}
            self._connect(f"tcp://10.0.0.2:{self.route_port}")
            with self.kv_mgr.connection_lock:
                self.kv_mgr.connection_pool[key] = [info]
            self.bootstrap_infos = [info]
        else:
            self.bootstrap_infos = cached
""",
    "srt/disaggregation/utils.py": """class MetadataBuffers:
    DEFAULT_TOP_LOGPROBS_NUM = 20
    def __init__(self, size):
        self.size = size
        self.allocations = getattr(self, "allocations", 0) + 1
""",
    "srt/disaggregation/role_switch.py": "def _reject_reason(s, role):\n    return s.rejection\n",
    "srt/disaggregation/decode.py": """class DecodeTransferQueue:
    def has_pending_deferred_releases(self):
        return False
""",
    "srt/entrypoints/http_server.py": """from types import SimpleNamespace
FAKE_BOOTSTRAP_HOST, posts = "fake", []
def post(url, *, json, headers, verify, timeout):
    posts.append((url, json["routed_dp_rank"], json["sampling_params"]["temperature"], headers))
    return SimpleNamespace(status_code=503 if json["routed_dp_rank"] else 200)
requests = SimpleNamespace(post=post)
async def _send_disaggregation_warmup_requests(url, headers, ssl_verify, timeout):
    return [200, 200]
async def warm_up():
    return await _send_disaggregation_warmup_requests(
        url="http://e", headers={"k": "v"}, ssl_verify=True, timeout=9
    )
""",
}


@pytest.fixture
def sglang_tree(tmp_path, monkeypatch):
    """Importable SGLang source tree with the modules that the wrapper patches."""
    root = tmp_path / "site" / "sglang"
    for name, text in SGLANG_SOURCES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    for directory in [root, *root.rglob("*")]:
        if directory.is_dir():
            (directory / "__init__.py").touch()
    monkeypatch.syspath_prepend(str(root.parent))
    monkeypatch.setattr(sys, "meta_path", list(sys.meta_path))
    yield root
    for module in [name for name in sys.modules if name.split(".")[0] == "sglang"]:
        del sys.modules[module]


@pytest.fixture
def record_factory():
    """Log record factory, restored after the test."""
    factory = logging.getLogRecordFactory()
    yield factory
    logging.setLogRecordFactory(factory)


def test_redact_output_hides_the_engine_key_in_output_and_logs(monkeypatch, record_factory):
    key = 'pa"ss'
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)

    sglang.redact_output(key)
    sys.stdout.write("key=pa")
    sys.stdout.write('"ss and pa')
    sys.stderr.writelines([json.dumps({"api_key": key}), "\n"])
    record = logging.getLogRecordFactory()("n", logging.INFO, "f", 1, "key %r", (key,), None)
    sys.stdout.finish()
    sys.stderr.flush()

    assert out.getvalue() == "key=[REDACTED] and pa"
    assert err.getvalue() == '{"api_key": "[REDACTED]"}\n'
    assert record.getMessage() == "key '[REDACTED]'"


def test_registration_environment_puts_the_site_hook_first_on_the_python_path(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    environment = sglang.registration_environment({"PYTHONPATH": "/opt/py", "A": "1"})

    site, rest = environment["PYTHONPATH"].split(":")
    assert rest == "/opt/py"
    assert environment["A"] == "1"
    assert "keep_mooncake_registrations" in (tmp_path / site / "sitecustomize.py").read_text()


def test_run_next_sitecustomize_runs_the_hook_that_the_own_one_shadows(tmp_path, monkeypatch):
    own, other = tmp_path / "own", tmp_path / "other"
    for directory in (own, other):
        directory.mkdir()
    marker = tmp_path / "ran"
    (own / "sitecustomize.py").write_text("raise AssertionError\n")
    (other / "sitecustomize.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
    monkeypatch.setattr(sys, "path", ["", str(own), str(tmp_path), str(other)])

    sglang.run_next_sitecustomize(str(own / "sitecustomize.py"))

    assert marker.exists()


def test_missing_registration_targets_is_empty_for_a_matching_sglang(sglang_tree):
    assert sglang.missing_registration_targets(sglang_tree) == []


@pytest.mark.parametrize(
    ("source", "text", "missing"),
    [
        pytest.param("decode", "class DecodeTransferQueue:\n    pass\n",
                     "decode.DecodeTransferQueue.has_pending_deferred_releases", id="method"),
        pytest.param("utils", "x = 1\n", "utils.MetadataBuffers", id="class"),
        pytest.param("role_switch", "def (:\n", "role_switch", id="unparsable"),
    ],
)  # fmt: skip
def test_missing_registration_targets_names_each_absent_part(sglang_tree, source, text, missing):
    (sglang_tree / "srt" / "disaggregation" / f"{source}.py").write_text(text)

    found = sglang.missing_registration_targets(sglang_tree)

    assert found == [f"sglang.srt.disaggregation.{missing}"]


def test_kept_mooncake_registrations_register_each_region_once(sglang_tree):
    sglang.keep_mooncake_registrations()
    conn = importlib.import_module("sglang.srt.disaggregation.mooncake.conn")
    manager = conn.MooncakeKVManager([(1, 10), (2, 20)])

    manager.register_buffer_to_engine()
    manager.regions.append((3, 30))
    manager.register_buffer_to_engine()
    manager.deregister_buffer_to_engine()

    assert manager.registered == [([1, 2], [10, 20]), ([3], [30])]
    assert manager.connection_pool == {}


def test_kept_mooncake_registrations_reuse_metadata_buffers(sglang_tree):
    sglang.keep_mooncake_registrations()
    utils = importlib.import_module("sglang.srt.disaggregation.utils")

    first = utils.MetadataBuffers(4)

    assert utils.MetadataBuffers(4) is first
    assert first.allocations == 1
    assert utils.MetadataBuffers(8).size == 8
    assert isinstance(first, utils.MetadataBuffers)
    assert utils.MetadataBuffers.DEFAULT_TOP_LOGPROBS_NUM == 20


@pytest.mark.parametrize(
    ("rejection", "pending", "result"),
    [
        (None, True, (sglang.PENDING_RELEASES, True)),
        (None, False, None),
        (("busy", False), True, ("busy", False)),
    ],
)
def test_role_switch_waits_for_deferred_kv_releases(sglang_tree, rejection, pending, result):
    sglang.keep_mooncake_registrations()
    module = importlib.import_module("sglang.srt.disaggregation.role_switch")
    queue = SimpleNamespace(has_pending_deferred_releases=lambda: pending)
    scheduler = SimpleNamespace(rejection=rejection, disagg_decode_transfer_queue=queue)

    assert module._reject_reason(scheduler, "decode") == result


def test_disconnected_prefill_endpoint_is_evicted_before_bootstrap_reuse(sglang_tree):
    sglang.keep_mooncake_registrations()
    common = importlib.import_module("sglang.srt.disaggregation.common.conn")
    mgr = common.CommonKVManager()
    rx = common.CommonKVReceiver(mgr, "10.0.0.2:5605")

    rx._setup_bootstrap_infos()
    rx._setup_bootstrap_infos()
    assert rx.fetches == 1
    old_sock = common.CommonKVReceiver._socket_cache["tcp://10.0.0.2:40001"]
    assert old_sock.monitor is not None

    old_sock.monitor.disconnected = True
    rx.route_port = 40002
    rx._setup_bootstrap_infos()

    assert rx.fetches == 2
    assert rx.bootstrap_infos == [{"rank_ip": "10.0.0.2", "rank_port": 40002}]
    assert old_sock.closed
    assert old_sock.monitor.closed
    assert "tcp://10.0.0.2:40001" not in common.CommonKVReceiver._socket_cache
    assert "tcp://10.0.0.2:40002" in common.CommonKVReceiver._socket_cache


def test_heartbeat_evicts_disconnected_endpoints_and_close_all_closes_monitors(sglang_tree):
    sglang.keep_mooncake_registrations()
    common = importlib.import_module("sglang.srt.disaggregation.common.conn")
    mgr = common.CommonKVManager()
    stale_rx = common.CommonKVReceiver(mgr, "10.0.0.2:5605")
    stale_rx.route_port = 40011
    stale_rx._setup_bootstrap_infos()
    live_rx = common.CommonKVReceiver(mgr, "10.0.0.3:5606")
    live_rx.route_port = 40012
    live_rx._setup_bootstrap_infos()

    stale_sock = common.CommonKVReceiver._socket_cache["tcp://10.0.0.2:40011"]
    live_sock = common.CommonKVReceiver._socket_cache["tcp://10.0.0.2:40012"]
    stale_sock.monitor.disconnected = True

    mgr._on_heartbeat_success("10.0.0.2:5605")

    assert "10.0.0.2:5605_0_0_0" not in mgr.connection_pool
    assert "10.0.0.3:5606_0_0_0" in mgr.connection_pool
    assert stale_sock.closed
    assert stale_sock.monitor.closed
    assert not live_sock.closed
    assert not live_sock.monitor.closed
    assert mgr.heartbeats == ["10.0.0.2:5605"]

    common.CommonKVReceiver.close_all_sockets()
    assert live_sock.closed
    assert live_sock.monitor.closed


def test_unconnected_bootstrap_entry_is_not_falsely_evicted(sglang_tree):
    sglang.keep_mooncake_registrations()
    common = importlib.import_module("sglang.srt.disaggregation.common.conn")
    mgr = common.CommonKVManager()
    key = "10.0.0.4:5607_0_0_0"
    mgr.connection_pool[key] = [{"rank_ip": "10.0.0.4", "rank_port": 40020}]

    mgr._on_heartbeat_success("10.0.0.4:5607")
    rx = common.CommonKVReceiver(mgr, "10.0.0.4:5607")
    rx._setup_bootstrap_infos()

    assert key in mgr.connection_pool
    assert rx.fetches == 0
    assert rx.bootstrap_infos == [{"rank_ip": "10.0.0.4", "rank_port": 40020}]


def test_sibling_connection_pool_key_evicts_after_first_key_disconnects_endpoint(sglang_tree):
    sglang.keep_mooncake_registrations()
    common = importlib.import_module("sglang.srt.disaggregation.common.conn")
    mgr = common.CommonKVManager()
    rx_a = common.CommonKVReceiver(mgr, "10.0.0.2:5605", target_tp_rank=0)
    rx_a.route_port = 40030
    rx_a._setup_bootstrap_infos()
    mgr.connection_pool["10.0.0.2:5605_0_0_1"] = [{"rank_ip": "10.0.0.2", "rank_port": 40030}]

    old_sock = common.CommonKVReceiver._socket_cache["tcp://10.0.0.2:40030"]
    old_sock.monitor.disconnected = True

    rx_a.route_port = 40031
    rx_a._setup_bootstrap_infos()
    assert "tcp://10.0.0.2:40030" not in common.CommonKVReceiver._socket_cache

    rx_b = common.CommonKVReceiver(mgr, "10.0.0.2:5605", target_tp_rank=1)
    rx_b.route_port = 40031
    rx_b._setup_bootstrap_infos()
    assert rx_b.fetches == 1
    assert rx_b.bootstrap_infos == [{"rank_ip": "10.0.0.2", "rank_port": 40031}]


def test_disconnect_racing_with_connect_does_not_duplicate_or_leak_monitor(sglang_tree):
    sglang.keep_mooncake_registrations()
    common = importlib.import_module("sglang.srt.disaggregation.common.conn")
    endpoint = "tcp://10.0.0.2:40040"
    sock, _ = common.CommonKVReceiver._connect(endpoint)
    first_monitor = sock.monitor
    assert sock.monitor_calls == 1

    orig_close = sock.close

    def connect_during_close(linger=0):
        common.CommonKVReceiver._connect(endpoint)
        orig_close(linger=linger)

    sock.close = connect_during_close
    common.CommonKVReceiver.disconnect_endpoint(endpoint)

    assert sock.monitor_calls == 1
    assert first_monitor.closed
    new_sock = common.CommonKVReceiver._socket_cache[endpoint]
    assert new_sock is not sock
    assert new_sock.monitor is not None
    assert not new_sock.monitor.closed


def test_sglang_warm_up_samples_on_each_rank(sglang_tree):
    sglang.warm_up_sampling()
    server = importlib.import_module("sglang.srt.entrypoints.http_server")

    assert asyncio.run(server.warm_up()) == [200, 200, 200, 503]
    assert server.posts == [("http://e/generate", rank, 1.0, {"k": "v"}) for rank in (0, 1)]


def test_sglang_without_warm_up_function_is_reported(sglang_tree, capsys):
    (sglang_tree / "srt" / "entrypoints" / "http_server.py").write_text("x = 1\n")
    sglang.warm_up_sampling()

    assert importlib.import_module("sglang.srt.entrypoints.http_server").x == 1
    assert "has no _send_disaggregation_warmup_requests" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("files", "size"),
    [
        pytest.param({"model.safetensors.index.json": INDEX, "s1.safetensors": "x" * 10,
                      "s2.safetensors": "x" * 5, "consolidated.safetensors": "x" * 100}, 15,
                     id="index"),
        pytest.param({"model-1.safetensors": "x" * 7, "model-2.safetensors": "x" * 3}, 10,
                     id="pattern"),
        pytest.param({"pytorch_model-1.bin": "x" * 4}, 4, id="torch-shards"),
    ],
)  # fmt: skip
def test_weight_bytes_counts_each_weight_shard_once(tmp_path, files, size):
    for name, text in files.items():
        (tmp_path / name).write_text(text)

    assert trtllm.weight_bytes(str(tmp_path)) == size


def test_weight_bytes_rejects_a_directory_without_weights(tmp_path):
    with pytest.raises(ValueError, match="no weight shards"):
        trtllm.weight_bytes(str(tmp_path))


def shared_launch(model, *flags):
    """TensorRT-LLM serve arguments for a model on two ranks."""
    return ["serve", str(model), "--tensor_parallel_size", "2", *flags]


def test_shared_gpu_args_bound_the_kv_pool_by_the_engines_share(tmp_path):
    (tmp_path / "model.safetensors").write_bytes(b"x" * 4 * MIB)
    args = shared_launch(
        tmp_path, "--narwhal_shared_gpu_reserve_mib", "10", "--free_gpu_memory_fraction", "0.5"
    )

    bounded = trtllm.shared_gpu_args(args, total=100 * MIB)

    assert bounded == [
        *shared_launch(tmp_path, "--free_gpu_memory_fraction", "0.5"),
        "--set",
        f"kv_cache_config.max_gpu_total_bytes={(50 - 2 - 10) * MIB}",
    ]


def test_shared_gpu_args_leave_an_unshared_launch_unchanged():
    args = shared_launch("/model", "--free_gpu_memory_fraction", "0.5")

    assert trtllm.shared_gpu_args(args, total=1) == args


@pytest.mark.parametrize(
    ("flags", "problem"),
    [
        pytest.param(
            ["--narwhal_shared_gpu_reserve_mib", "10"], "--free_gpu_memory_fraction", id="no-share"
        ),
        pytest.param(
            ["--narwhal_shared_gpu_reserve_mib", "60", "--free_gpu_memory_fraction", "0.5"],
            "leaves no KV cache",
            id="no-room",
        ),
    ],
)
def test_shared_gpu_args_reject_a_launch_with_no_kv_pool(tmp_path, flags, problem):
    (tmp_path / "model.safetensors").write_bytes(b"x")

    with pytest.raises(ValueError, match=problem):
        trtllm.shared_gpu_args(shared_launch(tmp_path, *flags), total=100 * MIB)


def test_vllm_engine_arguments_leave_out_the_entrypoint_and_http_listener():
    plan = {
        "args": ["-m", "api", "--model", "/m", "--host", "h", "--port", "1", "--block-size", "16"]
    }

    assert vllm.engine_arguments(plan) == ["--model", "/m", "--block-size", "16"]


def test_vllm_engine_arguments_leave_out_tool_options():
    tools = ["--tool-call-parser", "hermes", "--enable-auto-tool-choice"]
    listener = ["--host", "127.0.0.1", "--port", "8000"]
    plan = {"args": ["-m", "server", *listener, *tools, "--enforce-eager", *tools]}

    assert vllm.engine_arguments(plan) == ["--enforce-eager"]


def spec(kind, **fields):
    """Fake cache spec of a layer kind."""
    return type(kind, (), {"block_size": 16, "page_size_bytes": 4096, **fields})()


def test_vllm_cache_groups_bound_the_pages_of_each_layer_kind():
    hybrid = SimpleNamespace(
        kv_cache_specs={
            "mamba": spec("MambaSpec", num_speculative_blocks=1, num_prefill_checkpoint_blocks=2),
            "window": spec("SlidingWindowSpec"),
        }
    )
    groups = [
        SimpleNamespace(kv_cache_spec=spec("FullAttentionSpec"), layer_names=["a0", "a1"]),
        SimpleNamespace(kv_cache_spec=hybrid),
    ]

    layers = vllm.cache_groups(groups)

    assert [(layer["layer"], layer["kind"], layer["extra_blocks"]) for layer in layers] == [
        ("a0", "FullAttentionSpec", 0),
        ("a1", "FullAttentionSpec", 0),
        ("mamba", "MambaSpec", 4),
        ("window", "SlidingWindowSpec", 1),
    ]
    assert (layers[0]["block_tokens"], layers[0]["page_bytes"]) == (16, 4096)


def test_vllm_cache_groups_read_manager_configured_groups_and_skip_ephemeral_replicas():
    def manager(name, **params):
        cls = type(name, (), {})
        return SimpleNamespace(manager_cls=cls, params=SimpleNamespace(**params))

    groups = [
        SimpleNamespace(
            kv_cache_specs={"l0": spec("MambaSpec")},
            manager_config=manager(
                "MambaManager", num_speculative_blocks=0, num_prefill_checkpoint_blocks=1
            ),
            enable_kv_transfer=True,
        ),
        SimpleNamespace(
            kv_cache_specs={"l1": spec("AttentionSpec")},
            manager_config=manager("SlidingWindowManager"),
            enable_kv_transfer=True,
        ),
        SimpleNamespace(
            kv_cache_specs={"l2": spec("AttentionSpec")},
            manager_config=manager("CircularBufferManager"),
            enable_kv_transfer=True,
        ),
        SimpleNamespace(
            kv_cache_specs={"l2": spec("AttentionSpec")},
            manager_config=manager("FullAttentionManager"),
            enable_kv_transfer=False,
        ),
    ]

    layers = vllm.cache_groups(groups)

    assert [(layer["layer"], layer["kind"], layer["extra_blocks"]) for layer in layers] == [
        ("l0", "MambaSpec", 2),
        ("l1", "AttentionSpec", 1),
        ("l2", "AttentionSpec", 0),
    ]


def test_vllm_cache_groups_reject_a_layer_kind_with_no_page_bound():
    group = SimpleNamespace(kv_cache_spec=spec("CrossAttentionSpec"), layer_names=["x"])

    with pytest.raises(ValueError, match="CrossAttentionSpec"):
        vllm.cache_groups([group])


def test_vllm_write_once_accepts_the_same_text_and_rejects_other_text(tmp_path):
    path = tmp_path / "layout.json"

    vllm.write_once(path, "a", "differs")
    vllm.write_once(path, "a", "differs")

    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(ValueError, match="differs"):
        vllm.write_once(path, "b", "differs")


@pytest.fixture
def kept_umask():
    """Process umask, restored after the test."""
    mask = os.umask(0o077)
    os.umask(mask)
    yield mask
    os.umask(mask)


def test_vllm_wrapper_reports_an_unreadable_plan_and_exits_1(tmp_path, capsys, kept_umask):
    plan = tmp_path / "missing.json"

    with pytest.raises(SystemExit) as stop:
        vllm.main(["_model-dimensions", "--plan", str(plan)])

    assert stop.value.code == 1
    assert str(plan) in capsys.readouterr().err


def test_sglang_serves_with_the_engine_key_as_its_api_and_admin_key(monkeypatch):
    from narwhal.backends.sglang import runtime as sglang_runtime

    launched: list[list[str]] = []
    monkeypatch.setattr(sglang_runtime, "keep_mooncake_registrations", lambda: None)
    monkeypatch.setattr(sglang_runtime, "warm_up_sampling", lambda: launched.append(["warm-up"]))
    monkeypatch.setattr(sglang_runtime, "redact_output", lambda key: None)
    monkeypatch.setattr(
        sglang_runtime.runpy, "run_module", lambda *args, **kwargs: launched.append(sys.argv[1:])
    )
    monkeypatch.setattr(sys, "argv", ["launcher"])
    environment = {sglang_runtime.API_KEY_ENV: "k" * 64, sglang_runtime.BOOTSTRAP_PORT_ENV: "8998"}
    monkeypatch.setattr(sglang_runtime.os, "environ", environment)

    sglang_runtime.serve(["--model-path", "/model"])

    assert launched[0] == ["warm-up"]
    assert launched[1][-4:] == ["--api-key", "k" * 64, "--admin-api-key", "k" * 64]
