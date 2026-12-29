---
description: Connect OpenAI SDKs and HTTP clients to Narwhal, handle streaming errors and retries, send images on vLLM, and stay within backend request limits.
type: guide
---

# OpenAI-compatible clients

Narwhal serves OpenAI-compatible completion endpoints on the router, HAProxy, or a Kubernetes Gateway. Standard OpenAI SDKs and HTTP clients work without custom plugins once you point their base URL at the fleet.

See [Completion routes](../reference/http-api/completions.md) for all validation rules, status codes, and error payloads.

## Endpoints and base URLs

Clients call these public routes. HAProxy and the Gateway `HTTPRoute` return HTTP 404 for `/narwhal/*` control routes.

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/v1/chat/completions` | Chat completion requests |
| `POST` | `/v1/completions` | Text completion requests |
| `GET` | `/v1/models` | Served model metadata |
| `GET` | `/health` | Router liveness check |
| `GET` | `/ready` | Router readiness check (HTTP 200 when serving, 503 otherwise) |

Set your client's base URL to `/v1` on the fleet entry point:

| Deployment | Base URL |
| --- | --- |
| Local fleet | `http://127.0.0.1:18000/v1` (default port base) |
| SSH single router or tunnel | `http://127.0.0.1:18000/v1` via `narwhal deploy tunnel`, or the router host's `/v1` URL |
| SSH router pair | HAProxy HTTP `/v1` URL, or TLS `/v1` URL (`spec.ssh.loadBalancer.tls.url`) |
| Kubernetes | Port-forwarded `svc/haproxy` or your [Gateway API](gateway.md) listener `/v1` URL |

!!! warning

    Narwhal routers, HAProxy, and the Gateway examples accept completion requests without authentication. Place an authenticating proxy in front of the fleet before exposing completion routes outside a private network. See [Security model](../concepts/security.md#client-requests).

## Connect with the OpenAI Python SDK

Set `base_url` to the fleet's `/v1` URL and `model` to `spec.engines.model.name`. Pass any non-empty string for `api_key` when no authenticating proxy fronts Narwhal:

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:18000/v1",
    api_key="unused",
)

response = client.chat.completions.create(
    model="served-model",
    messages=[{"role": "user", "content": "Explain KV cache disaggregation in two sentences."}],
    max_tokens=128,
)
print(response.choices[0].message.content)
```

Send an `x-request-id` header to correlate client logs with Narwhal's request journal. The router forwards that value to engines as `client_rid` and returns its own generated ID in the response `x-request-id` header.

## Use HTTP/1.1 through HAProxy

HAProxy listeners on SSH router pairs and Kubernetes accept HTTP/1.0 and HTTP/1.1 only. Over TLS, HAProxy advertises only `http/1.1` in Application-Layer Protocol Negotiation (ALPN).

- Clients offering both `h2` and `http/1.1` negotiate HTTP/1.1 automatically.
- HTTP/2-only clients fail ALPN negotiation, or receive `HTTP/1.1 405 Method Not Allowed` if they send an HTTP/2 connection preface.
- To accept HTTP/2 client connections on Kubernetes, terminate them at a [Gateway API Gateway](gateway.md).

## Handle streaming errors and retries

### Mid-stream errors

With `stream: true`, the router returns HTTP 200 and starts a server-sent events (`text/event-stream`) response before the decode engine finishes. If the request times out or an engine fails mid-stream, the router appends a final `data:` event containing an `error` object:

- `error.type`: `"prefill"` or `"decode"` for the failed leg.
- `error.code`: `"expired"` past `serving.request_timeout_s`, or `"failed"` on an engine or transfer error.
- `error.message`: Diagnostic summary with engine addresses redacted as `<engine>`.

Check streamed events for an `error` payload, because the HTTP status code remains 200.

### Retrying transient responses

Honor the `Retry-After` response header on retryable status codes:

| Status | Typical cause | Client action |
| --- | --- | --- |
| `429` | Queue full, event-loop saturation, or predictive admission refusal | Wait `Retry-After` seconds, then retry |
| `503` | Router not ready, standby reached during failover, or no engine available | Wait `Retry-After` seconds, then retry |
| `504` | Request timeout, queue timeout, expired KV handoff, or engine timeout | Retry if idempotent and within caller budget |
| `400`, `404`, `413` | Invalid body, wrong `model`, or payload over `serving.max_request_bytes` | Fix the request before retrying |

## Send images on vLLM

Only [vLLM](vllm.md) accepts image content parts (`image_url`, `input_image`, `image_pil`) on `/v1/chat/completions`. Other backends reject any media part with HTTP 400.

- Inline `data:` URLs count toward `serving.max_request_bytes` after base64 expansion. The default 4 MiB limit fits roughly 3 MiB of raw image data minus the rest of the JSON body, so raise `serving.max_request_bytes` for larger images.
- Inline `data:` images can contain at most 178,956,970 pixels.
- Remote HTTP and HTTPS image URLs must use a host listed in `spec.serving.mediaDomains` (`serving.media_domains`).
- Omit `uuid` on content parts, `media_io_kwargs`, and `mm_processor_kwargs`.

## Request limits across backends

Narwhal runs prefill with `max_tokens=1` separately from decode, so the router restricts multi-choice and internal handoff fields:

| Scope | Rejected or restricted fields |
| --- | --- |
| All backends | `n` and `best_of` must be at most `1`. Without streaming, omit `audio` and leave `modalities` unset or `["text"]`. |
| vLLM | Rejects `include_reasoning: false` and `vllm_xargs.*` handoff fields. |
| SGLang | Rejects `return_token_ids`, `return_prompt_token_ids`, `return_meta_info`, `rid`, and `bootstrap_*` fields. |
| TensorRT-LLM | Rejects `tool_choice` naming a specific function, `disaggregated_params`, and `prompt_token_ids`. Runs `max_tokens: 1` or `max_completion_tokens: 1` in a single prefill leg. |
| llama.cpp | Rejects `id_slot`, `cache_prompt`, and `n_predict`. |

See [Backend fields](../reference/http-api/completions.md#backend-fields) and [Engine backends](../reference/backends.md) for the complete reserved-field and media reference.
