---
description: Coordinate primary/standby router pairs using shared lease stores, local and sidecar fencing, signed state handoffs, and safe takeover.
type: concept
---

# Router lease and failover

Router pairs share a lease to agree on which router controls the fleet. If the primary loses lease connectivity, it fences itself before expiry so the standby can take over cleanly. See [Recovering a router](../operate/routers.md) for recovery steps and [`narwhal-serve`](../reference/cli/narwhal-serve.md) for flags.

## The lease

In a router pair, the lease holder acts as primary and controls the fleet. The standby shadows the primary and returns HTTP 503 to completion requests. Routers running without a lease store always control their fleet.

Each lease record holds three fields:

- **Holder**: The router ID (`--router-id`) plus a random suffix generated on every startup.
- **Epoch**: A counter incremented whenever a router claims an absent, expired, or released lease. Renewals (and re-claims by the current holder before expiry) keep the epoch unchanged.
- **Expiry**: Lease expiration time, pushed `--lease-ttl` seconds ahead on every successful claim or renewal.

A claim succeeds when the lease is absent, expired, released, or already held by the claimant. The primary renews every `--lease-renew-interval` seconds and releases on graceful shutdown so the standby can take over without waiting for expiry.

## Failover following lease loss

This timeline traces a primary losing contact with the witness under default settings (`--lease-ttl 5`, `--lease-renew-interval 1`, `--lease-safety-margin 1`, `--standby-probe-interval 0.25`, `--standby-takeover-after 4`). Times count seconds since the last renewal reached the witness:

| Time | Primary | Standby |
| --- | --- | --- |
| 0 | Sends the last renewal that succeeds. The witness keeps the lease until 5, and the local deadline of the primary is 0 + 5 - 1 = 4. | Probes the primary every 0.25 s and reports `shadowing`. |
| 1 to 3 | Its renewals do not reach the witness. It still controls the fleet, because the local deadline has not passed. | Its probes pass. |
| 4 | The local deadline passes. The primary stops controlling the fleet, and `/health` reports `status: fenced`. Its next renewal fails, and `/health` then returns HTTP 503. | Its probes start to fail, because `/ready` of the primary reports `control_ready: false`. |
| About 5 | Stays fenced and waits for the witness to respond. | After 4 failed probes it attempts a takeover on every probe. The claim fails until the witness counts the lease as expired, at 5. |
| After 5 | When the witness responds with the new holder, the fenced router exits with status 3, and its supervisor starts it again as the standby. | Acquires the lease at the next epoch, restores the handoff, checks the engines and becomes primary. |

