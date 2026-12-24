---
description: Manage engine drains, readmission checks, fleet joins and leaves, membership generations, rolling engine builds, and restart policies.
type: concept
---

# Engine lifecycle and membership

Draining stops new placements on an engine without removing it from the fleet. Readmission returns it to service. Adding or removing engines updates fleet membership and increments the membership generation. For commands, see [Draining and readmitting engines](../operate/drain.md), [Restarting engines](../operate/restart-engines.md), and [Adding and removing engines](../operate/membership.md). For failure-driven ejections, see [Engine health](engine-health.md).

The router keeps a lifecycle record for every engine removed from service by an operator or by the router. Each record tracks state, drain deadline, pre-drain process start time, and last validation result. Engines without a record are `active`. `GET /narwhal/lifecycle` serves the records, and every change appends an `engine_lifecycle` event to the journal. See [Control routes](../reference/http-api/control.md) and [Router state files](../reference/files/router-state.md).

Lifecycle and membership operations require a complete `engine_contract`, and only the lease-holding router accepts them. Standby or fenced routers return HTTP 503. See [Engine attestation](attestation.md) and [Router lease and failover](router-failover.md).

## Lifecycle states

| State | Meaning |
| --- | --- |
| `active` | Serving requests normally. |
| `draining` | Excluded from new placements while resident requests finish. |
| `drained` | Idle with no resident requests remaining, and pre-drain process start time recorded. |
| `deadline_exceeded` | Still carrying resident requests when the drain deadline expired. |
| `validating` | Running readmission checks. |
| `blocked` | Validation failed, process identity couldn't be read, router takeover interrupted validation, fleet recovery is validating other engines, or `whole_wave` requires a restart. Check `error` for details. |

A `deadline_exceeded` engine moves to `drained` once its last resident request finishes.

## Draining, restarting and readmitting an engine

Here's the sequence for draining, restarting, and readmitting engine `n1`. Its membership entry and generation stay unchanged throughout:

