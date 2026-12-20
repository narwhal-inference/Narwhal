---
description: Location and row schemas for the router's request journal, including metadata, request, and event rows.
type: reference
---

# Request journal

The router appends one JSON object per line to its request journal. Each line is one of three row types, identified by one field:

| Row | Identifying field | Written |
| --- | --- | --- |
| [Metadata](#metadata-row) | `meta` | Once, each time the router opens the journal. |
| [Request](#request-row) | `terminal` | When a client request ends, whatever its outcome. |
| [Event](#event-rows) | `event` | For each fleet event, such as an ejection, a drain or a controller decision. |

For the schema versions that this build writes and reads, see [Command results and contract versions](command-results.md).

## Find a request by its ID

Every completion response includes the router-assigned request ID in `x-request-id`, except HTTP 500 unhandled errors (logged with `"reason": "internal"`). The journal stores it as `rid`. Search the responding router's journal:

```bash
grep -hF '"rid": "<request ID>"' journal.jsonl*
```

The row of a completed request has `"terminal": "completed"` and `"status": 200`. `prefill_iid` and `decode_iid` identify the engines that served it, and `ttft_s`, `tpot_s` and `duration_s` give its times. To search by an ID that the client chose, send it as `x-request-id` on the request and search for `"client_rid": "<client ID>"`.

## Path

`narwhal-serve --journal PATH` sets the file. Without the option, the router writes `journal.jsonl` beside the profiles file at `profiles.path` in the [router fleet file](../configuration/router-fleet-file.md).

| Target | Journal file |
| --- | --- |
| SSH hosts | `journal.jsonl` in the attempt directory of the `router-start` stage, under `~/Narwhal-deploy/<run_id>/` on each router host. The `journal` field of that stage's `router.json` records the path relative to `~/Narwhal-deploy/<run_id>/`. |
| Kubernetes | `/narwhal-router/journal.jsonl` and the rotated `/narwhal-router/journal.jsonl.1` in each router pod, on the `router-state` volume. |
| Local | `journal.jsonl` in the `run-<id>` directory of the [run directory](run-directory.md). |

The router creates the parent directory and opens the file for appending. It queues each row when its event occurs, and a background writer appends queued rows in order. Graceful shutdown drains the queue before closing the file. Abrupt termination can lose queued rows, and a file write error can prevent a row from reaching disk.

Once `journal.jsonl` grows to half of `serving.max_journal_bytes`, the router rotates it to `journal.jsonl.1` and opens a fresh `journal.jsonl`. Older rows stay in `journal.jsonl.1`. The default combined cap across both files is 256 MiB.

## Metadata row

The router writes one metadata row each time it opens the journal. The row has one key, `meta`.

| Field | Type | Meaning |
| --- | --- | --- |
| `meta.schema` | string | `narwhal.journal`. |
| `meta.schema_version` | integer | Version of the journal schema. This build writes `1`. |
| `meta.package` | string | `narwhal-inference`. |
| `meta.version` | string | Installed Narwhal version, or `unknown` without distribution metadata. |
| `meta.git` | string or null | Output of `git describe --always --dirty` when the package runs from a Narwhal checkout. |
| `meta.source` | string | `sha256:` digest of the package's Python source files. |

## Fields of every other row

| Field | Type | Meaning |
| --- | --- | --- |
| `schema` | string | `narwhal.journal`. |
| `schema_version` | integer | Version of the journal schema. |
| `run` | string | ID of this start of the router: the start time in whole seconds, a hyphen and eight hexadecimal digits. `/narwhal/state` reports the same value in `journal_run`. |

A row with a `terminal` field is a request row. A row with an `event` field is an event row.

## Request row

The router writes one request row when a client request ends, whatever its outcome. Times ending in `_s` are seconds. `arrived` and the `at` of an attempt failure are readings of the router's monotonic clock, so they compare only with other rows of the same `run`.

| Field | Type | Meaning |
| --- | --- | --- |
| `rid` | string | Router-assigned request ID (UUID). |
| `client_rid` | string or null | Request `x-request-id` header value. |
| `arrived` | float | Arrival time. |
| `input_len` | integer | Prompt length in tokens from `input_len_source`. `0` if the request ended before prompt sizing. |
| `input_sized` | boolean | True when the router sized the prompt. |
| `input_len_source` | string | Source of `input_len`: `prompt` (token IDs), `engine` (engine tokenize route), or `estimate` (router estimate). |
| `input_estimate` | integer or null | Estimated prompt tokens on arrival, from text length and image sizes. Null if the request ended before estimation. |
| `wanted_len` | integer | Requested output length in tokens. |
| `output_len` | integer or null | Output token count, counted from streamed token IDs when available or taken from the engine's reported count. |
| `ttft_s` | float or null | Seconds from arrival to prefill completion. Compared against `slo.ttft_s`. |
| `tpot_s` | float or null | Seconds from prefill completion to the last token, divided by `output_len - 1`. Null for fewer than two output tokens. |
| `first_byte_s` | float or null | Seconds from arrival to the first output token. |
| `decode_tpot_s` | float or null | Seconds from first to last output token, divided by `output_len - 1`. Null for fewer than two output tokens. |
| `queue_wait_s` | float | Total seconds waited across all queues. |
| `queue_waits` | object | Seconds waited in `admission`, `prefill`, and `decode` queues. Null for stages with no wait. |
| `queued_past_limit_s` | float | Total seconds queued decode legs waited past their [first-token limit](../../concepts/kv-handoff.md#first-token-limit) on a busy engine, across all attempts. `0.0` if none waited. |
| `admission_price` | object or null | Latest TTFT price computed by admission. See [Admission price](#admission-price). |
| `duration_s` | float | Seconds from arrival to request completion. |
| `attempts` | integer | Dispatch attempts. |
| `decode_attempts` | integer | Decode attempts. |
| `attempt_failures` | list | One object per failed attempt. See [Attempt failures](#attempt-failures). |
| `decode_tokens_observed` | integer or null | Decode tokens observed by the router. Null if the engine omits token IDs or output length is unknown. |
| `upstream_seconds` | object | Seconds spent in engine calls, keyed by `prefill` and `decode`. |
| `prefill_iid` | string or null | Engine that ran prefill on the last attempt. |
| `prefill_role` | string or null | That engine's role during prefill. |
| `decode_iid` | string or null | Engine that ran decode on the last attempt. |
| `crossed` | boolean | True when decode ran on a different engine than prefill. |
| `single_leg` | boolean | True when the router serves the request on the prefill engine alone because the output limit is below the decode minimum. Once dispatched, both `prefill_iid` and `decode_iid` hold that engine's ID. See [Sequential connectors](../../concepts/kv-handoff.md#sequential-connectors). |
| `cached_tokens` | object | Resident prefix token counts per engine, keyed by engine ID. |
| `cache_placement` | object or null | Cache-aware placement details. See [Cache placement](#cache-placement). |
| `token_accounting` | string | Source of `output_len`: `token_ids`, `reported`, or `unavailable`. |
| `error` | string or null | Error details. Engine errors include the phase, engine URL, and HTTP status. |
| `status` | integer or null | HTTP status. `200` once output started. Null if cancelled before output. |
| `error_type` | string or null | Error type sent to the client. Null on completed requests. |
| `error_code` | string or null | Error code sent to the client. |
| `reason` | string or null | Reason label used in outcome metrics. `unclassified` when an outcome expects a reason and omits it. |
| `terminal` | string | Outcome. See [Terminal outcomes](#terminal-outcomes). |

A request row also has these fields when they apply:

| Field | Type | Written when |
| --- | --- | --- |
| `refused`, `rejected` or `expired` | `true` | `terminal` has that value. |
| `cancelled` | `true` | `terminal` is `cancelled`. |
| `cancelled_phase` | string | `terminal` is `cancelled`. Phase of the request when the client left. |
| `refused_cause` | string | An admission check refused the request: `prompt`, `queue`, `aggregate_unpriced` or `decode`. |
| `readiness_reason` | string | The router was not ready. The value is the `reason` of the HTTP 503 response, which can differ from the `/ready` reason. For example, where `/ready` reports `shadowing`, the value is `standby: the primary router is serving` or `engine identity validation pending`. |
| `standby_refusal` | `true` | A router that retries refusals on its peer rejected the request before counting it as offered. |

### Terminal outcomes

| `terminal` | Meaning |
| --- | --- |
| `completed` | The request produced its output. |
| `failed` | The request failed after the router accepted it. |
| `refused` | An admission check refused the request with HTTP 429 or 400. |
| `rejected` | The router rejected the request because its in-flight limit was full, it was saturated, or it was not ready. |
| `expired` | The request passed its deadline. A cancellation at or after the deadline is recorded as `expired`. |
| `cancelled` | The client disconnected. |
| `invalid` | The request body was invalid or too large, or `model` was not the served model. |

For the status codes and error types of each outcome, see [Completion routes](../http-api/completions.md).

### Admission price

| Field | Type | Meaning |
| --- | --- | --- |
| `attempt` | integer | Attempt owning the price. |
| `own_prefill_s` | float or null | Predicted prefill time for this prompt alone on the cheapest engine, multiplied by `prefill_correction`. |
| `prefill_correction` | float | [Prefill correction](../../concepts/placement.md#prefill-correction) of that engine. `1.0` until the engine serves enough prefill calls alone. |
| `backlog_s` | float or null | Projected placement time minus `own_prefill_s`. |
| `elapsed_s` | float | Time since arrival when the router estimated the request's TTFT. |
| `handoff_s` | float | KV handoff time added by the scheduler. `0.0` when the prefill engine serves the request alone. |
| `decode_wait_s` | float | Projected decode-leg wait behind lent prefill on decode engines. `0.0` when `serving.prefill_on_decode` is `false` or the prefill engine serves the request alone. |
| `price_s` | float or null | `elapsed_s`, plus the larger of the placement price and `decode_wait_s`, plus `handoff_s`. Null when no engine has a price. |
| `slot_wait_s` | float | Projected wait for a decode slot. Written when the decode admission check ran. |
| `slot_headroom_s` | float | Headroom that the decode check added to `slot_wait_s`. `0.0` when `slot_wait_s` is zero. Written with `slot_wait_s`. |

### Attempt failures

| Field | Type | Meaning |
| --- | --- | --- |
| `at` | float | Time of the failure. |
| `attempt` | integer | Attempt number. |
| `phase` | string | Phase of the request when it failed. |
| `reason` | string | Failure reason label. |
| `prefill_iid`, `decode_iid` | string or null | Engines of the attempt. |
| `error_type` | string | Class name of the exception. |
| `error_message` | string | First 240 characters of the error, excluding raw engine error messages. |
| `status` | integer or null | HTTP status of the engine error. |
| `transient` | boolean | True when the error is retryable. |
| `output_started` | boolean | True when the client had already received output. |
| `queued_past_limit_s` | float | Seconds this attempt's queued decode leg waited past its first-token limit. `0.0` if it did not wait. |
| `retry_scheduled` | boolean | True when the router scheduled a retry. |
| `backoff_s` | float or null | Delay before the retry. |
| `retry_reason` | string | `allowed`, or why Narwhal did not retry: `not_dispatched`, `output_started`, `attempt_limit`, `non_transient`, `original_deadline`, or `shared_budget`. |

For the retry rules, see [Admission and retries](../../concepts/admission.md).

### Cache placement

| Field | Type | Meaning |
| --- | --- | --- |
| `placed_iid` | string | Engine selected for placement. |
| `placed_cached_tokens` | integer | Prompt tokens resident on that engine. |
| `evidence_sequence` | integer or null | Sequence number of the residency evidence used. |
| `predicted_prefill_s` | float | Predicted prefill time with the resident prefix, multiplied by `prefill_correction`. |
| `cold_prefill_s` | float | Predicted prefill time without the resident prefix, multiplied by `prefill_correction`. |
| `prefill_correction` | float | [Prefill correction](../../concepts/placement.md#prefill-correction) for the placed engine. |
| `cold_choice_iid` | string | Engine the router would have chosen without residency evidence. |

For how placement uses resident prefixes, see [Prefix residency](../../concepts/prefix-residency.md).

## Event rows

Each event row has `event`, the time `at` and the fields of its event. `at` is wall-clock time for `engine_lifecycle` events and a reading of the router's clock for the others.

| `event` | Fields | Written when |
| --- | --- | --- |
| `engine_lifecycle` | `action` and the fields in [Lifecycle actions](#lifecycle-actions) | A drain, restart, readmission, join or leave changes state. |
| `engine_ejected` | `iid`, `cause` | The router removes an engine from placement. |
| `engine_readmitted` | `iid`, `evidence` | An ejected engine returns to placement. |
| `engine_hold_started` | `iid`, `kind`, `duration_s` | A hold starts. `kind` is `timed`, or `inference` for a hold that lasts until inference verification. `duration_s` is null for an `inference` hold. |
| `engine_hold_ended` | `iid`, `kind`, `cause`, `held_s` | A hold ends. |
| `engine_probe` | `iid`, `kind`, `outcome` and the `verify_inference` fields | A verification probe of a suspect engine ends. `kind` is `verify_health` or `verify_inference`. |
| `below_floor` | `live_prefill`, `min_prefill`, `ejected`, `quarantined` | Live prefill engines fall below `min_prefill`. |
| `below_floor_recovered` | `duration_s`, `live_prefill`, `min_prefill` | Live prefill engines reach `min_prefill` again. |
| `decode_floor_restored` | `iid`, `live_decode`, `min_decode` | The router moves a prefill engine to decode to restore `min_decode`. |
| `controller_decision` | `prefill`, `decode`, `by`, `reason`, `result`, `applied` and the details of the decision | The role controller records a decision. `applied` is true when `result` is `applied`. |
| `monitoring_stage_failure` | `stage`, `class`, `consecutive` | A stage of the monitoring pass raises. `class` is the exception class. |
| `monitoring_degraded` | `stage`, `class`, `core_consecutive` | Consecutive failed monitoring passes reach the failure limit. |
| `monitoring_recovered` | | A monitoring pass succeeds after monitoring was degraded. |

A `verify_health` probe has the `outcome` `passed`, `failed` or `inconclusive`. A `verify_inference` probe has `passed`, `failed`, `inconclusive`, `unavailable`, `producer_failed` or `consumer_failed`, and adds these fields:

- `producer`, `recorded_producer`: The prefill engine of the probe and the one recorded for the suspect, when the suspect is probed as a decode engine.
- `consumer`: The decode engine of the probe, when the suspect is probed as a prefill engine.
- `reason`: `no_producer` or `no_consumer` when no live peer was available, or `switching` during a role change or KV transfer refresh.
- `prefill_class`, `decode_class`, `producer_class`, `consumer_class`: The failure class of each failed leg.

For ejections, holds and probes, see [Engine health](../../concepts/engine-health.md). For controller decisions, see [Role control](../../concepts/role-control.md).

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

In the `build_*` actions, `fingerprint` is the contract fingerprint of the next build, and `engines` is the list of engines bound to it. See [Engine builds](../../concepts/engine-lifecycle.md#engine-builds).

The router keeps the last 200 lifecycle events in memory and serves them in the `events` field of the lifecycle document. See [Router state files](router-state.md#lifecycle-document).
