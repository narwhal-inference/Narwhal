---
description: Understand how the deployment stage graph tracks input facts, skips unchanged stages, and reuses evidence across runs.
type: concept
---

# Deployment stages and reuse

For every deployment stage it runs, `narwhal deploy run` records the input digests and output files. Later runs in the same run directory skip any stage whose inputs and outputs still match. See [Deployment stages](../reference/stages.md) for each target's stages and triggering facts, and [Rerunning a deployment](../deploy/rerun.md) for rerun procedures.

## One stage and its facts

A fact is a named value whose change triggers a stage rerun. On SSH hosts, the `profile` stage runs after `finalize-fleet` and depends on eight facts (all listed in [Deployment stages](../reference/stages.md)), including these three:

| Fact | Kind | Value |
| --- | --- | --- |
| `profiling` | Input | Profiling sweep and warmup settings from the fleet file. |
| `binding` | Product | Each engine's attested binding digest from an earlier stage. |
| `engine_contract` | Product | Each engine's attested contract fields. |

When `profile` passes, the runner writes one digest per fact (or one per engine for per-engine facts) into `run.json`:

```json
"profile": {
  "stage": "profile",
  "status": "passed",
  "attempt": 1,
  "input_digests": {
    "profiling": "hmac-sha256:...",
    "binding[n1]": "sha256:...",
    "binding[n2]": "sha256:...",
    "engine_contract[n1]": "sha256:...",
    "engine_contract[n2]": "sha256:..."
  }
}
```

On the next run, the runner recomputes those digests from the current fleet file and upstream stage products, then compares them against `run.json`:

- If every digest matches and all output files are intact, the runner skips `profile` and keeps its passed result.
- If the fleet file changes the sweep, `profiling` differs and `profile` reruns with reason `profiling changed`.
- If engine `n1` restarted with different settings, `binding[n1]` differs and `profile` reruns with reason `binding[n1] changed`.

## The stage graph

Narwhal defines one stage graph for SSH hosts, one for Kubernetes, and two for local fleets. Every graph uses four primitives:

