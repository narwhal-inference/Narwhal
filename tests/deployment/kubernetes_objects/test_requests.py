"""Tests for export requests, the export script and Job, and fleet requests and answers."""

from __future__ import annotations

import base64
import json
import math
import random
import subprocess
import sys

import pytest

from narwhal.deployment.kubernetes import export, fleet, jobs

from .conftest import NARWHAL_IMAGE, export_log

NONCE = "0123456789abcdef0123456789abcdef"


def test_export_request_parses_the_value_it_writes():
    request = export.Request(NONCE, {"stages/discover": [2, 1, 2]}, "stages/discover/attempt-1/a")

    parsed = export.Request.parse(request.value())

    assert parsed == export.Request(NONCE, {"stages/discover": (1, 2)}, request.after)


@pytest.mark.parametrize(
    ("text", "cause"),
    [
        ("{", "not JSON"),
        (json.dumps({"nonce": NONCE, "extra": 1}), "only nonce, held and after"),
        (json.dumps({"nonce": "ABC"}), "nonce"),
        (json.dumps({"nonce": NONCE, "held": {"runs/x": [1]}}), "held"),
        (json.dumps({"nonce": NONCE, "held": {"stages/discover": [0]}}), "held"),
        (json.dumps({"nonce": NONCE, "after": "../run.salt"}), "after"),
        ("x" * (64 * 1024 + 1), "at most"),
    ],
    ids=["json", "field", "nonce", "held-path", "held-number", "after", "size"],
)
def test_export_request_parse_refuses_a_request_no_export_runs(text, cause):
    with pytest.raises(ValueError, match=cause):
        export.Request.parse(text)


def test_export_request_refuses_more_attempts_than_an_annotation_holds():
    held = {f"stages/s{n}": list(range(1, 50)) for n in range(1000)}

    with pytest.raises(ValueError, match="new run directory"):
        export.Request(NONCE, held).value()


@pytest.mark.parametrize(
    ("name", "safe"),
    [
        ("stages/discover/attempt-1/report.json", True),
        ("run.json", True),
        ("stages//x", False),
        ("stages/../run.salt", False),
        ("/etc/passwd", False),
        ("a b", False),
        ("a" * 1025, False),
    ],
)
def test_safe_path_accepts_only_plain_relative_names(name, safe):
    assert export.safe_path(name) is safe


RECORD = {
    "stages": {
        "discover": {"directory": "stages/discover/attempt-2", "status": "passed"},
        "engine-check:engine-1": {
            "directory": "stages/engine-check/engine-1/attempt-3",
            "status": "running",
        },
        "odd": {"directory": "elsewhere/attempt-1", "status": "passed"},
    }
}


def test_finished_attempts_lists_every_attempt_that_will_not_change():
    assert export.finished_attempts(RECORD) == [
        ("stages/discover", 1),
        ("stages/discover", 2),
        ("stages/engine-check/engine-1", 1),
        ("stages/engine-check/engine-1", 2),
    ]


def test_wanted_lists_the_attempts_the_workstation_lacks_and_skips_links(tmp_path):
    for attempt in ("discover/attempt-1", "discover/attempt-2", "engine-check/engine-1/attempt-2"):
        (tmp_path / "stages" / attempt).mkdir(parents=True)
    (tmp_path / "stages/engine-check/engine-1/attempt-1").symlink_to(tmp_path / "stages")
    request = export.Request(NONCE, {"stages/discover": (1,)})

    assert export.wanted(RECORD, request, tmp_path) == [
        "stages/discover/attempt-2",
        "stages/engine-check/engine-1/attempt-2",
    ]


