"""HAProxy configuration for the router-pair load balancer."""

from __future__ import annotations

import json
import re
from importlib import resources

CONFIG = "haproxy.cfg"
CONTAINER_CONFIG = "/usr/local/etc/haproxy/haproxy.cfg"
CONTAINER_CERTIFICATE = "/usr/local/etc/haproxy/tls.pem"
ROUTES = "serving-routes.json"
# Force HTTP/1.1 on each listener. Without `proto h1`, HAProxy accepts HTTP/2 via TLS ALPN or
# a client connection preface.
HTTP1 = "proto h1"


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
