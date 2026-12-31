"""NIXL KV handoff connector for vLLM engines."""

from __future__ import annotations

from typing import Any, ClassVar

from ...engines.connector import EngineShape, KvConnector


class NixlConnector(KvConnector):
    """KV handoff connector where the decode engine pulls KV blocks from prefill."""

    name = "nixl"
    contract_name = "NixlConnector"
    param_key = "kv_transfer_params"
    diagnostics_fields: ClassVar[tuple[str, ...]] = (
        "transfer_mode",
        "remote_engine_id",
        "remote_host",
        "remote_port",
    )
    renewal_divisor: ClassVar[int] = 6

    def handoff_bound(self, lease_s: int) -> float:
        """Return how long a handoff remains usable before lease renewal, in seconds."""
        return float(lease_s - lease_s // self.renewal_divisor)

    def prefill_params(self) -> dict[str, Any]:
        """Return `kv_transfer_params` fields that retain KV blocks for remote decode."""
        return {"kv_transfer_params": {"do_remote_decode": True}}

    def extract(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Extract and validate `kv_transfer_params` from a prefill response payload."""
        if not isinstance(payload, dict):
            raise ValueError("prefill response must be an object")
        choices = payload.get("choices") or []
        if not isinstance(choices, list) or (choices and not isinstance(choices[0], dict)):
            raise ValueError("prefill choices must contain objects")
        params = (
            (choices[0].get("kv_transfer_params") if choices else None)
            or payload.get("kv_transfer_params")
            or {}
        )
        if not isinstance(params, dict):
            raise ValueError("handoff parameters must be an object")
        if params:
            self._validate(params)
        return params

    @staticmethod
    def _validate(params: dict[str, Any]) -> None:
        engine = params.get("remote_engine_id")
        blocks = params.get("remote_block_ids")
        if not isinstance(engine, str) or not engine:
            raise ValueError("handoff requires remote_engine_id")

        def block_list(values: object) -> bool:
            return isinstance(values, list) and all(
                isinstance(block, int) and not isinstance(block, bool) and block >= 0
                for block in values
            )

        if not block_list(blocks) and not (
            isinstance(blocks, list) and all(block_list(group) for group in blocks)
        ):
            raise ValueError("handoff requires flat or grouped nonnegative remote_block_ids")
        remote_host = params.get("remote_host")
        if remote_host is not None and (not isinstance(remote_host, str) or not remote_host):
            raise ValueError("handoff remote_host must be a nonempty string")
        remote_port = params.get("remote_port")
        if remote_port is not None and (
            type(remote_port) is not int or not 1 <= remote_port <= 65535
        ):
            raise ValueError("handoff remote_port must be a valid TCP port")
        remote_dp_rank = params.get("remote_dp_rank")
        if remote_dp_rank is not None and (type(remote_dp_rank) is not int or remote_dp_rank < 0):
            raise ValueError("handoff remote_dp_rank must be a nonnegative integer")

    def attach(self, body: dict[str, Any], params: dict[str, Any]) -> None:
        """Validate `params` and attach `kv_transfer_params` to a decode request body."""
        self._validate(params)
        body["kv_transfer_params"] = params

    def transfer_pair_problem(
        self,
        prefill: EngineShape,
        decode: EngineShape,
        *,
        kv_heads: int | None = None,
        mla: bool = False,
    ) -> str | None:
        """Return why `prefill` cannot transfer KV cache to `decode` over NIXL, or None."""
        prefill_tp, decode_tp = prefill.tensor_parallel, decode.tensor_parallel
        if prefill_tp < 1 or decode_tp < 1:
            return "tensor-parallel sizes must be at least 1"
        if prefill.data_parallel < 1 or decode.data_parallel < 1:
            return "data-parallel sizes must be at least 1"
        for shape in (prefill, decode):
            if (
                shape.dcp_size < 1
                or shape.dcp_size > shape.tensor_parallel
                or shape.tensor_parallel % shape.dcp_size != 0
            ):
                return "decode context-parallel size must divide tensor-parallel size"
        smaller_dcp = min(prefill.dcp_size, decode.dcp_size)
        larger_dcp = max(prefill.dcp_size, decode.dcp_size)
        if larger_dcp % smaller_dcp != 0:
            return (
                f"vLLM NIXL requires one decode context-parallel size to divide the other "
                f"(got {smaller_dcp} and {larger_dcp})"
            )
        prefill_kv_tp = prefill_tp // prefill.dcp_size
        decode_kv_tp = decode_tp // decode.dcp_size
        if (
            (prefill.dcp_size > 1 or decode.dcp_size > 1)
            and prefill.block_size is not None
            and decode.block_size is not None
            and prefill.block_size != decode.block_size
        ):
            return (
                f"vLLM NIXL requires equal block sizes when decode context parallelism is enabled "
                f"(block sizes {prefill.block_size} and {decode.block_size})"
            )
        if prefill_kv_tp != decode_kv_tp:
            smaller_kv = min(prefill_kv_tp, decode_kv_tp)
            larger_kv = max(prefill_kv_tp, decode_kv_tp)
            if larger_kv % smaller_kv != 0:
                return (
                    f"vLLM NIXL requires one tensor-parallel size to divide the other "
                    f"(got {smaller_kv} and {larger_kv})"
                )
            if not mla and kv_heads is not None and kv_heads > 0:
                if larger_kv > kv_heads:
                    return (
                        f"vLLM NIXL requires the larger tensor-parallel size ({larger_kv}) to be "
                        f"at most the model's {kv_heads} KV heads"
                    )
                if kv_heads % larger_kv != 0:
                    return (
                        f"vLLM NIXL requires the model's {kv_heads} KV heads to be divisible by "
                        f"{larger_kv}"
                    )
        if (
            prefill.block_size is not None
            and decode.block_size is not None
            and prefill.block_size != decode.block_size
        ):
            if prefill_kv_tp == decode_kv_tp:
                return (
                    f"vLLM NIXL requires equal block sizes for matching KV shard sizes "
                    f"({prefill_kv_tp}: block sizes {prefill.block_size} and {decode.block_size})"
                )
            if prefill_kv_tp > decode_kv_tp:
                return (
                    f"vLLM NIXL requires equal block sizes when the prefill engine is larger "
                    f"({prefill_tp} > {decode_tp}: block sizes {prefill.block_size} and "
                    f"{decode.block_size})"
                )
            if decode.block_size % prefill.block_size != 0:
                return (
                    f"vLLM NIXL requires decode block size ({decode.block_size}) to be a multiple "
                    f"of prefill block size ({prefill.block_size})"
                )
        return None
