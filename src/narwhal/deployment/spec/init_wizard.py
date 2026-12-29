"""Interactive zero-flag terminal wizard for `narwhal deploy init`."""

from __future__ import annotations

import secrets
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TextIO

import yaml
from rich.console import Console, Group
from rich.panel import Panel
from rich.text import Text

import narwhal

from ...backends import DEFAULT_BACKEND
from ...backends import names as backend_names
from ...files import write_private
from ...terminal.console import no_color_active
from ...terminal.keys import KeyReader, PosixKeyReader, RawTerminal
from . import deploy_init

FLEET_FILE = "narwhal-fleet.yaml"
SECRETS_FILE = "narwhal-fleet-secrets.yaml"
LOCAL_RUN_DIR = Path("runs/dev")
LOCAL_FLEET_FILE = "fleet.yaml"
TRANSPORTS = ("auto", "ucx_tcp", "ucx_rdma")
ROUTER_MODES = ("single", "router-pair")
WRITE_MODES = ("offline draft manifest", "inspect hosts over SSH now")
PAIR_MIN_HOSTS = 3


def wizard_eligible(raw_argv: Sequence[str] | None) -> bool:
    """Return True when `raw_argv` is `['deploy', 'init']` with no extra flags."""
    return raw_argv is not None and list(raw_argv) == ["deploy", "init"]


def _render_step(console: Console, title: str, lines: Sequence[str | Text]) -> None:
    console.print(
        Panel(
            Group(*(line if isinstance(line, Text) else Text(line) for line in lines)),
            title=title,
            subtitle=Text("Enter confirm  ·  Esc cancel"),
            border_style="blue" if not console.no_color else "none",
            padding=(0, 1),
        )
    )


def _prompt_choice(
    console: Console,
    reader: KeyReader,
    title: str,
    options: Sequence[str],
    *,
    preview: Sequence[str] = (),
) -> str | None:
    index = 0
    while True:
        body: list[str | Text] = list(preview)
        if body:
            body.append("")
        for i, label in enumerate(options):
            marker = "> " if i == index else "  "
            style = "bold cyan" if (i == index and not console.no_color) else ""
            body.append(Text(f"{marker}{label}", style=style))
        _render_step(console, title, body)
        key = reader.read_key(timeout_s=0.5)
        if key in ("ESC", "\x03"):
            return None
        if key == "ENTER":
            return options[index]
        if key in ("UP", "LEFT", "k"):
            index = (index - 1) % len(options)
        elif key in ("DOWN", "RIGHT", "j"):
            index = (index + 1) % len(options)


def _prompt_text(
    console: Console,
    reader: KeyReader,
    title: str,
    label: str,
    default: str,
    *,
    preview: Sequence[str] = (),
) -> str | None:
    buffer = ""
    while True:
        shown = buffer if buffer else f"{default} (default)"
        body: list[str | Text] = [*preview]
        if body:
            body.append("")
        body.append(f"{label}: {shown}")
        _render_step(console, title, body)
        key = reader.read_key(timeout_s=0.5)
        if key in ("ESC", "\x03"):
            return None
        if key == "ENTER":
            return buffer.strip() or default
        if key == "BACKSPACE":
            buffer = buffer[:-1]
        elif key is not None and len(key) == 1 and key.isprintable():
            buffer += key


