"""Development fleet runtime settings and import check for TensorRT-LLM."""

from __future__ import annotations

from pathlib import Path

from ...deployment.launch_engine.backend import run_import_check

IMPORT_CHECK = "import tensorrt_llm\n"


def runtime(template: dict, model_dir: Path, memory_fraction: float) -> dict:
    """Build TensorRT-LLM runtime settings for a local development engine from `template`."""
    return {
        "backend": "trtllm",
        "connector": template.get("connector", "ucx"),
        "expected_packages": template["expected_packages"],
        "model_dtype": template["model_dtype"],
        "kv_cache_dtype": template["kv_cache_dtype"],
        "environment": template["environment"],
        "context_length": template["max_model_len"],
        **({"max_sequences": template["max_num_seqs"]} if "max_num_seqs" in template else {}),
        **{
            name: template[name]
            for name in ("memory_reserve_mib", "guided_decoding")
            if name in template
        },
        "tokenizer": str(model_dir),
        "bound_kv_cache": True,
        "extra_args": [
            "--free_gpu_memory_fraction",
            str(memory_fraction),
            *template.get("extra_args", []),
        ],
    }


def check_imports() -> None:
    """Verify that `tensorrt_llm` imports in the local Python environment."""
    run_import_check(IMPORT_CHECK, "TensorRT-LLM")
