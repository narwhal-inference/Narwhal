"""Form argv builders, result formatters, and background job manager for Measure and Diagnose."""

from __future__ import annotations

import contextlib
import json
import shlex
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..redaction import Redactor
from .views import Row

CommandBuilder = Callable[[tuple[str, ...]], list[str]]

LOADS_FLEET_FORMS: frozenset[str] = frozenset(
    {
        "trial prepare",
        "trial run",
        "profile sweep",
        "check preflight",
        "check calibrate",
        "check output",
    }
)


def _str(params: Mapping[str, Any], key: str, default: str = "") -> str:
    """Return `params[key]` stripped as a string, or `default` when None."""
    val = params.get(key)
    if val is None:
        return default
    return str(val).strip()


def _bool(params: Mapping[str, Any], key: str, default: bool = False) -> bool:
    """Coerce `params[key]` into a boolean flag, or return `default` when None."""
    val = params.get(key)
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _safe_arg(value: str, label: str) -> str:
    """Reject leading-dash flag injection or control characters in `value`."""
    if value.startswith("-"):
        raise ValueError(f"{label} must not start with '-'")
    if any(ch in value for ch in ("\x00", "\n", "\r")):
        raise ValueError(f"{label} must not contain control characters")
    return value


def loads_fleet(form_id: str, params: Mapping[str, Any]) -> bool:
    """Whether executing `form_id` with `params` sends live load or probes to a fleet."""
    if form_id == "check preflight":
        return not _bool(params, "no_kv", False)
    return form_id in LOADS_FLEET_FORMS


