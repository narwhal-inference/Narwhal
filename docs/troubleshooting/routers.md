---
description: Diagnose router startup failures, unready or fenced routers, stalled failovers, and split-brain readiness.
type: troubleshooting
---

# Routers and failover

`narwhal fleet status` reports readiness, `/ready` reasons, and lease ownership across the router pair ([Checking fleet state](../operate/state.md)). Each router's `/ready` and `/health` routes return `status`, `reason`, `epoch`, and `holder` ([Inspection routes](../reference/http-api/inspection.md)), and the `narwhal.app` and `narwhal.standby` loggers write router logs.

| Symptom | Section |
| --- | --- |
| `narwhal-serve` exits on startup | [Router startup failures](#router-startup-failures) |
| `narwhal-serve` runs and `/ready` returns HTTP 503 | [`/ready` returns HTTP 503](#ready-returns-http-503) |
| `/health` reports `"status": "fenced"`, or `narwhal-serve` exits with status 3 | [The router is fenced](#the-router-is-fenced) |
| Primary stopped and the standby stays on HTTP 503 | [The standby does not take over](#the-standby-does-not-take-over) |
| `narwhal fleet status` reports `no router stands by to take over` | [The primary has no standby](#the-primary-has-no-standby) |
| Both routers return HTTP 200 on `/ready` | [Two routers are ready](#two-routers-are-ready) |

For lease fencing and state handoff mechanics, see [Router lease and failover](../concepts/router-failover.md). For operational restart procedures, see [Recovering a router](../operate/routers.md).

## Router startup failures

When `narwhal-serve` exits during startup, stderr identifies which step failed:

| Stderr line | Cause |
| --- | --- |
| `narwhal-serve: error: <problem>` after usage text | A CLI option failed parsing or bounds checks. |
| `narwhal-serve: bind <host>:<port>: <error>` | The router could not bind `<host>:<port>` (for example, another process holds the port). |
| `narwhal-serve: load fleet <fleet file>: <problem>` | The router fleet file could not be read or failed schema checks. |
| `narwhal-serve: configure router from <fleet file>: <problem>` | The control token or lease store configuration is invalid. |
| `narwhal-serve: start router: a startup check failed; the log above names it` | A pre-serving startup check failed. Read the preceding log lines for the specific error. |

Match `<problem>` or the startup check log line below, apply the fix, and restart `narwhal-serve` with the same flags:

| Problem | Action |
| --- | --- |
| `--lease-ttl must exceed --lease-renew-interval plus --lease-safety-margin` | Raise `--lease-ttl` or lower `--lease-renew-interval` and `--lease-safety-margin`. |
| `give one of --lease-path, --kubernetes-lease and --lease-url` | Pass only one lease store option. |
| `--standby-of requires --lease-path, --kubernetes-lease or --lease-url for fenced takeover` | Configure the standby against the same lease store as the primary. |
| `--first-start-primary requires --standby-of` | Add `--standby-of` pointing to the peer router's URL. |
| `the control token equals the engine API key in <variable>; generate a separate token` | Generate a router control token distinct from the engine API key. |
| `` no profile for <engines>: run `narwhal-profile` against the fleet first. Placement requires a profile for exactly the configured engine set. `` | Profile the named engines. See [Profiling engines](../measure/profiling.md). |
| `` stale profiles for unconfigured engines: <engines>: run `narwhal-profile` against the fleet first. Placement requires a profile for exactly the configured engine set. `` | Reprofile the fleet so the profile store matches the configured engine set. |
| `<engine> profile generation unreadable: <error>; restart its attestation sidecar if it answers HTTP 503` | Restart the engine's attestation sidecar. |
| Problem starting with `first-token calibration` | Rerun calibration. See [Running preflight and calibration](../measure/preflight.md). |

For all CLI flags, see [`narwhal-serve`](../reference/cli/narwhal-serve.md).

<a id="ready-answers-http-503"></a>

## `/ready` returns HTTP 503

When a router cannot serve traffic, `/ready` returns HTTP 503 with `"status": "not_ready"` and a `reason` (also reported by `narwhal fleet status`). Completion requests sent to that router return HTTP 503 with `error.type` set to `not_ready`, `standby`, or `backend_unavailable`.

Query `/ready` directly to inspect `reason`:

```bash
curl -s http://<router host>:<router port>/ready
```

When multiple conditions apply, `/ready` reports the first matching row in this table:

| `reason` | Cause | Section or guide |
| --- | --- | --- |
| `lease renewal failed` | The router lost its lease and fenced itself. | [The router is fenced](#the-router-is-fenced) |
| `a sidecar refused lease epoch <epoch>: it has seen epoch <fence>` | An engine sidecar rejected a role change because another router already claimed a higher epoch. | [The router is fenced](#the-router-is-fenced) |
| `lease unavailable: <error>` | The lease store did not respond to a claim. | [The lease store refuses or fails](#the-lease-store-refuses-or-fails) |
| `lease held by another router` | The router started without `--standby-of` and found the lease already held. | [A restarted router stays not ready](#a-restarted-router-stays-not-ready) |
| `no fresh handoff`, or another takeover reason | The standby aborted a takeover attempt. | [The standby does not take over](#the-standby-does-not-take-over) |
| `shutting down` | The router received a stop signal and released its lease. | [Recovering a router](../operate/routers.md) |
| `whole-wave drain <wave>`, `whole-wave recovery <wave>`, or `whole-wave restart required: <reason>` | A whole-wave operation blocks request placement (`/health` reports `maintenance`). | [Restarting engines](../operate/restart-engines.md) |
| `monitoring degraded: <stage> <class>` | The router's background monitoring loop failed in `<stage>`. | [Engines](engines.md) |
| `taking over` | The standby is acquiring the lease, loading saved state, and fencing sidecars. | Wait for takeover to complete. |
| `shadowing` | The standby follows a healthy primary. | Normal standby state. No action needed. |
| `lease expired` | The primary's lease passed its safety margin before renewal completed. | [The router is fenced](#the-router-is-fenced) |
| `engine identity validation pending` | The router is checking engine process identities at startup or takeover. | [Engines](engines.md) |
| `no available engines` | Zero engines are eligible for placement (`/health` reports `degraded`). | [Engines](engines.md) |

## The router is fenced

When lease renewal fails or `/ready` reports `lease expired`, the router fences itself: `/health` returns HTTP 503 with `"status": "fenced"`, `narwhal_router_role{role="fenced"}` equals 1, and the router refuses all requests. The router logs:

```text
router fenced: lease renewal failed for epoch <epoch>
```

The fenced router polls the lease store until it responds. On the first failed read, it logs `router fenced: waiting for the lease store to answer: <error>`. Once the lease store answers, one of two outcomes follows:

- If no other router acquired the lease, the router re-acquires its lease, resumes serving, and logs `router fenced at epoch <epoch> serves again at epoch <epoch>: the lease store answers again, and no other router claimed the lease meanwhile`.
- If another router holds the lease, the fenced router logs `router fenced at epoch <epoch>: the router no longer holds the lease; exiting with status 3 so that its supervisor starts it again as the standby` and exits with status 3.

If an engine sidecar rejects a role change with a higher epoch, the router logs `router fenced at epoch <epoch>: a sidecar refused lease epoch <epoch>: it has seen epoch <fence>; exiting with status 3 so that its supervisor starts it again as the standby` and exits with status 3. See [Engine-side fence](../concepts/router-failover.md#engine-side-fence).

1. If the router logged `waiting for the lease store to answer`, fix the lease store using [The lease store refuses or fails](#the-lease-store-refuses-or-fails).
2. Run `narwhal fleet status` to check that one router holds the lease and reports ready.
3. If the router exited with status 3 and no process supervisor restarted it, start it as the standby. See [Recovering a router](../operate/routers.md).

## The lease store refuses or fails

When lease acquisition fails, the router logs `could not claim the lease at start: <error>` or `/ready` reports `lease unavailable: <error>`.

### Lease file

| Error | Action |
| --- | --- |
| `lease directory <directory> does not exist` | Mount the shared lease directory on the router host. |
| `lease witness <file> is missing; the shared lease directory is not mounted here` | Mount the shared lease directory on the router host (`--lease-witness` points to a marker file on shared storage). |
| `lock <lock file> stayed held past the wait deadline` | Identify the process holding `<lock file>` on shared storage, and check that the filesystem supports cross-host file locks. |
| `cannot claim lease <file>: <error>` with `malformed lease document`, `unknown fields`, or `missing fields` | Point `--lease-path` at the router pair's dedicated lease file. |

### Witness

| Error | Action |
| --- | --- |
| `cannot reach the witness at <url>: <error>` | Start `narwhal-witness` and open its port to both router hosts. |
| `the answer from <url> carries no signature of this request under the control token; give both routers and the witness the same NARWHAL_ROUTER_TOKEN` | Set identical `NARWHAL_ROUTER_TOKEN` values on both routers and the witness, then restart the mismatched process. |
| `the witness at <url> refused the request: the request's signature does not match the router control token` | Set identical `NARWHAL_ROUTER_TOKEN` values on both routers and the witness. |
| `the witness at <url> refused the request: the request's time is <offset>s from the witness's clock, past 30s; synchronize the hosts' clocks` | Synchronize clocks across the router and witness hosts. |
| `the witness answered HTTP 503 to a claim: <answer>` | Inspect `cannot write witness state <file>: <error>` in the witness log and fix permissions or storage on `<file>`'s directory. |

When `narwhal-witness` starts without an existing state file, it logs `no witness state at <file>; granting no lease for <seconds>s, until any lease granted before has expired`. During that hold, the witness refuses claims with `the witness started without its state` and reports remaining hold seconds in `narwhal_witness_hold_seconds`. Wait for the hold to expire, and persist `--state` across restarts to avoid future holds. See [`narwhal-witness`](../reference/cli/narwhal-witness.md).

### Kubernetes Lease

| Error | Action |
| --- | --- |
| `cannot read Lease <name>: <error>`, `cannot create Lease <name>: <error>`, or `cannot claim Lease <name>: <error>` | Check that the router pod can reach the Kubernetes API server and that its ServiceAccount has permissions on the Lease. |
| `Lease <name> lasts <seconds>s, longer than this router's --lease-ttl <seconds>; run both routers with the same --lease-ttl` | Run both routers with identical `--lease-ttl` values. |

## The standby does not take over

When the primary stops and the standby remains on HTTP 503, `narwhal fleet status` reports `no router stands by to take over: <url> is <reason>` or `NarwhalRouterDown` fires. The standby attempts takeover after `--standby-takeover-after` consecutive failed probes of the primary, writing any blocking reason to `/ready` (`reason`) and `/narwhal/state` (`ha.blocked`).

Match `reason` from the standby's `/ready` response:

| `reason` | Cause | Action |
| --- | --- | --- |
| `shadowing` | The standby still receives valid handoffs from the primary. | Check whether the primary process actually stopped. |
| `no fresh handoff` | The last handoff is older than `--standby-max-handoff-age`. | With a witness or Kubernetes Lease, wait for a cold-start takeover. With a lease file, restart the primary, or stop the primary and start this router with `--resume` (omitting `--standby-of`). |
| `no fresh handoff: <problem>` | The standby rejected handoffs because of an incompatible handoff version. | Run both routers from the same Narwhal release. |
| `lease unavailable: <error>` | The lease store did not answer the takeover claim. | Fix the lease store using [The lease store refuses or fails](#the-lease-store-refuses-or-fails). |
| `handoff epoch <epoch> cannot precede claimed epoch <epoch>` | Another router acquired the lease between the handoff and this takeover attempt. | Run `narwhal fleet status` to find the current lease holder. |
| `handoff names <engines>, this fleet is <engines>` | The two routers load different engine sets. | Configure both routers with the same router fleet file. |
| `handoff engine restart policy mismatch` | The two routers configure different `engine_restart_policy` values. | Configure both routers with the same router fleet file. |
| `handoff lacks an available engine's process identity` | The handoff omits the process start time for an eligible engine. | Restart engines as described in [Restarting engines](../operate/restart-engines.md). |
| Reason starting with `no profile for <engines>:` | The standby's profile file omits an engine served by the primary. | Copy the primary's profile file to the standby. |
| `lease expired while applying handoff` or `lease expired during identity validation` | Lease renewal timed out mid-takeover. | Wait for the supervisor to restart the router. If timeouts repeat, check [The lease store refuses or fails](#the-lease-store-refuses-or-fails). |
| `standby polling stopped: <error>` | An unhandled error stopped the standby loop (traceback follows `standby polling stopped on an error`). | Restart the standby. |
| `the sidecar of <engine> refused lease epoch <epoch>: it has seen epoch <fence>` | The engine sidecar recorded a higher epoch than the router's lease epoch (either another router acquired the lease, or the lease store reset epochs to 1). | Run `narwhal fleet status`. When no other router holds the lease, [clear the lease fences](#clear-the-lease-fences). |

Also search the standby log for `refused the primary's handoff` or `handoff request failed`:

| Log line ends with | Cause | Action |
| --- | --- | --- |
| `handoff signature does not match the control token` | The primary and standby use different control tokens. | Set the same token on both routers and restart the standby. |
| `handoff is not signed over the nonce of this request: a replay` | An intermediary replayed a recorded handoff response that does not match the request nonce. | Identify what is answering at `--standby-of` in place of the primary. |
| `handoff version 2 from a primary that signs over a nonce: a replay, or X-Narwhal-Handoff-Nonce did not reach the primary` | A proxy stripped `X-Narwhal-Handoff-Nonce`, or an intermediary replayed recorded responses. | Forward `X-Narwhal-Handoff-Nonce` through the proxy, or point `--standby-of` directly at the primary. |
| `HTTP 422` | A proxy changed `X-Narwhal-Handoff-Nonce`, causing the primary to reject the request. | Pass `X-Narwhal-Handoff-Nonce` unchanged, or point `--standby-of` directly at the primary. |

A completed warm takeover logs `TAKEOVER: claimed epoch <epoch> after <count> failed probes; applied run <run> with <count> roles; <seconds>s since last good answer`. A takeover without a fresh handoff (supported with a witness or Kubernetes Lease) logs a `COLD START` line.

### Clear the lease fences

Deleting a lease file, recreating a Kubernetes Lease, or restarting a stateless witness resets lease epochs to 1. Every engine sidecar then holds a higher fence epoch and rejects role changes.

1. Stop both routers.
2. Clear each engine's fence:
    - On SSH hosts, delete `lease-fence.json` from `runs/deploy/<run id>/stages/engine-prepare/<role>/attempt-<n>/launch` on each engine host, then restart its sidecar with `docker restart narwhal-<run id>-sidecar-<n>`.
    - On Kubernetes, delete the engine pods so replacement pods start with empty fences.
3. Restart both routers as described in [Recovering a router](../operate/routers.md).

## A restarted router stays not ready

A router started without `--standby-of` while its peer holds the lease reports `lease held by another router` on `/ready`. Without `--standby-of`, it never shadows the primary or takes over.

1. Stop the router.
2. Restart it with `--standby-of` set to the current lease holder's URL. Adding `--first-start-primary` lets the router start as primary only when the lease is absent, free, or expired past `--standby-max-handoff-age`. Otherwise, it starts as standby. With `--kubernetes-lease`, `--first-start-primary` starts as primary only on an unheld Lease with no prior holder.

`narwhal deploy run` configures both flags automatically for router pairs. See [Recovering a router](../operate/routers.md).

<a id="the-active-router-has-no-standby"></a>

## The primary has no standby

`narwhal fleet status` reports `degraded` with this message, or `NarwhalStandbyRouterDown` fires:

```text
no router stands by to take over: <url> is <reason>
```

`<reason>` is `no answer` when the standby does not respond, or its `/ready` `reason` otherwise (any value other than `shadowing` leaves the primary without an active standby).

1. For `no answer`, start the stopped router with `--standby-of` pointing to the primary.
2. For any other `<reason>`, look it up in [`/ready` returns HTTP 503](#ready-returns-http-503).

## Two routers are ready

`NarwhalMultipleRoutersReady` fires when more than one router in the fleet reports `narwhal_router_ready` equal to 1 for 30 seconds.

1. Request `/ready` on each router and compare `epoch` and `holder`.
2. Compare `--lease-path`, `--lease-url`, or `--kubernetes-lease` across both routers. Routers pointed at separate lease stores each acquire an independent lease.
3. For `--lease-path`, check that both hosts mount the same shared directory. Add `--lease-witness` so a host with a missing mount cannot write a lease to local disk.
4. Stop the router with the lower `epoch` (or either router when `epoch` is equal).
5. Start the stopped router with `--standby-of` and matching lease store flags. Run `narwhal fleet status` to check that one router is ready and the standby reports `shadowing`.
