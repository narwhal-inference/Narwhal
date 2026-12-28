"""Tests for the drain, readmit, join, remove and reset actions and their outcomes."""

from __future__ import annotations

import httpx
import pytest

from narwhal.fleet.actions import (
    accept_build,
    drain,
    engine_builds,
    join,
    join_engine,
    join_pair,
    leave_engine,
    perform,
    promote_build,
    readmit,
    remove,
    reset,
    resolve,
    router_error,
    validate_entry,
    withdraw_build,
)

from .conftest import HOLDER

DRAIN = "/narwhal/lifecycle/drain"
READMIT = "/narwhal/lifecycle/readmit"
JOIN = "/narwhal/engines"


def outcomes(document):
    """Action, engine and outcome of each change."""
    return [(c["action"], c["engine"], c["outcome"]) for c in document["changes"]]


@pytest.mark.anyio
async def test_drain_sends_one_drain_per_engine_that_keeps_the_process(fleet, client):
    done = await drain(client, ["p0", "d0"], deadline_s=120.0, wait=False, timeout_s=1.0)

    assert (done["outcome"], done["router"], done["error"]) == ("ok", HOLDER, None)
    assert [body for _, body, _ in fleet.sent] == [
        {"engines": ["p0"], "restart": False, "deadline_s": 120.0},
        {"engines": ["d0"], "restart": False, "deadline_s": 120.0},
    ]
    change = done["changes"][1]
    assert (change["before"]["state"], change["after"]["state"]) == ("active", "drained")


@pytest.mark.anyio
async def test_drain_stops_at_the_first_refusal_and_names_the_fleets_engines(fleet, client):
    fleet.answers[DRAIN, "n9"] = (409, {"error": "unknown engine n9"})

    done = await drain(client, ["n9", "d0"], deadline_s=None, wait=False, timeout_s=1.0)

    assert outcomes(done) == [("drain", "n9", "refused"), ("drain", "d0", "not_sent")]
    assert done["outcome"] == "refused"
    assert "unknown engine n9" in done["error"]
    assert "p0, d0" in done["error"]
    assert [body for _, body, _ in fleet.sent] == [{"engines": ["n9"], "restart": False}]


@pytest.mark.parametrize(
    ("answer", "cause"),
    [
        ((503, {"router": {"controls_fleet": False}, "error": "standby"}), "run the command again"),
        ((503, {"router": {"controls_fleet": True}, "error": "capture failed"}), "capture failed"),
    ],
    ids=["lost-the-lease", "capture-failed"],
)
@pytest.mark.anyio
async def test_a_503_names_a_lost_lease_apart_from_the_routers_own_refusal(
    fleet, client, answer, cause
):
    fleet.answers[DRAIN, "d0"] = answer

    done = await drain(client, ["d0"], deadline_s=None, wait=False, timeout_s=1.0)

    assert done["outcome"] == "refused"
    assert cause in done["changes"][0]["error"]


@pytest.mark.parametrize(
    ("urls", "outage", "router"),
    [
        ((), lambda f: setattr(f, "holder", None), None),
        ((HOLDER,), lambda f: f.down.add(HOLDER), HOLDER),
    ],
    ids=["no-holder", "holder-unreachable"],
)
@pytest.mark.anyio
async def test_a_drain_that_reaches_no_holder_fails_and_sends_nothing(fleet, urls, outage, router):
    outage(fleet)

    done = await drain(fleet.client(*urls), ["d0"], deadline_s=None, wait=False, timeout_s=0.02)

    assert (done["outcome"], done["changes"][0]["router"]) == ("failed", router)
    assert fleet.sent == []


@pytest.mark.parametrize(
    ("reached", "outcome", "cause"),
    [
        ("drained", "ok", None),
        ("deadline_exceeded", "degraded", "passed its drain deadline"),
        ("draining", "failed", "was draining after"),
    ],
)
@pytest.mark.anyio
async def test_drain_with_wait_follows_each_engine_until_it_is_drained(
    fleet, client, reached, outcome, cause
):
    fleet.drains_to = reached

    done = await drain(client, ["d0"], deadline_s=None, wait=True, timeout_s=0.02)

    change = done["changes"][0]
    assert (change["outcome"], change["waited"]["state"]) == (outcome, reached)
    assert cause is None or cause in change["error"]


