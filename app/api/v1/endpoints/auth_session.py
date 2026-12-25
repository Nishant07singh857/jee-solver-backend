"""Server-side logout: revoke the caller's refresh tokens.

Firebase sign-out on the client alone does not kill a token that was
already copied: the ID token stays valid until expiry (up to 1h).
``POST /api/v1/auth/logout`` revokes the caller's refresh tokens via
the Admin SDK, and because ``get_current_user`` verifies with
``check_revoked=True`` (AUTH_CHECK_REVOKED, default on), every ID
token issued before the revocation -- on every device -- stops
working immediately. That is the "log out everywhere" primitive.

Frontend order: call this first (while the token still verifies),
then Firebase ``signOut`` + local session cleanup. The uid always
comes from the verified token; there is no way to revoke someone
else's tokens through this route.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException
from firebase_admin import auth as firebase_auth

from app.core.rate_limit import enforce_write_rate_limit

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/logout")
def logout(current_user: dict = Depends(enforce_write_rate_limit)):
    uid = current_user["uid"]
    try:
        firebase_auth.revoke_refresh_tokens(uid)
    except Exception:
        # Never claim a revocation that did not happen: the client
        # must know the server-side token may still be alive.
        logger.exception("refresh-token revocation failed")
        raise HTTPException(
            status_code=503,
            detail=(
                "Could not revoke your session right now. "
                "Please try again."
            ),
        ) from None
    logger.info("refresh tokens revoked for uid %s", uid)
    return {"success": True, "revoked": True}
