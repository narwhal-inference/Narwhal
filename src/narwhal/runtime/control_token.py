"""Router control token validation, bearer headers, and constant-time checks."""

from __future__ import annotations

import hmac
import os
import re
from collections.abc import Mapping

ROUTER_TOKEN_ENV = "NARWHAL_ROUTER_TOKEN"  # noqa: S105
HEX_DIGITS = 64
BASE64URL_CHARACTERS = 43
GENERATE = "python -c 'import secrets; print(secrets.token_hex(32))'"


UNAUTHENTICATED_ERROR = {
    "error": {
        "message": (
            "this route needs the router control token: send it as "
            f"'Authorization: Bearer <token>', the value of {ROUTER_TOKEN_ENV} on the router"
        ),
        "type": "unauthenticated",
        "code": "router_token_required",
    }
}


def token_problem(token: str, name: str = ROUTER_TOKEN_ENV) -> str | None:
    """Return a rejection reason, or None if the token holds at least 32 random bytes."""
    if not token:
        return f"set {name} to the router control token; generate one with {GENERATE}"
    if re.fullmatch(r"[0-9a-fA-F]+", token):
        if len(token) >= HEX_DIGITS:
            return None
    elif re.fullmatch(r"[A-Za-z0-9_-]+", token) and len(token) >= BASE64URL_CHARACTERS:
        return None
    return (
        f"{name} must hold at least 32 random bytes: {HEX_DIGITS} hex digits or "
        f"{BASE64URL_CHARACTERS} base64url characters; generate one with {GENERATE}"
    )


def read_token(env: Mapping[str, str] = os.environ, name: str = ROUTER_TOKEN_ENV) -> str:
    """Read and validate the router control token from the environment."""
    token = env.get(name, "")
    if problem := token_problem(token, name):
        raise ValueError(problem)
    return token


def headers(token: str) -> dict[str, str]:
    """Build the Bearer Authorization header for the control token."""
    return {"Authorization": f"Bearer {token}"}


def signature_matches(given: str | None, expected: str) -> bool:
    """Return True when the given ASCII signature matches in constant time."""
    if not given or not given.isascii():
        return False
    return hmac.compare_digest(given, expected)


def authorized(header: str | None, token: str) -> bool:
    """Return True when the Authorization header carries the control token as Bearer."""
    scheme, _, given = (header or "").partition(" ")
    return hmac.compare_digest(
        given.encode() if scheme.lower() == "bearer" else b"", token.encode()
    )