@pytest.mark.anyio
async def test_drain_wave_starts_a_new_wave_and_sends_wave_true_with_deadline(fleet, client):
    done = await perform(
        "drain",
        client,
        wave=True,
        deadline_s=600.0,
        wait=False,
        timeout_s=1.0,
        env={},
    )

    assert (done["outcome"], done["router"], done["wave"], done["error"]) == (
        "ok",
        HOLDER,
        True,
        None,
    )
    assert [body for _, body, _ in fleet.sent] == [{"wave": True, "deadline_s": 600.0}]
    assert outcomes(done) == [("drain", "d0", "ok"), ("drain", "p0", "ok")]
    assert done["changes"][0]["after"]["state"] == "drained"


@pytest.mark.anyio
async def test_drain_wave_confirms_a_router_started_wave_so_readmit_can_complete_it(fleet, client):
    fleet.wave("p0", "d0", state="blocked")

    drained = await drain(client, [], wave=True, deadline_s=300.0, wait=False, timeout_s=1.0)
    readmitted = await readmit(client, ["p0", "d0"], timeout_s=1.0)

    assert outcomes(drained) == [("drain", "d0", "ok"), ("drain", "p0", "ok")]
    assert (
        drained["changes"][0]["before"]["state"],
        drained["changes"][0]["after"]["state"],
    ) == ("blocked", "drained")
    assert outcomes(readmitted) == [("readmit", "d0", "ok"), ("readmit", "p0", "ok")]
    assert [body for _, body, _ in fleet.sent] == [
        {"wave": True, "deadline_s": 300.0},
        {"wave": True, "engines": ["d0", "p0"]},
    ]


@pytest.mark.anyio
async def test_drain_wave_rejects_engine_ids_without_sending(fleet, client):
    with pytest.raises(ValueError, match="no engine"):
        await drain(client, ["p0"], wave=True, deadline_s=None, wait=False, timeout_s=1.0)

    assert fleet.sent == []


@pytest.mark.parametrize(
    ("polls", "reached", "outcome", "cause"),
    [
        (2, "drained", "ok", None),
        (1, "deadline_exceeded", "degraded", "passed its drain deadline"),
        (10, "draining", "failed", "was draining after"),
    ],
    ids=["ready-to-stop", "deadline-exceeded", "timeout"],
)
@pytest.mark.anyio
async def test_drain_wave_with_wait_polls_until_ready_to_stop_or_deadline_exceeded(
    fleet, client, polls, reached, outcome, cause
):
    fleet.wave_polls = polls
    fleet.drains_to = reached

    done = await drain(
        client,
        [],
        wave=True,
        deadline_s=30.0,
        wait=True,
        timeout_s=0.03,
        poll_s=0.005,
    )

    assert done["outcome"] == outcome
    assert cause is None or cause in (done["error"] or "")


@pytest.mark.parametrize("late_state", ["deadline_exceeded", "blocked"])
@pytest.mark.anyio
async def test_drain_wave_mixed_drained_and_late_engine_is_degraded(fleet, client, late_state):
    from .conftest import STANDBY, TOKEN

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/narwhal/lifecycle/drain":
            fleet.wave("p0", "d0", state="draining")
            fleet.set("p0", state="drained", wave_id="w1")
            fleet.set("d0", state=late_state, error="still busy", wave_id="w1")
            return httpx.Response(200, json=fleet.lifecycle)
        return fleet.handle(request)

    from narwhal.fleet.routers import RouterClient

    tracked = RouterClient(
        [HOLDER, STANDBY],
        timeout_s=1.0,
        transport=httpx.MockTransport(handle),
        headers={"Authorization": f"Bearer {TOKEN}"},
        retry_s=0,
    )
    done = await drain(
        tracked, [], wave=True, deadline_s=30.0, wait=True, timeout_s=0.1, poll_s=0.005
    )

    assert done["outcome"] == "degraded"
    by_engine = {row["engine"]: row["outcome"] for row in done["changes"]}
    assert by_engine == {"d0": "degraded", "p0": "ok"}


