---
description: Track cached prompt prefixes per engine using block identities, sidecar residency indexes, and router cache views for placement.
type: concept
---

# Prefix residency

Suppose prefill engines A and B receive two requests sharing the same system prompt. Engine A handles the first request and keeps its prompt KV cache. On the second request, A computes only tokens after the shared prefix while B must recompute everything, so the router estimates lower prefill time on A and prefers routing there. See [Attestation sidecar routes](../reference/http-api/sidecar.md) for sidecar endpoints.

## Purpose

To see what each engine caches without querying it on every request, Narwhal tracks prefix residency in four steps:

1. Each engine emits events whenever it stores or evicts cache blocks.
2. Its attestation sidecar applies those events to a residency index tracking cached prefixes.
3. The router mirrors each index into a local cache view refreshed every `controller.monitor_interval_s`.
4. For every request, the router counts cached leading tokens per engine and lowers prefill estimates accordingly.

vLLM and SGLang emit cache events. TensorRT-LLM and llama.cpp don't, so the router always estimates them cold.

## Block identities

Engines cache prompts in fixed-size token blocks. Narwhal hashes each block with its entire preceding prefix:

```text
root        = SHA-256(version, model, tokenizer, adapter, cache_salt, block_size)
identity[0] = SHA-256(root, tokens of block 0)
identity[n] = SHA-256(identity[n-1], tokens of block n)
```

Two prompts share a block identity only when they match every token through that block along with model, cache salt, and block size. `tokenizer` holds a digest of the engine contract, preventing matches across mismatched contracts. See [Engine attestation](attestation.md).

Sidecars compute identities from tokens in cache events, and routers compute them from prompt tokens.

## Residency index of the sidecar

When started with `--kv-events`, an attestation sidecar subscribes to its engine's cache events and maintains a residency index of GPU-cached block identities:

- **Stored-blocks events** add identities using new block tokens and the parent block hash mapped to its identity.
- **Removed-blocks events** drop identities.
- **Cleared events** empty the index.

Every event batch carries a sequence number. On startup, the sidecar replays from sequence 0 (or newer batches if loading a saved index; see [Restart of the sidecar](#restart-of-the-sidecar)). Any sequence gap triggers a replay request for missing batches. vLLM and SGLang buffer their last 1,000 batches.

The index reports `known` only while every batch since the cache was last cleared has been applied. It flips to unknown (with a `reason`) if:

- A batch is missing or unreadable (for example, evicted from the engine's replay buffer before a restarted sidecar requested it).
- The engine reports differing block sizes across two cache groups.
- The index exceeds its size limits.
- The cache-event subscription fails or replay is unavailable.

Once unknown, the index stays unknown until the engine clears its cache. Narwhal never clears a live engine's cache, and vLLM exposes `POST /reset_prefix_cache` only under `VLLM_SERVER_DEV_MODE=1`. Restart the engine to restore an unknown index (see [Restarting engines](../operate/restart-engines.md)).

During replay, the sidecar reports unknown with reason `replaying buffered history` and returns an empty block list, so the router treats prefills as cold until replay finishes.

SGLang emits one event per page. Pages of 64 tokens or larger map one-to-one to tracked blocks, while smaller pages merge into blocks of at least 64 tokens.

Two HTTP routes expose the index:

- `GET /v1/residency` returns a full snapshot: all identities per cache group, the sequence number, and an `epoch` rotated on every sidecar restart.
- `GET /v1/residency/events?after=<sequence>` returns incremental changes after `<sequence>` (within limits listed in [`GET /v1/residency/events`](../reference/http-api/sidecar.md#get-v1residencyevents)), returning HTTP 410 once older changes are dropped.

### Restart of the sidecar

If a sidecar restarts alongside a live engine (after a crash or container replacement), it can recover its index from disk. `narwhal deploy` passes `--residency-state` so the sidecar persists known indexes on change every 10 seconds and again on shutdown. If a write exceeds 0.5 seconds, the sidecar backs off 20× before writing again. See [Residency state file](../reference/files/router-state.md#residency-state-file) for format and permissions.

On startup, the sidecar verifies the saved file matches the running engine process, model, and contract. Any mismatch discards the file and triggers replay from sequence 0 (new engine processes reset batch numbers to 0). On a match, it loads the saved index and requests batches after the saved sequence:

- If the engine's replay buffer still holds them, the sidecar applies them and marks the index `known` (`restored at sequence <n>`).
- If any batch was dropped, the sidecar marks the index unknown (`sequence gap after <n>`).

The engine keeps serving during recovery. Until the router fetches a known snapshot under the sidecar's new `epoch`, it estimates prefills cold. A liveness sweep firing while the sidecar is down still ejects the engine (see [Verification by the router](attestation.md#verification-by-the-router)).

## Cache views of the router

The lease-holding router maintains a local view of each engine's index. Every `controller.monitor_interval_s`, it pulls incremental changes after its view's sequence number, falling back to a full snapshot if the view is missing, `epoch` changed, sequence numbers don't connect, or the sidecar returns HTTP 410.

If a refresh fails, the router marks that engine's view unknown until a later refresh succeeds.

## Use in placement

During request sizing, the router asks an engine to tokenize the prompt and computes block identities for each block size in the fleet (excluding the prompt's final token). For each engine, leading matching blocks times block size equals cached tokens.

The router skips lookup and estimates the request cold when:

- The fleet file omits `engine_contract`.
- Every engine's view is unknown.
- The prompt isn't token IDs and `engine.tokenize` is `false`.
- The prompt has fewer than two tokens.
- The engine returns zero token IDs.
- `engine_contract` sets `speculative_config` to anything other than `disabled`.
- The body includes non-text content, `truncate_prompt_tokens`, `documents`, or `reasoning_effort`.

Because `cache_salt` feeds into the block hash, requests carrying a salt match only blocks cached under that same salt.

The scheduler applies cached-token credits during prefill estimation ([Placement](placement.md)), and role control uses them in arrival prefill work ([Role control](role-control.md)).

Because caches can evict while requests queue, the router re-checks views at placement time and drops cached credit for any engine missing the prefix.

## What the operator observes

- In `GET /narwhal/state`, `residency` reports each view's `known`, `reason`, `epoch`, `sequence`, `block_size`, resident blocks per cache group, and full-snapshot count (`resyncs`). See [State route](../reference/http-api/state.md).
- Journal rows record per-engine `cached_tokens` and placement choice in `cache_placement`. See [Request journal](../reference/files/journal.md).
- At startup, sidecars log `narwhal-attest: restored the residency index at sequence <n> from <path>` on restore or `narwhal-attest: ignored the residency index in <path>: <reason>` when skipping a file. Save failures log `cannot save the residency index to <path>: <error>` once until a later write succeeds.
