"""Which door a request came through: the operator's own machine, or the public site."""

from __future__ import annotations

from fastapi import Request

# Requests that arrive through the public reverse proxy carry this header, set by the proxy itself and
# never taken from the client. The public site only reads, so that door accepts reads alone, and even among
# reads it refuses sign-in, personal data and every role's workspace.
PUBLIC_CHANNEL_HEADER = "x-ramcove-channel"
PUBLIC_METHODS = ("GET", "HEAD")
PUBLIC_DENY = (
    "/v1/auth/",
    "/v1/miner/",
    "/v1/demo/",
    "/v1/worker/",
    "/v1/appeals",
    "/v1/validator/",
    "/docs",
    "/redoc",
    "/openapi.json",
)


# The miner door: the public proxy also forwards the miner tool's own routes, so miners can submit from their
# own machines. It stamps those requests "miner", and the API serves that door only this list: the public
# reads the tool needs, sign-in with a hotkey, and the miner's own routes. Anything else is refused here
# as well as at the proxy.
MINER_CHANNEL = "miner"
MINER_ALLOWED = (
    ("GET", "/v1/meta"),
    ("GET", "/v1/profile"),
    ("GET", "/v1/champion-code"),
    ("GET", "/v1/champions/"),
    ("GET", "/v1/submissions/"),
    ("POST", "/v1/auth/challenge"),
    ("POST", "/v1/auth/verify"),
    ("GET", "/v1/auth/me"),
    ("GET", "/v1/miner/"),
    ("POST", "/v1/miner/"),
)


def channel(request: Request) -> str | None:
    return request.headers.get(PUBLIC_CHANNEL_HEADER)


def is_public(request: Request) -> bool:
    """Through the public proxy as a reader. An unknown stamp is treated the same way: fail closed."""
    c = channel(request)
    return c is not None and c != MINER_CHANNEL


def miner_door_allows(method: str, path: str) -> bool:
    method = "GET" if method == "HEAD" else method
    return any(
        method == m and (path == p or (p.endswith("/") and path.startswith(p) and ".." not in path))
        for m, p in MINER_ALLOWED
    )
