"""Single entry point for Gemini text/vision generation (P2).

Migrated from the deprecated ``google-generativeai`` SDK
(``genai.configure`` + ``GenerativeModel``) to the supported
``google-genai`` SDK (``google.genai.Client``). Every endpoint that
used the old SDK now calls :func:`generate_text` here, so the SDK
surface is one function instead of five copies, and tests mock this
one seam -- no test ever makes a real Gemini call.

Note: ``questions.py`` still talks to Gemini/Groq over plain HTTPS
(``requests``) for quiz generation; that path never used the SDK and
is unchanged.

P3 re-audit hardening: every call carries a timeout
(``GEMINI_TIMEOUT_SECONDS``, default 60) and an output-token cap, and
oversized prompts are refused before they reach the provider, so a
single request cannot hang a worker or run up unbounded cost.
"""

from __future__ import annotations

import logging
import os

from google import genai
from google.genai import types

logger = logging.getLogger(__name__)

GEMINI_MODEL = "gemini-2.5-flash"
MAX_PROMPT_CHARS = 100_000
MAX_OUTPUT_TOKENS = 4096
DEFAULT_TIMEOUT_SECONDS = 60


class GeminiNotConfigured(RuntimeError):
    """GEMINI_API_KEY is missing; callers map this to their 5xx."""


def generate_text(contents) -> str:
    """Generate text from a prompt string or [prompt, PIL image] list.

    Raises GeminiNotConfigured when no API key is set. Any SDK/network
    error propagates to the caller, which already maps failures to a
    generic client-facing message (internal detail stays in logs).
    """
    if isinstance(contents, str) and len(contents) > MAX_PROMPT_CHARS:
        raise ValueError("Prompt exceeds the maximum allowed size")
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        logger.error("GEMINI_API_KEY is not configured")
        raise GeminiNotConfigured("GEMINI_API_KEY is not configured")
    try:
        timeout_seconds = int(
            os.getenv("GEMINI_TIMEOUT_SECONDS", "")
            or DEFAULT_TIMEOUT_SECONDS
        )
        if timeout_seconds <= 0:
            timeout_seconds = DEFAULT_TIMEOUT_SECONDS
    except ValueError:
        timeout_seconds = DEFAULT_TIMEOUT_SECONDS
    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=contents,
        config=types.GenerateContentConfig(
            max_output_tokens=MAX_OUTPUT_TOKENS,
            http_options=types.HttpOptions(
                timeout=timeout_seconds * 1000  # SDK expects ms
            ),
        ),
    )
    return response.text or ""