def _split_preview(engine_count: int) -> str:
    prefill = max(1, engine_count // 2)
    decode = max(1, engine_count - prefill)
    return f"{prefill}P:{decode}D"


def _write_local_draft(
    base: Path,
    template_name: str,
    engine_count: int,
    port_base: int,
    accelerator: str,
) -> Path:
    run_dir = base / LOCAL_RUN_DIR
    run_dir.mkdir(parents=True, exist_ok=True)
    out = run_dir / LOCAL_FLEET_FILE
    deploy_init._check_out(out)
    manifest = {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet"},
        "spec": {
            "local": {
                "template": template_name,
                "engineCount": engine_count,
                "portBase": port_base,
                "accelerator": accelerator,
            }
        },
    }
    out.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    return out


def _write_ssh_draft(
    base: Path,
    *,
    name: str,
    hosts: Sequence[str],
    known_hosts: str,
    model: str,
    backend: str,
    transport: str,
    router_pair: bool,
    ttft_s: str,
    tpot_s: str,
) -> tuple[Path, Path]:
    out = base / FLEET_FILE
    secrets_path = deploy_init.secrets_path(out)
    deploy_init._check_out(out, secrets_path)
    parsed_model = deploy_init.Model.read(model)
    host_entries = [
        {"name": f"host-{idx + 1}", "destination": dest} for idx, dest in enumerate(hosts)
    ]
    model_block: dict[str, Any] = {
        "name": parsed_model.name,
        "treeSha256": "0" * 64,
    }
    if parsed_model.fetch is not None:
        fetch_block: dict[str, str] = {"source": parsed_model.fetch}
        if parsed_model.fetch.startswith("hf://"):
            fetch_block["revision"] = "0" * 40
        model_block["fetch"] = fetch_block
    launch_entries: list[dict[str, str]] = [{"name": "NARWHAL_ENGINE_BACKEND", "value": backend}]
    if transport != "auto":
        launch_entries.append({"name": "NARWHAL_TRANSFER_TRANSPORT", "value": transport})
    ssh_block: dict[str, Any] = {
        "knownHosts": known_hosts,
        "secretsFile": secrets_path.name,
        "modelDir": parsed_model.directory or f"/srv/models/{parsed_model.name}",
        "runDir": "/srv/narwhal/runs",
        "hosts": host_entries,
        "router": {"host": host_entries[0]["name"], "url": "http://192.0.2.11:8000"},
        "monitoring": {"fleetName": name},
    }
    if router_pair and len(host_entries) >= PAIR_MIN_HOSTS:
        ssh_block["standby"] = {"host": host_entries[1]["name"], "url": "http://192.0.2.12:8000"}
        ssh_block["loadBalancer"] = {
            "host": host_entries[2]["name"],
            "url": "http://192.0.2.13:8080",
        }
        ssh_block["lease"] = {"witnessHost": host_entries[2]["name"]}
    manifest: dict[str, Any] = {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet"},
        "spec": {
            "release": {
                "version": narwhal.__version__,
                "manifestSha256": "0" * 64,
            },
            "engines": {
                "image": "registry.example.com/narwhal-engine@sha256:" + "0" * 64,
                "model": model_block,
                "nodes": [{"node": entry["name"]} for entry in host_entries],
                "launch": launch_entries,
            },
            "slo": {
                "ttftS": ttft_s,
                "tpotS": tpot_s,
            },
            "ssh": ssh_block,
        },
    }
    secrets_text = deploy_init.ssh_secrets_text(
        {
            deploy_init.ROUTER_TOKEN_KEY: secrets.token_hex(32),
            deploy_init.ATTESTATION_KEY_KEY: secrets.token_hex(32),
        }
    )
    write_private(secrets_path, secrets_text.encode("utf-8"))
    out.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    return out, secrets_path


def _local_ttft_hint(model_path: str, ttft_s: str) -> str:
    candidate = Path(model_path)
    config_file = candidate / "config.json" if candidate.is_dir() else candidate
    if not config_file.is_file():
        return "TTFT budget check: skipped (model config.json not on workstation)"
    return f"TTFT budget check: config.json found locally (target {ttft_s}s)"


def run_init_wizard(
    *,
    keys: KeyReader | None = None,
    out_stream: TextIO | None = None,
    cwd: Path | None = None,
    local_writer: Callable[[Path, str, int, int, str], Path] | None = None,
    ssh_online_writer: Callable[[dict[str, Any]], int] | None = None,
) -> int:
    """Run the interactive setup wizard and return 0 on write or 130 on cancel."""
    base = Path.cwd() if cwd is None else cwd
    stream = sys.stdout if out_stream is None else out_stream
    muted = no_color_active()
    console = Console(
        file=stream,
        highlight=False,
        markup=False,
        no_color=muted,
        color_system=None if muted else "auto",
    )
    raw_ctx = RawTerminal(sys.stdin) if keys is None else None
    reader: KeyReader = keys if keys is not None else PosixKeyReader(sys.stdin)
    if raw_ctx is not None:
        raw_ctx.__enter__()
    try:
        target = _prompt_choice(
            console,
            reader,
            "narwhal deploy init (1/2): Target",
            ("local", "ssh"),
            preview=("Choose where this Narwhal fleet runs.",),
        )
        if target is None:
            console.print("Cancelled. No files written.")
            return 130

        if target == "local":
            return _run_local_flow(console, reader, base, local_writer)
        return _run_ssh_flow(console, reader, base, ssh_online_writer)
    except KeyboardInterrupt:
        console.print("Cancelled. No files written.")
        return 130
    finally:
        if raw_ctx is not None:
            raw_ctx.__exit__(None, None, None)


def _run_local_flow(
    console: Console,
    reader: KeyReader,
    base: Path,
    local_writer: Callable[[Path, str, int, int, str], Path] | None,
) -> int:
    from ...dev import target as local_target

    templates = list(local_target.installed().keys())
    default_tpl = local_target.default_template()
    ordered = [default_tpl, *[t for t in templates if t != default_tpl]]
    selected_tpl = _prompt_choice(console, reader, "Local template", ordered)
    if selected_tpl is None:
        console.print("Cancelled. No files written.")
        return 130
    count_text = _prompt_text(console, reader, "Engine count", "Engines (2-8)", "4")
    if count_text is None:
        console.print("Cancelled. No files written.")
        return 130
    try:
        engine_count = max(2, min(8, int(count_text)))
    except ValueError:
        engine_count = 4
    port_text = _prompt_text(console, reader, "Router port base", "Port base", "18000")
    if port_text is None:
        console.print("Cancelled. No files written.")
        return 130
    try:
        port_base = int(port_text)
    except ValueError:
        port_base = 18000
    accel = _prompt_choice(console, reader, "Accelerator", ("auto", "none"))
    if accel is None:
        console.print("Cancelled. No files written.")
        return 130
    preview = (
        f"Template: {selected_tpl}",
        f"Topology: {engine_count} engines ({_split_preview(engine_count)})",
        f"Router URL: http://127.0.0.1:{port_base}",
        f"Accelerator: {accel}",
    )
    confirm = _prompt_choice(
        console, reader, "Confirm local fleet.yaml", ("write", "cancel"), preview=preview
    )
    if confirm != "write":
        console.print("Cancelled. No files written.")
        return 130
    writer = local_writer or _write_local_draft
    out = writer(base, selected_tpl, engine_count, port_base, accel)
    console.print(f"Wrote {out}")
    console.print("Next: narwhal doctor --target local")
    console.print("Next: narwhal deploy run --target local")
    return 0


def _run_ssh_flow(
    console: Console,
    reader: KeyReader,
    base: Path,
    ssh_online_writer: Callable[[dict[str, Any]], int] | None,
) -> int:
    name = _prompt_text(console, reader, "Fleet name", "Name", "first-fleet")
    if name is None:
        console.print("Cancelled. No files written.")
        return 130
    hosts_raw = _prompt_text(
        console,
        reader,
        "SSH hosts",
        "Hosts (comma-separated)",
        "deploy@host-a.example.com,deploy@host-b.example.com",
    )
    if hosts_raw is None:
        console.print("Cancelled. No files written.")
        return 130
    hosts = [item.strip() for item in hosts_raw.split(",") if item.strip()]
    known_hosts = _prompt_text(
        console, reader, "Pinned host keys", "known_hosts path", "ssh.known_hosts"
    )
    if known_hosts is None:
        console.print("Cancelled. No files written.")
        return 130
    model = _prompt_text(
        console, reader, "Model source", "Model path or hf:// source", "/srv/models/served-model"
    )
    if model is None:
        console.print("Cancelled. No files written.")
        return 130
    available_backends = sorted(backend_names())
    ordered_backends = (
        [DEFAULT_BACKEND, *[b for b in available_backends if b != DEFAULT_BACKEND]]
        if DEFAULT_BACKEND in available_backends
        else available_backends
    )
    backend = _prompt_choice(console, reader, "Engine backend", ordered_backends)
    if backend is None:
        console.print("Cancelled. No files written.")
        return 130
    transport = _prompt_choice(console, reader, "KV transport", TRANSPORTS)
    if transport is None:
        console.print("Cancelled. No files written.")
        return 130
    pair_warning = (
        (f"Warning: router-pair requires at least {PAIR_MIN_HOSTS} hosts (have {len(hosts)}).",)
        if len(hosts) < PAIR_MIN_HOSTS
        else ()
    )
    router_mode = _prompt_choice(console, reader, "Router mode", ROUTER_MODES, preview=pair_warning)
    if router_mode is None:
        console.print("Cancelled. No files written.")
        return 130
    router_pair = router_mode == "router-pair"
    if router_pair and len(hosts) < PAIR_MIN_HOSTS:
        router_pair = False
    ttft_s = _prompt_text(console, reader, "TTFT SLO", "TTFT target (seconds)", "2.0")
    if ttft_s is None:
        console.print("Cancelled. No files written.")
        return 130
    tpot_s = _prompt_text(console, reader, "TPOT SLO", "TPOT target (seconds)", "0.05")
    if tpot_s is None:
        console.print("Cancelled. No files written.")
        return 130
    preview = [
        f"Fleet: {name}  ({len(hosts)} host(s), {_split_preview(max(2, len(hosts)))})",
        f"Model: {model}  backend={backend}  transport={transport}",
        f"SLO: ttft={ttft_s}s  tpot={tpot_s}s",
        _local_ttft_hint(model, ttft_s),
    ]
    if router_mode == "router-pair" and len(hosts) < PAIR_MIN_HOSTS:
        preview.append(
            f"Warning: router-pair disabled because fewer than {PAIR_MIN_HOSTS} hosts were given."
        )
    write_mode = _prompt_choice(console, reader, "Write mode", WRITE_MODES, preview=preview)
    if write_mode is None:
        console.print("Cancelled. No files written.")
        return 130
    if write_mode == WRITE_MODES[1] and ssh_online_writer is not None:
        return ssh_online_writer(
            {
                "name": name,
                "hosts": hosts,
                "known_hosts": known_hosts,
                "model": model,
                "backend": backend,
                "transport": transport,
                "router_pair": router_pair,
                "ttft_s": ttft_s,
                "tpot_s": tpot_s,
            }
        )
    out, sec = _write_ssh_draft(
        base,
        name=name,
        hosts=hosts,
        known_hosts=known_hosts,
        model=model,
        backend=backend,
        transport=transport,
        router_pair=router_pair,
        ttft_s=ttft_s,
        tpot_s=tpot_s,
    )
    console.print(f"Wrote {out} and {sec} (mode 0600)")
    console.print("Next: narwhal doctor --target ssh")
    console.print("Next: narwhal deploy plan")
    return 0
