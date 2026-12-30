---
description: Location and row schemas for the router's request journal, including metadata, request, and event rows.
type: reference
---

# Request journal

The router appends one JSON object per line to its request journal (`journal.jsonl`). Each line belongs to one of three row types:

| Row | Identifying field | When the router writes it |
| --- | --- | --- |
| [Metadata](#metadata-row) | `meta` | Once each time the router opens the journal. |
| [Request](#request-row) | `terminal` | When a client request finishes, regardless of outcome. |
| [Event](#event-rows) | `event` | On each fleet event, such as an ejection, drain, or role-controller decision. |

For supported schema versions, see [Command results and contract versions](command-results.md).

## Find a request by its ID

The router includes its assigned request ID in the `x-request-id` header on every completion response, except unhandled HTTP 500 errors (logged with `"reason": "internal"`). The journal stores this ID in `rid`. Search the responding router's journal by replacing `<request ID>` with that header value:

```bash
grep -hF '"rid": "<request ID>"' journal.jsonl*
```

A completed request row has `"terminal": "completed"` and `"status": 200`. `prefill_iid` and `decode_iid` name the engines that served the request, and `ttft_s`, `tpot_s`, and `duration_s` record its latencies. If the client sent its own `x-request-id` header on the request, search for `"client_rid": "<client ID>"` instead.

<a id="path"></a>

## Path and rotation

Pass `--journal PATH` to `narwhal-serve` to set the journal path. Without `--journal`, the router writes `journal.jsonl` next to `profiles.path` from the [router fleet file](../configuration/router-fleet-file.md).

| Target | Journal location |
| --- | --- |
| SSH hosts | `journal.jsonl` in the `router-start` attempt directory under `~/Narwhal-deploy/<run_id>/` on each router host. `router.json` in that stage records the path relative to `~/Narwhal-deploy/<run_id>/` in `journal`. |
| Kubernetes | `/narwhal-router/journal.jsonl` and rotated `/narwhal-router/journal.jsonl.1` on the `router-state` volume in each router pod. |
| Local | `run-<id>/journal.jsonl` in the [run directory](run-directory.md). |

The router creates the parent directory if needed and opens `journal.jsonl` for appending. It enqueues rows in memory as events occur, and a background writer appends queued rows in order. On graceful shutdown, the router flushes the queue before closing the file. If the router terminates abruptly or encounters a disk write error, queued rows may not reach disk.

When `journal.jsonl` reaches half of `serving.max_journal_bytes`, the router renames it to `journal.jsonl.1` and opens a new `journal.jsonl`. The default combined cap across both files is 256 MiB.

## Metadata row

The metadata row contains a single top-level `meta` object:

| Field | Type | Meaning |
| --- | --- | --- |
| `meta.schema` | string | `narwhal.journal`. |
| `meta.schema_version` | integer | Journal schema version (`1` in this build). |
| `meta.package` | string | `narwhal-inference`. |
| `meta.version` | string | Installed Narwhal version, or `unknown` without package metadata. |
| `meta.git` | string or null | `git describe --always --dirty` output when running from a Narwhal Git checkout. |
| `meta.source` | string | `sha256:` digest of the package Python source files. |

<a id="fields-of-every-other-row"></a>

## Common row fields

Every request row and event row includes these fields:

| Field | Type | Meaning |
| --- | --- | --- |
| `schema` | string | `narwhal.journal`. |
| `schema_version` | integer | Journal schema version. |
| `run` | string | Router start ID: start time in whole seconds, a hyphen, and eight hexadecimal digits. Matches `journal_run` in `/narwhal/state`. |

## Request row

Fields ending in `_s` measure time in seconds. `arrived` and `attempt_failures[].at` read from the router's monotonic clock, so compare them only across rows sharing the same `run`.

| Field | Type | Meaning |
| --- | --- | --- |
| `rid` | string | Router-assigned request ID (UUID). |
| `client_rid` | string or null | Client `x-request-id` request header value. |
| `priority` | string | Admission priority class assigned to the request: `P0`, `P1`, or `P2`. |
| `arrived` | float | Monotonic arrival timestamp. |
| `input_len` | integer | Prompt length in tokens from `input_len_source`, or `0` if the request ended before prompt sizing. |
| `input_sized` | boolean | True when the router sized the prompt. |
| `input_len_source` | string | Source of `input_len`: `prompt` (token IDs), `engine` (engine tokenize route), or `estimate` (router estimate). |
| `input_estimate` | integer or null | Arrival prompt token estimate from text length and image sizes. Null if the request ended before estimation. |
| `wanted_len` | integer | Requested output token limit. |
| `output_len` | integer or null | Output token count from streamed token IDs when available, or from the engine's reported usage. |
| `ttft_s` | float or null | Seconds from arrival to prefill completion. Compared against `slo.ttft_s`. |
| `tpot_s` | float or null | Seconds from prefill completion to the last token, divided by `output_len - 1`. Null for fewer than two output tokens. |
| `first_byte_s` | float or null | Seconds from arrival to the first output token. |
| `decode_tpot_s` | float or null | Seconds from the first to the last output token, divided by `output_len - 1`. Null for fewer than two output tokens. |
| `queue_wait_s` | float | Total seconds spent waiting across all router queues. |
| `queue_waits` | object | Seconds waited in `admission`, `prefill`, and `decode` queues (`null` for stages without wait). |
| `queued_past_limit_s` | float | Total seconds queued decode legs waited past their [first-token limit](../../concepts/kv-handoff.md#first-token-limit) on a busy engine across all attempts (`0.0` if none waited). |
| `admission_price` | object or null | Latest TTFT price computed during admission. See [Admission price](#admission-price). |
| `duration_s` | float | Seconds from arrival to request completion. |
| `attempts` | integer | Total dispatch attempts. |
| `decode_attempts` | integer | Total decode attempts. |
| `attempt_failures` | list | One object per failed attempt. See [Attempt failures](#attempt-failures). |
| `decode_tokens_observed` | integer or null | Decode tokens observed by the router. Null if the engine omits token IDs or output length is unknown. |
| `upstream_seconds` | object | Seconds spent in upstream engine calls, keyed by `prefill` and `decode`. |
| `prefill_iid` | string or null | Engine that ran prefill on the final attempt. |
| `prefill_role` | string or null | Role of `prefill_iid` during prefill. |
| `decode_iid` | string or null | Engine that ran decode on the final attempt. |
| `crossed` | boolean | True when prefill and decode ran on different engines. |
| `single_leg` | boolean | True when the router serves the request on the prefill engine alone because the output limit is below the decode minimum. Once dispatched, `prefill_iid` and `decode_iid` both hold that engine's ID. See [Sequential connectors](../../concepts/kv-handoff.md#sequential-connectors). |
| `cached_tokens` | object | Resident prefix token counts keyed by engine ID. |
| `cache_placement` | object or null | Cache-aware placement details. See [Cache placement](#cache-placement). |
| `token_accounting` | string | Source of `output_len`: `token_ids`, `reported`, or `unavailable`. |
| `error` | string or null | Error summary. Engine errors include the phase, engine URL, and HTTP status. |
| `status` | integer or null | HTTP status sent to the client (`200` once output starts, or `null` if the client disconnected before output). |
| `error_type` | string or null | Error type returned to the client (`null` on completed requests). |
| `error_code` | string or null | Error code returned to the client. |
| `reason` | string or null | Outcome metric reason label (`unclassified` when an outcome requires a reason and none was set). |
| `terminal` | string | Final request outcome. See [Terminal outcomes](#terminal-outcomes). |

The router adds these fields when they apply:

| Field | Type | Condition |
| --- | --- | --- |
| `host_cached_tokens` | object | Host-RAM prefix tokens accessible per engine. Present when any engine reports a host-tier hit. |
| `refused`, `rejected`, or `expired` | `true` | `terminal` has the matching value. |
| `cancelled` | `true` | `terminal` is `cancelled`. |
| `preempted` | `true` | `terminal` is `preempted`. |
| `outcome` | string | `terminal` is `preempted`. Set to `preempted`. |
| `cancelled_phase` | string | `terminal` is `cancelled`. Request phase when the client disconnected. |
| `refused_cause` | string | Admission refused the request: `prompt`, `queue`, `aggregate_unpriced`, `decode`, or `priority_pressure`. |
| `readiness_reason` | string | The router rejected the request with HTTP 503 while not ready. Holds the HTTP 503 `reason`, which can differ from `/ready` (for example, `standby: the primary router is serving` or `engine identity validation pending` while `/ready` reports `shadowing`). |
| `standby_refusal` | `true` | A router configured to retry refusals on its peer rejected the request before counting it as offered. |

### Terminal outcomes

| `terminal` | Meaning |
| --- | --- |
| `completed` | The request finished generating output. |
| `preempted` | The router intentionally preempted a `P2` decode stream to free capacity for `P0` traffic. |
| `failed` | Execution failed after the router accepted the request. |
| `refused` | Admission refused the request with HTTP 429 or 400. |
| `rejected` | The router rejected the request because its in-flight limit was full, it was saturated, or it was not ready. |
| `expired` | The request exceeded its deadline. Client disconnects at or after the deadline count as `expired`. |
| `cancelled` | The client disconnected before completion. |
| `invalid` | The request body was malformed or oversized, or `model` did not match the served model. |

For HTTP status codes and client error payloads, see [Completion routes](../http-api/completions.md).

### Admission price

| Field | Type | Meaning |
| --- | --- | --- |
| `attempt` | integer | Attempt number that produced this price. |
| `own_prefill_s` | float or null | Predicted prefill time for this prompt alone on the cheapest engine, multiplied by `prefill_correction`. |
| `prefill_correction` | float | [Prefill correction](../../concepts/placement.md#prefill-correction) for that engine (`1.0` until the engine serves enough prefill calls alone). |
| `backlog_s` | float or null | Projected placement time minus `own_prefill_s`. |
| `elapsed_s` | float | Seconds since arrival when the router estimated TTFT. |
| `handoff_s` | float | KV handoff time added by the scheduler (`0.0` when the prefill engine serves the request alone). |
| `decode_wait_s` | float | Projected decode-leg wait behind lent prefill work on decode engines (`0.0` when `serving.prefill_on_decode` is `false` or the prefill engine serves the request alone). |
| `price_s` | float or null | `elapsed_s` plus `handoff_s` plus the larger of the placement price and `decode_wait_s` (`null` when no engine has a price). |
| `slot_wait_s` | float | Projected wait for a decode slot. Present when decode admission ran. |
| `slot_headroom_s` | float | Headroom added to `slot_wait_s` by decode admission (`0.0` when `slot_wait_s` is zero). Written alongside `slot_wait_s`. |

### Attempt failures

| Field | Type | Meaning |
| --- | --- | --- |
| `at` | float | Monotonic timestamp of the failure. |
| `attempt` | integer | Attempt number. |
| `phase` | string | Request phase when the attempt failed. |
| `reason` | string | Failure reason label. |
| `prefill_iid`, `decode_iid` | string or null | Prefill and decode engines assigned to the attempt. |
| `error_type` | string | Exception class name. |
| `error_message` | string | First 240 characters of the error, excluding raw engine error text. |
| `status` | integer or null | Engine HTTP status code. |
| `transient` | boolean | True when the failure is retryable. |
| `output_started` | boolean | True when the client had already received output tokens. |
| `queued_past_limit_s` | float | Seconds this attempt's queued decode leg waited past its first-token limit (`0.0` if none). |
| `retry_scheduled` | boolean | True when the router scheduled a retry. |
| `backoff_s` | float or null | Delay in seconds before the retry. |
| `retry_reason` | string | `allowed`, or why the router skipped a retry: `not_dispatched`, `output_started`, `attempt_limit`, `non_transient`, `original_deadline`, or `shared_budget`. |

For retry eligibility rules, see [Admission and retries](../../concepts/admission.md).

### Cache placement

| Field | Type | Meaning |
| --- | --- | --- |
| `placed_iid` | string | Engine chosen for prefill placement. |
| `placed_cached_tokens` | integer | Prompt tokens resident in GPU memory on `placed_iid`. |
| `placed_host_cached_tokens` | integer | Prompt tokens resident in host RAM accessible to `placed_iid`. Present when any engine reports a host-tier hit. |
| `evidence_sequence` | integer or null | Residency evidence sequence number used for placement. |
| `predicted_prefill_s` | float | Predicted prefill time with the resident prefix, multiplied by `prefill_correction`. |
| `cold_prefill_s` | float | Predicted prefill time without the resident prefix, multiplied by `prefill_correction`. |
| `prefill_correction` | float | [Prefill correction](../../concepts/placement.md#prefill-correction) for `placed_iid`. |
| `cold_choice_iid` | string | Engine the router would have chosen without residency evidence. |

For how placement scores resident prefixes, see [Prefix residency](../../concepts/prefix-residency.md).

## Event rows

Every event row contains `event`, `at`, and event-specific fields. `at` is wall-clock time on `engine_lifecycle` rows and a reading from the router's clock on all other event rows.

| `event` | Fields | When the router writes it |
| --- | --- | --- |
| `engine_lifecycle` | `action` plus fields from [Lifecycle actions](#lifecycle-actions) | A drain, restart, readmission, join, or leave changes state. |
| `engine_ejected` | `iid`, `cause` | The router ejects an engine from placement. |
| `engine_readmitted` | `iid`, `evidence` | The router returns an ejected engine to placement. |
| `engine_hold_started` | `iid`, `kind`, `duration_s` | An engine hold starts. `kind` is `timed`, or `inference` when held until inference verification (`duration_s` is `null`). |
| `engine_hold_ended` | `iid`, `kind`, `cause`, `held_s` | An engine hold ends. |
| `engine_probe` | `iid`, `kind`, `outcome`, plus `verify_inference` fields | A verification probe on a suspect engine finishes (`kind` is `verify_health` or `verify_inference`). |
| `below_floor` | `live_prefill`, `min_prefill`, `ejected`, `quarantined` | Live prefill engine count drops below `min_prefill`. |
| `below_floor_recovered` | `duration_s`, `live_prefill`, `min_prefill` | Live prefill engine count returns to at least `min_prefill`. |
| `decode_floor_restored` | `iid`, `live_decode`, `min_decode` | The router reassigns a prefill engine to decode to restore `min_decode`. |
| `controller_decision` | `prefill`, `decode`, `by`, `reason`, `result`, `applied`, plus decision details | The role controller evaluates a role split (`applied` is `true` when `result` is `applied`). |
| `monitoring_stage_failure` | `stage`, `class`, `consecutive` | A monitoring-pass stage raises an exception (`class` names the exception type). |
| `monitoring_degraded` | `stage`, `class`, `core_consecutive` | Consecutive failed monitoring passes reach the degradation threshold. |
| `monitoring_recovered` | | A monitoring pass succeeds while monitoring is degraded. |

`verify_health` probes set `outcome` to `passed`, `failed`, or `inconclusive`. `verify_inference` probes set `outcome` to `passed`, `failed`, `inconclusive`, `unavailable`, `producer_failed`, or `consumer_failed`, and include:

- `producer`, `recorded_producer`: Prefill engine used for the probe and the prefill engine recorded for the suspect, when probing the suspect as a decode engine.
- `consumer`: Decode engine used for the probe, when probing the suspect as a prefill engine.
- `reason`: `no_producer` or `no_consumer` when no live peer is available, or `switching` during a role change or KV transfer refresh.
- `prefill_class`, `decode_class`, `producer_class`, `consumer_class`: Failure class for each failed leg.

For ejections, holds, and probes, see [Engine health](../../concepts/engine-health.md). For role-controller events, see [Role control](../../concepts/role-control.md).

### Lifecycle actions

| `action` | Fields |
| --- | --- |
| `drain_started` | `iid`, `wave_id` |
| `wave_started` | `engines`, `wave_id` |
| `drain_blocked` | `iid`, `error`, `wave_id` |
| `process_recorded` | `iid`, `process_start`, `wave_id` |
| `drain_complete` | `iid`, `wave_id` |
| `drain_deadline_exceeded` | `iid`, `resident`, `wave_id` |
| `wave_ready_to_stop` | `engines`, `wave_id` |
| `restart_required` | `wave_id`, `reason` |
| `recovery_validation_started` | `iid`, `wave_id` |
| `validation_started` | `iid`, `wave_id` |
| `validation_failed` | `iid`, `error`, `wave_id` |
| `readmitted` | `iid`, `process_start`, `wave_id` |
| `wave_readmitted` | `engines`, `wave_id` |
| `process_excluded` | `iid`, `reason`, `previous_process_start`, `observed_process_start` |
| `profile_recovery_blocked` | `iid`, `error` |
| `join_started` | `iid`, `generation` |
| `join_refused` | `iid`, `generation`, `error` |
| `joined` | `iid`, `generation`, `process_start`, `role` |
| `leave_started` | `iid`, `generation` |
| `left` | `iid`, `generation`, `process_start` |
| `build_accepted` | `fingerprint`, `engines` |
| `build_promoted` | `fingerprint` |
| `build_withdrawn` | `fingerprint` |

`build_*` actions set `fingerprint` to the next build's contract fingerprint, and `build_accepted` lists the engines bound to that build in `engines`. See [Engine builds](../../concepts/engine-lifecycle.md#engine-builds).

The router retains the latest 200 lifecycle events in memory and exposes them in `events` on the lifecycle document. See [Router state files](router-state.md#lifecycle-document).
