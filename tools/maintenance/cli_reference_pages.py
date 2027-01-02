"""Hand-written parts of the command-line reference pages."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Command:
    """Hand-written parts of one command and the parser that fills the rest."""

    # `parser` is module:function; `rules` maps a subcommand (or "") to unparsed rules.

    name: str
    parser: str
    subcommand: tuple[str, ...] = ()
    only: tuple[str, ...] = ()
    intro: str = ""
    rules: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Page:
    """Hand-written parts of one reference page and the commands on it."""

    # `sections` pairs a heading with trailing hand-written Markdown.

    path: str
    title: str
    description: str
    intro: str
    commands: tuple[Command, ...]
    sections: tuple[tuple[str, str], ...] = ()


def command_page(
    path: str,
    command: Command,
    *,
    description: str,
    intro: str,
    sections: tuple[tuple[str, str], ...] = (),
) -> Page:
    """Page of one command, with the command as its title."""
    return Page(path, f"`{command.name}`", description, intro, (command,), sections)


def _list(*rules: str) -> str:
    """Format `rules` as a Markdown bullet list."""
    return "\n".join(f"- {rule}" for rule in rules)


def _table(header: tuple[str, ...], *rows: tuple[str, ...]) -> str:
    """Format `header` and `rows` as a GitHub Flavored Markdown table."""
    lines = [header, ("---",) * len(header), *rows]
    return "\n".join("| " + " | ".join(cells) + " |" for cells in lines)


def _links(command: str, *names: str) -> str:
    """Subcommand names, each linked to its heading on the page of the command."""
    slug = command.replace(" ", "-")
    return ", ".join(f"[`{name}`](#{slug}-{name.replace(' ', '-')})" for name in names)


ROOT_PARSER = "narwhal.command:build_parser"
MANUAL = "[Running a router with existing engines](../../deploy/manual.md)"
MONITORING = "[Setting up monitoring](../../observe/monitoring.md)"
BACKENDS = "[Engine backends](../backends.md)"
SSH_ONLY = "`{name}` applies to SSH hosts only."
POD_EVIDENCE = "A Kubernetes plan requires `--pod-evidence`, and every other plan rejects it."
FLEET_TARGETS = (
    "With `--target ssh`, `{name}` requires `--fleet` or `--router`, `--run` requires `--fleet`, "
    "and `{name}` rejects `--namespace`. With `--target kubernetes`, `{name}` requires `--fleet`, "
    "`--namespace`, or `--run` and rejects `--router`. When you pass both `--fleet` and "
    "`--namespace`, `--namespace` must match `metadata.namespace` in `--fleet`. With "
    "`--target local`, `{name}` reads `--run` (default `runs/dev`) and rejects `--namespace` and "
    "`--router`."
)
ENGINE_CHECK = (
    "`narwhal-engine check` invokes `_check` inside the engine image. Both positional arguments "
    "are JSON."
)
ROUTER_ORIGINS = (
    "Router origins are distinct. A router pair requires `--targets-url`, and `--targets-url` "
    "must not name a router."
)

FLEET_OUTCOME_HEADER = ("Outcome", "Exit status", "Cause")
FLEET_OUTCOME_ROWS = (
    ("`ok`", "0", "The router accepted every request with HTTP 200 or 202."),
    (
        "`refused`",
        "1",
        "The router returned another status for a request. The line shows its reason.",
    ),
)
NO_ROUTER = "No router controls the fleet or a router did not respond."
DRAIN_OUTCOMES = _table(
    FLEET_OUTCOME_HEADER,
    *FLEET_OUTCOME_ROWS,
    (
        "`degraded`",
        "3",
        "With `--wait`, an engine was `deadline_exceeded` (or `blocked` during `--wave`) when "
        "the wait ended.",
    ),
    (
        "`failed`",
        "4",
        NO_ROUTER + " With `--wait`, the engine was not `drained` (or `wave.ready_to_stop` was "
        "false) when the wait ended.",
    ),
)
READMIT_OUTCOMES = _table(FLEET_OUTCOME_HEADER, *FLEET_OUTCOME_ROWS, ("`failed`", "4", NO_ROUTER))
REMOVE_OUTCOMES = _table(
    FLEET_OUTCOME_HEADER,
    (
        "`ok`",
        "0",
        "The router accepted the removal (HTTP 200, or HTTP 202 without `--wait`), "
        "or the engine left during `--wait`.",
    ),
    (
        "`refused`",
        "1",
        "The router refused the request with HTTP 404 or 409, or the engine entered "
        "`blocked` during `--wait`.",
    ),
    ("`degraded`", "3", "With `--wait`, the engine reached `deadline_exceeded` before leaving."),
    (
        "`failed`",
        "4",
        NO_ROUTER + " The router returned HTTP 503, or `--timeout` expired during `--wait` "
        "before the engine left.",
    ),
)
RESTART_OUTCOMES = _table(
    FLEET_OUTCOME_HEADER,
    (
        "`ok`",
        "0",
        "The engine returned to placement as `active`, or the primary router is ready and any "
        "standby shadows it.",
    ),
    (
        "`refused`",
        "1",
        "A precheck or the primary router refused the request before draining an engine or "
        "stopping a router.",
    ),
    (
        "`failed`",
        "4",
        NO_ROUTER + " A restart step failed. `restart` prints `Continue with: <command>`.",
    ),
)

GATE_ROWS = (
    (
        "reach",
        "`/health` of each engine returns HTTP 200. The later gates run on the engines that "
        "respond.",
    ),
    (
        "calibration",
        "The first-token calibration evidence of the fleet is valid. A fleet with no evidence "
        "gets a warning.",
    ),
    (
        "contract",
        "Each live engine runs the engine version of `engine_contract`, and its attestation "
        "matches the contract. Without a contract, the live engines must run one version.",
    ),
    (
        "profile",
        "Each configured engine has a valid profile, and the profile store has no row for an "
        "engine that is not configured.",
    ),
    (
        "profile generation",
        "The generation of each profile equals the generation that its live engine attests.",
    ),
    ("model", "`/v1/models` of each live engine lists the model of the fleet."),
    (
        "pace",
        "A timed prefill on each live engine takes at most 1.5 times the fleet median, when "
        "three or more engines respond, and at most 1.5 times the time its own profile predicts.",
    ),
    (
        "tokenize",
        "The tokenize route of each live engine returns an exact token count. The gate is "
        "skipped when `engine.tokenize` is off or the dialect has no such route.",
    ),
    (
        "hca",
        "Each engine with a KV peer on the same host publishes readable host channel adapter "
        "(HCA) counters.",
    ),
    ("produce", "A prefill probe on each live engine returns handoff parameters."),
    (
        "consume",
        "Each probed engine pair moves the KV cache, and the consumer decodes tokens. A pair on "
        "one host must also send bytes through the HCA of the producer.",
    ),
    (
        "slo",
        "Each profiled engine meets the TPOT target at its measured bounds, and the TTFT target "
        "is not below its single-token prefill time.",
    ),
    (
        "directed evidence",
        "Every eligible pair passed, and no engine process, fleet file or profile store changed "
        "during the run. Runs with `--evidence-out` only.",
    ),
)
GATES = "\n\n".join(
    (
        "`narwhal-check` takes no positional gate names. It runs the gates below in order and "
        "restores engine roles afterward:",
        "\n".join(
            ["| Gate | Checks |", "| --- | --- |"]
            + [f"| `{name}` | {checks} |" for name, checks in GATE_ROWS]
        ),
        "`--no-kv` skips `hca`, `produce` and `consume`. A failure of `contract`, "
        "`profile generation`, `model` or `pace` skips them too. Each check prints `ok`, `FAIL`, "
        "`SKIP` or `WARN`.",
    )
)

PAGES: tuple[Page, ...] = (
    command_page(
        "reference/cli/narwhal.md",
        Command(
            "narwhal",
            ROOT_PARSER,
            only=("config", "completion", "card", "fleets", "observe", "doctor", "diagnostics"),
            rules=(
                (
                    "",
                    "`narwhal` accepts `--format`, `--color`, and `--theme` before or after the "
                    "subcommand.",
                ),
                (
                    "config inspect",
                    "`--model` applies to SSH and Kubernetes `NarwhalFleet` YAML manifests only.",
                ),
                (
                    "config diff",
                    "Both files must have the same kind: router fleet JSON or `NarwhalFleet` "
                    "YAML. Mismatched kinds exit with status 2. Secret values and references "
                    "print as `[REDACTED]`.",
                ),
                (
                    "completion",
                    "`--shell`, `--path`, and `--dry-run` apply to `narwhal completion install` "
                    "only. `install` writes to `--path` or the default user completion directory "
                    "and refuses symbolic links.",
                ),
                (
                    "diagnostics collect",
                    "Pass `--router` or select one or more saved fleets with `--fleet`. "
                    "A saved Kubernetes fleet without a saved `--url` also requires "
                    "`--router`. `--router` is an absolute `http` or `https` URL without "
                    "credentials, a query or a fragment, and its port is from 1 to 65535. "
                    "`--instance` and `--run` exclude each other. `--source-timeout` and "
                    "`--timeout` are finite and positive, and `--max-source-bytes` is at "
                    "least 1. `--out` must not exist for a single fleet. With multiple "
                    "`--fleet` names, `collect` writes `<out>/<fleet>/` for each fleet.",
                ),
            ),
        ),
        description=(
            "Root options for narwhal plus narwhal config and narwhal diagnostics options, types, "
            "and defaults."
        ),
        intro="\n\n".join(
            (
                "`narwhal` dispatches to fifteen command families. The root options and the "
                "options of `narwhal config`, `narwhal completion`, `narwhal card`, "
                "`narwhal fleets`, `narwhal observe`, `narwhal doctor` and "
                "`narwhal diagnostics` are below. The other eight families have their own pages.",
                _table(
                    ("Command", "Purpose", "Options"),
                    (
                        "`narwhal config`",
                        "Validate, inspect, and diff router fleet files and `NarwhalFleet` YAML "
                        "manifests offline.",
                        _links("narwhal config", "validate", "inspect", "diff"),
                    ),
                    (
                        "`narwhal completion`",
                        "Print or install shell completion scripts for bash, zsh, fish, or "
                        "PowerShell.",
                        "[`narwhal completion`](#narwhal-completion)",
                    ),
                    (
                        "`narwhal card`",
                        "Export, check, and list portable profile cards.",
                        _links("narwhal card", "export", "verify", "list"),
                    ),
                    (
                        "`narwhal fleets`",
                        "Save, list, and forget names for local, `HOST:DIR`, SSH, and Kubernetes "
                        "fleets, and serve saved fleets behind one local HAProxy endpoint.",
                        _links(
                            "narwhal fleets",
                            "add",
                            "list",
                            "forget",
                            "endpoint up",
                            "endpoint status",
                            "endpoint down",
                        ),
                    ),
                    (
                        "`narwhal observe`",
                        "Start, inspect, or stop the monitoring stack and write Prometheus "
                        "target files.",
                        _links("narwhal observe", "up", "status", "down", "targets"),
                    ),
                    (
                        "`narwhal journal`",
                        "Summarize and tail router request journals.",
                        "[`narwhal journal`](journal.md)",
                    ),
                    (
                        "`narwhal profile`",
                        "Measure, refit, merge, and copy engine performance profiles.",
                        "[`narwhal profile`](profile.md)",
                    ),
                    (
                        "`narwhal check`",
                        "Run preflight gates, calibration, output, and KV evidence checks.",
                        "[`narwhal check`](check.md)",
                    ),
                    (
                        "`narwhal trial`",
                        "Prepare workloads and run capacity trials against a router.",
                        "[`narwhal trial`](trial.md)",
                    ),
                    (
                        "`narwhal doctor`",
                        "Inspect workstation prerequisites, manifests, permissions, and cluster "
                        "readiness.",
                        "[`narwhal doctor`](#narwhal-doctor)",
                    ),
                    (
                        "`narwhal diagnostics`",
                        "Save the responses and files of a router in a diagnostic bundle.",
                        _links("narwhal diagnostics", "collect"),
                    ),
                    (
                        "`narwhal deploy`",
                        "Deploy a fleet to SSH hosts, a Kubernetes cluster or this workstation.",
                        "[`narwhal deploy`](deploy.md)",
                    ),
                    (
                        "`narwhal fleet`",
                        "Inspect, explain, query, stream logs, watch, open the console, or manage "
                        "placement and membership.",
                        "[`narwhal fleet`](fleet.md)",
                    ),
                    (
                        "`narwhal dev`",
                        "Send requests to a local fleet and watch its engines.",
                        "[`narwhal dev`](dev.md)",
                    ),
                    (
                        "`narwhal what-if`",
                        "Replay traces against profile cards and compare adaptive vs. fixed fleet "
                        "splits.",
                        "[`narwhal what-if`](what-if.md)",
                    ),
                ),
                "For the tasks, see [Deploying to SSH hosts](../../deploy/ssh.md), "
                "[Simulating fleets with what-if](../../measure/what-if.md), and "
                "[Collecting diagnostics](../../operate/diagnostics.md).",
            )
        ),
    ),
    command_page(
        "reference/cli/deploy.md",
        Command(
            "narwhal deploy",
            ROOT_PARSER,
            subcommand=("deploy",),
            rules=(
                (
                    "init",
                    "With no options on an interactive terminal, `init` opens the guided "
                    "`Deploy` setup screen in the Narwhal app across `local`, `ssh`, and "
                    "`kubernetes`.\n\n"
                    "With `--target ssh`:\n\n"
                    + _list(
                        "`init` needs `--hosts`, `--known-hosts` and `--model`, and rejects "
                        "`--run`, `--template`, `--engine-count`, `--port-base`, "
                        "`--accelerator`, `--namespace`, `--model-claim`, `--engines` and "
                        "`--force`.",
                        "`--known-hosts` is an existing file.",
                        "`--out` (or `--fleet`) and its secrets file must not exist, and their "
                        "directory must exist.",
                        "`--name` contains lowercase letters, digits, `.`, `_` or `-`, starts "
                        "with a letter or digit and has at most 63 characters.",
                        "`--router-pair` needs three or more hosts.",
                        "`--skip-signature-check` needs `--release-manifest`.",
                        "The variable in `--model-token-env` is set and not empty.",
                        "`--gpus-per-engine` is at least 1.",
                        "`--warm-standby` requires `--warm-standby-size-limit`, and "
                        "`--autoscale` requires `--min-engines` and `--max-engines`.",
                        "`--node-role` and `--node-pin` set per-node `role` and `pin` on "
                        "`spec.engines.nodes[]`.",
                    )
                    + "\n\nWith `--target kubernetes`:\n\n"
                    + _list(
                        "`init` accepts `--fleet` (or `--out`), `--namespace` (or `--name`), "
                        "`--model`, `--model-claim`, `--engines`, `--gpus-per-engine`, "
                        "`--backend`, `--transport`, `--release`, `--release-manifest`, "
                        "`--skip-signature-check`, and `--force`. It also accepts warm-standby "
                        "options, autoscaling options, and `--node` with `--node-role` or "
                        "`--node-pin`, and rejects SSH-only and local-only options.",
                        "`--fleet` must not exist unless `--force` is set, and its directory "
                        "must exist.",
                        "`--namespace` and `--model-claim` are valid Kubernetes names.",
                        "`--engines` is from 1 to 64 and conflicts with `--node`. "
                        "`--gpus-per-engine` is at least 1.",
                        "`--skip-signature-check` needs `--release-manifest`.",
                    )
                    + "\n\nWith `--target local`:\n\n"
                    + _list(
                        "`init` accepts `--run`, `--template`, `--engine-count`, `--port-base`, "
                        "`--accelerator` and `--model`, and rejects every other "
                        "option except `--format`.",
                        "`--engine-count` is from 2 to 8, and `--port-base` is from 1 to 65535.",
                        "When the run directory already has a fleet file, `init` keeps the file "
                        "if its `spec.local` equals the options, and rejects the options "
                        "otherwise.",
                    ),
                ),
                (
                    "plan",
                    _list(
                        "With `--target ssh` or `--target kubernetes`, the fleet file must exist.",
                        "`--trial`, `--concurrency` and `--skip-signature-check` apply with "
                        "`--target ssh` only.",
                        "`--skip-signature-check` needs `--release-manifest`.",
                        "With `--target ssh`, `plan` rejects `--until install`. With `--target "
                        "kubernetes`, it rejects an `--until` stage that runs only on SSH hosts, "
                        "such as `monitoring` or `trial`. For the stages of each target, see "
                        "[Deployment stages](../stages.md).",
                        "`--until trial` needs `--trial`.",
                        "`--concurrency` is at least 1.",
                        "With `--target ssh`, `--reuse-from` is a directory other than the run "
                        "directory, owned by the user, with no access for other users.",
                        "With `--target local`, `plan` rejects `--model`, `--release`, "
                        "`--release-manifest`, `--skip-signature-check`, `--until`, `--trial`, "
                        "`--concurrency` and `--reuse-from`.",
                    ),
                ),
                (
                    "run",
                    _list(
                        "The rules of `plan` apply.",
                        "`--alongside` applies with `--target local` only.",
                        "`--timeout` applies with `--target kubernetes` only and is positive.",
                        "The options of a first run apply with `--target ssh` only: `--hosts`, "
                        "`--known-hosts`, `--jump`, `--model`, `--engine-key`, `--backend`, "
                        "`--transport`, `--name`, `--router-pair`, `--model-token-env`, "
                        "`--gpus-per-engine` and `--interface`.",
                        "`run` rejects the options of a first run when the fleet file exists. "
                        "When you pass any first-run option, `run` requires `--hosts`, "
                        "`--known-hosts`, and `--model`, and applies the `init` rules for "
                        "`--target ssh`.",
                    ),
                ),
                (
                    "status",
                    _list(
                        "With `--target ssh`, the fleet file must exist, and `status` rejects "
                        "`--namespace`.",
                        "With `--target kubernetes` and no `--fleet`, `status` requires `--run`, "
                        "and requires `--namespace` when the run directory binds no fleet.",
                        "When you pass both `--fleet` and `--namespace`, `--namespace` must match "
                        "`metadata.namespace` in `--fleet`.",
                        "With `--target local`, `status` reads only `--run` and rejects "
                        "`--namespace`.",
                    ),
                ),
                (
                    "down",
                    _list(
                        "The rules of `status` apply.",
                        "`--concurrency` applies with `--target ssh` only and is at least 1.",
                        "`--timeout` applies with `--target kubernetes` only and is positive.",
                        "`--delete` applies with `--target kubernetes` and `--target local`.",
                        "On an interactive terminal, `--delete` prompts for confirmation unless "
                        "`--yes` or `--format json` is set.",
                        "With `--target local`, `--delete` refuses a run directory whose fleet "
                        "file is not a local fleet. It also refuses a run directory with no "
                        "started fleet that contains a file `init` did not write.",
                    ),
                ),
                (
                    "roll",
                    _list(
                        "`roll` applies to SSH hosts and Kubernetes (`--target kubernetes`).",
                        "On SSH hosts, `roll` requires the fleet file and a run record with "
                        "`discover`, `images`, `roles`, `fleet-limits`, and `router-start` passed.",
                        "`--deadline` is positive and at most 86400, `--timeout` is positive, "
                        "and `--stop-after` is at least 2 (SSH hosts only).",
                        "`--allow-outage` applies to single-router SSH release upgrades only.",
                    ),
                ),
                (
                    "discover",
                    SSH_ONLY.format(name="discover")
                    + " `--out` must not exist, and `--config` must not contain the generated "
                    "files.",
                ),
                ("access", SSH_ONLY.format(name="access")),
                (
                    "transfer-measure",
                    SSH_ONLY.format(name="transfer-measure") + " `--out` must not exist.",
                ),
                (
                    "cache-groups",
                    SSH_ONLY.format(name="cache-groups")
                    + " `ROLE` is `engine-<n>`. Each role accepts at most one `--cache-layout` and "
                    "one `--transfer-record`.",
                ),
                (
                    "fabric",
                    SSH_ONLY.format(name="fabric")
                    + " `--out` must not exist. `--retained` is a directory that contains "
                    "`fabric.json`.",
                ),
                (
                    "shell",
                    SSH_ONLY.format(name="shell")
                    + " `--role` is a role of the host inventory. `shell` rejects `--format "
                    "json`.",
                ),
                (
                    "tunnel",
                    "Applies to SSH hosts and `--target kubernetes`, and rejects `--target local`. "
                    "Pass `--service` (`router`, `grafana`, `prometheus`, `witness`, or `all`) "
                    "or `--forward LOCAL_PORT:REMOTE_PORT`. Service presets pick a free loopback "
                    "port when the default is busy. `tunnel` rejects `--format json`.",
                ),
                (
                    "logs",
                    "`--stage` and `--role` exclude each other. `--tail` is at least 1, and "
                    "`--follow` rejects `--format json`. Narwhal redacts credentials from every "
                    "emitted line.",
                ),
            ),
        ),
        description=(
            "Subcommands and options for narwhal deploy, with types, defaults, and supported "
            "targets."
        ),
        intro="\n\n".join(
            (
                "`narwhal deploy` deploys a fleet to SSH hosts, a Kubernetes cluster or this "
                "workstation. A deployment to SSH hosts runs four subcommands in order:",
                "```bash\n"
                "narwhal deploy init \\\n"
                "  --hosts deploy@host-a,deploy@host-b \\\n"
                "  --known-hosts ssh.known_hosts \\\n"
                "  --model /srv/models/served-model\n"
                "narwhal deploy plan\n"
                "narwhal deploy run\n"
                "narwhal deploy status\n"
                "```",
                "`init` writes the fleet file `narwhal-fleet.yaml`. `plan` checks the inputs and "
                "prints whether `run` would run or skip each stage. `run` runs the stages. "
                "`status` prints the state of each stage and whether each started process still "
                "runs. `down` stops what the run started. `logs` streams deployment and role logs "
                "across targets. `--target` selects the target of each of these subcommands: "
                "`ssh`, `kubernetes` or `local`. When omitted, Narwhal infers the target from "
                "explicit inputs or a single workspace manifest, and defaults to `ssh`. `init` "
                "accepts `ssh`, `kubernetes` and `local`, and `roll` and `tunnel` accept `ssh` "
                "and `kubernetes`.",
                "The remaining subcommands apply to SSH hosts only, except `roll` and `tunnel` "
                "which also support `--target kubernetes`:",
                _table(
                    ("Subcommand", "Purpose"),
                    (
                        _links("narwhal deploy", "access"),
                        "Log in once to each host with its pinned host key.",
                    ),
                    (
                        _links("narwhal deploy", "cache-groups"),
                        "Group the engine roles into cache-equivalence groups.",
                    ),
                    (
                        _links("narwhal deploy", "discover"),
                        "Inspect GPUs, engine image, and checkpoint across all hosts.",
                    ),
                    (
                        _links("narwhal deploy", "fabric"),
                        "Size the KV budget of each cache group and qualify the edges between "
                        "engine hosts.",
                    ),
                    (
                        _links("narwhal deploy", "logs"),
                        "Stream redacted stage or role logs across local, SSH, and Kubernetes "
                        "targets.",
                    ),
                    (
                        _links("narwhal deploy", "roll"),
                        "Update a running fleet across `spec.engines.image` or `spec.release` "
                        "changes while serving.",
                    ),
                    (
                        _links("narwhal deploy", "shell"),
                        "Open an interactive shell on the host of a role.",
                    ),
                    (
                        _links("narwhal deploy", "transfer-measure"),
                        "Measure the KV handoffs of the engines whose backend sizes its fabric "
                        "budget from them.",
                    ),
                    (
                        _links("narwhal deploy", "tunnel"),
                        "Forward workstation loopback ports to SSH hosts or Kubernetes services.",
                    ),
                ),
                "For the tasks, see [Deploying to SSH hosts](../../deploy/ssh.md), "
                "[Deploying to Kubernetes](../../deploy/kubernetes.md) and "
                "[Running a local fleet](../../deploy/local.md).",
            )
        ),
    ),
    command_page(
        "reference/cli/fleet.md",
        Command(
            "narwhal fleet",
            ROOT_PARSER,
            subcommand=("fleet",),
            rules=(
                (
                    "status",
                    FLEET_TARGETS.format(name="status")
                    + " `status` also reports any active whole-wave restart, its members, and "
                    "whether it is ready to stop. On SSH hosts, `status` compares the fleet with "
                    "the fleet file only with a run directory. `--timeout` is positive.",
                ),
                (
                    "drain",
                    "The target rules of `status` apply. Pass either `ENGINE` or `--wave`, not "
                    "both. `--deadline` is positive and at most 86400. `--timeout` is "
                    "positive.\n\n"
                    "With `ENGINE`, `drain` takes one engine out of placement. With `--wave`, "
                    "an interactive terminal prompts for confirmation unless `--yes` or "
                    "`--format json` is set. `drain` then prints an HTTP 503 warning on stderr "
                    "and drains every member as one whole-wave restart. `drain` prints "
                    "`drain <engine> at <router>: <outcome>` "
                    "for each target, adding the router's reason when the outcome is not "
                    "`ok`. When `drain` fails before finding the primary router, it omits "
                    "` at <router>`.\n\n" + DRAIN_OUTCOMES,
                ),
                (
                    "readmit",
                    "The target rules of `status` apply. `--timeout` is positive.\n\n`readmit` "
                    "prints one line for each engine, as `readmit <engine> at <router>: "
                    "<outcome>`. When a readmission check fails, the outcome is `refused` and "
                    "the line lists the failed checks. After a request that the router does not "
                    "accept, `readmit` sends no more and prints `not_sent` for each engine that "
                    "remains. During a whole-wave restart, `readmit` sends all wave members in "
                    "one request. It refuses before sending when the command omits any "
                    "member.\n\n" + READMIT_OUTCOMES,
                ),
                (
                    "join",
                    "The target rules of `status` apply. Pass either `ENGINE` or `--entry FILE`, "
                    "not both. With `--target ssh`, `join ENGINE` requires a run directory from "
                    "`--run` or the default. `--entry FILE` reads one JSON or YAML engine entry, "
                    "resolves `${VARIABLE}` URLs from the environment, and rejects unresolved "
                    "variables. `--timeout` is positive.\n\n"
                    "`join` sends `POST /narwhal/engines` and prints "
                    "`join <engine> at <router>: <outcome>`. When the router refuses the request, "
                    "the line includes the router's reason and any failed checks from "
                    "`join.failures`.\n\n" + READMIT_OUTCOMES,
                ),
                (
                    "remove",
                    "The target rules of `status` apply. `--deadline` is positive and at most "
                    "86400. `--timeout` is positive.\n\n"
                    "`remove` prompts for confirmation on an interactive terminal unless `--yes` "
                    "or `--format json` is set. It sends `DELETE /narwhal/engines/<engine>` and "
                    "prints "
                    "`remove <engine> at <router>: <outcome>`. Without `--wait`, `remove` "
                    "prints `ok (leaving)` when the router returns HTTP 202. Once the engine "
                    "leaves, `remove` prints the step to stop its process and sidecar. When "
                    "`remove` succeeds and the fleet file still lists the engine, it warns "
                    "that `narwhal fleet reset` and the next deployment add it back.\n\n"
                    + REMOVE_OUTCOMES,
                ),
                (
                    "restart",
                    "The target rules of `status` apply, except `restart` rejects "
                    "`--target local`. Pass either `ENGINE` or `--role`, not both. With "
                    "`--target ssh`, `restart` requires a fleet file and a run directory. "
                    "`--deadline` applies to `ENGINE` only, is positive, and is at most 86400. "
                    "`--allow-outage` applies with `--role` only, and `--timeout` is positive.\n\n"
                    "With `ENGINE`, `restart` checks the restart policy and host KV transport "
                    "before draining. It refuses under `whole_wave` or host CUDA IPC KV sharing "
                    "without peer memory release, naming `narwhal fleet drain --wave`. Otherwise "
                    "it runs `drain`, `stop`, `start`, and `readmit`.\n\n"
                    "With `--role`, `restart` runs `stop`, `start`, and `verify` for `router` or "
                    "`standby-router` (`router-0` or `router-1` on Kubernetes). It refuses when "
                    "the peer in a pair is not ready, and requires `--allow-outage` for a single "
                    "router. On an interactive terminal, `--allow-outage` prompts for "
                    "confirmation unless `--yes` or `--format json` is set. When a step fails, "
                    "`restart` exits with status 4 and prints "
                    "`Continue with: <command>`.\n\n" + RESTART_OUTCOMES,
                ),
                (
                    "cordon",
                    "The target rules of `status` apply, except `cordon` rejects `--target "
                    "local`. Pass one of `ENGINE...`, `--node NODE`, or `--group GROUP`. "
                    "With `--target ssh`, `cordon` requires a fleet file and a run directory. "
                    "`--deadline` is positive and at most 86400. `--timeout` is positive. "
                    "`--skip-signature-check` needs `--release-manifest`.\n\n"
                    "`cordon` prompts for confirmation on an interactive terminal unless `--yes` "
                    "or `--format json` is set. It drains active requests from the selected "
                    "engines, stops their processes to free GPU memory, and keeps the cached "
                    "checkpoint and saved profiles.",
                ),
                (
                    "restore",
                    "The target rules of `status` apply, except `restore` rejects `--target "
                    "local`. Pass one of `ENGINE...`, `--node NODE`, `--group GROUP`, or "
                    "`--all`. With `--target ssh`, `restore` requires a fleet file and a run "
                    "directory. `--timeout` is positive. `--skip-signature-check` needs "
                    "`--release-manifest`.\n\n"
                    "`restore` checks the cached checkpoint digest in host RAM, starts each "
                    "selected engine, verifies attestation, and returns it to placement. It "
                    "reuses saved profiles when the hardware and checkpoint digest still match.",
                ),
                (
                    "autoscale",
                    "`autoscale` runs the SSH autoscaling loop and rejects `--target local` "
                    "and `--target kubernetes`. It requires `--fleet` and `--run`, and the "
                    "fleet file must set `spec.autoscaling.enabled` to `true`. "
                    "`--poll-interval` and `--timeout` are positive. `--skip-signature-check` "
                    "needs `--release-manifest`.\n\n"
                    "With `--once`, `autoscale` runs one autoscaling check and exits with "
                    "status 0 on success. Without `--once`, it runs a check every "
                    "`--poll-interval` seconds (default `spec.autoscaling.pollIntervalS`) until "
                    "`SIGINT` or `SIGTERM` stops it.",
                ),
                (
                    "reset",
                    "The target rules of `status` apply. With `--target ssh`, `reset` needs a "
                    "run directory, from `--run` or the default. `--timeout` is positive.",
                ),
                (
                    "watch",
                    "The target rules of `status` apply. `--interval` and `--timeout` are "
                    "positive. On an interactive terminal without `--once` or `--format json`, "
                    "`watch` opens the `Fleet` screen in the Narwhal app.",
                ),
                (
                    "explain",
                    FLEET_TARGETS.format(name="explain")
                    + " On Kubernetes, `explain` reads router state from the active router pod "
                    "over `kubectl exec` and falls back to `kubectl port-forward`. `--timeout` "
                    "is positive.",
                ),
                (
                    "logs",
                    "With `--target ssh`, `logs` needs `--run` (resolved from `--fleet` when "
                    "omitted) and rejects `--router` without `--run`. With `--target kubernetes`, "
                    "it needs `--fleet`, `--namespace`, or `--run`. With `--target local`, it "
                    "reads `--run` (default `runs/dev`). `--tail` is at least 1, and `--follow` "
                    "rejects `--format json`. Narwhal redacts credentials from every emitted line.",
                ),
                (
                    "ask",
                    FLEET_TARGETS.format(name="ask")
                    + " Without `PROMPT` or `--repeat` on an interactive terminal (when "
                    "`--format` is `text`), `ask` opens the `Ask` chat screen in the Narwhal app. "
                    "Non-interactive runs and `--format json` require `PROMPT` or `--repeat`. "
                    "`--repeat`, `--concurrency`, and `--max-tokens` are positive.",
                ),
                (
                    "console",
                    FLEET_TARGETS.format(name="console")
                    + " `console` opens the `Fleet` screen in the Narwhal app with `Watch`, "
                    "`Explain`, `Logs`, `Journal`, `Ask`, `Charts`, `Events`, and `Tools` tabs. "
                    "`console` rejects `--format json`. `--interval`, `--tail`, `--max-tokens`, "
                    "and `--timeout` are positive.",
                ),
            ),
        ),
        description="Commands and options for narwhal fleet, with types and defaults.",
        intro="\n\n".join(
            (
                "`narwhal fleet` inspects a deployed fleet and manages placement or membership. "
                "Its fifteen commands are "
                + _links(
                    "narwhal fleet",
                    "status",
                    "drain",
                    "readmit",
                    "join",
                    "remove",
                    "restart",
                    "cordon",
                    "restore",
                    "autoscale",
                    "reset",
                    "watch",
                    "explain",
                    "logs",
                    "ask",
                )
                + ", and "
                + _links("narwhal fleet", "console")
                + ". For procedures, see [Checking fleet state](../../operate/state.md), "
                "[Draining and readmitting](../../operate/drain.md), "
                "[Restarting](../../operate/restart-engines.md), and "
                "[Membership](../../operate/membership.md).",
                "Every command acts at the primary router. On SSH hosts, the command connects "
                "through an SSH forward to each router in the fleet file, or calls each `--router` "
                "URL directly. It requests `/narwhal/state` from each router in turn and uses the "
                "first router that does not return HTTP 503. With more than one router, it repeats "
                "that check before each mutating request. When every router returns HTTP 503, the "
                "command retries and reports `no router controls the fleet`. On Kubernetes, the "
                "fleet controller runs each request.",
            )
        ),
    ),
    command_page(
        "reference/cli/dev.md",
        Command(
            "narwhal dev",
            ROOT_PARSER,
            subcommand=("dev",),
            rules=(
                (
                    "ask",
                    "Without `PROMPT` or `--repeat` on an interactive terminal (when `--format` "
                    "is `text`), `ask` opens the `Ask` chat screen in the Narwhal app. "
                    "Non-interactive runs and `--format json` require `PROMPT` or `--repeat`. "
                    "`--repeat`, `--concurrency` and `--max-tokens` are positive.",
                ),
                (
                    "watch",
                    "`--interval` is positive. On an interactive terminal without `--once` or "
                    "`--format json`, `watch` opens the `Fleet` screen in the Narwhal app.",
                ),
                (
                    "demo",
                    "`--concurrency`, `--phase-seconds` and `--interval` are positive. `demo` "
                    "rejects `--model-name`, `--accelerator`, `--engine-count` and `--port-base` "
                    "when the run directory already has a fleet file.",
                ),
            ),
        ),
        description="Commands and options for narwhal dev, with types and defaults.",
        intro="\n\n".join(
            (
                "`narwhal dev` works on the local fleet of one run directory, `runs/dev` unless "
                "`--run` sets another. Its three commands differ in whether they start the fleet:",
                _table(
                    ("Command", "Fleet", "Action"),
                    (
                        _links("narwhal dev", "demo"),
                        "Writes the fleet file when the run directory has none, and starts the "
                        "fleet when it is not up.",
                        "Sends long replies and then long prompts while the live view shows the "
                        "engines change roles.",
                    ),
                    (
                        _links("narwhal dev", "ask"),
                        "Needs a started fleet.",
                        "Sends prompts through the router and reports the reply and the engines "
                        "that served it.",
                    ),
                    (
                        _links("narwhal dev", "watch"),
                        "Needs a started fleet.",
                        "Redraws the role and the requests in flight of each engine.",
                    ),
                ),
                "In a run directory with no fleet, `ask` and `watch` stop with "
                "`no fleet here; start one with narwhal deploy run --target local --run <run>`. "
                "For a first run, see "
                "[Local quick start](../../get-started/local-quick-start.md).",
            )
        ),
    ),
    command_page(
        "reference/cli/profile.md",
        Command("narwhal profile", ROOT_PARSER, subcommand=("profile",)),
        description="Commands and options for narwhal profile, with types and defaults.",
        intro=(
            "`narwhal profile` wraps `narwhal-profile` as four subcommands: "
            + _links("narwhal profile", "sweep", "refit", "merge", "copy")
            + ". For the procedure, see [Profiling engines](../../measure/profiling.md)."
        ),
    ),
    command_page(
        "reference/cli/check.md",
        Command("narwhal check", ROOT_PARSER, subcommand=("check",)),
        description="Commands and options for narwhal check, with types and defaults.",
        intro=(
            "`narwhal check` wraps `narwhal-check` as four subcommands: "
            + _links("narwhal check", "preflight", "calibrate", "output", "verify-evidence")
            + ". For the procedure, see "
            "[Running preflight and calibration](../../measure/preflight.md)."
        ),
    ),
    command_page(
        "reference/cli/trial.md",
        Command("narwhal trial", ROOT_PARSER, subcommand=("trial",)),
        description="Commands and options for narwhal trial, with types and defaults.",
        intro=(
            "`narwhal trial` wraps `python -m narwhal.deployment.load_trial` with "
            "`--fleet` and `--run` auto-wiring: "
            + _links("narwhal trial", "prepare", "run")
            + ". For the task, see [Running a capacity trial](../../measure/capacity-trial.md)."
        ),
    ),
    command_page(
        "reference/cli/journal.md",
        Command(
            "narwhal journal",
            ROOT_PARSER,
            subcommand=("journal",),
            rules=(
                (
                    "summary",
                    "`--journal`, `--run`, and `--fleet` exclude each other. `--ttft-s` and "
                    "`--tpot-s` are positive. `--strict` exits with status 1 on malformed JSON "
                    "lines.",
                ),
                (
                    "tail",
                    "`--journal`, `--run`, and `--fleet` exclude each other. `--tail` is at least "
                    "1, `--slow-ms` is non-negative, and `--follow` rejects `--format json`.",
                ),
            ),
        ),
        description="Commands and options for narwhal journal, with types and defaults.",
        intro=(
            "`narwhal journal` summarizes and tails router request journals with two subcommands: "
            + _links("narwhal journal", "summary", "tail")
            + ". For the row schema, see [Request journal](../files/journal.md)."
        ),
    ),
    command_page(
        "reference/cli/what-if.md",
        Command(
            "narwhal what-if",
            ROOT_PARSER,
            subcommand=("what-if",),
            rules=(
                (
                    "",
                    _list(
                        "`--engines`, `--min-engines` and `--max-engines` are from 2 to 64.",
                        "`--ttft-s`, `--tpot-s` and `--rate-scale` are finite and positive. "
                        "`--router-overhead-s` and `--boot-latency-s` are finite and zero or "
                        "greater.",
                        "`--gpu-hour-usd` is finite and positive when set.",
                        "`--target-attainment` is above 0 and at most 1.",
                        "`--trace` names an existing file when set.",
                        "`--compare`, `--find-min-engines` and `--cliff` exclude each other.",
                        "With `--strategy elastic`, `--min-engines` cannot exceed `--engines` "
                        "and `--max-engines` must be at least `--engines`. `--strategy elastic` "
                        "rejects `--compare`, `--find-min-engines`, and `--cliff`.",
                        "`--fleet-out` must not exist and rejects `--compare` and `--cliff`. "
                        "`--html-out` rejects `--compare`, `--find-min-engines` and `--cliff`.",
                        "`--list-cards`, `--no-interactive`, `--format json`, "
                        "`--strategy elastic`, `--find-min-engines`, `--cliff`, `--compare`, "
                        "`--html-out` and `--fleet-out` run without opening the interactive "
                        "`Measure` screen.",
                    ),
                ),
            ),
        ),
        description=(
            "Options, types, defaults, and validation rules for narwhal what-if counterfactual "
            "fleet simulation."
        ),
        intro="\n\n".join(
            (
                "`narwhal what-if` replays recorded request traces or synthetic workload shapes "
                "against sample-verified `narwhal.profile-card` files on CPU. In an interactive "
                "terminal without batch flags, it opens the `what-if` form on the `Measure` "
                "screen in the Narwhal app. "
                "With `--no-interactive`, `--format json`, or any sweep or export option, it "
                "prints the evaluation result and exits:",
                "```bash\n"
                "narwhal what-if \\\n"
                "  --card b200-tp1-vllm-qwen4-35b-a3b-fp8 \\\n"
                "  --shape phase-shift \\\n"
                "  --engines 8 \\\n"
                "  --no-interactive\n"
                "```",
                "For interactive keyboard shortcuts, trace formats, domain warnings, and "
                "generating `narwhal-fleet.yaml`, see "
                "[Simulating fleets with what-if](../../measure/what-if.md). To export or verify "
                "a `.card.json` file, see "
                "[Exporting and sharing profile cards](../../measure/profile-cards.md).",
            )
        ),
    ),
    command_page(
        "reference/cli/narwhal-serve.md",
        Command(
            "narwhal-serve",
            "narwhal.cli:build_parser",
            rules=(
                (
                    "",
                    _list(
                        "`--port` is from 0 to 65535.",
                        "`--max-concurrent` is at least 1 and at most the `max_connections` of "
                        "the fleet file.",
                        "`--graceful-timeout` and `--shutdown-drain` are zero or greater.",
                        "`--standby-probe-interval` and `--standby-max-handoff-age` are positive. "
                        "`--standby-takeover-after` is at least 1.",
                        "`--lease-path`, `--kubernetes-lease` and `--lease-url` exclude each "
                        "other.",
                        "`--lease-witness` requires `--lease-path`.",
                        "`--standby-of` requires `--lease-path`, `--kubernetes-lease` or "
                        "`--lease-url`.",
                        "`--first-start-primary` requires `--standby-of`.",
                        "`--lease-renew-interval` is positive. `--lease-safety-margin` is zero or "
                        "greater.",
                        "`--lease-ttl` exceeds `--lease-renew-interval` plus "
                        "`--lease-safety-margin`.",
                        "With `--kubernetes-lease`, the name is a DNS subdomain name, "
                        "`--lease-ttl` is a whole number of seconds and `--lease-safety-margin` "
                        "is positive.",
                        "With `--lease-url`, the URL is `http://HOST:PORT` with no path, and "
                        "`--lease-safety-margin` is positive.",
                        "The router reads its control token from `NARWHAL_ROUTER_TOKEN`.",
                    ),
                ),
            ),
        ),
        description=(
            "Options for narwhal-serve (listener, journal, standby, lease, and resume), with "
            "types and defaults."
        ),
        intro="\n\n".join(
            (
                "`narwhal-serve` runs a router for the engines of a router fleet file. This "
                "command starts a router on port 8000 at an address that clients reach:",
                "!!! warning\n\n"
                "    Any client that can reach this address can send completion requests to the "
                "router. Bind a private network address, or place an authenticating proxy in "
                "front of the router. See "
                "[Security model](../../concepts/security.md#client-requests).",
                "```bash\n"
                "narwhal-serve --fleet fleet.json --host <router-address> --port 8000\n"
                "```",
                "The router reads its control token from `NARWHAL_ROUTER_TOKEN` and does not "
                "start without one. Without `--host`, it binds `127.0.0.1`. For the fleet file, "
                "the sidecars and the profiles that the router needs before it starts, see "
                f"{MANUAL}.",
                "At startup, the router raises its soft open-file limit as close to the hard "
                "limit as the system allows and logs the resulting limit on an "
                "`open file limit` line.",
            )
        ),
    ),
    command_page(
        "reference/cli/narwhal-engine.md",
        Command(
            "narwhal-engine",
            "narwhal.deployment.launch_engine.cli:build_parser",
            rules=(
                ("check", POD_EVIDENCE),
                (
                    "measure-cache",
                    "The launch directory must not contain `container.id`, `cache-probe.id` or "
                    "`cache-layout.json`. `measure-cache` rejects a Kubernetes or native plan.",
                ),
                ("model-dimensions", "`model-dimensions` rejects a Kubernetes or native plan."),
                (
                    "start",
                    "`--ready-seconds` is at least 1. `start` rejects a Kubernetes or native plan.",
                ),
                ("logs", "`logs` rejects a Kubernetes or native plan."),
                ("probe", "`probe` rejects a Kubernetes plan."),
                (
                    "capture-cache",
                    "`capture-cache` rejects a Kubernetes plan. It accepts a native plan only "
                    "for an engine backend that captures natively.",
                ),
                (
                    "start-shared",
                    "`--run` lists two to eight distinct launch directories. `--ready-seconds` "
                    "is at least 1. Every plan uses the `--backend` backend and the same "
                    "`shared_device` group, GPU and `device_allowance`.",
                ),
                (
                    "start-native",
                    "`--run` lists one to eight distinct launch directories for native plans "
                    "without `shared_device`, each on a separate GPU. `--ready-seconds` is at "
                    "least 1.",
                ),
            ),
        ),
        description=("The 12 narwhal-engine subcommands and their options, types, and defaults."),
        intro="\n\n".join(
            (
                "`narwhal-engine` prepares, checks and starts the engines of one host, with 12 "
                "subcommands:",
                _table(
                    ("Task", "Subcommands"),
                    ("Inspect a host", _links("narwhal-engine", "inspect-host")),
                    (
                        "Prepare a launch",
                        _links(
                            "narwhal-engine",
                            "prepare",
                            "check",
                            "measure-cache",
                            "model-dimensions",
                        ),
                    ),
                    (
                        "Manage a running engine",
                        _links(
                            "narwhal-engine",
                            "start",
                            "start-shared",
                            "start-native",
                            "logs",
                            "probe",
                            "capture-cache",
                            "stop-native",
                        ),
                    ),
                ),
                f"To start engines manually, see {MANUAL}.",
            )
        ),
    ),
    command_page(
        "reference/cli/narwhal-check.md",
        Command(
            "narwhal-check",
            "narwhal.diagnostics.check.cli:build_parser",
            rules=(
                (
                    "",
                    _list(
                        "`--fleet` is required unless `--print-example-config` or "
                        "`--print-contract-versions` is given.",
                        "`--calibrate-first-token` requires `--input-tokens`, "
                        "`--observation-timeout-s` and `--calibration-out`.",
                        "`--calibrate-first-token` rejects `--evidence-out`, `--verify-evidence`, "
                        "`--ring`, `--no-kv` and a `--repeats` other than 1.",
                        "`--input-tokens`, `--calibration-out`, `--calibration-base`, "
                        "`--calibration-builds-into`, `--pairs-with`, `--router-url`, "
                        "`--observation-timeout-s` and a `--samples` other than 10 require "
                        "`--calibrate-first-token`.",
                        "`--calibration-builds-into` names an existing first-token calibration "
                        "file.",
                        "`--input-tokens` lists distinct positive counts. `--samples` is at "
                        "least 1.",
                        "`--observation-timeout-s` is above `engine.first_token_timeout_s` and at "
                        "most `serving.request_timeout_s`.",
                        "`--router-url` is an `http://` or `https://` URL. `--pairs-with` is an "
                        "engine of the fleet file.",
                        "`--evidence-out` rejects `--ring`, `--no-kv` and `--verify-evidence`, "
                        "and requires `engine_contract` in the fleet file.",
                        "`--verify-evidence` rejects `--metrics-url`.",
                        "`--calibration-out` and `--evidence-out` name paths that do not exist.",
                    ),
                ),
            ),
        ),
        description=("Options, types, defaults, and preflight gate definitions for narwhal-check."),
        intro="\n\n".join(
            (
                "`narwhal-check` runs in one of three modes on the running engines of a fleet. "
                "The options select the mode:",
                _table(
                    ("Mode", "Select with", "Result"),
                    (
                        "Preflight",
                        "`--fleet` without the other mode flags. `--ring`, `--no-kv`, and "
                        "`--repeats` narrow or repeat the KV probes.",
                        "Runs the [gates](#gates) and prints each check. With `--evidence-out`, "
                        "also writes the directed KV evidence file.",
                    ),
                    (
                        "First-token calibration",
                        "`--calibrate-first-token` with `--input-tokens`, "
                        "`--observation-timeout-s` and `--calibration-out`.",
                        "Measures the first-token time of every directed engine pair and writes "
                        "the calibration file.",
                    ),
                    (
                        "Evidence verification",
                        "`--verify-evidence`.",
                        "Checks a saved directed KV evidence file against the current fleet, "
                        "profiles and engine processes.",
                    ),
                ),
                "`--print-example-config` and `--print-contract-versions` print a document and "
                "exit without a fleet.",
                "The exit status distinguishes a failed gate from invalid or missing input. A "
                "failed gate, an evidence problem or an incomplete calibration exits with status "
                "1, and so does a skipped gate with `--evidence-out`. A missing or conflicting "
                "option exits with status 2 and a usage message, before any engine is contacted. A "
                "fleet file that does not load or an option value the fleet rejects also exits "
                "with status 2. An I/O or HTTP error during the checks exits with status 1. For "
                "the procedure, see [Running preflight and "
                "calibration](../../measure/preflight.md).",
            )
        ),
        sections=(("Gates", GATES),),
    ),
    command_page(
        "reference/cli/narwhal-profile.md",
        Command(
            "narwhal-profile",
            "narwhal.profiling.probe.cli:build_parser",
            rules=(
                (
                    "",
                    _list(
                        "A live sweep is a run without `--merge`, `--refit-samples`, "
                        "`--copy-from`, `--export-card` and `--verify-card`. The other modes "
                        "reject `--observation-timeout-s`, `--router-url`, `--no-router` and "
                        "`--metrics-url`.",
                        "`--router-url` and `--no-router` exclude each other. `--router-url` is "
                        "an `http://` or `https://` URL.",
                        "A live sweep with `--only` on a connector that switches engine roles "
                        "requires `--router-url` or `--no-router`.",
                        "`--observation-timeout-s` is finite and positive.",
                        "A live sweep rejects `--out` with `--overwrite`. Without `--overwrite`, "
                        "the profile store and its sidecar must not exist.",
                        "`--copy-from` requires `--out` and exactly one `--only`, and rejects "
                        "`--merge`, `--refit-samples` and `--overwrite`.",
                        "`--merge` requires `--out` and rejects `--refit-samples`, `--only` and "
                        "`--overwrite`.",
                        "`--refit-samples` requires `--out` and rejects `--only`.",
                        "`--export-card` takes at most one `--only` engine and rejects `--out`, "
                        "`--overwrite`, `--limits`, `--colocated`, `--merge`, `--refit-samples` "
                        "and `--copy-from`. `--model`, `--gpu-model`, `--gpu-memory-gib`, "
                        "`--driver-version` and `--kv-bytes-per-token` require `--export-card`.",
                        "`--verify-card` runs on CPU without `--fleet` and rejects profiling and "
                        "export options.",
                        "The profile store and its sidecar must be other files than the fleet "
                        "file.",
                        "`--prefill-lens`, `--decode-input-lens`, `--decode-concurrency`, "
                        "`--cached-prefix-lens` and `--cached-suffix-lens` are lists of positive "
                        "integers.",
                        "`--prefill-lens` has at least three distinct values. "
                        "`--decode-input-lens` and `--decode-concurrency` have at least two "
                        "distinct values each.",
                        "`--cached-prefix-lens` and `--cached-suffix-lens` have at least two "
                        "distinct values each and produce at least five prefix and suffix cases.",
                        "`--decode-tokens` and `--prefill-repeats` are at least 3. "
                        "`--decode-repeats` is at least 1. `--warmup-requests` is zero or "
                        "greater.",
                        "`--colocated` requires the five `--neighbour-*` options, each finite and "
                        "positive. The `--neighbour-*` options require `--colocated`.",
                    ),
                ),
            ),
        ),
        description="Options, types, defaults, and exclusions for narwhal-profile.",
        intro="\n\n".join(
            (
                "`narwhal-profile` measures the prefill and decode curves of running engines. "
                "It can also refit, merge or copy saved profiles into a new profile store. The "
                "options select the operation:",
                _table(
                    ("Operation", "Select with", "Input", "Output"),
                    (
                        "Live sweep",
                        "None of `--refit-samples`, `--merge`, `--copy-from`, `--export-card` "
                        "and `--verify-card`.",
                        "The running engines of the fleet file, or the engines selected with "
                        "`--only`.",
                        "The profile store at `profiles.path` of the fleet file, or at `--out`.",
                    ),
                    (
                        "Refit",
                        "`--refit-samples` and `--out`.",
                        "A sample sidecar that covers every engine of the fleet. The command "
                        "sends no requests to the engines.",
                        "The store at `--out`, with new prefill curves and the same decode fits.",
                    ),
                    (
                        "Merge",
                        "`--merge`, repeated for each store, and `--out`.",
                        "Measured profile stores, each with its sample sidecar. Together they "
                        "cover every engine of the fleet.",
                        "The store at `--out`, without the rows of engines outside the fleet.",
                    ),
                    (
                        "Copy",
                        "`--copy-from`, one `--only` and `--out`.",
                        "The measured profile of the `--copy-from` engine at `profiles.path`.",
                        "The store at `--out`, with the copy for the `--only` engine.",
                    ),
                    (
                        "Export card",
                        "`--export-card` and optional `--only`.",
                        "One measured, non-colocated profile at `profiles.path` and its sample "
                        "sidecar.",
                        "The redacted, verified `narwhal.profile-card` file at `--export-card`.",
                    ),
                    (
                        "Verify card",
                        "`--verify-card`.",
                        "A `narwhal.profile-card` file. No fleet file or GPU is needed.",
                        "Exit status `0` when sample refits and roofline bounds pass.",
                    ),
                ),
                "Each operation also writes a sample sidecar beside the store, at the same path "
                "with the suffix `.samples.json`. For the procedure, see "
                "[Profiling engines](../../measure/profiling.md).",
            )
        ),
    ),
    command_page(
        "reference/cli/narwhal-attest.md",
        Command(
            "narwhal-attest",
            "narwhal.engines.attestation_server:build_parser",
            rules=(
                (
                    "",
                    _list(
                        "`--port` is from 0 to 65535.",
                        "`--engine-container`, `--engine-pid` and `--engine-pod-container` "
                        "exclude each other.",
                        "A backend whose engine does not report its process start requires one "
                        "of `--engine-container`, `--engine-pid` and `--engine-pod-container`.",
                        "`--kv-events` requires `--model`.",
                        "`--kv-events-replay` is required when `--kv-events` is a `tcp://` "
                        "endpoint and rejected otherwise.",
                        "`--residency-state` requires `--kv-events`.",
                        "`--hca` is `DEVICE:PORT`, with a port from 1 to 999.",
                        "`--hca-host` requires `--hca` and is not blank.",
                        "`--pod` is `NAMESPACE/NAME`.",
                        "The variable in `--engine-key-env` is set and not empty.",
                    ),
                ),
            ),
        ),
        description="Options, types, and defaults for the narwhal-attest sidecar.",
        intro="\n\n".join(
            (
                "`narwhal-attest` is the sidecar of one engine process. It serves the "
                "attestation of that process to the router, so a fleet runs one sidecar for "
                "each engine. A sidecar starts from these inputs:",
                _list(
                    "`--document` is the attestation document of the engine.",
                    "`--engine-base` is the engine's HTTP API, and `--engine-key-env` is the "
                    "variable with its API key when the engine requires one.",
                    "`--engine-container`, `--engine-pid` or `--engine-pod-container` "
                    "identifies the engine process. A backend whose engine does not report its "
                    "process start requires one of them.",
                    "`--kv-events` with `--model` turns on the residency routes, and `--hca` "
                    "turns on the counter route of the host channel adapter (HCA).",
                ),
                "For the routes and their responses, see "
                "[Attestation sidecar routes](../http-api/sidecar.md). To start a sidecar by "
                f"hand, see {MANUAL}.",
            )
        ),
    ),
    command_page(
        "reference/cli/narwhal-witness.md",
        Command(
            "narwhal-witness",
            "narwhal.runtime.witness:build_parser",
            rules=(
                (
                    "",
                    "`--port` is from 0 to 65535. `--max-ttl` is finite and positive. The witness "
                    "reads the router control token from `NARWHAL_ROUTER_TOKEN`.",
                ),
            ),
        ),
        description="Options, types, and defaults for narwhal-witness.",
        intro="\n\n".join(
            (
                "`narwhal-witness` stores the lease through which a pair of routers elects its "
                "primary. The two routers started with `narwhal-serve --lease-url` set to the "
                "witness acquire, renew and release the lease here, and the router that holds it "
                "is the primary. The witness stores the lease in the `--state` file on local "
                "disk and writes the file before it responds to each grant and release.",
                "The options set the listener, the state file and the longest lease. For the "
                "lease routes, their signed headers and their status codes, see "
                "[Witness routes](../http-api/witness.md). For the takeover, see "
                "[Router lease and failover](../../concepts/router-failover.md).",
            )
        ),
    ),
    Page(
        path="reference/cli/modules.md",
        title="Module commands",
        description=("Commands, options, types, and defaults for python -m entry points."),
        intro="\n\n".join(
            (
                "Eleven commands run as `python -m <module>` without an installed executable. An "
                "operator runs four of them:",
                _list(
                    "`narwhal.deployment.load_trial` prepares and runs the capacity trial.",
                    "`narwhal.observability.stack.start.cli` starts the monitoring stack, and "
                    "`narwhal.observability.stack.make_targets` writes its Prometheus target "
                    "files.",
                    "`narwhal.deployment.attestation_contract.cli` captures, serves and "
                    "verifies the attestation of an engine.",
                ),
                "`narwhal deploy run` also runs `narwhal.deployment.load_trial`, "
                "`narwhal.observability.stack.start.cli` and "
                "`narwhal.deployment.attestation_contract.cli`. Narwhal invokes the other "
                "seven, and their sections follow the four above:",
                _list(
                    "`narwhal.gateway.cli` is the endpoint picker that the Helm chart runs.",
                    "`narwhal.deployment.kubernetes_controller` is the fleet controller that "
                    "the Helm chart runs, and `narwhal.deployment.kubernetes_gate` wraps the "
                    "command for each controller gate Job that returns files.",
                    "`narwhal.deployment.host_http` has the HTTP checks that `narwhal deploy "
                    "run` runs from the host image.",
                    "`narwhal.backends.vllm.runtime`, `narwhal.backends.sglang.runtime` and "
                    "`narwhal.backends.trtllm.runtime` run inside the engine images. Each "
                    "subcommand whose name starts with `_` is an image check or capture that "
                    "Narwhal invokes.",
                ),
            )
        ),
        commands=(
            Command(
                "python -m narwhal.deployment.load_trial",
                "narwhal.deployment.load_trial:build_parser",
                intro=(
                    "For the task, see "
                    "[Running a capacity trial](../../measure/capacity-trial.md). For the files, "
                    "see [Capacity trial files](../files/capacity-trial.md)."
                ),
                rules=(
                    (
                        "",
                        _list(
                            "`run` requires `--workload`.",
                            "`--input-tokens`, `--rate`, `--requests`, `--ttft`, `--tpot`, "
                            "`--timeout`, `--max-inflight` and `--max-lag` are finite and "
                            "positive.",
                            "`--attainment` is above 0 and at most 1. `--output-tokens` is at "
                            "least 1.",
                            "`--seed`, `--families` and `--run-seed` are zero or greater.",
                            "Pass `--prefix-tokens` and `--families` together. "
                            "`--prefix-tokens` is at least 1 and less than `--input-tokens`.",
                            "`--base` and `--state-base` are `http` or `https` URLs without "
                            "credentials, a query or a fragment.",
                            "`--state-base` and `--state-socket` exclude each other.",
                            "The variable in `--api-key-env` is set and not empty.",
                            "`--out` must not exist.",
                            "`run` rejects a `--run-seed` other than 0 for a workload that is not "
                            "shared-prefix, and a workload whose model differs from "
                            "`--expected-model`.",
                        ),
                    ),
                ),
            ),
            Command(
                "python -m narwhal.observability.stack.start.cli",
                "narwhal.observability.stack.start.cli:build_parser",
                intro=(
                    f"For the task, see {MONITORING}. For the variables, see "
                    "[Environment variables](../configuration/environment.md)."
                ),
                rules=(
                    (
                        "",
                        _list(
                            "`--ready-timeout` is positive.",
                            "The command needs `--router-url` or `NARWHAL_ROUTER_URL`.",
                            ROUTER_ORIGINS,
                            "`--router-url`, `--targets-url`, `--sidecar-url` and `--witness-url` "
                            "are `http` origins with an explicit host and port and without "
                            "credentials, a path, a query or a fragment.",
                            "`--fleet-name` contains lowercase letters, digits, `.`, `_` or `-`, "
                            "starts with a letter or digit and has at most 63 characters.",
                            "`--alertmanager-url` is `http(s)://HOST:PORT` with an optional path "
                            "and without credentials or a query.",
                            "`NARWHAL_TARGETS_URL`, `NARWHAL_WITNESS_URL`, `NARWHAL_FLEET_NAME` "
                            "and `NARWHAL_ALERTMANAGER_URL` set the defaults of `--targets-url`, "
                            "`--witness-url`, `--fleet-name` and `--alertmanager-url`. The table "
                            "shows the defaults with those variables unset.",
                        ),
                    ),
                ),
            ),
            Command(
                "python -m narwhal.observability.stack.make_targets",
                "narwhal.observability.stack.make_targets:build_parser",
                intro=(
                    "No Narwhal command runs this module. "
                    "`narwhal.observability.stack.start.cli` writes the same target files when "
                    f"it starts the stack. For the monitoring setup, see {MONITORING}."
                ),
                rules=(
                    (
                        "",
                        _list(
                            "The command needs `--router-url` or `NARWHAL_ROUTER_URL`.",
                            ROUTER_ORIGINS,
                            "Sidecar origins and GPU UUIDs must be distinct.",
                            "`--router-url`, `--targets-url`, `--sidecar-url`, `--witness-url`, "
                            "and `--engine-gpu` exporters are `http` origins with a non-zero port "
                            "and no path, query, fragment, or credentials.",
                            "`NARWHAL_TARGETS_URL` and `NARWHAL_WITNESS_URL` set the defaults for "
                            "`--targets-url` and `--witness-url`. The table shows the defaults "
                            "with those variables unset.",
                        ),
                    ),
                ),
            ),
            Command(
                "python -m narwhal.deployment.attestation_contract.cli",
                "narwhal.deployment.attestation_contract.cli:build_parser",
                intro=(
                    f"For the task, see {MANUAL}. For the mechanism, see "
                    "[Engine attestation](../../concepts/attestation.md)."
                ),
                rules=(
                    (
                        "capture",
                        POD_EVIDENCE + " `capture` rejects `--representative-layout` for a "
                        "backend that registers no cache layout.",
                    ),
                    ("serve", POD_EVIDENCE),
                    ("verify", POD_EVIDENCE),
                    ("finalize-fleet", "`--fleet` must not be a symbolic link."),
                ),
            ),
            Command(
                "python -m narwhal.gateway.cli",
                "narwhal.gateway.cli:parser",
                intro=(
                    "The Helm chart runs this command in the endpoint picker Deployment. For "
                    "the task, see [Gateway API and Istio](../../integrations/gateway.md)."
                ),
                rules=(
                    (
                        "",
                        "`--router-port`, `--grpc-port` and `--metrics-port` are from 1 to 65535. "
                        "`--lease-safety-margin`, `--hold-seconds` and `--grace` are finite and "
                        "zero or greater. The `--pod` names are distinct.",
                    ),
                ),
            ),
            Command(
                "python -m narwhal.deployment.kubernetes_controller",
                "narwhal.deployment.kubernetes_controller:build_parser",
                intro=(
                    "The Helm chart runs this command in the controller Deployment. For the "
                    "mechanism, see "
                    "[Kubernetes controller](../../concepts/kubernetes-controller.md). For the "
                    "installation, see [Helm chart installation](../../deploy/helm-chart.md)."
                ),
                rules=(("", "`NARWHAL_POD_NAME` must be set to the name of the pod."),),
            ),
            Command(
                "python -m narwhal.deployment.kubernetes_gate",
                "narwhal.deployment.kubernetes_gate:build_parser",
                intro=(
                    "The controller runs this command in each gate Job that returns files. For "
                    "the mechanism, see "
                    "[Kubernetes controller](../../concepts/kubernetes-controller.md)."
                ),
                rules=(
                    (
                        "run",
                        "A gate command is required after the options, with or without a leading "
                        "`--`. `run` unpacks the inputs only when both `--inputs` and `--into` "
                        "are given. `run` rejects an archive entry with an absolute path, a `..` "
                        "part or a type other than file or directory.",
                    ),
                ),
            ),
            Command(
                "python -m narwhal.deployment.host_http",
                "narwhal.deployment.host_http:build_parser",
                intro=(
                    "`narwhal deploy run` runs these checks from the host image. For the task, "
                    "see [Deploying to SSH hosts](../../deploy/ssh.md). For the stages, see "
                    "[Deployment stages](../stages.md)."
                ),
            ),
            Command(
                "python -m narwhal.backends.vllm.runtime",
                "narwhal.backends.vllm.runtime:build_parser",
                intro=(
                    "Narwhal runs the file inside the vLLM engine image and invokes both "
                    f"subcommands there. For the backends, see {BACKENDS}."
                ),
            ),
            Command(
                "python -m narwhal.backends.sglang.runtime",
                "narwhal.backends.sglang.runtime:build_parser",
                intro=(
                    "Narwhal runs the file inside the SGLang engine image. For the backends, see "
                    f"{BACKENDS}."
                ),
                rules=(
                    (
                        "",
                        "`serve` is a command outside the parser. Every argument after `serve` "
                        "goes to the SGLang server, and `NARWHAL_SGLANG_BOOTSTRAP_PORT` must be "
                        "set.",
                    ),
                    ("_check", ENGINE_CHECK),
                ),
            ),
            Command(
                "python -m narwhal.backends.trtllm.runtime",
                "narwhal.backends.trtllm.runtime:build_parser",
                intro=(
                    "Narwhal runs the file inside the TensorRT-LLM engine image. For the "
                    f"backends, see {BACKENDS}."
                ),
                rules=(
                    (
                        "",
                        "`serve` is a command outside the parser. Every argument after `serve` "
                        "goes to `trtllm-serve`, which must be on the `PATH`.",
                    ),
                    ("_check", ENGINE_CHECK),
                ),
            ),
        ),
    ),
)