def build_form_argv(form_id: str, params: Mapping[str, Any]) -> tuple[str, ...]:
    """Build the exact `narwhal` subcommand argument tuple for a Measure or Diagnose form."""
    if form_id == "what-if":
        argv: list[str] = ["what-if"]
        if (card := _str(params, "card")) and card != "(auto)":
            argv.extend(["--card", _safe_arg(card, "card")])
        if trace := _str(params, "trace"):
            argv.extend(["--trace", _safe_arg(trace, "trace")])
            if (tf := _str(params, "trace_format", "auto")) and tf != "auto":
                argv.extend(["--trace-format", _safe_arg(tf, "trace format")])
        elif shape := _str(params, "shape", "phase-shift"):
            argv.extend(["--shape", _safe_arg(shape, "shape")])
        if engines := _str(params, "engines", "8"):
            argv.extend(["--engines", _safe_arg(engines, "engines")])
        if ttft := _str(params, "ttft_s", "2.0"):
            argv.extend(["--ttft-s", _safe_arg(ttft, "ttft_s")])
        if tpot := _str(params, "tpot_s", "0.045"):
            argv.extend(["--tpot-s", _safe_arg(tpot, "tpot_s")])
        if (rate_scale := _str(params, "rate_scale")) and rate_scale not in ("1", "1.0"):
            argv.extend(["--rate-scale", _safe_arg(rate_scale, "rate_scale")])
        if (transport := _str(params, "transport")) and transport not in ("", "(card default)"):
            argv.extend(["--transport", _safe_arg(transport, "transport")])
        mode = _str(params, "mode", "standard")
        if mode == "find-min-engines":
            argv.append("--find-min-engines")
        elif mode == "cliff":
            argv.append("--cliff")
        elif mode == "compare":
            argv.extend(
                ["--compare", _safe_arg(_str(params, "compare", "all") or "all", "compare")]
            )
        elif mode == "elastic":
            argv.extend(["--strategy", "elastic"])
            if min_e := _str(params, "min_engines"):
                argv.extend(["--min-engines", _safe_arg(min_e, "min_engines")])
            if max_e := _str(params, "max_engines"):
                argv.extend(["--max-engines", _safe_arg(max_e, "max_engines")])
        if fleet_out := _str(params, "fleet_out"):
            argv.extend(["--fleet-out", _safe_arg(fleet_out, "fleet_out")])
            if target := _str(params, "target"):
                argv.extend(["--target", _safe_arg(target, "target")])
        if html_out := _str(params, "html_out"):
            argv.extend(["--html-out", _safe_arg(html_out, "html_out")])
        argv.append("--no-interactive")
        return tuple(argv)

    if form_id == "trial prepare":
        argv = ["trial", "prepare"]
        _append_trial_target(argv, params)
        argv.extend(["--out", _require(params, "out", "output directory")])
        if inp := _str(params, "input_tokens"):
            argv.extend(["--input-tokens", _safe_arg(inp, "input_tokens")])
        if out_tok := _str(params, "output_tokens"):
            argv.extend(["--output-tokens", _safe_arg(out_tok, "output_tokens")])
        if seed := _str(params, "seed"):
            argv.extend(["--seed", _safe_arg(seed, "seed")])
        if pref := _str(params, "prefix_tokens"):
            argv.extend(["--prefix-tokens", _safe_arg(pref, "prefix_tokens")])
        if fam := _str(params, "families"):
            argv.extend(["--families", _safe_arg(fam, "families")])
        return tuple(argv)

    if form_id == "trial run":
        argv = ["trial", "run"]
        _append_trial_target(argv, params)
        argv.extend(["--workload", _require(params, "workload", "workload.json path")])
        argv.extend(["--out", _require(params, "out", "output directory")])
        if rate := _str(params, "rate"):
            argv.extend(["--rate", _safe_arg(rate, "rate")])
        if reqs := _str(params, "requests"):
            argv.extend(["--requests", _safe_arg(reqs, "requests")])
        if ttft := _str(params, "ttft"):
            argv.extend(["--ttft", _safe_arg(ttft, "ttft")])
        if tpot := _str(params, "tpot"):
            argv.extend(["--tpot", _safe_arg(tpot, "tpot")])
        if att := _str(params, "attainment"):
            argv.extend(["--attainment", _safe_arg(att, "attainment")])
        return tuple(argv)

    if form_id == "profile sweep":
        argv = ["profile", "sweep", "--fleet", _require(params, "fleet", "fleet.json path")]
        if out := _str(params, "out"):
            argv.extend(["--out", _safe_arg(out, "out")])
        if only := _str(params, "only"):
            for item in (p.strip() for p in only.split(",") if p.strip()):
                argv.extend(["--only", _safe_arg(item, "only")])
        if r_url := _str(params, "router_url"):
            argv.extend(["--router-url", _safe_arg(r_url, "router_url")])
        elif _bool(params, "no_router", False):
            argv.append("--no-router")
        if p_lens := _str(params, "prefill_lens"):
            argv.extend(["--prefill-lens", _safe_arg(p_lens, "prefill_lens")])
        if d_conc := _str(params, "decode_concurrency"):
            argv.extend(["--decode-concurrency", _safe_arg(d_conc, "decode_concurrency")])
        if d_lens := _str(params, "decode_input_lens"):
            argv.extend(["--decode-input-lens", _safe_arg(d_lens, "decode_input_lens")])
        if _bool(params, "overwrite", False):
            argv.append("--overwrite")
        return tuple(argv)

    if form_id == "profile refit":
        return (
            "profile",
            "refit",
            "--fleet",
            _require(params, "fleet", "fleet.json path"),
            "--samples",
            _require(params, "samples", "sample sidecar path"),
            "--out",
            _require(params, "out", "output profile store path"),
        )

    if form_id == "profile merge":
        argv = ["profile", "merge", "--fleet", _require(params, "fleet", "fleet.json path")]
        raw_stores = _require(params, "stores", "one or more profile store paths")
        for st in (p.strip() for p in raw_stores.split(",") if p.strip()):
            argv.extend(["--store", _safe_arg(st, "store")])
        argv.extend(["--out", _require(params, "out", "output profile store path")])
        return tuple(argv)

    if form_id == "profile copy":
        return (
            "profile",
            "copy",
            "--fleet",
            _require(params, "fleet", "fleet.json path"),
            "--from",
            _require(params, "copy_from", "source engine ID"),
            "--to",
            _require(params, "to_engine", "target engine ID"),
            "--out",
            _require(params, "out", "output profile store path"),
        )

    if form_id == "card export":
        argv = [
            "card",
            "export",
            "--fleet",
            _require(params, "fleet", "fleet.json path"),
            "--out",
            _require(params, "out", "output .card.json path"),
        ]
        for flag, key in (
            ("--only", "only"),
            ("--model", "model"),
            ("--gpu-model", "gpu_model"),
            ("--gpu-memory-gib", "gpu_memory_gib"),
            ("--driver-version", "driver_version"),
            ("--kv-bytes-per-token", "kv_bytes_per_token"),
        ):
            if val := _str(params, key):
                argv.extend([flag, _safe_arg(val, key)])
        return tuple(argv)

    if form_id == "card verify":
        return ("card", "verify", "--card", _require(params, "card", ".card.json path"))

    if form_id == "card list":
        return ("card", "list")

    if form_id == "doctor":
        argv = ["doctor"]
        if (target := _str(params, "target")) and target not in ("", "(auto)"):
            argv.extend(["--target", _safe_arg(target, "target")])
        if fleet := _str(params, "fleet"):
            argv.extend(["--fleet", _safe_arg(fleet, "fleet")])
        if run_dir := _str(params, "run"):
            argv.extend(["--run", _safe_arg(run_dir, "run")])
        if ns := _str(params, "namespace"):
            argv.extend(["--namespace", _safe_arg(ns, "namespace")])
        if _bool(params, "fix", False):
            argv.append("--fix")
        return tuple(argv)

    if form_id == "check preflight":
        argv = ["check", "preflight", "--fleet", _require(params, "fleet", "fleet.json path")]
        if _bool(params, "ring", False):
            argv.append("--ring")
        if _bool(params, "no_kv", False):
            argv.append("--no-kv")
        if (rep := _str(params, "repeats")) and rep != "1":
            argv.extend(["--repeats", _safe_arg(rep, "repeats")])
        if ev := _str(params, "evidence_out"):
            argv.extend(["--evidence-out", _safe_arg(ev, "evidence_out")])
        return tuple(argv)

    if form_id == "check calibrate":
        argv = [
            "check",
            "calibrate",
            "--fleet",
            _require(params, "fleet", "fleet.json path"),
            "--input-tokens",
            _require(params, "input_tokens", "comma-separated input token counts"),
            "--observation-timeout-s",
            _require(params, "observation_timeout_s", "observation timeout in seconds"),
            "--out",
            _require(params, "out", "output calibration JSON path"),
        ]
        if samples := _str(params, "samples"):
            argv.extend(["--samples", _safe_arg(samples, "samples")])
        if r_url := _str(params, "router_url"):
            argv.extend(["--router-url", _safe_arg(r_url, "router_url")])
        if pairs := _str(params, "pairs_with"):
            argv.extend(["--pairs-with", _safe_arg(pairs, "pairs_with")])
        return tuple(argv)

    if form_id == "check output":
        return (
            "check",
            "output",
            "--fleet",
            _require(params, "fleet", "fleet.json path"),
            "--router-url",
            _require(params, "router_url", "router HTTP URL"),
            "--journal",
            _require(params, "journal", "request journal JSONL path"),
        )

    if form_id == "check verify-evidence":
        return (
            "check",
            "verify-evidence",
            "--fleet",
            _require(params, "fleet", "fleet.json path"),
            "--evidence",
            _require(params, "evidence", "directed KV evidence JSON path"),
        )

    raise ValueError(f"unknown form: {form_id}")


