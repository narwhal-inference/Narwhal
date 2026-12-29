---
description: Lease, health, and metrics routes for narwhal-witness, including signed headers, request and response fields, and status codes.
type: reference
---

# Witness routes

`narwhal-witness` serves four lease routes (`GET /lease`, `POST /lease/acquire`, `POST /lease/renew`, and `POST /lease/release`) plus `GET /health` and `GET /metrics`. A router pair calls the lease routes to elect its primary. See [Router lease and failover](../../concepts/router-failover.md) for the election protocol and [`narwhal-witness`](../cli/narwhal-witness.md) for CLI options.

By default, the witness listens on `127.0.0.1:8470` unless `--host` and `--port` override it. It serves plain HTTP/1.1, closes connections idle for 5 seconds, and sets `Cache-Control: no-store` on every `GET` and `POST` response. Other paths return HTTP 404 with `{"error": "no such route"}`, and other HTTP methods return HTTP 501.

## Request signature

The four lease routes require requests signed with the router control token. `narwhal-witness` reads `NARWHAL_ROUTER_TOKEN` at startup, and both routers must share the same value. `/health` and `/metrics` do not require signatures.

Every signed request carries three headers:

| Header | Value |
| --- | --- |
| `X-Narwhal-Witness-Time` | Request Unix timestamp in seconds, formatted with exactly six decimal places. |
| `X-Narwhal-Witness-Nonce` | 32 lowercase hex digits, unique per request. |
| `X-Narwhal-Witness-Signature` | `sha256=` followed by the hex HMAC-SHA256 digest computed under the control token. |

Compute the HMAC over these six newline-joined lines (using the request path without any query string, and the SHA-256 of an empty body for `GET` requests):

```text
narwhal.witness-request
<method>
<path>
<SHA-256 of the body, hexadecimal>
<X-Narwhal-Witness-Time>
<X-Narwhal-Witness-Nonce>
```

The witness rejects invalid or replayed requests with HTTP 401 and an `error` field:

| Condition | `error` |
| --- | --- |
| Missing or malformed signature header | `sign the request with the router control token` |
| Signature does not match the witness HMAC | `the request's signature does not match the router control token` |
| Request timestamp differs from the witness clock by more than 30 seconds | Clock offset in seconds, plus `synchronize the hosts' clocks` |
| `POST` timestamp precedes witness startup | `the request was signed before the witness started: a possible replay` |
| Nonce was already used | `the request repeats a nonce: a replay` |
| Witness already holds 65,536 unexpired nonces | `the witness holds too many recent nonces` |

When rejecting a `POST` request signed before witness startup, the witness includes `started_at` (its startup Unix timestamp) in the response body. The router re-signs the request with a timestamp no earlier than `started_at` and retries once, unless `started_at` is more than 30 seconds ahead of the router's clock.

The witness retains each nonce for 30 seconds after its request timestamp.

## Response signature

Every lease route response (except HTTP 413), including HTTP 401 rejections, carries `X-Narwhal-Witness-Signature`. Its value is `sha256=` followed by the hex HMAC-SHA256 under the control token over four newline-joined lines:

```text
narwhal.witness-answer
<status code>
<SHA-256 of the response body, hexadecimal>
<X-Narwhal-Witness-Nonce of the request>
```

Routers reject any response whose signature does not match the request.

## Lease fields

Lease routes return these fields on HTTP 200 and HTTP 409. HTTP 409 responses add an `error` string explaining the refusal.

| Field | Type | Meaning |
| --- | --- | --- |
| `epoch` | integer | Lease fencing token. `0` before the first grant. |
| `holder` | string | Holder identifier from the latest grant. Empty before the first grant. |
| `router` | string | Router ID extracted from `holder` (text before the last colon, or the entire string if it has no colon). |
| `ttl_s` | number | Lease time to live (TTL) in seconds. |
| `remaining_s` | number | Seconds until lease expiry. Zero or negative when expired or released, and `0.0` before the first grant. |
| `hold_s` | number | Remaining seconds during which the witness refuses grants after starting without a state file. |

When `narwhal-witness` starts without its state file, it refuses lease grants for `--max-ttl` seconds. During that hold period, `POST /lease/acquire` returns HTTP 409 with `the witness started without its state`.

## Status codes

Lease routes return the lease fields on HTTP 200, the lease fields plus `error` on HTTP 409, and only `error` on HTTP 400 or HTTP 503. Before running the lease operation, every lease route also enforces authentication and body framing:

| Condition | Status | Response |
| --- | :---: | --- |
| Request failed authentication | 401 | `error` message listed under [Request signature](#request-signature). |
| `Content-Length` is not a number from 0 to 4096 | 413 | `{"error": "body too long"}` (unsigned, and the witness closes the connection). |
| `POST` body is not a JSON object | 400 | `{"error": "send a JSON object"}` |

## `GET /lease`

Return the current lease state. Send a signed request with an empty body.

| Outcome | Status | Response |
| --- | :---: | --- |
| Read | 200 | Lease fields |

```json
{
  "epoch": 1,
  "hold_s": 0.0,
  "holder": "router-a:8000:1",
  "remaining_s": 10.0,
  "router": "router-a:8000",
  "ttl_s": 10.0
}
```

## `POST /lease/acquire`

Grant the lease when it is unheld, released, or expired, or when `holder` already holds it.

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `holder` | string | Yes | Holder name (1 to 256 characters). |
| `ttl_s` | number | Yes | TTL in seconds (above zero and at most `--max-ttl`). |
| `after_epoch` | integer | No | Highest epoch observed by the caller (`0` or greater, default `0`). |

```json
{
  "after_epoch": 0,
  "holder": "router-a:8000:1",
  "ttl_s": 10
}
```

A new grant sets `epoch` to one above the greater of the stored epoch and `after_epoch`. When the current holder re-acquires an unexpired lease, it keeps its `epoch` and resets expiry to `ttl_s` seconds from the request. The witness writes the grant to its state file before responding, unless an unexpired holder re-acquires with the same `ttl_s`.

| Outcome | Status | `error` |
| --- | :---: | --- |
| Granted | 200 | |
| Another holder holds an unexpired lease | 409 | `another router holds the lease` |
| Witness started without its state file and is still in its hold period | 409 | `the witness started without its state` |
| `holder` is invalid | 400 | `holder must be a nonempty string of at most 256 characters` |
| `ttl_s` is not a number | 400 | `ttl_s must be a number` |
| `ttl_s` is out of range | 400 | `ttl_s must be positive and at most the witness's <max ttl>s` |
| `after_epoch` is invalid | 400 | `after_epoch must be a nonnegative integer` |
| Witness failed to write its state file | 503 | `cannot write witness state <path>: <reason>` |

Example HTTP 409 response when another router holds the lease:

```json
{
  "epoch": 1,
  "error": "another router holds the lease",
  "hold_s": 0.0,
  "holder": "router-a:8000:1",
  "remaining_s": 8.0,
  "router": "router-a:8000",
  "ttl_s": 10.0
}
```

## `POST /lease/renew`

Extend the current holder's unexpired lease to `ttl_s` seconds from the request without changing `epoch` or writing the state file.

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `holder` | string | Yes | Grant holder name. |
| `epoch` | integer | Yes | Grant epoch (`1` or greater). |
| `ttl_s` | number | Yes | TTL used when acquiring the lease. |

```json
{
  "epoch": 1,
  "holder": "router-a:8000:1",
  "ttl_s": 10
}
```

| Outcome | Status | `error` |
| --- | :---: | --- |
| Renewed | 200 | |
| Lease expired, was released, or belongs to another holder or epoch | 409 | `the lease is not this holder's epoch` |
| `ttl_s` differs from the acquired TTL | 409 | `renew with the ttl the lease was acquired with` |
| `epoch` is invalid | 400 | `epoch must be a positive integer` |
| `holder` or `ttl_s` is invalid | 400 | Same error text as `POST /lease/acquire` |

## `POST /lease/release`

Release the current holder's lease so another router can acquire it immediately. The witness writes the release to its state file before responding.

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `holder` | string | Yes | Grant holder name. |
| `epoch` | integer | Yes | Grant epoch. |

```json
{
  "epoch": 1,
  "holder": "router-a:8000:1"
}
```

| Outcome | Status | `error` |
| --- | :---: | --- |
| Released | 200 | |
| Lease is already released, or belongs to another holder or epoch | 409 | `the lease is not this holder's epoch` |
| `holder` or `epoch` is missing or has the wrong type | 400 | `give the holder and its epoch` |
| Witness failed to write its state file | 503 | `cannot write witness state <path>: <reason>` |

A release response preserves `epoch` and `holder` and sets `remaining_s` to `0.0`:

```json
{
  "epoch": 1,
  "hold_s": 0.0,
  "holder": "router-a:8000:1",
  "remaining_s": 0.0,
  "router": "router-a:8000",
  "ttl_s": 10.0
}
```

## `GET /health`

Return HTTP 200 with `{"status": "ok"}` while the witness is running. Does not require a signature.

## `GET /metrics`

Return witness metrics in Prometheus exposition format (`text/plain; version=0.0.4; charset=utf-8`). Does not require a signature. For metric definitions, see [Deployment and process metrics](../telemetry/process-metrics.md).
