---
description: Track cached prompt prefixes per engine using block identities, sidecar residency indexes, and router cache views for placement.
type: concept
---

# Prefix residency

When two requests share a leading prompt prefix, an engine that still caches those KV blocks computes only the uncached suffix. Prefix residency tracks which blocks each engine holds in GPU memory and host RAM without querying engines on the request path. For sidecar HTTP endpoints, see [Attestation sidecar routes](../reference/http-api/sidecar.md).

<a id="purpose"></a>

## How residency tracking works

Narwhal tracks cached prompt prefixes in four steps:

1. Each engine emits an event whenever it stores, evicts, or clears KV cache blocks.
2. The engine's attestation sidecar (`narwhal-attest`) applies those events to an in-memory residency index.
3. The router pulls updates into a local cache view every `controller.monitor_interval_s`.
4. During request sizing, the router counts cached leading tokens per engine and applies the warm-prefill curve.

vLLM and SGLang emit KV cache events. TensorRT-LLM and llama.cpp do not, so the router always estimates their prefills cold.

## Block identities

Engines store prompt KV caches in fixed-size token blocks. Narwhal hashes each block together with its full preceding prefix:

```text
root        = SHA-256(version, model, tokenizer, adapter, cache_salt, block_size)
identity[0] = SHA-256(root, tokens of block 0)
identity[n] = SHA-256(identity[n-1], tokens of block n)
```

Two prompts share a block identity only when every token through that block matches, along with model, cache salt, and block size. `tokenizer` stores a digest of `engine_contract`, so prompts never match across different contracts (see [Engine attestation](attestation.md)).

Sidecars compute block identities from cache-event tokens, and routers compute them from tokenized prompts.

<a id="residency-index-of-the-sidecar"></a>

## Sidecar residency index

When launched with `--kv-events`, `narwhal-attest` subscribes to its engine's cache stream and indexes resident GPU and host-RAM block identities separately:

- Stored-block events add identities from the new block's tokens and its parent block's identity.
- Removed-block events delete identities from the matching tier (`GPU` or host RAM).
- Cleared-cache events empty both tiers.