Between t=4 and takeover, neither router controls the fleet. Stopping one safety margin early prevents split-brain control. [Fencing](#fencing) covers the sole exception (a paused virtual machine), and [Engine-side fence](#engine-side-fence) covers writes sidecars refuse from stale holders. See [Fencing](#fencing), [Standby](#standby), [Takeover](#takeover), and [Lease stores](#lease-stores) for details.

## Fencing

Every claim and renewal sets a local deadline on the holder:

```text
deadline = time the request was sent + --lease-ttl - --lease-safety-margin
```

The holder steps down `--lease-safety-margin` seconds before another router can claim the lease, measuring the deadline on `CLOCK_BOOTTIME` (which advances during host suspend).

Pausing a router's virtual machine can freeze its guest clock and hide lease expiry. Once resumed, a stale primary could briefly serve alongside the new primary (up to `--lease-renew-interval` seconds) until its next renewal fails. Sidecars reject role switches from the old primary ([Engine-side fence](#engine-side-fence)), though engines may still finish its inference requests. Never pause router VMs at the hypervisor.

Renewals fail immediately if the store reports another holder/epoch, the lease was deleted, a lease file or witness reports expiry, or a lease file has an unsupported schema. When the store is unreachable (or the lease file can't be read, locked, or written), failure triggers only once the local deadline passes. On failure, the primary fences itself: control stops, `/health` returns HTTP 503 with `status: fenced`, and `/ready` reports `reason: lease renewal failed`.

The fenced router waits for the store to reply. If the store still shows it holding the same epoch, it re-acquires the lease and resumes as primary. Otherwise, it exits with status 3 so its supervisor restarts it as standby.

## Engine-side fence

Engines accept any request carrying the engine API key. Each attestation sidecar therefore persists a lease fence (the highest lease epoch seen) at the path given to `narwhal-attest --fence-state`. `narwhal deploy` enables this on every sidecar. See [Lease fence file](../reference/files/router-state.md#lease-fence-file) and [Lease fence routes](../reference/http-api/sidecar.md#lease-fence).

The fence protects role changes on engine-held-role backends (SGLang with `mooncake`). Routers route role switches through the fence whenever they have a lease store, `engine_api_key_env`, and an engine `attestation_url`:

- Role changes go to the sidecar's `POST /v1/engine-write/<route>`, signed with the engine API key and lease epoch. The sidecar forwards them only if epoch >= fence. The router reads the resulting role back from the engine.
- On acquiring the lease (startup or takeover), the router sends `POST /v1/fence` with its epoch to every sidecar in parallel (timeout `engine.health_timeout_s`). Unreachable sidecars retain their old fence until the next role change raises it.

Epochs below the fence fail with HTTP 409 (`stale_lease_epoch`):

- **Refused role change**: Treated as a lost lease. The router skips retrying or excluding the engine, stops controlling the fleet, sets `/ready` to `a sidecar refused lease epoch <epoch>: it has seen epoch <fence>`, and exits with status 3 to restart as standby.
- **Refused `POST /v1/fence` at claim**: The router refuses to serve, releases the lease, and reports `the sidecar of <engine> refused lease epoch <epoch>: it has seen epoch <fence>`.

These writes bypass epoch checks:

- Completion legs, tokenization, llama.cpp slot save/restore calls, and router probes (sent straight to the engine with the API key).
- Role changes from a router without a lease store or without an engine API key.
- Role changes against sidecars running without `--fence-state`. The sidecar returns HTTP 404, so the router forwards directly to the engine and logs `the sidecar <url> has no lease fence` once per sidecar.
- Role changes already admitted by a sidecar before the new holder raised the fence (the sidecar answers the new holder only after forwarding completes).

Fences compare epochs from a single lease store. Resetting a store back to epoch 1 (deleting the lease file, recreating a Kubernetes Lease, or starting a witness without its state file) leaves routers below existing fences, blocking claims until you clear them. See [The standby does not take over](../troubleshooting/routers.md#the-standby-does-not-take-over).

## Standby

Routers started with `--standby-of` shadow the primary at that URL. With `--first-start-primary`, a router checks the lease on startup and becomes primary if the lease is absent or never held (or, with a lease file or witness, unheld or expired longer than `--standby-max-handoff-age` seconds).

After every monitoring pass and urgent role change, the primary writes its control state handoff document to disk. Requests to `/narwhal/handoff` build a fresh handoff signed with HMAC-SHA256 using the control token. See [Router state files](../reference/files/router-state.md).

Every `--standby-probe-interval` seconds, the standby runs a three-step probe:

1. Calls `/ready` on the primary and checks `control_ready: true`.
2. Fetches `/narwhal/handoff` with a fresh random nonce and verifies signature, schema version, nonce, and age. Rejects handoffs missing the request's nonce, older than the last accepted handoff, or skewed over `--standby-max-handoff-age` seconds from its own clock.
3. Reads the lease and confirms it is unexpired with the holder and epoch matching the handoff.

Passing probes save the handoff to disk, and failing steps increment failed probes. Two errors halt probing permanently instead: a signed handoff with an unknown schema name or non-integer version, or a lease file with an unsupported schema/version. The standby then never takes over, reporting `standby polling stopped...` on `/ready`.

### Replayed handoffs

Standbys require signatures covering the fresh nonce sent on each request, blocking network replays. Version 2 handoffs from the previous release omit nonces, so standbys accept them while they're within `--standby-max-handoff-age` seconds old, at least as new as the last accepted handoff, and match the unexpired lease's holder and epoch.

### Handoff compatibility between releases

This release writes nonce-signed version 3 handoffs and reads version 2 for rolling upgrades across adjacent releases:

| Standby | Primary | Handoff | Replay protection |
| --- | --- | --- | --- |
| This release | This release | Version 3 | Nonce, age, order and lease checks |
| This release | Previous release | Version 2 | Age, order and lease checks. The standby logs a warning that identifies the primary. |
| Previous release | This release | Version 2 | Age, order and lease checks |

A primary of this release answers a standby of this release with version 3 only. Rejecting version 2 from it prevents replayed responses or stripped nonce headers from downgrading the pair. The next major release removes version 2.

## Takeover

After `--standby-takeover-after` consecutive failed probes, the standby attempts takeover on each probe:

1. Requires a handoff at most `--standby-max-handoff-age` seconds old. With a witness or Kubernetes Lease, it can also cold-start without a handoff when no lease exists or it expired longer ago than that limit, serving its configured engines at the [opening split](role-control.md#opening-split).
2. Claims the lease (fails while another router holds an unexpired lease).
3. Confirms the new epoch equals `handoff_epoch + 1`. On a Kubernetes Lease, waits out its serving delay ([Kubernetes Lease](#kubernetes-lease)).
4. Restores membership, roles, ejections, suspects, lifecycle records, counters, and demand risk from the handoff.
5. Verifies the profile store covers the engine set (re-checking first-token calibration if the set changed since startup), then confirms the lease is still valid.
6. Sets every engine sidecar's fence to the new epoch ([Engine-side fence](#engine-side-fence)).
7. Verifies every engine's process identity if `engine_contract` is set ([Engine attestation](attestation.md)).
8. Re-confirms lease validity and assumes primary control.

Takeover logs `TAKEOVER:` or `COLD START:` with the claimed epoch and elapsed seconds since the last passing probe. Failures at step 1 or 2 retry next probe. Expiring during step 5 or 8 exits with status 3. Any other late failure releases the lease, keeps `/ready` false, and stops probing.

### Requests after a takeover

Handoffs omit resident requests, so the new primary estimates load from its own requests while engines finish the old primary's streams.

A primary losing or releasing its lease stops accepting new connections and gives in-flight requests up to `serving.graceful_timeout_s` to finish.

- During step 7, incoming requests wait up to `engine.health_timeout_s`, returning HTTP 503 `not_ready` if still unready.
- Requests queued behind a load balancer arrive together and hit normal admission. Under `predictive` mode, requests exceeding the TTFT budget get refused (see [Admission and retries](admission.md)).
- Decode legs landing on engines still finishing old-primary streams can miss first-token deadlines. The scheduler then excludes that engine from new decode legs while a leg awaits its first token and another decode engine is eligible ([Placement](placement.md#candidates)).
- Pre-output decode failures retry on another engine using the new primary's fresh retry budget ([Admission and retries](admission.md)).

Raising `serving.retry_budget` allows more retries without guaranteeing every request succeeds.

An unsupported handoff schema version blocks takeover (for example, when two routers share no common handoff version). Upgrade both routers together ([Upgrading a fleet](../operate/upgrade.md#upgrade-manually-started-routers)).

## Lease stores

Choose one of three stores (differing in which clock governs expiry). Both routers must share the same store and `--lease-ttl`:

| Option | Store | Clock that decides expiry |
| --- | --- | --- |
| `--lease-path` | JSON file on storage mounted by both router hosts | Each router host's wall clock |
| `--lease-url` | `narwhal-witness` HTTP server | Witness host's clock |
| `--kubernetes-lease` | `coordination.k8s.io` Lease in the router pod's namespace | Each router's clock, started when first seeing a Lease version |

### Lease file

Routers take an exclusive `flock` on `<lease file>.lock`, read the JSON file, and replace it via atomic rename. Shared storage must support POSIX `flock`, coherent reads, and atomic rename on one mount. Host clock skew must stay below `--lease-safety-margin`.

Pass `--lease-witness` to require a marker file on the mount. Hosts that lose the mount fail lease operations instead of creating a second lease file on an empty mount point.

### Witness

`narwhal-witness` runs on a third host and grants leases to one router at a time. Routers sign claims, renewals, and releases with the control token, and the witness signs every reply (signature mismatches fail the lease call). See [Witness routes](../reference/http-api/witness.md).

Before replying to any new claim or release, the witness persists epoch and holder to its state file. Restarts reload that file and hold any active lease for one full time to live (TTL). If the state file is missing at startup, it rejects claims for `--max-ttl` seconds so prior leases expire first. See [`narwhal-witness`](../reference/cli/narwhal-witness.md).

### Kubernetes Lease

Holder lives in `holderIdentity`, epoch in `leaseTransitions`, and TTL in `leaseDurationSeconds` (so `--lease-ttl` must be a whole number of seconds). The API server rejects writes based on stale resource versions, preventing simultaneous claims.

Because a Lease object stores no absolute expiry time, newly started routers time `leaseDurationSeconds` locally from when they first observe a version and claim only after it goes unrenewed for that duration. When the Lease is absent or unheld, the router claims it immediately and waits up to one lease duration before serving (in case an unseen holder is still active). Watching a clean release lets the router serve immediately.

## What the operator observes

- `/ready` reports `epoch`, `holder`, `control_ready`, and `reason` when unready (`shadowing` on healthy standbys, or the blocking step such as `no fresh handoff` or `lease unavailable: ...`). See [Checking fleet state](../operate/state.md).
- `ha` in [`/narwhal/state`](../reference/http-api/state.md) reports `role` (`active`, `standby`, or `fenced`), `epoch`, `holder`, and `blocked`.
- `narwhal_router_role` and `narwhal_router_lease_epoch` export role and epoch ([Engine and runtime metrics](../reference/telemetry/engine-metrics.md)). Witness lease metrics live in [Deployment and process metrics](../reference/telemetry/process-metrics.md).

For stuck fenced routers or standbys failing to take over, see [Routers and failover](../troubleshooting/routers.md).
