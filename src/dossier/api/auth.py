"""Optional shared-secret protection for the endpoints that change state.

Off by default so `make demo` and the public Space work with no setup. Set
DOSSIER_API_KEY and every state-changing route (create incident, approve or
reject, learn, alert webhook) requires it, as either `X-API-Key: <key>` or
`Authorization: Bearer <key>` (the form Alertmanager's http_config sends).

This is one shared secret, not per-person identity. The `approver` name on an
approval is still self-declared; put the service behind SSO or a gateway if you
need an attested approver.
"""
from __future__ import annotations

import hmac
import os

from fastapi import Header, HTTPException

ENV_NAME = "DOSSIER_API_KEY"


def auth_mode() -> str:
    return "api-key" if os.environ.get(ENV_NAME) else "open"


def require_api_key(
    x_api_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> None:
    expected = os.environ.get(ENV_NAME)
    if not expected:
        return
    supplied = x_api_key
    if not supplied and authorization and authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()
    if not supplied or not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise HTTPException(401, "Missing or invalid API key",
                            headers={"WWW-Authenticate": "Bearer"})