def test_export_program_returns_the_record_and_each_attempt_file(tmp_path):
    (tmp_path / "run.json").write_text("{}")
    attempt = tmp_path / "stages/discover/attempt-1"
    attempt.mkdir(parents=True)
    (attempt / "report.json").write_text("[]")
    (attempt / ".report.json.1").write_text("partial")

    output = export_log(tmp_path, ["stages/discover/attempt-1"])

    assert jobs.gate_files(output) == {
        "run.json": b"{}",
        "stages/discover/attempt-1/report.json": b"[]",
    }
    summary = json.loads(output.split(export.SUMMARY)[1].splitlines()[0])
    assert (summary["more"], summary["complete"]) == (False, ["stages/discover/attempt-1"])


def test_export_program_defers_what_does_not_fit_and_names_what_never_fits(tmp_path):
    attempt = tmp_path / "stages/profile/attempt-1"
    attempt.mkdir(parents=True)
    noise = random.Random(0)
    for name in ("a.json", "b.json"):
        (attempt / name).write_bytes(noise.randbytes(1024))
    (attempt / "0-huge.bin").write_bytes(noise.randbytes(4096))
    budget = export.EXPORT_RESERVE + 3000

    output = export_log(tmp_path, ["stages/profile/attempt-1"], budget=budget)

    summary = json.loads(output.split(export.SUMMARY)[1].splitlines()[0])
    assert set(jobs.gate_files(output)) == {"stages/profile/attempt-1/a.json"}
    assert summary["large"] == ["stages/profile/attempt-1/0-huge.bin"]
    assert (summary["more"], summary["complete"]) == (True, [])
    assert summary["last"] == "stages/profile/attempt-1/a.json"
    resumed = export_log(tmp_path, ["stages/profile/attempt-1"], summary["last"], budget)
    assert set(jobs.gate_files(resumed)) == {"stages/profile/attempt-1/b.json"}


def test_export_job_prints_its_parts_and_mounts_no_claim(owner):
    document = export.job(
        owner, export.Request(NONCE), 3, image=NARWHAL_IMAGE, user=10001, group=10001
    )

    spec = document["spec"]["template"]["spec"]
    name = export.job_name(owner.uid, NONCE)
    assert document["metadata"]["name"] == name
    assert document["metadata"]["ownerReferences"][0]["controller"] is False
    assert [volume["configMap"]["name"] for volume in spec["volumes"]] == [
        f"{name}-0",
        f"{name}-1",
        f"{name}-2",
    ]
    assert all(mount["readOnly"] for mount in spec["containers"][0]["volumeMounts"])
    assert not any("persistentVolumeClaim" in volume for volume in spec["volumes"])
    assert spec["automountServiceAccountToken"] is False


def test_an_export_of_more_attempts_than_one_job_takes_says_more_follow(tmp_path):
    (tmp_path / "run.json").write_text("{}")
    attempts = [f"stages/s/attempt-{n}" for n in range(1, export.MAX_ATTEMPTS + 3)]

    output = export.render(tmp_path, export.Request(NONCE), attempts).decode()

    summary = json.loads(output.split(export.SUMMARY)[1].splitlines()[0])
    assert summary["more"] is True
    assert summary["deferred"] is False


def test_the_parts_of_an_export_print_what_the_script_wrote(owner, tmp_path, monkeypatch):
    attempt = tmp_path / "stages/profile/attempt-1"
    attempt.mkdir(parents=True)
    (tmp_path / "run.json").write_text("{}")
    (attempt / "a.json").write_text("a" * 4096)
    monkeypatch.setattr(export, "PART_BYTES", 256)

    output = export.render(tmp_path, export.Request(NONCE), ["stages/profile/attempt-1"])
    job = {"metadata": {"name": "export-1", "uid": "job-uid"}}
    documents = export.parts(owner, job, output)

    assert set(jobs.gate_files(output.decode())) == {"run.json", "stages/profile/attempt-1/a.json"}
    assert len(documents) == export.part_count(len(output)) > 1
    assert [document["metadata"]["name"] for document in documents[:2]] == [
        "export-1-0",
        "export-1-1",
    ]
    assert documents[0]["metadata"]["ownerReferences"] == [
        {"apiVersion": "batch/v1", "kind": "Job", "name": "export-1", "uid": "job-uid"}
    ]
    folder = tmp_path / "parts"
    for index, document in enumerate(documents):
        (folder / str(index)).mkdir(parents=True)
        (folder / str(index) / "part").write_bytes(base64.b64decode(document["binaryData"]["part"]))
    printed = subprocess.run(
        [sys.executable, "-I", "-c", export.PRINT, str(folder), str(len(documents))],
        capture_output=True,
        check=True,
    )
    assert printed.stdout == output


