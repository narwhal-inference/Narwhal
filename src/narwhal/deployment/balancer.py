"""HAProxy configuration for the router-pair load balancer."""

from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib import resources
from urllib.parse import urlsplit

CONFIG = "haproxy.cfg"
CONTAINER_CONFIG = "/usr/local/etc/haproxy/haproxy.cfg"
CONTAINER_CERTIFICATE = "/usr/local/etc/haproxy/tls.pem"
ROUTES = "serving-routes.json"
MAX_WEIGHT = 256
# Force HTTP/1.1 on each listener. Without `proto h1`, HAProxy accepts HTTP/2 via TLS ALPN or
# a client connection preface.
HTTP1 = "proto h1"


@dataclass(frozen=True)
class FleetBackend:
    """Upstream fleet router entry for a multi-fleet HAProxy configuration."""

    name: str
    address: str
    model: str
    slots: int | None = None
    weight: int = 1
    ssl: bool = False


def _routes() -> list[dict]:
    return json.loads(resources.files(__package__).joinpath(ROUTES).read_text())["routes"]


SERVING_ROUTES = tuple((route["method"], route["path"]) for route in _routes())
PRIVATE_ROUTES = tuple(route["path"] for route in _routes() if not route.get("gateway", True))


def shipped() -> str:
    """Read the HAProxy configuration template shipped with the package."""
    return resources.files(__package__).joinpath(CONFIG).read_text()


def route_rules() -> str:
    """Build HAProxy ACL rules that deny requests outside the serving routes."""
    lines = []
    methods = sorted({method for method, _ in SERVING_ROUTES})
    for method in methods:
        paths = " ".join(path for verb, path in SERVING_ROUTES if verb == method)
        lines.append(f"    acl narwhal_{method.lower()} method {method}")
        lines.append(f"    acl narwhal_{method.lower()}_routes path {paths}")
    allowed = " || ".join(f"narwhal_{m.lower()} narwhal_{m.lower()}_routes" for m in methods)
    lines.append(f"    http-request deny deny_status 404 unless {allowed}")
    return "\n".join(lines) + "\n"


def render(text: str, bind: str, routers: tuple[str, str], tls_bind: str = "") -> str:
    """Render an HAProxy configuration with bind addresses, routers, and HTTP/1 route rules."""
    for name, address in zip(("A", "B"), routers, strict=True):
        placeholder = f"ROUTER_{name}_ADDRESS:8000"
        if text.count(placeholder) != 1:
            raise ValueError(f"{CONFIG} needs one {placeholder}")
        text = text.replace(placeholder, address)
    tls = (
        f"    bind {tls_bind} ssl crt {CONTAINER_CERTIFICATE} ssl-min-ver TLSv1.2 "
        f"alpn http/1.1 {HTTP1}\n"
        if tls_bind
        else ""
    )
    private = ""
    if tls_bind and PRIVATE_ROUTES:
        paths = " ".join(PRIVATE_ROUTES)
        private = f"    http-request deny deny_status 404 if {{ ssl_fc }} {{ path {paths} }}\n"
    text, binds = re.subn(
        r"(?m)^(\s*)bind :8000\n",
        lambda m: f"{m[1]}bind {bind} {HTTP1}\n{tls}{route_rules()}{private}",
        text,
    )
    if binds != 1:
        raise ValueError(f"{CONFIG} needs one `bind :8000`")
    return text


def scale_weights(slots: Mapping[str, int | None]) -> dict[str, int]:
    """Scale per-fleet slot totals proportionally into HAProxy server weights from 1 to 256."""
    known = {name: count for name, count in slots.items() if count is not None and count > 0}
    if not known:
        return dict.fromkeys(slots, 1)
    peak = max(known.values())
    weights: dict[str, int] = {}
    for name, count in slots.items():
        if count is None or count <= 0:
            weights[name] = 1
        else:
            weights[name] = max(1, min(MAX_WEIGHT, round(MAX_WEIGHT * count / peak)))
    return weights