@pytest.mark.anyio
async def test_drain_wave_recovers_members_when_initial_view_fails(fleet, client):
    from narwhal.fleet.routers import RouterClient

    from .conftest import STANDBY, TOKEN

    failed_once = False

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal failed_once
        if not failed_once and request.method == "GET" and request.url.path == "/narwhal/engines":
            failed_once = True
            return httpx.Response(500, json={"error": "reloading"})
        if request.method == "POST" and request.url.path == "/narwhal/lifecycle/drain":
            fleet.wave("p0", "d0", state="deadline_exceeded")
            fleet.set("d0", state="deadline_exceeded", error="still busy", wave_id="w1")
            return httpx.Response(200, json=fleet.lifecycle)
        return fleet.handle(request)

    tracked = RouterClient(
        [HOLDER, STANDBY],
        timeout_s=1.0,
        transport=httpx.MockTransport(handle),
        headers={"Authorization": f"Bearer {TOKEN}"},
        retry_s=0,
    )
    done = await drain(
        tracked, [], wave=True, deadline_s=30.0, wait=True, timeout_s=0.1, poll_s=0.005
    )

    assert done["outcome"] == "degraded"
    assert sorted(row["engine"] for row in done["changes"]) == ["d0", "p0"]


@pytest.mark.anyio
async def test_drain_wave_refused_with_409_and_503(fleet, client):
    fleet.answers[("/narwhal/lifecycle/drain", "wave")] = (409, {"error": "already draining"})
    refused = await drain(client, [], wave=True, deadline_s=None, wait=False, timeout_s=1.0)
    assert refused["outcome"] == "refused"
    assert "already draining" in (refused["error"] or "")

    fleet.answers[("/narwhal/lifecycle/drain", "wave")] = (503, {"error": "standby"})
    lost = await drain(client, [], wave=True, deadline_s=None, wait=False, timeout_s=1.0)
    assert lost["outcome"] == "refused"
    assert "no longer controls the fleet" in (lost["error"] or "")


@pytest.mark.anyio
async def test_readmit_sends_one_readmission_per_engine(fleet, client):
    fleet.set("p0", state="drained")
    fleet.set("d0", state="blocked")

    done = await readmit(client, ["p0", "d0"], timeout_s=1.0)

    assert outcomes(done) == [("readmit", "p0", "ok"), ("readmit", "d0", "ok")]
    assert [body for _, body, _ in fleet.sent] == [{"engines": ["p0"]}, {"engines": ["d0"]}]


@pytest.mark.anyio
async def test_readmit_returns_a_held_wave_as_one_set_then_the_other_engines(fleet, client):
    fleet.wave("d0", "d1")
    fleet.set("p0", state="drained")

    done = await readmit(client, ["d1", "p0", "d0"], timeout_s=1.0)

    assert [body for _, body, _ in fleet.sent] == [
        {"wave": True, "engines": ["d0", "d1"]},
        {"engines": ["p0"]},
    ]
    assert outcomes(done) == [
        ("readmit", "d0", "ok"),
        ("readmit", "d1", "ok"),
        ("readmit", "p0", "ok"),
    ]


@pytest.mark.anyio
async def test_readmit_of_part_of_a_held_wave_sends_nothing_and_names_the_rest(fleet, client):
    fleet.wave("d0", "d1", "d2")

    done = await readmit(client, ["d1", "p0"], timeout_s=1.0)

    assert outcomes(done) == [("readmit", "d1", "refused"), ("readmit", "p0", "not_sent")]
    assert "d0, d2" in done["error"]
    assert fleet.sent == []


@pytest.mark.anyio
async def test_a_refused_wave_gives_each_member_its_own_reason(fleet, client):
    fleet.wave("d0", "d1")
    fleet.answers[READMIT, "d0"] = (
        409,
        {"engines": {"d0": {"error": "health"}, "d1": {"error": "attestation"}}},
    )

    done = await readmit(client, ["d0", "d1"], timeout_s=1.0)

    assert [(c["engine"], c["error"]) for c in done["changes"]] == [
        ("d0", "health"),
        ("d1", "attestation"),
    ]


