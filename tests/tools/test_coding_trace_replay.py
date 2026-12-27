"""Tests for block-hashed production coding-agent trace replay and SLO scoring."""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import StreamingResponse
from starlette.routing import Route

from tools.measurement import coding_trace_replay

GPU_A = "GPU-00000000-0000-0000-0000-000000000000"
GPU_B = "GPU-11111111-1111-1111-1111-111111111111"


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


def _write_sample_traces(path: Path) -> Path:
    sessions = [
        {
            "id": "sess_alpha",
            "block_size": 4,
            "hash_id_scope": "local",
            "requests": [
                {"t": 0.0, "type": "s", "in": 8, "out": 4, "hash_ids": [0, 1]},
                {"t": 0.02, "type": "s", "in": 12, "out": 4, "hash_ids": [0, 1, 2]},
                {
                    "t": 0.03,
                    "type": "subagent",
                    "agent_id": "sub_1",
                    "requests": [
                        {"t": 0.03, "type": "n", "in": 12, "out": 3, "hash_ids": [0, 1, 5]},
                        {"t": 0.03, "type": "n", "in": 16, "out": 3, "hash_ids": [0, 1, 5, 6]},
                    ],
                },
                # Aborted zero-output turn and large 200K request filtered out cleanly.
                {"t": 0.04, "type": "n", "in": 16, "out": 0, "hash_ids": [0, 1, 2, 3]},
                {"t": 0.05, "type": "n", "in": 200000, "out": 500, "hash_ids": [0, 1, 9]},
            ],
        },
        {
            "id": "sess_beta",
            "block_size": 4,
            "hash_id_scope": "local",
            "requests": [
                # Local hash_ids [0, 1] in sess_beta must NOT collide with sess_alpha's [0, 1].
                {"t": 0.01, "type": "s", "in": 8, "out": 4, "hash_ids": [0, 1]},
                # Overnight idle gap (7200 s) compressed when max_idle_gap_s is set.
                {"t": 7200.01, "type": "s", "in": 12, "out": 4, "hash_ids": [0, 1, 2]},
            ],
        },
    ]
    path.write_text("".join(json.dumps(s) + "\n" for s in sessions), encoding="utf-8")
    return path


def test_block_hash_prompt_synthesis_preserves_intra_session_prefixes_and_isolates_sessions(
    tmp_path: Path,
) -> None:
    traces_path = _write_sample_traces(tmp_path / "traces.jsonl")
    schedule, meta = coding_trace_replay.load_trace_schedule(
        traces_path,
        duration_s=1.0,
        max_total_tokens=32000,
        max_idle_gap_s=0.05,
        chat_overhead_tokens=0,
        stagger_window_s=0.0,
        seed=11,
    )

    assert meta["offered"] == 6
    assert meta["main_turn_offered"] == 4
    assert meta["subagent_offered"] == 2
    assert meta["active_sessions"] == 2
    # sess_alpha uses 5 unique blocks over 12 total; sess_beta uses 3 unique over 5 total
    # -> 8 unique blocks over 17 total -> 9 reused blocks.
    assert meta["prefix_blocks"] == {
        "total_blocks": 17,
        "unique_blocks": 8,
        "reused_blocks": 9,
        "corpus_prefix_reuse_ratio": pytest.approx(9.0 / 17.0),
    }

    by_session: dict[str, list[coding_trace_replay.TraceRequest]] = {
        "sess_alpha": [],
        "sess_beta": [],
    }
    for req in schedule:
        by_session[req.session_id].append(req)

    a0, a1, a_sub0, a_sub1 = by_session["sess_alpha"]
    p_a0 = coding_trace_replay.synthesize_block_prompt(a0, 11).split()
    p_a1 = coding_trace_replay.synthesize_block_prompt(a1, 11).split()
    p_sub0 = coding_trace_replay.synthesize_block_prompt(a_sub0, 11).split()
    p_sub1 = coding_trace_replay.synthesize_block_prompt(a_sub1, 11).split()

    assert len(p_a0) == 8
    assert len(p_a1) == 12
    # First 2 blocks (8 words) are shared across main turns and subagents of sess_alpha!
    assert p_a0[:8] == p_a1[:8] == p_sub0[:8] == p_sub1[:8]
    # Subagent turn 2 extends subagent turn 1's 3rd block (block 5) and adds block 6.
    assert p_sub0[:12] == p_sub1[:12]
    assert p_a1[8:12] != p_sub0[8:12]

    # sess_beta's local hash_ids [0, 1] are scoped independently of sess_alpha.
    b0, b1 = by_session["sess_beta"]
    p_b0 = coding_trace_replay.synthesize_block_prompt(b0, 11).split()
    p_b1 = coding_trace_replay.synthesize_block_prompt(b1, 11).split()
    assert p_b0[:8] == p_b1[:8]
    assert p_b0[:8] != p_a0[:8]
    # 7200 s overnight gap was clamped to max_idle_gap_s=0.05 -> offset 0.05 s from b0 (t=0.01).
    assert b1.session_offset_s == pytest.approx(0.05)


