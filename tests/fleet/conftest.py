"""Fixtures for the fleet tests: a fake router pair and the `narwhal fleet` command over it."""

from __future__ import annotations

import asyncio
import functools
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from narwhal import command
from narwhal.fleet import cli
from narwhal.fleet.routers import RouterClient

HOLDER = "http://r0:8000"
STANDBY = "http://r1:8000"
TOKEN = "a" * 64
REFUSAL = {
    "error": {
        "message": "this router does not control the fleet",
        "type": "standby",
        "code": "standby",
        "reason": "shadowing",
    }
}


class Fleet:
    """Fake router pair with fleet state, lifecycle and membership behind a mock transport."""

    def __init__(self) -> None:
        self.urls = [HOLDER, STANDBY]
        self.holder: str | None = HOLDER
        self.down: set[str] = set()
        self.ready: dict[str, tuple[int, dict[str, Any]]] = {}
        self.answers: dict[tuple[str, str], Any] = {}
        self.drains_to = "drained"
        self.sent: list[tuple[str, dict[str, Any], str | None]] = []
        self.state: dict[str, Any] = {
            "pools": {"prefill": ["p0"], "decode": ["d0"]},
            "ejected": [],
            "draining": [],
            "quarantined": [],
            "ha": {"epoch": 3, "holder": "r0"},
            "journal_run": "run-1",
        }
        self.lifecycle: dict[str, Any] = {
            "wave": {"id": "", "active": False, "ready_to_stop": False},
            "engines": {},
        }
        self.membership: dict[str, Any] = {
            "generation": 1,
            "engines": [{"iid": "p0", "role": "prefill"}, {"iid": "d0", "role": "decode"}],
            "leaving": [],
        }
        self.builds: dict[str, Any] = {
            "schema": "narwhal.engine-builds",
            "schema_version": 1,
            "current": {"fingerprint": "fp-current", "contract": {"engine_version": "0.1"}},
            "next": None,
            "engines": {"p0": "current", "d0": "current"},
            "error": "",
        }
        self.leave_polls = 0
        self.wave_polls = 0

    def _wave_ready(self, wave_id: str) -> bool:
        """Whether every engine in the named wave has reached `drained`."""
        if not wave_id:
            return False
        members = [
            rec for rec in self.lifecycle["engines"].values() if rec.get("wave_id") == wave_id
        ]
        return bool(members) and all(rec.get("state") == "drained" for rec in members)

    def set(self, iid: str, **record: Any) -> None:
        """Set the lifecycle record of an engine and add the engine to the membership."""
        self.lifecycle["engines"][iid] = record
        if all(entry["iid"] != iid for entry in self.membership["engines"]):
            self.membership["engines"].append({"iid": iid, "role": "decode"})

    def wave(self, *members: str, state: str = "drained") -> None:
        """Hold a whole-wave restart whose members are in one lifecycle state."""
        for iid in members:
            self.set(iid, state=state, wave_id="w1")
        self.lifecycle["wave"] = {
            "id": "w1",
            "active": True,
            "ready_to_stop": self._wave_ready("w1"),
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer a router request as the holder or as the standby."""
        origin = f"{request.url.scheme}://{request.url.netloc.decode()}"
        path = request.url.path
        if origin in self.down:
            raise httpx.ConnectError("connection refused", request=request)
        if path == "/ready":
            held = origin == self.holder
            default = (200, {"control_ready": True}) if held else (503, {"reason": "shadowing"})
            status, body = self.ready.get(origin, default)
            return httpx.Response(status, json=body)
        if origin != self.holder:
            return httpx.Response(503, json=REFUSAL)
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"error": {"code": "router_token_required"}})
        if request.method == "GET":
            if path == "/metrics":
                return httpx.Response(200, text="")
            if path == "/narwhal/engines" and self.leave_polls > 0 and self.membership["leaving"]:
                self.leave_polls -= 1
                if self.leave_polls == 0:
                    for iid in list(self.membership["leaving"]):
                        self.membership["leaving"].remove(iid)
                        self.membership["engines"] = [
                            e for e in self.membership["engines"] if e["iid"] != iid
                        ]
            if (
                path == "/narwhal/lifecycle"
                and self.wave_polls > 0
                and self.lifecycle["wave"]["active"]
            ):
                self.wave_polls -= 1
                if self.wave_polls == 0:
                    wave_id = self.lifecycle["wave"]["id"]
                    for record in self.lifecycle["engines"].values():
                        if record.get("wave_id") == wave_id:
                            record["state"] = self.drains_to
                    self.lifecycle["wave"]["ready_to_stop"] = self._wave_ready(wave_id)
            reads = {
                "/narwhal/state": self.state,
                "/narwhal/lifecycle": self.lifecycle,
                "/narwhal/engines": self.membership,
                "/narwhal/engine-builds": self.builds,
            }
            return httpx.Response(200, json=reads[path])
        body = json.loads(request.content) if request.content else {}
        self.sent.append((path, body, request.headers.get("authorization")))
        if request.method == "DELETE" and path.startswith("/narwhal/engines/"):
            iid = path.rsplit("/", 1)[1]
            answer = self.answers.get((path, iid))
            if isinstance(answer, Exception):
                raise answer
            if answer is not None:
                return httpx.Response(answer[0], json=answer[1])
            if self.leave_polls > 0:
                if iid not in self.membership["leaving"]:
                    self.membership["leaving"].append(iid)
                self.set(iid, state="draining", leaving=True)
                return httpx.Response(202, json=self.membership)
            self.membership["engines"] = [e for e in self.membership["engines"] if e["iid"] != iid]
            self.membership["generation"] += 1
            return httpx.Response(200, json=self.membership)
        if path.startswith("/narwhal/engine-builds"):
            key = (request.method, path)
            answer = self.answers.get(key)
            if isinstance(answer, Exception):
                raise answer
            if answer is not None:
                return httpx.Response(answer[0], json=answer[1])
            if request.method == "PUT":
                self.builds["next"] = {
                    "fingerprint": "fp-next",
                    "contract": body["contract"],
                    "engines": list(body["engines"]),
                }
                return httpx.Response(200, json=self.builds)
            if request.method == "DELETE":
                self.builds["next"] = None
                return httpx.Response(200, json=self.builds)
            if path == "/narwhal/engine-builds/promote":
                if self.builds["next"] is not None:
                    self.builds["current"] = {
                        "fingerprint": self.builds["next"]["fingerprint"],
                        "contract": self.builds["next"]["contract"],
                    }
                    self.builds["next"] = None
                return httpx.Response(200, json=self.builds)
            if path == "/narwhal/engine-builds/pair":
                for role in ("prefill", "decode"):
                    entry = body[role]
                    self.membership["engines"].append({"iid": entry["iid"], "role": role})
                    self.builds["engines"][entry["iid"]] = "next"
                self.membership["generation"] += 1
                return httpx.Response(200, json=self.membership)
        if path == "/narwhal/lifecycle/drain" and body.get("wave"):
            answer = self.answers.get((path, "wave"))
            if isinstance(answer, Exception):
                raise answer
            if answer is not None:
                return httpx.Response(answer[0], json=answer[1])
            wave_id = self.lifecycle["wave"].get("id") or "w1"
            reached = "draining" if self.wave_polls > 0 else self.drains_to
            for entry in list(self.membership["engines"]):
                self.set(entry["iid"], state=reached, wave_id=wave_id)
            self.lifecycle["wave"] = {
                "id": wave_id,
                "active": True,
                "ready_to_stop": self._wave_ready(wave_id),
            }
            return httpx.Response(200, json=self.lifecycle)
        engines = body.get("engines") or [body.get("iid")]
        answer = self.answers.get((path, engines[0]))
        if isinstance(answer, Exception):
            raise answer
        if answer is not None:
            return httpx.Response(answer[0], json=answer[1])
        for iid in engines:
            if path == "/narwhal/lifecycle/drain":
                self.set(iid, state=self.drains_to)
            elif path == "/narwhal/lifecycle/readmit":
                self.set(iid, state="active", wave_id="")
            else:
                self.membership["engines"].append({"iid": iid, "role": body.get("role")})
        if path == "/narwhal/lifecycle/readmit" and body.get("wave"):
            self.lifecycle["wave"] = {"id": "", "active": False, "ready_to_stop": False}
        return httpx.Response(200, json={})

    def client(self, *urls: str) -> RouterClient:
        """Router client over the fake routers."""
        return RouterClient(
            urls or self.urls,
            timeout_s=1.0,
            transport=httpx.MockTransport(self.handle),
            headers={"Authorization": f"Bearer {TOKEN}"},
            retry_s=0,
        )


@pytest.fixture
def fleet() -> Fleet:
    """Fake router pair with one prefill engine and one decode engine."""
    return Fleet()


class SlowFleet(Fleet):
    """Fake router pair with an unresponsive standby."""

    async def respond(self, request: httpx.Request) -> httpx.Response:
        """Return a delayed response or raise a read timeout."""
        limit_s = request.extensions["timeout"]["read"]
        hangs = request.url.host == httpx.URL(STANDBY).host
        never = asyncio.ensure_future(asyncio.Event().wait())
        try:
            await asyncio.wait({never}, timeout=limit_s if hangs else min(limit_s, 0.1))
        finally:
            never.cancel()
        if hangs or limit_s < 0.1:
            raise httpx.ReadTimeout("no answer", request=request)
        return self.handle(request)


@pytest.fixture
def slow_client() -> RouterClient:
    """Client of a router pair with an unresponsive first router."""
    return RouterClient(
        [STANDBY, HOLDER],
        timeout_s=1.0,
        transport=httpx.MockTransport(SlowFleet().respond),
        headers={"Authorization": f"Bearer {TOKEN}"},
        retry_s=0,
    )


@pytest.fixture
def client(fleet: Fleet) -> RouterClient:
    """Router client over both fake routers."""
    return fleet.client()


@pytest.fixture
def configured() -> list[dict[str, Any]]:
    """Engine entries of a fleet file that matches the fake fleet."""
    return [
        {"iid": "p0", "url": "http://p0:8000", "role": "prefill"},
        {"iid": "d0", "url": "http://d0:8000", "role": "decode"},
    ]


@pytest.fixture
def narwhal_fleet(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Callable[..., int]:
    """Run `narwhal fleet` against the fake router pair."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("NARWHAL_ROUTER_TOKEN", raising=False)
    transport = httpx.MockTransport(fleet.handle)
    monkeypatch.setattr(
        cli, "RouterClient", functools.partial(RouterClient, transport=transport, retry_s=0)
    )

    def run(*argv: str) -> int:
        return command.main(["fleet", *argv, "--router", HOLDER, "--router", STANDBY])

    return run
