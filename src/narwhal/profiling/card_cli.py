"""`narwhal card` subcommands for exporting, verifying, and listing profile cards."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from rich import box
from rich.table import Table

from .. import command_results as results
from ..cli_support import failure
from ..terminal.console import render_console
from .card import ProfileCard, export_profile_card, load_fleet_for_card, verify_profile_card


def add_commands(commands: Any) -> None:
    """Register `narwhal card` and its subcommands on the root parser."""
    card = commands.add_parser(
        "card",
        help="Export, verify, and list portable profile cards",
        description="Export redacted profile cards, verify samples on CPU, and list bundled cards.",
    )
    verbs = card.add_subparsers(dest="card_action", required=True)

    export = verbs.add_parser(
        "export",
        help="Export one measured profile and its samples as a profile card",
        description="Write a redacted, verified profile card from a fleet profile store.",
    )
    results.add_format(export)
    export.add_argument("--fleet", required=True, help="path to the fleet JSON file")
    export.add_argument(
        "--out", type=Path, required=True, help="output path for the .card.json file"
    )
    export.add_argument("--only", help="engine ID to export")
    export.add_argument("--model", help="public model identifier")
    export.add_argument("--gpu-model", help="GPU model name")
    export.add_argument("--gpu-memory-gib", type=float, help="per-GPU memory in GiB")
    export.add_argument("--driver-version", help="GPU driver version")
    export.add_argument("--kv-bytes-per-token", type=int, help="KV cache bytes per token")

    verify = verbs.add_parser(
        "verify",
        help="Verify a profile card from its raw samples on CPU",
        description="Refit curve samples and verify GPU roofline bounds on CPU without a fleet.",
    )
    results.add_format(verify)
    verify.add_argument("--card", type=Path, required=True, help="path to the .card.json file")

    listing = verbs.add_parser(
        "list",
        help="List bundled profile cards shipped with Narwhal",
        description="List bundled profile cards with hardware, backend, model, and token limits.",
    )
    results.add_format(listing)


def _card_summary(card: ProfileCard) -> dict[str, object]:
    env = card.environment
    return {
        "gpu_model": env.gpu_model,
        "backend": env.backend,
        "connector": env.connector,
        "model": env.model,
        "tp_size": env.tp_size,
    }


def _export(args: argparse.Namespace) -> int:
    results.add_artifact("profile_card", args.out)
    overrides: dict[str, Any] = {
        key: value
        for key, value in (
            ("model", args.model),
            ("gpu_model", args.gpu_model),
            ("gpu_memory_gib", args.gpu_memory_gib),
            ("driver_version", args.driver_version),
            ("kv_bytes_per_token", args.kv_bytes_per_token),
        )
        if value is not None
    }
    try:
        cfg = load_fleet_for_card(args.fleet)
        if args.out.resolve() == Path(args.fleet).resolve() or (
            args.out.exists() and args.out.samefile(args.fleet)
        ):
            raise ValueError("profile card must not replace the fleet config")
        exported = export_profile_card(
            cfg.profiles_path,
            args.out,
            fleet=Path(args.fleet),
            cfg=cfg,
            engine_id=args.only,
            **overrides,
        )
    except (OSError, ValueError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal", f"card export {args.out}", exc, 2)
    results.set_data(_card_summary(exported))
    if not results.json_mode():
        print(f"exported profile card to {args.out}")
    return 0


def _verify(args: argparse.Namespace) -> int:
    results.add_artifact("profile_card", args.card)
    try:
        verified = verify_profile_card(args.card)
    except (OSError, ValueError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal", f"card verify {args.card}", exc, 2)
    results.set_data(_card_summary(verified))
    if not results.json_mode():
        print(f"verified profile card {args.card}")
    return 0


def _list() -> int:
    from ..simulation.cards import list_bundled_cards

    cards = list_bundled_cards()
    rows = [card.to_dict() for card in cards]
    results.set_data({"cards": rows})
    if results.json_mode():
        return 0
    console = render_console()
    table = Table(box=box.SIMPLE_HEAD, pad_edge=False)
    table.add_column("Slug", no_wrap=True)
    table.add_column("GPU", no_wrap=True)
    table.add_column("TP", no_wrap=True, justify="right")
    table.add_column("Backend", no_wrap=True)
    table.add_column("Model", overflow="fold")
    table.add_column("Max tokens", no_wrap=True, justify="right")
    for row in rows:
        table.add_row(
            str(row["slug"]),
            str(row["gpu_model"]),
            str(row["tp_size"]),
            str(row["backend"]),
            str(row["model"]),
            str(row["prefill_max_tokens"]),
        )
    console.print(table)
    return 0


def run(args: argparse.Namespace) -> int:
    """Run `narwhal card` and return the exit status."""
    action = args.card_action
    results.set_operation(f"card {action}")
    if action == "export":
        return _export(args)
    if action == "verify":
        return _verify(args)
    return _list()
