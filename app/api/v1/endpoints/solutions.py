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

@router.post("/solve-image")
async def solve_doubt_from_image(file: UploadFile = File(...), current_user: dict = Depends(enforce_heavy_llm_rate_limit)):
    """
    Receives an image of a math problem, processes it, and returns a solution.
    The upload is verified as a real image (not just by Content-Type)
    and size/pixel capped before any AI call.
    """
    image = await read_validated_image(file)
    try:

        prompt = (
            "You are an expert IIT JEE Tutor. The attached image contains a student's doubt (a Physics, Chemistry, or Math question). "
            "Please provide a clear, step-by-step solution to this problem. "
            "Explain the concepts and formulas used so the student can learn from it."
        )

        solution = await run_in_threadpool(
            generate_text, [prompt, image]
        )
        return {
            "original_query": "Image Upload",
            "solution": solution,
        }

    except HTTPException:
        raise
    except GeminiNotConfigured:
        raise HTTPException(status_code=503, detail=AI_NOT_CONFIGURED_DETAIL)
    except Exception:
        # Upstream provider failure is a 502 (like mentor/ask), not a
        # 500: the fault is the AI provider, not this server. Detail
        # is generic; main.py's handler adds the clean envelope.
        logger.exception("AI image solver request failed")
        raise HTTPException(
            status_code=502,
            detail="AI solver is unavailable right now. Please try again later.",
        ) from None