@pytest.mark.anyio
async def test_join_resolves_configured_engine_and_records_member(fleet, client, configured):
    configured.append(
        {
            "iid": "d1",
            "url": "${NODE_2_URL}",
            "attestation_url": "${NODE_2_ATTESTATION_URL}",
            "role": "decode",
        }
    )

    done = await perform(
        "join",
        client,
        engines=["d1"],
        fleet_engines=configured,
        timeout_s=1.0,
        env={
            "NODE_2_URL": "http://n2:8000/",
            "NODE_2_ATTESTATION_URL": "http://n2:8010/v1/attestation",
        },
    )

    assert outcomes(done) == [("join", "d1", "ok")]
    assert (done["outcome"], done["router"], done["error"]) == ("ok", HOLDER, None)
    assert fleet.sent[0][:2] == (
        JOIN,
        {
            "iid": "d1",
            "url": "http://n2:8000",
            "attestation_url": "http://n2:8010/v1/attestation",
            "role": "decode",
        },
    )
    change = done["changes"][0]
    assert change["before"] is None
    assert change["after"]["engine"] == "d1"


@pytest.mark.anyio
async def test_join_from_entry_sends_entry_without_fleet_file(fleet, client):
    entry = {
        "iid": "d1",
        "url": "http://n2:8000",
        "attestation_url": "http://n2:8010/v1/attestation",
        "role": "decode",
    }

    done = await perform("join", client, entry=entry, timeout_s=1.0, env={})

    assert outcomes(done) == [("join", "d1", "ok")]
    assert fleet.sent[0][:2] == (JOIN, entry)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            {
                "error": "validation failed",
                "join": {
                    "iid": "d1",
                    "joined": False,
                    "checks": ["health"],
                    "failures": ["attestation mismatch", "consume p0->d1"],
                },
            },
            "validation failed; failed checks: attestation mismatch, consume p0->d1",
        ),
        (
            {
                "error": "attestation mismatch; consume p0->d1",
                "join": {
                    "iid": "d1",
                    "joined": False,
                    "checks": ["health"],
                    "failures": ["attestation mismatch", "consume p0->d1"],
                },
            },
            "failed checks: attestation mismatch, consume p0->d1",
        ),
    ],
    ids=["reason-and-failures", "deduplicated-failures"],
)
@pytest.mark.anyio
async def test_join_refusal_reports_reason_and_failed_checks(fleet, client, body, expected):
    fleet.answers[JOIN, "d1"] = (409, body)

    done = await join(client, {"iid": "d1", "url": "http://n2:8000"}, timeout_s=1.0)

    assert (done["outcome"], done["router"]) == ("refused", HOLDER)
    assert done["changes"][0]["error"] == expected


@pytest.mark.parametrize(
    ("kwargs", "cause"),
    [
        ({"engines": ["n9"]}, "no engine n9"),
        ({"entry": {"iid": "d1", "url": "${NODE_2_URL}"}}, r"url \$\{NODE_2_URL\}"),
        (
            {
                "entry": {"iid": "d1", "url": "${NARWHAL_ROUTER_TOKEN}"},
                "env": {"NARWHAL_ROUTER_TOKEN": "http://secret-token:8000"},
            },
            "credential",
        ),
        ({"entry": {"iid": "d1"}}, "missing 'url'"),
        ({"entry": {"iid": "d1", "url": "http://n2:8000", "extra": 1}}, "unknown"),
        ({"entry": {"iid": "d1", "url": "http://n2:8000", "role": "worker"}}, "role"),
        ({"entry": {"iid": "d 1", "url": "http://n2:8000"}}, "iid"),
        ({"engines": ["d0"], "entry": {"iid": "d0", "url": "http://d0:8000"}}, "not both"),
        ({}, "one engine ID"),
    ],
    ids=[
        "missing-engine",
        "unresolved-url",
        "credential-url",
        "missing-url",
        "unknown-key",
        "bad-role",
        "bad-iid",
        "both",
        "neither",
    ],
)
@pytest.mark.anyio
async def test_join_rejects_invalid_engine_or_entry_without_sending(
    fleet, client, configured, kwargs, cause
):
    options = {"fleet_engines": configured, "env": {}, **kwargs}

    with pytest.raises(ValueError, match=cause) as raised:
        await perform("join", client, timeout_s=1.0, **options)

    assert "secret-token" not in str(raised.value)
    assert fleet.sent == []


def test_join_never_echoes_non_url_environment_value_on_error():
    with pytest.raises(ValueError, match=r"\$\{NODE_2_URL\}") as raised:
        validate_entry({"iid": "d1", "url": "${NODE_2_URL}"}, {"NODE_2_URL": "opaque-secret-value"})

    assert "opaque-secret-value" not in str(raised.value)


