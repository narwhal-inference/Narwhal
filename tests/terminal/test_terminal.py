"""Tests for shared terminal console, theme, split-pill, hyperlink, key, and Braille helpers."""

from __future__ import annotations

import io
import json
import os
import select
import signal
import threading
import time

import pytest

from narwhal import command, logo
from narwhal import command_results as results
from narwhal.terminal import (
    DARK_THEME,
    LIGHT_THEME,
    NO_COLOR_THEME,
    PASTE_PREFIX,
    RESIZE_KEY,
    BraillePlot,
    BrailleSeries,
    KeyStream,
    PosixKeyReader,
    RawTerminal,
    ResizeWatcher,
    active_theme,
    chip,
    color_mode,
    interactive_console,
    no_color_active,
    osc8_link,
    paste_text,
    render_console,
    reset_color_mode,
    reset_theme_mode,
    resolve_theme_kind,
    set_color_mode,
    set_theme_mode,
    split_pills,
    theme_mode,
)


@pytest.mark.parametrize(
    ("argv", "expected_args", "expected_mode"),
    [
        (["dev", "ask", "hi"], ["dev", "ask", "hi"], "auto"),
        (["--color", "never", "dev", "ask"], ["dev", "ask"], "never"),
        (["dev", "ask", "--color=always"], ["dev", "ask"], "always"),
        (["--color", "invalid", "dev"], ["--color", "invalid", "dev"], "auto"),
        (["dev", "--", "--color", "never"], ["dev", "--", "--color", "never"], "auto"),
    ],
)
def test_color_arguments_strips_valid_flags_only(argv, expected_args, expected_mode):
    args, mode = results.color_arguments(argv)

    assert (args, mode) == (expected_args, expected_mode)


@pytest.mark.parametrize(
    ("argv", "expected_args", "expected_theme"),
    [
        (["dev", "ask", "hi"], ["dev", "ask", "hi"], "auto"),
        (["--theme", "light", "dev", "ask"], ["dev", "ask"], "light"),
        (["dev", "ask", "--theme=dark"], ["dev", "ask"], "dark"),
        (["--theme", "invalid", "dev"], ["--theme", "invalid", "dev"], "auto"),
        (["dev", "--", "--theme", "light"], ["dev", "--", "--theme", "light"], "auto"),
    ],
)
def test_theme_arguments_strips_valid_flags_only(argv, expected_args, expected_theme):
    args, mode = results.theme_arguments(argv)

    assert (args, mode) == (expected_args, expected_theme)