def _require(params: Mapping[str, Any], key: str, label: str) -> str:
    """Return validated non-empty `params[key]`, or raise `ValueError` naming `label`."""
    value = _str(params, key)
    if not value:
        raise ValueError(f"enter {label}")
    return _safe_arg(value, label)


def _append_trial_target(argv: list[str], params: Mapping[str, Any]) -> None:
    """Append shared `narwhal trial` connection and timeout flags to `argv`."""
    if base := _str(params, "base"):
        argv.extend(["--base", _safe_arg(base, "base")])
    if run_dir := _str(params, "run"):
        argv.extend(["--run", _safe_arg(run_dir, "run")])
    if fleet := _str(params, "fleet"):
        argv.extend(["--fleet", _safe_arg(fleet, "fleet")])
    if (backend := _str(params, "backend")) and backend not in ("", "(auto)"):
        argv.extend(["--backend", _safe_arg(backend, "backend")])
    if timeout := _str(params, "timeout"):
        argv.extend(["--timeout", _safe_arg(timeout, "timeout")])


def cli_command_text(argv: Sequence[str]) -> str:
    """Render `argv` as the exact runnable `narwhal ...` shell command."""
    cleaned = [part for part in argv if part != "--no-interactive"]
    return "narwhal " + shlex.join(cleaned)


