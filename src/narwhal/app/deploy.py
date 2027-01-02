"""Deploy screen backend covering `deploy init/plan/run/down/roll`, SSH stages, and endpoints."""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import subprocess
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .. import backends
from ..deployment import logs as deploy_logs
from ..deployment.pipeline import graph as pipeline_graph
from ..deployment.pipeline import run_record
from ..deployment.pipeline.command_rows import decision_rows, live_rows, stage_rows
from ..deployment.pipeline.runner.contract import Decision, Observer, StageFailed
from ..deployment.spec import deploy_init, release_manifest
from ..deployment.spec.inputs import InputError
from ..dev import downloads
from ..dev import target as local_target
from ..dev.template import starts_directly
from ..files import replace_private, write_private
from ..fleet import endpoint, names
from ..redaction import Redactor
from ..simulation.cards import _catalog_entries
from .views import Row

CommandBuilder = Callable[[tuple[str, ...]], list[str]]


def app_defaults(cwd: Path | None = None) -> dict[str, Any]:
    """Dynamic local template metadata, valid backends, cards, and workspace files for UI forms."""
    base = (Path.cwd() if cwd is None else cwd).resolve()
    installed_map = local_target.installed()
    default_tpl = local_target.default_template()
    default_doc = installed_map[default_tpl]
    served_name = str((default_doc.get("model") or {}).get("served_name") or default_tpl)
    engine_count = int((default_doc.get("allocation") or {}).get("engine_count") or 1)
    port_base = int((default_doc.get("ports") or {}).get("router") or 18000)
    noun = "engine" if engine_count == 1 else "engines"
    start_note = f"{served_name} on {engine_count} {noun}"

    templates = [
        {
            "name": name,
            "model": str((doc.get("model") or {}).get("served_name") or name),
            "engines": int((doc.get("allocation") or {}).get("engine_count") or 1),
            "direct": starts_directly(doc),
        }
        for name, doc in installed_map.items()
    ]
    cards: list[dict[str, str]] = []
    for slug, entry in _catalog_entries():
        with contextlib.suppress(OSError, ValueError, TypeError):
            parsed = json.loads(entry.read_text(encoding="utf-8"))
            env_doc = parsed.get("environment") if isinstance(parsed, Mapping) else {}
            if isinstance(env_doc, Mapping):
                cards.append(
                    {
                        "slug": slug,
                        "label": slug,
                        "note": (
                            f"{env_doc.get('gpu_model') or 'GPU'} "
                            f"TP{env_doc.get('tp_size') or 1} · "
                            f"{env_doc.get('model') or slug} "
                            f"({env_doc.get('backend') or 'engine'})"
                        ),
                    }
                )
    workspace_cards: list[str] = []
    workspace_fleets: list[str] = []
    workspace_traces: list[str] = []
    ignored_dirs = frozenset({".git", ".venv", "node_modules", "__pycache__", "site", "dist"})

    def scan_dir(folder: Path, depth: int) -> None:
        if depth > 2:
            return
        try:
            children = sorted(folder.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        for candidate in children:
            name = candidate.name
            low = name.lower()
            if (
                name.startswith(".")
                or name in ignored_dirs
                or low.startswith(".env")
                or "secret" in low
                or "token" in low
                or "password" in low
            ):
                continue
            if candidate.is_dir():
                scan_dir(candidate, depth + 1)
                continue
            if not candidate.is_file():
                continue
            rel = str(candidate.relative_to(base))
            if low.endswith(".card.json") and len(workspace_cards) < 12:
                workspace_cards.append(rel)
            elif (
                low in ("narwhal-fleet.yaml", "narwhal-fleet.yml", "fleet.yaml", "fleet.json")
                and len(workspace_fleets) < 16
            ):
                workspace_fleets.append(rel)
            elif low.endswith((".jsonl", ".csv")) and len(workspace_traces) < 16:
                workspace_traces.append(rel)

    scan_dir(base, 0)

    return {
        "default_template": default_tpl,
        "served_name": served_name,
        "engine_count": engine_count,
        "port_base": port_base,
        "start_note": start_note,
        "templates": templates,
        "backends": sorted(backends.names()),
        "default_backend": backends.DEFAULT_BACKEND,
        "cards": cards,
        "workspace_cards": workspace_cards,
        "workspace_fleets": workspace_fleets,
        "workspace_traces": workspace_traces,
    }


def _opt_int(raw: Any, field_name: str) -> int | None:
    """Parse an optional integer form field or raise `ValueError`."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise ValueError(f"{field_name}: expected an integer")
    text = str(raw).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        raise ValueError(f"{field_name}: expected an integer, got {raw!r}") from None


def _opt_str(raw: Any) -> str | None:
    """Trim an optional string form field and return `None` when blank."""
    if raw is None:
        return None
    cleaned = str(raw).strip()
    return cleaned or None


def _safe_arg(value: str, label: str) -> str:
    """Reject leading-dash flag injection or control characters in `value`."""
    if value.startswith("-"):
        raise ValueError(f"{label} must not start with '-'")
    if any(ch in value for ch in ("\x00", "\n", "\r")):
        raise ValueError(f"{label} must not contain control characters")
    return value


def _parse_optional_blocks(
    params: Mapping[str, Any],
    *,
    target: str,
) -> tuple[
    dict[str, Any] | None,
    dict[str, Any] | None,
    dict[int, str],
    set[int],
    list[dict[str, Any]] | None,
]:
    """Validate optional warm-standby, autoscaling, and node-placement form inputs."""
    warm_block: dict[str, Any] | None = None
    if bool(params.get("warm_standby", False)):
        size_limit = _opt_str(params.get("warm_standby_size_limit"))
        if not size_limit:
            raise ValueError("--warm-standby requires a warm-standby size limit (e.g. 64Gi)")
        warm_block = {"enabled": True, "sizeLimit": size_limit}
        if tmpfs := _opt_str(params.get("warm_standby_tmpfs_path")):
            warm_block["tmpfsPath"] = tmpfs
        if (
            reserve := _opt_int(params.get("warm_standby_min_ram_reserve_gib"), "minRamGib")
        ) is not None:
            warm_block["minHostRamReserveGib"] = reserve

    auto_block: dict[str, Any] | None = None
    if bool(params.get("autoscale", False)):
        min_eng = _opt_int(params.get("min_engines"), "minEngines")
        max_eng = _opt_int(params.get("max_engines"), "maxEngines")
        if min_eng is None or max_eng is None:
            raise ValueError("--autoscale requires minEngines and maxEngines")
        auto_block = {"enabled": True, "minEngines": min_eng, "maxEngines": max_eng}
        if util := _opt_str(params.get("target_utilization")):
            auto_block["targetUtilization"] = util
        if stab := _opt_str(params.get("scale_down_stabilization")):
            auto_block["scaleDownStabilizationS"] = stab
        if poll := _opt_str(params.get("autoscale_poll_interval")):
            auto_block["pollIntervalS"] = poll
        if shapes_raw := _opt_str(params.get("swing_shapes")):
            shapes = [part.strip() for part in shapes_raw.split(",") if part.strip()]
            if shapes:
                auto_block["swingShapes"] = shapes

    node_roles: dict[int, str] = {}
    if roles_raw := _opt_str(params.get("node_roles")):
        for token in (part.strip() for part in roles_raw.split(",") if part.strip()):
            ordinal, role = deploy_init.parse_node_role(token)
            if ordinal in node_roles and node_roles[ordinal] != role:
                raise ValueError(f"conflicting node roles for engine {ordinal}")
            node_roles[ordinal] = role

    node_pins: set[int] = set()
    if pins_raw := _opt_str(params.get("node_pins")):
        for token in (part.strip() for part in pins_raw.split(",") if part.strip()):
            node_pins.add(deploy_init.parse_engine_ordinal(token))

    k8s_nodes: list[dict[str, Any]] | None = None
    if target == "kubernetes":
        nodes_raw = _opt_str(params.get("nodes"))
        explicit_names = [part.strip() for part in (nodes_raw or "").split(",") if part.strip()]
        if explicit_names:
            k8s_nodes = []
            for idx, node_name in enumerate(explicit_names, start=1):
                entry: dict[str, Any] = {"node": node_name}
                if idx in node_roles:
                    entry["role"] = node_roles[idx]
                if idx in node_pins:
                    entry["pin"] = True
                k8s_nodes.append(entry)
            for ordinal in sorted(node_roles):
                if ordinal > len(explicit_names):
                    raise ValueError(
                        f"node role engine {ordinal} exceeds {len(explicit_names)} nodes"
                    )
            for ordinal in sorted(node_pins):
                if ordinal > len(explicit_names):
                    raise ValueError(
                        f"node pin engine {ordinal} exceeds {len(explicit_names)} nodes"
                    )
        elif node_roles or node_pins:
            raise ValueError("node roles and pins require explicit node names on Kubernetes")

    return warm_block, auto_block, node_roles, node_pins, k8s_nodes


def write_fleet_from_form(
    params: Mapping[str, Any],
    *,
    get: downloads.Fetch | None = None,
    fetcher: Callable[[str], bytes] = release_manifest.fetch,
) -> tuple[str, list[Row], dict[str, Any]]:
    """Validate guided Deploy form inputs and write the exact `deploy init` `NarwhalFleet` file."""
    target = str(params.get("target") or "local").strip().lower()
    if target not in ("local", "ssh", "kubernetes"):
        raise ValueError(f"target must be local, ssh, or kubernetes, got {target!r}")

    if target == "local":
        run_raw = _opt_str(params.get("run")) or str(local_target.DEFAULT_RUN)
        directory = Path(run_raw).expanduser().absolute()
        template_name = _opt_str(params.get("template")) or local_target.default_template()
        if "/" in template_name:
            template_name = str(Path(template_name).expanduser().absolute())
        local_fields: dict[str, Any] = {}
        if (ec := _opt_int(params.get("engine_count"), "engineCount")) is not None:
            local_fields["engineCount"] = ec
        if (pb := _opt_int(params.get("port_base"), "portBase")) is not None:
            local_fields["portBase"] = pb
        if acc := _opt_str(params.get("accelerator")):
            local_fields["accelerator"] = acc
        if model_override := _opt_str(params.get("model")):
            local_fields["model"] = str(Path(model_override).expanduser().absolute())

        try:
            _, sha256 = local_target._read_template(template_name, directory)
            wanted = {"template": template_name, "templateSha256": sha256, **local_fields}
            out_path = directory / local_target.FLEET_FILE
            status = "written"
            if out_path.exists() and not bool(params.get("force", False)):
                found = local_target.read_document(out_path)
                existing = (found.get("spec") or {}).get("local") or {}
                differ = sorted(
                    k for k in set(wanted) | set(existing) if wanted.get(k) != existing.get(k)
                )
                if differ:
                    raise ValueError(
                        f"{out_path} already holds a fleet whose spec.local differs in "
                        f"{', '.join(differ)}; edit it, or name another run directory"
                    )
                status = "reused"
            else:
                local_target._checked(out_path, local_target._document(wanted))
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                writer = replace_private if bool(params.get("force", False)) else write_private
                writer(out_path, local_target.fleet_text(wanted))
        except InputError as exc:
            raise ValueError("; ".join(exc.problems)) from None

        downloaded: list[str] = []
        if get is not None or bool(params.get("fetch_assets", False)):
            loaded = local_target.load(out_path)
            downloaded = local_target.fetch(loaded, directory, get or downloads.fetch)["downloaded"]

        verb = "Wrote" if status == "written" else "Reused"
        summary = f"{verb} {out_path} (template {template_name})"
        rows: list[Row] = [
            [(f"{verb} local fleet file  ", "ok"), (str(out_path), "info")],
            [
                ("  run directory  ", "muted"),
                (str(directory), "strong"),
                ("   template  ", "muted"),
                (template_name, "strong"),
            ],
            [
                ("  nothing started yet  ", "info"),
                ("select Plan to preview stages or Start to launch the fleet", "muted"),
            ],
        ]
        return (
            summary,
            rows,
            {
                "target": "local",
                "status": status,
                "out": str(out_path),
                "fleet": str(out_path),
                "run": str(directory),
                "template": template_name,
                "template_sha256": sha256,
                "downloaded": downloaded,
            },
        )

    out_raw = _opt_str(params.get("out")) or _opt_str(params.get("fleet")) or deploy_init.FLEET_FILE
    out_path = Path(out_raw).expanduser()
    backend_val = _opt_str(params.get("backend")) or ""
    if backend_val == "auto":
        backend_val = ""
    transport_val = _opt_str(params.get("transport"))
    if transport_val == "auto":
        transport_val = None
    gpus_per = _opt_int(params.get("gpus_per_engine"), "gpusPerEngine")
    ttft_s = _opt_str(params.get("ttft_s"))
    tpot_s = _opt_str(params.get("tpot_s"))
    release_ver = _opt_str(params.get("release"))
    release_file_raw = _opt_str(params.get("release_manifest"))
    release_file = Path(release_file_raw).expanduser() if release_file_raw else None
    skip_sig = bool(params.get("skip_signature_check", False))
    if skip_sig and release_file is None:
        raise ValueError("--skip-signature-check requires a local release manifest file")
    warm_block, auto_block, node_roles, node_pins, k8s_nodes = _parse_optional_blocks(
        params, target=target
    )

    if target == "kubernetes":
        namespace = _opt_str(params.get("namespace")) or deploy_init.KUBERNETES_NAMESPACE
        model_claim = _opt_str(params.get("model_claim")) or deploy_init.KUBERNETES_MODEL_CLAIM
        model_val = _opt_str(params.get("model"))
        engines_val = _opt_int(params.get("engines"), "engines")
        written = deploy_init.kubernetes_init(
            out_path,
            namespace=namespace,
            model=model_val,
            model_claim=model_claim,
            backend=backend_val,
            transport=transport_val,
            engines=engines_val,
            gpus_per_engine=gpus_per,
            ttft_s=ttft_s,
            tpot_s=tpot_s,
            release=release_ver,
            release_file=release_file,
            fetcher=fetcher,
            signed=not skip_sig,
            force=bool(params.get("force", False)),
            warm_standby=warm_block,
            autoscaling=auto_block,
            nodes=k8s_nodes,
        )
    else:
        hosts_raw = _opt_str(params.get("hosts")) or ""
        hosts_list = [h.strip() for h in hosts_raw.split(",") if h.strip()]
        known_hosts = _opt_str(params.get("known_hosts")) or ""
        if not known_hosts:
            raise ValueError("--known-hosts: enter the SSH known_hosts file path")
        written = deploy_init.ssh_init(
            out_path,
            hosts_list,
            _opt_str(params.get("model")),
            known_hosts=known_hosts,
            jump=_opt_str(params.get("jump")),
            engine_key=bool(params.get("engine_key", False)),
            backend=backend_val,
            transport=transport_val,
            release=release_ver,
            release_file=release_file,
            model_token_env=_opt_str(params.get("model_token_env")),
            name=_opt_str(params.get("name")),
            router_pair=bool(params.get("router_pair", False)),
            gpus_per_engine=gpus_per,
            interface=_opt_str(params.get("interface")),
            ttft_s=ttft_s,
            tpot_s=tpot_s,
            warm_standby=warm_block,
            autoscaling=auto_block,
            node_roles=node_roles,
            node_pins=sorted(node_pins),
            fetcher=fetcher,
            signed=not skip_sig,
        )

    rows = [[(f"Wrote {target} fleet manifest  ", "ok"), (str(written.out), "info")]]
    for label, value in written.facts:
        rows.append([(f"  {label:14}", "muted"), (value, "strong")])
    for warning in written.warnings:
        rows.append([("  warning: ", "warn"), (warning, "warn")])
    rows.append(
        [
            ("  nothing started yet  ", "info"),
            ("select Plan to inspect stages or Start to run deployment", "muted"),
        ]
    )
    summary = f"Wrote {written.out} for {target}"
    return summary, rows, written.data()


class _AppStageObserver(Observer):
    """Stage-graph observer emitting live stage state updates to the Ink Deploy screen."""

    def __init__(
        self,
        graph: pipeline_graph.StageGraph,
        emit: Callable[[list[dict[str, Any]], str], None],
    ) -> None:
        self._lock = threading.Lock()
        self._order = list(graph.order())
        self._states: dict[str, str] = dict.fromkeys(self._order, "pending")
        self._details: dict[str, str] = {}
        self._current = ""
        self._emit = emit

    def snapshot(self) -> tuple[list[dict[str, Any]], str]:
        """Return a thread-safe copy of ordered stage rows and active stage name."""
        with self._lock:
            rows = [
                {
                    "stage": name,
                    "state": self._states.get(name, "pending"),
                    "detail": self._details.get(name, ""),
                }
                for name in self._order
            ]
            return rows, self._current

    def _push(self) -> None:
        """Emit the current stage snapshot to the UI progress callback."""
        rows, current = self.snapshot()
        self._emit(rows, current)

    def begin(
        self,
        stages: Sequence[pipeline_graph.Stage],
        record: Mapping[str, Any],
        instances: Mapping[str, Sequence[str]],
    ) -> None:
        """Initialize stage order when a run begins."""
        _ = (record, instances)
        with self._lock:
            names_in_run = [st.name for st in stages]
            if names_in_run:
                self._order = names_in_run
                for st_name in names_in_run:
                    self._states.setdefault(st_name, "pending")
        self._push()

    def stage(self, name: str, instances: Sequence[str]) -> None:
        """Mark stage `name` active as the runner visits it."""
        with self._lock:
            self._current = name
            if name not in self._states:
                self._order.append(name)
                self._states[name] = "pending"
            if instances:
                self._details[name] = ", ".join(instances)
        self._push()

    def decided(self, decision: Decision) -> None:
        """Record reused/skipped stage decisions on resume."""
        stage_name = decision.key.partition("/")[0]
        with self._lock:
            if not decision.ran and self._states.get(stage_name) in ("pending", None):
                self._states[stage_name] = "skipped"
                if decision.reasons:
                    self._details[stage_name] = decision.reasons[0]
        self._push()

    def started(self, stage: str, instance: str, attempt: int) -> None:
        """Mark `stage` running when an attempt begins."""
        with self._lock:
            self._current = stage
            self._states[stage] = "running"
            suffix = f" (attempt {attempt})" if attempt > 1 else ""
            self._details[stage] = f"{instance}{suffix}".strip()
        self._push()

    def passed(self, stage: str, instance: str) -> None:
        """Mark `stage` passed when its action completes."""
        _ = instance
        with self._lock:
            self._states[stage] = "passed"
        self._push()

    def ended(self, stage: str, instance: str, status: str) -> None:
        """Record non-passing terminal status for `stage`."""
        _ = instance
        with self._lock:
            if status == run_record.PASSED:
                self._states[stage] = "passed"
            else:
                self._states[stage] = "failed"
                self._details[stage] = status
        self._push()

    def mark_failed(self, stage: str, cause: str) -> list[dict[str, Any]]:
        """Force `stage` into `'failed'` state with `cause` and return updated stage rows."""
        with self._lock:
            chosen = stage or self._current or (self._order[0] if self._order else "run")
            if chosen not in self._states:
                self._order.append(chosen)
            self._states[chosen] = "failed"
            self._details[chosen] = cause
            self._current = chosen
        rows, _ = self.snapshot()
        return rows


class DeployManager:
    """Stateful handler for Deploy screen setup, plans, live stage runs, and fleet endpoints."""

    def __init__(self, command_builder: CommandBuilder) -> None:
        self._command = command_builder
        self._lock = threading.Lock()
        self._run_thread: threading.Thread | None = None
        self._running = False
        self._active_proc: subprocess.Popen[str] | None = None

    @property
    def busy(self) -> bool:
        """Whether a `deploy run` job is currently executing."""
        with self._lock:
            return self._running and self._run_thread is not None and self._run_thread.is_alive()

    def close_all(self) -> None:
        """Terminate any active child `deploy` subprocess when the app closes."""
        with self._lock:
            proc = self._active_proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(3)

    def _run_cli_json(self, argv: tuple[str, ...]) -> tuple[int, dict[str, Any], str]:
        """Execute `narwhal <argv> --format json` and parse its result envelope."""
        proc = subprocess.Popen(
            self._command((*argv, "--format", "json")),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        with self._lock:
            self._active_proc = proc
        try:
            stdout, stderr = proc.communicate()
        finally:
            with self._lock:
                if self._active_proc is proc:
                    self._active_proc = None
        parsed: dict[str, Any] = {}
        with contextlib.suppress(ValueError):
            loaded = json.loads(stdout)
            if isinstance(loaded, dict):
                parsed = loaded
        return proc.returncode, parsed, stderr.strip()

    def execute(
        self,
        op: str,
        params: Mapping[str, Any],
        *,
        secrets: Sequence[str] = (),
        get: downloads.Fetch | None = None,
        fetcher: Callable[[str], bytes] = release_manifest.fetch,
    ) -> dict[str, Any]:
        """Execute a synchronous Deploy or multi-fleet operation and return `deploy_result`."""
        redactor = Redactor(secrets)
        try:
            summary, rows, data = self._dispatch(op, params, get=get, fetcher=fetcher)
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
            "type": "deploy_result",
            "op": op,
            "ok": ok,
            "summary": redactor.text(summary),
            "error": error,
            "rows": safe_rows,
            "data": redactor.value(data) if isinstance(data, dict) else {},
        }

    def _dispatch(
        self,
        op: str,
        params: Mapping[str, Any],
        *,
        get: downloads.Fetch | None,
        fetcher: Callable[[str], bytes],
    ) -> tuple[str, list[Row], dict[str, Any]]:
        """Route `op` to its target-specific Deploy or multi-fleet handler."""
        if op == "init":
            return write_fleet_from_form(params, get=get, fetcher=fetcher)
        if op == "plan":
            return self._plan(params)
        if op == "status":
            return self._status(params)
        if op == "logs":
            return self._logs(params)
        if op == "down":
            return self._down(params)
        if op in ("roll", "discover", "access", "transfer-measure", "cache-groups", "fabric"):
            return self._ssh_or_cluster_op(op, params)
        if op == "fleets_list":
            return self._fleets_list()
        if op == "fleets_add":
            return self._fleets_add(params)
        if op == "fleets_forget":
            return self._fleets_forget(params)
        if op == "endpoint_status":
            return self._endpoint_status()
        if op == "endpoint_up":
            return self._endpoint_up(params)
        if op == "endpoint_down":
            return self._endpoint_down()
        raise ValueError(f"unknown deploy operation: {op}")

    def _plan(self, params: Mapping[str, Any]) -> tuple[str, list[Row], dict[str, Any]]:
        """Preview `deploy plan` stages without starting any deployment process."""
        target = str(params.get("target") or "local").strip().lower()
        if target == "local":
            run_raw = _opt_str(params.get("run")) or str(local_target.DEFAULT_RUN)
            directory = Path(run_raw).expanduser().absolute()
            fleet_path = directory / local_target.FLEET_FILE
            if fleet_path.is_file():
                try:
                    fleet = local_target.load(fleet_path)
                except InputError as exc:
                    raise ValueError("; ".join(exc.problems)) from None
            else:
                tpl = _opt_str(params.get("template")) or local_target.default_template()
                try:
                    _, sha = local_target._read_template(tpl, directory)
                    wanted: dict[str, Any] = {"template": tpl, "templateSha256": sha}
                    if (ec := _opt_int(params.get("engine_count"), "engineCount")) is not None:
                        wanted["engineCount"] = ec
                    if (pb := _opt_int(params.get("port_base"), "portBase")) is not None:
                        wanted["portBase"] = pb
                    if acc := _opt_str(params.get("accelerator")):
                        wanted["accelerator"] = acc
                    if mod := _opt_str(params.get("model")):
                        wanted["model"] = str(Path(mod).expanduser().absolute())
                    fleet = local_target._checked(fleet_path, local_target._document(wanted))
                except InputError as exc:
                    raise ValueError("; ".join(exc.problems)) from None
            planned = local_target.plan(fleet, directory)
            if planned.result is not None:
                stage_items = decision_rows(planned.result.decisions)
                notes = list(planned.result.notes)
            else:
                reason = (
                    "no fleet is up, so run starts a new one"
                    if planned.instance == "reused"
                    else f"run writes the instance from {fleet.path} first"
                )
                stage_items = [
                    {"stage": st, "runs": True, "reasons": [reason]} for st in planned.stages
                ]
                notes = []
            rows: list[Row] = [
                [("Deploy plan (local)  ", "strong"), (str(directory), "info")],
            ]
            for item in stage_items:
                runs = bool(item.get("runs"))
                reasons = ", ".join(str(r) for r in (item.get("reasons") or ()))
                rows.append(
                    [
                        (f"  {item.get('stage')!s:18}", "strong"),
                        ("runs  " if runs else "reuses", "info" if runs else "ok"),
                        (f"  {reasons}", "muted"),
                    ]
                )
            rows.extend([[("  note: ", "muted"), (note, "muted")] for note in notes])
            rows.extend(
                [[("  problem: ", "bad"), (problem, "bad")] for problem in planned.problems]
            )
            if planned.problems:
                raise ValueError("; ".join(planned.problems))
            return (
                f"Plan ready: {sum(1 for s in stage_items if s.get('runs'))} stage(s) to run",
                rows,
                {"target": "local", "run": str(directory), "stages": stage_items, "notes": notes},
            )

        fleet_raw = _safe_arg(
            _opt_str(params.get("fleet")) or _opt_str(params.get("out")) or deploy_init.FLEET_FILE,
            "fleet",
        )
        argv: list[str] = [
            "deploy",
            "plan",
            "--target",
            _safe_arg(target, "target"),
            "--fleet",
            fleet_raw,
        ]
        if opt_run := _opt_str(params.get("run")):
            argv.extend(["--run", _safe_arg(opt_run, "run")])
        if until := _opt_str(params.get("until")):
            argv.extend(["--until", _safe_arg(until, "until")])
        if rel_file := _opt_str(params.get("release_manifest")):
            argv.extend(["--release-manifest", _safe_arg(rel_file, "release_manifest")])
            if bool(params.get("skip_signature_check", False)):
                argv.append("--skip-signature-check")
        code, doc, stderr = self._run_cli_json(tuple(argv))
        if code != 0:
            errs = [
                str(e.get("message"))
                for e in (doc.get("errors") or ())
                if isinstance(e, Mapping) and e.get("message")
            ]
            raise ValueError("; ".join(errs) or stderr or f"deploy plan exited {code}")
        raw_data = doc.get("data")
        data: dict[str, Any] = dict(raw_data) if isinstance(raw_data, Mapping) else {}
        stages_list = list(data.get("stages") or ())
        rows = [[(f"Deploy plan ({target})  ", "strong"), (fleet_raw, "info")]]
        for item in stages_list:
            if not isinstance(item, Mapping):
                continue
            runs = bool(item.get("runs", True))
            reasons = ", ".join(str(r) for r in (item.get("reasons") or ()))
            rows.append(
                [
                    (f"  {item.get('stage') or item.get('name')!s:20}", "strong"),
                    ("runs  " if runs else "reuses", "info" if runs else "ok"),
                    (f"  {reasons}", "muted"),
                ]
            )
        for note in data.get("notes") or ():
            rows.append([("  note: ", "muted"), (str(note), "muted")])
        return f"Plan ready for {fleet_raw}", rows, data

    def _status(self, params: Mapping[str, Any]) -> tuple[str, list[Row], dict[str, Any]]:
        """Inspect recorded stage states and live process health for `params`."""
        target = str(params.get("target") or "local").strip().lower()
        if target == "local":
            run_raw = _opt_str(params.get("run")) or str(local_target.DEFAULT_RUN)
            directory = Path(run_raw).expanduser().absolute()
            found = local_target.status(directory)
            record = found.pop("record")
            checks = found.pop("checks")
            st_rows: list[dict[str, Any]] = []
            if record is not None and "run" in found:
                st_rows, _ = stage_rows(record, Path(found["run"]) / local_target.launch.RECORD)
            live = live_rows(checks)
            overall = str(found.get("status") or "stopped")
            tone = "ok" if overall == "ready" else ("warn" if overall == "degraded" else "muted")
            rows: list[Row] = [
                [("Local deployment  ", "strong"), (overall, tone), (f"  {directory}", "muted")]
            ]
            for st in st_rows:
                st_status = str(st.get("status") or "pending")
                st_tone = (
                    "ok" if st_status == "passed" else ("bad" if st_status == "failed" else "muted")
                )
                rows.append([(f"  {st.get('stage')!s:18}", "strong"), (st_status, st_tone)])
            for item in live:
                lv_state = str(item.get("state") or "")
                lv_tone = "ok" if lv_state in ("live", "ready", "passed") else "warn"
                rows.append(
                    [
                        (f"  live {item.get('key')!s:14}", "muted"),
                        (lv_state, lv_tone),
                        (f"  {item.get('detail') or ''}", "muted"),
                    ]
                )
            data = {**found, "stages": st_rows, "live": live, "run": str(directory)}
            return f"Local deployment is {overall}", rows, data

        fleet_raw = _safe_arg(
            _opt_str(params.get("fleet")) or _opt_str(params.get("out")) or deploy_init.FLEET_FILE,
            "fleet",
        )
        argv = ["deploy", "status", "--target", _safe_arg(target, "target"), "--fleet", fleet_raw]
        if opt_run := _opt_str(params.get("run")):
            argv.extend(["--run", _safe_arg(opt_run, "run")])
        if target == "kubernetes" and (ns := _opt_str(params.get("namespace"))):
            argv.extend(["--namespace", _safe_arg(ns, "namespace")])
        code, doc, stderr = self._run_cli_json(tuple(argv))
        raw_data = doc.get("data")
        data = dict(raw_data) if isinstance(raw_data, Mapping) else {}
        if code not in (0, 1, 3) and not data:
            errs = [
                str(e.get("message"))
                for e in (doc.get("errors") or ())
                if isinstance(e, Mapping) and e.get("message")
            ]
            raise ValueError("; ".join(errs) or stderr or f"deploy status exited {code}")
        overall = str(data.get("state") or data.get("status") or doc.get("status") or "unknown")
        tone = "ok" if overall in ("ready", "running", "success") else "warn"
        rows = [
            [(f"Deployment ({target})  ", "strong"), (overall, tone), (f"  {fleet_raw}", "muted")]
        ]
        for st in data.get("stages") or ():
            if isinstance(st, Mapping):
                st_state = str(st.get("status") or st.get("state") or "-")
                rows.append([(f"  {st.get('stage')!s:20}", "strong"), (st_state, "")])
        return f"Deployment status: {overall}", rows, data

    def _logs(self, params: Mapping[str, Any]) -> tuple[str, list[Row], dict[str, Any]]:
        """Read redacted deployment or role logs for `params`."""
        target = str(params.get("target") or "local").strip().lower()
        stage = _opt_str(params.get("stage"))
        role = _opt_str(params.get("role"))
        tail = _opt_int(params.get("tail"), "tail") or 40
        if target == "local":
            run_raw = _opt_str(params.get("run")) or str(local_target.DEFAULT_RUN)
            directory = Path(run_raw).expanduser().absolute()
            redactor = deploy_logs.build_redactor(
                os.environ, extra_secrets=deploy_logs.local_secrets(directory)
            )
            lines = deploy_logs.read_local_logs(
                directory, redactor, stage=stage, role=role, tail=tail
            )
            if not lines:
                return (
                    "No matching deployment logs",
                    [[("No matching deployment log lines yet.", "muted")]],
                    {"lines": []},
                )
            rows: list[Row] = [
                [
                    (f"{line.timestamp} " if line.timestamp else "", "muted"),
                    (f"{redactor.text(line.source)} ", "info"),
                    (redactor.text(line.text), ""),
                ]
                for line in lines
            ]
            return (
                f"Read {len(lines)} log line(s)",
                rows,
                {"lines": [line.as_dict() for line in lines]},
            )
        fleet_raw = _safe_arg(
            _opt_str(params.get("fleet")) or _opt_str(params.get("out")) or deploy_init.FLEET_FILE,
            "fleet",
        )
        argv = [
            "deploy",
            "logs",
            "--target",
            _safe_arg(target, "target"),
            "--fleet",
            fleet_raw,
            "--tail",
            str(tail),
        ]
        if opt_run := _opt_str(params.get("run")):
            argv.extend(["--run", _safe_arg(opt_run, "run")])
        if stage:
            argv.extend(["--stage", _safe_arg(stage, "stage")])
        if role:
            argv.extend(["--role", _safe_arg(role, "role")])
        if target == "kubernetes" and (ns := _opt_str(params.get("namespace"))):
            argv.extend(["--namespace", _safe_arg(ns, "namespace")])
        code, doc, stderr = self._run_cli_json(tuple(argv))
        if code != 0:
            errs = [
                str(e.get("message"))
                for e in (doc.get("errors") or ())
                if isinstance(e, Mapping) and e.get("message")
            ]
            raise ValueError("; ".join(errs) or stderr or f"deploy logs exited {code}")
        raw_data = doc.get("data")
        data: dict[str, Any] = dict(raw_data) if isinstance(raw_data, Mapping) else {}
        raw_lines = list(data.get("lines") or ())
        rows = [
            [
                (f"{item.get('timestamp')} " if item.get("timestamp") else "", "muted"),
                (f"{item.get('source') or '-'} ", "info"),
                (str(item.get("text") or ""), ""),
            ]
            for item in raw_lines
            if isinstance(item, Mapping)
        ] or [[("No matching deployment log lines yet.", "muted")]]
        return f"Read {len(raw_lines)} log line(s)", rows, data

    def _down(self, params: Mapping[str, Any]) -> tuple[str, list[Row], dict[str, Any]]:
        """Stop a deployed fleet and optionally delete its local or cluster state."""
        target = str(params.get("target") or "local").strip().lower()
        delete = bool(params.get("delete", False))
        if target == "local":
            run_raw = _opt_str(params.get("run")) or str(local_target.DEFAULT_RUN)
            directory = Path(run_raw).expanduser().absolute()
            found = local_target.down(directory, delete=delete)
            state_str = str(found.get("status") or "stopped")
            stopped = [str(s) for s in (found.get("stopped") or ())]
            rows: list[Row] = [
                [("Local fleet stopped  ", "ok"), (f"{directory} ({state_str})", "muted")],
                *([(f"  stopped {name}", "ok")] for name in stopped),
            ]
            return f"Stopped local fleet ({state_str})", rows, {**found, "run": str(directory)}
        fleet_raw = _safe_arg(
            _opt_str(params.get("fleet")) or _opt_str(params.get("out")) or deploy_init.FLEET_FILE,
            "fleet",
        )
        argv = [
            "deploy",
            "down",
            "--target",
            _safe_arg(target, "target"),
            "--fleet",
            fleet_raw,
            "--yes",
        ]
        if opt_run := _opt_str(params.get("run")):
            argv.extend(["--run", _safe_arg(opt_run, "run")])
        if delete and target == "kubernetes":
            argv.append("--delete")
        code, doc, stderr = self._run_cli_json(tuple(argv))
        if code != 0:
            errs = [
                str(e.get("message"))
                for e in (doc.get("errors") or ())
                if isinstance(e, Mapping) and e.get("message")
            ]
            raise ValueError("; ".join(errs) or stderr or f"deploy down exited {code}")
        raw_data = doc.get("data")
        data: dict[str, Any] = dict(raw_data) if isinstance(raw_data, Mapping) else {}
        return (
            f"Stopped {target} fleet ({fleet_raw})",
            [[(f"Stopped {target} fleet {fleet_raw}", "ok")]],
            data,
        )

    def _ssh_or_cluster_op(
        self, op: str, params: Mapping[str, Any]
    ) -> tuple[str, list[Row], dict[str, Any]]:
        """Run `deploy roll/discover/access/transfer-measure/cache-groups/fabric` via CLI JSON."""
        target = str(params.get("target") or "ssh").strip().lower()
        if target == "local":
            target = "ssh"
        if op != "roll" and target != "ssh":
            raise ValueError(f"deploy {op} applies to SSH fleets")
        fleet_raw = _safe_arg(
            _opt_str(params.get("fleet")) or _opt_str(params.get("out")) or deploy_init.FLEET_FILE,
            "fleet",
        )
        argv: list[str] = ["deploy", op, "--fleet", fleet_raw]
        if op == "roll":
            argv.extend(["--target", _safe_arg(target, "target")])
            if batch := _opt_int(params.get("batch_size"), "batchSize"):
                argv.extend(["--batch-size", str(batch)])
        if run_raw := _opt_str(params.get("run")):
            argv.extend(["--run", _safe_arg(run_raw, "run")])
        if rel_file := _opt_str(params.get("release_manifest")):
            argv.extend(["--release-manifest", _safe_arg(rel_file, "release_manifest")])
            if bool(params.get("skip_signature_check", False)):
                argv.append("--skip-signature-check")
        code, doc, stderr = self._run_cli_json(tuple(argv))
        if code != 0:
            errs = [
                str(e.get("message"))
                for e in (doc.get("errors") or ())
                if isinstance(e, Mapping) and e.get("message")
            ]
            raise ValueError("; ".join(errs) or stderr or f"deploy {op} exited {code}")
        raw_data = doc.get("data")
        data: dict[str, Any] = dict(raw_data) if isinstance(raw_data, Mapping) else {}
        rows: list[Row] = [[(f"deploy {op} completed  ", "ok"), (fleet_raw, "info")]]
        for key, val in list(data.items())[:14]:
            if isinstance(val, (str, int, float, bool)):
                rows.append([(f"  {key:20}", "muted"), (str(val), "")])
        return f"deploy {op} completed", rows, data

    @staticmethod
    def _fleets_list() -> tuple[str, list[Row], dict[str, Any]]:
        """List saved named fleets alongside the local multi-fleet HAProxy endpoint state."""
        saved_map = dict(sorted(names.load().items()))
        ep_doc = endpoint.status()
        rows: list[Row] = [[("Saved fleets", "strong")]]
        if not saved_map:
            rows.append([("  No fleets saved yet. Add one below or press a on Home.", "muted")])
        else:
            for fleet_name, item in saved_map.items():
                url_note = f"  ({item.url})" if item.url else ""
                rows.append(
                    [
                        (f"  {fleet_name:16}", "strong"),
                        (f"{item.target:12}", "info"),
                        (item.location, ""),
                        (url_note, "muted"),
                    ]
                )
        rows.append([])
        ep_state = str(ep_doc.get("status") or "stopped")
        ep_tone = "ok" if ep_state == "running" else ("warn" if ep_state == "degraded" else "muted")
        rows.append(
            [
                ("Multi-fleet endpoint  ", "strong"),
                (ep_state, ep_tone),
                (f"  {ep_doc.get('url') or endpoint.DEFAULT_BIND}", "info"),
                ("  (no client authentication; loopback by default)", "muted"),
            ]
        )
        rows.extend(
            [
                [
                    (f"  {ep_fleet.get('fleet')!s:16}", "strong"),
                    (f"weight {ep_fleet.get('weight', 1)!s:5}", "ok"),
                    (f"slots {ep_fleet.get('slots') or '-'!s:6}", "muted"),
                    (f"model {ep_fleet.get('model') or '-'}  ", ""),
                    (str(ep_fleet.get("address") or ""), "muted"),
                ]
                for ep_fleet in (ep_doc.get("fleets") or ())
                if isinstance(ep_fleet, Mapping)
            ]
        )
        data = {
            "fleets": [
                {"name": n, "target": s.target, "location": s.location, "url": s.url}
                for n, s in saved_map.items()
            ],
            "endpoint": ep_doc,
        }
        return f"{len(saved_map)} saved fleet(s); endpoint {ep_state}", rows, data

    def _fleets_add(self, params: Mapping[str, Any]) -> tuple[str, list[Row], dict[str, Any]]:
        """Save a named fleet entry in `fleets.json` and return the updated list."""
        fleet_name = _opt_str(params.get("name"))
        if not fleet_name:
            raise ValueError("enter a fleet name")
        location = _opt_str(params.get("location"))
        namespace = _opt_str(params.get("namespace"))
        url = _opt_str(params.get("url"))
        saved = names.add(fleet_name, location, namespace, url=url)
        _, rows, data = self._fleets_list()
        return f"Saved fleet {fleet_name} ({saved.location})", rows, data

    def _fleets_forget(self, params: Mapping[str, Any]) -> tuple[str, list[Row], dict[str, Any]]:
        """Remove a saved fleet name from `fleets.json` without stopping its processes."""
        fleet_name = _opt_str(params.get("name"))
        if not fleet_name:
            raise ValueError("enter the saved fleet name to forget")
        known = names.load()
        if fleet_name not in known:
            raise ValueError(f"no fleet is named {fleet_name}")
        gone = known.pop(fleet_name)
        names.save(known)
        _, rows, data = self._fleets_list()
        return f"Forgot saved name {fleet_name} ({gone.location})", rows, data

    def _endpoint_status(self) -> tuple[str, list[Row], dict[str, Any]]:
        """Return saved fleets and the current multi-fleet HAProxy endpoint status."""
        return self._fleets_list()

    def _endpoint_up(self, params: Mapping[str, Any]) -> tuple[str, list[Row], dict[str, Any]]:
        """Start or update the local HAProxy multi-fleet endpoint."""
        raw_names = _opt_str(params.get("fleets")) or ""
        selected = [part.strip() for part in raw_names.split(",") if part.strip()]
        bind = _opt_str(params.get("bind")) or endpoint.DEFAULT_BIND
        raw_urls = _opt_str(params.get("urls")) or ""
        overrides = endpoint.parse_url_overrides(
            [part.strip() for part in raw_urls.split(",") if part.strip()]
        )
        doc = endpoint.up(selected, bind=bind, url_overrides=overrides)
        _, rows, data = self._fleets_list()
        data["endpoint"] = doc
        return f"Multi-fleet endpoint {doc.get('status')} at {doc.get('url')}", rows, data

    def _endpoint_down(self) -> tuple[str, list[Row], dict[str, Any]]:
        """Stop the local HAProxy multi-fleet endpoint and close its SSH forwards."""
        doc = endpoint.down()
        _, rows, data = self._fleets_list()
        data["endpoint"] = doc
        msg = (
            f"Stopped multi-fleet endpoint at {doc.get('bind') or endpoint.DEFAULT_BIND}"
            if doc.get("stopped")
            else "Multi-fleet endpoint is already stopped"
        )
        return msg, rows, data

    def start_run(
        self,
        params: Mapping[str, Any],
        *,
        secrets: Sequence[str] = (),
        on_progress: Callable[[dict[str, Any]], None],
        on_done: Callable[[dict[str, Any]], None],
        get: downloads.Fetch | None = None,
    ) -> None:
        """Execute `deploy run` asynchronously, streaming stage updates and failure logs."""

        def finish_run(msg: dict[str, Any]) -> None:
            with self._lock:
                self._running = False
            on_done(msg)

        def worker() -> None:
            try:
                target = str(params.get("target") or "local").strip().lower()
                fleet_name = _opt_str(params.get("fleet_name")) or _opt_str(params.get("save_as"))
                if target == "local":
                    self._run_local_stages(
                        params,
                        fleet_name=fleet_name,
                        secrets=secrets,
                        on_progress=on_progress,
                        on_done=finish_run,
                        get=get,
                    )
                else:
                    self._run_remote_stages(
                        target,
                        params,
                        fleet_name=fleet_name,
                        secrets=secrets,
                        on_progress=on_progress,
                        on_done=finish_run,
                    )
            finally:
                with self._lock:
                    self._running = False

        with self._lock:
            if self._running and self._run_thread is not None and self._run_thread.is_alive():
                already_busy = True
            else:
                already_busy = False
                self._running = True
                thread = threading.Thread(target=worker, name="app-deploy-run", daemon=True)
                self._run_thread = thread
        if already_busy:
            on_done(
                {
                    "type": "deploy_progress",
                    "running": False,
                    "ok": False,
                    "target": str(params.get("target") or "local"),
                    "run": str(params.get("run") or ""),
                    "stages": [],
                    "current_stage": "",
                    "failed_stage": "",
                    "failure_cause": "a deployment is already running",
                    "stage_log": [],
                    "can_resume": False,
                    "summary": "",
                }
            )
            return
        thread.start()

    def _run_local_stages(
        self,
        params: Mapping[str, Any],
        *,
        fleet_name: str | None,
        secrets: Sequence[str] = (),
        on_progress: Callable[[dict[str, Any]], None],
        on_done: Callable[[dict[str, Any]], None],
        get: downloads.Fetch | None,
    ) -> None:
        """Execute local deployment stages with live observer progress and failure log capture."""
        run_raw = _opt_str(params.get("run")) or str(local_target.DEFAULT_RUN)
        directory = Path(run_raw).expanduser().absolute()
        fleet_path = directory / local_target.FLEET_FILE
        is_resume = bool(params.get("resume", False))
        redactor = deploy_logs.build_redactor(
            os.environ,
            extra_secrets=(*secrets, *deploy_logs.local_secrets(directory)),
        )
        try:
            if not is_resume or not fleet_path.is_file():
                write_fleet_from_form(
                    {**params, "target": "local", "run": str(directory), "force": True}
                )
            fleet = local_target.load(fleet_path)
        except Exception as exc:
            cause = redactor.text(
                "; ".join(exc.problems) if isinstance(exc, InputError) else str(exc)
            )
            on_done(
                {
                    "type": "deploy_progress",
                    "running": False,
                    "ok": False,
                    "target": "local",
                    "run": str(directory),
                    "stages": [{"stage": "init", "state": "failed", "detail": cause}],
                    "current_stage": "init",
                    "failed_stage": "init",
                    "failure_cause": cause,
                    "stage_log": [],
                    "can_resume": False,
                    "summary": "",
                }
            )
            return

        def push(stages_rows: list[dict[str, Any]], current: str) -> None:
            on_progress(
                {
                    "type": "deploy_progress",
                    "running": True,
                    "ok": True,
                    "target": "local",
                    "run": str(directory),
                    "stages": stages_rows,
                    "current_stage": current,
                    "failed_stage": "",
                    "failure_cause": "",
                    "stage_log": [],
                    "can_resume": False,
                    "summary": f"Running stage {current or 'prepare'}...",
                }
            )

        observer = _AppStageObserver(fleet.graph, push)
        initial_rows, _ = observer.snapshot()
        push(initial_rows, "prepare")

        try:
            result = local_target.run(
                fleet,
                directory,
                alongside=bool(params.get("alongside", False)),
                get=get or downloads.fetch,
                observer=observer,
            )
        except Exception as exc:
            raw_stage = getattr(exc, "run_stage", None)
            if not isinstance(raw_stage, str) and isinstance(exc, StageFailed):
                raw_stage = exc.key.partition("/")[0]
            failed_stage = raw_stage if isinstance(raw_stage, str) else observer.snapshot()[1]
            log_redactor = deploy_logs.build_redactor(
                os.environ,
                extra_secrets=(*secrets, *deploy_logs.local_secrets(directory)),
            )
            cause = log_redactor.text(str(exc) or type(exc).__name__)
            stages_after = observer.mark_failed(failed_stage, cause)
            log_lines: list[str] = []
            with contextlib.suppress(Exception):
                entries = deploy_logs.read_local_logs(
                    directory, log_redactor, stage=failed_stage or None, tail=20
                )
                if not entries:
                    entries = deploy_logs.read_local_logs(
                        directory, log_redactor, targets=("all",), tail=20
                    )
                log_lines = [f"{item.source}: {log_redactor.text(item.text)}" for item in entries]
            on_done(
                {
                    "type": "deploy_progress",
                    "running": False,
                    "ok": False,
                    "target": "local",
                    "run": str(directory),
                    "stages": stages_after,
                    "current_stage": failed_stage,
                    "failed_stage": failed_stage or "run",
                    "failure_cause": cause,
                    "stage_log": log_lines,
                    "can_resume": True,
                    "summary": "",
                }
            )
            return

        saved_note = ""
        if fleet_name:
            with contextlib.suppress(OSError, ValueError):
                existing = names.load()
                if fleet_name not in existing:
                    names.add(fleet_name, str(directory))
                    saved_note = f" as {fleet_name}"
        final_rows, _ = observer.snapshot()
        router_url = str(result.get("router") or "")
        on_done(
            {
                "type": "deploy_progress",
                "running": False,
                "ok": True,
                "target": "local",
                "run": str(directory),
                "fleet_name": fleet_name or directory.name,
                "router": router_url,
                "stages": [
                    {**r, "state": "skipped" if r["state"] == "pending" else r["state"]}
                    for r in final_rows
                ],
                "current_stage": "",
                "failed_stage": "",
                "failure_cause": "",
                "stage_log": [],
                "can_resume": False,
                "summary": f"Local fleet{saved_note} is ready at {router_url}",
            }
        )

    def _run_remote_stages(
        self,
        target: str,
        params: Mapping[str, Any],
        *,
        fleet_name: str | None,
        secrets: Sequence[str] = (),
        on_progress: Callable[[dict[str, Any]], None],
        on_done: Callable[[dict[str, Any]], None],
    ) -> None:
        """Execute SSH or Kubernetes `deploy run` stages and report progress or failure logs."""
        redactor = deploy_logs.build_redactor(os.environ, extra_secrets=secrets)
        try:
            fleet_raw = _safe_arg(
                _opt_str(params.get("fleet"))
                or _opt_str(params.get("out"))
                or deploy_init.FLEET_FILE,
                "fleet",
            )
            safe_target = _safe_arg(target, "target")
            fleet_path = Path(fleet_raw).expanduser()
            is_resume = bool(params.get("resume", False))
            should_write = not fleet_path.is_file() or (
                not is_resume and bool(params.get("from_setup", False))
            )
            if should_write:
                write_fleet_from_form(
                    {
                        **params,
                        "target": safe_target,
                        "out": str(fleet_path),
                        "force": True if fleet_path.is_file() else bool(params.get("force", False)),
                    }
                )
            argv: list[str] = [
                "deploy",
                "run",
                "--target",
                safe_target,
                "--fleet",
                _safe_arg(str(fleet_path), "fleet"),
            ]
            if run_raw := _opt_str(params.get("run")):
                argv.extend(["--run", _safe_arg(run_raw, "run")])
            if until := _opt_str(params.get("until")):
                argv.extend(["--until", _safe_arg(until, "until")])
            if rel_file := _opt_str(params.get("release_manifest")):
                argv.extend(["--release-manifest", _safe_arg(rel_file, "release_manifest")])
                if bool(params.get("skip_signature_check", False)):
                    argv.append("--skip-signature-check")
        except Exception as exc:
            err_msg = redactor.text(str(exc) or type(exc).__name__)
            on_done(
                {
                    "type": "deploy_progress",
                    "running": False,
                    "ok": False,
                    "target": target,
                    "run": redactor.text(str(params.get("out") or params.get("fleet") or "")),
                    "stages": [{"stage": "init", "state": "failed", "detail": err_msg}],
                    "current_stage": "init",
                    "failed_stage": "init",
                    "failure_cause": err_msg,
                    "stage_log": [],
                    "can_resume": False,
                    "summary": "",
                }
            )
            return

        safe_fleet_str = redactor.text(str(fleet_path))
        safe_cmd = redactor.text(" ".join(shlex.quote(a) for a in argv))
        on_progress(
            {
                "type": "deploy_progress",
                "running": True,
                "ok": True,
                "target": target,
                "run": safe_fleet_str,
                "stages": [{"stage": "deploy run", "state": "running", "detail": safe_fleet_str}],
                "current_stage": "deploy run",
                "failed_stage": "",
                "failure_cause": "",
                "stage_log": [],
                "can_resume": False,
                "summary": f"Running narwhal {safe_cmd}...",
            }
        )
        code, doc, stderr = self._run_cli_json(tuple(argv))
        raw_data = doc.get("data")
        data: dict[str, Any] = dict(raw_data) if isinstance(raw_data, Mapping) else {}
        if code != 0:
            errs = doc.get("errors") or ()
            first_err = next((e for e in errs if isinstance(e, Mapping)), {})
            failed_st = redactor.text(
                str(first_err.get("stage") or data.get("failed_stage") or "run")
            )
            cause = redactor.text(
                str(first_err.get("message") or stderr or f"deploy run exited {code}")
            )
            on_done(
                {
                    "type": "deploy_progress",
                    "running": False,
                    "ok": False,
                    "target": target,
                    "run": redactor.text(str(data.get("run") or fleet_path)),
                    "stages": [{"stage": failed_st, "state": "failed", "detail": cause}],
                    "current_stage": failed_st,
                    "failed_stage": failed_st,
                    "failure_cause": cause,
                    "stage_log": [
                        redactor.text(line) for line in stderr.splitlines()[-15:] if line.strip()
                    ],
                    "can_resume": True,
                    "summary": "",
                }
            )
            return

        if fleet_name:
            with contextlib.suppress(OSError, ValueError):
                if fleet_name not in names.load():
                    loc = str(fleet_path.resolve()) if fleet_path.is_file() else None
                    ns = None if loc is not None else _opt_str(params.get("namespace"))
                    names.add(fleet_name, loc, ns)
        stage_items = [
            {
                "stage": str(s.get("stage") or s.get("key") or "run"),
                "state": "passed" if s.get("ran", True) else "skipped",
                "detail": "",
            }
            for s in (data.get("stages") or [{"stage": "deploy run", "ran": True}])
            if isinstance(s, Mapping)
        ]
        on_done(
            {
                "type": "deploy_progress",
                "running": False,
                "ok": True,
                "target": target,
                "run": str(data.get("run") or fleet_path),
                "fleet_name": fleet_name or fleet_path.stem,
                "stages": stage_items,
                "current_stage": "",
                "failed_stage": "",
                "failure_cause": "",
                "stage_log": [],
                "can_resume": False,
                "summary": f"Deployment succeeded ({fleet_path})",
            }
        )