@pytest.mark.parametrize(
    ("state", "action", "outcome"),
    [
        ({"state": "drained"}, "readmit", "ok"),
        ({"state": "blocked"}, "readmit", "ok"),
        ({"state": "draining"}, "none", "degraded"),
        ({"state": "deadline_exceeded"}, "none", "degraded"),
        ({"state": "validating"}, "none", "degraded"),
        (None, "none", "degraded"),
    ],
    ids=["drained", "blocked", "draining", "deadline-exceeded", "validating", "ejected"],
)
@pytest.mark.anyio
async def test_reset_readmits_what_it_may_and_leaves_the_rest_to_the_router(
    fleet, client, configured, state, action, outcome
):
    if state is None:
        fleet.state["ejected"].append("d0")
    else:
        fleet.set("d0", **state)

    done = await reset(client, configured, timeout_s=1.0, env={})

    assert outcomes(done) == [(action, "d0", outcome)]
    assert done["outcome"] == outcome


@pytest.mark.anyio
async def test_reset_joins_a_missing_engine_and_leaves_a_member_the_file_does_not_name(
    fleet, client, configured
):
    fleet.set("x9", state="active")
    configured.append({"iid": "d1", "url": "${NODE_2_URL}", "role": "decode"})

    done = await reset(client, configured, timeout_s=1.0, env={"NODE_2_URL": "http://n2:8000"})

    assert outcomes(done) == [("none", "x9", "ok"), ("join", "d1", "ok")]
    assert fleet.sent[0][1] == {"iid": "d1", "url": "http://n2:8000", "role": "decode"}
    assert (done["outcome"], done["differences"]) == ("ok", [])


@pytest.mark.anyio
async def test_reset_refuses_an_endpoint_that_does_not_resolve_and_never_sends_it(
    fleet, client, configured
):
    configured.append({"iid": "d1", "url": "${NODE_2_URL}"})

    done = await reset(client, configured, timeout_s=1.0, env={})

    assert outcomes(done) == [("join", "d1", "refused")]
    assert "NODE_2_URL" in done["error"]
    assert fleet.sent == []


@pytest.mark.parametrize(
    ("state", "sent", "outcome"),
    [("drained", [{"wave": True, "engines": ["d0", "x9"]}], "ok"), ("draining", [], "degraded")],
    ids=["every-member-drained", "a-member-draining"],
)
@pytest.mark.anyio
async def test_reset_readmits_a_held_wave_once_every_member_is_drained(
    fleet, client, configured, state, sent, outcome
):
    fleet.wave("d0")
    fleet.wave("x9", state=state)

    done = await reset(client, configured, timeout_s=1.0, env={})

    assert [body for _, body, _ in fleet.sent] == sent
    assert done["outcome"] == outcome


@pytest.mark.anyio
async def test_a_reset_that_leaves_a_difference_is_degraded(fleet, client, configured):
    fleet.set("d0", state="drained")
    fleet.answers[READMIT, "d0"] = (200, {})

    done = await reset(client, configured, timeout_s=1.0, env={})

    assert done["outcome"] == "degraded"
    assert done["differences"] == [{"engine": "d0", "difference": "drained", "error": None}]


@pytest.mark.anyio
async def test_perform_reports_a_failed_read_as_a_failed_action(fleet, client, configured):
    fleet.down.update(fleet.urls)

    done = await perform("reset", client, fleet_engines=configured, timeout_s=1.0, env={})

    assert (done["outcome"], done["router"], done["changes"]) == ("failed", None, [])
    assert "no router answered" in done["error"]


@pytest.mark.parametrize(
    ("verb", "cause"), [("reset", "fleet file"), ("restart", "restart")], ids=["no-file", "unknown"]
)
@pytest.mark.anyio
async def test_perform_refuses_a_verb_it_cannot_run(client, verb, cause):
    with pytest.raises(ValueError, match=cause):
        await perform(verb, client, timeout_s=1.0, env={})


