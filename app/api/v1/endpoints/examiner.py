import logging

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool

from app.core.gemini_client import (
    AI_NOT_CONFIGURED_DETAIL,
    GeminiNotConfigured,
    generate_text,
)
from app.core.rate_limit import enforce_heavy_llm_rate_limit
from app.core.upload_validation import read_validated_image

logger = logging.getLogger(__name__)

router = APIRouter()

@router.post("/check-attempt")
async def check_attempt(file: UploadFile = File(...), current_user: dict = Depends(enforce_heavy_llm_rate_limit)):
    # Validate type/size/pixels before any AI call (400/413 on bad files).
    image = await read_validated_image(file)
    try:

        prompt = (
            "You are an expert IIT JEE Examiner. The attached image contains a student's handwritten attempt at a Physics, Chemistry, or Math question. "
            "Your job is NOT just to provide the correct solution. Your job is to act like a strict but helpful teacher: "
            "1. Read the student's steps. "
            "2. Identify the EXACT step where they made a mistake (e.g., calculation error, wrong formula, conceptual mistake). "
            "3. If their approach is completely correct, congratulate them! "
            "4. If there is a mistake, explain why it's wrong and then provide the correct next steps to reach the final answer. "
            "Keep the tone encouraging."
        )

        feedback = await run_in_threadpool(
            generate_text, [prompt, image]
        )
        return {"feedback": feedback}

    except HTTPException:
        raise
    except GeminiNotConfigured:
        raise HTTPException(status_code=503, detail=AI_NOT_CONFIGURED_DETAIL)
    except Exception:
        # Upstream provider failure is a 502 (like mentor/ask), not a
        # 500. Detail is generic; main.py adds the clean envelope.
        logger.exception("AI examiner request failed")
        raise HTTPException(
            status_code=502,
            detail="AI examiner is unavailable right now. Please try again later.",
        ) from None
