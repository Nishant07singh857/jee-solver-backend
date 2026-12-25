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


def _allowed_admin_uids() -> set:
    """Operator uids from the environment (comma-separated).

    ``ADMIN_ALLOWED_UIDS`` is the admin-panel list;
    ``METRICS_ALLOWED_UIDS`` is the older metrics-only list. Both are
    honoured by the one shared gate below so an operator configured
    for metrics before the admin panel existed keeps working, and
    there is exactly one place that decides who is an admin.
    """
    allowed = set()
    for name in ("ADMIN_ALLOWED_UIDS", "METRICS_ALLOWED_UIDS"):
        allowed.update(
            uid.strip()
            for uid in os.getenv(name, "").split(",")
            if uid.strip()
        )
    return allowed


def is_admin_user(current_user: dict) -> bool:
    """True iff the verified token carries admin rights.

    Either the ``admin`` custom claim is exactly ``True`` (set only
    via the Firebase Admin SDK -- see scripts/set_admin_claim.py; a
    client can never mint it, and ``admin: "true"``/``1`` do not
    count) or the token uid is on the operator env allowlist.
    """
    if current_user.get("admin") is True:
        return True
    uid = current_user.get("uid")
    return bool(uid) and uid in _allowed_admin_uids()


def require_admin(
    current_user: dict, detail: str = "Admin access required."
) -> dict:
    """Return ``current_user`` if admin, else raise 403.

    Callers must already have authenticated the caller (the usual
    ``enforce_*_rate_limit`` dependency, which wraps
    :func:`get_current_user`): no token is a 401 there, a signed-in
    non-admin is a 403 here.
    """
    if not is_admin_user(current_user):
        raise HTTPException(status_code=403, detail=detail)
    return current_user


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
