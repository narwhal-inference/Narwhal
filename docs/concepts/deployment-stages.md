---
description: Understand how the deployment stage graph tracks input facts, skips unchanged stages, and reuses evidence across runs.
type: concept
---

# Deployment stages and reuse

For each stage, `narwhal deploy run` records the values it depended on and the files it wrote. Subsequent runs in the same run directory skip stages whose inputs and outputs are unchanged. See [Deployment stages](../reference/stages.md) for each target's stages and triggering facts, and [Rerunning a deployment](../deploy/rerun.md) for rerun procedures.

## One stage and its facts

A fact is a named value whose change triggers stage reruns. The SSH `profile` stage illustrates the pattern: it runs once per run after `finalize-fleet`, and eight facts trigger it (all listed in [Deployment stages](../reference/stages.md)). Three examples show how it works:

| Fact | Kind | Value |
| --- | --- | --- |
| `profiling` | Input | The fleet file's profiling sweep and warmup settings. |
| `binding` | Product | Each engine's attested binding digest, returned by an earlier stage. |
| `engine_contract` | Product | Each engine's attested contract fields. |

When `profile` passes, its `run.json` entry stores one digest per fact, or one per engine for per-engine facts. Here's an excerpt for engines `n1` and `n2` (digests truncated):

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

On the next run, the runner recomputes those digests from the current fleet file and earlier stage products, then compares them against the recorded entry:

- Every digest matches and output files are intact: `profile` keeps its passed result without running.
- The fleet file defines a new sweep: `profiling` differs, so `profile` reruns with reason `profiling changed`.
- Engine `n1` restarted with different settings: `binding[n1]` differs, so `profile` reruns with reason `binding[n1] changed`.

The sections below explain the general rules.

## The stage graph

Each target defines its own stage graph: one for SSH hosts, one for Kubernetes, and two for local fleets. Every graph uses four primitives:

