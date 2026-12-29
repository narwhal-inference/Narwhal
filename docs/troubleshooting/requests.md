---
description: Diagnose completion requests returning HTTP 429, 503, 504, 502, or 4xx, and requests missing the SLO.
type: troubleshooting
---

# Requests and latency

Match a failing completion request by its HTTP status and `error.type` in the response body. Every response except an unhandled HTTP 500 carries `x-request-id`, which keys the request's row (including outcome reason, `admission_price`, and `attempt_failures`) in the [request journal](../reference/files/journal.md). Across the fleet, inspect outcome counters and reason labels in [Traffic metrics](../reference/telemetry/traffic-metrics.md).

| Status | `error.type` | Section |
| :---: | --- | --- |
| 429 | `server_overloaded_error` | By `error.message`: [a projected TTFT or decode check](#http-429-with-a-projected-ttft), [`router in-flight limit reached`](#http-429-with-router-in-flight-limit-reached), or [`router saturated`](#http-429-with-router-saturated) |
| 503 | `not_ready`, `standby` | [HTTP 503 with `Router is not ready`](#http-503-with-router-is-not-ready) |
| 503 | `backend_unavailable`, `no_schedulable_engines` | [HTTP 503 with `No engines are available` or `Engine capacity is unavailable`](#http-503-with-no-engines-are-available-or-engine-capacity-is-unavailable) |
| 503 | `admission`, `prefill`, `decode` | [HTTP 503 with `Router could not open an engine connection`](#http-503-with-router-could-not-open-an-engine-connection) |
| 504 | `request_expired`, `queue_expired`, `expired`, `handoff_expired`, `prefill`, `decode` | [HTTP 504](#http-504) |
| 502 | `admission`, `prefill`, `decode` | [HTTP 502](#http-502) |
| 400, 404 | `invalid_request_error` | [A projected TTFT](#http-429-with-a-projected-ttft) when `error.message` mentions `TTFT`, or [HTTP 400, 404, or 413](#http-400-404-or-413) |
| 413 | `request_too_large` | [HTTP 400, 404, or 413](#http-400-404-or-413) |

For admission, queueing, and retry rules, see [Admission and retries](../concepts/admission.md). For every status code and error schema, see [Completion routes](../reference/http-api/completions.md#errors). For serving field names in a NarwhalFleet or router fleet file, see [Serving](../reference/configuration/serving.md).

## HTTP 429 with a projected TTFT

Predictive admission rejects requests that exceed TTFT or decode budgets with HTTP 429 (`server_overloaded_error`). Prompts too long to meet the TTFT budget on any engine return HTTP 400 (`invalid_request_error`). Both increment `narwhal_refused_total`:

| `cause` | Message | Action |
| --- | --- | --- |
| `queue` | `cheapest placement prices TTFT at <seconds>s against the <seconds>s budget; retry as the priced queue drains` | Retry after the delay in the `retry-after` header. |
| `prompt` | `this prompt's own prefill prices TTFT at <seconds>s against the <seconds>s budget; shorten the prompt or increase slo.ttft_s` | Shorten the prompt or raise `slo.ttft_s`. |
| `prompt` | `this prompt's own prefill prices TTFT at <seconds>s against the <seconds>s budget; retry when another engine is available` | Run `narwhal fleet status` and return unavailable engines to service. See [Engines](engines.md). |
| `prompt` | `this prompt's own prefill prices TTFT at <seconds>s against the <seconds>s budget; retry after the router measures the prompt` | Retry after 1 second. |
| `slot_wait`, `kv_capacity`, or `tpot` | `every live decode engine is at its measured decode concurrency or TPOT budget; retry as decode work drains` | Retry after 1 second. |
| `aggregate_unpriced` | `every live engine is serving decode work; aggregate prefill pricing requires an engine with zero resident decode work; retry after decode work drains` | Retry after 1 second, and check why zero prefill engines are live. |

When zero prefill engines are live, `queue` and `prompt` messages end with `Aggregate mode uses the prefill curve only on an engine with no resident decode`.

1. Group `narwhal_refused_total` by `cause` to identify the dominant refusal reason.
2. For sustained `queue`, `slot_wait`, `kv_capacity`, or `tpot` refusals, compare offered load against fleet capacity. The role controller shifts engines toward the loaded role automatically (see [Role control](../concepts/role-control.md)). When both roles saturate, add engines as described in [Adding and removing engines](../operate/membership.md).
3. For `aggregate_unpriced` or messages carrying the aggregate-mode notice, run `narwhal fleet status` to find out-of-placement engines. See [Engines](engines.md).
4. Read `admission_price` in the request's journal row for its latency price breakdown.

## HTTP 429 with `router in-flight limit reached`

The router returns HTTP 429 (`server_overloaded_error`) with `router in-flight limit reached` and increments `narwhal_rejected_total{reason="inflight_limit"}`. `NarwhalRejectedRising` fires when rejections pass 1% of offered requests over 5 minutes.

The router holds at most its in-flight limit (`--max-concurrent` on `narwhal-serve`, defaulting to `serving.max_connections`) plus `serving.queue_capacity` completion requests at once. `narwhal_http_retained` reports current retained requests, and `narwhal_http_retained_limit` reports the cap.

1. Compare `narwhal_http_retained_high_water` against `narwhal_http_retained_limit` to check whether traffic hit the cap.
2. Compare `narwhal_served_total` against `narwhal_offered_total`. When engines complete requests slower than clients send them, add engines or reduce client request rate.
3. When engines have spare capacity, raise `--max-concurrent` (or `serving.max_connections`) or `serving.queue_capacity`. `serving.queue_capacity` requires a positive `serving.queue_timeout_s`.

## HTTP 429 with `router saturated`

The router returns HTTP 429 (`server_overloaded_error`), increments `narwhal_rejected_total{reason="saturated"}`, and reports:

```text
router saturated: loop lag <seconds>s, request sizing <seconds>s
```

The router rejects new requests while event loop lag or the 2-second median request-sizing delay reaches at least one quarter of `slo.ttft_s`.

1. Compare the two delays in the message to see which crossed the threshold.
2. Check CPU contention on the router host, which raises event loop lag.
3. If requests carry media, check whether `narwhal_media_length_estimates_total` rises or journal rows show `input_len_source: "estimate"` with `engine.tokenize` set to true. Either signal indicates engines miss `engine.tokenize_timeout_s` while decoding large images, which inflates request sizing time.
4. On engine-counted journal rows, compare `input_estimate` against `input_len`. If estimates consistently miss counted token lengths, set `serving.media_min_pixels` and `serving.media_max_pixels` from the model's `preprocessor_config.json`. See [Media prompt sizing](../concepts/architecture.md#media-prompt-sizing).
5. Lower the request rate reaching this router.

## HTTP 503 with `Router is not ready`

The router returns HTTP 503 with `Router is not ready`, `error.type` set to `standby` or `not_ready`, and a `reason` field, incrementing `narwhal_rejected_total{reason="not_ready"}`.

| `error.type` | Cause and action |
| --- | --- |
| `standby` | The router does not hold the lease (`reason` is `standby: the primary router is serving` when a client hits a standby while the primary serves, counted in `narwhal_standby_refusals_total`). Route client traffic through the load balancer or to the lease holder shown by `narwhal fleet status`. |
| `not_ready` | The router holds the lease and cannot serve. Match the `/ready` `reason` field in [Routers and failover](routers.md#ready-returns-http-503). |

## HTTP 503 with `No engines are available` or `Engine capacity is unavailable`

| Error type | Message | Cause |
| --- | --- | --- |
| `backend_unavailable` | `No engines are available` | Zero engines are eligible for placement when the request arrives (`/ready` reports `no available engines`). |
| `no_schedulable_engines` | `Engine capacity is unavailable` | Zero prefill engines or decode engines are schedulable on the first attempt. |
| `backend_unavailable` | `Engine capacity is unavailable` | Every engine in a required role failed an attempt for this request. |

`narwhal_failed_total{reason="no_engine"}` counts both `Engine capacity is unavailable` outcomes.

1. Run `narwhal fleet status` to read each engine's placement state.
2. Recover any ejected, quarantined, or drained engines using [Engines](engines.md).
3. If an alert such as `NarwhalPoolStarved` names a starved role, inspect role controller decisions in [`/narwhal/state`](../reference/http-api/state.md).

## HTTP 503 with `Router could not open an engine connection`

The router exhausted file descriptors or memory while opening an engine socket. The response sets `error.type` to the failing phase and increments `narwhal_failed_total{reason="local_resource"}`. Affected engines stay in placement, and the router logs a rate-limited warning at most once every 10 seconds. When zero file descriptors remain, new client sockets close without an HTTP response instead of returning HTTP 503.

1. Check the `open file limit` line in the router startup log. At startup, the router raises its soft file-descriptor limit to match the hard limit.
2. Compare the open descriptor count in `/proc/<pid>/fd` against that limit. Each active or queued request holds one client socket, and each engine leg holds one upstream socket. The router also keeps idle client sockets open for up to 620 seconds.
3. Raise the hard open-file limit for `narwhal-serve`, or lower `--max-concurrent` and `serving.queue_capacity`.
4. If idle client sockets consume most descriptors, lower client connection pool sizes.

## HTTP 504

The router ends a request with HTTP 504 when a deadline expires before output starts. `narwhal_expired_total` counts expired requests by `reason`, and `NarwhalExpiredRising` fires above 1% of offered requests over 5 minutes:

| `reason` | Error type | Message | Limit |
| --- | --- | --- | --- |
| `deadline` | `request_expired` | `original request deadline expired` | `serving.request_timeout_s` from request arrival |
| `queue_timeout` | `queue_expired` | `queue deadline expired` | `serving.queue_timeout_s` in the admission queue |
| `queue_timeout` | `expired` | `Request deadline expired` | Prefill or decode queue wait limit |
| `handoff` | `handoff_expired` | `KV handoff expired before decode dispatch` | KV handoff timeout for a prefilled request |

Two upstream timeout paths also return HTTP 504 with `Upstream request failed` and `error.type` set to `prefill` or `decode`:

- `narwhal_failed_total{reason="engine_timeout"}` when an engine times out or returns HTTP 504 (or HTTP 408).
- `narwhal_failed_total{reason="local_pool"}` when a request times out waiting for a free socket in the router's per-engine pool (`serving.max_connections`).

1. Group `narwhal_expired_total` by `reason`.
2. For `queue_timeout` and `deadline`, inspect queue depth and stage wait times in Grafana (see [Reading the dashboard](../observe/dashboard.md)). A persistently full queue means request arrival exceeds engine throughput.
3. For `handoff`, decode engines freed no seat before the prefilled KV cache expired. Check decode saturation as in [HTTP 429 with a projected TTFT](#http-429-with-a-projected-ttft). For handoff timeout bounds, see [KV handoff](../concepts/kv-handoff.md).
4. For `engine_timeout`, inspect `attempt_failures` in the journal row to identify the slow engine and phase, then follow [Engines](engines.md).
5. For `local_pool`, compare in-flight requests per engine against `serving.max_connections`.

## HTTP 502

The router returns HTTP 502 with `error.type` set to the failing phase (`admission`, `prefill`, or `decode`) and increments `narwhal_failed_total` by `reason`. `NarwhalErrorBurst` fires above 0.5 failed requests per second over 5 minutes.

| `reason` | Message | Cause |
| --- | --- | --- |
| `engine_unreachable` | `Upstream request failed` | The router could not connect to the engine (a connection timeout returns HTTP 504). |
| `engine_connection` | `Upstream request failed` | The engine socket dropped mid-request. |
| `engine_overloaded` | `Upstream request failed` | The engine returned HTTP 429 (an engine HTTP 408 shares this `reason` and returns HTTP 504). |
| `engine_rejected` | `Upstream request failed` | The engine returned another 4xx status. |
| `engine_error` | `Upstream request failed` | The engine returned a 5xx status. |
| `invalid_response` | `Invalid non-streaming upstream response` | The router could not parse or assemble the engine reply. |
| `response_limit` | `Response exceeds the configured limit` | The reply exceeded `serving.max_response_bytes`. |

1. Group `narwhal_failed_total` by `reason`, and `narwhal_attempt_failures_total` by `phase` and `reason`.
2. Look up `x-request-id` in the journal. Each `attempt_failures` entry records `prefill_iid`, `decode_iid`, `status`, and `error_message`.
3. For `engine_unreachable`, `engine_connection`, `engine_overloaded`, or `engine_error`, follow [Engines](engines.md) for the listed engines.
4. For `engine_rejected`, send the same payload directly to the engine to read its 4xx error on a forwarded field or token length.
5. For `response_limit`, raise `serving.max_response_bytes` or lower the request's output token limit.

## Failed attempts are not retried

The router retries transient failures before output starts while attempts remain, backoff fits within the request deadline, and the shared retry budget holds credits. When an attempt is not retried, the final `attempt_failures` entry records a `retry_reason` other than `allowed`. `narwhal_retry_denied_total` counts retries blocked by the shared budget, and `NarwhalRetryDeniedRising` fires above 1% of offered requests over 5 minutes.

| `retry_reason` | Meaning |
| --- | --- |
| `allowed` | The router scheduled a retry. |
| `not_dispatched` | The attempt failed before reaching an engine. |
| `output_started` | The router already streamed output bytes to the client. |
| `attempt_limit` | The request reached `serving.max_attempts`. |
| `non_transient` | Retrying cannot succeed, such as after an engine 4xx response. |
| `original_deadline` | Retry backoff would exceed the request deadline. |
| `shared_budget` | The shared retry pool had zero credits. |

1. Check `retry_reason` on each `attempt_failures` entry in the journal row.
2. For `shared_budget`, check `narwhal_retry_credits`. The pool holds up to `serving.retry_budget` credits and adds `serving.retry_replenish` credits per request when streaming output starts or a non-streaming reply finishes. An empty pool points to a small initial `serving.retry_budget`, frequent upstream failures, or low request volume.
3. Group `narwhal_attempt_failures_total` by `reason` to find the failures draining the budget, then fix them using [HTTP 502](#http-502).

## HTTP 400, 404, or 413

The router rejects malformed or unsupported requests before placement and increments `narwhal_invalid_requests_total`:

| Status | Error type | Message | Action |
| :---: | --- | --- | --- |
| 404 | `invalid_request_error` | `model '<name>' is not served here; this router serves '<name>'` | Set `model` to the model name served by the router. |
| 400 | `invalid_request_error` | `<field> > 1 cannot be served across a split: the prefill leg runs with max_tokens=1 and the two legs would disagree on sampling width` | Keep `n` and `best_of` at `1` (or omit them). |
| 400 | `invalid_request_error` | `<type> input in messages is not supported by <backend>` | Use a media type tested on `<backend>`. See [Media types](../reference/backends.md#media-types). |
| 400 | `invalid_request_error` | `content part type '<type>' in messages is not supported by <backend>` | Send text in `text` parts and media in supported part types from [Media types](../reference/backends.md#media-types). |
| 400 | `invalid_request_error` | `uuid in messages is not supported: engines would reuse cached media` | Remove `uuid` from content parts and inline the media content. |
| 400 | `invalid_request_error` | `image_url in messages is an image of <width> by <height> pixels, more than the 178,956,970 that engines decode` | Downscale the image below 178,956,970 pixels before sending. |
| 400 | `invalid_request_error` | `mm_processor_kwargs is not supported: engines process media with their own settings` | Remove `mm_processor_kwargs` from the request. |
| 400 | `invalid_request_error` | `<field> in messages must be a data: URL` | Encode media as a `data:` URL, or configure external hosts as in [Media URLs](../concepts/security.md#media-urls). |
| 400 | `invalid_request_error` | `video_url in messages must be a web URL from a host in serving.media_domains` | Serve video from a host listed in `serving.media_domains` instead of a `data:` URL. |
| 400 | `invalid_request_error` | `<field> in messages must be WAV, FLAC, Ogg or MP3 audio in base64` | Convert `input_audio` or `audio_url` `data:` payloads to base64-encoded WAV, FLAC, Ogg, or MP3. |
| 400 | `invalid_request_error` | `input_audio.format in messages must contain only ASCII letters and digits` | Pass an alphanumeric format string in `input_audio.format`. |
| 400 | `invalid_request_error` | `media_io_kwargs is not supported: engines read media with their own settings` | Remove `media_io_kwargs` from the request. |
| 413 | `request_too_large` | `request body exceeds max_request_bytes` | Shrink the request body, or raise `serving.max_request_bytes` when clients send larger payloads. |

## Requests complete outside the SLO

When `narwhal_slo_met_total` rises slower than `narwhal_served_total` or `NarwhalUnservedRising` fires, completed requests are exceeding `slo.ttft_s` or `slo.tpot_s`. `narwhal_unserved_total` counts placements where no engine met the SLO.

1. Read `narwhal_slo_seconds` to check the router's active TTFT and TPOT targets.
2. Compare `ttft_s`, `tpot_s`, and `admission_price` (`price_s`) on slow rows in the journal. Observed `ttft_s` far above `price_s` means the engine profile underestimates latency, so reprofile as in [Profiling engines](../measure/profiling.md).
3. Check `narwhal_admission_info`. In `open` admission mode, the router skips predictive refusals, so excess load raises latency across all requests.
4. Inspect role controller decisions and the prefill/decode engine split in [`/narwhal/state`](../reference/http-api/state.md). For guards that restrict role switches, see [SLO and role control](../reference/configuration/role-control.md).
5. Check whether engines on probation or out of placement reduced active capacity. See [Engines](engines.md).
