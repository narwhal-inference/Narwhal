---
description: Transfer prompt KV caches from prefill to decode engines using each backend's connector, time bounds, and transport.
type: concept
---

# KV handoff

A prefill engine builds the prompt's KV cache, and a decode engine transfers that cache before generating the first output token. The fleet's KV connector coordinates the transfer and governs its deadlines. See [Engine backends](../reference/backends.md) for connector support per backend.

## Two legs

The router executes a normal disaggregated request as two engine calls. On the prefill leg, the router calls a prefill engine with `max_tokens: 1` and `stream: false`. The prefill engine builds the prompt's KV cache, and the router discards the returned token. On the decode leg, the router sends the original prompt to a decode engine with `stream: true`, and the decode engine pulls the KV cache from prefill to generate the reply.

On TensorRT-LLM, requests capped at 1 output token bypass the decode leg and run as a single call to the prefill engine (see [Sequential connectors](#sequential-connectors)).

`engine.connector` in the router fleet file selects one KV connector for every engine in the fleet. The router adds connector fields to engine requests so engines transfer KV blocks directly without routing KV bytes through the router.

With sequential connectors, decode occasionally lands on the same engine that ran prefill. The router then omits handoff fields and skips KV transfer. The scheduler avoids same-engine placement whenever another decode engine is available.

## Connectors

| Backend | Connector | Leg order | Handoff |
| --- | --- | --- | --- |
| vLLM | `nixl` | Sequential | The prefill reply identifies the prefill engine and KV blocks. The decode engine pulls those blocks using the returned parameters. |
| TensorRT-LLM | `ucx` or `nixl` | Sequential | The prefill engine runs context-only. The decode engine runs generation-only with the returned parameters and prompt token IDs. |
| SGLang | `mooncake` | Concurrent | Both legs carry the prefill engine's bootstrap address and a router-generated room number. |
| llama.cpp | `slot-file` | Sequential, staged | The router saves the prefill engine's slot to a shared file and restores it into a decode engine slot. |

### Sequential connectors

With `nixl` or `ucx`, prefill finishes before the scheduler starts decode placement. If the prefill reply omits the connector's handoff parameters, the router fails the attempt under class `kv_handoff` (see [Engine health](engine-health.md)).

TensorRT-LLM decode legs always return at least 2 tokens. When a request sets `max_completion_tokens` to 1 (or `max_tokens` to 1 when `max_completion_tokens` is unset), the router sends one streamed call without handoff fields to the prefill engine. It estimates cost on that engine alone, skips [decode checks](admission.md#decode-checks), and marks `single_leg: true` in the journal. Exceeding `serving.prefill_timeout_s` counts as a `timeout` failure against that prefill engine.

### Concurrent connector

With `mooncake`, the router selects both engines before dispatch, starts prefill in the background, and dispatches decode immediately. While prefill runs, the request holds a decode slot for up to 30 s (`decode_wait_s`). When prefill finishes, the router resets the timer to `min(first_token_limit, 30 s)` (see [First token limit](#first-token-limit)). Because the request occupies a decode slot during prefill, the role controller includes that mean wait in [slot time](profiles.md#decode-plane). If prefill fails, the router cancels the decode leg and reports the prefill error.

### Staged connector

llama.cpp stores each prompt in a numbered slot, and both engines must mount a shared slot-file directory. The router runs four steps in order:

1. Claim a free prefill slot and run prefill there.
2. Instruct the prefill engine to save that slot to a file.
3. Claim a free decode slot and instruct the decode engine to restore the file.
4. Run decode in the restored slot.

When all slots on an engine are busy, the request waits for a free slot.

## Handoff bound

Two deadlines govern the interval between prefill completion and the first output token:

| Limit | Span | Set by | On breach |
| --- | --- | --- | --- |
| Handoff bound | Prefill completion to decode dispatch | The prefill engine's KV lease | The router fails the attempt as an expired handoff. |
| [First token limit](#first-token-limit) | Decode call to first token, including KV transfer | `engine.first_token_timeout_s`, lent prefill, and projected seat wait | The router fails the decode leg against the decode engine. |

The handoff bound covers router-side seat waits before dispatch. The first-token limit covers waits after dispatch, either inside the engine or during `slot-file` slot claims.

With sequential connectors, a prefill engine retains each request's KV cache for a finite lease duration read from its attested launch settings:

| Backend | KV lease | Bound |
| --- | --- | --- |
| vLLM | `kv_lease_duration` from NIXL connector config | Five-sixths of the lease |
| TensorRT-LLM | Engine KV transfer timeout | Five-sixths of the lease |
| SGLang, llama.cpp | None | None |

The router must dispatch decode within that bound after prefill finishes. If the decode-seat wait exceeds the bound, the router fails the attempt as an expired handoff. Expired handoffs are transient and retryable. Once retries run out, the router returns HTTP 504 with `handoff_expired`.

In `GET /narwhal/state`, `handoff` reports `kv_lease_s`, `renewal_s`, and `bound_s` per engine.

## First token limit

Once decode dispatches, the decode engine must emit its first token (including KV transfer) within the first-token limit. With the concurrent connector, that timer starts when prefill completes and caps at 30 s.

The router counts the first stream chunk carrying an output token as the first token. TensorRT-LLM emits one chunk per decode step, sometimes with empty text for held-back text or partial multi-byte characters. The router counts each of those chunks as a token.

At decode dispatch, the router adds up to three terms to compute the limit:

- `engine.first_token_timeout_s`, calibrated from measured handoffs (see [Running preflight and calibration](../measure/preflight.md)).
- Remaining cold-estimated duration of any lent prefill running on that decode engine at dispatch (see [Prefill on decode engines](placement.md#prefill-on-decode-engines)).
- With `serving.admission: predictive` and a sequential connector, remaining wait until admission's projected decode-slot opening plus headroom, capped at the TTFT deadline (see [Decode checks](admission.md#decode-checks)). Concurrent connectors finish slot waits before prefill ends, so they add nothing here.

The first two terms define the calibrated limit. Once a decode leg dispatches, its limit is fixed, and the scheduler caps new lent prefill at 80% of every waiting leg's remaining slack before its calibrated limit.

If a first token arrives past the calibrated limit during a seat-wait extension, the router accepts the token. It also records a role-controller risk event and excludes the handoff from admission's mean handoff delay (see [TTFT check](admission.md#ttft-check)). Both extensions delay stall detection on the decode engine by up to about `slo.ttft_s`. Lent prefill stays within the TTFT budget, and seat-wait extensions can approach `slo.ttft_s` when prefill finishes early while the projected seat timestamp remains fixed.

When a decode leg misses its first-token limit, the router fails it unless the engine is actively queueing it. A leg counts as queued only when both conditions hold:

- Another request on that engine emitted a token within the last second.
- No leg started later on that engine has emitted its first token yet.

Queued legs can wait up to three times their limit. The router fails a queued leg immediately if a newer leg emits a first token or the router loses the engine. It writes extra queue wait to `queued_past_limit_s` in the [journal row](../reference/files/journal.md#request-row). When an attempt misses its first-token limit, the router also records a risk event that resets [role-controller demand evidence](role-control.md#demand-evidence).

After the first token (or first chat chunk on SGLang), if the decode engine sends no output for `engine.decode_read_timeout_s`, the router fails the decode leg. SGLang chat requests with `tools` are exempt from this read timeout (see [SGLang](../reference/configuration/engine-launch.md#sglang)).

## Stale handoff paths

SGLang engines track their own roles, and decode engines cache transfer endpoints for each prefill engine they pull from. Each time an SGLang engine switches back into prefill, it opens a fresh endpoint. A decode engine holding the cached endpoint cannot pull from it and times out after 30 s. Backends with router-assigned roles do not develop stale paths.

To avoid stale endpoints on SGLang, the router increments a prefill engine's generation on every entry into prefill and marks a path stale whenever the decode engine last pulled from an older generation:

- Whenever a fresh prefill-to-decode path exists, the scheduler skips stale pairs and waits for seats on fresh engines.
- In the monitoring loop, `transfer_refresh` refreshes one idle stale decode engine at a time by toggling it to prefill and back to decode. If no other engine serves decode, requests wait for the toggle to finish.
- If a prefill engine has no fresh decode path, the router withholds placements from the least-loaded stale decode engine and toggles it once idle. The last decode engine in the fleet or build stays in placement while another prefill engine still has a fresh path to it.
- SGLang rejects role switches while a decode engine retains KV memory from aborted transfers. The router keeps the engine out of placement and retries for up to 45 s before deferring to later monitoring passes.

## Transport

Engines transfer KV caches over UCX using TCP (`ucx_tcp`) or remote direct memory access (`ucx_rdma`) via each host's host channel adapter (HCA). During deployment, `discover` selects `ucx_rdma` when engines span multiple hosts and every host has an active HCA port, and selects `ucx_tcp` otherwise. You can override the transport explicitly in the fleet configuration. See [Engine launch settings](../reference/configuration/engine-launch.md) for options and [Fabric qualification](fabric-qualification.md) for bandwidth verification.