@pytest.mark.parametrize(
    ("answer", "flying"),
    [({"job": "export-1"}, True), ({"job": "export-1", "sha256": "x"}, False), ({}, False)],
    ids=["running", "answered", "no-job"],
)
def test_export_in_flight_names_a_job_whose_pod_has_not_ended(answer, flying):
    assert export.in_flight(answer) is flying


def test_export_kept_drops_the_oldest_answers_and_keeps_one_in_flight():
    answers = [{"job": "flying"}, *({"nonce": str(n), "error": "x"} for n in range(5))]

    kept, dropped = export.kept(answers)

    assert [a.get("nonce") for a in kept] == [None, "2", "3", "4"]
    assert [a["nonce"] for a in dropped] == ["0", "1"]


@pytest.mark.parametrize(
    ("job", "done"),
    [
        ({"status": {"conditions": [{"type": "Failed", "status": "True"}]}}, True),
        ({"status": {"conditions": [{"type": "Complete", "status": "False"}]}}, False),
    ],
    ids=["failed", "running"],
)
def test_export_finished_reads_the_job_conditions(job, done):
    assert export.finished(job) is done


def test_fleet_request_parses_the_value_it_writes():
    request = fleet.Request(NONCE, "drain", ("n2",), 120.0)
    join_entry = {
        "iid": "n5",
        "url": "http://n5:8000",
        "role": "decode",
        "attestation_url": "http://n5:8010/v1/attestation",
    }
    join_request = fleet.Request(NONCE, "join", entry=join_entry)

    assert fleet.Request.parse(request.value()) == request
    assert "entry" not in json.loads(request.value())
    assert fleet.Request.parse(join_request.value()) == join_request
    assert fleet.Request.parse(fleet.Request(NONCE, "join", ("n5",)).value()) == fleet.Request(
        NONCE, "join", ("n5",)
    )
    remove_request = fleet.Request(NONCE, "remove", ("n2",), 120.0)
    assert fleet.Request.parse(remove_request.value()) == remove_request
    wave_request = fleet.Request(NONCE, "drain", deadline_s=600.0, wave=True)
    assert fleet.Request.parse(wave_request.value()) == wave_request
    assert json.loads(wave_request.value())["wave"] is True
    assert "wave" not in json.loads(request.value())
    restart_request = fleet.Request(NONCE, "restart", ("n2",), 120.0)
    assert fleet.Request.parse(restart_request.value()) == restart_request


def test_fleet_request_carries_router_role_and_allow_outage_and_detects_stale_controller():
    router_req = fleet.Request(NONCE, "restart", role="router")
    standby_req = fleet.Request(NONCE, "restart", role="standby-router", allow_outage=True)

    assert fleet.Request.parse(router_req.value()) == router_req
    assert json.loads(router_req.value())["role"] == "router"
    assert "allowOutage" not in json.loads(router_req.value())
    assert fleet.Request.parse(standby_req.value()) == standby_req
    assert json.loads(standby_req.value())["allowOutage"] is True

    for invalid_kwargs, match in (
        ({"verb": "restart", "role": "engine-1"}, "router or standby-router"),
        ({"verb": "drain", "engines": ("n1",), "role": "router"}, "restart only"),
        ({"verb": "restart", "engines": ("n1",), "role": "router"}, "does not take an engine"),
        ({"verb": "restart", "deadline_s": 30.0, "role": "router"}, "deadlineS"),
        ({"verb": "restart", "engines": ("n1",), "allow_outage": True}, "role"),
    ):
        with pytest.raises(ValueError, match=match):
            fleet.Request(NONCE, **invalid_kwargs)

    assert fleet.ROUTER_RESTART_RELEASE == "0.66.0"
    assert fleet.stale_controller_error(
        "restart",
        "narwhal.ai/fleet-request holds only nonce, verb, engines, deadlineS, entry and wave",
        role="router",
    )
    assert (
        fleet.required_controller_release("restart", role="router") == fleet.ROUTER_RESTART_RELEASE
    )


