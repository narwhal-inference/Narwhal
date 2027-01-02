"""Saved fleet names and CLI `--fleet` argument expansion."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..files import replace_private
from ..runtime.control_token import ROUTER_TOKEN_ENV

SCHEMA = "narwhal.fleets"
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
SET_BY_NAME = ("--target", "--run", "--namespace", "--router", "--instance")
NAME_ONLY = ("dev", "journal", "observe")
REMOTE_FLEET_COMMANDS = (
    ("fleet", "status"),
    ("fleet", "watch"),
    ("fleet", "explain"),
    ("fleet", "ask"),
)
ALWAYS_PATH_ARGS = frozenset(
    {
        "builds_into",
        "calibration_out",
        "evidence",
        "evidence_out",
        "journal",
        "known_hosts",
        "limits",
        "out",
        "samples",
        "stores",
    }
)
EXISTING_PATH_ARGS = frozenset({"base", "model"})


@dataclass(frozen=True)
class SavedFleet:
    """Saved target and location for a named fleet."""

    target: str
    run: str = ""
    fleet: str = ""
    namespace: str = ""
    host: str = ""
    directory: str = ""

    @property
    def location(self) -> str:
        """Display string for the fleet run directory, manifest path, or namespace."""
        if self.host:
            return f"{self.host}:{self.run}"
        return self.run if self.target == "local" else self.fleet or f"namespace {self.namespace}"


def path() -> Path:
    """Path to `fleets.json` under `XDG_CONFIG_HOME` or `~/.config`."""
    base = os.environ.get("XDG_CONFIG_HOME", "").strip()
    return (Path(base) if base else Path.home() / ".config") / "narwhal" / "fleets.json"


def load() -> dict[str, SavedFleet]:
    """Load saved fleets keyed by name from `fleets.json`."""
    source = path()
    try:
        text = source.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    fields = {field.name for field in dataclasses.fields(SavedFleet)}
    try:
        document = json.loads(text)
        if document["schema"] != SCHEMA or document["schema_version"] != 1:
            raise ValueError("unknown schema")
        return {
            name: SavedFleet(**{key: str(one[key]) for key in fields & one.keys()})
            for name, one in document["fleets"].items()
        }
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"cannot read the saved fleets in {source}: {error}") from None


def save(fleets: Mapping[str, SavedFleet]) -> None:
    """Write `fleets` to `fleets.json` with owner-only permissions."""
    target = path()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    document = {
        "schema": SCHEMA,
        "schema_version": 1,
        "fleets": {
            name: {k: v for k, v in dataclasses.asdict(one).items() if v}
            for name, one in sorted(fleets.items())
        },
    }
    replace_private(target, json.dumps(document, indent=2) + "\n")


def _leaf(
    parser: argparse.ArgumentParser, argv: Sequence[str]
) -> tuple[tuple[str, ...], argparse.ArgumentParser]:
    found: list[str] = []
    for value in argv:
        groups = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
        if not groups:
            break
        if value in groups[0].choices:
            parser = groups[0].choices[value]
            found.append(value)
    return tuple(found), parser


def _given(argv: Sequence[str]) -> tuple[int, int, str] | None:
    for at, value in enumerate(argv):
        if value == "--":
            return None
        if value == "--fleet" and at + 1 < len(argv):
            return at, at + 2, argv[at + 1]
        if value.startswith("--fleet="):
            return at, at + 1, value.partition("=")[2]
    return None


def _has_flag(argv: Sequence[str], flag: str) -> bool:
    return any(value == flag or value.startswith(f"{flag}=") for value in argv)


def _top_command(argv: Sequence[str]) -> str:
    skip = False
    for value in argv:
        if skip:
            skip = False
            continue
        if value in ("--format", "--color", "--theme"):
            skip = True
            continue
        if value.startswith(("--format=", "--color=", "--theme=")):
            continue
        if not value.startswith("-"):
            return value
    return ""


def _ssh_env(saved: SavedFleet) -> Mapping[str, str]:
    from ..deployment.spec import fleet_spec

    path = Path(saved.fleet)
    base = Path(saved.directory) if saved.directory else path.parent
    return fleet_spec.load(path, target="ssh", environ=os.environ, base=base).env


def _fleet_name(name: str, saved: SavedFleet) -> str:
    if saved.fleet:
        from ..deployment.spec import fleet_spec

        try:
            document = fleet_spec.read_document(Path(saved.fleet))
        except Exception:
            document = {}
        if saved.target == "kubernetes":
            metadata = document.get("metadata") or {}
            found = metadata.get("namespace") or metadata.get("name")
        else:
            spec = document.get("spec") or {}
            found = ((spec.get("ssh") or {}).get("monitoring") or {}).get("fleetName")
        if isinstance(found, str) and found.strip():
            return found.strip()
    if saved.namespace:
        return saved.namespace
    return name


def _local(
    name: str,
    saved: SavedFleet,
    command: tuple[str, ...],
    takes: set[str],
    rest: Sequence[str],
) -> list[str]:
    root = Path(saved.run)
    if command == ("diagnostics", "collect"):
        from ..dev import lifecycle

        manifest = root / "fleet.yaml"
        return [
            "--router",
            str(lifecycle.instance(root)["router_url"]),
            "--instance",
            saved.run,
            *(["--fleet", str(manifest)] if manifest.is_file() else []),
        ]
    if command[0] == "config":
        return ["--fleet", str(root / "fleet.yaml")]
    if command[0] == "observe":
        if "--router-url" in takes:
            from ..dev import lifecycle

            expanded = ["--router-url", str(lifecycle.instance(root)["router_url"])]
            if "--fleet-name" in takes and not _has_flag(rest, "--fleet-name"):
                expanded += ["--fleet-name", name]
            return expanded
        if "--fleet-name" in takes:
            if _has_flag(rest, "--fleet-name"):
                raise ValueError(f"--fleet {name} already sets --fleet-name; give one of them")
            return ["--fleet-name", name]
        raise _refusal(name, command)
    if "--instance" in takes:
        return ["--instance", saved.run]
    if "--run" in takes:
        return [*(["--target", "local"] if "--target" in takes else []), "--run", saved.run]
    if "--fleet" in takes:
        from ..dev import lifecycle

        return ["--fleet", str(Path(lifecycle.read_state(root)["run"]) / "fleet.json")]
    raise _refusal(name, command)


def _deployed(
    name: str,
    saved: SavedFleet,
    command: tuple[str, ...],
    takes: set[str],
    rest: Sequence[str],
) -> list[str]:
    if command == ("diagnostics", "collect"):
        if saved.target == "kubernetes":
            if not _has_flag(rest, "--router"):
                raise ValueError(
                    f"narwhal diagnostics collect --fleet {name} requires --router URL "
                    "for a Kubernetes fleet"
                )
            return ["--fleet", saved.fleet] if saved.fleet else []
        loaded = _ssh_env(saved)
        expanded = (
            []
            if _has_flag(rest, "--router")
            else ["--router", loaded["NARWHAL_ROUTER_URL"].rstrip("/")]
        )
        expanded += ["--fleet", saved.fleet]
        if run := _run_of(saved):
            expanded += ["--run", run]
        return expanded
    if command[0] == "journal":
        if run := _run_of(saved):
            return ["--run", run]
        raise _refusal(name, command)
    if command[0] == "observe":
        if "--fleet-name" in takes and "--router-url" not in takes:
            if _has_flag(rest, "--fleet-name"):
                raise ValueError(f"--fleet {name} already sets --fleet-name; give one of them")
            return ["--fleet-name", _fleet_name(name, saved)]
        raise _refusal(name, command)
    if "--target" not in takes and command[0] not in ("config", "trial"):
        raise _refusal(name, command)
    given = ["--target", saved.target] if "--target" in takes else []
    if saved.fleet and "--fleet" in takes:
        given += ["--fleet", saved.fleet]
    elif saved.namespace and "--namespace" in takes:
        given += ["--namespace", saved.namespace]
    else:
        raise _refusal(name, command)
    run = _run_of(saved)
    if run and "--run" in takes:
        given += ["--run", run]
    return given


def _refusal(name: str, command: tuple[str, ...]) -> ValueError:
    return ValueError(f"narwhal {' '.join(command)} cannot use the saved fleet {name}")


def expand(argv: list[str], parser: argparse.ArgumentParser) -> list[str]:
    """Expand `--fleet NAME` in `argv` to the target options of the subcommand."""
    given = _given(argv)
    if given is None:
        return argv
    start, end, name = given
    rest = [*argv[:start], *argv[end:]]
    command, leaf = _leaf(parser, rest)
    name_only = bool(command) and command[0] in NAME_ONLY
    if name_only:
        if not NAME.fullmatch(name):
            raise ValueError(
                f"{name!r} is not a fleet name; use lowercase letters, digits, and hyphens"
            )
    elif not NAME.fullmatch(name) or Path(name).exists() or command in (("deploy", "init"), ()):
        return argv
    fleets = load()
    extra = [flag for flag in SET_BY_NAME if any(v.split("=")[0] == flag for v in rest)]
    if name not in fleets:
        if not fleets:
            if not name_only and extra:
                return argv
            raise ValueError(f"no fleet is named {name}; no fleets are saved")
        raise ValueError(f"no fleet is named {name}; saved fleets: {', '.join(sorted(fleets))}")
    saved = fleets[name]
    allowed = (
        {"--router"}
        if command == ("diagnostics", "collect") and saved.target != "local" and not saved.host
        else set()
    )
    clashes = [flag for flag in extra if flag not in allowed]
    if clashes or _given(rest):
        clash = " and ".join(clashes) or "--fleet"
        raise ValueError(f"--fleet {name} already sets {clash}; give one of them")
    if saved.host:
        if command not in REMOTE_FLEET_COMMANDS:
            raise ValueError(
                f"{name} is on another machine; open it with narwhal, or run the command there"
            )
        return [*argv[:start], "--target", "local", "--run", saved.location, *argv[end:]]
    takes = {option for action in leaf._actions for option in action.option_strings}
    use = _local if saved.target == "local" else _deployed
    return [*argv[:start], *use(name, saved, command, takes, rest), *argv[end:]]


def folder(argv: Sequence[str], parser: argparse.ArgumentParser) -> Path | None:
    """Deployment working directory recorded for the saved fleet in `argv`, or None."""
    given = _given(argv)
    if given is None or not NAME.fullmatch(given[2]) or Path(given[2]).exists():
        return None
    start, end, name = given
    rest = [*argv[:start], *argv[end:]]
    command, _ = _leaf(parser, rest)
    if not command or command == ("deploy", "init") or command[0] == "config":
        return None
    saved = load().get(name)
    if saved is None or not saved.directory:
        return None
    directory = Path(saved.directory)
    if not directory.is_dir():
        raise FileNotFoundError(f"{name} deploys from {directory}, which does not exist")
    return directory


def _absolute(name: str, value: Any, command: str, target: str) -> Any:
    if isinstance(value, Path):
        return value.absolute()
    if type(value) in (list, tuple):
        return type(value)(_absolute(name, one, command, target) for one in value)
    if isinstance(value, str) and value:
        as_path = Path(value).expanduser()
        if (
            name in ALWAYS_PATH_ARGS
            or (name == "reuse_from" and target != "kubernetes")
            or (
                name in EXISTING_PATH_ARGS
                and (as_path.exists() or (name == "base" and command == "check"))
            )
        ):
            return str(as_path.absolute())
    return value


def enter(
    args: argparse.Namespace, directory: Path, parser: argparse.ArgumentParser, argv: Sequence[str]
) -> None:
    """Resolve user-supplied paths against `cwd` and change into `directory`."""
    defaults = {id(action.default) for action in _leaf(parser, argv)[1]._actions}
    top = str(getattr(args, "command", ""))
    target = str(getattr(args, "target", ""))
    for name, value in vars(args).items():
        if id(value) not in defaults:
            setattr(args, name, _absolute(name, value, top, target))
    os.chdir(directory)


def environment(argv: Sequence[str]) -> dict[str, str]:
    """Environment overrides supplying `NARWHAL_ROUTER_TOKEN` for `observe` and `diagnostics`."""
    given = _given(argv)
    if (
        given is None
        or not NAME.fullmatch(given[2])
        or Path(given[2]).exists()
        or os.environ.get(ROUTER_TOKEN_ENV)
    ):
        return {}
    start, end, name = given
    top = _top_command([*argv[:start], *argv[end:]])
    if top not in ("observe", "diagnostics"):
        return {}
    saved = load().get(name)
    if saved is None or saved.host:
        return {}
    if saved.target == "local":
        from ..dev import launch

        return {ROUTER_TOKEN_ENV: launch.router_token(Path(saved.run))}
    if top == "diagnostics" and saved.target == "ssh" and saved.fleet:
        token = _ssh_env(saved).get(ROUTER_TOKEN_ENV, "")
        return {ROUTER_TOKEN_ENV: token} if token else {}
    return {}


def locate(location: str | None, namespace: str | None) -> SavedFleet:
    """Saved fleet entry resolved from a run directory, fleet file, `HOST:DIR`, or namespace."""
    from ..deployment import target_infer

    if namespace is not None:
        if location is not None:
            raise ValueError("give a location or --namespace, not both")
        return SavedFleet("kubernetes", namespace=namespace)
    if location is None:
        raise ValueError("give a run directory, a fleet file, HOST:DIR, or --namespace NAME")
    found = Path(location).expanduser()
    if not found.exists() and (remote := re.fullmatch(r"([^\s:/]+):(.+)", location)):
        if remote[2].startswith("//"):
            raise ValueError(
                "pass a local directory, fleet file, HOST:DIR, or --namespace, not a URL"
            )
        from . import remote as remote_mod

        if not remote_mod.DESTINATION.fullmatch(remote[1]):
            raise ValueError(f"{remote[1]!r} is not a valid SSH destination")
        return SavedFleet("local", run=remote[2], host=remote[1])
    if found.is_dir():
        if target_infer.target_of_run(found) != "local":
            raise ValueError(f"{location} is not the run directory of a local fleet")
        return SavedFleet("local", run=str(found.resolve()))
    if not found.is_file():
        raise FileNotFoundError(f"no fleet file or run directory at {location}")
    target = target_infer.target_of_manifest(found)
    if target == "local":
        return SavedFleet("local", run=str(found.resolve().parent))
    return SavedFleet(target, fleet=str(found.resolve()), directory=str(_home(found, target)))


def add(name: str, location: str | None, namespace: str | None = None) -> SavedFleet:
    """Validate and save `name` for `location` or `namespace`, and return the entry."""
    if not NAME.fullmatch(name):
        raise ValueError(
            f"{name!r} is not a fleet name; use lowercase letters, digits, and hyphens"
        )
    fleets = load()
    if name in fleets:
        raise ValueError(f"{name} already names {fleets[name].location}; forget it first")
    saved = locate(location, namespace)
    save({**fleets, name: saved})
    return saved


def _home(fleet: Path, target: str) -> Path:
    from ..deployment.spec import fleet_spec

    beside = fleet.resolve().parent
    if target != "ssh":
        return beside
    ssh = (fleet_spec.read_document(fleet).get("spec") or {}).get("ssh") or {}
    needed = [str(ssh[key]) for key in ("knownHosts", "secretsFile") if ssh.get(key)]
    for directory in (beside, Path.cwd()):
        if all((directory / name).is_file() for name in needed):
            return directory
    lost = " and ".join(name for name in needed if not (beside / name).is_file())
    raise FileNotFoundError(
        f"{fleet} needs {lost}, which is not beside it; run this in the directory that you "
        "deploy the fleet from"
    )


def _run_of(saved: SavedFleet) -> str:
    from ..deployment.pipeline import command_rows

    if not saved.fleet:
        return ""
    asked = argparse.Namespace(fleet=Path(saved.fleet), run=None, target=saved.target)
    run: Any = command_rows.default_run(asked)
    found = Path(saved.directory) / run
    return str(found) if found.is_dir() else ""
