---
description: Manage engine drains, readmission checks, fleet joins and leaves, membership generations, rolling engine builds, and restart policies.
type: concept
---

# Engine lifecycle and membership

Draining stops new placements on an engine while keeping it in fleet membership, and readmission returns it to service. Adding or removing an engine publishes a new membership generation. For commands, see [Draining and readmitting engines](../operate/drain.md), [Restarting engines](../operate/restart-engines.md), and [Adding and removing engines](../operate/membership.md). For failure ejections, see [Engine health](engine-health.md).

The router keeps a lifecycle record for every engine removed from placement by an operator or by the router. Each record stores the state, drain deadline, pre-drain process start time, and last validation result. Engines without a record are `active`. `GET /narwhal/lifecycle` returns the records, and every change appends an `engine_lifecycle` event to the journal. See [Control routes](../reference/http-api/control.md) and [Router state files](../reference/files/router-state.md).

Lifecycle and membership operations require a complete `engine_contract`. Only the lease-holding primary router accepts them, while standby or fenced routers return HTTP 503. See [Engine attestation](attestation.md) and [Router lease and failover](router-failover.md).

## Lifecycle states

| State | Meaning |
| --- | --- |
| `active` | Taking requests in placement. |
| `draining` | Excluded from new placements while resident requests finish. |
| `drained` | Idle with no resident requests remaining and pre-drain process start time recorded. |
| `deadline_exceeded` | Still running resident requests after `deadline_s` expired. |
| `validating` | Running readmission checks. |
| `blocked` | Validation failed, process identity could not be read, router failover interrupted validation, fleet recovery is checking other engines, or `whole_wave` requires a restart. Check `error` for the cause. |

A `deadline_exceeded` engine moves to `drained` once its last resident request finishes.

## Draining, restarting and readmitting an engine

Draining, restarting, and readmitting an engine leaves its membership entry and generation unchanged:

