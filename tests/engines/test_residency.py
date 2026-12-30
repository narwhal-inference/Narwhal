"""Tests for the residency index, its change history and cached prefix lengths."""

from __future__ import annotations

import threading
from collections.abc import Iterator

import pytest

from narwhal.engines.kv_events import CacheCleared, RemovedBlocks, StoredBlocks
from narwhal.engines.prefix import CacheNamespace, block_identities
from narwhal.engines.residency import Records, ResidencyIndex, cached_prefix_blocks

NAMESPACE = CacheNamespace("m", "t")
TOKENS = (1, 2, 3, 4)
IDS = block_identities(NAMESPACE, TOKENS, 2)


def store(hashes=(11, 12), tokens=TOKENS, size=2, **fields) -> StoredBlocks:
    """Stored event of two blocks of two tokens."""
    return StoredBlocks(tuple(hashes), fields.pop("parent", None), tuple(tokens), size, **fields)


def index(*batches, **options) -> ResidencyIndex:
    """Residency index with one batch of events applied for each sequence."""
    found = ResidencyIndex("m", "t", **options)
    for sequence, events in enumerate(batches):
        found.apply(sequence, events)
    return found


def resident(found: ResidencyIndex) -> list[str]:
    """Resident identities in the snapshot of an index."""
    return [i for group in found.snapshot()["groups"] for i in group["identities"]]


def test_an_index_without_events_is_unknown():
    snapshot = ResidencyIndex("m", "t").snapshot()

    assert (snapshot["known"], snapshot["reason"], snapshot["groups"]) == (
        False,
        "no cache events observed",
        [],
    )


def test_a_complete_history_names_the_stored_blocks():
    snapshot = index([store(kind="full_attention")]).snapshot()

    assert (snapshot["known"], snapshot["sequence"], snapshot["block_size"]) == (True, 0, 2)
    assert snapshot["groups"] == [
        {
            "group": None,
            "kind": "full_attention",
            "sliding_window": None,
            "block_size": 2,
            "identities": [i.hex() for i in IDS],
            "unnamed": 0,
        }
    ]


@pytest.mark.parametrize(
    ("build", "reason"),
    [
        pytest.param(lambda: index(), "history before sequence 2", id="late-start"),
        pytest.param(lambda: index([]), "sequence gap after 0", id="gap"),
    ],
)
def test_missing_history_makes_residency_unknown_until_a_cache_reset(build, reason):
    found = build()
    found.apply(2, [store()])

    assert (found.snapshot()["known"], reason in found.snapshot()["reason"]) == (False, True)
    assert resident(found) == []

    found.apply(3, [CacheCleared(), store()])

    assert (found.snapshot()["known"], found.snapshot()["reason"]) == (True, "cache reset")
    assert resident(found) == [i.hex() for i in IDS]


@pytest.mark.parametrize(
    ("events", "options", "reason"),
    [
        pytest.param(None, {}, "unreadable cache event", id="undecodable"),
        pytest.param([store(), None], {}, "unreadable cache event", id="unreadable-event"),
        pytest.param(
            [store(group=0), store((21,), (1, 2, 3, 4), 4, group=0)],
            {},
            "block size",
            id="block-sizes",
        ),
        pytest.param([store()], {"max_blocks": 1}, "1 resident blocks", id="too-many"),
    ],
)
def test_a_bad_batch_makes_residency_unknown(events, options, reason):
    found = index([], **options)

    found.apply(1, events)

    assert found.snapshot()["known"] is False
    assert reason in found.snapshot()["reason"]


def test_an_old_sequence_is_ignored():
    found = index([store()])

    found.apply(0, [CacheCleared()])

    assert resident(found) == [i.hex() for i in IDS]


def test_an_empty_replay_buffer_starts_a_known_empty_history():
    found = ResidencyIndex("m", "t")

    found.mark_empty()
    empty = found.snapshot()
    found.apply(0, [store()])

    assert (empty["known"], empty["reason"], empty["sequence"]) == (
        True,
        "no cache events published",
        -1,
    )
    assert found.snapshot()["reason"] == "complete event history"


