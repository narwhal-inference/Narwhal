---
description: Trace a Narwhal fleet's processes, router components, media prompt sizer, monitoring loop, and completion request path.
type: concept
---

# Architecture

Clients send completion requests to `narwhal-serve`. For each request, a prefill engine processes the prompt and a decode engine generates the reply. To start a fleet, see [Deploy](../deploy/index.md).

## Disaggregated serving with role changes

Large language model (LLM) inference runs in two phases. Prefill processes the prompt to build its key-value (KV) cache, and decode generates output tokens from that cache. Because the two phases load an engine differently, a fleet can run them together or split them across dedicated engines.

An aggregated fleet runs both phases on every engine, so prefill and decode compete for the same compute.

![Requests pass through a round-robin router to four identical engines, and each engine serves both prefill and decode.](../assets/architectures/aggregated.svg)

A disaggregated fleet assigns dedicated engines to each phase and transfers each prompt's KV cache from prefill to decode. With a fixed split, one pool can sit idle while the other saturates.

![A phase-aware router sends requests to two fixed prefill engines, which hand the KV cache to two fixed decode engines.](../assets/architectures/static.svg)

Re-provisioning resizes the split by draining and restarting an engine each time it moves between pools.

![A planner resizes the pools by re-provisioning, and one engine drains and restarts while it moves to the decode pool.](../assets/architectures/coldswap.svg)

Narwhal reassigns roles on running engines while model weights stay loaded. In-flight requests finish on their current engine, and new arrivals follow the updated split. See [Role control](role-control.md).

![A controller reads load telemetry and switches one loaded engine from decode to prefill, changing the split from 2:2 to 3:1.](../assets/architectures/hotswap.svg)

<a id="processes-of-a-fleet"></a>

## Fleet processes

| Process | Command | Purpose |
| --- | --- | --- |
| Router | `narwhal-serve` | Serves completion routes for one model, places requests on prefill and decode engines, and runs role control and health checks. |
| Engine | vLLM, SGLang, TensorRT-LLM, or llama.cpp server | Runs prefill or decode for requests routed to it. |
| Attestation sidecar | `narwhal-attest` | Runs beside one engine and reports its process identity, launch settings, and cached prompt prefixes. |
| Standby router | `narwhal-serve` | Shadows the primary's state, acquires an expired or released lease, and takes over fleet control. |
| Witness | `narwhal-witness` | Holds the shared lease for a witness-backed router pair. |

A single-router fleet runs without a standby or witness. A primary and standby pair shares a lease and sits behind a load balancer targeting whichever router returns HTTP 200 on `/ready`. See [Router lease and failover](router-failover.md). On Kubernetes, the chart's controller creates and replaces these workloads. See [Kubernetes controller](kubernetes-controller.md).

Every engine in a fleet shares one backend and one KV connector. See [Engine backends](../reference/backends.md).

<a id="path-of-one-request"></a>

## Request path

Each request to `POST /v1/completions` or `POST /v1/chat/completions` passes through ten steps:

