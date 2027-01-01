"""Startup hook that records the KV cache layout of a serving vLLM engine."""

import fcntl
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

PEER_RELEASE_WAIT_S = 180.0
PEER_RELEASE_POLL_S = 5.0


def _write_once_file(path: Path, text: str, mismatch: str, mode: int = 0o644) -> None:
    """Create `path` atomically with `text`, raising ValueError if existing content differs."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    except FileExistsError:
        if path.read_text() != text:
            raise ValueError(mismatch) from None
        return
    os.fchmod(fd, mode)
    with os.fdopen(fd, "w") as stream:
        stream.write(text)


def merge_dp_cache_layout(
    output_path: Path,
    header: dict[str, Any],
    *,
    dp_size: int,
    dp_rank: int,
    local_ranks: list[dict[str, Any]],
) -> bool:
    """Record one DP rank's cache layout shard and merge into `output_path` once all arrive."""
    lock_path = output_path.with_suffix(".lock")
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        shard_path = output_path.with_name(f"{output_path.name}.dp{dp_rank}")
        _write_once_file(
            shard_path,
            json.dumps(local_ranks, indent=2) + "\n",
            f"cache layout for dp_rank {dp_rank} differs from this launch's earlier start",
            0o644,
        )
        shards = [output_path.with_name(f"{output_path.name}.dp{rank}") for rank in range(dp_size)]
        if not all(path.is_file() for path in shards):
            return False
        all_ranks: list[dict[str, Any]] = []
        for path in shards:
            all_ranks.extend(json.loads(path.read_text()))
        all_ranks.sort(key=lambda item: int(item["rank"]))
        value = {**header, "ranks": all_ranks}
        _write_once_file(
            output_path,
            json.dumps(value, indent=2) + "\n",
            "cache layout differs from this launch's earlier start",
            0o644,
        )
        return True
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


if os.environ.get("NARWHAL_CAPTURE_CACHE") == "1":
    from launch_engine import (  # type: ignore[import-not-found]
        cache_groups,
        digest,
        write_once,
    )
    from vllm.v1.engine.core import EngineCore  # type: ignore[import-not-found]
    from vllm.v1.worker.gpu_worker import Worker  # type: ignore[import-not-found]

    original_init_device = Worker.init_device

    def wait_for_device_memory(self: Any) -> Any:
        """Wait for KV peers to release GPU memory before `Worker.init_device` runs."""
        import torch  # type: ignore[import-not-found]

        budget = self.cache_config.gpu_memory_utilization
        deadline = time.monotonic() + PEER_RELEASE_WAIT_S
        while True:
            free, total = torch.cuda.mem_get_info(self.local_rank)
            if free >= budget * total or time.monotonic() >= deadline:
                break
            print(
                f"narwhal: GPU {self.local_rank} has {free / 2**30:.1f} GiB free of "
                f"{budget * total / 2**30:.1f} GiB requested; waiting for KV peers to release it",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(PEER_RELEASE_POLL_S)
        return original_init_device(self)

    Worker.init_device = wait_for_device_memory

    original_initialize_caches = EngineCore._initialize_kv_caches

    def capture_caches(self: Any, vllm_config: Any) -> Any:
        """Record the KV cache layout of every parallel rank during cache initialization."""
        executor = self.model_executor
        original_initialize_from_config = executor.initialize_from_config

        def capture_allocation(configs: Any) -> Any:
            plan_path = Path(os.environ["NARWHAL_CACHE_PLAN"])
            plan_data = plan_path.read_bytes()
            plan = json.loads(plan_data)
            model_config = Path(plan.get("model_config_path", "/model/config.json"))
            if digest(model_config) != plan["model_config_sha256"]:
                raise ValueError("model config differs from the checked serving plan")
            if digest(Path(__file__).with_name("launch_engine.py")) != plan["launcher_sha256"]:
                raise ValueError("cache hook launcher differs from the checked serving plan")
            parallel = vllm_config.parallel_config
            tp = int(parallel.tensor_parallel_size)
            dp = int(getattr(parallel, "data_parallel_size", 1) or 1)
            dp_rank = int(getattr(parallel, "data_parallel_rank", 0) or 0)
            if len(configs) != tp:
                raise ValueError("serving cache capture requires every TP rank")
            ranks = [
                {
                    "rank": dp_rank * tp + tp_rank if dp > 1 else tp_rank,
                    **({"dp_rank": dp_rank} if dp > 1 else {}),
                    "layers": cache_groups(allocation.kv_cache_groups),
                    "kv_cache_layout": allocation.kv_cache_layout,
                }
                for tp_rank, allocation in enumerate(configs)
            ]
            result = original_initialize_from_config(configs)
            header = {
                "schema_version": 1,
                "sizing": "runtime_padded_page_upper_bound",
                "image": plan["image"],
                "expected_packages": plan["expected_packages"],
                "revision": plan["revision"],
                "model_config_sha256": plan["model_config_sha256"],
                "launch_config_sha256": plan["launch_sha256"],
                "plan_sha256": hashlib.sha256(plan_data).hexdigest(),
                "launcher_sha256": plan["launcher_sha256"],
                "cache_capture_sha256": plan["cache_capture_sha256"],
            }
            output = Path(os.environ["NARWHAL_CACHE_OUTPUT"])
            if dp > 1:
                merge_dp_cache_layout(
                    output, header, dp_size=dp, dp_rank=dp_rank, local_ranks=ranks
                )
            else:
                value = {**header, "ranks": ranks}
                write_once(
                    output,
                    json.dumps(value, indent=2) + "\n",
                    "cache layout differs from this launch's earlier start",
                    0o644,
                )
            return result

        executor.initialize_from_config = capture_allocation
        try:
            return original_initialize_caches(self, vllm_config)
        finally:
            executor.initialize_from_config = original_initialize_from_config

    EngineCore._initialize_kv_caches = capture_caches