1. You request a drain. The router stops new placements, records the process start time, and marks the engine `draining`.
2. Resident requests finish and the engine enters `drained` (or `deadline_exceeded` first if `deadline_s` expires early).
3. Once the lifecycle record shows `ready_to_stop: true`, you replace the engine process.
4. You request readmission. The router revokes trust in the engine, marks it `validating`, and runs [readmission checks](#readmission-checks).
5. If every check passes, the engine returns to `active`. Otherwise the router marks it `blocked` and sets `error`.

## Drain

A drain targets one engine, or all engines when `wave: true`. The router stops placing new requests on each target and reads its process start time. It reads the timestamp directly from vLLM, or from the attestation sidecar for SGLang, TensorRT-LLM, and llama.cpp. If that read fails, the router marks the engine `blocked` and returns HTTP 503. The error message names file-descriptor or memory exhaustion when applicable. Retrying the drain request retries the start-time read.

The router rejects a drain with HTTP 409 when:

- A named engine is not in fleet membership.
- A single-engine drain does not name one engine, or a whole-wave drain omits any member.
- `deadline_s` is not positive.
- Any member is not `active`, except when retrying a failed start-time read or starting a whole-wave drain with no active wave and zero placement-eligible engines.
- A single-engine drain targets the last placement-eligible engine. Only a whole-wave drain can drain the final engine.
- A whole-wave drain sets `restart: false`.

`restart` defaults to `true`, which requires a newer engine process at readmission. Set `restart: false` to readmit the existing process.

The router sets `ready_to_stop: true` once an engine reaches `drained` with no pending KV handoffs. During a whole-wave drain, `ready_to_stop` stays `false` on every engine until the entire wave reaches `drained`.

## Readmission checks

A readmission request moves `drained` or `blocked` engines to `validating`, revokes router trust in them, and runs nine checks in order:

1. The engine responds on `/health`.
2. The sidecar attestation matches `engine_contract`, and the router grants trust to the attested process.
3. The router restores the engine's role (recording `role switch failed` on failure).
4. The attested launch matches the launch used when measuring the engine's profiles.
5. The engine serves the fleet model and matches the attested model identity of active peers (or wave peers).
6. With `restart: true`, the process start time is newer than the pre-drain timestamp (otherwise failing with `engine process did not restart after drain`). With `restart: false`, the router records the current start time.
7. The engine completes a one-token generation request. Engines with concurrent KV connectors skip this check.
8. Two-token completions succeed across the KV transfer fabric for the required engine pairs.
9. The engine responds on `/health` again with no change in process identity or attestation.

The backend's role model selects the pairs for check 8:

- For one engine under router-assigned roles, the engine sends to the first live decode-capable peer and receives from the first live prefill-capable peer. Capability comes from `pin`, independent of current role. Single-engine fleets with router-assigned roles skip the fabric check.
- With engine-held roles for a single engine, the engine runs a prefill-to-decode handoff with a live peer in the opposite role. Without such a peer, check 8 fails with `fabric validation requires a peer in the opposite role`. After an SGLang prefill engine switches roles, decode peers must refresh their KV transfer state before check 8 passes (failing until then with `<peer> must refresh its transfer state for <engine>`). The router refreshes each peer automatically once its in-flight requests finish. Rerun manual readmission afterward.
- In a whole-wave readmission, every prefill-capable engine sends at least once and every decode-capable engine receives at least once. With engine-held roles, only prefill-to-decode pairs run.

When all nine checks pass, the router marks the engines `active` and records `new_process_start`. If any check fails, the router marks every engine in the request `blocked`, lists passed checks in `checks`, and names the failure in `error`. The router ejects any live peer whose process changed before or during check execution.

If a router failover interrupts check execution, the new primary restores the engine as `blocked` with `readmission validation was interrupted by router replacement`.

## Whole-wave drain

A whole-wave drain pauses serving across the fleet until all engines readmit together. The router stops placing requests, reports `maintenance` on `/health`, cites the wave on `/ready`, and rejects single-engine readmission requests. The router also pauses monitoring passes, stopping role control, recovery probes, liveness sweeps, peer release rounds, and pending leaves.

## Automatic recovery

With `engine_contract` in the fleet file, a recovery probe requires responses from both `/health` and the sidecar. Once both respond, the router runs these readmission checks on the ejected engine without the new-process requirement. If a check fails, the engine stays `blocked`. If only fabric handoffs fail, the router sets `relaunch: true` in the lifecycle record.

During liveness sweeps, the router also ejects any active engine that fails re-attestation or cannot restore its role after a restart, logging `process_excluded`. `recovery.readmit_every` and `recovery.liveness_every` set the recovery-probe and sweep intervals (see [Liveness sweep](engine-health.md#liveness-sweep), [Verification by the router](attestation.md#verification-by-the-router), and [Engine recovery](../reference/configuration/recovery.md)).

When every engine is in the ejected set, the router first checks all responding engines together. If that fails, the router checks prefill-decode pairs one at a time until a working group returns to `active`, then readmits remaining engines individually. On SGLang fleets missing all engines in one role, the router switches an unpinned engine into that role.

Failed automatic recovery retries after 5, 10, 20, 40, and then every 60 seconds. During fleet-wide recovery, the router waits after each full round and reports `degraded` on `/health`.

## Restart policy

`recovery.engine_restart_policy` sets how engines restart:

- `individual` (default) lets you drain, restart, readmit, join, and remove one engine at a time while peers keep serving.
- `whole_wave` rejects single-engine drains, joins, and leaves. Any ejection or process change marks every engine `blocked` with `restart_required` until the entire fleet restarts and readmits as one wave.

Under `individual`, backends can schedule peer release rounds after an engine leaves service. The router sends probe completions from a live producer to each live consumer on the backend's schedule and retries missed consumers. `GET /narwhal/state` reports active rounds under `peer_release`. If no live producer or consumer remains, the router logs that recovery requires a whole-wave restart.

## Membership and generations

Membership is the ordered list of engine entries in the router, versioned by a generation counter starting at `0` in the fleet file. Each join or leave publishes a new list at `generation + 1` without mutating existing entries. `GET /narwhal/engines` returns the generation, member entries, and leaving engines.

### Join

`POST /narwhal/engines` adds one engine. The router rejects the request with HTTP 409 before probing when:

- `recovery.engine_restart_policy` is `whole_wave`, or `engine_contract` is missing or incomplete.
- The candidate's `iid`, URL, or `attestation_url` already belongs to a member.
- `attestation_url` is missing, or the candidate belongs to a shared-device group.
- Any current member is not `active`.

Next, the router checks the candidate's attestation against `engine_contract`, checks profiles and calibration for the proposed fleet, and runs single-engine [readmission checks](#readmission-checks). If every check passes and neither membership nor lease ownership changed in the meantime, the router publishes the new generation and loads the candidate's profiles. Rejected joins leave router state unchanged.

### Leave

`DELETE /narwhal/engines/{iid}` drains an engine and removes it from membership. The router returns HTTP 404 for an unknown `iid`, and rejects the request with HTTP 409 when:

- `deadline_s` is not positive.
- `recovery.engine_restart_policy` is `whole_wave`, or `engine_contract` is missing or incomplete.
- The engine belongs to a shared-device group.
- Any member is not `active`, except when the target itself is already `drained`, `deadline_exceeded`, or `blocked` (which skips draining).
- Removing the engine would leave zero eligible engines, or fewer than `controller.min_prefill + controller.min_decode` engines.

For an already-drained idle engine, the router removes it immediately and returns HTTP 200. Otherwise, the router flags the record `leaving` and returns HTTP 202 while the engine drains. If the router cannot read the process start time, it marks the engine `blocked` and returns HTTP 503. Once the engine reaches `drained` with no resident requests or pending handoffs, a monitoring pass removes it and increments the generation. Removal also clears its lifecycle, health, and trust state.

Four events cancel a pending leave:

- A readmission request while the engine is `drained` or `blocked`. The router rejects readmission while the engine is `draining` or `deadline_exceeded`, so the leave continues.
- An accepted whole-wave drain.
- A `restart_required` block under `whole_wave`.
- Automatic recovery checks for that engine.

The router exports metrics for membership generation, per-engine lifecycle state, and join and leave outcomes. See [Engine and runtime metrics](../reference/telemetry/engine-metrics.md).

## Engine builds

An engine build is a named `engine_contract` checked during attestation. At startup, the fleet file's `engine_contract` is the current build. To roll out new settings under traffic, register a next build with `PUT /narwhal/engine-builds` and list the engines allowed to attest it. A next build may change any field except the model and KV cache layout.

The router rejects `PUT /narwhal/engine-builds` when:

- `recovery.engine_restart_policy` is `whole_wave`.
- Another next build is already registered.
- The router is a standby or fenced router (returns HTTP 503).

With a router pair, the primary router replicates accepted build state in its handoff to the standby router. Call `PUT /narwhal/engine-builds/evidence` on every router in the pair to update next-build profiles and calibration before joins or promotion.

While two builds are active:

- Listed engines may attest either build (`GET /narwhal/state` reports each engine's build under `membership.builds`), and unlisted engines must attest the current build.
- The router keeps prefill and decode pairing, prefix-cache keys, decode admission seats, inference probes, and KV transfer refreshes within one build.
- A build serves traffic only while it has a live decode engine. If a build loses its last decode engine, in-flight decode legs fail and retry from prefill on the other build within [retry limits](admission.md#retries).
- Engine roles stay locked.
- The router checks profiles and calibration per build. If the fleet sets `engine.first_token_calibration_path`, that file must cover every next-build engine before joins, readmissions, or promotion. See [Profile and calibration files](../reference/files/profiles.md).

### Joining, recovery, and promotion

Join the first two next-build engines together as a prefill-decode pair via `POST /narwhal/engine-builds/pair`, then join remaining engines one at a time.

Fabric checks require a live peer on the same build, so an engine cannot readmit while every peer on its build is down. If all next-build engines fail, remove them with `DELETE /narwhal/engines/{iid}` and join a new pair.

Once every member runs the next build, promote it to current with `POST /narwhal/engine-builds/promote` and update `engine_contract` in the fleet file. While every member still runs the current build, `DELETE /narwhal/engine-builds` withdraws the next build.