@pytest.mark.parametrize(
    ("body", "named"),
    [
        ({"error": {"message": "fenced", "reason": "lease"}}, ["fenced", "lease"]),
        ({"error": "busy"}, ["busy"]),
        ({"engines": {"d0": {"error": "health", "checks": ["attestation"]}}}, ["health", "attest"]),
        ({"join": {"failures": ["model identity"]}}, ["model identity"]),
        ({"detail": [{"loc": ["engines"]}]}, ["engines"]),
        ({}, ["HTTP 409"]),
    ],
    ids=["refusal", "error", "engine-checks", "join-failures", "detail", "empty"],
)
def test_router_error_names_the_routers_own_reason(body, named):
    reason = router_error(httpx.Response(409, json=body), "d0")

    assert all(part in reason for part in named)


@pytest.mark.parametrize(
    ("url", "env", "resolved"),
    [
        ("http://n2:8000", {}, "http://n2:8000"),
        ("${NODE_2_URL}", {"NODE_2_URL": "http://n2:8000"}, "http://n2:8000"),
    ],
    ids=["literal", "reference"],
)
def test_resolve_replaces_a_reference_with_its_variable(url, env, resolved):
    assert resolve({"iid": "d1", "url": url}, env)["url"] == resolved


@pytest.mark.parametrize(
    "env", [{}, {"NODE_2_URL": " "}, {"NODE_2_URL": "${OTHER}"}], ids=["unset", "blank", "nested"]
)
def test_resolve_refuses_a_reference_without_a_usable_value(env):
    with pytest.raises(ValueError, match=r"attestation_url \$\{NODE_2_URL\}"):
        resolve({"iid": "d1", "attestation_url": "${NODE_2_URL}"}, env)


@pytest.mark.anyio
async def test_build_and_membership_actions_drive_a_two_build_rollout(fleet, client):
    fleet.leave_polls = 2
    accepted = await accept_build(client, {"engine_version": "0.2"}, ["p0", "d0"], timeout_s=1.0)
    current_builds = await engine_builds(client, 1e9)
    left_p0 = await leave_engine(client, "p0", deadline_s=30.0, wait=True, timeout_s=1.0, poll_s=0)
    fleet.leave_polls = 0
    left_d0 = await leave_engine(client, "d0", deadline_s=30.0, wait=True, timeout_s=1.0, poll_s=0)
    paired = await join_pair(
        client,
        {"iid": "p0", "url": "http://p0:8000", "attestation_url": "http://p0:9000/v1/attestation"},
        {"iid": "d0", "url": "http://d0:8000", "attestation_url": "http://d0:9000/v1/attestation"},
        timeout_s=1.0,
    )
    joined = await join_engine(
        client,
        {
            "iid": "d1",
            "url": "http://d1:8000",
            "attestation_url": "http://d1:9000/v1/attestation",
            "role": "decode",
        },
        timeout_s=1.0,
    )
    promoted = await promote_build(client, timeout_s=1.0)
    withdrawn = await withdraw_build(client, timeout_s=1.0)

    assert accepted["outcome"] == "ok"
    assert current_builds["next"]["engines"] == ["p0", "d0"]
    assert (left_p0["outcome"], left_d0["outcome"]) == ("ok", "ok")
    assert (paired["outcome"], joined["outcome"]) == ("ok", "ok")
    assert (promoted["outcome"], withdrawn["outcome"]) == ("ok", "ok")


@pytest.mark.anyio
async def test_pair_join_refusal_reports_per_engine_failures(fleet, client):
    fleet.answers["POST", "/narwhal/engine-builds/pair"] = (
        409,
        {
            "error": "fabric check failed",
            "pair": [
                {"iid": "p0", "joined": False, "checks": ["health"], "failures": ["fabric p0->d0"]},
                {"iid": "d0", "joined": False, "checks": ["health"], "failures": ["fabric p0->d0"]},
            ],
        },
    )

    paired = await join_pair(
        client,
        {"iid": "p0", "url": "http://p0:8000"},
        {"iid": "d0", "url": "http://d0:8000"},
        timeout_s=1.0,
    )

    assert paired["outcome"] == "refused"
    assert "fabric p0->d0" in paired["error"]