def test_fleet_request_enforces_size_limit_on_join_entry():
    huge = {
        "iid": "n5",
        "url": "http://" + "a" * fleet.REQUEST_MAX_BYTES + ":8000",
        "role": "decode",
    }

    with pytest.raises(ValueError, match=f"{fleet.REQUEST_MAX_BYTES} bytes"):
        fleet.Request(NONCE, "join", entry=huge)
    with pytest.raises(ValueError, match=f"{fleet.REQUEST_MAX_BYTES} bytes"):
        fleet.Request.parse("x" * (fleet.REQUEST_MAX_BYTES + 1))


@pytest.mark.parametrize(
    ("verb", "engines", "deadline", "entry", "cause"),
    [
        ("explode", (), None, None, "verb must be one of"),
        ("drain", (), None, None, "drain names at least one engine"),
        ("status", ("n1",), None, None, "status names no engine"),
        ("readmit", ("n 1",), None, None, "engine IDs"),
        ("readmit", ("n1", "n1"), None, None, "each engine once"),
        ("readmit", ("n1",), 10.0, None, "drain, remove, restart or cordon only"),
        ("drain", ("n1",), 0.0, None, "positive seconds"),
        ("drain", ("n1",), math.inf, None, "positive seconds"),
        ("remove", (), None, None, "remove names one engine"),
        ("remove", ("n1", "n2"), None, None, "remove names one engine"),
        ("remove", ("n1:0",), None, None, "remove engine ID"),
        ("remove", (".",), None, None, "engine ID"),
        ("remove", ("..",), None, None, "engine ID"),
        ("restart", (), None, None, "restart names one engine"),
        ("restart", ("n1", "n2"), None, None, "restart names one engine"),
        ("restart", ("n1:0",), None, None, "restart engine ID"),
        (
            "restart",
            ("n1",),
            None,
            {"iid": "n1", "url": "http://n1:8000"},
            "join only",
        ),
        (
            "remove",
            ("n1",),
            None,
            {"iid": "n1", "url": "http://n1:8000"},
            "join only",
        ),
        ("join", (), None, None, "join names one engine or sets entry"),
        ("join", ("n1", "n2"), None, None, "join names one engine or sets entry"),
        (
            "join",
            ("n1",),
            None,
            {"iid": "n1", "url": "http://n1:8000"},
            "not both",
        ),
        (
            "drain",
            ("n1",),
            None,
            {"iid": "n1", "url": "http://n1:8000"},
            "join only",
        ),
        (
            "join",
            (),
            None,
            {"iid": "n1", "url": "${NODE_1_URL}"},
            "environment variables",
        ),
        (
            "join",
            (),
            None,
            {"iid": "n1", "url": "https://n1:8000"},
            "http://",
        ),
        (
            "join",
            (),
            None,
            {"iid": "n 1", "url": "http://n1:8000"},
            "iid",
        ),
    ],
    ids=[
        "verb",
        "drain-none",
        "status-engines",
        "engine-id",
        "repeat",
        "deadline-verb",
        "zero",
        "inf",
        "remove-empty",
        "remove-two",
        "remove-colon",
        "remove-dot",
        "remove-dotdot",
        "restart-empty",
        "restart-two",
        "restart-colon",
        "restart-entry",
        "remove-entry",
        "join-empty",
        "join-two",
        "join-both",
        "entry-verb",
        "entry-env",
        "entry-scheme",
        "entry-iid",
    ],
)
def test_fleet_request_refuses_a_request_the_router_cannot_run(
    verb, engines, deadline, entry, cause
):
    with pytest.raises(ValueError, match=cause):
        fleet.Request(NONCE, verb, engines, deadline, entry)


