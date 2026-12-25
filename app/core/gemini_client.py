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
(``GEMINI_TIMEOUT_SECONDS``, default 25 -- inside the frontend's 30s
request timeout, so a slow provider answers 502/504 instead of the
client giving up first) and an output-token cap, and oversized
prompts are refused before they reach the provider, so a single
request cannot hang a worker or run up unbounded cost.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading

from google import genai
from google.genai import types

logger = logging.getLogger(__name__)

GEMINI_MODEL = "gemini-2.5-flash"
MAX_PROMPT_CHARS = 100_000
MAX_OUTPUT_TOKENS = 4096
DEFAULT_TIMEOUT_SECONDS = 25

# One SDK client per API key, reused across calls (sweep M17: a new
# client per call leaked connections and paid setup every time).
_client_lock = threading.Lock()
_client = None
_client_key_hash = None


def _get_client(api_key: str):
    global _client, _client_key_hash
    key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    with _client_lock:
        if _client is None or _client_key_hash != key_hash:
            old = _client
            _client = genai.Client(api_key=api_key)
            _client_key_hash = key_hash
            if old is not None:
                try:
                    old.close()
                except Exception:
                    pass
        return _client


def _model_name() -> str:
    model = os.getenv("GEMINI_MODEL", "").strip() or GEMINI_MODEL
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", model):
        logger.warning("Ignoring invalid GEMINI_MODEL value")
        return GEMINI_MODEL
    return model


def _output_token_cap() -> int:
    try:
        configured = int(os.getenv("AI_MAX_OUTPUT_TOKENS", "") or MAX_OUTPUT_TOKENS)
    except ValueError:
        configured = MAX_OUTPUT_TOKENS
    return max(128, min(configured, 8192))


class GeminiNotConfigured(RuntimeError):
    """GEMINI_API_KEY is missing; callers map this to their 5xx."""


def generate_text(contents, timeout_seconds=None) -> str:
    """Generate text from a prompt string or [prompt, PIL image] list.

    Raises GeminiNotConfigured when no API key is set. Any SDK/network
    error propagates to the caller, which already maps failures to a
    generic client-facing message (internal detail stays in logs).
    ``timeout_seconds`` overrides the env/default timeout for this
    call only (callers sharing one deadline across sequential calls
    pass the time remaining).
    """
    # Prompt cap applies to every shape (M17): a bare string and a
    # [prompt, image] list alike.
    prompt_chars = (
        len(contents) if isinstance(contents, str)
        else sum(len(c) for c in contents if isinstance(c, str))
        if isinstance(contents, (list, tuple)) else 0
    )
    if prompt_chars > MAX_PROMPT_CHARS:
        raise ValueError("Prompt exceeds the maximum allowed size")
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        logger.error("GEMINI_API_KEY is not configured")
        raise GeminiNotConfigured("GEMINI_API_KEY is not configured")
    if timeout_seconds is None:
        try:
            timeout_seconds = int(
                os.getenv("GEMINI_TIMEOUT_SECONDS", "")
                or DEFAULT_TIMEOUT_SECONDS
            )
            if timeout_seconds <= 0:
                timeout_seconds = DEFAULT_TIMEOUT_SECONDS
        except ValueError:
            timeout_seconds = DEFAULT_TIMEOUT_SECONDS
    timeout_ms = max(1, int(float(timeout_seconds) * 1000))
    client = _get_client(api_key)
    response = client.models.generate_content(
        model=_model_name(),
        contents=contents,
        config=types.GenerateContentConfig(
            max_output_tokens=_output_token_cap(),
            http_options=types.HttpOptions(
                timeout=timeout_ms  # SDK expects ms
            ),
        ),
    )
    return response.text or ""
