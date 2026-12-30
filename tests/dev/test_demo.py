"""Tests for the load phases and the report of `narwhal dev demo`."""

from __future__ import annotations

import io

import httpx
import pytest

from narwhal.dev import demo

from .conftest import Terminal, clock, metrics, stream, token

SPLIT = {"pools": {"prefill": ["n1"], "decode": ["n2", "n3"]}, "control": {"flips": {"n2": 4}}}


def fetch(url):
    """Fixed router state and empty metrics."""
    return SPLIT, metrics()


def served(body: dict) -> httpx.Response:
    """Streamed reply of one token."""
    return httpx.Response(200, content=stream(token("a")))


def test_demo_sends_long_replies_then_long_prompts_and_reports_the_split(launched, router):
    transport = router(served)

    found = demo.run(
        launched(), seconds=1.0, concurrency=1, fetch=fetch, transport=transport,
        out=io.StringIO(), clock=clock(0.6), sleep=lambda s: None,
    )  # fmt: skip

    assert found["status"] == "completed"
    assert found["phases"] == [
        {"name": "long replies", "requests": 1, "failed": 0},
        {"name": "long prompts", "requests": 1, "failed": 0},
    ]
    assert (found["role_switches"], found["split"]) == (4, {"prefill": 1, "decode": 2})
    assert [body["max_tokens"] for body in transport.bodies] == [
        demo.REPLY_TOKENS,
        demo.PROMPT_TOKENS,
    ]
    assert transport.bodies[1]["messages"][0]["content"] == demo.LONG_PROMPT


def test_demo_counts_the_requests_each_phase_failed(launched, router):
    reply = lambda body: (
        served(body) if body["max_tokens"] == demo.REPLY_TOKENS else httpx.Response(429)
    )

    found = demo.run(
        launched(), seconds=1.0, concurrency=1, fetch=fetch, transport=router(reply),
        out=io.StringIO(), clock=clock(0.6), sleep=lambda s: None,
    )  # fmt: skip

    assert [phase["failed"] for phase in found["phases"]] == [0, 1]
    assert (found["requests"], found["failed"]) == (2, 1)


def test_demo_draws_the_live_view_until_the_load_settles(launched, router):
    out = Terminal()

    found = demo.run(
        launched(), seconds=1.0, concurrency=1, fetch=fetch, transport=router(served),
        out=out, clock=clock(2.0), sleep=lambda s: None,
    )  # fmt: skip

    assert found["status"] == "completed"
    assert "narwhal dev demo" in out.getvalue()


def test_demo_raises_the_error_that_stopped_the_load(launched):
    def broken(request):
        raise RuntimeError("transport broke")

    with pytest.raises(RuntimeError, match="transport broke"):
        demo.run(
            launched(), seconds=1.0, concurrency=1, fetch=fetch,
            transport=httpx.MockTransport(broken), out=io.StringIO(), clock=clock(0.6),
        )  # fmt: skip


def test_demo_refuses_a_fleet_that_is_not_launched(launched):
    with pytest.raises(ValueError, match="this one is stopped"):
        demo.run(launched(phase=None))


@pytest.mark.parametrize(
    "arguments", [{"seconds": 0}, {"concurrency": 0}], ids=["seconds", "concurrency"]
)
def test_demo_refuses_a_load_that_is_not_positive(tmp_path, arguments):
    with pytest.raises(ValueError, match="must be positive"):
        demo.run(tmp_path, **arguments)


def test_load_note_names_the_phase_and_the_seconds_left():
    load = demo.Load("http://r", "m", {}, seconds=30, concurrency=4, clock=clock(10))
    load.current = load.phases[1]
    load.current.started = 0

    assert load.note() == "phase 2 of 2: long prompts, 20 s left, 4 in flight"


def test_demo_progress_bar_and_token_shape_render_across_color_and_no_color(monkeypatch):
    from rich.console import Console

    from narwhal.dev import watch

    load = demo.Load("http://r", "m", {}, seconds=30.0, concurrency=8, clock=lambda: 15.0)
    load.current = load.phases[0]
    load.current.started = 5.0
    load.current.requests = 20
    prog_replies = load.progress()
    assert prog_replies is not None
    assert prog_replies["name"] == "long replies"
    assert prog_replies["elapsed_s"] == 10.0
    assert prog_replies["output_tokens"] == demo.REPLY_TOKENS
    assert prog_replies["prompt_tokens"] < 30

    load.current = load.phases[1]
    load.current.started = 0.0
    load.current.requests = 30
    prog_prompts = load.progress()
    assert prog_prompts is not None
    assert prog_prompts["name"] == "long prompts"
    assert prog_prompts["output_tokens"] == demo.PROMPT_TOKENS
    assert prog_prompts["prompt_tokens"] > 500

    shown = watch.view(None, watch.parse(15.0, SPLIT, metrics(served=30), "http://r"))
    context = watch.Context(None, "http://r", "model", 4)

    color_buf = io.StringIO()
    color_con = Console(file=color_buf, width=80, force_terminal=True, color_system="truecolor")
    color_con.print(watch.panel(shown, context, [], workload=prog_prompts))
    color_txt = color_buf.getvalue()
    assert "phase 2/2 long prompts" in color_txt
    assert "15/30s" in color_txt
    assert f"x{demo.PROMPT_TOKENS} tok" in color_txt
    assert "━" in color_txt

    monkeypatch.setenv("NO_COLOR", "1")
    plain_buf = io.StringIO()
    plain_con = Console(file=plain_buf, width=80, no_color=True, color_system=None)
    plain_con.print(watch.panel(shown, context, [], workload=prog_replies))
    plain_txt = plain_buf.getvalue()
    assert "\x1b[" not in plain_txt
    assert "phase 1/2 long replies" in plain_txt
    assert "[" in plain_txt
    assert "=" in plain_txt
    assert "10/30s" in plain_txt
    assert f"x{demo.REPLY_TOKENS} tok" in plain_txt
    assert max(len(line) for line in plain_txt.splitlines()) <= 80
