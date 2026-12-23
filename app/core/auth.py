"""Firebase ID-token authentication for the API.

Every non-public route depends on :func:`get_current_user`, which verifies
``Authorization: Bearer <Firebase ID token>`` with the Firebase Admin SDK.
The authenticated ``uid`` always comes from the verified token — never
from a request body, query string, or path supplied by the client.

(The legacy SQLAlchemy/JWT layer that used to sit beside this was
deleted in P1; Firebase ID tokens are the only auth.)
"""

from __future__ import annotations

from typing import Optional

from fastapi import Header, HTTPException
from firebase_admin import auth as firebase_auth

_UNAUTHORIZED = HTTPException(
    status_code=401,
    detail="Invalid or expired authentication token.",
    headers={"WWW-Authenticate": "Bearer"},
)


def get_current_user(
    authorization: Optional[str] = Header(default=None),
) -> dict:
    """Verify the Bearer Firebase ID token and return its decoded claims.

    Missing, malformed, invalid, or expired tokens all produce the same
    generic 401; internal verification details are never sent to clients.
    """
    if not authorization:
        raise _UNAUTHORIZED
    scheme, _, token = authorization.partition(" ")
    token = token.strip()
    if (
        scheme.lower() != "bearer"
        or not token
        or " " in token
        or len(token) > 8192  # Firebase ID tokens are ~1 KB
    ):
        raise _UNAUTHORIZED
    try:
        decoded = firebase_auth.verify_id_token(token)
    except Exception:
        raise _UNAUTHORIZED from None
    if not isinstance(decoded, dict) or not decoded.get("uid"):
        raise _UNAUTHORIZED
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
