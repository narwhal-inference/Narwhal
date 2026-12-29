"""Per-engine KV handoff deadlines and first-token timeouts."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .router.routing import NarwhalRouter


def handoff_bound(router: NarwhalRouter, iid: str) -> float | None:
    """Return seconds after prefill within which decode must claim `iid`'s KV cache, or None."""
    lease = router.kv_leases.get(iid)
    return None if lease is None else router.engines.kv.handoff_bound(lease)


def first_token_limit(router: NarwhalRouter, iid: str, *, seat_wait_s: float = 0.0) -> float:
    """Return the decode first-token timeout including lent prefill and seat wait, or 0."""
    limit = router.cfg.first_token_timeout_s
    if not limit:
        return limit
    return limit + router.monitor.lent_prefill_s(iid) + seat_wait_s


def snapshot(router: NarwhalRouter) -> dict[str, Any]:
    """Return a per-engine snapshot of KV lease, renewal margin, and handoff bound."""
    rows: dict[str, Any] = {}
    for iid in sorted(router.monitor.instances):
        lease = router.kv_leases.get(iid)
        bound = handoff_bound(router, iid)
        rows[iid] = {
            "kv_lease_s": lease,
            "renewal_s": None if lease is None or bound is None else int(lease - bound),
            "bound_s": bound,
        }
    return rows