1. Ingress middleware assigns a request ID and sets a deadline `serving.request_timeout_s` from arrival. If the router reaches its in-flight limit or saturates, ingress rejects the request with HTTP 429.
2. While unready, the router returns HTTP 503. Validation rejects oversized bodies, invalid JSON, wrong model names, and `n` or `best_of` above 1. Because prefill generates one token, higher sample counts would disagree across legs.
3. On arrival, the router estimates prompt tokens by dividing text and tool characters by `engine.chars_per_token` and adding image tokens ([Media prompt sizing](#media-prompt-sizing)). It records prompt and requested output lengths as role-control demand, then claims or queues for an admission seat.
4. Unless the prompt already contains token IDs, the sizer asks the least busy live engine to tokenize it. If media tokenization exceeds `engine.tokenize_timeout_s`, the sizer keeps the arrival estimate. Otherwise, it hashes token IDs into blocks and counts leading cached blocks per engine ([Prefix residency](prefix-residency.md)).
5. The scheduler estimates prefill latency per candidate and selects a prefill engine ([Placement](placement.md)). In `predictive` mode, the router refuses requests projected to miss the TTFT budget or wait too long for decode ([Admission and retries](admission.md)).
6. The engine client sends the request to the prefill engine with `max_tokens: 1`, `stream: false`, and KV connector fields, then discards the returned token.
7. The scheduler selects a decode engine, skipping the request's prefill engine whenever another decode engine is available.
8. The engine client sends the original prompt to the decode engine with handoff parameters and `stream: true`. The decode engine pulls the KV cache from the prefill engine and generates the reply ([KV handoff](kv-handoff.md)).
9. The router streams decode events to streaming clients as they arrive, or collects them into one JSON response.
10. On completion, the router releases the request from both engines, records the outcome, and queues a journal row with engines, timings, and attempts.

With a [concurrent connector](kv-handoff.md#concurrent-connector), the router selects the decode engine before starting prefill and runs both legs together.

When a prefill engine serves a single-leg request alone, the router sends one streamed call to that engine. In `predictive` mode, admission checks only projected TTFT against the budget. See [Sequential connectors](kv-handoff.md#sequential-connectors).

If an attempt fails before any output reaches the client, the router counts the failure against that engine and may retry on peers. See [Admission and retries](admission.md#retries) and [Engine health](engine-health.md).

## Media prompt sizing

Counting exact image tokens requires decoding the image and running the model's image processor. Because prefill and decode engines repeat that work during inference, the router keeps a lightweight token estimator for arrival demand and tokenization timeouts.

### Token estimate and online fit

The estimator sums three non-negative terms:

| Term | What it models | Starting value |
| --- | --- | --- |
| Per-request | Chat template overhead on media requests | `0` |
| Per-image | Framing tokens such as vision start and end markers | `2` |
| Per-pixel | Visual patch tokens | `1` token per 28×28 pixels (Qwen2-VL default) |

For base64 `data:` URLs, the router reads image width and height from PNG, JPEG, GIF, WebP, BMP, or AVIF headers. Set `serving.media_min_pixels` and `serving.media_max_pixels` to match the model processor's rescale bounds (see [Serving](../reference/configuration/serving.md#media)). When unset, the router uses raw pixel counts, which over- or underestimates tokens for models that rescale images. When dimensions are unreadable, such as at a remote web URL, the router substitutes `serving.media_max_pixels`, or 1,048,576 pixels if unset.

When `engine.tokenize` is `true`, the router refits the three terms from engine tokenize counts whenever image dimensions are readable. It subtracts its text-and-tools estimate and runs a non-negative weighted least-squares fit favoring recent counts. Starting values carry weight 0.1, so observed counts dominate after several image sizes. Two bounds cap the shift from a single outlier, such as a tiny image, many tools, or a long system prompt:

- The fitter clamps each observed count to between 0.5× and 2× the current estimate.
- One sample shifts any image request's estimate by at most 1.5×, plus or minus 1 token per image and 1 token per megapixel. That additive margin lets a zero term recover.

When `engine.tokenize` is `false`, the three terms stay at their starting values.

### Tokenization timeouts and reporting

Because each engine decodes media again, all tokenize attempts for one media request share a single `engine.tokenize_timeout_s` deadline:

- If a connected engine misses the deadline, the sizer backs off from that engine without recording a failure and keeps the estimate.
- If an engine refuses the connection or returns a transient error, the sizer records a failure and tries another live engine while time remains. Once every attempt fails or time expires, the sizer keeps the estimate instead of failing the request.

Each fallback increments `narwhal_media_length_estimates_total` and logs `estimated the length of <n> media prompts` at most once per minute. The journal row records the length source in `input_len_source` and the arrival estimate in `input_estimate`. When only an estimate is available for a non-streaming media prompt, the router omits `usage` from the response. See [Responses](../reference/http-api/completions.md#responses) and [Request body](../reference/http-api/completions.md#request-body).

<a id="parts-of-the-router"></a>

## Router components

`narwhal-serve` runs in one process on a single `uvloop` event loop:

| Component | Responsibility |
| --- | --- |
| Ingress | Counts in-flight completion requests, rejects overload at arrival, and authenticates control routes. |
| Sizer | Tokenizes prompts, estimates media lengths, and matches prompts against engine prefix caches. |
| Scheduler | Estimates per-engine latency, picks prefill and decode engines, and tracks excluded engines. |
| Engine client | Executes prefill and decode HTTP legs and probes engine health. |
| Role controller | Tracks sliding-window demand and shifts engines between prefill and decode. |
| Monitoring loop | Runs periodic role control, drift scoring, readmission probes, and liveness sweeps. |
| Journal | Appends one JSON Lines row per completed request and per control event. |

The scheduler and role controller read latency curves from engine profiles measured before startup. See [Profiles and cost models](profiles.md).

Because `uvloop` accepts one new connection per listener per event-loop turn, the router duplicates each listening socket across 16 file descriptors.

The router closes client connections that sit idle for 620 s after a response. Sending a request just as the router closes the socket drops that request. The 620 s window exceeds both AIPerf's default reuse time (300 s) and HAProxy's shipped idle limit (`timeout server 10m`). In `inferencePool` gateway mode, the Gateway connects directly and may hold idle connections open longer than 620 s.

## Monitoring loop

Only the lease-holding router runs the monitoring loop, once every `controller.monitor_interval_s`. Each pass runs nine stages in order:

| Stage | Work |
| --- | --- |
| `controller` | Moves engines toward a due [opening split](role-control.md#opening-split), restores any role below its minimum, and runs a due role evaluation. |
| `health` | Scores each engine's decode timing against its profile. |
| `drains` | Records when leftover work from a role change finishes. |
| `rollover` | Closes the current token-timing measurement interval. |
| `readmission` | Probes ejected engines and readmits those that pass. |
| `transfer_refresh` | Refreshes transfer state on decode engines with stale handoff paths. |
| `liveness` | Probes every active engine on passes selected by `recovery.liveness_every`. |
| `telemetry` | Updates role-floor state and logs pool loads. |
| `handoff` | Publishes control state for the standby router. |

A second loop refreshes engine prefix-cache views on the same interval (`residency` stage). Between passes, requests projected to miss TTFT wake the monitoring loop for an early role evaluation. With `controller.reactive.decode_recovery` enabled, `slot_wait` refusals wake the loop as well.

Any stage error marks the pass as failed. After `controller.monitor_failure_limit` consecutive failures, the router marks monitoring degraded, stops placing new prefill work, and returns HTTP 503 (`monitoring degraded...`) on `/ready`. The next clean pass clears that state.

## What the operator observes

- `GET /narwhal/state` exposes live pools, loads, the latest controller decision, excluded engines, and monitoring stage health. See [State route](../reference/http-api/state.md).
- `GET /metrics` exports router and fleet metrics for Prometheus. See [Traffic metrics](../reference/telemetry/traffic-metrics.md).
- The journal writes one row per request with chosen engines, timings, and outcome. See [Request journal](../reference/files/journal.md).