def is_loopback_bind(bind: str) -> bool:
    """Return True when `bind` listens only on a loopback IP address or `localhost`."""
    raw = bind.strip()
    if not raw or raw.startswith(":"):
        return False
    parsed = urlsplit(f"http://{raw}")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _haproxy_quote(value: str) -> str:
    """Quote `value` as a double-quoted HAProxy literal string without variable expansion."""
    escaped = (
        value.replace("\\", "\\\\")
        .replace("$", "\\$")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _tls_sni_host(address: str) -> str:
    """Extract a DNS hostname for TLS SNI from `address`, or `""` for IP or Unix targets."""
    if address.startswith("unix@"):
        return ""
    host = urlsplit(f"https://{address}").hostname or ""
    if not host:
        return ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", host) else ""
    return ""


def _server_line(fleet: FleetBackend) -> str:
    """Format one HAProxy `server` directive for `fleet`."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}", fleet.name):
        raise ValueError(f"invalid HAProxy server name {fleet.name!r}")
    if not 1 <= fleet.weight <= MAX_WEIGHT:
        raise ValueError(
            f"HAProxy weight for {fleet.name} must be 1..{MAX_WEIGHT}, got {fleet.weight}"
        )
    tls = ""
    if fleet.ssl:
        sni_host = _tls_sni_host(fleet.address)
        sni = f" sni str({sni_host})" if sni_host else ""
        tls = f" ssl verify none{sni}"
    return f"    server {fleet.name} {fleet.address} weight {fleet.weight}{tls}"


def _fleet_backend_block(backend_name: str, fleets: Sequence[FleetBackend]) -> str:
    """Render one HAProxy `backend` block with `leastconn` and `/ready` HTTP 200 checks."""
    retries = max(2, min(10, len(fleets)))
    lines = [
        f"backend {backend_name}",
        "    balance leastconn",
        f"    retries {retries}",
        f"    http-request disable-l7-retry if {{ nbsrv({backend_name}) lt 2 }}",
        "    http-response set-header X-Narwhal-Fleet %s",
        "    option httpchk",
        "    http-check connect",
        "    http-check send meth GET uri /ready",
        "    http-check expect status 200",
        "    default-server check inter 200ms fall 1 rise 1",
        *(_server_line(fleet) for fleet in fleets),
    ]
    return "\n".join(lines)


def render_fleets(bind: str, fleets: Sequence[FleetBackend]) -> str:
    """Render a multi-fleet HAProxy configuration routing by `model` with `balance leastconn`."""
    if not fleets:
        raise ValueError("render_fleets requires at least one fleet")
    models: dict[str, list[FleetBackend]] = {}
    for fleet in fleets:
        if not fleet.model or not fleet.model.strip():
            raise ValueError(f"fleet {fleet.name} has no served model name")
        models.setdefault(fleet.model, []).append(fleet)
    ordered_models = list(models)
    unknown_payload = json.dumps(
        {
            "error": {
                "message": (
                    f"requested model is not served here; served models: "
                    f"{', '.join(ordered_models)}"
                ),
                "type": "invalid_request_error",
                "code": "model_not_found",
            }
        }
    )

    frontend_lines = [
        "frontend narwhal",
        f"    bind {bind} {HTTP1}",
        route_rules().rstrip("\n"),
    ]
    if PRIVATE_ROUTES:
        private_paths = " ".join(PRIVATE_ROUTES)
        frontend_lines.append(
            f"    http-request deny deny_status 404 if {{ path {private_paths} }}"
        )
    if len(ordered_models) > 1:
        models_payload = json.dumps(
            {
                "object": "list",
                "data": [
                    {"id": model_id, "object": "model", "owned_by": "narwhal"}
                    for model_id in ordered_models
                ],
            }
        )
        frontend_lines.append(
            '    http-request return status 200 content-type "application/json" '
            f"string {_haproxy_quote(models_payload)} "
            "if narwhal_get { path /v1/models } { nbsrv(narwhal_fleets) gt 0 }"
        )
    for idx, model_id in enumerate(ordered_models):
        frontend_lines.append(
            f"    acl narwhal_model_{idx}_match req.body,json_query('$.model') "
            f"-m str -- {_haproxy_quote(model_id)}"
        )
    frontend_lines.extend(
        f"    use_backend narwhal_model_{idx} if narwhal_post narwhal_model_{idx}_match"
        for idx in range(len(ordered_models))
    )
    if len(ordered_models) == 1:
        frontend_lines.append("    acl narwhal_has_model req.body,json_query('$.model') -m found")
        frontend_lines.append(
            "    use_backend narwhal_unknown_model if narwhal_post narwhal_has_model"
        )
        frontend_lines.append("    use_backend narwhal_model_0 if narwhal_post")
    else:
        frontend_lines.append("    use_backend narwhal_unknown_model if narwhal_post")
    frontend_lines.append("    default_backend narwhal_fleets")

    sections = [
        "\n".join(
            [
                "global",
                "    log stdout format raw local0",
                "    tune.bufsize 131072",
            ]
        ),
        "\n".join(
            [
                "defaults",
                "    mode http",
                "    timeout connect 1s",
                "    timeout check   1s",
                "    timeout client  10m",
                "    timeout server  10m",
                "    option http-buffer-request",
                "    option http-server-close",
                "    http-reuse never",
                "    retries 10",
                "    option redispatch 1",
                "    retry-on conn-failure 429 503",
            ]
        ),
        "\n".join(frontend_lines),
        "\n".join(
            [
                "backend narwhal_unknown_model",
                '    http-request return status 404 content-type "application/json" '
                f"string {_haproxy_quote(unknown_payload)}",
            ]
        ),
        _fleet_backend_block("narwhal_fleets", fleets),
        *(
            _fleet_backend_block(f"narwhal_model_{idx}", models[model_id])
            for idx, model_id in enumerate(ordered_models)
        ),
    ]
    return "\n\n".join(sections) + "\n"