def format_job_rows(
    form_id: str,
    ok: bool,
    status: str,
    data: Mapping[str, Any],
    errors: Sequence[Mapping[str, Any]],
) -> tuple[str, list[Row]]:
    """Format a `narwhal.command-result` payload into concise styled app rows."""
    tone = "ok" if ok else ("warn" if status == "degraded" else "bad")
    rows: list[Row] = []

    if not ok and errors:
        first_msg = str(errors[0].get("message") or status)
        rows.append([(f"{form_id}: {status}  ", tone), (first_msg, "bad")])
        rows.extend([[(f"  {err['message']}", "bad")] for err in errors[1:6] if err.get("message")])
    else:
        rows.append([(f"{form_id}  ", "strong"), (status, tone)])

    if form_id == "card list" and isinstance(data.get("cards"), list):
        cards = data["cards"]
        rows.append([(f"{'slug':26}{'GPU':16}{'TP':>4}  {'backend':10}{'model'}", "strong")])
        rows.extend(
            [
                [
                    (f"{item.get('slug') or '-'!s:26}", "info"),
                    (f"{item.get('gpu_model') or '-'!s:16}", ""),
                    (f"{item.get('tp_size', '-')!s:>4}  ", "muted"),
                    (f"{item.get('backend') or '-'!s:10}", "muted"),
                    (str(item.get("model") or "-"), ""),
                ]
                for item in cards
                if isinstance(item, Mapping)
            ]
        )
        return f"Listed {len(cards)} bundled profile card(s)", rows

    if form_id == "doctor" and isinstance(data.get("checks"), list):
        checks = data["checks"]
        passed = sum(1 for c in checks if isinstance(c, Mapping) and c.get("status") == "pass")
        for chk in checks:
            if not isinstance(chk, Mapping):
                continue
            st = str(chk.get("status") or "pass")
            c_tone = "ok" if st == "pass" else ("warn" if st == "warn" else "bad")
            rows.append(
                [
                    (f"  [{st.upper():4}] ", c_tone),
                    (f"{chk.get('name') or '-'!s:22}", "strong"),
                    (str(chk.get("detail") or ""), ""),
                ]
            )
            if chk.get("fix"):
                rows.append([(f"         fix: {chk['fix']}", "muted")])
        return f"Doctor: {passed}/{len(checks)} checks passed ({status})", rows

    if form_id == "what-if":
        winner = data.get("recommended_strategy") or data.get("winning_strategy")
        if winner:
            rows.append([("  recommended  ", "muted"), (str(winner), "ok")])
        strategies = data.get("strategies")
        if isinstance(strategies, list) and strategies:
            rows.append(
                [
                    (
                        f"  {'strategy':20}{'attainment':>12}"
                        f"{'TTFT p95':>12}{'TPOT p95':>12}{'goodput tok/s':>16}",
                        "strong",
                    )
                ]
            )
            for item in strategies[:12]:
                if not isinstance(item, Mapping):
                    continue
                att = item.get("slo_attainment")
                att_s = f"{float(att) * 100:.1f}%" if isinstance(att, int | float) else "-"
                ttft = item.get("ttft_p95_s")
                ttft_s = f"{float(ttft) * 1000:.0f}ms" if isinstance(ttft, int | float) else "-"
                tpot = item.get("tpot_p95_s")
                tpot_s = f"{float(tpot) * 1000:.1f}ms" if isinstance(tpot, int | float) else "-"
                good = item.get("goodput_tokens_per_s")
                good_s = f"{float(good):,.1f}" if isinstance(good, int | float) else "-"
                rows.append(
                    [
                        (f"  {item.get('name') or item.get('strategy') or '-'!s:20}", "info"),
                        (
                            f"{att_s:>12}",
                            "ok" if isinstance(att, int | float) and att >= 0.95 else "",
                        ),
                        (f"{ttft_s:>12}", ""),
                        (f"{tpot_s:>12}", ""),
                        (f"{good_s:>16}", ""),
                    ]
                )
        rows.extend(
            [
                [(f"  {key:18}", "muted"), (str(data[key]), "")]
                for key in ("min_engines", "card", "engines", "arrivals", "fleet_out", "html_out")
                if data.get(key) is not None
            ]
        )
        summary = f"what-if completed ({winner})" if winner else f"what-if: {status}"
        return summary, rows

    if form_id.startswith("check ") and isinstance(data.get("gates"), list):
        gates = data["gates"]
        for gate in gates:
            if isinstance(gate, Mapping):
                g_ok = bool(gate.get("passed", gate.get("status") == "pass"))
                g_name = str(gate.get("gate") or gate.get("name") or "-")
                g_detail = str(gate.get("detail") or gate.get("message") or "")
                rows.append(
                    [
                        ("  [PASS] " if g_ok else "  [FAIL] ", "ok" if g_ok else "bad"),
                        (f"{g_name:18}", "strong"),
                        (g_detail, "" if g_ok else "bad"),
                    ]
                )

    for key, val in list(data.items())[:18]:
        if key in ("cards", "checks", "strategies", "gates"):
            continue
        if isinstance(val, (str, int, float, bool)) or val is None:
            rows.append([(f"  {key:22}", "muted"), (str(val), "")])
        elif isinstance(val, Mapping):
            compact = ", ".join(f"{k}={v}" for k, v in list(val.items())[:5])
            rows.append([(f"  {key:22}", "muted"), (compact, "")])
        elif (
            isinstance(val, list)
            and len(val) <= 6
            and all(isinstance(x, (str, int, float)) for x in val)
        ):
            rows.append([(f"  {key:22}", "muted"), (", ".join(str(x) for x in val), "")])

    summary = (
        f"{form_id}: {status}"
        if ok
        else (str(errors[0].get("message")) if errors else f"{form_id} failed")
    )
    return summary, rows


