---
description: Diagnose completion requests returning HTTP 429, 503, 504, 502, or 4xx, and requests missing the SLO.
type: troubleshooting
---

# Requests and latency

Start with the HTTP status and `error.type` of the response, and record its `x-request-id` header to find the request in the journal. For failures across the fleet, read the outcome counters and their reason labels.

| Status | `error.type` | Section |
| :---: | --- | --- |
| 429 | `server_overloaded_error` | By `error.message`: [a projected TTFT or decode check](#http-429-with-a-projected-ttft), [`router in-flight limit reached`](#http-429-with-router-in-flight-limit-reached) or [`router saturated`](#http-429-with-router-saturated) |
| 503 | `not_ready`, `standby` | [HTTP 503 with `Router is not ready`](#http-503-with-router-is-not-ready) |
| 503 | `backend_unavailable`, `no_schedulable_engines` | [HTTP 503 with `No engines are available` or `Engine capacity is unavailable`](#http-503-with-no-engines-are-available-or-engine-capacity-is-unavailable) |
| 503 | `admission`, `prefill`, `decode` | [HTTP 503 with `Router could not open an engine connection`](#http-503-with-router-could-not-open-an-engine-connection) |
| 504 | `request_expired`, `queue_expired`, `expired`, `handoff_expired`, `prefill`, `decode` | [HTTP 504](#http-504) |
| 502 | `admission`, `prefill`, `decode` | [HTTP 502](#http-502) |
| 400, 404 | `invalid_request_error` | [A projected TTFT](#http-429-with-a-projected-ttft) if `error.message` contains `TTFT`, or [HTTP 400, 404 or 413](#http-400-404-or-413) |
| 413 | `request_too_large` | [HTTP 400, 404 or 413](#http-400-404-or-413) |

For how the router admits, queues and retries a request, see [Admission and retries](../concepts/admission.md). For every status code and error type, see [Completion routes](../reference/http-api/completions.md#errors).

The router reports each outcome in three places:

- **The response**: The HTTP status, with `error.type` and `error.message` in the body. Every response carries the request ID in the `x-request-id` header, except the HTTP 500 of an unhandled error.
- **The metrics**: One counter for each outcome, with the reason as a label. See [Traffic metrics](../reference/telemetry/traffic-metrics.md).
- **The journal**: One row per request recording the reason, `admission_price`, and `attempt_failures`. See [Request journal](../reference/files/journal.md).

For the serving setting names in a NarwhalFleet and in a router fleet file, see [Serving](../reference/configuration/serving.md).

## HTTP 429 with a projected TTFT

Predictive admission rejects requests that exceed TTFT or decode limits with HTTP 429 (`server_overloaded_error`). Prompts too long to meet the TTFT budget on any engine return HTTP 400 (`invalid_request_error`). Both increment `narwhal_refused_total`. Match the `cause` label and error message below:

| `cause` | Message | Action |
| --- | --- | --- |
| `queue` | `cheapest placement prices TTFT at <seconds>s against the <seconds>s budget; retry as the priced queue drains` | Retry after the number of seconds in the `retry-after` header. |
| `prompt` | `this prompt's own prefill prices TTFT at <seconds>s against the <seconds>s budget; shorten the prompt or increase slo.ttft_s` | Shorten the prompt or increase `slo.ttft_s`. |
| `prompt` | `this prompt's own prefill prices TTFT at <seconds>s against the <seconds>s budget; retry when another engine is available` | Run `narwhal fleet status` and return unavailable engines to service. See [Engines](engines.md). |
| `prompt` | `this prompt's own prefill prices TTFT at <seconds>s against the <seconds>s budget; retry after the router measures the prompt` | Retry after one second. |
| `slot_wait`, `kv_capacity` or `tpot` | `every live decode engine is at its measured decode concurrency or TPOT budget; retry as decode work drains` | Retry after one second. |
| `aggregate_unpriced` | `every live engine is serving decode work; aggregate prefill pricing requires an engine with zero resident decode work; retry after decode work drains` | Retry after one second, and find why no prefill engine is live. |

When no prefill engine is live, the `queue` and `prompt` messages end with `Aggregate mode uses the prefill curve only on an engine with no resident decode`.

1. Split `narwhal_refused_total` by `cause` to identify the top refusal reason.
2. For persistent `queue`, `slot_wait`, `kv_capacity`, and `tpot` refusals, compare offered load against fleet capacity. The role controller shifts engines toward the loaded role (see [Role control](../concepts/role-control.md)). Add engines as in [Adding and removing engines](../operate/membership.md) when both roles are saturated.
3. For `aggregate_unpriced`, or messages containing the aggregate-mode sentence, run `narwhal fleet status` to find out-of-placement engines. See [Engines](engines.md).
4. Inspect `admission_price` in the refused request's journal row for its price breakdown.

## HTTP 429 with `router in-flight limit reached`

The response is HTTP 429 with the error type `server_overloaded_error` and the message `router in-flight limit reached`. `narwhal_rejected_total{reason="inflight_limit"}` rises, and the `NarwhalRejectedRising` alert fires when rejections pass 1% of offered requests over 5 minutes.

The router accepts at most its in-flight limit plus `serving.queue_capacity` completion requests at once. The in-flight limit is `--max-concurrent` of `narwhal-serve`, and `serving.max_connections` by default. `narwhal_http_retained` reports the requests held, and `narwhal_http_retained_limit` reports the limit.

1. Compare `narwhal_http_retained_high_water` with `narwhal_http_retained_limit` to confirm that the requests reached the limit.
2. Compare `narwhal_served_total` with `narwhal_offered_total`. When the engines complete requests more slowly than clients offer them, the fleet needs more engines or less load.
3. When the engines have spare capacity, raise the in-flight limit or `serving.queue_capacity`. `serving.queue_capacity` needs a positive `serving.queue_timeout_s`.

## HTTP 429 with `router saturated`

The response is HTTP 429 with the error type `server_overloaded_error`, and `narwhal_rejected_total{reason="saturated"}` rises. The message has this form:

```text
router saturated: loop lag <seconds>s, request sizing <seconds>s
```

The router rejects new requests while its event loop lag, or the median request sizing delay of the last 2 seconds, is at least one quarter of `slo.ttft_s`.

1. Read the two values in the message to see which delay reached the threshold.
2. Check the router's CPU share on its host. CPU contention from another process increases loop lag.
3. If clients send media, check whether `narwhal_media_length_estimates_total` is rising or journal rows record `input_len_source: "estimate"` while `engine.tokenize` is enabled. Either signal means engines are missing `engine.tokenize_timeout_s` while decoding large images, which inflates sizing delay.
4. On engine-counted journal rows, compare `input_estimate` against `input_len`. If the estimate consistently misses the counted length, set `serving.media_min_pixels` and `serving.media_max_pixels` from the model's `preprocessor_config.json`. See [Media prompt sizing](../concepts/architecture.md#media-prompt-sizing).
5. Lower the request rate at the router.

## HTTP 503 with `Router is not ready`

The response is HTTP 503 with the message `Router is not ready`, the error type `not_ready` or `standby`, and a `reason` field. `narwhal_rejected_total{reason="not_ready"}` rises.

- **`standby`**: The router doesn't hold the lease. The reason `standby: the primary router is serving` means the client hit the standby of a pair. Route traffic through the load balancer or to the lease holder shown by `narwhal fleet status`. `narwhal_standby_refusals_total` counts requests refused by a standby while its primary served.
- **`not_ready`**: The router holds the lease and cannot serve. The `reason` field has the `/ready` reason.

For each reason, see [Routers and failover](routers.md).

## HTTP 503 with `No engines are available` or `Engine capacity is unavailable`

The router returns one of three error types when it finds no engine for a request:

| Error type | Message | Cause |
| --- | --- | --- |
| `backend_unavailable` | `No engines are available` | Zero engines are eligible for placement when the request arrives. `/ready` reports `no available engines`. |
| `no_schedulable_engines` | `Engine capacity is unavailable` | No engine is schedulable for the prefill or the decode role on the first attempt. |
| `backend_unavailable` | `Engine capacity is unavailable` | Every engine of a role failed an attempt of this request. |

The last two count in `narwhal_failed_total{reason="no_engine"}`.

1. Run `narwhal fleet status` and read the state of each engine.
2. For each engine that is ejected, quarantined or drained, follow [Engines](engines.md).
3. When an alert mentions a role, such as `NarwhalPoolStarved`, read the controller decisions in [`/narwhal/state`](../reference/http-api/state.md).

## HTTP 503 with `Router could not open an engine connection`

The router ran out of file descriptors or memory while opening an engine connection, setting `error.type` to the failed phase and incrementing `narwhal_failed_total{reason="local_resource"}`. Affected engines stay in placement, and the router logs a rate-limited warning at most once every 10 seconds. If zero descriptors remain, new client connections close without a response, so some clients see a dropped connection instead of HTTP 503.

1. Find the `open file limit` line in the router log. At startup, the router raises its soft open-file limit as close to the hard limit as the system allows.
2. Compare the open descriptor count in `/proc/<pid>/fd` for the router process against that limit. Each active or queued request holds a client socket, and each engine leg holds another. The router also keeps each idle client socket open for up to 620 s after its last response.
3. Raise the hard open-file limit for the router process, or lower `narwhal-serve --max-concurrent` and `serving.queue_capacity`.
4. If idle client connections hold most of the descriptors, lower the number of connections that each client keeps open.

## HTTP 504

The router ends a request with HTTP 504 when a time limit passes before the first output. `narwhal_expired_total` counts these requests by `reason`, and the `NarwhalExpiredRising` alert fires when they pass 1% of offered requests over 5 minutes.

| `reason` | Error type | Message | Limit |
| --- | --- | --- | --- |
| `deadline` | `request_expired` | `original request deadline expired` | `serving.request_timeout_s` from the arrival of the request |
| `queue_timeout` | `queue_expired` | `queue deadline expired` | `serving.queue_timeout_s` in the admission queue |
| `queue_timeout` | `expired` | `Request deadline expired` | The wait limit of a prefill or decode queue |
| `handoff` | `handoff_expired` | `KV handoff expired before decode dispatch` | The KV handoff bound of a prefilled request |

A request whose engine returned HTTP 504 or timed out also returns HTTP 504, with `error.type` set to the failing phase (`prefill` or `decode`), message `Upstream request failed`, and counter `narwhal_failed_total{reason="engine_timeout"}`. Requests timing out while waiting for a free engine connection return the same response under reason `local_pool`.

1. Split `narwhal_expired_total` by `reason`.
2. For `queue_timeout` and `deadline`, compare queue depth and stage wait times in Grafana (see [Reading the dashboard](../observe/dashboard.md)). A persistently full queue means load exceeds engine throughput.
3. For `handoff`, decode engines had no free seat before the request's KV cache expired. Check the decode pool as in [HTTP 429 with a projected TTFT](#http-429-with-a-projected-ttft). For the bound, see [KV handoff](../concepts/kv-handoff.md).
4. For `engine_timeout`, read `attempt_failures` in the journal row for the engine and the phase, then follow [Engines](engines.md).
5. For `local_pool`, compare the requests in flight with the connections to the engine. The router opens `serving.max_connections` data connections to each engine.

## HTTP 502

The response is HTTP 502 with the error type `admission`, `prefill` or `decode`, the phase that failed. `narwhal_failed_total` counts the request by `reason`, and the `NarwhalErrorBurst` alert fires above 0.5 failed requests per second over 5 minutes.

| `reason` | Message | Cause |
| --- | --- | --- |
| `engine_unreachable` | `Upstream request failed` | The router could not connect to the engine. A connection attempt that timed out returns HTTP 504. |
| `engine_connection` | `Upstream request failed` | The connection to the engine broke. |
| `engine_overloaded` | `Upstream request failed` | The engine returned HTTP 429. An engine response of HTTP 408 has the same reason and returns HTTP 504. |
| `engine_rejected` | `Upstream request failed` | The engine returned another 4xx status. |
| `engine_error` | `Upstream request failed` | The engine returned a 5xx status. |
| `invalid_response` | `Invalid non-streaming upstream response` | The router couldn't assemble the engine's reply. |
| `response_limit` | `Response exceeds the configured limit` | The reply exceeded `serving.max_response_bytes`. |

1. Split `narwhal_failed_total` by `reason`, and `narwhal_attempt_failures_total` by `phase` and `reason`.
2. Find the journal row by the `x-request-id` of a failed response. Each `attempt_failures` entry records `prefill_iid`, `decode_iid`, `status`, and `error_message` for one attempt.
3. For a reason pointing at the engine, follow [Engines](engines.md) for the listed engines.
4. For `engine_rejected`, send the same body directly to the engine to read its error. It is rejecting a forwarded field or length.
5. For `response_limit`, raise `serving.max_response_bytes` or lower the request's output limit.

## Failed attempts are not retried

A request fails without retry when the last entry in `attempt_failures` sets `retry_reason` to anything other than `allowed`. `narwhal_retry_denied_total` counts retries denied by the shared budget, and `NarwhalRetryDeniedRising` fires above 1% of offered requests over 5 minutes. The router retries transient failures while attempts remain, no output has started, backoff fits before the deadline, and the shared retry budget has credits.

1. Read `retry_reason` in each entry of `attempt_failures` in the journal row:

    | `retry_reason` | Meaning |
    | --- | --- |
    | `allowed` | The router scheduled a retry. |
    | `not_dispatched` | The attempt failed before the router sent it to an engine. |
    | `output_started` | The client already received output. |
    | `attempt_limit` | The request used `serving.max_attempts` attempts. |
    | `non_transient` | Another attempt cannot succeed, as with an engine 4xx response. |
    | `original_deadline` | The backoff would pass the deadline of the request. |
    | `shared_budget` | The retry budget held no credit. |

2. For `shared_budget`, check `narwhal_retry_credits`. The budget holds `serving.retry_budget` credits, replenishing `serving.retry_replenish` per request when output starts (or on non-streaming completion). An empty pool reflects its initial size, retryable failures, or too few requests replenishing it.
3. Split `narwhal_attempt_failures_total` by `reason` to find what spends the budget, then fix it using [HTTP 502](#http-502).

## HTTP 400, 404 or 413

The router rejects a request body before placement and increments `narwhal_invalid_requests_total`. Fix the request per the error message:

| Status | Error type | Message |
| :---: | --- | --- |
| 404 | `invalid_request_error` | `model '<name>' is not served here; this router serves '<name>'` |
| 400 | `invalid_request_error` | `<field> > 1 cannot be served across a split: the prefill leg runs with max_tokens=1 and the two legs would disagree on sampling width`, for `n` and `best_of` |
| 400 | `invalid_request_error` | `<type> input in messages is not supported by <backend>`. Narwhal is not tested with this media type on the backend. See [Media types](../reference/backends.md#media-types) |
| 400 | `invalid_request_error` | `content part type '<type>' in messages is not supported by <backend>`. Send text in `text` parts and media in the part types that [Media types](../reference/backends.md#media-types) lists |
| 400 | `invalid_request_error` | `uuid in messages is not supported: engines would reuse cached media`. Remove `uuid` from the content parts, and send the media itself |
| 400 | `invalid_request_error` | `image_url in messages is an image of <width> by <height> pixels, more than the 178,956,970 that engines decode`. Scale the image down before you send it |
| 400 | `invalid_request_error` | `mm_processor_kwargs is not supported: engines process media with their own settings`. Remove the field |
| 400 | `invalid_request_error` | `<field> in messages must be a data: URL`. To allow other URLs, see [Media URLs](../concepts/security.md#media-urls) |
| 400 | `invalid_request_error` | `video_url in messages must be a web URL from a host in serving.media_domains`. Send video from a listed host, not in a `data:` URL |
| 400 | `invalid_request_error` | `<field> in messages must be WAV, FLAC, Ogg or MP3 audio in base64`, for `input_audio` and `audio_url` `data:` URLs. Convert the audio to one of these formats |
| 400 | `invalid_request_error` | `input_audio.format in messages must contain only ASCII letters and digits` |
| 400 | `invalid_request_error` | `media_io_kwargs is not supported: engines read media with their own settings`. Remove the field |
| 413 | `request_too_large` | `request body exceeds max_request_bytes` |

If clients legitimately send larger bodies, raise `serving.max_request_bytes`.

## Requests complete outside the SLO

`narwhal_slo_met_total` rises more slowly than `narwhal_served_total`, or the `NarwhalUnservedRising` alert fires. A completed request meets the SLO when its TTFT is at most `slo.ttft_s` and its TPOT is at most `slo.tpot_s`. `narwhal_unserved_total` counts the placements for which no engine met the SLO.

1. Read `narwhal_slo_seconds` for the router's active targets.
2. Read `ttft_s`, `tpot_s`, and `admission_price` in slow requests' journal rows. TTFT far above `price_s` means the profile underestimates the engine, so reprofile as in [Profiling engines](../measure/profiling.md).
3. Check the admission mode in `narwhal_admission_info`. In `open` mode, the router skips predictive refusals, so overload raises latency for every request.
4. Read the role controller decisions and the split of engines in [`/narwhal/state`](../reference/http-api/state.md). For the settings that limit a role change, see [SLO and role control](../reference/configuration/role-control.md).
5. Check for engines on probation or out of placement, which leave fewer engines for the same load. See [Engines](engines.md).
