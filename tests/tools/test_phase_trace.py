"""Tests for continuous multi-phase open-loop trace execution and per-window goodput scoring."""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Callable, Iterator

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from tools.measurement import phase_trace

GPU = "GPU-00000000-0000-0000-0000-000000000000"


class _ReadyServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.ready = threading.Event()

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        self.ready.set()


@pytest.fixture
def serve() -> Iterator[Callable[[Starlette], str]]:
    """Starter of a local Starlette server stopped at teardown."""
    active: list[tuple[_ReadyServer, threading.Thread]] = []

    def start(app: Starlette) -> str:
        listener = socket.create_server(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = _ReadyServer(uvicorn.Config(app, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        assert server.ready.wait(timeout=5.0)
        httpx.get(base, trust_env=False)
        active.append((server, thread))
        return base

    yield start
    for server, thread in active:
        server.should_exit = True
        thread.join()


def _spec() -> dict:
    return {
        "schema": 1,
        "endpoint": "/v1/chat/completions",
        "seed": 7,
        "request_timeout_s": 5.0,
        "slo": {"ttft_s": 0.5, "tpot_s": 0.05, "share": 0.8},
        "phases": [
            {
                "name": "agentic",
                "duration_s": 0.08,
                "rate_rps": 25.0,
                "input_tokens": 12,
                "output_tokens": 3,
                "prefix_tokens": 8,
                "sessions": 1,
            },
            {
                "name": "overload",
                "duration_s": 0.08,
                "rate_rps": 25.0,
                "input_tokens": 6,
                "output_tokens": 2,
            },
        ],
    }


def test_schedule_shares_session_prefix_and_advances_phase_offsets():
    spec = _spec()
    schedule, windows = phase_trace.build_schedule(spec)

    assert [w["name"] for w in windows] == ["agentic", "overload"]
    assert [w["offered"] for w in windows] == [2, 2]
    assert windows[1]["start_offset_s"] == pytest.approx(0.08)
    first, second = schedule[0], schedule[1]
    assert first.session_id == second.session_id == "agentic-s0"
    p1 = phase_trace.prompt_text(first, 7).split()
    p2 = phase_trace.prompt_text(second, 7).split()
    assert len(p1) == len(p2) == 12
    assert p1[:8] == p2[:8]
    assert p1[8:] != p2[8:]


@pytest.mark.parametrize(
    ("patch", "match"),
    [
        ({"schema": 2}, "schema 1"),
        ({"endpoint": "/v1/embeddings"}, "endpoint must be one of"),
        ({"phases": []}, "nonempty phases"),
        (
            {
                "phases": [
                    {
                        "name": "bad",
                        "duration_s": 1.0,
                        "rate_rps": 1.0,
                        "input_tokens": 4,
                        "output_tokens": 2,
                        "prefix_tokens": 4,
                    }
                ]
            },
            "smaller than input_tokens",
        ),
    ],
)
def test_validate_phases_rejects_invalid_specs(patch, match):
    with pytest.raises(ValueError, match=match):
        phase_trace.validate_phases(_spec() | patch)


def test_score_phases_computes_goodput_recovery_and_wh_per_1k_tokens(tmp_path):
    spec = {
        "schema": 1,
        "slo": {"ttft_s": 2.0, "tpot_s": 0.045, "share": 0.5},
        "phases": [
            {
                "name": "spike",
                "duration_s": 10.0,
                "rate_rps": 0.4,
                "input_tokens": 16,
                "output_tokens": 100,
            },
            {
                "name": "recover",
                "duration_s": 10.0,
                "rate_rps": 0.3,
                "input_tokens": 16,
                "output_tokens": 100,
            },
        ],
    }
    rows = [
        {
            "index": 0,
            "phase": "spike",
            "phase_offset_s": 0.0,
            "started_epoch_s": 100.0,
            "finished_epoch_s": 102.0,
            "status_code": 200,
            "outcome": "completed",
            "ttft_s": 0.4,
            "tpot_s": 0.02,
            "output_tokens": 100,
        },
        {
            "index": 1,
            "phase": "spike",
            "phase_offset_s": 2.5,
            "started_epoch_s": 102.5,
            "finished_epoch_s": 106.0,
            "status_code": 200,
            "outcome": "completed",
            "ttft_s": 3.1,
            "tpot_s": 0.02,
            "output_tokens": 100,
        },
        {
            "index": 2,
            "phase": "spike",
            "phase_offset_s": 5.0,
            "started_epoch_s": 105.0,
            "finished_epoch_s": 105.1,
            "status_code": 429,
            "outcome": "http_429",
            "ttft_s": None,
            "tpot_s": None,
            "output_tokens": 0,
        },
        {
            "index": 3,
            "phase": "spike",
            "phase_offset_s": 7.5,
            "started_epoch_s": 107.5,
            "finished_epoch_s": 109.5,
            "status_code": 504,
            "outcome": "http_504",
            "ttft_s": None,
            "tpot_s": None,
            "output_tokens": 0,
        },
        {
            "index": 4,
            "phase": "recover",
            "phase_offset_s": 0.0,
            "started_epoch_s": 110.0,
            "finished_epoch_s": 113.0,
            "status_code": 200,
            "outcome": "completed",
            "ttft_s": 2.6,
            "tpot_s": 0.02,
            "output_tokens": 100,
        },
        {
            "index": 5,
            "phase": "recover",
            "phase_offset_s": 3.3,
            "started_epoch_s": 113.3,
            "finished_epoch_s": 115.0,
            "status_code": 200,
            "outcome": "completed",
            "ttft_s": 0.5,
            "tpot_s": 0.02,
            "output_tokens": 100,
        },
        {
            "index": 6,
            "phase": "recover",
            "phase_offset_s": 6.6,
            "started_epoch_s": 116.6,
            "finished_epoch_s": 119.0,
            "status_code": 200,
            "outcome": "completed",
            "ttft_s": 0.4,
            "tpot_s": 0.02,
            "output_tokens": 100,
        },
    ]
    dcgm_text = (
        f'DCGM_FI_DEV_GPU_UTIL_RATIO{{UUID="{GPU}"}} 0.8\n'
        f'DCGM_FI_DEV_BOARD_POWER_WATTS{{UUID="{GPU}"}} 720.0\n'
    )
    gpu_samples = [
        {"gpu:0": dcgm_text, "read_at": {"gpu:0": 95.0}},
        {"gpu:0": dcgm_text, "read_at": {"gpu:0": 125.0}},
    ]
    exporters = {"e1": {"url": "http://127.0.0.1:9400/metrics", "gpus": [GPU]}}

    phases_path = tmp_path / "phases.json"
    requests_path = tmp_path / "requests.jsonl"
    samples_path = tmp_path / "gpu-samples.json"
    exporters_path = tmp_path / "exporters.json"
    out_path = tmp_path / "summary.json"
    phases_path.write_text(json.dumps(spec))
    requests_path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    samples_path.write_text(json.dumps(gpu_samples))
    exporters_path.write_text(json.dumps(exporters))

    assert (
        phase_trace.main(
            [
                "score",
                "--phases",
                str(phases_path),
                "--requests",
                str(requests_path),
                "--gpu-samples",
                str(samples_path),
                "--gpu-exporters",
                str(exporters_path),
                "--out",
                str(out_path),
            ]
        )
        == 0
    )
    report = json.loads(out_path.read_text())

    spike = report["phases"]["spike"]
    assert (spike["offered"], spike["within_slo"]) == (4, 1)
    assert spike["status_counts"] == {"200": 2, "429": 1, "5xx": 1, "other": 0}
    assert spike["misses"] == {
        "ttft_exceeded": 1,
        "tpot_exceeded": 0,
        "both_exceeded": 0,
        "http_429": 1,
        "http_504": 1,
        "unrecorded": 0,
    }
    recover = report["phases"]["recover"]
    assert (recover["offered"], recover["within_slo"]) == (3, 2)
    assert recover["recovery_to_ttft_slo_s"] == pytest.approx(3.3)
    assert recover["energy_j"] == pytest.approx(6480.0)
    assert recover["wh_per_1k_goodput_tokens"] == pytest.approx(9.0)
    agg = report["aggregate"]
    assert (agg["offered"], agg["within_slo"], agg["goodput_output_tokens"]) == (7, 3, 300)
    assert sum(agg["misses"].values()) == agg["offered"] - agg["within_slo"]


def test_run_cli_executes_continuous_streaming_phases(tmp_path, serve):
    seen_correlations: list[str | None] = []
    calls = 0

    async def chat(request: Request):
        nonlocal calls
        calls += 1
        seen_correlations.append(request.headers.get("x-correlation-id"))
        if calls == 4:
            return JSONResponse({"error": "shed"}, status_code=429)

        async def events():
            for piece in ("hel", "lo", "!"):
                chunk = {"choices": [{"index": 0, "delta": {"content": piece}}]}
                yield f"data: {json.dumps(chunk)}\n\n"
            usage = {
                "choices": [],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
            }
            yield f"data: {json.dumps(usage)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(events(), media_type="text/event-stream")

    base = serve(Starlette(routes=[Route("/v1/chat/completions", chat, methods=["POST"])]))
    phases_path = tmp_path / "phases.json"
    phases_path.write_text(json.dumps(_spec()))
    out_dir = tmp_path / "run_out"

    assert (
        phase_trace.main(
            [
                "run",
                "--base",
                base,
                "--model",
                "qwen4",
                "--phases",
                str(phases_path),
                "--out",
                str(out_dir),
            ]
        )
        == 0
    )
    summary = json.loads((out_dir / "summary.json").read_text())
    assert summary["aggregate"]["offered"] == 4
    assert summary["aggregate"]["within_slo"] == 3
    assert summary["aggregate"]["status_counts"] == {"200": 3, "429": 1, "5xx": 0, "other": 0}
    assert seen_correlations[:2] == ["agentic-s0", "agentic-s0"]
    assert seen_correlations[2:] == [None, None]


def test_chunk_has_token_recognizes_vllm_reasoning_and_ignores_empty_role_chunk():
    assert not phase_trace._chunk_has_token({"delta": {"role": "assistant", "content": ""}})
    assert phase_trace._chunk_has_token({"delta": {"reasoning": " The"}})
    assert phase_trace._chunk_has_token({"delta": {"reasoning_content": " The"}})
    assert phase_trace._chunk_has_token({"delta": {"refusal": "No"}})
    assert phase_trace._chunk_has_token({"delta": {"function_call": {"name": "fn"}}})


def test_execute_phases_shards_high_concurrency_without_schedule_stall(tmp_path, serve):
    async def slow_chat(_request: Request):
        async def events():
            chunk = {"choices": [{"index": 0, "delta": {"content": "ok"}}]}
            yield f"data: {json.dumps(chunk)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(events(), media_type="text/event-stream")

    base = serve(Starlette(routes=[Route("/v1/chat/completions", slow_chat, methods=["POST"])]))
    spec = {
        "schema": 1,
        "endpoint": "/v1/chat/completions",
        "seed": 3,
        "request_timeout_s": 5.0,
        "slo": {"ttft_s": 1.0, "tpot_s": 0.05, "share": 0.9},
        "phases": [
            {
                "name": "fanout",
                "duration_s": 0.2,
                "rate_rps": 400.0,
                "input_tokens": 4,
                "output_tokens": 1,
            }
        ],
    }
    out_dir = tmp_path / "sharded_out"
    summary = phase_trace.asyncio.run(phase_trace.execute_phases(base, "qwen4", spec, out_dir))
    assert summary["aggregate"]["offered"] == 80
    assert summary["aggregate"]["completed"] == 80
    rows = [
        json.loads(line)
        for line in (out_dir / "requests.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert sorted(row["index"] for row in rows) == list(range(80))


def test_sweep_slo_cli_computes_cliff_tco_and_fleet_size_multiplier(tmp_path):
    gpu_b = "GPU-11111111-1111-1111-1111-111111111111"
    spec = {
        "schema": 1,
        "slo": {"ttft_s": 2.0, "tpot_s": 0.045, "share": 0.9},
        "phases": [
            {
                "name": "burst",
                "duration_s": 100.0,
                "rate_rps": 0.04,
                "input_tokens": 32,
                "output_tokens": 1000,
            }
        ],
    }
    # Reference stack keeps decode TPOT <= 14 ms on all 4 requests.
    ref_rows = [
        {
            "index": idx,
            "phase": "burst",
            "phase_offset_s": idx * 25.0,
            "started_epoch_s": 200.0 + idx * 25.0,
            "finished_epoch_s": 220.0 + idx * 25.0,
            "status_code": 200,
            "outcome": "completed",
            "ttft_s": 0.8,
            "tpot_s": 0.013,
            "output_tokens": 1000,
        }
        for idx in range(4)
    ]
    # Candidate stack passes all 4 at TPOT <= 45 ms, 2 at TPOT <= 25 ms, and 0 at TPOT <= 15 ms.
    cand_tpots = (0.018, 0.022, 0.034, 0.038)
    cand_rows = [
        {
            "index": idx,
            "phase": "burst",
            "phase_offset_s": idx * 25.0,
            "started_epoch_s": 200.0 + idx * 25.0,
            "finished_epoch_s": 220.0 + idx * 25.0,
            "status_code": 200,
            "outcome": "completed",
            "ttft_s": 0.9,
            "tpot_s": tpot,
            "output_tokens": 1000,
        }
        for idx, tpot in enumerate(cand_tpots)
    ]
    dcgm_text = (
        f'DCGM_FI_DEV_GPU_UTIL_RATIO{{UUID="{GPU}"}} 0.9\n'
        f'DCGM_FI_DEV_BOARD_POWER_WATTS{{UUID="{GPU}"}} 750.0\n'
        f'DCGM_FI_DEV_GPU_UTIL_RATIO{{UUID="{gpu_b}"}} 0.9\n'
        f'DCGM_FI_DEV_BOARD_POWER_WATTS{{UUID="{gpu_b}"}} 750.0\n'
    )
    # Span of cand_rows is [200.0, 295.0] = 95 s at 1,500 W total -> 142,500 J.
    gpu_samples = [
        {"gpu:0": dcgm_text, "read_at": {"gpu:0": 195.0}},
        {"gpu:0": dcgm_text, "read_at": {"gpu:0": 305.0}},
    ]
    exporters = {"e1": {"url": "http://127.0.0.1:9400/metrics", "gpus": [GPU, gpu_b]}}

    phases_path = tmp_path / "phases.json"
    ref_path = tmp_path / "ref.jsonl"
    cand_path = tmp_path / "cand.jsonl"
    samples_path = tmp_path / "gpu-samples.json"
    exporters_path = tmp_path / "exporters.json"
    out_path = tmp_path / "grid.json"
    phases_path.write_text(json.dumps(spec))
    ref_path.write_text("".join(json.dumps(r) + "\n" for r in ref_rows))
    cand_path.write_text("".join(json.dumps(r) + "\n" for r in cand_rows))
    samples_path.write_text(json.dumps(gpu_samples))
    exporters_path.write_text(json.dumps(exporters))

    assert (
        phase_trace.main(
            [
                "sweep-slo",
                "--phases",
                str(phases_path),
                "--requests",
                str(cand_path),
                "--reference-requests",
                str(ref_path),
                "--gpu-samples",
                str(samples_path),
                "--gpu-exporters",
                str(exporters_path),
                "--ttft-grid",
                "1.5",
                "--tpot-grid",
                "0.015,0.025,0.045",
                "--gpu-hour-usd",
                "4.50",
                "--kwh-usd",
                "0.10",
                "--pue",
                "1.25",
                "--out",
                str(out_path),
            ]
        )
        == 0
    )
    grid = json.loads(out_path.read_text())
    assert grid["unit_economics"] == {
        "gpus": 2,
        "gpu_hour_usd": 4.5,
        "kwh_usd": 0.1,
        "pue": 1.25,
    }
    by_tpot = {cell["slo"]["tpot_s"]: cell["aggregate"] for cell in grid["cells"]}

    loose = by_tpot[0.045]
    assert (loose["within_slo"], loose["goodput_output_tokens"]) == (4, 4000)
    assert loose["goodput_tok_per_s"] == pytest.approx(40.0)
    assert loose["goodput_tok_per_s_per_gpu"] == pytest.approx(20.0)
    assert loose["fleet_size_multiplier"] == pytest.approx(1.0)
    assert loose["energy_j"] == pytest.approx(142500.0)
    expected_cost_usd = 2 * (100.0 / 3600.0) * 4.50 + (142500.0 / 3_600_000.0) * 1.25 * 0.10
    assert loose["tco_per_1m_goodput_tokens"] == pytest.approx(
        (expected_cost_usd / 4000.0) * 1_000_000.0
    )

    mid = by_tpot[0.025]
    assert (mid["within_slo"], mid["goodput_output_tokens"]) == (2, 2000)
    assert mid["goodput_tok_per_s_per_gpu"] == pytest.approx(10.0)
    assert mid["fleet_size_multiplier"] == pytest.approx(2.0)
    assert mid["wh_per_1k_goodput_tokens"] == pytest.approx(2.0 * loose["wh_per_1k_goodput_tokens"])
    assert mid["tco_per_1m_goodput_tokens"] == pytest.approx(
        2.0 * loose["tco_per_1m_goodput_tokens"]
    )

    strict = by_tpot[0.015]
    assert (strict["within_slo"], strict["goodput_output_tokens"]) == (0, 0)
    assert strict["fleet_size_multiplier"] is None
    assert strict["wh_per_1k_goodput_tokens"] is None
    assert strict["tco_per_1m_goodput_tokens"] is None


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"ttft_grid_s": ()}, "at least one positive"),
        ({"tpot_grid_s": (-0.01,)}, "finite and positive"),
        ({"pue": 0.95}, "pue must be >= 1.0"),
        ({"kwh_usd": -0.1}, "non-negative"),
        ({"gpus": 0}, "integer >= 1"),
    ],
)
def test_sweep_slo_grid_rejects_invalid_economics_and_grids(kwargs, match):
    with pytest.raises(ValueError, match=match):
        phase_trace.sweep_slo_grid(_spec(), [], **kwargs)
