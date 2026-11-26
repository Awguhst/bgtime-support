"""API key authentication for every /v1 endpoint.

When API_KEYS is set, callers present one of the keys either as `X-API-Key: <key>` or as
`Authorization: Bearer <key>`. Keys are compared in constant time; the log shows a short fingerprint of
the key, never the key. When API_KEYS is empty the API is open (a warning is logged at startup).
"""
from __future__ import annotations

import hashlib
import secrets

from fastapi import HTTPException, Request, Security
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False, description="An API key from API_KEYS")
bearer_scheme = HTTPBearer(auto_error=False, description="The same API key as a bearer token")


def fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:8]


async def require_api_key(
    request: Request,
    header_key: str | None = Security(api_key_header),
    bearer: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
) -> str | None:
    keys = request.app.state.settings.api_key_set
    if not keys:  # API_KEYS not configured: open access
        request.state.api_key_id = "none"
        return None
    presented = (header_key or (bearer.credentials if bearer else "") or "").strip()
    valid = presented and any(secrets.compare_digest(presented.encode(), k.encode()) for k in keys)
    if not valid:
        raise HTTPException(status_code=401, detail="Missing or invalid API key",
                            headers={"WWW-Authenticate": "Bearer"})
    request.state.api_key_id = fingerprint(presented)
    return presented
