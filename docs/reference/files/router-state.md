---
description: Schemas for state handoff, lease, witness state, lease fence, and residency state files, plus lifecycle, membership, and engine builds documents.
type: reference
---

# Router state files

Narwhal persists router recovery state, lease ownership, and engine sidecar state in five on-disk files. The state handoff snapshots router state for restarts and standby failover. Lease files track which router in a primary/standby pair controls the fleet (on Kubernetes, a `Lease` object replaces the lease file) and store no router state.

| File | Contents | Written by | Read by |
| --- | --- | --- | --- |
| [State handoff](#state-handoff) | Router membership, roles, ejections, lifecycle state, builds, and counters | Primary router, and standby router when saving handoffs from the primary | Router starting with `--resume` or `recovery.resume`, and standby router at startup |
| [Lease file](#lease-file) | Lease epoch, holder, and expiry | Router claiming, renewing, or releasing the lease | Both routers in the pair |
| [Witness state file](#witness-state-file) | Latest witness lease grant | Lease witness | Lease witness at startup |
| [Lease fence file](#lease-fence-file) | Highest router lease epoch admitted by the engine sidecar | Engine attestation sidecar | Same sidecar at startup |
| [Residency state file](#residency-state-file) | Saved prefix-residency index | Engine attestation sidecar | Same sidecar at startup |

Router control routes also return in-memory [lifecycle](#lifecycle-document), [membership](#membership-document), and [engine builds](#engine-builds-document) documents. For how leases and state handoffs coordinate failover, see [Router lease and failover](../../concepts/router-failover.md).

Every document on this page begins with `schema` and `schema_version`. For supported contract versions, see [Command results and contract versions](command-results.md).

## State handoff

| | |
| --- | --- |
| Schema | `narwhal.handoff`, version 3 (this build also reads version 2) |
| Path | `recovery.state_path` in the [router fleet file](../configuration/router-fleet-file.md) (`runs/state.json` by default) |

The router writes a temporary file in the state file's directory and atomically renames it into place at these points:

- After every monitoring pass, and after any role change between passes.
- After every drain, readmission, join, or leave request, and after every engine build change.
- On shutdown while holding a valid lease.

A standby router writes handoffs fetched from the primary to the same path. Starting `narwhal-serve` with `--resume` (or `recovery.resume` in the router fleet file) restores membership, roles, ejections, lifecycle state, engine builds, and counters from this file.

| Field | Type | Meaning |
| --- | --- | --- |
| `at` | float | Snapshot Unix timestamp in seconds. |
| `nonce` | string or null | Nonce from the standby's handoff request (32 lowercase hex digits). Null in local handoffs and in replies to requests without a nonce. |
| `run` | string | Journal run ID of the router process that wrote the handoff. See [Request journal](journal.md). |
| `model` | string | Served model name. |
| `epoch` | integer | Writer lease epoch (`0` when running without a lease). |
| `holder` | string | Writer lease holder name. |
| `engines` | list of strings | Sorted member engine IDs. |
| `membership.generation` | integer | Membership generation counter. |
| `membership.engines` | list | One fleet-file engine entry per member (`iid`, `url`, `role`, plus `pin`, `attestation_url`, and `shared_device` when set). |
| `roles` | object | Active role per engine, keyed by engine ID. |
| `ejected` | list of strings | Sorted ejected engine IDs. |
| `inference_sources` | object | Peer engines that reported an inference failure for each suspect engine. An empty string marks a report without a peer. |
| `counters` | object | Request totals: `offered`, `unsized_offered`, `served`, `slo_met`, `expired`, `invalid_requests`, `failed`, `refused`, `rejected`, `cancelled`, and `unserved`. |
| `outcome_reasons` | object | Reason counts grouped by request outcome. |
| `lifecycle` | object | Engine lifecycle state, detailed below. |
| `builds` | object | Accepted engine builds (see [`builds`](#builds)). When absent, the router falls back to its fleet file. |
| `demand_risk` | object or null | Latest demand-risk event (`kind`, age in seconds `age_s`, and per-kind counts in `events`), or `null` if none occurred. |

`lifecycle` contains:

| Field | Type | Meaning |
| --- | --- | --- |
| `wave_id` | string | Active whole-wave drain or recovery ID, or empty when no wave is open. |
| `records` | list | One [drain record](#drain-record) per engine undergoing drain, restart, or readmission. |
| `events` | list | Latest 200 lifecycle events, each containing the fields of an `engine_lifecycle` journal row without `schema`, `schema_version`, or `run`. |
| `engine_restart_policy` | string | `individual` or `whole_wave`. A router refuses any handoff whose policy differs from its own. |
| `process_starts` | object | Engine process start times keyed by engine ID. |
| `opening_pending` | boolean | True when the router will move engines to the [opening split](../../concepts/role-control.md#opening-split) after the active restart wave completes (`false` when absent). |

### `builds`

| Field | Type | Meaning |
| --- | --- | --- |
| `current` | object or null | Engine contract fields of the current build (`null` without an `engine_contract`). |
| `next` | object or null | Engine contract fields of the accepted next build (`null` when accepting a single build). |
| `bound` | list of strings | Engines allowed to attest the next build. |
| `on_next` | list of strings | Sorted `bound` engines whose latest attestation matched the next build. |
| `origin` | string or null | Contract fingerprint from the writing router's fleet file. |

On resume, the router applies `builds` and sets its active contract to `current` when the fleet file's `engine_contract` matches `origin` or `current`. The router ignores `builds` if `current` or `next` alters any model or cache-geometry field. A router configured with a lease or standby peer drops `next` and `bound` on resume and logs a warning.

### Drain record

| Field | Type | Meaning |
| --- | --- | --- |
| `iid` | string | Engine ID. |
| `state` | string | Drain lifecycle state: `draining`, `drained`, `deadline_exceeded`, `blocked`, `validating`, or `active`. |
| `requested_at` | float | Timestamp when the drain was requested. |
| `deadline_at` | float | Drain deadline timestamp. |
| `restart_required` | boolean | True when the engine must restart before readmission. |
| `wave_id` | string | Owning wave ID (empty for single-engine drains). |
| `old_process_start` | float or null | Engine process start time recorded when the drain began. |
| `new_process_start` | float or null | Restarted engine process start time. |
| `error` | string | Latest validation or drain error. |
| `checks` | list of strings | Validation checks passed by the engine. |
| `leaving` | boolean | Present and `true` when the drain removes the engine from fleet membership. |

### Signature

On-disk handoff files are unsigned. Over HTTP, the standby fetches signed handoffs from `GET /narwhal/handoff` on the primary:

- The standby sends a fresh 16-byte random nonce (32 lowercase hex digits) in `X-Narwhal-Handoff-Nonce`.
- The primary returns a version 3 handoff echoing `nonce` and sets `X-Narwhal-Handoff-Signature: sha256=<hex>`.
- `<hex>` is the HMAC-SHA256, keyed by the router control token, over `["handoff", <epoch>, <holder>, <at>, <nonce>]`, a newline, and the response body. The JSON array uses standard Python `json.dumps` spacing (`, ` between items).

If an earlier-release standby omits `X-Narwhal-Handoff-Nonce`, the primary replies with a version 2 handoff where `nonce` is `null` and omits `nonce` from the signed array.

The standby rejects a handoff in any of these cases:

- `schema_version` cannot be read or the HMAC signature fails verification.
- A version 3 handoff carries a `nonce` different from the request header. This check blocks replay of captured responses.
- A version 2 handoff contains a `nonce` key. Current primaries write `nonce` and always reply to current standbys with version 3, so a version 2 payload with `nonce` indicates a replay or a stripped `X-Narwhal-Handoff-Nonce` header.

When an earlier-release primary serves a version 2 handoff without a `nonce` key, the standby accepts it and logs a warning naming the primary. It validates the handoff by age, sequence order, and lease record as described in [Standby](../../concepts/router-failover.md#standby). The next major release drops version 2 support.

## Lease file

| | |
| --- | --- |
| Schema | `narwhal.router-lease`, version 1 |
| Path | `narwhal-serve --lease-path` |

Both routers mount the shared filesystem holding the lease file. To update the lease, a router acquires an exclusive `flock` on `<path>.lock`, reads the current file, writes a temporary file, and atomically renames it over the lease path. When `--lease-witness` is set, the router reads and writes the lease only while that marker file exists.

| Field | Type | Meaning |
| --- | --- | --- |
| `epoch` | integer | Monotonic fencing token (`>= 1`). Acquiring a free or expired lease increments `epoch` by `1`. |
| `holder` | string | Holder identity: `<router_id>:<32_hex_digits>`, regenerated each time the router process starts. |
| `expires_at` | float | Wall-clock expiry timestamp. Claims and renewals set `expires_at` to `now + --lease-ttl`. Releases set it to `now`. |
| `updated_at` | float | Wall-clock timestamp of the write. |

Routers reject lease files with missing or unknown fields. A router also cleans up crashed-writer temporary files (`<dir>/.<name>.<pid>.<hex>.tmp` and `.now`) older than ten lease TTLs.

## Witness state file

| | |
| --- | --- |
| Schema | `narwhal.witness-lease`, version 1 |
| Path | `narwhal-witness --state` (`~/Narwhal-deploy/<run_id>/witness/lease.json` on the SSH witness host). See [Run directory](run-directory.md). |

The witness writes and syncs this file before responding to any new-epoch grant, any grant that changes the time to live (TTL), or any lease release. Same-TTL renewals do not rewrite the file.

| Field | Type | Meaning |
| --- | --- | --- |
| `epoch` | integer | Epoch of the latest grant. |
| `holder` | string | Holder name of the latest grant (at most 256 characters). |
| `ttl_s` | float | TTL of the latest grant in seconds. |
| `released` | boolean | True when the holder explicitly released the lease. |

The witness does not persist a wall-clock expiry. If the witness restarts and finds an unreleased lease in this file, it treats the lease as held for `ttl_s` from startup. If the state file is missing at startup, the witness refuses all lease grants for `--max-ttl` seconds.

For HTTP endpoints, see [Witness routes](../http-api/witness.md).

## Lease fence file

| | |
| --- | --- |
| Schema | `narwhal.lease-fence`, version 1 |
| Path | `narwhal-attest --fence-state` (`lease-fence.json` in the engine launch directory on SSH hosts, or on `/narwhal-state` in Kubernetes pods) |

The attestation sidecar writes and syncs this file before replying to any router request carrying a lease epoch higher than the stored `epoch`. The sidecar refuses to start if the existing file is unreadable or carries a different schema.

| Field | Type | Meaning |
| --- | --- | --- |
| `epoch` | integer | Highest router lease epoch admitted by the sidecar. |

For fencing mechanics during failover, see [Engine-side fence](../../concepts/router-failover.md#engine-side-fence).

## Residency state file

| | |
| --- | --- |
| Schema | `narwhal.residency-state`, version 1 |
| Path | `narwhal-attest --residency-state` (`residency-state.msgpack` in the same directory as the [lease fence file](#lease-fence-file)) |

The sidecar writes this MessagePack file with owner-only permissions while its prefix index is valid, and deletes unfinished temporary files on startup. For recovery behavior, see [Restart of the sidecar](../../concepts/prefix-residency.md#restart-of-the-sidecar).

When SGLang uses a page size below 64 tokens, `index` stores each cached page's token IDs and therefore contains cached prompt tokens. `narwhal diagnostics collect` excludes `residency-state.msgpack` from diagnostic bundles.

| Field | Type | Meaning |
| --- | --- | --- |
| `engine` | object | Engine `version` and `process_start_time_seconds`. |
| `index` | object | Served model name, engine contract fingerprint, latest `sequence`, `block_size`, cache groups, block identities, and SGLang page entries. |

## Lifecycle document

| | |
| --- | --- |
| Schema | `narwhal.lifecycle`, version 1 |
| Returned by | `/narwhal/lifecycle` and the drain and readmit routes (see [Control routes](../http-api/control.md)) |

The router assembles this document in memory on each request without writing it to disk. Diagnostic bundles and the router stages of `narwhal deploy run` save snapshots of the response.

| Field | Type | Meaning |
| --- | --- | --- |
| `router.controls_fleet` | boolean | True when this router holds fleet control. |
| `router.ready` | boolean | True when this router is ready to serve traffic. |
| `router.fleet_sha256` | string | SHA-256 digest of the loaded fleet file. |
| `wave.id` | string | Open wave ID. |
| `wave.active` | boolean | True when a wave is open. |
| `wave.ready_to_stop` | boolean | True when a wave is open and all engines in the wave have drained. |
| `engines` | object | Per-engine lifecycle state keyed by engine ID, detailed below. |
| `events` | list | Latest 200 lifecycle events. |
| `engine_restart_policy` | string | `individual` or `whole_wave`. |
| `process_starts` | object | Observed process start timestamps keyed by engine ID. |
| `error` | string | Error message from the control request that returned this document. |

Each entry under `engines` contains:

| Field | Type | Meaning |
| --- | --- | --- |
| `state` | string | Engine lifecycle state (`active` when the engine has no drain record). |
| `draining` | boolean | True when the scheduler excludes the engine as draining. |
| `accepts_new` | boolean | True when the engine is eligible for new placements. |
| `ready_to_stop` | boolean | True when the engine process is safe to stop: it is drained, its process start is recorded, its wave is ready, and no KV handoff is pending. |
| `resident` | object | Active requests on the engine, keyed by `prefill` and `decode`. |
| `pending_handoffs` | integer | Outstanding KV handoffs owed by the engine. |
| `deadline_at` | float or null | Drain deadline timestamp. |
| `restart_required` | boolean | True when the engine must restart before readmission. |
| `leaving` | boolean | True when the drain removes the engine from fleet membership. |
| `wave_id` | string | Wave ID owning the engine's drain. |
| `old_process_start`, `new_process_start` | float or null | Engine process start timestamps before and after restart. |
| `checks` | list of strings | Validation checks passed by the engine. |
| `error` | string | Latest drain or validation error. |
| `relaunch` | boolean | True when validation blocked the engine on fabric checks alone without requiring a restart. Relaunching validation can clear the block. |

## Membership document

| | |
| --- | --- |
| Schema | `narwhal.membership`, version 1 |
| Returned by | `/narwhal/engines` and `POST /narwhal/engine-builds/pair` (see [Control routes](../http-api/control.md)) |

| Field | Type | Meaning |
| --- | --- | --- |
| `generation` | integer | Membership generation, starting at `0` and incrementing by `1` on each join or leave. |
| `engines` | list | One fleet-file engine entry per current member. |
| `leaving` | list of strings | Sorted IDs of engines draining to leave the fleet. |
| `error` | string | Error message from the request. |
| `join` | object or null | Single-engine join outcome (`iid`, `joined`, `checks`, and `failures`), or `null` on other routes. |
| `pair` | list or null | Two join outcome objects for a pair join (prefill engine first, decode engine second), using the same fields as `join`. Null on other routes. |

For join and leave workflows, see [Engine lifecycle and membership](../../concepts/engine-lifecycle.md).

## Engine builds document

| | |
| --- | --- |
| Schema | `narwhal.engine-builds`, version 1 |
| Returned by | `/narwhal/engine-builds` and `POST /narwhal/engine-builds/promote` (see [Control routes](../http-api/control.md)) |

| Field | Type | Meaning |
| --- | --- | --- |
| `current` | object or null | Active build (`fingerprint` and `contract` fields), or `null` without an `engine_contract`. |
| `next` | object or null | Accepted next build (`fingerprint`, `contract`, and bound `engines`), or `null` when accepting one build. |
| `engines` | object | Build last attested by each member (`current` or `next`), keyed by engine ID. |
| `error` | string | Error message from the request. |

For rolling engine upgrades across builds, see [Engine builds](../../concepts/engine-lifecycle.md#engine-builds).
