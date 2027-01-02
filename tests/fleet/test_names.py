"""Tests for saved fleet names."""

from __future__ import annotations

import argparse
import json
import shutil
import stat
from pathlib import Path

import pytest

from narwhal import command
from narwhal.fleet import names
from narwhal.fleet.names import SavedFleet

LOCAL = SavedFleet("local", run="/runs/dev")
CLUSTER = SavedFleet("kubernetes", namespace="narwhal-east")
NEEDED = {
    "drain": ["n1"],
    "readmit": ["n1"],
    "join": ["n1"],
    "remove": ["n1"],
    "restart": ["n1"],
    "cordon": ["n1"],
    "restore": ["n1"],
}


def deployed(home, name="prod-run"):
    """Write a minimal SSH fleet manifest and return its `SavedFleet` entry."""
    home.mkdir(exist_ok=True)
    fleet = home / "narwhal-fleet.yaml"
    fleet.write_text(
        json.dumps(
            {
                "kind": "NarwhalFleet",
                "spec": {
                    "ssh": {
                        "knownHosts": "ssh.known_hosts",
                        "secretsFile": "secrets.yaml",
                        "hosts": [],
                        "monitoring": {"fleetName": name},
                    }
                },
            }
        )
    )
    (home / "ssh.known_hosts").write_text(f"{name}\n")
    (home / "secrets.yaml").write_text("{}")
    return SavedFleet("ssh", fleet=str(fleet), directory=str(home))


