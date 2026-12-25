"""Firebase ID-token authentication for the API.

Every non-public route depends on :func:`get_current_user`, which verifies
``Authorization: Bearer <Firebase ID token>`` with the Firebase Admin SDK.
The authenticated ``uid`` always comes from the verified token — never
from a request body, query string, or path supplied by the client.

(The legacy SQLAlchemy/JWT layer that used to sit beside this was
deleted in P1; Firebase ID tokens are the only auth.)

Runtime fix (F-9): failed authentication is throttled per IP
(app/core/ip_throttle.py). Only failures count -- a valid token is
never throttled, even from an IP over the failure budget -- and a
replayed known-bad token is rejected before verification.
"""

from __future__ import annotations

from typing import Optional

import os

from fastapi import Header, HTTPException, Request
from firebase_admin import auth as firebase_auth

from app.core.ip_throttle import (
    client_ip,
    record_auth_failure,
    replay_throttled,
)


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Invalid or expired authentication token.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _throttled(retry_after: int) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail=(
            "Too many failed authentication attempts. "
            "Please wait a bit and try again."
        ),
        headers={
            "WWW-Authenticate": "Bearer",
            "Retry-After": str(max(1, retry_after)),
        },
    )


def get_current_user(
    request: Request,
    authorization: Optional[str] = Header(default=None),
) -> dict:
    """Verify the Bearer Firebase ID token and return its decoded claims.

    Missing, malformed, invalid, or expired tokens all produce the same
    generic 401; internal verification details are never sent to clients.
    Repeated failures from one IP produce 429 (see ip_throttle).
    """
    ip = client_ip(request)
    token = ""
    if authorization:
        scheme, _, raw_token = authorization.partition(" ")
        token = raw_token.strip()
        if (
            scheme.lower() != "bearer"
            or not token
            or " " in token
            or len(token) > 8192  # Firebase ID tokens are ~1 KB
        ):
            token = ""
            retry_after = record_auth_failure(ip, "")
            if retry_after:
                raise _throttled(retry_after)
            raise _unauthorized()
    if not token:
        retry_after = record_auth_failure(ip, "")
        if retry_after:
            raise _throttled(retry_after)
        raise _unauthorized()
    # Known-bad token replayed: reject without burning a verification.
    retry_after = replay_throttled(token)
    if retry_after:
        # Still counts against the IP failure budget.
        record_auth_failure(ip, token)
        raise _throttled(retry_after)
    try:
        # check_revoked (sweep M3): a revoked/disabled user's token
        # must stop working immediately, not at expiry (up to 1h).
        # AUTH_CHECK_REVOKED=false is an operator escape hatch if the
        # extra revocation lookup ever becomes a latency problem.
        check_revoked = os.getenv(
            "AUTH_CHECK_REVOKED", "true"
        ).strip().lower() not in ("0", "false", "no")
        decoded = firebase_auth.verify_id_token(
            token, check_revoked=check_revoked
        )
    except Exception:
        retry_after = record_auth_failure(ip, token)
        if retry_after:
            raise _throttled(retry_after) from None
        raise _unauthorized() from None
    if not isinstance(decoded, dict) or not decoded.get("uid"):
        retry_after = record_auth_failure(ip, token)
        if retry_after:
            raise _throttled(retry_after)
        raise _unauthorized()
    return decoded


def require_same_uid(current_user: dict, claimed_uid: Optional[str]) -> str:
    """Return the token uid, rejecting a mismatched client-supplied uid.

    Design choice: a body/query/path uid that differs from the verified
    token uid is a hard 403 (not silently ignored), so client bugs and
    IDOR attempts are visible instead of masked. An omitted uid is fine —
    the token uid is used.
    """
    token_uid = current_user["uid"]
    if claimed_uid is not None and claimed_uid != token_uid:
        raise HTTPException(
            status_code=403,
            detail="Forbidden: you can only access your own data.",
        )
    return token_uid
