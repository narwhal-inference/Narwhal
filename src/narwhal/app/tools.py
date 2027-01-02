"""Tools screen backend covering fleet files, monitoring, tunnels, shells, and bundles."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..redaction import Redactor
from .views import Row

if TYPE_CHECKING:
    from ..deployment.spec.hosts import Host
    from ..deployment.tunnel_services import BackgroundTunnel

_K8S_NAMESPACE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def _load_ssh_manifest(fleet_path: Path) -> tuple[dict[str, str], list[Host]]:
    """Validate an SSH `NarwhalFleet` file and return `(ssh_env, hosts)`."""
    from ..deployment.provision import discovery
    from ..deployment.spec import fleet_spec, topology
    from ..deployment.spec.hosts import load_hosts
    from ..deployment.spec.inputs import InputError
    from ..deployment.spec.role_env import read_environment
    from ..fleet import names

    home = names._home(fleet_path, "ssh")
    try:
        loaded = fleet_spec.load(fleet_path, target="ssh", environ=os.environ, base=home)
    except InputError as error:
        problems = [fleet_spec.terms(problem) for problem in error.problems]
        raise ValueError(f"{fleet_path}: " + "; ".join(problems)) from None
    ssh_env = {**fleet_spec.workstation(os.environ), **loaded.env}
    config_dir = home / "config"
    derived = config_dir / "deployment.env"
    if derived.is_file():
        ssh_env = topology.overlay(ssh_env, read_environment(derived))
    hosts_file = config_dir / "hosts.local.json"
    hosts = (
        load_hosts(hosts_file, ssh_env) if hosts_file.is_file() else discovery.derive_hosts(ssh_env)
    )
    return ssh_env, hosts


def _ssh_words(override: Sequence[str] | None = None) -> tuple[str, ...]:
    """Base `ssh` command tuple, honoring an explicit override or `NARWHAL_SSH`."""
    if override is not None:
        return tuple(override)
    configured = os.environ.get("NARWHAL_SSH", "").strip()
    return tuple(shlex.split(configured)) if configured else ("ssh",)


def _parse_forward_spec(raw: str) -> tuple[int, int]:
    """Parse `LOCAL:REMOTE` or `:REMOTE` into `(local_port, remote_port)`."""
    cleaned = raw.strip()
    left, sep, right = cleaned.partition(":")
    if not sep:
        port = int(cleaned)
        if not 1 <= port <= 65535:
            raise ValueError("ports must be between 1 and 65535")
        return 0, port
    local_port = int(left) if left else 0
    remote_port = int(right)
    if local_port != 0 and not 1 <= local_port <= 65535:
        raise ValueError("local port must be between 1 and 65535")
    if not 1 <= remote_port <= 65535:
        raise ValueError("remote port must be between 1 and 65535")
    return local_port, remote_port


class Toolbox:
    """Stateful handler for Tools screen inspections, monitoring, tunnels, shells, and bundles."""

    def __init__(self, *, ssh_command: Sequence[str] | None = None) -> None:
        self._lock = threading.Lock()
        self._tunnels: dict[str, BackgroundTunnel] = {}
        self._counter = 0
        self._ssh_override = tuple(ssh_command) if ssh_command is not None else None

    def list_tunnels(self) -> list[dict[str, Any]]:
        """Serializable list of currently active service tunnels."""
        with self._lock:
            dead = [tid for tid, tun in self._tunnels.items() if not tun.active]
            for tid in dead:
                self._tunnels.pop(tid).close()
            return [tun.to_dict() for tun in self._tunnels.values()]

    def close_tunnel(self, tunnel_id: str) -> list[dict[str, Any]]:
        """Close one tunnel by ID (or `'all'`) and return the remaining active tunnels."""
        with self._lock:
            if tunnel_id == "all":
                items = list(self._tunnels.values())
                self._tunnels.clear()
            else:
                found = self._tunnels.pop(tunnel_id, None)
                items = [found] if found is not None else []
        for item in items:
            item.close()
        return self.list_tunnels()

    def close_all(self) -> None:
        """Terminate every open background tunnel."""
        self.close_tunnel("all")

    def execute(
        self,
        tool: str,
        params: Mapping[str, Any],
        *,
        secrets: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Run one non-interactive Tools operation and return a redacted `tool_result` payload."""
        redactor = Redactor(secrets)
        try:
            summary, rows, data = self._dispatch(tool, params, secrets=secrets)
            if isinstance(data, Mapping) and data.get("valid") is False:
                ok, error = False, summary
            else:
                ok, error = True, ""
        except Exception as exc:
            summary = ""
            error = redactor.text(str(exc) or type(exc).__name__)
            rows = [[(error, "bad")]]
            data = {}
            ok = False
        safe_rows: list[Row] = [
            [(redactor.text(text), token) for text, token in row] for row in rows
        ]
        return {
            "type": "tool_result",
            "tool": tool,
            "ok": ok,
            "summary": redactor.text(summary),
            "error": error,
            "rows": safe_rows,
            "data": redactor.value(data) if isinstance(data, dict) else {},
            "tunnels": self.list_tunnels(),
        }

    def _dispatch(
        self,
        tool: str,
        params: Mapping[str, Any],
        *,
        secrets: Sequence[str],
    ) -> tuple[str, list[Row], dict[str, Any]]:
        """Route `tool` to its config, monitoring, tunnel, completion, or bundle handler."""
        if tool == "config_validate":
            return self._config_check(str(params.get("path") or ""), inspect=False)
        if tool == "config_inspect":
            model = str(params.get("model") or "").strip() or None
            return self._config_check(str(params.get("path") or ""), inspect=True, model=model)
        if tool == "config_diff":
            return self._config_diff(
                str(params.get("left") or ""),
                str(params.get("right") or ""),
            )
        if tool == "observe_status":
            return self._observe("status", params, secrets=secrets)
        if tool == "observe_up":
            return self._observe("up", params, secrets=secrets)
        if tool == "observe_down":
            return self._observe("down", params, secrets=secrets)
        if tool == "observe_targets":
            return self._observe_targets(params)
        if tool == "completion_generate":
            return self._completion(params)
        if tool == "tunnel_list":
            active = self.list_tunnels()
            return f"{len(active)} active tunnel(s)", self._tunnel_rows(active), {"tunnels": active}
        if tool == "tunnel_open":
            return self._tunnel_open(params)
        if tool == "tunnel_close":
            tid = str(params.get("id") or "all")
            active = self.close_tunnel(tid)
            label = "Closed all tunnels" if tid == "all" else f"Closed tunnel {tid}"
            return label, self._tunnel_rows(active), {"tunnels": active}
        if tool == "bundle_preview":
            return self._bundle_preview(params)
        if tool == "bundle_collect":
            return self._bundle_collect(params, secrets=secrets)
        raise ValueError(f"unknown tool operation: {tool}")

    def _config_check(
        self,
        raw_path: str,
        *,
        inspect: bool,
        model: str | None = None,
    ) -> tuple[str, list[Row], dict[str, Any]]:
        """Validate or inspect a fleet manifest file and format styled result rows."""
        from ..config import manifest

        cleaned = raw_path.strip()
        if not cleaned:
            raise ValueError("enter a fleet file path")
        path = Path(cleaned).expanduser()
        checked = manifest.check_file(path, inspect=inspect, model=model)
        if not checked["valid"]:
            problems = checked["problems"]
            rows: list[Row] = [[(f"{path}: {len(problems)} validation problem(s)", "bad")]]
            for item in problems:
                loc = (
                    f"line {item['line']}" + (f":{item['column']}" if item.get("column") else "")
                    if item.get("line") is not None
                    else "file"
                )
                rows.append([(f"  {loc}  ", "warn"), (str(item["message"]), "bad")])
                if item.get("code"):
                    rows.append([(f"      {item['code']}", "muted")])
            first_line = problems[0].get("line") if problems else None
            where = f" at line {first_line}" if first_line is not None else ""
            summary = f"Invalid fleet file ({len(problems)} problem(s){where})"
            return summary, rows, checked
        data = checked["data"]
        derived = data.get("derived") if isinstance(data.get("derived"), Mapping) else {}
        settings = data.get("settings") if isinstance(data.get("settings"), Mapping) else {}
        kind = data.get("kind") or settings.get("schema") or "narwhal.fleet"
        engines = data.get("engine_count", derived.get("engine_count", 0))
        model_name = data.get("model", settings.get("model", "-"))
        summary = f"Valid {kind}: {engines} engine(s), model {model_name}"
        rows = [
            [(f"Valid {kind}", "ok"), (f"  {data.get('source', path)}", "muted")],
            [
                ("target        ", "muted"),
                (str(data.get("target", "router-json")), "strong"),
                ("   engines  ", "muted"),
                (str(engines), "strong"),
                ("   model  ", "muted"),
                (str(model_name), "strong"),
            ],
        ]
        if inspect:
            slo = data.get("slo") or {}
            if isinstance(slo, Mapping) and (slo.get("ttft_s") or slo.get("tpot_s")):
                rows.append(
                    [
                        ("SLO           ", "muted"),
                        (f"TTFT {slo.get('ttft_s') or '-'}s, TPOT {slo.get('tpot_s') or '-'}s", ""),
                    ]
                )
            if data.get("backend") or data.get("transport"):
                rows.append(
                    [
                        ("runtime       ", "muted"),
                        (
                            f"backend {data.get('backend') or '-'}, "
                            f"transport {data.get('transport') or 'local'}",
                            "",
                        ),
                    ]
                )
            settings = data.get("settings")
            if isinstance(settings, Mapping):
                flat = manifest._flatten(settings)
                rows.append([])
                rows.append([("settings", "strong")])
                for key, val in list(flat.items())[:80]:
                    rows.append([(f"  {key} = ", "muted"), (manifest.format_value(val), "")])
        return summary, rows, data

    def _config_diff(
        self,
        raw_left: str,
        raw_right: str,
    ) -> tuple[str, list[Row], dict[str, Any]]:
        """Compare two fleet manifests and format field-by-field differences."""
        from ..config import manifest

        left_s, right_s = raw_left.strip(), raw_right.strip()
        if not left_s or not right_s:
            raise ValueError("enter both left and right fleet file paths to compare")
        left, right = Path(left_s).expanduser(), Path(right_s).expanduser()
        for candidate in (left, right):
            checked = manifest.check_file(candidate, inspect=False)
            if not checked["valid"]:
                summary, rows, _ = self._config_check(str(candidate), inspect=False)
                return summary, rows, checked
        diff = manifest.diff_configs(left, right)
        diffs = diff["differences"]
        if diff["equal"]:
            summary = f"No differences between {left.name} and {right.name}"
            return summary, [[(summary, "ok")]], diff
        summary = f"{len(diffs)} difference(s) between {left.name} and {right.name}"
        diff_rows: list[Row] = [
            [(summary, "warn")],
            [("field", "strong"), ("   left -> right", "muted")],
        ]
        for entry in diffs:
            l_txt = manifest.format_value(entry["left"])
            r_txt = manifest.format_value(entry["right"])
            diff_rows.append(
                [
                    (f"  {entry['field']}  ", "strong"),
                    (l_txt, "bad"),
                    (" -> ", "muted"),
                    (r_txt, "ok"),
                ]
            )
        return summary, diff_rows, diff

    @staticmethod
    def _observe(
        action: str,
        params: Mapping[str, Any],
        *,
        secrets: Sequence[str] = (),
    ) -> tuple[str, list[Row], dict[str, Any]]:
        """Run `observe status`, `observe up`, or `observe down` and format styled rows."""
        from ..observability.stack import cli as observe_cli
        from ..runtime.control_token import ROUTER_TOKEN_ENV

        active_env = dict(os.environ)
        if not active_env.get(ROUTER_TOKEN_ENV) and secrets:
            active_env[ROUTER_TOKEN_ENV] = secrets[0]
        fleet_name = str(params.get("fleet_name") or "").strip()
        if action == "status":
            doc = observe_cli.stack_status(fleet_name, env=active_env)
        elif action == "up":
            raw_routers = params.get("router_urls") or ()
            if isinstance(raw_routers, str):
                routers = tuple(part.strip() for part in raw_routers.split(",") if part.strip())
            elif isinstance(raw_routers, Sequence):
                routers = tuple(str(part).strip() for part in raw_routers if str(part).strip())
            else:
                routers = ()
            timeout = float(params.get("ready_timeout") or 30.0)
            doc = observe_cli.stack_up(
                fleet_name,
                router_urls=routers,
                ready_timeout=timeout,
                env=active_env,
            )
        else:
            volumes = bool(params.get("volumes", False))
            doc = observe_cli.stack_down(fleet_name, volumes=volumes, env=active_env)

        overall = str(doc.get("status") or "stopped")
        grafana = str(doc.get("grafana_url") or "http://127.0.0.1:3000")
        tone = "ok" if overall == "running" else ("warn" if overall == "degraded" else "muted")
        rows: list[Row] = [
            [
                ("Monitoring stack  ", "strong"),
                (overall, tone),
                (f"   fleet {doc.get('fleet', '')} ({doc.get('project', '')})", "muted"),
            ],
            [("Grafana URL       ", "muted"), (grafana, "info")],
        ]
        for svc in doc.get("services") or ():
            if not isinstance(svc, Mapping):
                continue
            st = str(svc.get("state") or "stopped")
            st_tone = "ok" if st == "running" else ("warn" if st == "restarting" else "muted")
            rows.append(
                [
                    (f"  {svc.get('service') or '-'!s:14}", "strong"),
                    (f"{st:10}", st_tone),
                    (f"  {svc.get('url') or '-'}", "info" if st == "running" else "muted"),
                ]
            )
        summary = f"Monitoring {overall} (Grafana {grafana})"
        return summary, rows, doc

    @staticmethod
    def _observe_targets(
        params: Mapping[str, Any],
    ) -> tuple[str, list[Row], dict[str, Any]]:
        """Write Prometheus file-based service discovery target files for router URLs."""
        from ..observability.stack import make_targets

        raw_routers = params.get("router_urls") or ""
        if isinstance(raw_routers, str):
            routers = [part.strip() for part in raw_routers.split(",") if part.strip()]
        elif isinstance(raw_routers, Sequence):
            routers = [str(part).strip() for part in raw_routers if str(part).strip()]
        else:
            routers = []
        if not routers:
            raise ValueError("enter at least one router HTTP URL")
        out_raw = str(params.get("output_dir") or str(make_targets.DEFAULT_TARGETS_DIR)).strip()
        out_dir = Path(out_raw or str(make_targets.DEFAULT_TARGETS_DIR)).expanduser()
        fleet_name = str(params.get("fleet_name") or make_targets.DEFAULT_FLEET).strip()
        targets_url = str(params.get("targets_url") or "").strip() or None
        contract = make_targets.load_contract(
            routers,
            targets_url,
            fleet=fleet_name or make_targets.DEFAULT_FLEET,
        )
        make_targets.write_contract(contract, out_dir)
        files = [
            str(out_dir / name)
            for name in ("router.json", "sidecars.json", "witness.json", "gpus.json")
        ]
        rows: list[Row] = [
            [("Prometheus target files written  ", "strong"), (str(out_dir), "ok")],
            *([("  file  ", "muted"), (item, "info")] for item in files),
        ]
        summary = f"Wrote Prometheus discovery targets to {out_dir}"
        return summary, rows, {"output_dir": str(out_dir), "files": files}

    @staticmethod
    def _completion(
        params: Mapping[str, Any],
    ) -> tuple[str, list[Row], dict[str, Any]]:
        """Generate or install shell completion scripts for `narwhal completion`."""
        from .. import command, completion

        target = str(params.get("shell") or "bash").strip().lower()
        if target not in completion.TARGETS:
            raise ValueError(f"choose one of {', '.join(completion.TARGETS)}")
        parser = command.build_parser()
        if target == "install":
            shell_name, dest = completion.install_completion(parser)
            hint = completion._install_hint(shell_name, dest, dry_run=False)
            rows: list[Row] = [
                [("Shell completion installed  ", "strong"), (shell_name, "ok")],
                [("  path  ", "muted"), (str(dest), "info")],
                [("  hint  ", "muted"), (hint, "")],
            ]
            return (
                f"Installed {shell_name} completions to {dest}",
                rows,
                {"shell": shell_name, "path": str(dest)},
            )
        script = completion.generate(parser, target)
        lines = script.splitlines()
        preview = lines[:18]
        rows = [
            [
                (f"Generated {target} completion script  ", "strong"),
                (f"({len(lines)} lines)", "ok"),
            ],
            [
                ("  install with  ", "muted"),
                ("narwhal completion install", "info"),
            ],
            [],
            *([(line, "muted")] for line in preview),
        ]
        if len(lines) > len(preview):
            rows.append([(f"  ... ({len(lines) - len(preview)} more lines)", "muted")])
        return (
            f"Generated {target} completion script ({len(lines)} lines)",
            rows,
            {"shell": target, "lines": len(lines)},
        )

    @staticmethod
    def _tunnel_rows(tunnels: Sequence[Mapping[str, Any]]) -> list[Row]:
        """Format active background service tunnels as styled UI rows."""
        if not tunnels:
            return [[("No active service tunnels", "muted")]]
        return [
            [("Active service tunnels", "strong")],
            *(
                [
                    (f"  [{item['id']}] ", "info"),
                    (f"{item['service']!s:14}", "strong"),
                    (f"{item['local_url']!s:24}", "ok"),
                    (f" -> {item['remote_target']}  ", "muted"),
                    (str(item["status"]), "warn" if item.get("reassigned") else "ok"),
                ]
                for item in tunnels
            ),
        ]

    def _next_tunnel_id(self) -> str:
        """Allocate the next sequential tunnel identifier (`t1`, `t2`, ...)."""
        with self._lock:
            self._counter += 1
            return f"t{self._counter}"

    def _tunnel_open(
        self,
        params: Mapping[str, Any],
    ) -> tuple[str, list[Row], dict[str, Any]]:
        """Start background SSH or Kubernetes port-forward tunnels from `params`."""
        from ..deployment import tunnel_services as ts
        from ..deployment.spec.hosts import destination

        host_raw = str(params.get("host") or "").strip()
        fleet_raw = str(params.get("fleet_path") or "").strip()
        namespace = str(params.get("namespace") or "").strip()
        if (
            not host_raw
            and not namespace
            and fleet_raw
            and not Path(fleet_raw).expanduser().exists()
            and _K8S_NAMESPACE.fullmatch(fleet_raw)
        ):
            namespace, fleet_raw = fleet_raw, ""
        service_raw = str(params.get("service") or "router").strip()
        forward_raw = str(params.get("forward") or "").strip()
        remote_addr = str(params.get("remote_address") or "127.0.0.1").strip() or "127.0.0.1"
        role = str(params.get("role") or "router").strip() or "router"

        opened: list[BackgroundTunnel] = []
        try:
            if host_raw:
                dest = destination(host_raw, "host")
                entries: list[ts.ForwardEntry] = []
                if forward_raw:
                    req_local, remote_port = _parse_forward_spec(forward_raw)
                    if req_local == 0:
                        local_port, reassigned = ts.pick_local_port(remote_port)
                        preferred = remote_port
                    else:
                        local_port, reassigned, preferred = req_local, False, req_local
                    entries.append(
                        ts.ForwardEntry(
                            service=f"{dest}:{remote_port}",
                            local_port=local_port,
                            preferred_port=preferred,
                            remote_port=remote_port,
                            remote_target=f"{dest}:{remote_addr}:{remote_port}",
                            reassigned=reassigned,
                            remote_address=remote_addr,
                        )
                    )
                else:
                    for svc in ts.parse_services([service_raw], target="ssh"):
                        pref_port = ts.DEFAULT_PORTS[svc]
                        local_port, reassigned = ts.pick_local_port(pref_port)
                        entries.append(
                            ts.ForwardEntry(
                                service=svc,
                                local_port=local_port,
                                preferred_port=pref_port,
                                remote_port=pref_port,
                                remote_target=f"{dest}:{remote_addr}:{pref_port}",
                                reassigned=reassigned,
                                remote_address=remote_addr,
                            )
                        )
                ssh_cmd = _ssh_words(self._ssh_override)
                for entry in entries:
                    tid = self._next_tunnel_id()
                    tun = ts.start_direct_ssh_tunnel(tid, dest, entry, ssh_command=ssh_cmd)
                    opened.append(tun)
            elif namespace and not fleet_raw:
                explicit = [_parse_forward_spec(forward_raw)] if forward_raw else []
                services = [] if explicit else ts.parse_services([service_raw], target="kubernetes")
                k8s_entries = ts.resolve_k8s_forwards(namespace, services, explicit)
                binary = os.environ.get("NARWHAL_KUBECTL") or shutil.which("kubectl")
                if not binary:
                    raise RuntimeError("kubectl is not installed")
                for entry in k8s_entries:
                    tid = self._next_tunnel_id()
                    resource = entry.remote_target.split("/", 1)[1].rsplit(":", 1)[0]
                    proc = subprocess.Popen(
                        [
                            binary,
                            "-n",
                            namespace,
                            "port-forward",
                            resource,
                            f"{entry.local_port}:{entry.remote_port}",
                        ],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        text=True,
                        start_new_session=True,
                    )
                    opened.append(
                        ts.BackgroundTunnel(
                            tunnel_id=tid, target="kubernetes", entry=entry, process=proc
                        )
                    )
                    ts.wait_local_port(proc, entry.local_port)
            else:
                path = Path(fleet_raw or "narwhal-fleet.yaml").expanduser()
                if not path.is_file():
                    raise FileNotFoundError(
                        f"fleet manifest not found: {path} (set host or fleet file)"
                    )
                opened.extend(
                    self._open_manifest_tunnels(path, service_raw, forward_raw, role, remote_addr)
                )
        except Exception:
            for item in opened:
                item.close()
            raise

        with self._lock:
            for item in opened:
                self._tunnels[item.tunnel_id] = item
        active = self.list_tunnels()
        urls = ", ".join(item.entry.local_url for item in opened)
        return f"Opened tunnel(s): {urls}", self._tunnel_rows(active), {"tunnels": active}

    def _open_manifest_tunnels(
        self,
        fleet_path: Path,
        service_raw: str,
        forward_raw: str,
        role: str,
        remote_addr: str,
    ) -> list[BackgroundTunnel]:
        """Open background tunnels resolved from a `NarwhalFleet` manifest file."""
        from ..config import manifest
        from ..deployment import tunnel_services as ts
        from ..deployment.spec import fleet_spec
        from ..deployment.spec.hosts import SSH

        document = fleet_spec.read_document(fleet_path)
        target = manifest._manifest_target(document)
        explicit = [_parse_forward_spec(forward_raw)] if forward_raw else []
        if target == "kubernetes":
            meta = document.get("metadata")
            ns = str((meta.get("namespace") if isinstance(meta, Mapping) else "") or "narwhal")
            services = [] if explicit else ts.parse_services([service_raw], target="kubernetes")
            entries = ts.resolve_k8s_forwards(ns, services, explicit)
            binary = os.environ.get("NARWHAL_KUBECTL") or shutil.which("kubectl")
            if not binary:
                raise RuntimeError("kubectl is not installed")
            opened_k8s: list[BackgroundTunnel] = []
            try:
                for entry in entries:
                    tid = self._next_tunnel_id()
                    resource = entry.remote_target.split("/", 1)[1].rsplit(":", 1)[0]
                    proc = subprocess.Popen(
                        [
                            binary,
                            "-n",
                            ns,
                            "port-forward",
                            resource,
                            f"{entry.local_port}:{entry.remote_port}",
                        ],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        text=True,
                        start_new_session=True,
                    )
                    opened_k8s.append(
                        ts.BackgroundTunnel(
                            tunnel_id=tid, target="kubernetes", entry=entry, process=proc
                        )
                    )
                    ts.wait_local_port(proc, entry.local_port)
            except Exception:
                for item in opened_k8s:
                    item.close()
                raise
            return opened_k8s
        if target != "ssh":
            raise ValueError("service tunnels apply to SSH hosts or Kubernetes fleets")
        ssh_env, hosts = _load_ssh_manifest(fleet_path)
        services = [] if explicit else ts.parse_services([service_raw], target="ssh")
        resolved = ts.resolve_ssh_forwards(
            services,
            explicit,
            hosts,
            ssh_env,
            default_role=role,
            remote_address=None if remote_addr == "127.0.0.1" and not explicit else remote_addr,
        )
        opened_ssh: list[BackgroundTunnel] = []
        try:
            for host_obj, entry in resolved:
                stack = contextlib.ExitStack()
                attached = False
                try:
                    log_dir = Path(
                        stack.enter_context(tempfile.TemporaryDirectory(prefix="nw-tun-"))
                    )
                    ssh_client = SSH(ssh_env, log_dir)
                    client_env = stack.enter_context(ssh_client._client(host_obj))
                    forward_flag = (
                        f"127.0.0.1:{entry.local_port}:{entry.remote_address}:{entry.remote_port}"
                    )
                    options = [
                        "-N",
                        "-T",
                        "-o",
                        "ExitOnForwardFailure=yes",
                        "-o",
                        "ServerAliveInterval=30",
                        "-o",
                        "ServerAliveCountMax=3",
                        "-L",
                        forward_flag,
                    ]
                    argv = ssh_client._arguments(host_obj, options)
                    if self._ssh_override is not None:
                        argv = [*self._ssh_override, *argv[1:]]
                    proc = subprocess.Popen(
                        argv,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        text=True,
                        env=client_env,
                        start_new_session=True,
                    )
                    tid = self._next_tunnel_id()
                    opened_ssh.append(
                        ts.BackgroundTunnel(
                            tunnel_id=tid,
                            target="ssh",
                            entry=entry,
                            process=proc,
                            cleanup=stack.close,
                        )
                    )
                    attached = True
                    ts.wait_local_port(proc, entry.local_port)
                except Exception:
                    if not attached:
                        stack.close()
                    raise
        except Exception:
            for item in opened_ssh:
                item.close()
            raise
        return opened_ssh

    def prepare_shell(
        self,
        params: Mapping[str, Any],
    ) -> tuple[list[str], dict[str, str] | None, Callable[[], None] | None, str]:
        """Build `(argv, env, cleanup, label)` for an interactive SSH host shell."""
        from ..config import manifest
        from ..deployment.spec import fleet_spec
        from ..deployment.spec.hosts import SSH, destination

        host_raw = str(params.get("host") or "").strip()
        fleet_raw = str(params.get("fleet_path") or "").strip()
        role = str(params.get("role") or "router").strip() or "router"
        command_raw = str(params.get("command") or "").strip()
        ssh_cmd = _ssh_words(self._ssh_override)

        if host_raw:
            dest = destination(host_raw, "host")
            argv = [*ssh_cmd, "-t", dest]
            if command_raw:
                argv.append(command_raw)
            return argv, None, None, f"ssh {dest}"

        path = Path(fleet_raw or "narwhal-fleet.yaml").expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"enter an SSH host or a valid fleet manifest ({path})")
        document = fleet_spec.read_document(path)
        if manifest._manifest_target(document) != "ssh":
            raise ValueError("host shells apply to SSH hosts or SSH NarwhalFleet manifests")
        ssh_env, hosts = _load_ssh_manifest(path)
        target_host = next((h for h in hosts if role in h.roles), None)
        if target_host is None:
            raise ValueError(f"select a role from the inventory, not {role}")
        stack = contextlib.ExitStack()
        try:
            log_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="nw-sh-")))
            ssh_client = SSH(ssh_env, log_dir)
            client_env = stack.enter_context(ssh_client._client(target_host))
            script = command_raw or "exec bash -l"
            argv = [
                *ssh_client._arguments(target_host, ["-t"], prompts=True),
                "sh -c " + shlex.quote(script),
            ]
            if self._ssh_override is not None:
                argv = [*self._ssh_override, *argv[1:]]
            return argv, client_env, stack.close, f"deploy shell --role {role}"
        except Exception:
            stack.close()
            raise

    @staticmethod
    def _bundle_args(params: Mapping[str, Any]) -> dict[str, Any]:
        """Validate and normalize diagnostic bundle parameters from `params`."""
        router = str(params.get("router") or "").strip()
        out_raw = str(params.get("out") or "").strip()
        if not router:
            raise ValueError("enter a router HTTP URL")
        if not out_raw:
            raise ValueError("enter an output directory for the support bundle")
        fleet_s = str(params.get("fleet_path") or "").strip()
        instance_s = str(params.get("instance") or "").strip()
        run_s = str(params.get("run") or "").strip()
        return {
            "router": router,
            "output": Path(out_raw).expanduser(),
            "fleet": Path(fleet_s).expanduser() if fleet_s else None,
            "instance": Path(instance_s).expanduser() if instance_s else None,
            "run": Path(run_s).expanduser() if run_s else None,
            "include_request_content": bool(params.get("include_request_content", False)),
        }

    def _bundle_preview(
        self,
        params: Mapping[str, Any],
    ) -> tuple[str, list[Row], dict[str, Any]]:
        """Preview diagnostic bundle sources and redaction counts without writing files."""
        from ..diagnostics import bundle

        kwargs = self._bundle_args(params)
        preview = bundle.preview_bundle(**kwargs)
        inc = preview["included_sources"]
        exc = preview["excluded_sources"]
        reds = preview["redaction_count"]
        rows: list[Row] = [
            [
                ("Support bundle preview  ", "strong"),
                (str(preview["output"]), "info"),
            ],
            [
                ("Sources  ", "muted"),
                (f"{inc} included", "ok"),
                (f", {exc} excluded", "warn" if exc else "muted"),
                (f", {reds} redaction(s) in local files", "info"),
            ],
        ]
        rows.extend([(f"  policy: {rule}", "muted")] for rule in preview["redaction_rules"])
        rows.append([])
        rows.append([("Planned bundle contents", "strong")])
        for item in preview["sources"]:
            st = str(item.get("status") or "included")
            tone = (
                "ok"
                if st == "included"
                else ("muted" if st == "excluded" else ("bad" if st == "error" else "warn"))
            )
            detail = item.get("error") or item.get("reason")
            note = (
                f" ({detail})"
                if detail
                else (f" [{item['redactions']} redacted]" if item.get("redactions") else "")
            )
            note_tone = (
                "bad" if item.get("error") else ("warn" if item.get("redactions") else "muted")
            )
            rows.append(
                [
                    (f"  {st:9} ", tone),
                    (f"{item.get('kind') or '-'!s:8} ", "muted"),
                    (str(item.get("source") or "-"), ""),
                    (note, note_tone),
                ]
            )
        summary = f"Preview ready: {inc} source(s), {exc} excluded, {reds} redaction(s)"
        return summary, rows, preview

    def _bundle_collect(
        self,
        params: Mapping[str, Any],
        *,
        secrets: Sequence[str],
    ) -> tuple[str, list[Row], dict[str, Any]]:
        """Collect and redact a diagnostic support bundle to disk."""
        from ..diagnostics import bundle
        from ..runtime.control_token import read_token

        kwargs = self._bundle_args(params)
        token = next((tok for tok in secrets if tok), "") or read_token()
        manifest = asyncio.run(bundle.collect(**kwargs, token=token))
        sources = manifest.get("sources") or []
        ok_count = sum(1 for item in sources if item.get("status") == "ok")
        overall = str(manifest.get("status") or "partial")
        out_path = kwargs["output"]
        data = {
            "bundle": str(out_path),
            "manifest": str(out_path / "manifest.json"),
            "collection_status": overall,
            "sources": len(sources),
        }
        tone = "ok" if overall == "success" else "warn"
        rows: list[Row] = [
            [
                ("Diagnostic bundle written  ", "strong"),
                (str(out_path), "info"),
                (f"  ({overall}, {ok_count}/{len(sources)} ok)", tone),
            ]
        ]
        for item in sources:
            st = str(item.get("status") or "error")
            item_tone = "ok" if st == "ok" else ("muted" if st == "excluded" else "warn")
            detail = str(item.get("file") or item.get("error") or "-")
            rows.append(
                [
                    (f"  {st:9} ", item_tone),
                    (str(item.get("source") or "-"), ""),
                    (f"  {detail}", "muted" if item.get("file") else item_tone),
                ]
            )
        summary = f"Wrote bundle {out_path} ({overall}, {ok_count}/{len(sources)} sources ok)"
        return summary, rows, data
