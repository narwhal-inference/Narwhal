---
description: Trace a Narwhal fleet's processes, router components, and request path from arrival to journal row.
type: concept
---

# Architecture

A client sends one request to the router. A prefill engine processes the prompt and a decode engine generates the reply. To bring up a fleet, see [Deploy](../deploy/index.md).

## Disaggregated serving with role changes

A large language model (LLM) request has two phases. Prefill processes the prompt and builds the key-value (KV) cache. Decode generates the output tokens from that cache. The two phases load an engine differently, so a fleet can serve them on the same engines or on separate ones.

An aggregated fleet runs both phases on every engine, where they compete for the same compute.

![Requests pass through a round-robin router to four identical engines, and each engine serves both prefill and decode.](../assets/architectures/aggregated.svg)

A disaggregated fleet separates the phases onto dedicated engines, handing each prompt's KV cache from prefill to decode. With a fixed split, one pool can sit idle while the other saturates.

![A phase-aware router sends requests to two fixed prefill engines, which hand the KV cache to two fixed decode engines.](../assets/architectures/static.svg)

A fleet can resize its split by re-provisioning, draining and restarting an engine each time it moves between pools.

![A planner resizes the pools by re-provisioning, and one engine drains and restarts while it moves to the decode pool.](../assets/architectures/coldswap.svg)

Narwhal reassigns roles on running engines. Model weights stay loaded, new requests follow the updated split, and in-flight requests finish on their current engine. See [Role control](role-control.md) for how the router decides when to switch.

![A controller reads load telemetry and relabels one engine from decode to prefill while its weights stay loaded, which changes the split from 2:2 to 3:1.](../assets/architectures/hotswap.svg)

## Processes of a fleet

| Process | Command | Purpose |
| --- | --- | --- |
| Router | `narwhal-serve` | Serves the completion routes for one model, places requests on prefill and decode engines, and runs role control and engine monitoring. |
| Engine | A vLLM, SGLang, TensorRT-LLM, or llama.cpp server | Runs prefill or decode for requests routed to it. |
| Attestation sidecar | `narwhal-attest` | Runs beside one engine, reporting its process identity, launch settings, and cached prompt prefixes. |
| Standby router | `narwhal-serve` | Shadows the primary's state, acquires the lease when released or expired, and takes over. |
| Witness | `narwhal-witness` | Holds the router lease for a witness-backed router pair. |

A single-router fleet runs only the router and engines. A router pair also needs a lease and a load balancer routing clients to the router returning HTTP 200 on `/ready`. See [Router lease and failover](router-failover.md). On Kubernetes, the chart's controller creates and replaces these processes. See [Kubernetes controller](kubernetes-controller.md).

Every engine in a fleet shares one backend and KV connector. See [Engine backends](../reference/backends.md) for backend capabilities.

## Path of one request

Each request to `POST /v1/completions` or `POST /v1/chat/completions` moves through ten steps, naming each router component where it first acts:

1. **Ingress.** Ingress middleware assigns a request ID and a deadline of `serving.request_timeout_s` from arrival. It rejects the request with HTTP 429 if the in-flight limit is reached or the router is saturated.
2. **Validation.** The router returns HTTP 503 while unready. It rejects oversized bodies, invalid JSON, wrong model names, and `n` or `best_of` above 1 (the prefill leg generates one token, so higher values would disagree between legs).
3. **Arrival.** The router records estimated prompt length and requested output length as demand for role control. The estimate divides text and tool characters by `engine.chars_per_token`, plus image tokens sized from dimensions (see [Media prompt sizing](#media-prompt-sizing)). The request then claims or queues for an admission seat.
4. **Sizing.** Unless the prompt is already token IDs, the sizer asks the least busy live engine to tokenize it. It hashes those IDs into prefix blocks and counts leading cached blocks on each engine. See [Prefix residency](prefix-residency.md). If media tokenization times out after `engine.tokenize_timeout_s`, the sizer keeps the estimate.
5. **Prefill placement.** The scheduler estimates prefill latency per engine and chooses one. In `predictive` mode, the router refuses requests whose projected TTFT exceeds the budget or that cannot get a decode slot in time. See [Placement](placement.md) and [Admission and retries](admission.md).
6. **Prefill leg.** The engine client sends the body to the prefill engine with `max_tokens: 1`, `stream: false`, and KV connector fields. The router discards the returned token.
7. **Decode placement.** The scheduler picks a decode engine, avoiding the request's prefill engine whenever another decode engine is available.
8. **Decode leg.** The engine client sends the original prompt to the decode engine with handoff parameters and `stream: true`. The decode engine pulls the KV cache from prefill and generates the reply. See [KV handoff](kv-handoff.md).
9. **Relay.** Streaming clients receive decode events as they arrive. For non-streaming requests, the router collects all events into one JSON response.
10. **Outcome.** The router releases the request from both engines, records its outcome, and queues a journal row with engines, timings, and attempts for the background writer.

With a concurrent connector, the router places decode before starting prefill and runs both legs together.

When the prefill engine serves a request alone, `predictive` admission checks only projected TTFT against the budget. The router replaces the prefill leg, decode placement, and decode leg with a single streamed call to the prefill engine, then relays or collects its events. See [Sequential connectors](kv-handoff.md#sequential-connectors).

If an attempt fails before any output reaches the client, the router can retry on other engines. Failed legs also count against their engine. See [Engine health](engine-health.md).

## Media prompt sizing

To count an image's tokens, an engine decodes the image and runs the model's image processor. The prefill and decode engines repeat that work during serving, so the router keeps a lightweight token estimator for arrival demand and for tokenization timeouts.

### Token estimate and online fit

The estimator sums three non-negative terms:

| Term | What it models | Starting value |
| --- | --- | --- |
| Per-request | Chat template overhead on media requests | `0` |
| Per-image | Framing tokens such as vision start and end markers | `2` |
| Per-pixel | Visual patch tokens | `1` token per 28×28 pixels (Qwen2-VL default) |

For a base64 `data:` URL, the router reads image width and height from the PNG, JPEG, GIF, or WebP header. Because image processors rescale inputs to a model-specific pixel range, configure `serving.media_min_pixels` and `serving.media_max_pixels` to match the model's processor limits (see [Serving](../reference/configuration/serving.md#media)). Without those settings, the router uses raw pixel counts, which over- or underestimates tokens for models that rescale images. When image dimensions are unreadable, such as at a web URL, the router substitutes `serving.media_max_pixels`, or 1,048,576 pixels if unset.

When `engine.tokenize` is `true`, the router updates the three terms from engine tokenize counts on requests whose image sizes it could read. It subtracts its text-and-tools estimate and runs a non-negative weighted least-squares fit that weights recent counts more heavily. Starting values carry a weight of 0.1 counts, so observed counts govern the fit once the router sees several image sizes. Two bounds stop a single unusual request, such as a tiny image, many tools, or a long system prompt, from shifting the estimate sharply:

- Observed counts are clamped to between 0.5× and 2× the current estimate.
- One count shifts the estimate for any image request by at most a factor of 1.5, plus or minus 1 token per image and 1 token per megapixel so a zero term can recover.

With `engine.tokenize` set to `false`, the three terms stay at their starting values.

### Tokenization timeouts and reporting

All tokenize attempts for a media request share one `engine.tokenize_timeout_s` deadline, because each engine decodes the media again:

- If an engine accepts the connection and misses the deadline, the sizer backs off from that engine without recording a failure and keeps the estimate.
- If an engine refuses the connection or returns a transient error, the sizer records a failure and tries another live engine while time remains. If every attempt fails or time expires, the sizer keeps the estimate instead of failing the request.

Each fallback increments `narwhal_media_length_estimates_total` and logs `estimated the length of <n> media prompts` at most once per minute. Each request's journal row records the length source in `input_len_source` and the arrival estimate in `input_estimate`. The router omits `usage` on non-streaming responses when only an estimate is available for a media prompt. See [Responses](../reference/http-api/completions.md#responses) for details, and [Request body](../reference/http-api/completions.md#request-body) for media body and pixel limits.

## Parts of the router

The router runs as a single process with one event loop. The first four components handle each request, while the role controller and monitoring loop run between requests. The journal records both:

- **Ingress**: Counts completion requests, enforces the in-flight limit, and authenticates control requests.
- **Sizer**: Counts prompt tokens and matches prompts against engine prefix caches.
- **Scheduler**: Estimates per-engine latency, picks prefill and decode engines, and tracks excluded engines.
- **Engine client**: Runs prefill and decode HTTP legs and probes engine health.
- **Role controller**: Estimates demand and moves engines between prefill and decode.
- **Monitoring loop**: Runs role control, health checks, readmission, and liveness sweeps. See [Monitoring loop](#monitoring-loop).
- **Journal**: JSON Lines file storing one row per request and per control event.

Latency estimates come from engine profiles measured before the router starts. See [Profiles and cost models](profiles.md).

Because uvloop accepts only one new connection per listener per event-loop turn, the router duplicates each listening socket across 16 file descriptors and listens on all of them.

The router closes client connections that sit idle for 620 s after a response. Sending a request just as the router closes the socket drops that request. The 620 s window exceeds both AIPerf's default reuse time (300 s) and HAProxy's shipped idle limit (`timeout server 10m`). In `inferencePool` gateway mode, the Gateway connects directly and may hold idle connections open longer than 620 s.

## Monitoring loop

Only the lease-holding router runs the monitoring loop, once every `controller.monitor_interval_s`. Each pass executes these stages in order:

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

A second loop refreshes engine prefix-cache views on the same interval (`residency` stage). Between passes, requests projected to miss TTFT wake the loop for an early role evaluation. With `controller.reactive.decode_recovery` enabled, `slot_wait` refusals do the same.

If a stage raises an error, the pass counts as failed. After `controller.monitor_failure_limit` consecutive failures, the router marks monitoring degraded, stops placing new prefill work, and returns HTTP 503 (`monitoring degraded...`) on `/ready`. The next clean pass clears that state.

## What the operator observes

- `GET /narwhal/state` exposes live router state: pools, loads, the latest controller decision, excluded engines, and monitoring stages. See [State route](../reference/http-api/state.md).
- `GET /metrics` exports the same state for Prometheus. See [Traffic metrics](../reference/telemetry/traffic-metrics.md).
- The journal records one row per request with prefill engine, decode engine, and outcome. See [Request journal](../reference/files/journal.md).
