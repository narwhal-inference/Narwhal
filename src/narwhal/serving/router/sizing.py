"""Prompt token counting and prefix-cache matching for incoming requests."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

import httpx

from ...engines.client import EngineError
from ...engines.prefix import CacheNamespace, non_negative_ints, prefix_identities
from ...engines.wire import local_resource_failure
from ...types import Instance, Request
from ..completion import cacheable_render
from ..media import MediaTokens, prompt_parts
from ..retry import transient

if TYPE_CHECKING:
    from ...config.model import EngineContract
    from .routing import NarwhalRouter

log = logging.getLogger("narwhal.router")

HASH_THREAD_TOKENS = 8192
TOKENIZE_BACKOFF_S = 1.0
TOKENIZE_BACKOFF_MAX_S = 30.0
ESTIMATE_LOG_S = 60.0

Sizing = tuple[int, dict[str, int], dict[str, int], dict[str, dict[int, list[bytes]]], str]
TieredSizing = tuple[
    int, dict[str, int], dict[str, int], dict[str, int], dict[str, dict[int, list[bytes]]], str
]


def _slow(exc: EngineError) -> bool:
    """Return True when a tokenize call failed due to a read or write timeout."""
    return isinstance(exc.__cause__, TimeoutError | httpx.ReadTimeout | httpx.WriteTimeout)


def _hash_prompt(
    namespace: CacheNamespace | None, token_ids: Sequence[int], sizes: set[int]
) -> dict[int, list[bytes]]:
    if namespace is None:
        return {}
    try:
        return prefix_identities(namespace, token_ids, len(token_ids) - 1, sizes)
    except ValueError:
        return {}


class RequestSizer:
    """Prompt token counter and prefix-cache matcher across fleet engines."""

    def __init__(self, router: NarwhalRouter) -> None:
        self.router = router
        self._turn = 0
        self.backoff: dict[str, tuple[int, float]] = {}
        self._contract: EngineContract | None = None
        self._fingerprint = ""
        self._next_contract: EngineContract | None = None
        self._next_fingerprint = ""
        serving = router.cfg.serving
        self.media = MediaTokens(serving.media_min_pixels, serving.media_max_pixels)
        self.media_estimates = 0
        self._estimates_logged = (0, float("-inf"))

    async def size(self, body: dict[str, Any]) -> Sizing:
        """Count or estimate prompt tokens and match GPU prefix-cache blocks across engines."""
        count, cached, _, sequences, identities, source = await self.size_tiered(body)
        return count, cached, sequences, identities, source

    async def size_tiered(self, body: dict[str, Any]) -> TieredSizing:
        """Count or estimate prompt tokens and match GPU and host prefix-cache blocks."""
        prompt = body.get("prompt")
        if (
            "messages" not in body
            and isinstance(prompt, list)
            and prompt
            and non_negative_ints(prompt)
        ):
            return len(prompt), *(await self._cache_evidence_tiered(body, prompt)), "prompt"
        parts = prompt_parts(body) if "messages" in body else None
        media = parts is not None and bool(parts.pixels)
        if self.router.cfg.tokenize:
            live = self.router.scheduler.live_instances()
            attempts = min(len(live), self.router.cfg.serving.max_attempts)
            tried: set[str] = set()
            timeout_s = self.router.cfg.tokenize_timeout_s
            # Share one deadline across media attempts so repeated image decoding stays bounded.
            deadline = asyncio.get_running_loop().time() + timeout_s
            for attempt in range(1, attempts + 1):
                live = [inst for inst in live if inst.iid in self.router.membership]
                engine = self._tokenize_engine(live, tried)
                tried.add(engine.iid)
                if media:
                    timeout_s = deadline - asyncio.get_running_loop().time()
                    if timeout_s <= 0:
                        self._estimated(f"no count within {self.router.cfg.tokenize_timeout_s:g}s")
                        break
                try:
                    got = await self.router.engines.tokenize(
                        engine.url, body, timeout_s, strict=True
                    )
                except EngineError as exc:
                    if media and _slow(exc):
                        # Back off from an engine after slow media tokenization without penalizing
                        # its health.
                        self._back_off(engine)
                        self._estimated(exc)
                        break
                    local = local_resource_failure(exc)
                    if not local:
                        self._count_failed(engine, exc)
                    untried = [
                        inst
                        for inst in live
                        if inst.iid in self.router.membership and inst.iid not in tried
                    ]
                    # Retry local resource errors on another engine that may hold an idle keep-alive
                    # socket, or use the pixel estimate for media requests.
                    retryable = local or transient(exc)
                    if attempt < attempts and retryable and untried:
                        continue
                    if media and retryable:
                        self._estimated(exc)
                        break
                    raise
                if got is None:
                    break
                self.backoff.pop(engine.iid, None)
                if parts is not None and media:
                    text = len(parts.text) / self.router.cfg.chars_per_token
                    self.media.learn(parts, got.count - text)
                if got.token_ids is None:
                    return got.count, {}, {}, {}, {}, "engine"
                return (
                    got.count,
                    *(await self._cache_evidence_tiered(body, got.token_ids)),
                    "engine",
                )
        return self.estimate_length(body), {}, {}, {}, {}, "estimate"

    def _estimated(self, reason: object) -> None:
        self.media_estimates += 1
        logged, at = self._estimates_logged
        now = self.router._clock()
        if now - at >= ESTIMATE_LOG_S:
            count = self.media_estimates - logged
            log.warning("estimated the length of %d media prompts: %s", count, reason)
            self._estimates_logged = (self.media_estimates, now)

    def _back_off(self, engine: Instance) -> None:
        if engine.iid not in self.router.membership:
            return
        failures = self.backoff.get(engine.iid, (0, 0.0))[0] + 1
        delay = min(TOKENIZE_BACKOFF_S * 2 ** min(failures - 1, 16), TOKENIZE_BACKOFF_MAX_S)
        self.backoff[engine.iid] = (failures, self.router._clock() + delay)

    def _count_failed(self, engine: Instance, exc: EngineError) -> None:
        if engine.iid not in self.router.membership:
            return
        self._back_off(engine)
        cause = exc.__cause__
        evidence = cause if isinstance(cause, httpx.HTTPError | TimeoutError) else exc
        self.router.verifier.leg_failed(engine.iid, evidence)

    def _tokenize_engine(self, live: list[Instance], tried: set[str]) -> Instance:
        now = self.router._clock()
        live = [i for i in live if i.iid not in tried]
        candidates = [i for i in live if self.backoff.get(i.iid, (0, 0.0))[1] <= now] or live
        self._turn += 1
        start = self._turn % len(candidates)
        ordered = candidates[start:] + candidates[:start]
        return min(ordered, key=lambda i: len(i.prefill) + len(i.decode))

    def prefix_cache_evidence(
        self, body: dict[str, Any], token_ids: Sequence[int]
    ) -> tuple[dict[str, int], dict[str, int], dict[str, dict[int, list[bytes]]]]:
        """Match `token_ids` against engine residency views and return cache hit evidence."""
        cached: dict[str, int] = {}
        sequences: dict[str, int] = {}
        identities: dict[str, dict[int, list[bytes]]] = {}
        for fingerprint, namespace, sizes, engines in self._build_inputs(body, token_ids):
            found, seqs, matched = self.router.residency.match(
                _hash_prompt(namespace, token_ids, sizes), engines=engines
            )
            cached.update(found)
            sequences.update(seqs)
            if matched:
                identities.setdefault(fingerprint, {}).update(matched)
        return cached, sequences, identities

    async def _cache_evidence_tiered(
        self, body: dict[str, Any], token_ids: Sequence[int]
    ) -> tuple[dict[str, int], dict[str, int], dict[str, int], dict[str, dict[int, list[bytes]]]]:
        if not self.router.residency.has_host_cache():
            gpu_only, seqs_only, ids_only = await self._cache_evidence(body, token_ids)
            return gpu_only, {}, seqs_only, ids_only
        cached: dict[str, int] = {}
        host_cached: dict[str, int] = {}
        sequences: dict[str, int] = {}
        identities: dict[str, dict[int, list[bytes]]] = {}
        offload = len(token_ids) > HASH_THREAD_TOKENS
        for fingerprint, namespace, sizes, engines in self._build_inputs(body, token_ids):
            if offload:
                by_size = await asyncio.to_thread(_hash_prompt, namespace, token_ids, sizes)
            else:
                by_size = _hash_prompt(namespace, token_ids, sizes)
            found, seqs, matched = self.router.residency.match(by_size, engines=engines, tiers=True)
            for iid, (gpu_tokens, host_tokens) in found.items():
                if gpu_tokens > 0:
                    cached[iid] = gpu_tokens
                if host_tokens > 0:
                    host_cached[iid] = host_tokens
            sequences.update(seqs)
            if matched:
                identities.setdefault(fingerprint, {}).update(matched)
        return cached, host_cached, sequences, identities

    async def _cache_evidence(
        self, body: dict[str, Any], token_ids: Sequence[int]
    ) -> tuple[dict[str, int], dict[str, int], dict[str, dict[int, list[bytes]]]]:
        cached: dict[str, int] = {}
        sequences: dict[str, int] = {}
        identities: dict[str, dict[int, list[bytes]]] = {}
        offload = len(token_ids) > HASH_THREAD_TOKENS
        for fingerprint, namespace, sizes, engines in self._build_inputs(body, token_ids):
            if offload:
                by_size = await asyncio.to_thread(_hash_prompt, namespace, token_ids, sizes)
            else:
                by_size = _hash_prompt(namespace, token_ids, sizes)
            found, seqs, matched = self.router.residency.match(by_size, engines=engines)
            cached.update(found)
            sequences.update(seqs)
            if matched:
                identities.setdefault(fingerprint, {}).update(matched)
        return cached, sequences, identities

    def _fingerprint_of(self, contract: EngineContract | None) -> str:
        if contract is None:
            return ""
        if contract is self._contract:
            return self._fingerprint
        if contract is self._next_contract:
            return self._next_fingerprint
        fingerprint = contract.residency_fingerprint()
        if contract is self.router.cfg.engine_contract:
            self._contract, self._fingerprint = contract, fingerprint
        else:
            self._next_contract, self._next_fingerprint = contract, fingerprint
        return fingerprint

    def _namespace(
        self, body: dict[str, Any], contract: EngineContract | None
    ) -> CacheNamespace | None:
        if contract is None or (
            contract.speculative_config not in ("", "disabled")
            and contract.speculative_cache_compatible is not True
        ):
            return None
        salt = body.get("cache_salt")
        return CacheNamespace(
            self.router.cfg.model,
            self._fingerprint_of(contract),
            None,
            salt if isinstance(salt, str) else None,
        )

    def _build_inputs(
        self, body: dict[str, Any], token_ids: Sequence[int]
    ) -> list[tuple[str, CacheNamespace, set[int], list[str] | None]]:
        if len(token_ids) < 2:
            return []
        dialect = self.router.engines.dialect
        builds = self.router.builds
        if builds.next is None or not builds.on_next:
            contract = self.router.cfg.engine_contract
            sizes = self.router.residency.block_sizes()
            if (
                not sizes
                or contract is None
                or (namespace := self._namespace(body, contract)) is None
                or not cacheable_render(body, dialect, architecture=contract.model_architecture)
            ):
                return []
            return [(namespace.tokenizer, namespace, sizes, None)]
        views = self.router.residency.views
        current_iids = [iid for iid in views if iid not in builds.on_next]
        next_iids = [iid for iid in views if iid in builds.on_next]
        inputs: list[tuple[str, CacheNamespace, set[int], list[str] | None]] = []
        for contract, iids in (
            (builds.current or self.router.cfg.engine_contract, current_iids),
            (builds.next, next_iids),
        ):
            sizes = {
                size
                for iid in iids
                if (view := views.get(iid)) is not None
                for size in view.block_sizes()
            }
            if (
                sizes
                and contract is not None
                and (namespace := self._namespace(body, contract)) is not None
                and cacheable_render(body, dialect, architecture=contract.model_architecture)
            ):
                inputs.append((namespace.tokenizer, namespace, sizes, iids))
        return inputs

    def recheck_cache_evidence(self, request: Request, fresh_s: float = 0.0) -> None:
        """Refresh `request` prefix-cache hits unless its last check is within `fresh_s`."""
        now = self.router._clock()
        checked = request.cache_checked_at
        use_tiers = bool(request.host_cached_tokens) or (
            bool(request.cached_tokens) and self.router.residency.has_host_cache()
        )
        if (
            checked is not None
            and 0.0 <= now - checked < fresh_s
            and all(
                (view := self.router.residency.views.get(iid)) is not None and view.known
                for iid in request.cached_tokens
            )
            and (
                not use_tiers
                or all(
                    (view := self.router.residency.views.get(iid)) is not None
                    and view.known
                    and view.host_known
                    and (
                        not view.shared_pools()
                        or all(
                            peer.known and peer.host_known
                            for peer in self.router.residency.views.values()
                            if peer is not view and peer.supported
                        )
                    )
                    for iid in request.host_cached_tokens
                )
            )
        ):
            return
        request.cache_checked_at = now
        before = dict(request.cached_tokens)
        builds = self.router.builds
        if not use_tiers:
            if builds.next is None:
                fingerprint = self._fingerprint_of(self.router.cfg.engine_contract)
                cached, sequences, _ = self.router.residency.match(
                    request.cache_identities.get(fingerprint, {}),
                    engines=request.cached_tokens.keys(),
                )
            else:
                groups: dict[str, list[str]] = {}
                for iid in request.cached_tokens:
                    contract = builds.contract(builds.build(iid)) or self.router.cfg.engine_contract
                    groups.setdefault(self._fingerprint_of(contract), []).append(iid)
                cached, sequences = {}, {}
                for fingerprint, iids in groups.items():
                    found, seqs, _ = self.router.residency.match(
                        request.cache_identities.get(fingerprint, {}),
                        engines=iids,
                    )
                    cached.update(found)
                    sequences.update(seqs)
            for iid in list(request.cached_tokens):
                if iid in cached:
                    request.cached_tokens[iid] = cached[iid]
                    if iid in sequences:
                        request.cache_sequences[iid] = sequences[iid]
                else:
                    del request.cached_tokens[iid]
                    request.cache_sequences.pop(iid, None)
            if request.cached_tokens != before:
                self.router.controller.demand.reprice_arrival(request)
            return
        before_host = dict(request.host_cached_tokens)
        tracked = set(request.cached_tokens) | set(request.host_cached_tokens)
        if builds.next is None:
            fingerprint = self._fingerprint_of(self.router.cfg.engine_contract)
            tiered, sequences, _ = self.router.residency.match(
                request.cache_identities.get(fingerprint, {}),
                engines=tracked,
                tiers=True,
            )
        else:
            groups = {}
            for iid in tracked:
                contract = builds.contract(builds.build(iid)) or self.router.cfg.engine_contract
                groups.setdefault(self._fingerprint_of(contract), []).append(iid)
            tiered, sequences = {}, {}
            for fingerprint, iids in groups.items():
                found_tiered, seqs, _ = self.router.residency.match(
                    request.cache_identities.get(fingerprint, {}),
                    engines=iids,
                    tiers=True,
                )
                tiered.update(found_tiered)
                sequences.update(seqs)
        for iid in tracked:
            gpu_tokens, host_tokens = tiered.get(iid, (0, 0))
            if gpu_tokens > 0:
                request.cached_tokens[iid] = gpu_tokens
            else:
                request.cached_tokens.pop(iid, None)
            if host_tokens > 0:
                request.host_cached_tokens[iid] = host_tokens
            else:
                request.host_cached_tokens.pop(iid, None)
            if gpu_tokens > 0 or host_tokens > 0:
                if iid in sequences:
                    request.cache_sequences[iid] = sequences[iid]
            else:
                request.cache_sequences.pop(iid, None)
        if request.cached_tokens != before or request.host_cached_tokens != before_host:
            self.router.controller.demand.reprice_arrival(request)

    def estimate_length(self, body: dict[str, Any]) -> int:
        """Estimate prompt token length from character count and media pixel dimensions."""
        raw = body.get("prompt")
        if isinstance(raw, list):
            return len(raw)
        if raw is not None:
            return max(1, int(len(str(raw)) / self.router.cfg.chars_per_token))
        parts = prompt_parts(body)
        text = int(len(parts.text) / self.router.cfg.chars_per_token)
        return max(1, text + round(self.media.estimate(parts)))
