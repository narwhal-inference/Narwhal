"""Tests for local `progress.View` and download progress formatting in a headless console."""

from __future__ import annotations

import argparse
import hashlib
import io
import re
from pathlib import Path
from types import SimpleNamespace

from rich.console import Console

from narwhal.deployment.pipeline import progress
from narwhal.dev import deploy_commands, downloads

ANSI = re.compile(r"\x1b\[[0-9;]*m")


def test_format_download_progress_reports_mib_rate_and_eta():
    line = downloads.format_download_progress(
        "model.gguf",
        100 * 1024 * 1024,
        300 * 1024 * 1024,
        50 * 1024 * 1024,
    )
    assert "model.gguf: 100.0 / 300.0 MiB" in line
    assert "50.0 MB/s" in line
    assert "ETA 0:04" in line


def test_watch_downloads_routes_fetch_progress_and_resets(tmp_path, monkeypatch):
    class _FakeResp:
        def __init__(self) -> None:
            self.headers = {"Content-Length": "4"}
            self._chunks = iter([b"abcd", b""])

        def read(self, _n: int) -> bytes:
            return next(self._chunks)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(downloads.urllib.request, "urlopen", lambda *a, **kw: _FakeResp())
    outer: list[tuple[str, int, int]] = []
    inner: list[tuple[str, int, int]] = []
    with (
        downloads.watch_downloads(
            lambda name, done, total, rate: outer.append((name, done, total))
        ),
    ):
        with downloads.watch_downloads(
            lambda name, done, total, rate: inner.append((name, done, total))
        ):
            downloads.fetch("https://example.com/a.bin", tmp_path / "a.bin")
        downloads.fetch("https://example.com/b.bin", tmp_path / "b.bin")
    downloads.fetch("https://example.com/c.bin", tmp_path / "c.bin")

    assert inner
    assert all(item == ("a.bin", 4, 4) for item in inner)
    assert outer
    assert all(item == ("b.bin", 4, 4) for item in outer)


def test_local_run_renders_progress_view_on_tty(tmp_path, monkeypatch):
    buf = io.StringIO()
    console = Console(file=buf, width=100, force_terminal=True, color_system="standard")
    monkeypatch.setattr(progress, "terminal", lambda json=False: console)
    fake_fleet = SimpleNamespace(
        path=tmp_path / "fleet.yaml",
        local={"portBase": 18000},
        template={"model": {"served_name": "demo-model"}, "ports": {"router": 18000}},
        graph=SimpleNamespace(stages={}),
    )

    def fake_run(fleet, directory, *, alongside=False, observer=None):
        assert observer is not None
        return {
            "status": "ready",
            "run": str(directory / "run-1"),
            "router": "http://127.0.0.1:18000",
            "downloaded": ["model.gguf"],
        }

    monkeypatch.setattr(deploy_commands.local_target, "run", fake_run)
    args = argparse.Namespace(action="run", alongside=False)
    code = deploy_commands._local_run(args, fake_fleet, Path(tmp_path))
    text = ANSI.sub("", buf.getvalue())
    assert code == 0
    assert "Local fleet is ready" in text
    assert "http://127.0.0.1:18000" in text
    assert "Next" in text


def test_local_init_streams_download_progress_bar_on_tty(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TERM", "xterm-256color")
    buf = io.StringIO()
    console = Console(
        file=buf,
        width=100,
        force_terminal=True,
        force_interactive=True,
        color_system="standard",
    )
    monkeypatch.setattr(progress, "terminal", lambda json=False: console)

    def fake_init(directory, *, template_name=None, local=None):
        sink = downloads._progress_sink.get()
        assert sink is not None
        payload = b"abcd" * 1024
        sha = hashlib.sha256(payload).hexdigest()

        class _FakeResp:
            def __init__(self) -> None:
                self.headers = {"Content-Length": str(len(payload))}
                self._chunks = iter([payload, b""])

            def read(self, _n: int) -> bytes:
                return next(self._chunks)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        monkeypatch.setattr(downloads.urllib.request, "urlopen", lambda *a, **kw: _FakeResp())
        downloads._asset(
            "https://example.com/model.gguf",
            directory / "model.gguf",
            sha,
            downloads.fetch,
        )
        return {
            "status": "written",
            "fleet": str(directory / "fleet.yaml"),
            "run": str(directory),
            "template": "direct-ernie45-03b-v1.json",
            "template_sha256": "0" * 64,
            "downloaded": ["model.gguf"],
        }

    monkeypatch.setattr(deploy_commands.local_target, "init", fake_init)
    args = argparse.Namespace(
        action="init",
        out=None,
        name=None,
        hosts=None,
        known_hosts=None,
        jump=None,
        gpus_per_engine=None,
        engine_key=False,
        backend=None,
        transport=None,
        release=None,
        release_manifest=None,
        skip_signature_check=False,
        model_token_env=None,
        router_pair=False,
        interface=None,
        engine_count=2,
        port_base=28500,
        accelerator="none",
        model=None,
        template=None,
    )
    code = deploy_commands._local_init(args, tmp_path)
    captured = capsys.readouterr()
    text = ANSI.sub("", buf.getvalue())
    assert code == 0
    assert "model.gguf:" in text
    assert "MiB" in text
    assert "MB/s" in text
    assert "downloading model.gguf" not in captured.err
    assert f"Then: narwhal deploy plan --target local --run {tmp_path}" in captured.out


def test_local_down_renders_frameless_teardown_progress_and_summary_on_tty(tmp_path, monkeypatch):
    buf = io.StringIO()
    console = Console(file=buf, width=100, force_terminal=True, color_system="standard")
    monkeypatch.setattr(progress, "terminal", lambda json=False: None if json else console)
    seen_frames: list[str] = []

    def fake_down(directory, *, delete=False, on_progress=None):
        assert delete is True
        assert on_progress is not None
        on_progress("plan", "router")
        on_progress("plan", "engine-0")
        on_progress("plan", "run directory")
        on_progress("stopping", "router")
        seen_frames.append(ANSI.sub("", buf.getvalue()))
        on_progress("stopped", "router")
        on_progress("stopping", "engine-0")
        on_progress("stopped", "engine-0")
        on_progress("deleting", "run directory")
        on_progress("removed", "run directory")
        return {"status": "removed", "run": str(directory), "stopped": ["router", "engine-0"]}

    monkeypatch.setattr(deploy_commands.local_target, "down", fake_down)
    args = argparse.Namespace(action="down", run=tmp_path, delete=True)
    code = deploy_commands.local_command(args)
    text = ANSI.sub("", buf.getvalue())
    assert code == 0
    assert any("stopping router" in frame for frame in seen_frames)
    assert "Local fleet stopped and removed" in text
    assert "router: stopped" in text
    assert "engine-0: stopped" in text
    for border in ("╭", "╮", "╰", "╯", "┌", "┐", "└", "┘"):
        assert border not in text