@pytest.mark.parametrize(
    ("events", "unnamed"),
    [
        pytest.param([store(parent=99)], 2, id="unknown-parent"),
        pytest.param([store(medium="CPU")], 0, id="off-gpu"),
    ],
)
def test_blocks_without_a_named_parent_or_off_the_gpu_carry_no_identity(events, unnamed):
    groups = index(events).snapshot()["groups"]

    assert sum(group["unnamed"] for group in groups) == unnamed
    assert resident(index(events)) == []


def test_a_partial_group_takes_names_from_a_complete_group_of_the_same_batch():
    mamba = store((12,), kind="mamba", group=1)

    groups = index([mamba, store(group=0)]).snapshot()["groups"]

    assert groups[1]["identities"] == [IDS[1].hex()]


def test_a_block_stays_resident_until_every_copy_is_removed():
    found = index([store()], [store()], [RemovedBlocks((11, 12))])

    assert resident(found) == [i.hex() for i in IDS]

    found.apply(3, [RemovedBlocks((11, 12), group=None, medium="GPU")])

    assert resident(found) == []


def test_changes_after_lists_the_stored_and_removed_identities_per_batch():
    found = index([store()], [RemovedBlocks((12,), group=5)], [RemovedBlocks((12,))])

    result = found.changes_after(0)

    assert result.sequence == 2
    assert result.changes[0]["groups"] == {}
    assert result.changes[1]["groups"]["None"]["removed"] == [IDS[1].hex()]
    assert found.changes_after(-1).changes[0]["groups"]["None"]["stored"] == [i.hex() for i in IDS]
    assert found.changes_after(2).changes == []


def test_changes_after_is_none_when_the_caller_must_read_a_snapshot():
    found = index([store()], [store((13,), (5, 6))], [CacheCleared()], max_changes=1)

    assert found.changes_after(0) is None
    assert found.changes_after(5) is None
    assert found.changes_after(1).changes[0]["cleared"] is True
    assert index().changes_after(0) is None


