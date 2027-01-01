"""CLI parser and action dispatch for `narwhal deploy`."""

from __future__ import annotations

import argparse
import ipaddress
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .. import command_results as results
from ..cli_support import documentation, failure, positive_seconds
from ..dev import target as local_target
from ..dev.deploy_commands import local_command
from ..terminal.confirm import add_yes_argument
from . import remote, target_infer
from .capacity import fabric
from .kubernetes import cli as kubernetes_cli
from .kubernetes.commands import CLUSTER_COMMANDS
from .kubernetes.graph import KUBERNETES_GRAPH
from .kubernetes.target import deployment as kubernetes_target
from .pipeline import action_env, run_record, supervision
from .pipeline.action_env import ATTACH_ACTIONS
from .pipeline.command_rows import RUNS, default_run, invalid
from .pipeline.commands import RemoteError, RemoteTimeout
from .pipeline.deploy_graph import DEPLOY_GRAPH, TRIAL_STAGE
from .pipeline.run_record import RunLocked
from .pipeline.runner.contract import HelpersSurvived
from .pipeline.runner.run import stale_notice
from .spec import deploy_init, release_manifest
from .spec.fleet_resource import identity as fleet_resource
from .ssh import commands as ssh_commands
from .ssh import rollout as ssh_rollout
from .ssh.commands import (
    STAGE_COMMANDS,
    access_command,
    cache_groups_command,
    check_signature,
    check_trial,
    discover_command,
    fabric_command,
    first_run,
    fleet_hosts,
    init_command,
    shell_command,
    transfer_measure_command,
    tunnel_command,
)
from .ssh.target import deployment as stage_run

RUN_STAGES = DEPLOY_GRAPH.order()[: DEPLOY_GRAPH.order().index(TRIAL_STAGE) + 1] + tuple(
    stage for stage in KUBERNETES_GRAPH.order() if stage not in DEPLOY_GRAPH.stages
)

ROUTER_PAIR_HELP = (
    "add a standby router, HAProxy, and the lease witness (requires 3 or more hosts). "
    "Places HAProxy and the witness on the first host in --hosts without GPUs, or on the third "
    "host when every host has GPUs"
)

DESCRIPTIONS = {
    "init": "Write a NarwhalFleet file for SSH hosts, Kubernetes, or this workstation. With "
    "--target ssh, pull the release's host image on each host and inspect the host from it. "
    "Read the model's config.json and checkpoint digest there. Fetch a hf:// or s3:// model "
    "once to learn its digest. Write a secrets file beside the fleet file with a generated "
    "router token, and with an engine key when --engine-key is set. With --target kubernetes, "
    "write a validated cluster NarwhalFleet manifest. With --target local, write a fleet file "
    "that names a dev template into the run directory, and download the engine build, model "
    "and tokenizer files that the template pins.",
    "plan": "Check the deployment inputs and print whether run would run or skip each stage, "
    "and why. On SSH hosts, also check the Docker daemon and the listening ports of each "
    "host.",
    "run": "Deploy the fleet of a fleet file by running each stage whose recorded result is not "
    "current. Stop at the first stage that fails. On SSH hosts with no fleet file, "
    "write one first from --hosts, --known-hosts and --model, as init does, and check "
    "each host as plan does. With --trial, also run the capacity trial. With --target "
    "kubernetes, apply the NarwhalFleet and follow its controller until the fleet is "
    "ready.",
    "status": "Print the state and evidence of each stage from the run record and check "
    "whether each process that the run started still runs.",
    "down": "Stop the monitoring stack, load balancer, routers, sidecars and engines that the "
    "run started. On SSH hosts, stop each one only while its recorded identity still "
    "matches, and print each as stopped or not running.",
    "roll": "Upgrade a running SSH or Kubernetes fleet across spec.engines.image or spec.release "
    "changes while serving. Rolls engines or sidecars one at a time, then upgrades any router pair "
    "standby-first and updates HAProxy.",
    "discover": "Inspect GPUs, the engine image, and the checkpoint on every host in the "
    "fleet file using each host's pinned host key. Writes the host inventory, launch records, "
    "fleet.json, and deployment.env.",
    "access": "Log in once to each host of the inventory with its pinned host key and record "
    "its hostname in a private log.",
    "transfer-measure": "Measure the KV handoffs of every engine whose backend sizes its "
    "fabric budget from them. Measure each handoff to the next idle engine with the same "
    "launch inputs.",
    "cache-groups": "Group the engine roles of the launch records into cache-equivalence "
    "groups and write cache-groups.json. The groups follow image, model, allocation, runtime "
    "and transport, and the captured cache layout or measured KV handoff of each engine.",
    "fabric": "Size the KV budget of each cache group and qualify every directed edge between "
    "engine hosts against it with iperf3 or ib_write_bw. With --retained, reuse each sample "
    "whose link record is unchanged.",
    "shell": "Open an interactive shell on the host of a role. When the run directory holds a "
    "run record, open the shell in the host image, in the deployment directory of the run, "
    "with the role environment loaded.",
    "tunnel": "Forward loopback ports of the workstation to the host of a role until interrupted.",
    "logs": "Stream redacted logs from deployment stages, remote containers, or Kubernetes pods.",
}
FILE_ACTIONS = tuple(name for name in DESCRIPTIONS if name not in ("init", "cache-groups"))
STAGE_ACTIONS = ("plan", "run", "status", "down")
RECORDED_ACTIONS = ("transfer-measure", "fabric", "cache-groups")
LOCAL_RUN = local_target.DEFAULT_RUN
LOCAL_FLEET = local_target.FLEET_FILE


def forward_ports(value: str) -> tuple[int, int]:
    """Parse local and remote ports from `LOCAL_PORT:REMOTE_PORT`."""
    if not re.fullmatch(r"[0-9]{1,5}:[0-9]{1,5}", value):
        raise argparse.ArgumentTypeError("Use LOCAL_PORT:REMOTE_PORT")
    local, remote = map(int, value.split(":"))
    if not all(1 <= port <= 65535 for port in (local, remote)):
        raise argparse.ArgumentTypeError("Ports must be between 1 and 65535")
    return local, remote