@pytest.mark.parametrize(
    ("verb", "engines", "cause"),
    [
        ("status", (), "drain only"),
        ("readmit", ("n1",), "drain only"),
        ("restart", ("n1",), "drain only"),
        ("drain", ("n1",), "no engine"),
    ],
    ids=["status-wave", "readmit-wave", "restart-wave", "drain-wave-with-engine"],
)
def test_fleet_request_refuses_an_invalid_wave_combination(verb, engines, cause):
    with pytest.raises(ValueError, match=cause):
        fleet.Request(NONCE, verb, engines, wave=True)


@pytest.mark.parametrize(
    ("text", "cause"),
    [
        (None, "at most"),
        ("{", "not JSON"),
        (json.dumps({"nonce": NONCE, "verb": "status", "x": 1}), "only nonce"),
        (json.dumps({"nonce": NONCE, "verb": "drain", "engines": "n1"}), "list"),
        (
            json.dumps({"nonce": NONCE, "verb": "drain", "engines": ["n1"], "deadlineS": True}),
            "number",
        ),
        (json.dumps({"nonce": 5, "verb": "status"}), "nonce"),
        (json.dumps({"nonce": NONCE, "verb": "join", "entry": ["n1"]}), "entry must be"),
        (json.dumps({"nonce": NONCE, "verb": "drain", "wave": "yes"}), "wave must be"),
    ],
    ids=["type", "json", "field", "engines", "deadline", "nonce", "entry-type", "wave-type"],
)
def test_fleet_request_parse_refuses_a_malformed_annotation(text, cause):
    with pytest.raises(ValueError, match=cause):
        fleet.Request.parse(text)


def test_fleet_answer_carries_the_result_or_says_it_is_too_large():
    request = fleet.Request(NONCE, "status")

    small = fleet.answer(request, {"outcome": "ok"}, "router-check-1")
    large = fleet.answer(request, {"rows": "x" * 40000}, "router-check-1")

    assert (small["outcome"], json.loads(small["result"])) == ("ok", {"outcome": "ok"})
    assert "result" not in large
    assert "action log" in large["error"]


def test_fleet_refused_cuts_the_message_and_keeps_only_a_known_verb():
    assert fleet.refused(NONCE, "drain", "x" * 2000) == {
        "nonce": NONCE,
        "error": "x" * 1024,
        "verb": "drain",
    }
    assert "verb" not in fleet.refused(NONCE, "explode", "no")


def test_fleet_kept_keeps_the_newest_answers_and_one_in_flight():
    answers = [{"nonce": "flying"}, *({"nonce": str(n), "result": "{}"} for n in range(5))]

    assert [a["nonce"] for a in fleet.kept(answers)] == ["flying", "2", "3", "4"]