1. **Drain request.** `n1` enters `draining`. New placements stop, and the router records `n1`'s current process start time.
2. **Requests finish.** Once the last resident request ends, `n1` becomes `drained`. If `deadline_s` expires first, it moves to `deadline_exceeded` until that request ends.
3. **Restart.** Once `ready_to_stop: true` appears in the lifecycle document, replace the engine process. With the default `restart: true`, readmission requires a process started after the drain.
4. **Readmission request.** `n1` enters `validating`. The router revokes trust in `n1` and runs [readmission checks](#readmission-checks).
5. **Result.** If every check passes, `n1` returns to `active` and resumes taking requests. Otherwise it becomes `blocked`, with `error` naming the failed check, and stays out of placement until a later readmission succeeds.

The sections below cover each step's rules, followed by [whole-wave drains](#whole-wave-drain) across the entire fleet.

## Drain

A drain targets one engine, or all engines with `wave: true`. The router immediately stops placing new work on each target and reads its process start time (directly from vLLM, or from the attestation sidecar for llama.cpp, SGLang, and TensorRT-LLM). If the router can't read that timestamp, it marks the engine `blocked` and returns HTTP 503. Retrying the same request re-attempts the read. File-descriptor or memory exhaustion is reported directly in the error message.

The router rejects a drain with HTTP 409 when:

- A named engine isn't in membership.
- A single-engine drain doesn't list exactly one engine, or a whole-wave drain omits any engine.
- `deadline_s` isn't positive.
- Any engine (including the target) isn't `active`. Two exceptions pass: retrying a failed start-time read, and starting a whole-wave drain when no wave is active and no engine is eligible for placement.
- The target is the last engine eligible for placement. Only a whole-wave drain can drain the final engine.
- A whole-wave drain sets `restart: false`.

`restart` defaults to `true`, requiring a new engine process before readmission. Set `restart: false` to let the same process return.

The lifecycle document sets `ready_to_stop: true` once an engine is `drained` and has no pending KV handoffs. During a whole-wave drain, every engine stays not ready until the whole wave reaches `drained`.

## Readmission checks

A readmission request moves `drained` or `blocked` engines into `validating`, revokes router trust in them, and runs nine checks. Single-engine checks also involve the live peers participating in its test handoff, and wave checks cover the entire wave:

1. **Health**: Engine responds on `/health`.
2. **Attestation**: Sidecar attestation matches the engine contract, and the router grants trust to the attested process.
3. **Role**: Router restores the engine's role (failures record `role switch failed`).
4. **Profile generation**: Attested launch matches the launch against which the engine's profiles were measured.
5. **Model**: Engine serves the fleet's model and matches the attested model identity of active peers (or of other engines in the wave).
6. **Process identity**: With `restart: true`, the process start time must be newer than the one recorded at drain (otherwise failing with `engine process did not restart after drain`). With `restart: false`, the router records the start time and passes.
7. **Generation**: Engine completes a one-token request. Concurrent KV connectors skip this check.
8. **Fabric**: Two-token completions pass over the transfer fabric for every pair listed below.
9. **Final health**: Engine responds on `/health` again, with no process identity or attestation change during validation.

The backend's role model decides which pairs run the fabric check:

- **Router-assigned roles, one engine**: The engine hands off to the first live peer that can decode, and the first live peer that can prefill hands off to it. `pin` determines capability, not current role.
- **Engine-held roles, one engine**: The engine pairs with a live peer in the opposite role for a prefill-to-decode test handoff. Without such a peer, validation fails with `fabric validation requires a peer in the opposite role`. After a prefill engine changes roles, SGLang decode peers must refresh their KV transfer state before validation passes (until then, failing with `<peer> must refresh its transfer state for <engine>`). The router refreshes peers automatically once their active requests finish. If you triggered readmission manually, rerun it afterward.
- **Wave**: Every engine that can prefill sends at least once, and every engine that can decode receives at least once. With engine-held roles, only prefill-to-decode pairs run.

Single-engine fleets with router-assigned roles skip the fabric check.

If every check passes, the engines return to `active` and record `new_process_start`. If any check fails, every engine in the request becomes `blocked`, with `checks` showing successes and `error` naming the failure. Peers whose process changed before or during validation are ejected.

If a router takeover interrupts validation, the new primary restores the engine as `blocked` with `readmission validation was interrupted by router replacement`.

## Whole-wave drain

A whole-wave drain pauses the entire fleet. Until every engine is readmitted, the router stops placing requests, `/health` reports `maintenance`, and `/ready` cites the wave. Monitoring passes pause too, halting role control, recovery probes, liveness sweeps, peer release rounds, and pending leaves. Wave engines validate and readmit together, and single-engine readmission requests are refused.

## Automatic recovery

With an engine contract, the router runs these same checks (minus the restart requirement) before readmitting an ejected engine. Validation starts once both `/health` and the sidecar respond to the recovery probe. Failed engines stay `blocked` and retry after 5, 10, 20, 40, and then every 60 seconds. If only fabric handoffs fail, the lifecycle document sets `relaunch: true`.

During normal operation, every liveness sweep re-attests active engines. The router ejects any engine whose process start time changed, attestation failed, attested launch diverged from profiles, or role couldn't be restored after a restart, logging `process_excluded`. `recovery.readmit_every` controls recovery-probe frequency and `recovery.liveness_every` controls sweep frequency (see [Liveness sweep](engine-health.md#liveness-sweep) for `liveness_every: 0`, and [Engine recovery](../reference/configuration/recovery.md) for settings).

When every engine is ejected simultaneously, the router first tries recovering all responding engines together. If that fails, it validates prefill-decode pairs one at a time until a working group returns to service, then rejoins remaining engines individually. On SGLang fleets missing every engine in a role, the router switches an unpinned engine into that role.

Retries wait 5 seconds, backing off to 10, 20, 40, and 60 seconds after each full round. While waiting, `/health` reports `degraded`.

## Restart policy

`recovery.engine_restart_policy` controls how engines may be replaced:

- **`individual`** (default): Drain, restart, and readmit engines one at a time while others keep serving. Engines may also join and leave.
- **`whole_wave`**: Replace engines only as one fleet-wide wave. Single-engine drains, joins, and leaves are refused. Any ejection or process-identity change blocks every engine with `restart_required` until a full wave restarts and readmits.

Under `individual`, backends can define peer release rounds. After an engine leaves service, the router sends probe completions from a live producer to each live consumer on the backend's schedule, retrying missed consumers. `GET /narwhal/state` exposes rounds under `peer_release`. If no live producer or consumer exists, the router logs that recovery requires a whole-wave restart.

## Membership and generations

Membership is the ordered list of engine entries served by the router, tagged with a generation counter. The fleet file starts at generation 0. Every join or leave publishes a new membership at generation + 1 without mutating entries in place. `GET /narwhal/engines` returns the generation, entries, and leaving engines.

### Join

`POST /narwhal/engines` adds one engine entry. Before running any checks, the router rejects it with HTTP 409 if:

- The restart policy is `whole_wave`, or `engine_contract` is missing or incomplete.
- Its `iid`, URL, or `attestation_url` already belongs to a member.
- `attestation_url` is missing, or the engine belongs to a shared-device group.
- Any current engine isn't `active`.

Next, the router verifies the candidate's attestation against `engine_contract`, checks profiles and calibration against the proposed fleet, and runs single-engine [readmission checks](#readmission-checks). The candidate joins only if every check passes and neither membership nor router control changed in the meantime. On success, its profiles load with the new generation. Rejected candidates leave router state untouched.

### Leave

`DELETE /narwhal/engines/{iid}` drains an engine and flags its record `leaving`. Unknown engines return HTTP 404. The router rejects the request with HTTP 409 if:

- `deadline_s` isn't positive.
- The restart policy is `whole_wave`, or `engine_contract` is missing or incomplete.
- The engine belongs to a shared-device group.
- Any engine isn't `active` (an engine already `drained`, `deadline_exceeded`, or `blocked` on its own can leave without draining again).
- Removing it leaves zero eligible engines.
- Remaining engines would drop below `controller.min_prefill + controller.min_decode`.

While draining, the route returns HTTP 202. If the router can't read the process start time, the engine becomes `blocked` and the route returns HTTP 503. Once the engine reaches `drained` with no resident requests or pending handoffs, the router removes it, increments the generation, and drops its lifecycle, health, and trust state. Already-drained idle engines are removed synchronously (HTTP 200). Otherwise removal runs on a later monitoring pass.

Four events cancel an in-progress leave:

- A readmission request while the engine is `drained` or `blocked`. (Readmitting a `draining` or `deadline_exceeded` engine is refused, so the leave continues.)
- An accepted whole-wave drain.
- A `restart_required` hold under `whole_wave`.
- Automatic recovery validation for that engine.

The router counts joins and leaves by outcome and exports the generation and each engine's lifecycle state as metrics. See [Engine and runtime metrics](../reference/telemetry/engine-metrics.md).

## Engine builds

An engine build is a named `engine_contract` that engines prove at attestation. The router starts with one current build from the fleet file's `engine_contract`. To replace engines without interrupting traffic, register a next build via `PUT /narwhal/engine-builds` and list the engines permitted to run it. The next build can change any field except model and cache geometry, keeping both builds on the same model and KV block layout.

The router rejects a next build when:

- `recovery.engine_restart_policy` is `whole_wave`.
- Another next build is already accepted.
- The router uses a lease (`--lease-path`, `--kubernetes-lease`, or `--lease-url`) or a standby peer (`--standby-of`).

While two builds are accepted:

- Bound engines can attest either contract, and the router records whichever build matched last. If readmission fails, the recorded build stays unchanged. Unbound engines must attest the current build. `GET /narwhal/state` lists each engine's build under `membership.builds`.
- Prefill and decode engines pair only within the same build. Decode admission seats, suspect-engine inference probes, and KV transfer refreshes stay within one build. Peer-release probes use a producer from the same build when one is live. Otherwise, they use a live producer from the other build.
- A build accepts requests only while it has a live decode engine. If every decode engine on a build goes down, the router fails the decode leg and retries from prefill on another build within [retry limits](admission.md#retries). It skips any build whose decode engines already failed for that request.
- Engine roles stay locked: the role controller, decode floor, and opening split refuse changes. Automatic recovery readmits engines in their current roles.
- Profile and calibration checks run per build. When `engine.first_token_calibration_path` is set, the next build's calibration must cover every next-build engine before joins, readmissions, or promotion. See [Profile and calibration files](../reference/files/profiles.md).

### Joining, recovery, and promotion

The first two engines on the next build must join together as a prefill-decode pair via `POST /narwhal/engine-builds/pair`. The router attests both against the next build, verifies profiles and calibration, and runs a test handoff. It adds both in one generation or rejects both. Later next-build engines join individually, running fabric checks against peers on the same build.

Because fabric checks require a live same-build peer, the router can't readmit an engine when every other engine on its build is down. During whole-wave readmission, the router attests every engine, pairs them within each build, and fails any engine without a peer. If every next-build engine goes down, remove them via `DELETE /narwhal/engines/{iid}` and join a fresh pair via `POST /narwhal/engine-builds/pair`.

Once every member runs the next build, `POST /narwhal/engine-builds/promote` promotes it to current. If every member still runs the current build, `DELETE /narwhal/engine-builds` withdraws the next build. Each change logs a `build_accepted`, `build_promoted`, or `build_withdrawn` event and updates the saved state file. After promotion, update `engine_contract` in the fleet file so a router starting without saved state uses the new contract.
