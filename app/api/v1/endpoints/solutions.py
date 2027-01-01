import logging
from functools import partial

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool

from app.core.ai_client import (
    AI_NOT_CONFIGURED_DETAIL,
    AINotConfigured,
    generate_text,
)
from app.core.answer_format import (
    ANSWER_MIN_OUTPUT_TOKENS,
    ENGLISH_ANSWER_FORMAT,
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
            "You are an expert IIT JEE Tutor. The attached image "
            "contains a student's doubt (a Physics, Chemistry, or "
            "Math question). Read the question from the image "
            "carefully, including every number, unit, symbol and "
            "option; do not invent data that is not in the image. "
            "Write the answer in English.\n"
            + ENGLISH_ANSWER_FORMAT
        )

        solution = await run_in_threadpool(
            partial(
                generate_text, [prompt, image],
                min_output_tokens=ANSWER_MIN_OUTPUT_TOKENS,
            )
        )
        return {
            "original_query": "Image Upload",
            "solution": solution,
        }

    except HTTPException:
        raise
    except AINotConfigured:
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