@pytest.mark.anyio
async def test_leave_engine_returns_refusal_without_polling_when_delete_is_rejected(fleet, client):
    fleet.answers["/narwhal/engines/p0", "p0"] = (
        409,
        {"error": {"message": "cannot remove last prefill engine", "reason": "last_prefill"}},
    )
    fleet.answers["/narwhal/engines/z9", "z9"] = (
        404,
        {"error": {"message": "unknown engine: z9", "reason": "unknown_engine"}},
    )

    refused_409 = await leave_engine(client, "p0", wait=True, timeout_s=5.0, poll_s=2.0)
    refused_404 = await leave_engine(client, "z9", wait=True, timeout_s=5.0, poll_s=2.0)

    assert (refused_409["outcome"], refused_409["status"]) == ("refused", 409)
    assert "last prefill" in (refused_409["error"] or "")
    assert (refused_404["outcome"], refused_404["status"]) == ("refused", 404)
    assert "unknown engine" in (refused_404["error"] or "")


@pytest.mark.anyio
async def test_remove_sends_delete_with_deadline_and_marks_left_and_fleet_membership(
    fleet, client, configured
):
    queries: list[str] = []
    handle = fleet.handle

    def capture(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            queries.append(request.url.query.decode())
        return handle(request)

    tracked = router_client(capture)
    fleet.set("x9", state="active")

    done = await perform(
        "remove",
        tracked,
        engines=["d0"],
        fleet_engines=configured,
        deadline_s=120.0,
        timeout_s=1.0,
        env={},
    )
    extra = await remove(
        tracked,
        ["x9"],
        fleet_engines=configured,
        deadline_s=None,
        wait=False,
        timeout_s=1.0,
    )

    assert outcomes(done) == [("remove", "d0", "ok")]
    assert (done["outcome"], done["router"], done["error"]) == ("ok", HOLDER, None)
    assert queries == ["deadline_s=120", ""]
    change = done["changes"][0]
    assert (change["left"], change["in_fleet_file"]) == (True, True)
    assert (change["before"]["state"], change["after"]) == ("active", None)
    assert (extra["changes"][0]["left"], extra["changes"][0]["in_fleet_file"]) == (True, False)


def router_client(handler):
    """Router client backed by a custom transport handler."""
    from narwhal.fleet.routers import RouterClient

    from .conftest import STANDBY, TOKEN

    return RouterClient(
        [HOLDER, STANDBY],
        timeout_s=1.0,
        transport=httpx.MockTransport(handler),
        headers={"Authorization": f"Bearer {TOKEN}"},
        retry_s=0,
    )


@pytest.mark.anyio
async def test_remove_accepted_with_202_without_wait_is_ok_and_still_leaving(
    fleet, client, configured
):
    fleet.leave_polls = 2

    done = await remove(
        client,
        ["d0"],
        fleet_engines=configured,
        deadline_s=None,
        wait=False,
        timeout_s=1.0,
    )

    change = done["changes"][0]
    assert (done["outcome"], change["status"]) == ("ok", 202)
    assert (change["left"], change["reason"], change["in_fleet_file"]) == (False, "leaving", True)


@pytest.mark.parametrize(
    ("iid", "setup", "outcome", "router", "expected", "forbidden"),
    [
        (
            "n9",
            lambda f: f.answers.__setitem__(
                ("/narwhal/engines/n9", "n9"), (404, {"error": "unknown engine: n9"})
            ),
            "refused",
            HOLDER,
            ["unknown engine: n9", "p0, d0"],
            None,
        ),
        (
            "p0",
            lambda f: f.answers.__setitem__(
                ("/narwhal/engines/p0", "p0"),
                (
                    409,
                    {
                        "error": "leaving would keep 1 engine(s), fewer than "
                        "min_prefill + min_decode = 2"
                    },
                ),
            ),
            "refused",
            HOLDER,
            ["min_prefill + min_decode = 2"],
            None,
        ),
        (
            "d0",
            lambda f: f.answers.__setitem__(
                ("/narwhal/engines/d0", "d0"),
                (
                    503,
                    {
                        "generation": 1,
                        "engines": [],
                        "leaving": [],
                        "error": "this router does not control the fleet",
                    },
                ),
            ),
            "failed",
            HOLDER,
            ["no longer controls the fleet", "run the command again"],
            None,
        ),
        (
            "d0",
            lambda f: f.answers.__setitem__(
                ("/narwhal/engines/d0", "d0"),
                (
                    503,
                    {
                        "generation": 1,
                        "engines": [],
                        "leaving": ["d0"],
                        "error": "router control was fenced during the leave",
                    },
                ),
            ),
            "failed",
            HOLDER,
            ["no longer controls the fleet", "run the command again"],
            None,
        ),
        (
            "d0",
            lambda f: f.answers.__setitem__(
                ("/narwhal/engines/d0", "d0"),
                (
                    503,
                    {
                        "generation": 1,
                        "engines": [],
                        "leaving": ["d0"],
                        "error": "process identity unreadable: ConnectError",
                    },
                ),
            ),
            "failed",
            HOLDER,
            ["process identity unreadable: ConnectError"],
            "no longer controls the fleet",
        ),
        (
            "d0",
            lambda f: setattr(f, "holder", None),
            "failed",
            None,
            ["no router controls the fleet"],
            None,
        ),
        (
            "d0",
            lambda f: f.answers.__setitem__(
                ("/narwhal/engines/d0", "d0"), httpx.ReadError("connection reset")
            ),
            "failed",
            HOLDER,
            ["ReadError"],
            None,
        ),
    ],
    ids=[
        "404-unknown",
        "409-floor",
        "503-not-controlling",
        "503-fenced",
        "503-blocked-still-controlling",
        "no-holder",
        "transport",
    ],
)
@pytest.mark.anyio
async def test_remove_maps_refusals_503_and_missing_controller(
    fleet, client, iid, setup, outcome, router, expected, forbidden
):
    setup(fleet)

    done = await remove(client, [iid], deadline_s=None, wait=False, timeout_s=0.02)

    change = done["changes"][0]
    assert (done["outcome"], change["router"], change["left"]) == (outcome, router, False)
    assert all(part in (done["error"] or "") for part in expected)
    assert forbidden is None or forbidden not in (done["error"] or "")


@pytest.mark.parametrize("engines", [[], ["p0", "d0"], ["."], [".."], ["a/b"], ["n1:0"]])
@pytest.mark.anyio
async def test_remove_rejects_invalid_engine_ids_before_sending(fleet, client, engines):
    with pytest.raises(ValueError, match=r"remove takes one engine ID|engine ID must hold"):
        await remove(client, engines, deadline_s=None, wait=False, timeout_s=1.0)

    assert fleet.sent == []


@pytest.mark.anyio
async def test_remove_does_not_mark_non_json_200_as_left(fleet, client):
    fleet.answers[("/narwhal/engines/d0", "d0")] = (200, "not-json")

    done = await remove(client, ["d0"], deadline_s=None, wait=False, timeout_s=1.0)

    assert done["outcome"] == "ok"
    assert done["changes"][0]["left"] is False


@pytest.mark.parametrize(
    ("setup", "outcome", "left", "waited_state", "cause"),
    [
        (lambda f: setattr(f, "leave_polls", 2), "ok", True, "left", None),
        (
            lambda f: (
                f.membership["leaving"].append("d0"),
                f.set(
                    "d0",
                    state="deadline_exceeded",
                    error="requests still in flight",
                    leaving=True,
                ),
                f.answers.__setitem__(("/narwhal/engines/d0", "d0"), (202, f.membership)),
            ),
            "degraded",
            False,
            "deadline_exceeded",
            "passed its drain deadline",
        ),
        (
            lambda f: (
                f.membership["leaving"].append("d0"),
                f.set("d0", state="blocked", error="identity capture failed", leaving=True),
                f.answers.__setitem__(("/narwhal/engines/d0", "d0"), (202, f.membership)),
            ),
            "refused",
            False,
            "blocked",
            "identity capture failed",
        ),
        (
            lambda f: (
                f.membership["leaving"].append("d0"),
                f.set("d0", state="draining", leaving=True),
                f.answers.__setitem__(("/narwhal/engines/d0", "d0"), (202, f.membership)),
            ),
            "failed",
            False,
            "draining",
            "was draining after",
        ),
    ],
    ids=["left", "deadline-exceeded", "blocked", "timeout"],
)
@pytest.mark.anyio
async def test_remove_with_wait_follows_engine_until_left_or_terminal_state(
    fleet, client, setup, outcome, left, waited_state, cause
):
    setup(fleet)

    done = await remove(
        client,
        ["d0"],
        deadline_s=30.0,
        wait=True,
        timeout_s=0.03,
        poll_s=0.005,
    )

    change = done["changes"][0]
    assert (done["outcome"], change["left"], change["waited"]["state"]) == (
        outcome,
        left,
        waited_state,
    )
    assert cause is None or cause in (change["error"] or "")
