"""Examiner endpoint: closed.

AI is used only for JARVIS (mentor) and photo scanning
(solutions/photo-solve). The handwritten-solution examiner AI
path is retired; the route stays as an honest 410 so old clients
get a clear signal instead of a fake feedback string.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException

from app.core.rate_limit import enforce_write_rate_limit

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/check-attempt")
async def check_attempt(
    current_user: dict = Depends(enforce_write_rate_limit),
):
    # File param jaan-boojh kar nahi hai: band route ko multipart
    # parse/spool karne ki zaroorat nahi, seedha 410 mile.
    raise HTTPException(
        status_code=410,
        detail=(
            "AI examiner is closed. Use photo scanning to solve a "
            "question from its photo, or ask JARVIS for doubts."
        ),
    )
