---
description: Coordinate primary/standby router pairs using shared lease stores, local and sidecar fencing, signed state handoffs, and safe takeover.
type: concept
---

# Router lease and failover

A primary and standby router coordinate fleet ownership through a shared lease. If the primary loses contact with the lease store, it fences itself before the lease expires so the standby can take over cleanly. See [Recovering a router](../operate/routers.md) for recovery procedures and [`narwhal-serve`](../reference/cli/narwhal-serve.md) for flags.

## The lease

In a router pair, the lease holder acts as primary and controls the fleet. The [standby](#standby) shadows the primary and returns HTTP 503 to completion requests. A router running without a [lease store](#lease-stores) always controls its fleet.

Each lease record stores three fields:

| Field | Description |
| --- | --- |
| Holder | The router ID (`--router-id`) plus a random suffix generated on every startup. |
| Epoch | Monotonic counter incremented when a router acquires an absent, expired, or released lease. Renewals and pre-expiry re-acquisitions by the current holder leave the epoch unchanged. |
| Expiry | Expiration timestamp extended by `--lease-ttl` seconds on every acquisition or renewal. |

A router can acquire a lease when the lease is absent, expired, released, or already held by that router. The primary renews every `--lease-renew-interval` seconds and releases the lease on graceful shutdown so the standby can take over immediately.

## Failover following lease loss

This timeline traces a primary losing contact with the witness under default settings (`--lease-ttl 5`, `--lease-renew-interval 1`, `--lease-safety-margin 1`, `--standby-probe-interval 0.25`, `--standby-takeover-after 4`). Times are seconds since the last successful renewal:

| Time | Primary | Standby |
| --- | --- | --- |
| 0 | Sends its last successful renewal. The witness holds the lease until 5, and the primary's local deadline is `0 + 5 - 1 = 4`. | Probes the primary every 0.25 s and reports `shadowing`. |
| 1 to 3 | Fails to reach the witness on renewals, but continues controlling the fleet until its local deadline at 4. | Probes continue passing. |
| 4 | Reaches its local deadline, stops fleet control, and sets `/health` to `status: fenced`. Its next renewal fails, and `/health` returns HTTP 503. | Probes fail because the primary's `/ready` reports `control_ready: false`. |
| About 5 | Remains fenced while waiting for a witness reply. | After 4 failed probes, attempts takeover on every probe. Lease requests fail until the witness expires the lease at 5. |
| After 5 | Receives the new holder from the witness and exits with status 3 so its supervisor restarts it as standby. | Acquires the lease at the next epoch, restores the handoff, verifies engines, and becomes primary. |

From `t = 4` until [takeover](#takeover) completes, neither router controls the fleet. Stepping down one safety margin early prevents split-brain control. The only exception is a hypervisor-paused virtual machine (see [Fencing](#fencing)), and sidecar fences block stale role switches on engine-held backends (see [Engine-side fence](#engine-side-fence)).

## Fencing

Every lease acquisition and renewal sets a local step-down deadline on the primary, measured on `CLOCK_BOOTTIME` (which continues advancing during host suspend):

```text
deadline = time the request was sent + --lease-ttl - --lease-safety-margin
```

Stepping down `--lease-safety-margin` seconds before expiry guarantees the primary stops serving before another router can acquire the lease.

Pausing a router virtual machine (VM) at the hypervisor can freeze its guest clock and hide lease expiry. When resumed, a stale primary could briefly serve alongside the new primary for up to `--lease-renew-interval` seconds until its next renewal fails. Sidecars reject role switches from that stale primary (see [Engine-side fence](#engine-side-fence)), though engines may still finish its in-flight inference requests. Never pause router VMs at the hypervisor.

The primary fences itself immediately if the store reports another holder or epoch, an expired or deleted lease, or an unsupported lease-file schema. When the store is unreachable (or the router cannot read, lock, or write the lease file), the primary keeps serving until its local deadline passes and then fences itself. Once fenced, the router stops fleet control, returns HTTP 503 with `status: fenced` on `/health`, and reports `reason: lease renewal failed` on `/ready`.

The fenced router waits for the store to respond. If the store still shows it holding the same epoch, the router re-acquires the lease and resumes as primary. Otherwise, it exits with status 3 so its supervisor restarts it as standby.

## Engine-side fence

Engines accept any request carrying the engine API key. To block stale primaries on engine-held-role backends (SGLang with `mooncake`), each attestation sidecar persists a lease fence (the highest lease epoch seen) at the path passed to `narwhal-attest --fence-state`. `narwhal deploy` enables this flag on every sidecar. See [Lease fence file](../reference/files/router-state.md#lease-fence-file) and [Lease fence routes](../reference/http-api/sidecar.md#lease-fence).

Whenever a router has a lease store, `engine_api_key_env`, and an engine `attestation_url`, it routes role switches through the sidecar fence:

- The router sends role switches to `POST /v1/engine-write/<route>` on the sidecar, signed with the engine API key and lease epoch. The sidecar forwards the write only if `epoch >= fence`, and the router reads the resulting role back from the engine.
- Upon acquiring the lease at startup or takeover, the router sends `POST /v1/fence` with its epoch to every sidecar in parallel (timeout `engine.health_timeout_s`). Unreachable sidecars keep their old fence until the next role switch raises it.

When `epoch < fence`, the sidecar returns HTTP 409 (`stale_lease_epoch`). If a sidecar refuses a role switch, the router treats its lease as lost and skips retries and engine ejection. It stops fleet control, sets `/ready` to `a sidecar refused lease epoch <epoch>: it has seen epoch <fence>`, and exits with status 3 to restart as standby. If a sidecar refuses `POST /v1/fence` when the router acquires the lease, the router releases the lease, refuses to serve, and reports `the sidecar of <engine> refused lease epoch <epoch>: it has seen epoch <fence>`.

Four categories of writes bypass epoch checks:

- Completion legs, tokenization, llama.cpp slot save and restore calls, and router probes, which go straight to the engine with the API key.
- Role switches from a router configured without a lease store or without an engine API key.
- Role switches sent to sidecars running without `--fence-state`. The sidecar returns HTTP 404, so the router forwards directly to the engine and logs `the sidecar <url> has no lease fence` once per sidecar.
- Role switches already admitted by a sidecar before the new primary raised the fence (the sidecar responds to `POST /v1/fence` only after finishing the in-flight forward).

Sidecar fences compare epochs from a single lease store. Deleting the lease file, recreating a Kubernetes Lease, or starting a witness without its state file resets the store to epoch 1. Existing fences then block lease acquisition until you clear the fence files. See [The standby does not take over](../troubleshooting/routers.md#the-standby-does-not-take-over).

## Standby

A router started with `--standby-of` shadows the primary at that URL. With `--first-start-primary`, the router checks the lease on startup and starts as primary when the lease is absent or never held. On a lease file or witness, it also starts as primary when the lease is free or expired past `--standby-max-handoff-age` seconds.

After every monitoring pass and urgent role switch, the primary writes its control-state handoff document to disk. Requests to `/narwhal/handoff` build a fresh handoff signed with HMAC-SHA256 using the control token. See [Router state files](../reference/files/router-state.md).

Every `--standby-probe-interval` seconds, the standby runs a three-step probe:

1. Call `/ready` on the primary and check `control_ready: true`.
2. Fetch `/narwhal/handoff` with a fresh random nonce and verify the signature, schema version, nonce, monotonic order, and age. The standby rejects handoffs missing its nonce, older than the last accepted handoff, or skewed more than `--standby-max-handoff-age` seconds from its own clock.
3. Read the lease store and confirm the lease is unexpired with the same holder and epoch as the handoff.

When all three steps pass, the standby saves the handoff to disk. Failed steps increment the failed-probe counter, except on two fatal schema errors. The standby stops probing permanently on a signed handoff with an unknown schema name or non-integer version, or an unsupported lease-file schema or version. It then never takes over and reports `standby polling stopped...` on `/ready`.

### Replayed handoffs

The primary signs the standby's fresh request nonce in each HMAC signature to block network replays. During upgrades from the previous release, standbys still accept version 2 handoffs (which omit nonces) when all three checks pass:

- The handoff is at most `--standby-max-handoff-age` seconds old.
- The handoff is at least as new as the last accepted handoff.
- Its holder and epoch match the unexpired lease.

### Handoff compatibility between releases

This release writes nonce-signed version 3 handoffs and reads version 2 for rolling upgrades across adjacent releases:

| Standby | Primary | Handoff | Replay protection |
| --- | --- | --- | --- |
| This release | This release | Version 3 | Nonce, age, order, and lease checks |
| This release | Previous release | Version 2 | Age, order, and lease checks. The standby logs a warning naming the primary. |
| Previous release | This release | Version 2 | Age, order, and lease checks |

When both routers run this release, the primary serves only version 3 and the standby rejects version 2 from it. Replayed responses or stripped nonce headers cannot downgrade the pair. The next major release removes version 2.

## Takeover

After `--standby-takeover-after` consecutive failed probes, the standby attempts takeover on each probe:

1. Require a handoff at most `--standby-max-handoff-age` seconds old. With a witness or Kubernetes Lease, the standby can also cold-start at the [opening split](role-control.md#opening-split) when no lease exists or the lease expired past `--standby-max-handoff-age` seconds ago.
2. Acquire the lease (fails while another router holds an unexpired lease).
3. Confirm the new epoch equals `handoff_epoch + 1`. On a [Kubernetes Lease](#kubernetes-lease), wait for the required serving delay.
4. Restore membership, roles, ejections, suspects, lifecycle records, counters, and demand risk from the handoff.
5. Verify that loaded profiles cover the engine set (re-checking first-token calibration if membership changed since startup), then confirm the lease remains valid.
6. Set every engine sidecar's fence to the new epoch (see [Engine-side fence](#engine-side-fence)).
7. Verify every engine's process identity when `engine_contract` is set (see [Engine attestation](attestation.md)).
8. Confirm lease validity again and assume primary control.

On success, the router logs `TAKEOVER:` or `COLD START:` with the acquired epoch and elapsed seconds since the last passing probe. If step 1 or 2 fails, the standby retries on the next probe. If the lease expires during step 5 or 8, the router exits with status 3. Any other failure after step 2 releases the lease, keeps `/ready` false, and stops probing. If two routers share no common handoff schema version, the standby cannot take over, so upgrade both routers together (see [Upgrading a fleet](../operate/upgrade.md#upgrade-manually-started-routers)).

### Requests after a takeover

A primary that loses or releases its lease stops accepting new connections and gives in-flight requests up to `serving.graceful_timeout_s` to finish. Because handoffs omit resident requests, the new primary estimates load from its own requests while engines finish streams started by the old primary:

- During step 7, incoming requests wait up to `engine.health_timeout_s` and return HTTP 503 `not_ready` if attestation has not finished.
- Requests queued behind a load balancer arrive together and run through normal admission. Under `predictive` mode, the router refuses requests projected to exceed the TTFT budget (see [Admission and retries](admission.md)).
- Decode legs placed on engines still finishing old-primary streams can miss first-token deadlines. The scheduler sidelines that engine from new decode legs while a leg awaits its first token and another decode engine is eligible (see [Placement](placement.md#candidates)).
- Pre-output decode failures retry on another engine using the new primary's fresh retry budget (see [Admission and retries](admission.md)). Raising `serving.retry_budget` permits more retries without guaranteeing every request succeeds.

## Lease stores

Both routers must share the same store and `--lease-ttl`. The three supported stores differ in which clock decides expiry:

| Option | Store | Clock that decides expiry |
| --- | --- | --- |
| `--lease-path` | JSON file on storage mounted by both router hosts | Each router host's wall clock |
| `--lease-url` | `narwhal-witness` HTTP server | Witness host's clock |
| `--kubernetes-lease` | `coordination.k8s.io` Lease in the router pod's namespace | Each router's clock, started when first observing a Lease version |

### Lease file

Routers acquire an exclusive `flock` on `<lease file>.lock`, read the JSON file, and update it via atomic rename. Shared storage must support POSIX `flock`, coherent reads, and atomic rename on a single mount, and host clock skew must stay below `--lease-safety-margin`.

Pass `--lease-witness` to require a marker file on the mount. Hosts that lose the mount fail lease operations instead of creating a second lease file on an empty mount point.

### Witness

`narwhal-witness` runs on a third host and grants leases to one router at a time. Routers sign acquisition, renewal, and release requests with the control token, and the witness signs every reply (signature mismatches fail the lease call). See [Witness routes](../reference/http-api/witness.md).

Before replying to any acquisition or release, the witness persists the epoch and holder to its state file. On restart, the witness reloads that file and holds any active lease for one full time to live (TTL). If the state file is missing at startup, the witness rejects lease acquisitions for `--max-ttl` seconds so prior leases expire first. See [`narwhal-witness`](../reference/cli/narwhal-witness.md).

### Kubernetes Lease

On Kubernetes, the router stores the holder in `holderIdentity`, the epoch in `leaseTransitions`, and the TTL in `leaseDurationSeconds` (so `--lease-ttl` must be a whole number of seconds). The API server rejects updates based on stale resource versions, so simultaneous lease requests cannot both succeed.

A Lease object stores no absolute expiry timestamp. A newly started router times `leaseDurationSeconds` locally from when it first observes a Lease version. It acquires the Lease only after that version goes unrenewed for the full duration. When the Lease is absent or unheld, the router acquires it immediately and waits up to one lease duration before serving in case an unseen holder is still active. If the router observes a clean release, it begins serving immediately.

## What the operator observes

- `/ready` reports `epoch`, `holder`, `control_ready`, and `reason` when unready (`shadowing` on healthy standbys, or the blocking step such as `no fresh handoff` or `lease unavailable: ...`). See [Checking fleet state](../operate/state.md).
- `ha` in [`/narwhal/state`](../reference/http-api/state.md) reports `role` (`active`, `standby`, or `fenced`), `epoch`, `holder`, and `blocked`.
- `narwhal_router_role` and `narwhal_router_lease_epoch` export router role and epoch (see [Engine and runtime metrics](../reference/telemetry/engine-metrics.md)). `narwhal-witness` exports lease metrics documented in [Deployment and process metrics](../reference/telemetry/process-metrics.md).

To troubleshoot stuck fenced routers or standbys that do not take over, see [Routers and failover](../troubleshooting/routers.md).