@pytest.fixture(autouse=True)
def saved(tmp_path, monkeypatch):
    """Populate `fleets.json` in a temporary config directory with `studio`, `prod`, and `east`."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("NARWHAL_ROUTER_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "prod-home"
    (home / ".narwhal/runs/prod-run").mkdir(parents=True)
    names.save({"studio": LOCAL, "prod": deployed(home), "east": CLUSTER})


@pytest.fixture
def parser():
    """Root `narwhal` CLI argument parser."""
    return command.build_parser()


def leaves(parser, path=()):
    """Yield `(subcommand_path, option_strings)` for every leaf parser under `parser`."""
    groups = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if not groups:
        yield path, frozenset(o for a in parser._actions for o in a.option_strings)
    for group in groups:
        for name, child in group.choices.items():
            yield from leaves(child, (*path, name))


FLEET_COMMANDS = [
    (path, options)
    for path, options in leaves(command.build_parser())
    if "--fleet" in options and path != ("deploy", "init")
]


@pytest.mark.parametrize(
    ("path", "options"), FLEET_COMMANDS, ids=[" ".join(path) for path, _ in FLEET_COMMANDS]
)
@pytest.mark.parametrize("name", ["studio", "prod", "east"])
def test_every_command_that_takes_a_fleet_accepts_a_name_or_says_why_not(
    path, options, name, parser, monkeypatch
):
    from narwhal.dev import lifecycle

    monkeypatch.setattr(lifecycle, "read_state", lambda root: {"run": "/runs/dev/run-1"})
    monkeypatch.setattr(lifecycle, "instance", lambda root: {"router_url": "http://127.0.0.1:1"})
    original = [*path, *NEEDED.get(path[-1], []), "--fleet", name]
    given = list(original)
    observe_project = path in (("observe", "status"), ("observe", "down"))
    if (
        name != "studio"
        and "--target" not in options
        and path[0] not in ("config", "trial", "journal")
        and not observe_project
    ):
        with pytest.raises(ValueError, match=f"{path[-1]} cannot use the saved fleet {name}"):
            names.expand(given, parser)
        return
    if name == "east" and not {"--target", "--namespace"} <= options and not observe_project:
        with pytest.raises(ValueError, match="cannot use the saved fleet east"):
            names.expand(given, parser)
        return
    argv = names.expand(given, parser)

    flags = [value for value in argv if value.startswith("--")]
    assert argv != original
    assert names._given(argv) != names._given(original)
    assert set(flags) <= options
    assert flags


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (
            ["fleet", "status", "--fleet", "studio"],
            ["fleet", "status", "--target", "local", "--run", "/runs/dev"],
        ),
        (
            ["deploy", "down", "--fleet=prod", "--yes"],
            [
                *["deploy", "down", "--target", "ssh", "--fleet", "HOME/narwhal-fleet.yaml"],
                *["--run", "HOME/.narwhal/runs/prod-run", "--yes"],
            ],
        ),
        (
            ["fleet", "drain", "n1", "--fleet", "east"],
            ["fleet", "drain", "n1", "--target", "kubernetes", "--namespace", "narwhal-east"],
        ),
        (["dev", "watch", "--fleet", "studio"], ["dev", "watch", "--run", "/runs/dev"]),
        (["journal", "tail", "--fleet", "studio"], ["journal", "tail", "--run", "/runs/dev"]),
        (
            ["journal", "summary", "--fleet", "prod"],
            ["journal", "summary", "--run", "HOME/.narwhal/runs/prod-run"],
        ),
        (
            ["observe", "status", "--fleet", "studio"],
            ["observe", "status", "--fleet-name", "studio"],
        ),
        (
            ["observe", "down", "--fleet", "prod"],
            ["observe", "down", "--fleet-name", "prod-run"],
        ),
        (
            ["observe", "status", "--fleet", "east"],
            ["observe", "status", "--fleet-name", "narwhal-east"],
        ),
        (
            ["config", "validate", "--fleet", "studio"],
            ["config", "validate", "--fleet", "/runs/dev/fleet.yaml"],
        ),
        (
            ["config", "validate", "--fleet", "prod"],
            ["config", "validate", "--fleet", "HOME/narwhal-fleet.yaml"],
        ),
    ],
)
def test_expand_gives_the_options_of_the_command(argv, expected, parser, tmp_path):
    home = str(tmp_path / "prod-home")

    assert names.expand(argv, parser) == [value.replace("HOME", home) for value in expected]


def test_a_file_wins_over_a_name(tmp_path, parser):
    (tmp_path / "prod").write_text("")
    argv = ["fleet", "status", "--fleet", "prod"]

    assert names.expand(argv, parser) == argv


@pytest.mark.parametrize(
    "argv",
    [
        ["fleet", "status", "--fleet", "narwhal-fleet.yaml"],
        ["fleet", "status", "--fleet", "./prod"],
        ["fleet", "status"],
        ["deploy", "init", "--fleet", "prod"],
        ["dev", "ask", "--", "--fleet", "prod"],
        ["fleet", "status", "--fleet"],
    ],
)
def test_expand_leaves_other_arguments_alone(argv, parser):
    assert names.expand(argv, parser) == argv


def test_an_unknown_name_lists_the_saved_ones(parser):
    with pytest.raises(ValueError, match="no fleet is named staging; saved fleets: east, prod, st"):
        names.expand(["fleet", "status", "--fleet", "staging"], parser)


def test_an_unknown_name_when_no_fleets_are_saved_explains_itself(parser):
    names.path().unlink()

    for argv in (
        ["fleet", "status", "--fleet", "staging"],
        ["dev", "watch", "--fleet", "staging"],
        ["journal", "summary", "--fleet", "staging"],
        ["observe", "status", "--fleet", "staging"],
    ):
        with pytest.raises(ValueError, match="no fleet is named staging; no fleets are saved"):
            names.expand(argv, parser)


@pytest.mark.parametrize("extra", [["--run", "x"], ["--target=ssh"], ["--fleet", "east"]])
def test_a_name_refuses_the_options_that_it_sets(extra, parser):
    with pytest.raises(ValueError, match="give one of them"):
        names.expand(["fleet", "status", "--fleet", "prod", *extra], parser)


def test_a_fleet_on_another_machine_points_to_the_app(parser):
    names.save({"lab": SavedFleet("local", run="runs/dev", host="user@lab")})

    with pytest.raises(ValueError, match="lab is on another machine; open it with narwhal"):
        names.expand(["fleet", "drain", "n1", "--fleet", "lab"], parser)
    for verb in ("status", "watch", "explain", "ask"):
        assert names.expand(["fleet", verb, "--fleet", "lab"], parser) == [
            "fleet",
            verb,
            "--target",
            "local",
            "--run",
            "user@lab:runs/dev",
        ]


def test_the_list_is_private_and_holds_locations_only():
    shown = names.path()

    assert stat.S_IMODE(shown.stat().st_mode) == 0o600
    assert set(json.loads(shown.read_text())["fleets"]["prod"]) == {"target", "fleet", "directory"}


@pytest.mark.parametrize("text", ["{", "[]", '{"schema": "other", "schema_version": 1}'])
def test_a_damaged_list_is_reported_with_its_path(text, capsys):
    names.path().write_text(text)

    assert command.main(["fleet", "status", "--fleet", "prod"]) == 2
    assert str(names.path()) in capsys.readouterr().err


def test_add_list_and_forget(tmp_path, capsys):
    root = tmp_path / "runs" / "lab"
    root.mkdir(parents=True)
    (root / "instance.json").write_text("{}")

    assert command.main(["fleets", "add", "lab", str(root)]) == 0
    assert command.main(["fleets", "add", "far", "user@host:runs/dev"]) == 0
    assert command.main(["fleets", "forget", "prod"]) == 0
    capsys.readouterr()
    assert command.main(["fleets", "list", "--format", "json"]) == 0

    shown = json.loads(capsys.readouterr().out)["data"]["fleets"]
    assert [(one["name"], one["target"], one["location"]) for one in shown] == [
        ("east", "kubernetes", "namespace narwhal-east"),
        ("far", "local", "user@host:runs/dev"),
        ("lab", "local", str(root)),
        ("studio", "local", "/runs/dev"),
    ]


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["add", "prod", "--namespace", "x"], "prod already names "),
        (["add", "Bad Name", "--namespace", "x"], "is not a fleet name"),
        (["add", "new", "missing.yaml"], "no fleet file or run directory"),
        (["add", "new"], "give a run directory"),
        (["forget", "nobody"], "no fleet is named nobody"),
    ],
)
def test_mistakes_change_nothing(argv, message, capsys):
    before = names.path().read_text()

    assert command.main(["fleets", *argv]) == 2
    assert message in capsys.readouterr().err
    assert names.path().read_text() == before


def test_add_reads_the_target_from_a_fleet_file(tmp_path):
    for name, spec in (("a", "ssh: {}"), ("b", "engines: {}"), ("c", "local: {}")):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "fleet.yaml").write_text(
            f"apiVersion: narwhal-inference.com/v1alpha1\nkind: NarwhalFleet\nspec:\n  {spec}\n"
        )
        assert command.main(["fleets", "add", name, str(folder / "fleet.yaml")]) == 0

    fleets = names.load()
    assert [fleets[name].target for name in "abc"] == ["ssh", "kubernetes", "local"]
    assert fleets["c"].run == str(tmp_path / "c")


def test_observe_gets_the_address_and_token_of_a_local_fleet(monkeypatch, parser):
    from narwhal.dev import launch, lifecycle

    monkeypatch.setattr(lifecycle, "instance", lambda root: {"router_url": "http://127.0.0.1:1"})
    monkeypatch.setattr(launch, "router_token", lambda root: "ab" * 32)
    argv = ["observe", "up", "--fleet", "studio"]

    assert names.environment(argv) == {"NARWHAL_ROUTER_TOKEN": "ab" * 32}
    assert names.expand(argv, parser) == [
        "observe",
        "up",
        "--router-url",
        "http://127.0.0.1:1",
        "--fleet-name",
        "studio",
    ]
    assert names.expand(
        ["observe", "up", "--fleet", "studio", "--fleet-name", "custom"], parser
    ) == [
        "observe",
        "up",
        "--router-url",
        "http://127.0.0.1:1",
        "--fleet-name",
        "custom",
    ]
    assert names.expand(["observe", "targets", "--fleet", "studio"], parser) == [
        "observe",
        "targets",
        "--router-url",
        "http://127.0.0.1:1",
    ]
    assert names.environment(["fleet", "status", "--fleet", "studio"]) == {}


@pytest.fixture
def started(monkeypatch):
    """Capture parsed CLI arguments and working directory when `fleet` or `deploy` runs."""
    from narwhal.deployment import cli as deploy_cli
    from narwhal.fleet import cli as fleet_cli

    seen = {}

    def run(args):
        store = Path(json.loads(args.fleet.read_text())["spec"]["ssh"]["knownHosts"])
        seen.update(vars(args), cwd=Path.cwd(), known_hosts=store.read_text().strip())
        return 0

    monkeypatch.setattr(fleet_cli, "run", run)
    monkeypatch.setattr(deploy_cli, "run", run)
    return seen


def test_a_name_never_reads_the_files_of_the_fleet_in_this_directory(
    tmp_path, monkeypatch, started
):
    other = tmp_path / "other-home"
    deployed(other, "other-run")
    monkeypatch.chdir(other)

    assert command.main(["fleet", "status", "--fleet", "prod"]) == 0
    assert started["known_hosts"] == "prod-run"
    assert started["cwd"] == tmp_path / "prod-home"


def test_typed_paths_keep_their_directory_and_defaults_follow_the_fleet(
    tmp_path, monkeypatch, started
):
    here = tmp_path / "here"
    here.mkdir()
    monkeypatch.chdir(here)

    assert command.main(["fleet", "join", "--entry", "entry.json", "--fleet", "prod"]) == 0
    assert started["entry"] == here / "entry.json"

    monkeypatch.chdir(here)
    assert command.main(["deploy", "tunnel", "--fleet", "prod"]) == 0
    assert started["config"] == Path("config")


def test_add_finds_the_directory_that_holds_the_files(tmp_path, monkeypatch, capsys):
    home = tmp_path / "prod-home"
    (tmp_path / "files").mkdir()
    moved = tmp_path / "files" / "fleet.yaml"
    moved.write_text((home / "narwhal-fleet.yaml").read_text())

    assert command.main(["fleets", "add", "moved", str(moved)]) == 2
    assert "needs ssh.known_hosts and secrets.yaml, which" in capsys.readouterr().err
    monkeypatch.chdir(home)
    assert command.main(["fleets", "add", "moved", str(moved)]) == 0
    assert names.load()["moved"].directory == str(home)


def test_add_prefers_the_files_beside_the_fleet_file(tmp_path, monkeypatch):
    other = tmp_path / "other-home"
    deployed(other, "other-run")
    monkeypatch.chdir(other)

    beside = str(tmp_path / "prod-home" / "narwhal-fleet.yaml")
    assert command.main(["fleets", "add", "again", beside]) == 0
    assert names.load()["again"].directory == str(tmp_path / "prod-home")


def test_a_deleted_directory_is_named(tmp_path, capsys):
    shutil.rmtree(tmp_path / "prod-home")

    assert command.main(["fleet", "status", "--fleet", "prod"]) == 2
    assert "prod deploys from" in capsys.readouterr().err
