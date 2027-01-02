"""Tests for multi-fleet HAProxy rendering and live pinned-image routing behavior."""

from __future__ import annotations

import contextlib
import json
import shutil
import socket
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from narwhal.deployment import balancer
from narwhal.fleet import endpoint


def _docker_available() -> bool:
    docker = shutil.which("docker")
    if not docker:
        return False
    probe = subprocess.run(
        [docker, "version", "--format", "{{.Server.Version}}"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    return probe.returncode == 0 and bool(probe.stdout.strip())


NEEDS_DOCKER = pytest.mark.skipif(not _docker_available(), reason="requires Docker daemon")


@dataclass
class SimulatedFleet:
    """Thread-safe simulated Narwhal router for live HAProxy integration tests."""

    name: str
    model: str
    slots: int = 8
    ready_code: int = 200
    ready_body: dict[str, Any] = field(
        default_factory=lambda: {"ready": True, "controls_fleet": True}
    )
    post_code: int = 200
    retry_after: str = ""
    hold_s: float = 0.0
    requests: int = 0
    last_body_bytes: int = 0
    last_model: str = ""
    in_flight: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _server: ThreadingHTTPServer | None = None

    def start(self) -> str:
        """Start the simulated HTTP server on loopback and return `127.0.0.1:<port>`."""
        sim = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: object) -> None:
                return

            def _send_json(
                self,
                status: int,
                payload: dict[str, Any],
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                if sim.ready_code != 200:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.path == "/ready":
                    self._send_json(sim.ready_code, sim.ready_body)
                    return
                if self.path == "/health":
                    self._send_json(200, {"status": "ok"})
                    return
                if self.path == "/v1/models":
                    self._send_json(
                        200,
                        {"object": "list", "data": [{"id": sim.model, "object": "model"}]},
                    )
                    return
                if self.path in ("/narwhal/state", "/narwhal/targets"):
                    self._send_json(200, {"private": self.path})
                    return
                self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:
                with sim._lock:
                    sim.in_flight += 1
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                    remaining = length
                    chunks: list[bytes] = []
                    while remaining > 0:
                        piece = self.rfile.read(min(65536, remaining))
                        if not piece:
                            break
                        chunks.append(piece)
                        remaining -= len(piece)
                    body = b"".join(chunks)
                    parsed = json.loads(body.decode("utf-8")) if body else {}
                    with sim._lock:
                        sim.requests += 1
                        sim.last_body_bytes = len(body)
                        sim.last_model = str(parsed.get("model") or "")
                    if sim.hold_s > 0:
                        threading.Event().wait(sim.hold_s)
                    if sim.post_code != 200:
                        hdrs = {"Retry-After": sim.retry_after} if sim.retry_after else {}
                        self._send_json(
                            sim.post_code,
                            {"error": {"message": "overloaded", "code": "rate_limit_exceeded"}},
                            hdrs,
                        )
                        return
                    self._send_json(
                        200,
                        {
                            "id": "chatcmpl-sim",
                            "object": "chat.completion",
                            "model": sim.model,
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {
                                        "role": "assistant",
                                        "content": f"from {sim.name}",
                                    },
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {
                                "prompt_tokens": 4,
                                "completion_tokens": 4,
                                "total_tokens": 8,
                            },
                        },
                    )
                finally:
                    with sim._lock:
                        sim.in_flight -= 1

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        srv.daemon_threads = True
        self._server = srv
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return f"127.0.0.1:{srv.server_address[1]}"

    def stop(self, *, drain_s: float = 0.0) -> None:
        """Mark `/ready` 503, optionally drain for `drain_s`, and close the HTTP server."""
        self.ready_code = 503
        self.post_code = 503
        if self._server is not None:
            if drain_s > 0:
                threading.Event().wait(drain_s)
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                with self._lock:
                    if self.in_flight == 0:
                        break
                threading.Event().wait(0.01)
            self._server.shutdown()
            self._server.server_close()
            self._server = None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@contextlib.contextmanager
def _running_haproxy(
    tmp_path: Path,
    backends: list[balancer.FleetBackend],
) -> Iterator[str]:
    """Validate and run a real HAProxy instance in front of `backends`, yielding its URL."""
    port = _free_port()
    bind = f"127.0.0.1:{port}"
    url = f"http://{bind}"
    runtime_dir = tmp_path / f"haproxy-{port}"
    runtime_dir.mkdir(mode=0o700)
    cfg_path = runtime_dir / "haproxy.cfg"
    cfg_path.write_text(balancer.render_fleets(bind, backends), encoding="utf-8")
    kind, binary = endpoint.detect_runtime()
    container_name = f"narwhal-test-bal-{port}"
    pid: int | None = None
    started_container = ""
    try:
        pid, started_container = endpoint._start_haproxy(
            kind=kind,
            binary=binary,
            cfg_path=cfg_path,
            runtime_dir=runtime_dir,
            container_name=container_name,
        )
        alive = (
            (lambda: endpoint._container_running(binary, started_container))
            if kind == "docker"
            else (lambda: endpoint._pid_alive(pid))
        )
        endpoint._wait_listener(url, is_alive=alive)
        yield url
    finally:
        if started_container:
            endpoint._stop_container(binary, started_container)
        if pid is not None:
            endpoint._stop_pid(pid)


def test_scale_weights_scales_largest_to_256_and_defaults_unknown_to_1():
    assert balancer.scale_weights({"big": 12, "small": 4}) == {"big": 256, "small": 85}
    assert balancer.scale_weights({"huge": 1000, "tiny": 1}) == {"huge": 256, "tiny": 1}
    assert balancer.scale_weights({"a": None, "b": None}) == {"a": 1, "b": 1}
    assert balancer.scale_weights({"known": 8, "unknown": None}) == {"known": 256, "unknown": 1}


def test_is_loopback_bind_recognizes_ipv4_ipv6_and_non_loopback():
    assert balancer.is_loopback_bind("127.0.0.1:8080") is True
    assert balancer.is_loopback_bind("[::1]:8080") is True
    assert balancer.is_loopback_bind("localhost:8080") is True
    assert balancer.is_loopback_bind("0.0.0.0:8080") is False
    assert balancer.is_loopback_bind(":8080") is False
    assert balancer.is_loopback_bind("[::]:8080") is False
    assert balancer.is_loopback_bind("10.0.0.5:8080") is False


def test_render_fleets_enforces_leastconn_ready_check_bufsize_and_no_empty_response_retry():
    cfg = balancer.render_fleets(
        "127.0.0.1:8080",
        [
            balancer.FleetBackend("west", "127.0.0.1:18000", "m-a", slots=12, weight=256),
            balancer.FleetBackend("east", "unix@/tmp/east.sock", "m-b", slots=6, weight=128),
        ],
    )
    assert "tune.bufsize 131072" in cfg
    assert "option http-buffer-request" in cfg
    assert "option redispatch 1" in cfg
    assert "retry-on conn-failure 429 503" in cfg
    assert "empty-response" not in cfg
    assert "balance leastconn" in cfg
    assert "http-check send meth GET uri /ready" in cfg
    assert "http-check expect status 200" in cfg
    assert "http-response set-header X-Narwhal-Fleet %s" in cfg
    assert "server west 127.0.0.1:18000 weight 256" in cfg
    assert "server east unix@/tmp/east.sock weight 128" in cfg
    assert "http-request deny deny_status 404 if { path /narwhal/targets }" in cfg
    assert "model_not_found" in cfg


def test_render_fleets_escapes_dollar_signs_and_sets_sni_only_for_https_hostnames():
    cfg = balancer.render_fleets(
        "127.0.0.1:8080",
        [
            balancer.FleetBackend(
                "dns-tls",
                "router.example.com:8443",
                "qwen-$HOME-${PATH}",
                weight=256,
                ssl=True,
            ),
            balancer.FleetBackend(
                "ip-tls",
                "10.0.0.5:8443",
                "qwen-$HOME-${PATH}",
                weight=128,
                ssl=True,
            ),
        ],
    )
    assert r"qwen-\$HOME-\${PATH}" in cfg
    assert (
        "server dns-tls router.example.com:8443 weight 256 ssl verify none "
        "sni str(router.example.com)"
    ) in cfg
    assert "server ip-tls 10.0.0.5:8443 weight 128 ssl verify none\n" in cfg


@NEEDS_DOCKER
@pytest.mark.slow
@pytest.mark.timeout(30)
def test_haproxy_validates_rendered_configs_with_pinned_image(tmp_path):
    for idx, backends in enumerate(
        (
            [balancer.FleetBackend("solo", "127.0.0.1:18000", "model-a", weight=256)],
            [
                balancer.FleetBackend("west", "127.0.0.1:18000", "model-a", weight=256),
                balancer.FleetBackend("east", "127.0.0.1:18001", "model-b", weight=128),
            ],
            [
                balancer.FleetBackend(
                    "tls-dns",
                    "localhost:8443",
                    "qwen-$HOME-${PATH}",
                    weight=256,
                    ssl=True,
                ),
                balancer.FleetBackend(
                    "tls-ip",
                    "10.0.0.5:8443",
                    "other-model",
                    weight=128,
                    ssl=True,
                ),
            ],
        )
    ):
        cfg_file = tmp_path / f"check-{idx}.cfg"
        cfg_file.write_text(balancer.render_fleets("127.0.0.1:18080", backends), encoding="utf-8")
        endpoint.validate_haproxy_config(cfg_file)


@NEEDS_DOCKER
@pytest.mark.slow
@pytest.mark.timeout(30)
def test_case_1_unequal_slots_weighted_leastconn_and_admin_route_denial(tmp_path):
    big = SimulatedFleet("big", "shared-model", slots=12, hold_s=0.025)
    small = SimulatedFleet("small", "shared-model", slots=4, hold_s=0.025)
    weights = balancer.scale_weights({"big": big.slots, "small": small.slots})
    try:
        big_addr = big.start()
        small_addr = small.start()
        backends = [
            balancer.FleetBackend("big", big_addr, "shared-model", weight=weights["big"]),
            balancer.FleetBackend("small", small_addr, "shared-model", weight=weights["small"]),
        ]
        with _running_haproxy(tmp_path, backends) as url:
            denied = httpx.get(f"{url}/narwhal/state", timeout=2.0, trust_env=False)
            assert denied.status_code == 404
            denied_targets = httpx.get(f"{url}/narwhal/targets", timeout=2.0, trust_env=False)
            assert denied_targets.status_code == 404

            def send_one(_i: int) -> str:
                resp = httpx.post(
                    f"{url}/v1/chat/completions",
                    json={"model": "shared-model", "messages": [{"role": "user", "content": "hi"}]},
                    timeout=5.0,
                    trust_env=False,
                )
                assert resp.status_code == 200
                header_fleet = resp.headers["x-narwhal-fleet"]
                assert resp.json()["choices"][0]["message"]["content"] == f"from {header_fleet}"
                return header_fleet

            with ThreadPoolExecutor(max_workers=8) as pool:
                served_by = Counter(pool.map(send_one, range(120)))

            assert served_by["big"] == big.requests
            assert served_by["small"] == small.requests
            assert served_by["big"] + served_by["small"] == 120
            assert 75 <= served_by["big"] <= 105
            assert 15 <= served_by["small"] <= 45
    finally:
        big.stop()
        small.stop()


@NEEDS_DOCKER
@pytest.mark.slow
@pytest.mark.timeout(30)
def test_cases_2_and_3_distinct_models_route_accurately_and_unknown_model_returns_404(tmp_path):
    alpha = SimulatedFleet("alpha", "coder-7b")
    beta = SimulatedFleet("beta", "reasoner-32b")
    try:
        backends = [
            balancer.FleetBackend("alpha", alpha.start(), "coder-7b", weight=256),
            balancer.FleetBackend("beta", beta.start(), "reasoner-32b", weight=256),
        ]
        with _running_haproxy(tmp_path, backends) as url:
            models_resp = httpx.get(f"{url}/v1/models", timeout=2.0, trust_env=False)
            assert models_resp.status_code == 200
            assert [m["id"] for m in models_resp.json()["data"]] == ["coder-7b", "reasoner-32b"]

            r_alpha = httpx.post(
                f"{url}/v1/chat/completions",
                json={"model": "coder-7b", "messages": [{"role": "user", "content": "a"}]},
                timeout=3.0,
                trust_env=False,
            )
            assert r_alpha.status_code == 200
            assert r_alpha.headers["x-narwhal-fleet"] == "alpha"

            r_beta = httpx.post(
                f"{url}/v1/completions",
                json={"model": "reasoner-32b", "prompt": "b"},
                timeout=3.0,
                trust_env=False,
            )
            assert r_beta.status_code == 200
            assert r_beta.headers["x-narwhal-fleet"] == "beta"
            assert (alpha.requests, beta.requests) == (1, 1)

            r_unknown = httpx.post(
                f"{url}/v1/chat/completions",
                json={"model": "missing-model", "messages": [{"role": "user", "content": "x"}]},
                timeout=3.0,
                trust_env=False,
            )
            assert r_unknown.status_code == 404
            err = r_unknown.json()["error"]
            assert err["code"] == "model_not_found"
            assert err["type"] == "invalid_request_error"
            assert (alpha.requests, beta.requests) == (1, 1)
    finally:
        alpha.stop()
        beta.stop()


@NEEDS_DOCKER
@pytest.mark.slow
@pytest.mark.timeout(30)
def test_cases_4_and_5_redispatch_on_429_and_preserve_retry_after_when_all_full(tmp_path):
    full = SimulatedFleet("full", "shared-model", post_code=429, retry_after="7")
    avail = SimulatedFleet("avail", "shared-model", post_code=200)
    try:
        backends = [
            balancer.FleetBackend("full", full.start(), "shared-model", weight=256),
            balancer.FleetBackend("avail", avail.start(), "shared-model", weight=64),
        ]
        with _running_haproxy(tmp_path, backends) as url:
            for _ in range(16):
                resp = httpx.post(
                    f"{url}/v1/chat/completions",
                    json={"model": "shared-model", "messages": [{"role": "user", "content": "hi"}]},
                    timeout=3.0,
                    trust_env=False,
                )
                assert resp.status_code == 200
                assert resp.headers["x-narwhal-fleet"] == "avail"

            avail.post_code = 429
            avail.retry_after = "7"
            saturated = httpx.post(
                f"{url}/v1/chat/completions",
                json={"model": "shared-model", "messages": [{"role": "user", "content": "hi"}]},
                timeout=3.0,
                trust_env=False,
            )
            assert saturated.status_code == 429
            assert saturated.headers.get("retry-after") == "7"

            avail.post_code = 200
            avail.retry_after = ""
            full.retry_after = "9"
            avail_before = avail.requests
            large_body = json.dumps(
                {
                    "model": "shared-model",
                    "messages": [{"role": "user", "content": "z" * (200 * 1024)}],
                }
            ).encode("utf-8")
            assert len(large_body) > 131072
            seen_unretried_429 = False
            for _ in range(12):
                large_resp = httpx.post(
                    f"{url}/v1/chat/completions",
                    content=large_body,
                    headers={"Content-Type": "application/json"},
                    timeout=5.0,
                    trust_env=False,
                )
                if large_resp.status_code == 429:
                    assert large_resp.headers.get("retry-after") == "9"
                    seen_unretried_429 = True
                    break
            assert seen_unretried_429
            assert avail.requests - avail_before < 12
    finally:
        full.stop()
        avail.stop()


@NEEDS_DOCKER
@pytest.mark.slow
@pytest.mark.timeout(30)
def test_case_6_four_mib_request_body_routes_and_streams_without_truncation(tmp_path):
    target = SimulatedFleet("large", "shared-model")
    other = SimulatedFleet("other", "other-model")
    try:
        backends = [
            balancer.FleetBackend("large", target.start(), "shared-model", weight=256),
            balancer.FleetBackend("other", other.start(), "other-model", weight=256),
        ]
        with _running_haproxy(tmp_path, backends) as url:
            filler = "x" * (4 * 1024 * 1024)
            raw_body = json.dumps(
                {
                    "model": "shared-model",
                    "messages": [{"role": "user", "content": filler}],
                }
            ).encode("utf-8")
            assert len(raw_body) > 4 * 1024 * 1024
            resp = httpx.post(
                f"{url}/v1/chat/completions",
                content=raw_body,
                headers={"Content-Type": "application/json"},
                timeout=15.0,
                trust_env=False,
            )
            assert resp.status_code == 200
            assert resp.headers["x-narwhal-fleet"] == "large"
            assert target.last_body_bytes == len(raw_body)
            assert target.last_model == "shared-model"
            assert other.requests == 0
    finally:
        target.stop()
        other.stop()


@NEEDS_DOCKER
@pytest.mark.slow
@pytest.mark.timeout(30)
def test_case_7_fleet_with_zero_engines_and_controls_fleet_true_is_excluded(tmp_path):
    zero_engines = SimulatedFleet(
        "empty",
        "shared-model",
        ready_code=503,
        ready_body={"ready": False, "controls_fleet": True, "reason": "no_engines"},
    )
    healthy = SimulatedFleet("healthy", "shared-model", ready_code=200)
    try:
        backends = [
            balancer.FleetBackend("empty", zero_engines.start(), "shared-model", weight=256),
            balancer.FleetBackend("healthy", healthy.start(), "shared-model", weight=128),
        ]
        with _running_haproxy(tmp_path, backends) as url:
            threading.Event().wait(0.35)
            for _ in range(15):
                resp = httpx.post(
                    f"{url}/v1/chat/completions",
                    json={"model": "shared-model", "messages": [{"role": "user", "content": "hi"}]},
                    timeout=3.0,
                    trust_env=False,
                )
                assert resp.status_code == 200
                assert resp.headers["x-narwhal-fleet"] == "healthy"
            assert zero_engines.requests == 0
            assert healthy.requests == 15

            healthy.ready_code = 503
            deadline = time.monotonic() + 3.0
            endpoint_ready = 200
            while time.monotonic() < deadline:
                endpoint_ready = httpx.get(f"{url}/ready", timeout=1.0, trust_env=False).status_code
                if endpoint_ready == 503:
                    break
                threading.Event().wait(0.1)
            assert endpoint_ready == 503
    finally:
        zero_engines.stop()
        healthy.stop()


@NEEDS_DOCKER
@pytest.mark.slow
@pytest.mark.timeout(30)
def test_case_8_fleet_stopping_mid_load_causes_zero_failed_requests(tmp_path):
    west = SimulatedFleet("west", "shared-model", hold_s=0.01)
    east = SimulatedFleet("east", "shared-model", hold_s=0.01)
    try:
        backends = [
            balancer.FleetBackend("west", west.start(), "shared-model", weight=256),
            balancer.FleetBackend("east", east.start(), "shared-model", weight=256),
        ]
        with _running_haproxy(tmp_path, backends) as url:
            stopped_east = threading.Event()
            sent_counter = 0
            counter_lock = threading.Lock()

            def send_one(_idx: int) -> int:
                nonlocal sent_counter
                with counter_lock:
                    sent_counter += 1
                    current = sent_counter
                if current == 25 and not stopped_east.is_set():
                    stopped_east.set()
                    threading.Thread(target=lambda: east.stop(drain_s=0.3), daemon=True).start()
                resp = httpx.post(
                    f"{url}/v1/chat/completions",
                    json={"model": "shared-model", "messages": [{"role": "user", "content": "go"}]},
                    timeout=5.0,
                    trust_env=False,
                )
                return resp.status_code

            with ThreadPoolExecutor(max_workers=6) as pool:
                statuses = list(pool.map(send_one, range(120)))

            assert statuses == [200] * 120
            assert west.requests > 60
    finally:
        west.stop()
        east.stop()
