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
    """Write a minimal valid SSH fleet manifest and return its `SavedFleet` entry."""
    import hashlib

    import narwhal
    from narwhal.deployment.spec import release_manifest

    def digest(seed: str) -> str:
        return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()

    def image(label: str) -> release_manifest.Image:
        pinned = digest(label)
        platform = release_manifest.Platform(digest(label + "-m"), digest(label + "-i"))
        return release_manifest.Image(
            f"example.org/{label}@{pinned}", pinned, {"linux/amd64": platform}
        )

    release = release_manifest.Manifest(
        narwhal.__version__,
        {label: image(label) for label in release_manifest.IMAGES},
        {
            "narwhal": release_manifest.Chart(
                f"oci://example.org/charts/narwhal:{narwhal.__version__}", digest("chart")
            )
        },
        {"vllm": image("vllm"), "sglang": image("sglang")},
    )
    home.mkdir(exist_ok=True)
    fleet = home / "narwhal-fleet.yaml"
    fleet.write_text(
        json.dumps(
            {
                "apiVersion": "narwhal-inference.com/v1alpha1",
                "kind": "NarwhalFleet",
                "metadata": {"name": "fleet"},
                "spec": {
                    "release": {
                        "version": release.version,
                        "manifestSha256": release_manifest.sha256(release.encode()),
                    },
                    "engines": {
                        "image": digest("engine"),
                        "model": {"name": "tiny-model", "treeSha256": "a" * 64},
                    },
                    "ssh": {
                        "knownHosts": "ssh.known_hosts",
                        "secretsFile": "secrets.yaml",
                        "hosts": [
                            {"name": "node-1", "destination": "deploy@10.0.0.1"},
                            {"name": "node-2", "destination": "deploy@10.0.0.2"},
                        ],
                        "router": {"url": "http://10.0.0.1:8000"},
                        "modelDir": "/models/tiny-model",
                        "runDir": "/srv/runs",
                        "monitoring": {"fleetName": name},
                    },
                },
            }
        )
    )
    (home / "ssh.known_hosts").write_text(f"{name}\n")
    secrets = home / "secrets.yaml"
    secrets.write_text(json.dumps({"routerToken": "cd" * 32}))
    secrets.chmod(0o600)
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
    if path == ("diagnostics", "collect") and name == "east":
        with pytest.raises(
            ValueError,
            match="narwhal diagnostics collect --fleet east requires --router URL for a Kubernetes",
        ):
            names.expand(given, parser)
        return
    if (
        name != "studio"
        and "--target" not in options
        and path[0] not in ("config", "trial", "journal")
        and path != ("diagnostics", "collect")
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
        (["add", "web", "http://127.0.0.1:18000"], "not a URL"),
        (["add", "web", "https://router.example.com:8443"], "not a URL"),
        (["add", "bad", "bad$host:/runs/dev"], "not a valid SSH destination"),
        (["add", "--", "bad", "-oProxyCommand=id:/runs/dev"], "not a valid SSH destination"),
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
        doc = json.loads(args.fleet.read_text()) if getattr(args, "fleet", None) else {}
        ssh = (doc.get("spec") or {}).get("ssh") or {}
        known = Path(ssh["knownHosts"]).read_text().strip() if ssh.get("knownHosts") else ""
        seen.clear()
        seen.update(vars(args), cwd=Path.cwd(), known_hosts=known)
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


def test_diagnostics_collect_supports_local_ssh_and_kubernetes_fleets(
    tmp_path, monkeypatch, parser
):
    import os

    from narwhal.dev import launch, lifecycle
    from narwhal.diagnostics import bundle

    local_dir = tmp_path / "local-run"
    local_dir.mkdir()
    (local_dir / "fleet.yaml").write_text("kind: NarwhalFleet\n")
    k8s_dir = tmp_path / "k8s-home"
    k8s_dir.mkdir()
    k8s_fleet = k8s_dir / "fleet.yaml"
    k8s_fleet.write_text(
        "apiVersion: narwhal-inference.com/v1alpha1\nkind: NarwhalFleet\nspec:\n  engines: {}\n"
    )
    existing = names.load()
    names.save(
        {
            **existing,
            "local-manifest": SavedFleet("local", run=str(local_dir)),
            "east-file": SavedFleet("kubernetes", fleet=str(k8s_fleet), directory=str(k8s_dir)),
        }
    )

    monkeypatch.setattr(
        lifecycle, "instance", lambda root: {"router_url": "http://127.0.0.1:18000"}
    )
    monkeypatch.setattr(launch, "router_token", lambda root: "ab" * 32)

    local_args = parser.parse_args(
        names.expand(["diagnostics", "collect", "--fleet", "studio", "--out", "b-local"], parser)
    )
    assert local_args.router == "http://127.0.0.1:18000"
    assert local_args.instance == Path("/runs/dev")
    assert local_args.fleet is None

    manifest_args = parser.parse_args(
        names.expand(
            ["diagnostics", "collect", "--fleet", "local-manifest", "--out", "b-local-2"], parser
        )
    )
    assert manifest_args.fleet == local_dir / "fleet.yaml"
    assert manifest_args.instance == local_dir

    with pytest.raises(ValueError, match="already sets --router; give one of them"):
        names.expand(
            [
                "diagnostics",
                "collect",
                "--fleet",
                "studio",
                "--router",
                "http://127.0.0.1:9",
                "--out",
                "b",
            ],
            parser,
        )

    home = tmp_path / "prod-home"
    ssh_args = parser.parse_args(
        names.expand(["diagnostics", "collect", "--fleet", "prod", "--out", "b-ssh"], parser)
    )
    assert ssh_args.router == "http://10.0.0.1:8000"
    assert ssh_args.fleet == home / "narwhal-fleet.yaml"
    assert ssh_args.run == home / ".narwhal/runs/prod-run"

    ssh_override = parser.parse_args(
        names.expand(
            [
                "diagnostics",
                "collect",
                "--fleet",
                "prod",
                "--router",
                "http://127.0.0.1:18080",
                "--out",
                "b-ssh-tunnel",
            ],
            parser,
        )
    )
    assert ssh_override.router == "http://127.0.0.1:18080"
    assert ssh_override.fleet == home / "narwhal-fleet.yaml"
    assert ssh_override.run == home / ".narwhal/runs/prod-run"

    with pytest.raises(
        ValueError,
        match="narwhal diagnostics collect --fleet east requires --router URL for a Kubernetes",
    ):
        names.expand(["diagnostics", "collect", "--fleet", "east", "--out", "b-k8s"], parser)

    k8s_ns_args = parser.parse_args(
        names.expand(
            [
                "diagnostics",
                "collect",
                "--fleet",
                "east",
                "--router",
                "http://127.0.0.1:18081",
                "--out",
                "b-k8s",
            ],
            parser,
        )
    )
    assert k8s_ns_args.router == "http://127.0.0.1:18081"
    assert k8s_ns_args.fleet is None

    k8s_file_args = parser.parse_args(
        names.expand(
            [
                "diagnostics",
                "collect",
                "--fleet",
                "east-file",
                "--router",
                "http://127.0.0.1:18081",
                "--out",
                "b-k8s-2",
            ],
            parser,
        )
    )
    assert k8s_file_args.router == "http://127.0.0.1:18081"
    assert k8s_file_args.fleet == k8s_fleet

    captured: list[dict[str, object]] = []

    def fake_run(args):
        captured.append(
            {
                "router": args.router,
                "out": args.out,
                "fleet": args.fleet,
                "instance": args.instance,
                "run": args.run,
                "token": os.environ.get("NARWHAL_ROUTER_TOKEN"),
                "cwd": Path.cwd(),
            }
        )
        return 0

    monkeypatch.setattr(bundle, "run", fake_run)
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.chdir(caller)

    assert command.main(["diagnostics", "collect", "--fleet", "studio", "--out", "out-local"]) == 0
    assert command.main(["diagnostics", "collect", "--fleet", "prod", "--out", "out-ssh"]) == 0
    assert (
        command.main(
            [
                "diagnostics",
                "collect",
                "--fleet",
                "east",
                "--router",
                "http://127.0.0.1:18081",
                "--out",
                "out-k8s",
            ]
        )
        == 0
    )

    assert captured[0]["token"] == "ab" * 32
    assert captured[0]["out"] == Path("out-local")
    assert captured[1]["token"] == "cd" * 32
    assert captured[1]["out"] == caller / "out-ssh"
    assert captured[1]["cwd"] == home
    assert captured[2]["token"] is None
    assert Path.cwd() == caller
    assert "NARWHAL_ROUTER_TOKEN" not in os.environ


def test_folder_skips_deploy_init_and_config_and_enter_resolves_string_paths(
    tmp_path, monkeypatch, parser, started
):
    here = tmp_path / "here"
    weights = here / "weights"
    weights.mkdir(parents=True)
    monkeypatch.chdir(here)

    assert names.folder(["deploy", "init", "--fleet", "prod"], parser) is None
    assert names.folder(["config", "validate", "--fleet", "prod"], parser) is None
    assert names.folder([], parser) is None

    assert (
        command.main(
            [
                "deploy",
                "plan",
                "--fleet",
                "prod",
                "--model",
                "./weights",
                "--reuse-from",
                "./prev-run",
            ]
        )
        == 0
    )
    assert started["model"] == str(weights)
    assert started["reuse_from"] == str(here / "prev-run")
    assert started["cwd"] == tmp_path / "prod-home"
    assert Path.cwd() == here

    assert command.main(["deploy", "plan", "--fleet", "prod", "--model", "Qwen/Qwen3-8B"]) == 0
    assert started["model"] == "Qwen/Qwen3-8B"
    assert Path.cwd() == here

    k8s_home = tmp_path / "k8s-home"
    k8s_home.mkdir()
    k8s_fleet = k8s_home / "narwhal-fleet.yaml"
    k8s_fleet.write_text(json.dumps({"kind": "NarwhalFleet", "metadata": {"namespace": "east"}}))
    names.add("k8s-manifest", str(k8s_fleet))
    uid = "01234567-89ab-cdef-0123-456789abcdef"
    assert command.main(["deploy", "plan", "--fleet", "k8s-manifest", "--reuse-from", uid]) == 0
    assert started["reuse_from"] == uid
    assert started["cwd"] == k8s_home
    assert Path.cwd() == here

    from narwhal.deployment import cli as deploy_cli

    init_seen = {}

    def capture_init(args):
        init_seen["cwd"] = Path.cwd()
        init_seen["fleet"] = args.fleet
        return 0

    monkeypatch.setattr(deploy_cli, "run", capture_init)
    shutil.rmtree(tmp_path / "prod-home")
    assert command.main(["deploy", "init", "--fleet", "prod"]) == 0
    assert init_seen == {"cwd": here, "fleet": Path("prod")}
    assert Path.cwd() == here


def test_command_main_restores_prior_environment_and_cwd(tmp_path, monkeypatch, started):
    import os

    from narwhal.dev import launch, lifecycle
    from narwhal.observability.stack import cli as observe_cli

    monkeypatch.setattr(lifecycle, "instance", lambda root: {"router_url": "http://127.0.0.1:1"})
    monkeypatch.setattr(launch, "router_token", lambda root: "ab" * 32)
    seen_env = []

    def capture_observe(_args):
        seen_env.append(os.environ.get("NARWHAL_ROUTER_TOKEN"))
        return 0

    monkeypatch.setattr(observe_cli, "run", capture_observe)

    here = tmp_path / "here"
    here.mkdir()
    monkeypatch.chdir(here)

    assert command.main(["observe", "status", "--fleet", "studio"]) == 0
    assert seen_env == ["ab" * 32]
    assert "NARWHAL_ROUTER_TOKEN" not in os.environ

    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", "ef" * 32)
    assert command.main(["fleet", "status", "--fleet", "prod"]) == 0
    assert Path.cwd() == here
    assert os.environ["NARWHAL_ROUTER_TOKEN"] == "ef" * 32