Enable host-RAM tiering with `--kv-offloading-size` on vLLM or `--enable-hierarchical-cache` on SGLang (see [Engine launch settings](../reference/configuration/engine-launch.md#runtime)). Host-RAM mediums (`CPU`, `CPU_PINNED`, and `EXTERNAL`) stay isolated from GPU high-bandwidth memory (HBM) blocks with their own block limit. If host blocks exceed that limit, only `host_known` turns `false` while GPU residency stays `known`. The sidecar ignores disk and object-storage mediums (`DISK`, `STORAGE`). When engines share a host or rack dynamic RAM (DRAM) pool, pass `--host-kv-pool` or configure the engine to emit shared pool ownership. The router then shares host blocks across every engine in that pool, even after the writer switches to decode.

Every event batch carries a sequence number. On startup, the sidecar replays from sequence `0`, or from a saved sequence when restoring from disk (see [Sidecar restart](#restart-of-the-sidecar)). Any sequence gap triggers a replay request for the missing batches. vLLM and SGLang buffer their last 1,000 batches.

The sidecar marks the index `known` only while it applies every batch since the last cache clear. The index becomes unknown (with a `reason`) if any of these occur:

- The sidecar misses or cannot read a batch, such as one evicted from the engine's replay buffer before a restarted sidecar requested it.
- A cache group changes its reported block size.
- The index exceeds its size limits.
- The cache-event subscription fails or replay is unavailable.

Once unknown, the index stays unknown until the engine clears its cache. Narwhal never clears a live engine's cache, and vLLM exposes `POST /reset_prefix_cache` only under `VLLM_SERVER_DEV_MODE=1`. Restart the engine to restore an unknown index (see [Restarting engines](../operate/restart-engines.md)).

While replaying startup history, the sidecar reports unknown (`replaying buffered history`) and returns an empty block list, so the router estimates prefills cold until replay finishes.

SGLang emits one event per page. Pages of 64 or more tokens map one-to-one to tracked blocks, while smaller pages merge into blocks of at least 64 tokens.

Two HTTP routes expose the index:

- `GET /v1/residency` returns a full snapshot with all identities per cache group, the sequence number, and an `epoch` rotated on each sidecar restart.
- `GET /v1/residency/events?after=<sequence>` returns incremental changes after `<sequence>`, or HTTP 410 once the sidecar drops older changes. See [`GET /v1/residency/events`](../reference/http-api/sidecar.md#get-v1residencyevents) for buffer limits.

<a id="restart-of-the-sidecar"></a>

### Sidecar restart

When a sidecar restarts beside a running engine, it can reload its index from disk. `narwhal deploy` passes `--residency-state` so the sidecar writes known indexes on change every 10 seconds and again on shutdown. If a disk write exceeds 0.5 seconds, the sidecar backs off 20× before writing again. See [Residency state file](../reference/files/router-state.md#residency-state-file).

At startup, the sidecar checks the saved file against the running engine process, model, and contract. Any mismatch discards the file and starts replay from sequence `0` (new engine processes reset batch numbers to `0`). On a match, the sidecar loads the saved index and requests batches after the saved sequence:

- If the engine's replay buffer still holds those batches, the sidecar applies them and marks the index `known` (`restored at sequence <n>`).
- If the engine already evicted any missing batch, the sidecar marks the index unknown (`sequence gap after <n>`).

The engine continues serving during recovery. Until the router reads a `known` snapshot under the sidecar's new `epoch`, it estimates prefills cold. A liveness sweep firing while the sidecar is down still ejects the engine (see [Verification by the router](attestation.md#verification-by-the-router)).

<a id="cache-views-of-the-router"></a>

## Router cache views

The lease-holding router keeps a local view of each engine's residency index and polls incremental changes every `controller.monitor_interval_s`. It fetches a full snapshot instead when the view is missing, `epoch` changes, sequence numbers do not connect, or the sidecar returns HTTP 410.

If a refresh fails, the router marks that engine's view unknown until a later refresh succeeds.

## Use in placement

During request sizing, the router asks an engine to tokenize the prompt. It then hashes token blocks for each block size in the fleet, excluding the prompt's final token. An engine's cached token count equals its leading matching blocks multiplied by block size.

The router skips prefix lookup and estimates the request cold when any of these apply:

- The fleet file omits `engine_contract`.
- Every engine's view is unknown.
- The prompt does not supply token IDs and `engine.tokenize` is `false`.
- The prompt contains fewer than two tokens.
- The engine returns zero token IDs.
- `engine_contract.speculative_config` is neither empty nor `disabled`, and `speculative_cache_compatible` is not `true`.
- The request body includes non-text content, `truncate_prompt_tokens`, or a render field that the backend does not match during tokenization.

vLLM matches `documents` and `reasoning_effort` on Jinja chat templates, and SGLang matches `reasoning_effort`. Requests that set `truncate_prompt_tokens`, `documents` on SGLang, or `reasoning_effort` on vLLM Harmony (`GptOssForCausalLM`) models bypass prefix lookup.

When an engine enables multi-token prediction (MTP) or EAGLE speculative decoding, the sidecar tracks target and draft cache groups with per-group block sizes. The router credits only the leading prefix covered by every group, so evicting a draft block lowers the matched prefix. For speculative methods without complete KV events, attestation sets `engine_contract.speculative_cache_compatible` to `false` and the router estimates requests cold.

Because `cache_salt` enters the root hash, salted requests match only blocks cached under the same salt.

The scheduler credits cached tokens during prefill estimation ([Placement](placement.md)), and the role controller applies them to arrival prefill demand ([Role control](role-control.md)). Engines can evict blocks while a request waits in a queue. At placement time, the router re-checks views and drops cached credit on any engine missing the prefix.

## What the operator observes

- In `GET /narwhal/state`, `residency` reports GPU and host status (`known`, `host_known`, `block_size`, `host_block_size`, `host_pool`), group block counts, and `resyncs`. See [State route](../reference/http-api/state.md).
- Journal rows record per-engine `cached_tokens`, `host_cached_tokens`, and placement details in `cache_placement`. See [Request journal](../reference/files/journal.md).
- At startup, sidecars log `narwhal-attest: restored the residency index at sequence <n> from <path>` on restore, or `narwhal-attest: ignored the residency index in <path>: <reason>` when discarding a file. Save errors log `cannot save the residency index to <path>: <error>` once until a later write succeeds.