@dataclass
class JobEntry:
    """Tracked state and redacted output of one asynchronous Measure or Diagnose job."""

    job_id: str
    form: str
    command: str
    argv: tuple[str, ...]
    state: str = "running"
    status: str = "running"
    exit_code: int | None = None
    started_at: float = field(default_factory=time.monotonic)
    elapsed_s: float = 0.0
    summary: str = ""
    error: str = ""
    rows: list[Row] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self, now: float | None = None) -> dict[str, Any]:
        """Serialize job metadata and formatted rows for the UI pipe protocol."""
        elapsed = (
            round(max(0.0, (time.monotonic() if now is None else now) - self.started_at), 1)
            if self.state == "running"
            else round(self.elapsed_s, 1)
        )
        return {
            "id": self.job_id,
            "form": self.form,
            "command": self.command,
            "state": self.state,
            "status": self.status,
            "exit_code": self.exit_code,
            "elapsed_s": elapsed,
            "summary": self.summary,
            "error": self.error,
            "rows": self.rows,
            "data": self.data,
        }


class JobManager:
    """Background subprocess manager keeping long jobs running while operators navigate screens."""

    def __init__(self, command_builder: CommandBuilder) -> None:
        self._command = command_builder
        self._lock = threading.Lock()
        self._counter = 0
        self._jobs: dict[str, JobEntry] = {}
        self._order: list[str] = []
        self._procs: dict[str, subprocess.Popen[str]] = {}

    def snapshot(self) -> list[dict[str, Any]]:
        """Return all tracked jobs newest-first."""
        now = time.monotonic()
        with self._lock:
            return [
                self._jobs[jid].to_dict(now) for jid in reversed(self._order) if jid in self._jobs
            ]

    def cancel(self, job_id: str) -> None:
        """Send `SIGINT` (or terminate) a running background job by ID."""
        with self._lock:
            targets = list(self._procs.values()) if job_id == "all" else [self._procs.get(job_id)]
        for proc in targets:
            if proc is not None and proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.send_signal(signal.SIGINT)

    def close_all(self) -> None:
        """Terminate all still-running background job subprocesses when the app closes."""
        with self._lock:
            procs = list(self._procs.values())
        for proc in procs:
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(2)

    def start(
        self,
        form_id: str,
        params: Mapping[str, Any],
        *,
        secrets: Sequence[str] = (),
        on_update: Callable[[list[dict[str, Any]], dict[str, Any]], None],
    ) -> dict[str, Any]:
        """Validate `params`, spawn `narwhal <argv> --format json`, and notify `on_update`."""
        argv = build_form_argv(form_id, params)
        cmd_text = cli_command_text(argv)
        redactor = Redactor(secrets)
        with self._lock:
            self._counter += 1
            job_id = f"j{self._counter}"
            entry = JobEntry(
                job_id=job_id,
                form=form_id,
                command=redactor.text(cmd_text),
                argv=argv,
                summary=f"Running {redactor.text(cmd_text)}",
                rows=[[("Running  ", "info"), (redactor.text(cmd_text), "strong")]],
            )
            self._jobs[job_id] = entry
            self._order.append(job_id)
            if len(self._order) > 24:
                oldest = self._order.pop(0)
                if oldest not in self._procs:
                    self._jobs.pop(oldest, None)

        on_update(self.snapshot(), entry.to_dict())

        def worker() -> None:
            started = time.monotonic()
            proc = subprocess.Popen(
                self._command((*argv, "--format", "json")),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            with self._lock:
                self._procs[job_id] = proc
            try:
                stdout, stderr = proc.communicate()
            finally:
                with self._lock:
                    self._procs.pop(job_id, None)
            elapsed = max(0.0, time.monotonic() - started)
            code = proc.returncode
            envelope: dict[str, Any] = {}
            with contextlib.suppress(ValueError):
                parsed = json.loads(stdout)
                if isinstance(parsed, dict):
                    envelope = parsed

            raw_data = envelope.get("data")
            data = raw_data if isinstance(raw_data, dict) else {}
            raw_errors = envelope.get("errors")
            errors = [e for e in (raw_errors or ()) if isinstance(e, Mapping)]
            status_str = str(
                envelope.get("status")
                or ("success" if code == 0 else ("interrupted" if code == 130 else "error"))
            )
            ok = code == 0 and status_str in ("success", "degraded")
            if not ok and not errors and stderr.strip():
                errors = [{"message": stderr.strip().splitlines()[-1]}]

            summary, fmt_rows = format_job_rows(form_id, ok, status_str, data, errors)
            safe_rows: list[Row] = [
                [(redactor.text(text), token) for text, token in row] for row in fmt_rows
            ]
            err_msg = (
                ""
                if ok
                else redactor.text(
                    str(errors[0].get("message")) if errors else f"exited with status {code}"
                )
            )
            with self._lock:
                entry.state = "done" if ok else ("cancelled" if code == 130 else "failed")
                entry.status = status_str
                entry.exit_code = code
                entry.elapsed_s = elapsed
                entry.summary = redactor.text(summary)
                entry.error = err_msg
                entry.rows = safe_rows
                entry.data = redactor.value(data) if isinstance(data, dict) else {}
                finished_dict = entry.to_dict()
            on_update(self.snapshot(), finished_dict)

        threading.Thread(target=worker, name=f"app-job-{job_id}", daemon=True).start()
        return entry.to_dict()