@pytest.mark.parametrize(
    ("blocks", "batches", "kept"),
    [
        pytest.param(1, 1_500, 1_000, id="batch-limit"),
        pytest.param(100, 1_000, 100_000 // (2 * 100), id="identity-limit"),
    ],
)
def test_change_history_drops_oldest_batches_past_limits(blocks, batches, kept):
    found = ResidencyIndex("m", "t")
    for sequence in range(batches):
        evicted = RemovedBlocks(tuple(range((sequence - 1) * blocks, sequence * blocks)))
        new = tuple(range(sequence * blocks, (sequence + 1) * blocks))
        found.apply(sequence, [evicted, store(new, (sequence,) * 2 * blocks)])
    first = batches - kept

    assert found.changes_after(first - 1) is not None
    assert found.changes_after(first - 2) is None


def test_a_replaying_index_reports_unknown_and_serves_no_prefix():
    found = index([store()])

    found.set_current(False)

    assert (found.snapshot()["known"], found.snapshot()["reason"]) == (
        False,
        "replaying buffered history",
    )
    assert (found.changes_after(0), found.cached_prefix_blocks(IDS)) == (None, 0)
    found.set_current(True)
    assert found.cached_prefix_blocks([*IDS, b"x"]) == 2


def test_short_pages_publish_as_blocks_of_the_minimum_token_count():
    pages = store((1, 2, 3, 4), (1, 2, 3, 4, 5, 6, 7, 8), size=2)
    found = index([pages], min_block_tokens=4)

    assert found.snapshot()["block_size"] == 4
    assert resident(found) == [
        i.hex() for i in block_identities(NAMESPACE, [1, 2, 3, 4, 5, 6, 7, 8], 4)
    ]

    found.apply(1, [RemovedBlocks((4,))])

    assert len(resident(found)) == 1


def test_an_evicted_page_of_the_minimum_token_count_leaves_the_index():
    tokens = tuple(range(128))
    ids = block_identities(NAMESPACE, tokens, 64)
    found = index([store((1, 2), tokens, size=64, medium="GPU")], min_block_tokens=64)

    found.apply(1, [RemovedBlocks((2,), medium="GPU")])

    assert resident(found) == [ids[0].hex()]
    assert found.changes_after(0).changes[0]["groups"]["None"]["removed"] == [ids[1].hex()]
    assert found.cached_prefix_blocks(ids) == 1


def test_pages_continue_a_run_across_store_events():
    first = store((1,), (1, 2), size=2)
    second = store((2, 3, 4), (3, 4, 5, 6, 7, 8), size=2, parent=1)

    found = index([first, second], min_block_tokens=4)

    assert resident(found) == [
        i.hex() for i in block_identities(NAMESPACE, [1, 2, 3, 4, 5, 6, 7, 8], 4)
    ]


def test_pages_under_an_unknown_parent_stay_unpublished():
    found = index([store((5, 6), (1, 2, 3, 4), size=2, parent=99)], min_block_tokens=4)

    assert found.snapshot()["groups"] == []


def test_too_many_tracked_pages_make_residency_unknown():
    found = index([store((1, 2, 3), (1, 2, 3, 4, 5, 6), size=2)], min_block_tokens=4, max_pages=2)

    assert "2 cache pages" in found.snapshot()["reason"]


@pytest.mark.parametrize(
    ("history", "later", "options", "blocks"),
    [
        pytest.param(
            [[store()], [store()], [store((13,), (5, 6), parent=12)]],
            [RemovedBlocks((11, 12)), store((14,), (7, 8), parent=13)],
            {},
            ((1, 2, 3, 4, 5, 6, 7, 8), 2),
            id="blocks",
        ),
        pytest.param(
            [
                [store((1, 2, 3, 4), (1, 2, 3, 4, 5, 6, 7, 8), size=2)],
                [store((5,), (9, 10), size=2, parent=4)],
            ],
            [store((6,), (11, 12), size=2, parent=5)],
            {"min_block_tokens": 4},
            (tuple(range(1, 13)), 4),
            id="pages",
        ),
    ],
)
def test_a_restored_index_continues_from_the_saved_contents(history, later, options, blocks):
    saved = index(*history, **options)
    restored = ResidencyIndex("m", "t", **options)

    restored.restore(saved.state())
    for found in (saved, restored):
        found.apply(len(history), later)

    assert sorted(resident(restored)) == sorted(resident(saved))
    expected = [i.hex() for i in block_identities(NAMESPACE, *blocks)]
    assert sorted(resident(restored)) == sorted(expected)
    assert (restored.snapshot()["known"], restored.snapshot()["sequence"]) == (True, len(history))
    assert restored.snapshot()["reason"] == f"restored at sequence {len(history) - 1}"


@pytest.mark.parametrize(
    ("edit", "options", "message"),
    [
        pytest.param({"model": "other"}, {}, "another model", id="model"),
        pytest.param({}, {"min_block_tokens": 4}, "another backend", id="backend"),
        pytest.param({}, {"max_blocks": 1}, "more than 1 resident blocks", id="too-many"),
        pytest.param({"sequence": -2}, {}, "-1 or more", id="sequence"),
        pytest.param({"named": [[11, "x"]]}, {}, "wrong type", id="identity"),
        pytest.param({"groups": [[None, None, None, [[11, None, 0]]]]}, {}, "positive", id="zero"),
        pytest.param({"groups": [[None, None]]}, {}, "4- or 5-item lists", id="group-shape"),
    ],
)
def test_restore_refuses_contents_it_cannot_use(edit, options, message):
    found = ResidencyIndex("m", "t", **options)

    with pytest.raises(ValueError, match=message):
        found.restore({**index([store()]).state(), **edit})

    assert found.snapshot()["known"] is False


def test_only_a_known_index_saves_and_only_an_empty_index_restores():
    lost = index([])
    lost.apply(2, [store()])

    assert (ResidencyIndex("m", "t").state(), lost.state()) == (None, None)
    with pytest.raises(ValueError, match="applied cache events"):
        index([store()]).restore(index([store()]).state())


def test_a_reader_waits_only_while_the_saved_contents_are_copied(monkeypatch):
    found = index([store((1, 2, 3, 4), (1, 2, 3, 4, 5, 6, 7, 8), size=2)], min_block_tokens=4)
    building, release = threading.Event(), threading.Event()
    build = Records.__iter__

    def paused(records: Records) -> Iterator[list]:
        building.set()
        release.wait(5)
        return build(records)

    monkeypatch.setattr(Records, "__iter__", paused)
    saved: list[dict | None] = []
    saver = threading.Thread(target=lambda: saved.append(found.state()))
    saver.start()
    building.wait(5)
    reader = threading.Thread(target=found.snapshot)
    reader.start()
    reader.join(1)
    blocked = reader.is_alive()
    release.set()
    saver.join(5)
    reader.join(5)
    restored = ResidencyIndex("m", "t", min_block_tokens=4)
    restored.restore(saved[0])

    assert blocked is False
    assert sorted(resident(restored)) == sorted(resident(found))


A, B, C, D = b"a", b"b", b"c", b"d"


@pytest.mark.parametrize(
    ("groups", "block_size", "count"),
    [
        pytest.param([], 2, 0, id="no-groups"),
        pytest.param([(None, None, {A, B})], 2, 2, id="full"),
        pytest.param([("full_attention", None, {A, C, D})], 2, 1, id="full-gap"),
        pytest.param([("chunked_local", None, {A, B, C, D})], 2, 0, id="unknown-kind"),
        pytest.param([("sliding_window", None, {A})], 2, 0, id="window-without-size"),
        pytest.param([(None, None, {A, B, C}), ("mamba", None, {B})], 2, 2, id="boundary"),
        pytest.param(
            [(None, None, {A, B, C, D}), ("sliding_window", 5, {C, D})], 2, 4, id="window"
        ),
        pytest.param(
            [(None, None, {A, B, C, D}), ("sliding_window", 5, {B, D})], 2, 0, id="window-gap"
        ),
    ],
)
def test_cached_prefix_blocks_applies_each_group_kind_rule(groups, block_size, count):
    assert cached_prefix_blocks(groups, [A, B, C, D], block_size) == count


@pytest.mark.parametrize(
    "draft_kind",
    [
        "mtp",
        "mtp_attention",
        "draft",
        "draft_attention",
        "draft_full_attention",
        "draft_mla_attention",
        "speculative",
        "eagle",
        "eagle3",
    ],
)
def test_cached_prefix_blocks_bounds_prefix_by_draft_group(draft_kind):
    groups = [("full_attention", None, {A, B, C, D}), (draft_kind, None, {A, B})]

    assert cached_prefix_blocks(groups, [A, B, C, D], 2) == 2


def test_target_and_mtp_groups_with_distinct_block_sizes_track_and_reconcile_evictions():
    from narwhal.engines.residency import cached_prefix_tokens

    tokens = (1, 2, 3, 4, 5, 6, 7, 8)
    ids_2 = block_identities(NAMESPACE, tokens, 2)
    ids_4 = block_identities(NAMESPACE, tokens, 4)
    # Reuse identical raw hashes (100, 101) across groups to confirm per-group parent isolation.
    found = index(
        [
            store((100, 101), tokens[:4], size=2, group=0, kind="full_attention"),
            store((100,), tokens[:4], size=4, group=1, kind="mtp"),
        ],
        [
            store((102, 103), tokens[4:], size=2, parent=101, group=0, kind="full_attention"),
            store((101,), tokens[4:], size=4, parent=100, group=1, kind="mtp"),
        ],
    )

    snap = found.snapshot()
    assert snap["known"] is True
    assert {g["group"]: g["block_size"] for g in snap["groups"]} == {0: 2, 1: 4}
    assert found.cached_prefix_tokens({2: ids_2, 4: ids_4}) == 8

    found.apply(2, [RemovedBlocks((101,), group=1, medium="GPU")])
    assert found.snapshot()["known"] is True
    assert found.cached_prefix_tokens({2: ids_2, 4: ids_4}) == 4

    restored = ResidencyIndex("m", "t")
    restored.restore(found.state())
    assert restored.cached_prefix_tokens({2: ids_2, 4: ids_4}) == 4

    assert (
        cached_prefix_tokens(
            [("full_attention", None, 2, set(ids_2[:3])), ("mtp", None, 4, set(ids_4))],
            {2: ids_2, 4: ids_4},
        )
        == 4
    )
    assert (
        cached_prefix_tokens(
            [("mamba", None, 2, {ids_2[1]}), ("mtp", None, 4, set(ids_4))],
            {2: ids_2, 4: ids_4},
        )
        == 4
    )


def test_partial_and_parent_lookups_isolate_distinct_block_sizes():
    tokens = (1, 2, 3, 4)
    ids_2 = block_identities(NAMESPACE, tokens, 2)
    ids_4 = block_identities(NAMESPACE, tokens, 4)

    partial_idx = index(
        [
            store((100,), tokens[:2], size=2, group=0, kind="full_attention"),
            StoredBlocks((100,), None, (), 4, group=1, kind="mtp"),
        ]
    )
    assert partial_idx.cached_prefix_tokens({2: ids_2, 4: ids_4}) == 0

    parent_idx = index(
        [
            store((100, 101), tokens, size=2, group=0, kind="full_attention"),
            store((100,), tokens, size=4, group=1, kind="mtp"),
        ],
        [
            store(
                (101,),
                tokens[2:],
                size=2,
                parent=100,
                group=2,
                kind="sliding_window",
                sliding_window=2,
            ),
        ],
    )
    assert parent_idx.cached_prefix_tokens({2: ids_2, 4: ids_4}) == 4


def test_restore_accepts_legacy_four_item_group_records():
    saved = index([store(group=0, kind="full_attention")]).state()
    saved["groups"] = [row[:4] for row in saved["groups"]]
    restored = ResidencyIndex("m", "t")

    restored.restore(saved)

    assert restored.snapshot()["known"] is True
    assert restored.snapshot()["groups"][0]["block_size"] == 2
    assert restored.cached_prefix_blocks(IDS) == 2


@pytest.mark.parametrize("medium", ["CPU", "CPU_PINNED", "EXTERNAL"])
def test_gpu_to_host_eviction_and_host_removal_track_tiers_independently(medium):
    tokens = (1, 2, 3, 4, 5, 6)
    ids = block_identities(NAMESPACE, tokens, 2)
    found = index(
        [store((11, 12), tokens[:4], size=2, group=0, kind="full_attention", medium="GPU")],
        [
            store(
                (11, 12),
                tokens[:4],
                size=2,
                group=0,
                kind="full_attention",
                medium=medium,
                pool="rack-0",
            ),
            store(
                (13,),
                tokens[4:],
                size=2,
                parent=12,
                group=0,
                kind="full_attention",
                medium=medium,
                pool="rack-0",
            ),
            RemovedBlocks((12,), group=0, medium="GPU"),
        ],
    )

    snap = found.snapshot()
    assert (snap["known"], snap["host_known"]) == (True, True)
    assert snap["groups"][0]["identities"] == [ids[0].hex()]
    assert snap["host_groups"][0]["identities"] == [i.hex() for i in ids]
    assert snap["host_groups"][0]["pool"] == "rack-0"
    assert found.cached_prefix_tiers({2: ids}) == (2, 4)

    found.apply(2, [RemovedBlocks((11, 12, 13), group=0, medium=medium)])
    assert found.cached_prefix_tiers({2: ids}) == (2, 0)
    assert found.snapshot()["groups"][0]["identities"] == [ids[0].hex()]
    assert found.snapshot()["host_groups"][0]["identities"] == []

    found.apply(
        3,
        [
            store((14,), tokens[4:], size=2, group=0, medium="DISK"),
            store((15,), tokens[4:], size=2, group=0, medium="STORAGE"),
        ],
    )
    assert found.snapshot()["host_groups"][0]["identities"] == []


def test_host_block_overflow_invalidates_only_host_tier_without_losing_gpu_residency():
    found = ResidencyIndex("m", "t", max_gpu_blocks=10, max_host_blocks=1)
    found.apply(0, [store((11, 12), TOKENS, size=2, group=0, medium="GPU")])
    found.apply(1, [store((21, 22), TOKENS, size=2, group=0, medium="CPU")])

    snap = found.snapshot()
    assert snap["known"] is True
    assert snap["groups"][0]["identities"] == [i.hex() for i in IDS]
    assert snap["host_known"] is False
    assert "1 resident blocks" in snap["host_reason"]
    assert snap["host_groups"] == []
    assert found.cached_prefix_tiers({2: IDS}) == (4, 0)

    delta = found.changes_after(0)
    assert delta is not None
    assert delta.host_known is False
    assert delta.changes[0]["host_cleared"] is True

    more = (1, 2, 3, 4, 5, 6)
    more_ids = block_identities(NAMESPACE, more, 2)
    found.apply(2, [store((13,), (5, 6), size=2, parent=12, group=0, medium="GPU")])
    assert found.cached_prefix_tiers({2: more_ids}) == (6, 0)


def test_host_page_runs_coalesce_sub_block_pages_and_roundtrip_restore():
    tokens = (1, 2, 3, 4, 5, 6, 7, 8)
    ids_4 = block_identities(NAMESPACE, tokens, 4)
    found = index(
        [store((1, 2, 3, 4), tokens, size=2, medium="CPU_PINNED")],
        min_block_tokens=4,
        host_pool="c2c-rack-1",
    )

    assert found.snapshot()["host_pool"] == "c2c-rack-1"
    assert found.cached_prefix_tiers({4: ids_4}) == (0, 8)

    restored = ResidencyIndex("m", "t", min_block_tokens=4, host_pool="c2c-rack-1")
    restored.restore(found.state())
    assert restored.cached_prefix_tiers({4: ids_4}) == (0, 8)

    restored.apply(1, [RemovedBlocks((4,), medium="CPU_PINNED")])
    assert restored.cached_prefix_tiers({4: ids_4}) == (0, 4)


def test_host_page_runs_coarsen_after_cache_cleared_when_host_unknown():
    tokens = (1, 2, 3, 4, 5, 6, 7, 8)
    ids_4 = block_identities(NAMESPACE, tokens, 4)
    found = ResidencyIndex("m", "t", min_block_tokens=4, max_host_pages=1)
    found.apply(0, [store((1, 2), tokens[:4], size=2, medium="CPU")])
    assert found.snapshot()["host_known"] is False

    found.max_host_pages = 10
    found.apply(1, [CacheCleared(), store((10, 11), tokens[:4], size=2, medium="CPU")])
    found.apply(2, [store((12, 13), tokens[4:], size=2, parent=11, medium="CPU")])
    snap = found.snapshot()
    assert snap["host_known"] is True
    assert snap["host_block_size"] == 4
    assert found.cached_prefix_tiers({4: ids_4}) == (0, 8)


def test_restore_rejects_corrupt_host_pages_atomically_and_validates_host_known():
    tokens = (1, 2, 3, 4)
    source = index([store((1, 2), tokens, size=2, medium="GPU")], min_block_tokens=4)
    saved = source.state()
    assert saved is not None

    legacy = {k: v for k, v in saved.items() if not k.startswith("host_")}
    legacy_restored = ResidencyIndex("m", "t", min_block_tokens=4)
    legacy_restored.restore(legacy)
    assert legacy_restored.snapshot()["known"] is True
    assert legacy_restored.snapshot()["host_known"] is True

    bad_known = {**saved, "host_known": "false"}
    with pytest.raises(ValueError, match="host_known"):
        ResidencyIndex("m", "t", min_block_tokens=4).restore(bad_known)

    bad_pages = {**saved, "host_pages": [["corrupt"]]}
    target = ResidencyIndex("m", "t", min_block_tokens=4)
    with pytest.raises(ValueError, match="pages"):
        target.restore(bad_pages)
    assert target.sequence is None
    assert target._runs is not None
    assert len(target._runs) == 0


def test_host_group_pool_mismatch_and_cross_block_size_isolation():
    found = ResidencyIndex("m", "t")
    found.apply(0, [store((11,), (1, 2), size=2, group=0, medium="CPU", pool=None)])
    found.apply(1, [store((12,), (3, 4), size=2, group=0, medium="EXTERNAL", pool="rack-a")])
    assert found.snapshot()["known"] is True
    assert found.snapshot()["host_known"] is False
    assert "pool" in found.snapshot()["host_reason"]

    isolated = ResidencyIndex("m", "t")
    isolated.apply(
        0,
        [
            store((100, 101), (1, 2, 3, 4), size=2, group=0, medium="CPU"),
            store((100,), (1, 2, 3, 4), size=4, group=1, medium="CPU"),
        ],
    )
    isolated.apply(
        1,
        [
            store(
                (200,),
                (5, 6, 7, 8),
                size=4,
                parent=100,
                group=1,
                medium="CPU",
            )
        ],
    )
    ids_4 = block_identities(NAMESPACE, (1, 2, 3, 4, 5, 6, 7, 8), 4)
    ids_2 = block_identities(NAMESPACE, (1, 2, 3, 4), 2)
    assert isolated.cached_prefix_tiers({2: ids_2, 4: ids_4}) == (0, 4)
    snap = isolated.snapshot()
    by_group = {row["group"]: set(row["identities"]) for row in snap["host_groups"]}
    assert ids_4[1].hex() in by_group[1]
    assert ids_2[0].hex() in by_group[0]