def test_color_mode_and_no_color_resolution(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert color_mode() == "auto"
    assert not no_color_active()

    monkeypatch.setenv("NO_COLOR", "1")
    assert no_color_active()

    tok = set_color_mode("always")
    try:
        assert not no_color_active()
        stream = io.StringIO()
        assert interactive_console(file=stream) is not None
    finally:
        reset_color_mode(tok)

    tok = set_color_mode("never")
    try:
        assert no_color_active()
        assert interactive_console(file=io.StringIO()) is None
        buf = io.StringIO()
        console = render_console(file=buf, width=80)
        console.print(BraillePlot([BrailleSeries("a", [(0, 0), (1, 1)])], height=4))
        assert "\x1b[" not in buf.getvalue()
    finally:
        reset_color_mode(tok)

    assert interactive_console(json=True, file=io.StringIO()) is None
    assert os.environ["NO_COLOR"] == "1"


@pytest.mark.parametrize(
    ("colorterm", "term", "expected_system"),
    [
        ("truecolor", "xterm-256color", "truecolor"),
        ("24bit", "xterm", "truecolor"),
        ("", "xterm-256color", "256"),
        ("", "tmux-256color", "256"),
        ("", "xterm", "standard"),
        ("", "dumb", "standard"),
    ],
)
def test_color_always_preserves_truecolor_and_256(monkeypatch, colorterm, term, expected_system):
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("COLORTERM", colorterm)
    monkeypatch.setenv("TERM", term)
    tok = set_color_mode("always")
    try:
        live_con = interactive_console(file=io.StringIO())
        text_con = render_console(file=io.StringIO(), width=80)
        assert live_con is not None
        assert live_con.color_system == expected_system
        assert text_con.color_system == expected_system
    finally:
        reset_color_mode(tok)


@pytest.mark.parametrize(
    ("environ", "mode", "color", "expected"),
    [
        ({}, "auto", "auto", "dark"),
        ({"COLORFGBG": "0;15"}, "auto", "auto", "light"),
        ({"COLORFGBG": "0;7"}, "auto", "auto", "light"),
        ({"COLORFGBG": "12;default;15"}, "auto", "auto", "light"),
        ({"COLORFGBG": "15;0"}, "auto", "auto", "dark"),
        ({"COLORFGBG": "15;8"}, "auto", "auto", "dark"),
        ({"COLORFGBG": "0;255"}, "auto", "auto", "light"),
        ({"COLORFGBG": "15;234"}, "auto", "auto", "dark"),
        ({"NARWHAL_THEME": "light"}, "auto", "auto", "light"),
        ({"COLORFGBG": "0;15"}, "dark", "auto", "dark"),
        ({"COLORFGBG": "15;0"}, "light", "auto", "light"),
        ({"COLORFGBG": "0;15", "NO_COLOR": "1"}, "light", "auto", "no_color"),
        ({"COLORFGBG": "0;15"}, "light", "never", "no_color"),
        ({"COLORFGBG": "0;15", "NO_COLOR": "1"}, "auto", "always", "light"),
    ],
)
def test_theme_resolution_covers_flags_colorfgbg_and_no_color(environ, mode, color, expected):
    assert resolve_theme_kind(mode, color=color, environ=environ) == expected
    resolved = active_theme(mode, color=color, environ=environ)
    assert resolved.kind == expected
    assert resolved.no_color is (expected == "no_color")


def test_theme_mode_context_tokens_round_trip(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("COLORFGBG", raising=False)
    monkeypatch.delenv("NARWHAL_THEME", raising=False)
    assert theme_mode() == "auto"
    assert active_theme() == DARK_THEME

    tok = set_theme_mode("light")
    try:
        assert theme_mode() == "light"
        assert active_theme() == LIGHT_THEME
    finally:
        reset_theme_mode(tok)

    assert theme_mode() == "auto"


def test_logo_art_adapts_contrast_across_dark_light_and_no_color(monkeypatch):
    dark_art = logo.art(logo.SMALL, theme=DARK_THEME)
    light_art = logo.art(logo.SMALL, theme=LIGHT_THEME)
    plain_art = logo.art(logo.SMALL, theme=NO_COLOR_THEME)

    assert dark_art.plain == light_art.plain == plain_art.plain
    dark_styles = {span.style for span in dark_art.spans}
    light_styles = {span.style for span in light_art.spans}
    assert "bright_white" in dark_styles
    assert "bright_white" not in light_styles
    assert LIGHT_THEME.logo_body in light_styles
    assert LIGHT_THEME.logo_tusk in light_styles
    assert plain_art.spans == []

    monkeypatch.setenv("NO_COLOR", "1")
    buf = io.StringIO()
    render_console(file=buf, width=80).print(logo.art(logo.LARGE))
    render_console(file=buf, width=80).print(logo.art(logo.HERO))
    assert "\x1b[" not in buf.getvalue()


def test_split_pills_and_osc8_link_render_and_degrade(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("COLORTERM", "truecolor")
    monkeypatch.setenv("TERM", "xterm-256color")

    dark_pills = split_pills(3, 1, theme=DARK_THEME)
    light_pills = split_pills(3, 1, theme=LIGHT_THEME)
    muted_pills = split_pills(3, 1, no_color=True)

    assert dark_pills.plain == " 3 prefill  1 decode "
    assert light_pills.plain == " 3 prefill  1 decode "
    assert muted_pills.plain == "[3 prefill][1 decode]"
    assert muted_pills.spans == []
    assert [span.style for span in light_pills.spans] == [
        LIGHT_THEME.prefill_pill,
        LIGHT_THEME.decode_pill,
    ]

    tok = set_color_mode("always")
    try:
        out = io.StringIO()
        link = osc8_link("CLI reference", "https://docs.narwhal-inference.com/reference/cli/")
        render_console(file=out, width=120).print(link, end="")
        rendered = out.getvalue()
        assert "\x1b]8;" in rendered
        assert "https://docs.narwhal-inference.com/reference/cli/" in rendered
        assert "CLI reference" in rendered
    finally:
        reset_color_mode(tok)

    unsafe = osc8_link("Unsafe", "https://example.com/\x1b]52;c;bad\x07")
    assert unsafe.spans == []
    monkeypatch.setenv("NO_COLOR", "1")
    plain_out = io.StringIO()
    render_console(file=plain_out, width=120).print(
        osc8_link("CLI reference", "https://docs.narwhal-inference.com/reference/cli/"),
        end="",
    )
    assert plain_out.getvalue() == "CLI reference"


def test_chip_and_key_stream_helpers():
    assert chip("prefill", "cyan", no_color=False) == (" prefill ", "bold black on cyan")
    assert chip("prefill", "cyan", no_color=True) == ("[prefill]", "")

    stream = KeyStream(["UP", "c"])
    assert [stream.read_key(), stream.read_key(), stream.read_key()] == ["UP", "c", "q"]

    with RawTerminal(io.StringIO()):
        pass


def test_posix_key_reader_decodes_multibyte_utf8_and_real_eof(monkeypatch):
    payload = iter("é€🐋x".encode())
    r_fd, w_fd = os.pipe()
    real_select = select.select
    writer_closed = False
    try:

        def drip_select(rlist, wlist, xlist, timeout=None):
            ready, _, _ = real_select([r_fd], [], [], 0.0)
            if not ready and not writer_closed:
                nxt = next(payload, None)
                if nxt is not None:
                    os.write(w_fd, bytes([nxt]))
            return real_select(rlist, wlist, xlist, timeout)

        monkeypatch.setattr(select, "select", drip_select)
        with os.fdopen(r_fd, "r", encoding="utf-8", closefd=False) as stream:
            reader = PosixKeyReader(stream)
            tokens = [reader.read_key(0.5) for _ in range(4)]
            os.close(w_fd)
            writer_closed = True
            eof_token = reader.read_key(0.2)

        assert tokens == ["é", "€", "🐋", "x"]
        assert eof_token == "q"
    finally:
        os.close(r_fd)
        if not writer_closed:
            os.close(w_fd)


def test_posix_key_reader_recovers_after_truncated_utf8_lead_byte():
    r_fd, w_fd = os.pipe()
    try:
        os.write(w_fd, b"\xe2w")
        with os.fdopen(r_fd, "r", encoding="utf-8", closefd=False) as stream:
            reader = PosixKeyReader(stream)
            first = reader.read_key(0.1)
            second = reader.read_key(0.1)
        assert first == "\ufffd"
        assert second == "w"
    finally:
        os.close(r_fd)
        os.close(w_fd)


def test_posix_key_reader_decodes_extended_csi_and_ss3_sequences(monkeypatch):
    wire = iter(
        b"\x1b[A\x1b[B\x1b[C\x1b[D"
        b"\x1bOA\x1bOB\x1bOC\x1bOD"
        b"\x1b[H\x1bOH\x1b[1~\x1b[7~"
        b"\x1b[F\x1bOF\x1b[4~\x1b[8~"
        b"\x1b[3~\x1b[3;5~\x1b[5~\x1b[6~"
        b"\x1b[Z\x1bOZ"
    )
    expected = [
        "UP",
        "DOWN",
        "RIGHT",
        "LEFT",
        "UP",
        "DOWN",
        "RIGHT",
        "LEFT",
        "HOME",
        "HOME",
        "HOME",
        "HOME",
        "END",
        "END",
        "END",
        "END",
        "DELETE",
        "DELETE",
        "PAGE_UP",
        "PAGE_DOWN",
        "BACKTAB",
        "BACKTAB",
    ]
    r_fd, w_fd = os.pipe()
    real_select = select.select
    dripping = True
    try:

        def drip_select(rlist, wlist, xlist, timeout=None):
            ready, _, _ = real_select([r_fd], [], [], 0.0)
            if not ready and dripping:
                nxt = next(wire, None)
                if nxt is not None:
                    os.write(w_fd, bytes([nxt]))
            return real_select(rlist, wlist, xlist, timeout)

        monkeypatch.setattr(select, "select", drip_select)
        with os.fdopen(r_fd, "r", encoding="utf-8", closefd=False) as stream:
            reader = PosixKeyReader(stream)
            actual = [reader.read_key(0.5) for _ in range(len(expected))]
            dripping = False
            os.write(w_fd, b"\x1b")
            bare_esc = reader.read_key(0.2)
            os.write(w_fd, b"\x03")
            with pytest.raises(KeyboardInterrupt):
                reader.read_key(0.2)

        assert actual == expected
        assert bare_esc == "ESC"
    finally:
        os.close(r_fd)
        os.close(w_fd)


def test_posix_key_reader_drains_bracketed_paste_and_mouse_without_leaking_bytes():
    wire = (
        b"\x1b[200~hello\r\nworld\x1b[201~"
        b"\x1b[200~q\x1b[201~"
        b"\x1b[<64;10;20M"
        b"\x1b[<0;15;8m"
        b"\x1b[M !#"
        b"\x1b]11;rgb:0000/0000/0000\x07"
        b"w"
    )
    r_fd, w_fd = os.pipe()
    try:
        os.write(w_fd, wire)
        with os.fdopen(r_fd, "r", encoding="utf-8", closefd=False) as stream:
            reader = PosixKeyReader(stream)
            first_paste = reader.read_key(0.2)
            second_paste = reader.read_key(0.2)
            sgr_wheel = reader.read_key(0.2)
            sgr_release = reader.read_key(0.2)
            x10_click = reader.read_key(0.2)
            osc_reply = reader.read_key(0.2)
            trailing_key = reader.read_key(0.2)
            idle = reader.read_key(0.01)

        assert first_paste == f"{PASTE_PREFIX}hello\nworld"
        assert paste_text(first_paste) == "hello\nworld"
        assert second_paste == f"{PASTE_PREFIX}q"
        assert second_paste != "q"
        assert paste_text("w") is None
        assert [sgr_wheel, sgr_release, x10_click, osc_reply] == [None, None, None, None]
        assert trailing_key == "w"
        assert idle is None
    finally:
        os.close(r_fd)
        os.close(w_fd)


def test_posix_key_reader_drains_64k_paste_boundary_and_long_osc_without_leaking_q():
    for paste_body in (b"a" * 65533, (b"a" * 65536) + b"q"):
        r_fd, w_fd = os.pipe()
        received: list[str | None] = []
        try:
            payload = (
                b"\x1b[200~"
                + paste_body
                + b"\x1b[201~"
                + b"\x1b]52;c;"
                + (b"A" * 200)
                + b"q\x07"
                + b"x"
            )

            def writer(fd: int, data: bytes) -> None:
                view = memoryview(data)
                offset = 0
                while offset < len(view):
                    offset += os.write(fd, view[offset : offset + 8192])
                os.close(fd)

            t = threading.Thread(target=writer, args=(w_fd, payload), daemon=True)
            t.start()
            with os.fdopen(r_fd, "r", encoding="utf-8", closefd=False) as stream:
                reader = PosixKeyReader(stream)
                received.append(reader.read_key(1.0))
                received.append(reader.read_key(1.0))
                received.append(reader.read_key(1.0))
            t.join(timeout=2.0)
            assert received[0] is not None
            assert received[0].startswith(PASTE_PREFIX)
            assert "\x1b" not in received[0]
            assert received[1] is None
            assert received[2] == "x"
        finally:
            os.close(r_fd)


def test_posix_key_reader_drains_split_paste_and_large_osc_in_bulk_reads(monkeypatch):
    r_fd, w_fd = os.pipe()
    read_calls = 0
    real_os_read = os.read
    real_select = select.select
    writer_closed = False
    segments = iter(
        (
            b"\x1b[200~" + (b"a" * 4096),
            (b"b" * 30000),
            (b"c" * 32000) + b"q\x1b[201",
            b"~\x1b]52;c;" + (b"Z" * 16384) + b"q\x1b",
            b"\\\x1b]11;rgb:00/00/00\x07k",
        )
    )

    def feed_select(rlist, wlist, xlist, timeout=None):
        nonlocal writer_closed
        ready, _, _ = real_select([r_fd], [], [], 0.0)
        if not ready and not writer_closed:
            nxt = next(segments, None)
            if nxt is None:
                os.close(w_fd)
                writer_closed = True
            else:
                os.write(w_fd, nxt)
        return real_select(rlist, wlist, xlist, timeout)

    def counting_read(fd: int, n: int) -> bytes:
        nonlocal read_calls
        if fd == r_fd:
            read_calls += 1
        return real_os_read(fd, n)

    monkeypatch.setattr(select, "select", feed_select)
    monkeypatch.setattr(os, "read", counting_read)

    try:
        with os.fdopen(r_fd, "r", encoding="utf-8", closefd=False) as stream:
            reader = PosixKeyReader(stream)
            first = reader.read_key(1.0)
            second = reader.read_key(1.0)
            third = reader.read_key(1.0)
            fourth = reader.read_key(1.0)

        assert first is not None
        assert first.startswith(PASTE_PREFIX)
        assert len(first) == len(PASTE_PREFIX) + 65536
        assert "q" not in first
        assert second is None
        assert third is None
        assert fourth == "k"
        assert read_calls <= 64
    finally:
        os.close(r_fd)
        if not writer_closed:
            os.close(w_fd)


@pytest.mark.skipif(not hasattr(signal, "SIGWINCH"), reason="SIGWINCH requires POSIX")
def test_posix_key_reader_wakes_immediately_on_sigwinch():
    chained: list[int] = []
    previous = signal.getsignal(signal.SIGWINCH)
    signal.signal(signal.SIGWINCH, lambda signum, _frame: chained.append(signum))
    r_fd, w_fd = os.pipe()
    try:
        with (
            os.fdopen(r_fd, "r", encoding="utf-8", closefd=False) as stream,
            ResizeWatcher(),
        ):
            reader = PosixKeyReader(stream)
            timer = threading.Timer(0.04, lambda: os.kill(os.getpid(), signal.SIGWINCH))
            start = time.monotonic()
            timer.start()
            token = reader.read_key(2.0)
            elapsed = time.monotonic() - start
            timer.join(timeout=1.0)

        assert token == RESIZE_KEY
        assert elapsed < 0.5
        assert chained == [signal.SIGWINCH]
        os.kill(os.getpid(), signal.SIGWINCH)
        assert chained == [signal.SIGWINCH, signal.SIGWINCH]
    finally:
        signal.signal(signal.SIGWINCH, previous)
        os.close(r_fd)
        os.close(w_fd)


def test_cli_strips_theme_and_color_before_or_after_subcommand_preserving_json(capsys):
    code = command.main(["--theme", "light", "card", "list", "--color=always", "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["status"] == "success"
    assert len(payload["data"]["cards"]) >= 1
    assert theme_mode() == "auto"
    assert color_mode() == "auto"

    code_after = command.main(["card", "list", "--theme=dark", "--format=json"])
    payload_after = json.loads(capsys.readouterr().out)
    assert code_after == 0
    assert payload_after["status"] == "success"
    assert theme_mode() == "auto"

    with pytest.raises(SystemExit) as excinfo:
        command.main(["--theme", "rainbow", "config", "--help"])
    assert excinfo.value.code == 2


def test_detect_workspace_covers_manifests_and_runs_read_only(tmp_path):
    from narwhal.terminal import detect_workspace

    empty = detect_workspace(tmp_path)
    assert empty.target is None
    assert empty.summary == "no fleet manifest in current directory"

    (tmp_path / "fleet.json").write_text(
        json.dumps({"engines": [{"iid": "e0"}, {"iid": "e1"}]}),
        encoding="utf-8",
    )
    router_ws = detect_workspace(tmp_path)
    assert router_ws.target == "router"
    assert "fleet.json (2 engines)" in router_ws.summary

    k8s_dir = tmp_path / "k8s"
    k8s_dir.mkdir()
    (k8s_dir / "narwhal-fleet.yaml").write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\nkind: NarwhalFleet\nspec: {}\n",
        encoding="utf-8",
    )
    k8s_ws = detect_workspace(k8s_dir)
    assert k8s_ws.target == "kubernetes"
    assert "target: kubernetes" in k8s_ws.summary

    rec_dir = tmp_path / "recorded"
    (rec_dir / ".narwhal" / "runs" / "prod").mkdir(parents=True)
    (rec_dir / ".narwhal" / "runs" / "prod" / "run.json").write_text(
        json.dumps({"target": "ssh", "stages": {}}),
        encoding="utf-8",
    )
    rec_ws = detect_workspace(rec_dir)
    assert rec_ws.target == "ssh"
    assert ".narwhal/runs/prod (ssh)" in rec_ws.summary


def test_cli_support_failure_renders_left_gutter_on_interactive_stderr(
    tmp_path, monkeypatch, capsys
):
    import sys

    from narwhal.cli_support import failure

    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    assert failure("narwhal", "fleet status", RuntimeError("no router controls the fleet"), 4) == 4
    err = capsys.readouterr().err
    assert "narwhal: fleet status: no router controls the fleet" in err
    assert "│ Fix:" in err
    assert "│ Docs: https://docs.narwhal-inference.com/reference/cli/fleet/" in err


@pytest.mark.parametrize(
    ("operation", "detail", "hint"),
    [
        (
            "dev watch /runs/dev: load instance",
            "no fleet here; start one with narwhal deploy run --target local --run /runs/dev",
            "narwhal deploy run --target local --run /runs/dev",
        ),
        (
            "fleet status",
            "name the fleet with --fleet, or its routers with --router for a fleet started by hand",
            "Pass --fleet FILE, or --router URL for each router",
        ),
        (
            "fleet explain",
            "name the fleet with --fleet, --namespace or the --run directory that follows it",
            "Pass --fleet FILE, --namespace NAME, or --run DIR",
        ),
        (
            "fleet status",
            "the local fleet in /runs/dev is stopped; start it with "
            "narwhal deploy run --target local --run /runs/dev",
            "narwhal deploy run --target local --run /runs/dev",
        ),
        (
            "fleet drain",
            "the --router URLs belong to different fleets: http://a, http://b; "
            "pass the routers of one fleet",
            "Pass --router only for the routers of one fleet",
        ),
    ],
    ids=["no-local-fleet", "no-ssh-fleet", "no-kubernetes-fleet", "stopped-fleet", "two-fleets"],
)
def test_fix_hint_agrees_with_the_error(operation, detail, hint, capsys):
    from narwhal.terminal.diagnostics import render_diagnostic

    render_diagnostic(
        command="narwhal", operation=operation, detail=detail, error=FileNotFoundError(detail)
    )

    assert f"Fix:  {hint}\n" in capsys.readouterr().err