def test_run_and_score_cli_end_to_end_with_dcgm_and_reference(
    tmp_path: Path, serve: Callable[[Starlette], str]
) -> None:
    seen_prompts: list[str] = []
    seen_headers: list[tuple[str | None, str | None]] = []

    async def chat(request: Request) -> StreamingResponse:
        payload = await request.json()
        seen_prompts.append(payload["messages"][0]["content"])
        seen_headers.append(
            (request.headers.get("x-correlation-id"), request.headers.get("x-dynamo-session-id"))
        )

        async def events() -> AsyncIterator[str]:
            for tok in ("a", "b", "c"):
                chunk = {"choices": [{"index": 0, "delta": {"content": tok}}]}
                yield f"data: {json.dumps(chunk)}\n\n"
            usage = {
                "choices": [],
                "usage": {"prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 11},
            }
            yield f"data: {json.dumps(usage)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(events(), media_type="text/event-stream")

    base = serve(Starlette(routes=[Route("/v1/chat/completions", chat, methods=["POST"])]))
    traces_path = _write_sample_traces(tmp_path / "traces.jsonl")
    run_out = tmp_path / "replay_run"

    assert (
        coding_trace_replay.main(
            [
                "run",
                "--base",
                base,
                "--model",
                "qwen4",
                "--traces",
                str(traces_path),
                "--out",
                str(run_out),
                "--duration-s",
                "0.3",
                "--max-total-tokens",
                "32000",
                "--max-idle-gap-s",
                "0.05",
                "--chat-overhead-tokens",
                "0",
                "--stagger-window-s",
                "0.02",
                "--send-session-header",
                "--seed",
                "5",
            ]
        )
        == 0
    )
    assert len(seen_prompts) == 6
    assert all(corr and corr == dyn for corr, dyn in seen_headers)
    summary = json.loads((run_out / "summary.json").read_text())
    assert summary["aggregate"]["offered"] == 6
    assert summary["aggregate"]["within_slo"] == 6
    assert summary["streams"]["main_turns"]["offered"] == 4
    assert summary["streams"]["subagents"]["offered"] == 2

    # Score with DCGM samples and a faster reference run to verify TCO and fleet_size_multiplier.
    rows = [
        json.loads(line)
        for line in (run_out / "requests.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    slow_rows = []
    for idx, row in enumerate(rows):
        copy_row = dict(row)
        copy_row["started_epoch_s"] = 500.0 + idx * 10.0
        copy_row["finished_epoch_s"] = 505.0 + idx * 10.0
        copy_row["tpot_s"] = 0.018 if idx < 3 else 0.032
        copy_row["output_tokens"] = 100
        slow_rows.append(copy_row)
    ref_rows = [dict(r, tpot_s=0.014) for r in slow_rows]

    slow_path = tmp_path / "slow.jsonl"
    ref_path = tmp_path / "ref.jsonl"
    samples_path = tmp_path / "gpu-samples.json"
    exporters_path = tmp_path / "exporters.json"
    scored_path = tmp_path / "scored.json"
    slow_path.write_text("".join(json.dumps(r) + "\n" for r in slow_rows))
    ref_path.write_text("".join(json.dumps(r) + "\n" for r in ref_rows))
    dcgm_text = (
        f'DCGM_FI_DEV_GPU_UTIL_RATIO{{UUID="{GPU_A}"}} 0.8\n'
        f'DCGM_FI_DEV_BOARD_POWER_WATTS{{UUID="{GPU_A}"}} 700.0\n'
        f'DCGM_FI_DEV_GPU_UTIL_RATIO{{UUID="{GPU_B}"}} 0.8\n'
        f'DCGM_FI_DEV_BOARD_POWER_WATTS{{UUID="{GPU_B}"}} 700.0\n'
    )
    samples_path.write_text(
        json.dumps(
            [
                {"gpu:0": dcgm_text, "read_at": {"gpu:0": 495.0}},
                {"gpu:0": dcgm_text, "read_at": {"gpu:0": 565.0}},
            ]
        )
    )
    exporters_path.write_text(
        json.dumps({"e1": {"url": "http://127.0.0.1:9400/metrics", "gpus": [GPU_A, GPU_B]}})
    )

    assert (
        coding_trace_replay.main(
            [
                "score",
                "--manifest",
                str(run_out / "replay_manifest.json"),
                "--requests",
                str(slow_path),
                "--reference-requests",
                str(ref_path),
                "--gpu-samples",
                str(samples_path),
                "--gpu-exporters",
                str(exporters_path),
                "--tpot-s",
                "0.025",
                "--ttft-grid",
                "2.5",
                "--tpot-grid",
                "0.025,0.045",
                "--out",
                str(scored_path),
            ]
        )
        == 0
    )
    scored = json.loads(scored_path.read_text())
    assert scored["unit_economics"]["gpus"] == 2
    assert scored["aggregate"]["within_slo"] == 3
    assert scored["aggregate"]["fleet_size_multiplier"] == pytest.approx(2.0)
    grid_by_tpot = {c["slo"]["tpot_s"]: c["aggregate"] for c in scored["slo_grid"]}
    assert grid_by_tpot[0.025]["fleet_size_multiplier"] == pytest.approx(2.0)
    assert grid_by_tpot[0.045]["fleet_size_multiplier"] == pytest.approx(1.0)
    assert grid_by_tpot[0.025]["tco_per_1m_goodput_tokens"] == pytest.approx(
        2.0 * grid_by_tpot[0.045]["tco_per_1m_goodput_tokens"]
    )