- **Scope**: What a stage runs once for, such as the workstation, a host, an engine, a cache-equivalence group, a directed host edge, or a router host.
- **Stage**: One deployment step, declaring its scope, prerequisite stages, and produced facts.
- **Fact**: A value whose change triggers reruns. See [Facts](#facts).
- **Relation**: A link between instances in different scopes. For example, a changed engine fact uses a relation to rerun a stage only for that engine's cache group.

Capability-gated stages run only for matching instances. For example, `model` runs only when the fleet file configures a model source.

`run` walks stages in graph order and evaluates every instance of each stage's scope independently. One changed engine reruns only its own stage instances while healthy peers keep their results. Pass `--until` to stop after a named stage.

On SSH hosts, stages marked concurrent run up to `--concurrency` instances in parallel. All other stages run sequentially.

## Facts

Facts fall into three categories:

- **Input**: Values from the fleet file, secrets file, or command line, such as release version, SLO targets, or profiling sweep. The runner stores each input's digest.
- **Product**: Values returned by a stage, such as `discover` topology or `attest-capture` contract fields. The runner stores these alongside the producing stage.
- **Live**: Products that can change outside a run, such as an engine process identity or a fabric route. The runner records and re-probes them on every run.

Each fact lists which stages it triggers: for one instance, for instances reached via a relation, or for every instance. On SSH hosts, a new release reruns `images` and later stages (except `profile` and `calibrate`). Changing `profile_method` reruns `profile`, and changing `calibration_method` reruns `calibrate`. Changing measurement inputs (engine image, launch settings, model, or hosts) can also trigger fresh measurements.

## The run record

Before and after each attempt, the runner updates `run.json` in the run directory. Each stage-instance entry records the attempt number, status, triggering fact digests, products, started processes, and every output file's path, size, mode, and digest. Attempts write files to `stages/<stage>/<instance>/attempt-<n>`, or `stages/<stage>/attempt-<n>` for singleton stages.

Input and output digests are keyed with a secret salt stored in `run.salt`. See [Run record and deployment status](../reference/files/run-record.md) for field details and [Run directory](../reference/files/run-directory.md) for layout.

Only one runner can operate on a run directory at a time. It takes an exclusive lock on `run.lock` and records its PID as owner. A second `run` against the same directory fails while the first is active. If the previous owner exited without releasing the lock, the next run moves it to `stale_locks` and continues.

## When a stage instance runs again

A stage instance keeps its recorded result only if its last attempt passed and every dependency still matches. The runner reruns it if any of these hold:

- It isn't recorded yet.
- Its last attempt ended `failed`, `timeout`, `cancelled`, or `interrupted`.
- A later stage or modified output file invalidated it (with the reason recorded).
- Any output file from the last attempt is missing or changed in size, mode, or digest. Downstream stages depending on it are also invalidated.
- Its stage definition changed in the graph, such as after a Narwhal upgrade.
- A live fact produced by the stage disappeared.
- Any triggering fact digest differs from the recorded digest.

`narwhal deploy plan` runs this check without executing stages and prints each rerun reason (such as `discovery changed` or `attempt 2 failed`). It skips verifying restarted processes and lists live facts that only `run` can observe. When an earlier stage is due to rerun, `plan` can't tell yet whether its output will change, so it lists that output with the live facts. During `run`, downstream stages still reuse their results if that output stays unchanged.

### Live facts

At the start of a stage, probes read its live facts from the fleet and compare their digests against the record. For supervised processes, probes compare the recorded identity with the running process and report a restart when container start times differ. Each probe returns one of seven statuses:

- **Unchanged**: Live value matches the recorded value, so the result stays valid.
- **Changed**: Live value differs. Dependent stages rerun.
- **Gone**: The process or object disappeared, so its stage reruns.
- **Restarted and checked**: A supervised process restarted and passed verification. The runner updates the identity, keeps the stage passed, and reruns downstream stages depending on that identity.
- **Restarted, not checked**: `plan` (or `status` while another runner owns the run) reports the restart and defers verification to `run`. `run` verifies the process and reruns the stage if it fails.
- **Not observed**: The probe depends on a stage that hasn't passed yet. `plan`, and `status` during an active run, keep the recorded value.
- **Held**: On Kubernetes, the runner preserves a recorded fabric route while one of its nodes is lost and re-probes once the node returns.

`narwhal deploy status` runs the same probes and prints each live fact's state. See [Checking fleet state](../operate/state.md).

On Kubernetes, the controller trusts a recorded fabric route for 1,800 s without re-probing. See [Kubernetes controller](kubernetes-controller.md).

### Stages that rerun an earlier stage

If a stage can't use a fact produced earlier in the same run, the runner invalidates the producing stage and re-evaluates the graph from the start. Each fact can trigger one re-evaluation per run, and a second trigger fails the run.

## Interrupted and timed-out attempts

`Ctrl+C` or `SIGTERM` marks active attempts `cancelled`. Exceeding a stage timeout marks the attempt `timeout`. See `spec.timeouts` in [NarwhalFleet](../reference/configuration/narwhalfleet.md).

If the runner itself crashes, the entry remains `running`. On the next run, the runner cleans up leftover helper processes, marks the attempt `interrupted`, and reruns the stage. On Kubernetes, the runner resumes the existing attempt instead if its recorded Jobs still exist and the stage definition and fact digests match. If any helper process survives cleanup, the run aborts and lists the processes to stop manually.

See [Deployment stages](../troubleshooting/deploy.md) for per-stage failure troubleshooting.

## Reuse from an earlier run

Fresh run directories start empty, so every stage runs. Pass `--reuse-from` to point at an earlier run for the same target. Without it, Narwhal searches sibling run directories for the newest run on the same SSH engine hosts, and `narwhal deploy plan` reports the candidate or why reuse isn't available. For eligible stages (such as `profile` and `calibrate` on SSH hosts, and the stages listed in [Deployment stages](../reference/stages.md) for other targets), the runner copies earlier outputs into a new attempt and marks the stage passed.

Reuse requires all four conditions:

- The earlier attempt passed with the same stage definition and products, and started no background processes.
- Every triggering fact digest matches in both runs (facts identifying the run itself are ignored).
- Host fingerprints match across both runs: hardware, driver, and interface facts recorded when the earlier outputs were measured.
- Every earlier output file still matches its recorded size, mode, and digest.

If any check fails, the stage runs normally with reasons starting with `reuse of run <id> blocked:` followed by each mismatch. Reused entries store a `reused` object with the source run, attempt number, and original measurement timestamp. Chained reuse preserves that original timestamp.

Reuse applies only to stages due to run. Stages whose existing results still hold are untouched.