| Primitive | Meaning |
| --- | --- |
| Scope | The unit a stage runs once per instance of: workstation, host, engine, cache-equivalence group, directed host edge, or router host. |
| Stage | One deployment step declaring its scope, prerequisite stages, and produced facts. |
| Fact | A value whose digest change triggers reruns (see [Facts](#facts)). |
| Relation | A mapping across scopes, such as linking a changed engine fact to only that engine's cache group. |

Capability-gated stages run only for matching instances. For example, `model` runs only when the fleet file sets a model source.

`narwhal deploy run` walks stages in graph order and evaluates each instance in a stage's scope independently. Changing one engine reruns only that engine's stage instances while peers keep their results. Pass `--until` to stop after a named stage.

On SSH hosts, concurrent stages run up to `--concurrency` instances in parallel, and all other stages run one instance at a time.

## Facts

| Kind | Source and storage |
| --- | --- |
| Input | Settings from the fleet file, secrets file, or CLI flags (such as release version, SLO targets, or profiling sweep), stored by digest. |
| Product | Values returned by a stage (such as `discover` topology or `attest-capture` contract fields), stored alongside the producing stage. |
| Live | Fleet state that can change outside a run (such as engine process identity or a fabric route), recorded and re-probed on every run. |

Each fact declares which stages it triggers: the matching instance, instances reached via a relation, or every instance. On SSH hosts, a new Narwhal release reruns `images` and later stages except `profile` and `calibrate`. Changing `profile_method` reruns `profile`, changing `calibration_method` reruns `calibrate`, and changing engine images, launch settings, models, or hosts can also trigger new measurements.

## The run record

Before and after each attempt, the runner updates `run.json` in the run directory. Each stage-instance entry records the attempt number, status, triggering fact digests, products, supervised processes, and the path, size, mode, and digest of every output file. Attempts write outputs to `stages/<stage>/<instance>/attempt-<n>`, or `stages/<stage>/attempt-<n>` for singleton stages.

The runner keys input and output digests with a secret salt stored in `run.salt`. See [Run record and deployment status](../reference/files/run-record.md) for field definitions and [Run directory](../reference/files/run-directory.md) for directory layout.

Only one runner can operate on a run directory at a time. At startup, the runner acquires an exclusive lock on `run.lock` and records its PID. A second `run` against the same directory fails while the first holds the lock. If a previous runner exited without releasing `run.lock`, the next run moves the entry to `stale_locks` and continues.

## When a stage instance runs again

A stage instance keeps its recorded result only when its last attempt passed and every dependency still matches. The runner reruns the instance if any of these conditions holds:

- The run record has no entry for the instance yet.
- The last attempt ended in `failed`, `timeout`, `cancelled`, or `interrupted`.
- A later stage or modified output file invalidated the entry (recording the reason).
- Any output file from the last attempt is missing or changed in size, mode, or digest, which also invalidates downstream dependent stages.
- The stage definition changed in the graph, such as after a Narwhal upgrade.
- A live fact produced by the stage disappeared.
- Any triggering fact digest differs from the recorded digest.

`narwhal deploy plan` runs these checks without executing stages and prints each rerun reason, such as `discovery changed` or `attempt 2 failed`. `plan` skips checking restarted processes and lists live facts that only `run` can probe. When an earlier stage is due to rerun, `plan` also lists its products with the live facts because their new digests are unknown before execution. During `run`, downstream stages still reuse their results if those products stay unchanged.

### Live facts

At the start of a stage, probes read its live facts from the fleet and compare their digests against `run.json`. For supervised processes, probes compare container start times to detect restarts. Each probe returns one of seven statuses:

| Status | Meaning |
| --- | --- |
| Unchanged | The live value matches the recorded value, so the result stays valid. |
| Changed | The live value differs, so dependent stages rerun. |
| Gone | The process or object disappeared, so its stage reruns. |
| Restarted and checked | A supervised process restarted and passed its check. The runner updates the recorded identity, keeps the stage passed, and reruns downstream stages depending on that identity. |
| Restarted, not checked | `plan` (or `status` while another runner holds the lock) reports the restart and defers the check to `run`. `run` checks the process and reruns the stage on failure. |
| Not observed | The probe depends on a stage that has not passed yet. `plan`, and `status` during an active run, keep the recorded value. |
| Held | On Kubernetes, the runner preserves a recorded fabric route while one of its nodes is down and re-probes once the node returns. |

`narwhal deploy status` runs the same probes and prints each live fact's status. See [Checking fleet state](../operate/state.md).

On Kubernetes, the controller trusts a recorded fabric route for 1,800 s without re-probing. See [Kubernetes controller](kubernetes-controller.md).

### Stages that rerun an earlier stage

If a stage rejects a fact produced earlier in the same run, the runner invalidates the producing stage and restarts graph evaluation from the beginning. Each fact can trigger at most one re-evaluation per run, and a second rejection fails the run.

## Interrupted and timed-out attempts

`Ctrl+C` or `SIGTERM` marks active attempts `cancelled`. Exceeding a stage timeout marks the attempt `timeout` (see `spec.timeouts` in [NarwhalFleet](../reference/configuration/narwhalfleet.md)).

If the runner crashes, active entries stay `running` in `run.json`. On the next run, the runner stops leftover helper processes, marks the attempt `interrupted`, and reruns the stage. If any helper process survives cleanup, the runner aborts and lists the processes to stop manually.

On Kubernetes, the runner instead adopts and resumes a `running` attempt when its recorded Jobs still exist and the stage definition and fact digests still match.

See [Deployment stages](../troubleshooting/deploy.md) for per-stage troubleshooting.

## Reuse from an earlier run

A new run directory starts empty, so every stage is due to run. Pass `--reuse-from` to reuse evidence from an earlier run for the same target. Without `--reuse-from`, Narwhal checks sibling run directories for the newest run covering the same SSH engine hosts. `narwhal deploy plan` reports the selected candidate or why reuse is unavailable.

Eligible stages include `profile` and `calibrate` on SSH hosts and the stages listed in [Deployment stages](../reference/stages.md) for other targets. For each eligible stage, the runner copies the earlier outputs into a new attempt and marks it `passed` when four conditions hold:

- The earlier attempt passed with the same stage definition and products, and started no background processes.
- Every triggering fact digest matches across both runs, excluding facts that identify the run itself.
- Host fingerprints (hardware, drivers, and network interfaces recorded during the earlier measurement) match across both runs.
- Every output file in the earlier run still matches its recorded size, mode, and digest.

If any check fails, the runner executes the stage normally with reasons starting with `reuse of run <id> blocked:` followed by each mismatch. Reused entries record a `reused` object with the source run ID, attempt number, and original measurement timestamp. Chained reuse keeps that original timestamp.

Reuse applies only to stages due to run and leaves valid local results unchanged.