def test_fleet_request_carries_wait_and_detects_stale_controller():
    drain_wait = fleet.Request(NONCE, "drain", ("n1",), 120.0, wait=True)
    wave_wait = fleet.Request(NONCE, "drain", deadline_s=600.0, wave=True, wait=True)
    remove_wait = fleet.Request(NONCE, "remove", ("n1",), 120.0, wait=True)
    plain_drain = fleet.Request(NONCE, "drain", ("n1",), 120.0)

    assert fleet.Request.parse(drain_wait.value()) == drain_wait
    assert json.loads(drain_wait.value())["wait"] is True
    assert "wait" not in json.loads(plain_drain.value())
    assert fleet.Request.parse(wave_wait.value()) == wave_wait
    assert fleet.Request.parse(remove_wait.value()) == remove_wait

    for bad_verb, engines in (
        ("status", ()),
        ("readmit", ("n1",)),
        ("join", ("n1",)),
        ("restart", ("n1",)),
        ("reset", ()),
    ):
        with pytest.raises(ValueError, match="drain or remove only"):
            fleet.Request(NONCE, bad_verb, engines, wait=True)

    with pytest.raises(ValueError, match="wait must be a boolean"):
        fleet.Request.parse(
            json.dumps({"nonce": NONCE, "verb": "drain", "engines": ["n1"], "wait": "yes"})
        )

    assert fleet.JOIN_RELEASE == "0.66.0"
    assert fleet.stale_controller_error(
        "drain",
        "narwhal-inference.com/fleet-request holds only nonce, verb, engines and deadlineS",
        wait=True,
    )
    assert fleet.stale_controller_error(
        "remove",
        "narwhal-inference.com/fleet-request holds only nonce, verb, engines, deadlineS, entry, "
        "wave, role and allowOutage",
        wait=True,
    )
    assert fleet.required_controller_release("drain", wait=True) == "0.66.0"

    timed_wait = fleet.Request(NONCE, "drain", ("n1",), 300.0, wait=True, timeout_s=900.0)
    max_deadline_wait = fleet.Request(
        NONCE, "drain", ("n1",), 86400.0, wait=True, timeout_s=86520.0
    )
    assert fleet.Request.parse(timed_wait.value()) == timed_wait
    assert fleet.Request.parse(max_deadline_wait.value()) == max_deadline_wait
    assert json.loads(timed_wait.value())["timeoutS"] == 900.0
    assert "timeoutS" not in json.loads(plain_drain.value())
    assert "timeoutS" not in json.loads(drain_wait.value())

    with pytest.raises(ValueError, match="timeoutS goes with wait only"):
        fleet.Request(NONCE, "drain", ("n1",), 120.0, wait=False, timeout_s=60.0)
    for bad_timeout in (0.0, -5.0, float("inf")):
        with pytest.raises(ValueError, match="timeoutS must be positive"):
            fleet.Request(NONCE, "drain", ("n1",), 120.0, wait=True, timeout_s=bad_timeout)
    with pytest.raises(ValueError, match="timeoutS"):
        fleet.Request.parse(
            json.dumps(
                {"nonce": NONCE, "verb": "drain", "engines": ["n1"], "wait": True, "timeoutS": True}
            )
        )


def test_watch_request_parses_the_value_it_writes_and_validates_bounds():
    bounded = fleet.WatchRequest(NONCE, interval_s=1.5, ttl_s=30.0, samples=2)
    stop = fleet.WatchRequest(NONCE, interval_s=1.0, ttl_s=0.0)

    assert fleet.WatchRequest.parse(bounded.value()) == bounded
    assert json.loads(bounded.value()) == {
        "nonce": NONCE,
        "intervalS": 1.5,
        "ttlS": 30.0,
        "samples": 2,
    }
    assert fleet.WatchRequest.parse(stop.value()) == stop
    assert "samples" not in json.loads(stop.value())

    for bad, match in (
        ({"nonce": "bad"}, "nonce"),
        ({"nonce": NONCE, "intervalS": 0}, "intervalS"),
        ({"nonce": NONCE, "intervalS": True}, "intervalS"),
        ({"nonce": NONCE, "ttlS": -1}, "ttlS"),
        ({"nonce": NONCE, "samples": 0}, "samples"),
        ({"nonce": NONCE, "samples": True}, "samples"),
        ({"nonce": NONCE, "extra": 1}, "holds only"),
    ):
        with pytest.raises(ValueError, match=match):
            fleet.WatchRequest.parse(json.dumps({"intervalS": 1.0, "ttlS": 10.0, **bad}))

    with pytest.raises(ValueError, match="bytes"):
        fleet.WatchRequest.parse("x" * (fleet.WATCH_MAX_BYTES + 1))