def _concurrency(value: str) -> int:
    try:
        count = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Use a whole number of instances") from None
    if count < 1:
        raise argparse.ArgumentTypeError("Use at least 1")
    return count


def _gpus_per_engine(value: str) -> int:
    try:
        count = int(value)
    except ValueError:
        count = 0
    if count < 1:
        raise argparse.ArgumentTypeError(f"{value!r}: give a whole number of GPUs, 1 or more")
    return count


def _node_role_arg(value: str) -> tuple[int, str]:
    try:
        return deploy_init.parse_node_role(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def _node_pin_arg(value: str) -> int:
    try:
        return deploy_init.parse_engine_ordinal(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def role_file(value: str) -> tuple[str, Path]:
    """Parse an engine role and file path from `ROLE=PATH`."""
    role, separator, path = value.partition("=")
    if not separator or not re.fullmatch(r"engine-[1-9][0-9]*", role) or not path:
        raise argparse.ArgumentTypeError("Use ROLE=PATH with an engine-<n> role")
    return role, Path(path)


def add_commands(commands: Any) -> None:
    """Register `narwhal deploy` and its action subcommands on `commands`."""
    deploy = commands.add_parser(
        "deploy",
        help="Deploy a fleet to SSH hosts, Kubernetes, or this workstation",
        description="Deploy and manage a fleet on SSH hosts, Kubernetes, or this workstation.",
        epilog=documentation("reference/cli/deploy.md"),
    )
    actions = deploy.add_subparsers(dest="action", required=True)
    for name, description in DESCRIPTIONS.items():
        action = actions.add_parser(name, help=description, description=description)
        if name not in ("shell", "tunnel"):
            results.add_format(action)
        if name == "init":
            _init_options(action)
            continue
        if name in FILE_ACTIONS:
            if name in ATTACH_ACTIONS:
                default = (
                    ". Applies on SSH hosts and with --target kubernetes (default: "
                    f"{deploy_init.FLEET_FILE} on SSH hosts, the fleet of --namespace with "
                    "--target kubernetes)"
                )
            elif name in STAGE_ACTIONS:
                default = (
                    f" (default: {deploy_init.FLEET_FILE}, or {LOCAL_FLEET} in the run "
                    "directory with --target local)"
                )
            elif name == "tunnel":
                default = f" (default: {deploy_init.FLEET_FILE} when it exists)"
            else:
                default = f" (default: {deploy_init.FLEET_FILE})"
            action.add_argument(
                "--fleet",
                type=Path,
                metavar="FILE",
                help=f"fleet file, a {fleet_resource.KIND} manifest in YAML" + default,
            )
        if name in ATTACH_ACTIONS:
            action.add_argument(
                "--namespace",
                metavar="NAME",
                help="Kubernetes namespace for the fleet with --target kubernetes "
                "(default: namespace recorded in --run)",
            )
        if name not in ("plan", "run", "status", "down", "roll", "logs", *RECORDED_ACTIONS):
            action.add_argument(
                "--config",
                type=Path,
                default=Path("config"),
                metavar="DIR",
                help="directory where discover writes hosts.local.json, fleet.json, "
                "engine-launch.local.json, and deployment.env (default: %(default)s)",
            )
        if name == "logs":
            action.add_argument(
                "--target",
                choices=("ssh", "kubernetes", "local"),
                default=None,
                help="deployment target: ssh, kubernetes, or local "
                "(default: workspace target, or ssh)",
            )
            action.add_argument(
                "--namespace",
                metavar="NAME",
                help="Kubernetes namespace for the fleet",
            )
            action.add_argument(
                "--run",
                type=Path,
                help="run directory for the logs to read",
            )
            selector = action.add_mutually_exclusive_group()
            selector.add_argument(
                "--stage",
                metavar="STAGE",
                help="deployment stage whose logs to read",
            )
            selector.add_argument(
                "--role",
                metavar="ROLE",
                help="fleet role whose logs to read",
            )
            action.add_argument(
                "--tail",
                type=_concurrency,
                default=50,
                metavar="N",
                help="number of trailing log lines to print (default: %(default)s)",
            )
            action.add_argument(
                "--follow",
                action="store_true",
                help="stream appended log lines until interrupted",
            )
            continue
        if name in ("plan", "run", "status", "down", "roll"):
            if name == "roll":
                action.add_argument(
                    "--run",
                    type=Path,
                    help="run directory for the deployment "
                    f"(default: {RUNS}/NAME from spec.ssh.monitoring.fleetName or "
                    "metadata.namespace)",
                )
                action.add_argument(
                    "--target",
                    choices=("ssh", "kubernetes", "local"),
                    default=None,
                    help="deployment target: ssh, kubernetes, or local "
                    "(default: workspace target, or ssh)",
                )
            else:
                action.add_argument(
                    "--run",
                    type=Path,
                    help="directory for the run record, which deploy run creates. "
                    f"Defaults to {RUNS}/NAME (from spec.ssh.monitoring.fleetName or "
                    f"metadata.namespace), or {LOCAL_RUN} for --target local",
                )
                action.add_argument(
                    "--target",
                    choices=("ssh", "kubernetes", "local"),
                    default=None,
                    help="deployment target: ssh, kubernetes, or local "
                    "(default: workspace target, or ssh)",
                )
            if name == "roll":
                action.add_argument(
                    "--deadline",
                    type=positive_seconds,
                    metavar="SECONDS",
                    help="drain deadline in seconds per engine or calibration peer "
                    f"(default: {ssh_rollout.DEFAULT_DEADLINE_S:g})",
                )
                action.add_argument(
                    "--timeout",
                    type=positive_seconds,
                    metavar="SECONDS",
                    help="timeout in seconds for each router request, drain wait, or Kubernetes "
                    f"reconciliation follow (default: {ssh_rollout.DEFAULT_TIMEOUT_S:g})",
                )
                action.add_argument(
                    "--stop-after",
                    type=int,
                    metavar="N",
                    help="number of engines to upgrade before pausing without promotion, "
                    "at least 2",
                )
                action.add_argument(
                    "--allow-outage",
                    action="store_true",
                    help="accept the serving outage when upgrading the sole router of a "
                    "single-router SSH fleet",
                )
                roll_release = action.add_mutually_exclusive_group()
                roll_release.add_argument(
                    "--release",
                    metavar="VERSION",
                    help="Narwhal version whose release manifest to fetch from GitHub over "
                    "HTTPS, matching spec.release.version (default: spec.release.version)",
                )
                roll_release.add_argument(
                    "--release-manifest",
                    type=Path,
                    metavar="FILE",
                    help=f"local {release_manifest.FILE_NAME} file matching "
                    "spec.release.manifestSha256. On SSH hosts, cosign checks its signature "
                    "against FILE.sigstore.json",
                )
                action.add_argument(
                    "--skip-signature-check",
                    action="store_true",
                    help="skip the cosign signature check on --release-manifest for SSH hosts "
                    "and print a warning",
                )
                continue
            if name == "run":
                action.add_argument(
                    "--alongside",
                    action="store_true",
                    help="run this local fleet alongside an active local fleet "
                    "(requires --target local)",
                )
                _first_run_options(action)
            if name in ("run", "down"):
                waits, seconds = (
                    ("run follows the fleet until it is ready", kubernetes_cli.FOLLOW_SECONDS)
                    if name == "run"
                    else ("down waits for the fleet to stop", kubernetes_cli.STOP_SECONDS)
                )
                action.add_argument(
                    "--timeout",
                    type=positive_seconds,
                    metavar="SECONDS",
                    help=f"time limit in seconds while {waits} on --target kubernetes "
                    f"(default: {seconds})",
                )
            if name == "down":
                action.add_argument(
                    "--concurrency",
                    type=_concurrency,
                    metavar="N",
                    help="maximum processes of one kind that down stops in parallel on SSH hosts "
                    f"(default: {stage_run.CONCURRENCY})",
                )
                action.add_argument(
                    "--delete",
                    action="store_true",
                    help="delete the NarwhalFleet resource on --target kubernetes, or delete "
                    "the run directory, downloads, and logs on --target local",
                )
                add_yes_argument(action)
            if name == "plan":
                action.add_argument(
                    "--model",
                    metavar="PATH",
                    help="local model directory or config.json for TTFT budget checks "
                    "(default: cached or first-host config.json on SSH)",
                )
            if name in ("plan", "run"):
                release = action.add_mutually_exclusive_group()
                release.add_argument(
                    "--release",
                    metavar="VERSION",
                    help="Narwhal version whose release manifest to fetch from GitHub over "
                    "HTTPS, matching spec.release.version (default: spec.release.version)",
                )
                release.add_argument(
                    "--release-manifest",
                    type=Path,
                    metavar="FILE",
                    help=f"local {release_manifest.FILE_NAME} file matching "
                    "spec.release.manifestSha256. On SSH hosts, cosign checks its signature "
                    "against FILE.sigstore.json",
                )
                action.add_argument(
                    "--skip-signature-check",
                    action="store_true",
                    help="skip the cosign signature check on --release-manifest for SSH hosts "
                    "and print a warning",
                )
                action.add_argument(
                    "--until",
                    choices=RUN_STAGES,
                    metavar="STAGE",
                    help=f"last stage to run (default: {stage_run.LAST_STAGE}, "
                    f"{TRIAL_STAGE} with --trial, or "
                    f"{kubernetes_target.LAST_STAGE} with --target kubernetes)",
                )
                action.add_argument(
                    "--trial",
                    type=Path,
                    metavar="TRIAL",
                    help="narwhal.capacity-trial file to run after the monitoring stage on SSH "
                    "hosts",
                )
                action.add_argument(
                    "--concurrency",
                    type=_concurrency,
                    metavar="N",
                    help="parallel instances per concurrent stage and live check on SSH hosts "
                    f"(default: {stage_run.CONCURRENCY})",
                )
                action.add_argument(
                    "--reuse-from",
                    metavar="RUN",
                    help="prior run directory on SSH, or prior fleet UID from "
                    "status.previousRuns on Kubernetes "
                    f"(sets {fleet_resource.KIND} spec.reuseFrom). "
                    "The run copies profiles and calibration when all their inputs match",
                )
            continue
        if name not in ("discover", *RECORDED_ACTIONS):
            action.add_argument(
                "--hosts",
                type=Path,
                help="host inventory file (default: hosts.local.json in --config)",
            )
        if name in ("discover", "transfer-measure", "fabric"):
            action.add_argument(
                "--out",
                type=Path,
                required=True,
                help="new private output directory that the command creates",
            )
        if name == "cache-groups":
            action.add_argument(
                "--out",
                type=Path,
                required=True,
                help="evidence directory for cache-groups.json, "
                "which the command creates if absent",
            )
            action.add_argument(
                "--run",
                type=Path,
                required=True,
                help="run directory where the roles stage wrote the launch records",
            )
            action.add_argument(
                "--cache-layout",
                type=role_file,
                action="append",
                default=[],
                metavar="ROLE=PATH",
                help="captured cache-layout.json path for one engine role. Repeat for each "
                "engine that captures a cache layout",
            )
            action.add_argument(
                "--transfer-record",
                type=role_file,
                action="append",
                default=[],
                metavar="ROLE=PATH",
                help="measured transfer.json path for one engine role. Repeat for each engine "
                "with measured KV handoffs",
            )
        if name in ("transfer-measure", "fabric"):
            action.add_argument(
                "--run",
                type=Path,
                help="run directory where the roles stage passed on every host "
                f"(default: {RUNS}/NAME from spec.ssh.monitoring.fleetName)",
            )
        if name == "fabric":
            action.add_argument(
                "--groups",
                type=Path,
                required=True,
                help="cache-groups.json file that cache-groups wrote from this run's launch "
                "records",
            )
            action.add_argument(
                "--retained",
                type=Path,
                help="prior fabric output directory whose samples fabric reuses when link "
                "records match",
            )
        if name == "shell":
            action.add_argument(
                "--role",
                required=True,
                help="role whose host to open, such as router or engine-1",
            )
            action.add_argument(
                "--run",
                type=Path,
                help="run directory where the roles stage passed "
                f"(default: fleet directory under {RUNS} when run.json exists). "
                "With --run, shell opens inside the host image and loads the role environment",
            )
        if name == "tunnel":
            action.add_argument(
                "--target",
                choices=("ssh", "kubernetes"),
                default=None,
                help="deployment target: ssh or kubernetes (default: workspace target, or ssh)",
            )
            action.add_argument(
                "--namespace",
                metavar="NAME",
                help="Kubernetes namespace for the fleet",
            )
            action.add_argument(
                "--role",
                default="router",
                help="fleet role whose host receives the port forwards (default: %(default)s)",
            )
            action.add_argument(
                "--run",
                type=Path,
                help="run directory that records the role's host when --hosts is absent "
                f"(default: {RUNS}/NAME from spec.ssh.monitoring.fleetName)",
            )
            action.add_argument(
                "--service",
                action="append",
                default=[],
                metavar="NAME[,NAME...]",
                help="service preset to forward: router, grafana, prometheus, witness, or all",
            )
            action.add_argument(
                "--forward",
                type=forward_ports,
                action="append",
                default=[],
                metavar="LOCAL_PORT:REMOTE_PORT",
                help="loopback port on 127.0.0.1 and remote port in LOCAL_PORT:REMOTE_PORT "
                "form. Repeat for each port forward",
            )
            action.add_argument(
                "--remote-address",
                type=ipaddress.ip_address,
                default=None,
                help="destination IP address on the remote host "
                "(default: service bind address, or 127.0.0.1)",
            )


def _first_run_options(action: argparse.ArgumentParser) -> None:
    first = action.add_argument_group(
        "a first run",
        f"On SSH hosts with no fleet file, run writes {deploy_init.FLEET_FILE} and its secrets "
        "file from these options, as init does, and then deploys the fleet. With a fleet file, "
        "run rejects these options.",
    )
    first.add_argument(
        "--hosts",
        action="append",
        default=[],
        metavar="HOST[,HOST...]",
        help="SSH destination for each engine host, such as deploy@host-a. Repeat --hosts or "
        "separate hosts with commas",
    )
    first.add_argument(
        "--known-hosts",
        metavar="FILE",
        help="known-hosts file containing each host's pinned SSH key",
    )
    first.add_argument(
        "--jump", metavar="DESTINATION", help="SSH jump host used to reach the fleet hosts"
    )
    first.add_argument(
        "--model",
        metavar="PATH",
        help="shared absolute checkpoint path on every engine host, or an hf://OWNER/NAME or "
        "s3://BUCKET/PREFIX source to fetch",
    )
    first.add_argument(
        "--engine-key",
        action="store_true",
        help="generate an engine API key in the secrets file",
    )
    first.add_argument(
        "--backend",
        metavar="NAME",
        help="engine backend (default: backend from the launch policy)",
    )
    first.add_argument(
        "--transport",
        choices=(deploy_init.TCP, deploy_init.RDMA),
        help="KV-handoff transport (default: transport that discover derives from the hosts)",
    )
    first.add_argument(
        "--name",
        help=f"fleet name and run-directory name (default: {deploy_init.FLEET_NAME})",
    )
    first.add_argument(
        "--router-pair",
        action="store_true",
        help=ROUTER_PAIR_HELP,
    )
    first.add_argument(
        "--model-token-env",
        metavar="NAME",
        help="workstation environment variable that holds the token for a private hf:// or "
        "s3:// source",
    )
    first.add_argument(
        "--gpus-per-engine",
        type=_gpus_per_engine,
        metavar="N",
        help="GPUs per engine (N must divide evenly into each host's GPU count). Each host "
        "runs as many engines as its GPUs allow (default: two on one host, or one per host)",
    )
    first.add_argument(
        "--interface",
        metavar="NAME",
        help="network interface where routers, HAProxy, engines, and sidecars bind on each "
        "host. Each host needs one address on this interface "
        "(default: default-route interface)",
    )


def _init_options(action: argparse.ArgumentParser) -> None:
    action.add_argument(
        "--target",
        choices=("ssh", "kubernetes", "local"),
        default="ssh",
        help="deployment target: ssh, kubernetes, or local (default: %(default)s)",
    )
    action.add_argument(
        "--out",
        type=Path,
        help="output path for the NarwhalFleet manifest on --target ssh or --target kubernetes, "
        f"with a companion -secrets file on SSH hosts (default: {deploy_init.FLEET_FILE})",
    )
    action.add_argument(
        "--fleet",
        type=Path,
        metavar="FILE",
        help="output path alias for --out on --target kubernetes or --target ssh "
        f"(default: {deploy_init.FLEET_FILE})",
    )
    action.add_argument(
        "--namespace",
        metavar="NAME",
        help="cluster namespace in metadata.namespace for --target kubernetes "
        f"(default: {deploy_init.KUBERNETES_NAMESPACE})",
    )
    action.add_argument(
        "--model-claim",
        metavar="CLAIM",
        help="claim name for the PersistentVolumeClaim in spec.engines.modelVolume on "
        f"--target kubernetes (default: {deploy_init.KUBERNETES_MODEL_CLAIM})",
    )
    action.add_argument(
        "--engines",
        type=int,
        metavar="N",
        help="number of engine nodes from 1 to 64 in spec.engines.nodeCount for "
        "--target kubernetes",
    )
    action.add_argument(
        "--force",
        action="store_true",
        help="overwrite an existing NarwhalFleet output file on --target kubernetes",
    )
    release = action.add_mutually_exclusive_group()
    release.add_argument(
        "--release",
        metavar="VERSION",
        help="Narwhal version whose release manifest init fetches from GitHub over HTTPS for "
        "--target ssh or --target kubernetes. The version must match the installed Narwhal "
        "version (default: installed version)",
    )
    release.add_argument(
        "--release-manifest",
        type=Path,
        metavar="FILE",
        help=f"local {release_manifest.FILE_NAME} file for --target ssh or --target kubernetes. "
        "cosign checks its signature against FILE.sigstore.json beside the file",
    )
    action.add_argument(
        "--skip-signature-check",
        action="store_true",
        help="skip the cosign signature check on --release-manifest for --target ssh or "
        "--target kubernetes and print a warning",
    )
    action.add_argument(
        "--name",
        help="fleet name for --target ssh, saved as spec.ssh.monitoring.fleetName "
        f"(default: {deploy_init.FLEET_NAME}). "
        "This name sets the metric fleet label and the run-directory name",
    )
    action.add_argument(
        "--router-pair",
        action="store_true",
        help=f"{ROUTER_PAIR_HELP} (for --target ssh)",
    )
    action.add_argument(
        "--model-token-env",
        metavar="NAME",
        help="workstation environment variable holding the token for a private hf:// or s3:// "
        "source on --target ssh. Fetches with this token and saves it as modelToken in "
        "the secrets file",
    )
    action.add_argument(
        "--gpus-per-engine",
        type=_gpus_per_engine,
        metavar="N",
        help="GPU count in spec.engines.nodes (--target ssh) or spec.engines.gpusPerEngine "
        "(--target kubernetes). On SSH hosts, N divides each host's GPUs evenly "
        "(default: two engines on one host, or one per host)",
    )
    action.add_argument(
        "--interface",
        metavar="NAME",
        help="network interface for spec.engines.fabricInterface on --target ssh, omitted for "
        "ucx_tcp bridges (default: default-route interface)",
    )
    action.add_argument(
        "--run",
        type=Path,
        help=f"run directory where init writes {LOCAL_FLEET} and downloads for --target local "
        f"(default: {LOCAL_RUN})",
    )
    action.add_argument(
        "--template",
        metavar="NAME",
        help="installed dev-template name or template file path for --target local "
        "(default: direct-ernie45-03b-v1.json)",
    )
    action.add_argument(
        "--engine-count",
        type=int,
        metavar="N",
        help="number of engines from 2 to 8 in spec.local.engineCount for --target local "
        "(default: template count)",
    )
    action.add_argument(
        "--port-base",
        type=int,
        metavar="PORT",
        help="router TCP port in spec.local.portBase for --target local "
        "(default: template port, 18000 in installed templates)",
    )
    action.add_argument(
        "--accelerator",
        metavar="BUILD",
        help="engine build to download (auto, none for CPU, or a pinned build) for direct "
        "--target local templates (default: auto)",
    )
    action.add_argument(
        "--hosts",
        action="append",
        default=[],
        metavar="HOST[,HOST...]",
        help="SSH destination for each engine host on --target ssh, such as deploy@host-a. "
        "Repeat --hosts or separate hosts with commas",
    )
    action.add_argument(
        "--known-hosts",
        metavar="FILE",
        help="known-hosts file containing each host's pinned SSH key in spec.ssh.knownHosts "
        "for --target ssh",
    )
    action.add_argument(
        "--jump",
        metavar="DESTINATION",
        help="SSH jump host in spec.ssh.jump used to reach fleet hosts on --target ssh",
    )
    action.add_argument(
        "--model",
        metavar="PATH",
        help="checkpoint path or hf:// or s3:// source (--target ssh), model name or source "
        "(--target kubernetes), or local checkpoint matching template checksums (--target local)",
    )
    action.add_argument(
        "--engine-key",
        action="store_true",
        help="generate an engine API key in the secrets file for --target ssh",
    )
    action.add_argument(
        "--backend",
        metavar="NAME",
        help="engine backend in NARWHAL_ENGINE_BACKEND for --target ssh or --target kubernetes "
        "(default: backend from the launch policy)",
    )
    action.add_argument(
        "--transport",
        choices=(deploy_init.TCP, deploy_init.RDMA),
        help="KV-handoff transport in NARWHAL_TRANSFER_TRANSPORT for --target ssh or "
        f"--target kubernetes. With {deploy_init.TCP} on SSH hosts, init caps context at "
        f"{deploy_init.TCP_CONTEXT} tokens unless one NVLink host runs all engines. "
        f"By default discover selects {deploy_init.RDMA} across hosts with an HCA, "
        f"or {deploy_init.TCP} otherwise",
    )
    action.add_argument(
        "--warm-standby",
        action="store_true",
        help="enable host-RAM warm standby in spec.engines.warmStandby for --target ssh or "
        "--target kubernetes",
    )
    action.add_argument(
        "--warm-standby-size-limit",
        metavar="SIZE",
        help="host-RAM cache size limit in spec.engines.warmStandby.sizeLimit, such as 96Gi",
    )
    action.add_argument(
        "--warm-standby-tmpfs-path",
        metavar="PATH",
        help="host tmpfs mount path in spec.engines.warmStandby.tmpfsPath",
    )
    action.add_argument(
        "--warm-standby-min-ram-reserve-gib",
        type=int,
        metavar="GIB",
        help="minimum free host RAM reserve in GiB in "
        "spec.engines.warmStandby.minHostRamReserveGib (default: 32)",
    )
    action.add_argument(
        "--autoscale",
        action="store_true",
        help="enable automatic scaling of unpinned engines in spec.autoscaling for --target ssh "
        "or --target kubernetes",
    )
    action.add_argument(
        "--min-engines",
        type=int,
        metavar="N",
        help="minimum active engine count in spec.autoscaling.minEngines",
    )
    action.add_argument(
        "--max-engines",
        type=int,
        metavar="N",
        help="maximum active engine count in spec.autoscaling.maxEngines",
    )
    action.add_argument(
        "--target-utilization",
        metavar="FRACTION",
        help="target utilization fraction for unpinned engines in "
        "spec.autoscaling.targetUtilization, from 0 to 1",
    )
    action.add_argument(
        "--scale-down-stabilization",
        metavar="SECONDS",
        help="seconds below target utilization before scale-down in "
        "spec.autoscaling.scaleDownStabilizationS",
    )
    action.add_argument(
        "--autoscale-poll-interval",
        metavar="SECONDS",
        help="autoscaling check interval in seconds in spec.autoscaling.pollIntervalS",
    )
    action.add_argument(
        "--swing-shape",
        action="append",
        default=[],
        metavar="SHAPE[,SHAPE...]",
        help="unpinned engine shape groups in spec.autoscaling.swingShapes, such as gpu2",
    )
    action.add_argument(
        "--node",
        action="append",
        default=[],
        metavar="NAME[,NAME...]",
        help="explicit node names in spec.engines.nodes for --target kubernetes",
    )
    action.add_argument(
        "--node-role",
        type=_node_role_arg,
        action="append",
        default=[],
        metavar="ENGINE=ROLE",
        help="initial role (prefill or decode) for one spec.engines.nodes entry, such as 1=prefill",
    )
    action.add_argument(
        "--node-pin",
        type=_node_pin_arg,
        action="append",
        default=[],
        metavar="ENGINE",
        help="engine name or 1-based index to pin to its initial role (repeatable)",
    )


def _check_options(args: argparse.Namespace) -> None:
    if args.target is None:
        args.target = target_infer.resolve_target(None, fleet=args.fleet, run=args.run)
    if args.target == "local":
        for option in (
            "timeout",
            "namespace",
            "until",
            "trial",
            "model",
            "reuse_from",
            "release",
            "release_manifest",
            "skip_signature_check",
            "concurrency",
        ):
            if getattr(args, option, None):
                name = option.replace("_", "-")
                raise ValueError(f"--{name} does not apply to --target local")
        return
    if args.fleet is None and (args.target == "ssh" or args.action in ("plan", "run")):
        args.fleet = Path(deploy_init.FLEET_FILE)
        if not args.fleet.exists():
            where = "on SSH hosts, " if args.target == "ssh" else ""
            write = (
                (
                    "give run --hosts, --known-hosts and --model to write it"
                    if args.action == "run"
                    else "write it with narwhal deploy init"
                )
                if args.target == "ssh"
                else "copy deploy/layouts/kubernetes/fleet.yaml there"
            )
            raise ValueError(
                f"--fleet: {where}{args.action} reads the fleet from {args.fleet}, which does "
                f"not exist; {write}, or name the fleet file"
            )
    elif args.fleet is None and args.run is None and Path(deploy_init.FLEET_FILE).is_file():
        args.fleet = Path(deploy_init.FLEET_FILE)
    if args.run is None:
        args.run = default_run(args)
    if args.action == "down" and args.concurrency is not None and args.target != "ssh":
        raise ValueError(
            "--concurrency applies on SSH hosts only: the controller stops a Kubernetes fleet"
        )
    if getattr(args, "alongside", False):
        raise ValueError("--alongside starts a fleet beside another; use it with --target local")
    if args.action in ("plan", "run"):
        check_trial(args)
        check_signature(args)
    if args.target != "kubernetes":
        for option in ("timeout", "delete", "namespace"):
            if getattr(args, option, None):
                raise ValueError(
                    f"--{option} follows a Kubernetes cluster's {fleet_resource.KIND}; use it "
                    "with --target kubernetes"
                )


def _logs_command(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    from . import logs as deploy_logs
    from .kubernetes import cli as kubernetes_cli
    from .spec import fleet_spec

    if args.follow and results.json_mode():
        raise ValueError("--follow streams continuously; run it without --format json")
    target = args.target or target_infer.resolve_target(None, fleet=args.fleet, run=args.run)
    if target in ("ssh", "kubernetes") and args.fleet is None:
        default_fleet = Path(deploy_init.FLEET_FILE)
        if default_fleet.is_file():
            args.fleet = default_fleet
    loaded_env: dict[str, str] = {}
    if args.fleet is not None and args.fleet.is_file():
        loaded_env = dict(fleet_spec.load(args.fleet, target=target, environ=environ).env)
    extra_secrets = (
        deploy_logs.local_secrets(args.run or target_infer.LOCAL_RUN_DIR)
        if target == "local"
        else []
    )
    redactor = deploy_logs.build_redactor({**environ, **loaded_env}, extra_secrets=extra_secrets)
    _, emitter = deploy_logs.make_emitter(json_mode=results.json_mode())
    try:
        if target == "local":
            run_dir = args.run or target_infer.LOCAL_RUN_DIR
            lines = deploy_logs.read_local_logs(
                run_dir,
                redactor,
                stage=args.stage,
                role=args.role,
                tail=args.tail,
                follow=args.follow,
                on_line=emitter,
            )
        elif target == "kubernetes":
            namespace = args.namespace or loaded_env.get("NARWHAL_KUBERNETES_NAMESPACE")
            if not namespace and args.run is not None:
                session = kubernetes_cli.Session(
                    args.run.resolve(), {**environ, "NARWHAL_KUBERNETES_NAMESPACE": ""}
                )
                bound = session.binding()
                namespace = str(bound.get("namespace") or "") if bound else ""
            if not namespace:
                raise ValueError(
                    "name the fleet with --fleet, --namespace or the --run directory that follows "
                    "it"
                )
            lines = deploy_logs.read_kubernetes_logs(
                namespace,
                redactor,
                stage=args.stage,
                role=args.role,
                tail=args.tail,
                follow=args.follow,
                environ=environ,
                on_line=emitter,
            )
        else:
            run_dir = args.run or default_run(args)
            if args.role and not args.stage:
                entries = deploy_logs.resolve_ssh_entries(
                    run_dir, {**environ, **loaded_env}, role=args.role
                )
                if entries:
                    lines = deploy_logs.read_ssh_container_logs(
                        entries,
                        redactor,
                        known_hosts=loaded_env.get("NARWHAL_SSH_KNOWN_HOSTS"),
                        jump=loaded_env.get("NARWHAL_SSH_JUMP"),
                        tail=args.tail,
                        follow=args.follow,
                        on_line=emitter,
                    )
                else:
                    lines = deploy_logs.read_local_logs(
                        run_dir,
                        redactor,
                        role=args.role,
                        tail=args.tail,
                        follow=args.follow,
                        on_line=emitter,
                    )
            else:
                lines = deploy_logs.read_local_logs(
                    run_dir,
                    redactor,
                    stage=args.stage,
                    role=args.role,
                    tail=args.tail,
                    follow=args.follow,
                    on_line=emitter,
                )
    except KeyboardInterrupt:
        if results.json_mode():
            raise
        return 130
    results.set_data({"target": target, "lines": [line.as_dict() for line in lines]})
    results.set_status("success")
    return 0


def _tunnel_dispatch(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    from . import tunnel_services
    from .kubernetes import cli as kubernetes_cli
    from .spec import fleet_spec
    from .spec.hosts import SignalStop

    if results.json_mode():
        raise ValueError("deploy tunnel is interactive; run it without --format json")
    target = args.target or target_infer.resolve_target(None, fleet=args.fleet, run=args.run)
    args.target = target
    if target == "local":
        raise ValueError(
            "deploy tunnel does not apply to --target local; local services already bind loopback"
        )
    services = tunnel_services.parse_services(args.service, target=target)
    if not services and not args.forward:
        raise ValueError("give --service NAME or --forward LOCAL_PORT:REMOTE_PORT")
    if target == "kubernetes":
        loaded_env: dict[str, str] = {}
        if args.fleet is not None and args.fleet.is_file():
            loaded_env = dict(fleet_spec.load(args.fleet, target="kubernetes", environ=environ).env)
        namespace = args.namespace or loaded_env.get("NARWHAL_KUBERNETES_NAMESPACE")
        if not namespace and args.run is not None:
            session = kubernetes_cli.Session(
                args.run.resolve(), {**environ, "NARWHAL_KUBERNETES_NAMESPACE": ""}
            )
            bound = session.binding()
            namespace = str(bound.get("namespace") or "") if bound else ""
        if not namespace:
            raise ValueError(
                "name the fleet with --fleet, --namespace or the --run directory that follows it"
            )
        entries = tunnel_services.resolve_k8s_forwards(namespace, services, args.forward)
        return tunnel_services.run_kubernetes_tunnels(namespace, entries)
    if not services:
        found = action_env.environment(args, environ)
        if found is None:
            return 2
        env = found
        if args.hosts is None and args.fleet is not None:
            run_dir = args.run or default_run(args)
            if (run_dir / run_record.RECORD).is_file():
                args.run = run_dir
                _, hosts = ssh_commands.recorded(args, env)
                return tunnel_command(args, hosts, env)
        hosts = fleet_hosts(args, env)
        return tunnel_command(args, hosts, env)
    found = action_env.environment(args, environ)
    if found is None:
        return 2
    env = found
    if args.hosts is None and args.fleet is not None:
        run_dir = args.run or default_run(args)
        if (run_dir / run_record.RECORD).is_file():
            args.run = run_dir
            _, hosts = ssh_commands.recorded(args, env)
        else:
            hosts = fleet_hosts(args, env)
    else:
        hosts = fleet_hosts(args, env)
    address: str | None = None
    if args.remote_address is not None:
        address = str(args.remote_address)
        if args.remote_address.version == 6:
            address = f"[{address}]"
    pairs = tunnel_services.resolve_ssh_forwards(
        services,
        args.forward,
        hosts,
        env,
        default_role=args.role,
        remote_address=address,
    )
    entries = [entry for _, entry in pairs]
    tunnel_services.render_forwards(entries)
    by_host: dict[str, tuple[Any, list[str]]] = {}
    for host, entry in pairs:
        spec = f"127.0.0.1:{entry.local_port}:{entry.remote_address}:{entry.remote_port}"
        if host.id not in by_host:
            by_host[host.id] = (host, [])
        by_host[host.id][1].append(spec)
    ssh = ssh_commands.SSH(env, ssh_commands.access_logs())
    try:
        ssh.tunnels([(host, forwards) for host, forwards in by_host.values()])
    except SignalStop as stop:
        return 128 + stop.signum
    except KeyboardInterrupt:
        return 130
    return 0


def _kubernetes_init_command(args: argparse.Namespace) -> int:
    """Validate `--target kubernetes` flags and write a cluster `NarwhalFleet` manifest."""
    from .pipeline import progress
    from .ssh.commands import unsigned_note

    refused = [
        f"--{option.replace('_', '-')} applies to --target local only"
        for option in ("run", "template", "engine_count", "port_base", "accelerator")
        if getattr(args, option, None) is not None
    ]
    refused.extend(
        f"--{option.replace('_', '-')} applies to --target ssh only"
        for option in (
            "hosts",
            "known_hosts",
            "jump",
            "router_pair",
            "engine_key",
            "model_token_env",
            "interface",
        )
        if getattr(args, option, None)
    )
    if args.fleet is not None and args.out is not None and args.fleet != args.out:
        refused.append("give --fleet or --out, not both with different paths")
    if args.namespace and args.name and args.namespace != args.name:
        refused.append("give --namespace (metadata.name is always 'fleet' on Kubernetes)")
    if args.skip_signature_check and args.release_manifest is None:
        refused.append(
            "--skip-signature-check needs --release-manifest FILE: only a manifest built "
            "locally has no release signature"
        )
    warm_block, auto_block, _, _, k8s_nodes, opt_refused = deploy_init.optional_init_options(
        args, target="kubernetes"
    )
    refused.extend(opt_refused)
    if k8s_nodes and args.engines is not None:
        refused.append("give --node or --engines, not both")
    if refused:
        invalid("init", refused)
        return 2
    if args.skip_signature_check:
        print(f"Note: {unsigned_note(args)}")
    out = args.fleet or args.out or Path(deploy_init.FLEET_FILE)
    namespace = args.namespace or args.name or deploy_init.KUBERNETES_NAMESPACE
    written = deploy_init.kubernetes_init(
        out,
        namespace=namespace,
        model=args.model,
        model_claim=args.model_claim or deploy_init.KUBERNETES_MODEL_CLAIM,
        backend=args.backend or "",
        transport=args.transport,
        engines=args.engines,
        gpus_per_engine=args.gpus_per_engine,
        release=args.release,
        release_file=args.release_manifest,
        signed=not args.skip_signature_check,
        force=bool(args.force),
        warm_standby=warm_block,
        autoscaling=auto_block,
        nodes=k8s_nodes,
    )
    results.add_artifact("fleet", written.out)
    results.set_data(written.data())
    console = progress.terminal(results.json_mode())
    if console is not None:
        progress.print_written(
            console, str(written.out), written.facts, written.notes, written.warnings
        )
    else:
        for note in written.notes:
            print(note)
        print(f"Wrote {written.out}")
    print("Then:")
    for step in written.next_steps:
        print(f"  {step}")
    return 0


def _dispatch(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    if args.action == "logs":
        return _logs_command(args, environ)
    if args.action == "tunnel":
        return _tunnel_dispatch(args, environ)
    if args.action == "run" and (code := first_run(args)) is not None:
        return code
    if args.action in STAGE_COMMANDS:
        try:
            _check_options(args)
        except ValueError as error:
            invalid(args.action, [str(error)])
            return 2
    if getattr(args, "target", None) == "local" and args.action in (*STAGE_COMMANDS, "init"):
        if args.action == "init":
            refused_local = [
                f"--{opt.replace('_', '-')} does not apply to --target local"
                for opt in (
                    "fleet",
                    "namespace",
                    "model_claim",
                    "engines",
                    "force",
                    "warm_standby",
                    "warm_standby_size_limit",
                    "warm_standby_tmpfs_path",
                    "warm_standby_min_ram_reserve_gib",
                    "autoscale",
                    "min_engines",
                    "max_engines",
                    "target_utilization",
                    "scale_down_stabilization",
                    "autoscale_poll_interval",
                    "swing_shape",
                    "node",
                    "node_role",
                    "node_pin",
                )
                if (val := getattr(args, opt, None)) is not None and val is not False and val != []
            ]
            if refused_local:
                invalid("init", refused_local)
                return 2
        return local_command(args)
    if args.action == "roll":
        if args.target is None:
            args.target = target_infer.resolve_target(None, fleet=args.fleet, run=args.run)
        if args.target not in ("ssh", "kubernetes"):
            invalid("roll", ["--target: deploy roll supports ssh and kubernetes targets only"])
            return 2
        try:
            check_signature(args)
        except ValueError as error:
            invalid("roll", [str(error)])
            return 2
    found = action_env.environment(args, environ)
    if found is None:
        return 2
    env = found
    if args.action == "roll":
        try:
            if args.target == "kubernetes":
                return CLUSTER_COMMANDS["roll"](args, env)
            return ssh_rollout.roll_command(args, env)
        except RunLocked as error:
            found_lock = getattr(error, "stale_lock", None)
            if found_lock is not None:
                print(f"narwhal: deploy roll: {stale_notice(found_lock)}", file=sys.stderr)
                results.set_data({"stale_lock": dict(found_lock)})
            results.record_error("operation_failed", str(error), stage="roll")
            results.set_status("error")
            print(f"narwhal: deploy roll: {error}", file=sys.stderr)
            return 4
    if args.action in STAGE_COMMANDS:
        commands = CLUSTER_COMMANDS if args.target == "kubernetes" else STAGE_COMMANDS
        try:
            return commands[args.action](args, env)
        except (RunLocked, HelpersSurvived) as error:
            found = getattr(error, "stale_lock", None)
            if found is not None:
                print(f"narwhal: deploy {args.action}: {stale_notice(found)}", file=sys.stderr)
                results.set_data({"stale_lock": dict(found)})
            results.record_error("operation_failed", str(error), stage=args.action)
            results.set_status("error")
            print(f"narwhal: deploy {args.action}: {error}", file=sys.stderr)
            return 4
    if args.action in ("shell", "tunnel") and results.json_mode():
        raise ValueError(f"deploy {args.action} is interactive; run it without --format json")
    if args.action == "init":
        from .spec import init_wizard

        if (
            init_wizard.wizard_eligible(getattr(args, "_raw_argv", None))
            and not results.json_mode()
            and sys.stdin.isatty()
            and sys.stdout.isatty()
        ):
            return init_wizard.run_init_wizard()
        if args.target == "kubernetes":
            return _kubernetes_init_command(args)
        refused_ssh = [
            f"--{opt.replace('_', '-')} applies to --target kubernetes only"
            for opt in ("namespace", "model_claim", "engines", "force")
            if getattr(args, opt, None)
        ]
        if args.fleet is not None and args.out is not None and args.fleet != args.out:
            refused_ssh.append("give --out or --fleet, not both with different paths")
        if refused_ssh:
            invalid("init", refused_ssh)
            return 2
        if args.out is None and args.fleet is not None:
            args.out = args.fleet
        return init_command(args, env)
    if args.action == "discover":
        return discover_command(args, env)
    if args.action == "cache-groups":
        return cache_groups_command(args, env)
    if args.action in ("transfer-measure", "fabric") and args.run is None:
        args.run = default_run(args)
    if args.action == "shell" and args.run is None and args.fleet is not None:
        run = default_run(args)
        if (run / run_record.RECORD).is_file():
            args.run = run
    if args.action == "tunnel" and args.hosts is None and args.fleet is not None:
        run = args.run or default_run(args)
        if (run / run_record.RECORD).is_file():
            args.run = run
            _, hosts = ssh_commands.recorded(args, env)
            return tunnel_command(args, hosts, env)
    actions = {
        "transfer-measure": transfer_measure_command,
        "fabric": fabric_command,
        "shell": shell_command,
        "tunnel": tunnel_command,
    }
    if args.action in RECORDED_ACTIONS or (args.action == "shell" and args.run is not None):
        # Recorded actions load the host inventory from the discover stage in the run record.
        return actions[args.action](args, [], env)
    hosts = fleet_hosts(args, env)
    if args.action == "access":
        return access_command(hosts, env)
    return actions[args.action](args, hosts, env)


def run(args: argparse.Namespace) -> int:
    """Run a `narwhal deploy` action and return its exit code."""
    results.set_operation("deploy " + args.action)
    context = f"deploy {args.action}"
    try:
        return _dispatch(args, os.environ)
    except (
        RemoteError,
        RemoteTimeout,
        kubernetes_target.ClusterError,
        kubernetes_cli.FleetConflict,
        fabric.FabricFailure,
        remote.StepFailed,
        supervision.SupervisionError,
    ) as exc:
        if results.json_mode():
            raise
        return failure("narwhal", context, exc, 1)
    except (ValueError, KeyError, TypeError, FileExistsError, FileNotFoundError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal", context, exc, 2)
    except OSError as exc:
        if results.json_mode():
            raise
        return failure("narwhal", context, exc, 1)
