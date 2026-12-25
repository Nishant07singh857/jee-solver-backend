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


# The only two provider-failure messages a client ever sees. Raw
# provider detail (e.g. "400 API key not valid ... generativelanguage
# .googleapis.com") is server-log only -- it reached students on the
# old live deploy, which is exactly what this mapping prevents.
# main.py's 5xx handler passes these exact strings through and
# replaces every other 5xx detail with a generic message.
AI_NOT_CONFIGURED_DETAIL = (
    "AI service is not configured right now. Please try again later."
)
AI_UNAVAILABLE_DETAIL = (
    "AI service is unavailable right now. Please try again later."
)


class GeminiNotConfigured(RuntimeError):
    """GEMINI_API_KEY missing OR rejected by the provider as invalid.

    Callers map this to 503 + AI_NOT_CONFIGURED_DETAIL: the honest
    signal that an operator must fix the key, not that the student
    should retry in a few seconds.
    """


class GeminiUnavailable(RuntimeError):
    """Provider failed for a non-configuration reason (quota, 5xx,
    network). Callers map this to 502 + AI_UNAVAILABLE_DETAIL."""


_SECRET_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z_-]+"),
    re.compile(r"gsk_[0-9A-Za-z_-]+"),
    re.compile(r"(?i)bearer\s+\S+"),
    re.compile(r"(?i)(api[_-]?key|x-goog-api-key)(\s*[:=]\s*)\S+"),
)


def sanitize_provider_detail(text, secret=None) -> str:
    """Provider error text safe for server logs: key material removed.

    The configured key value itself is stripped first, then common
    key shapes, so a provider echoing the credential back can never
    land it in logs. Capped so one error cannot flood the log.
    """
    cleaned = str(text or "")
    if secret:
        cleaned = cleaned.replace(str(secret), "[redacted]")
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub(
            lambda m: (
                m.group(1) + m.group(2) + "[redacted]"
                if m.lastindex and m.lastindex >= 2 else "[redacted]"
            ),
            cleaned,
        )
    return cleaned[:500]


_INVALID_KEY_MARKERS = (
    "api key not valid",
    "api_key_invalid",
    "invalid api key",
    "api key expired",
    "api key is invalid",
    "invalid_api_key",
)


def is_invalid_key_error(exc) -> bool:
    """True when a provider error means the API key itself is bad.

    401/403 from an AI provider is an auth/config problem. A 400
    only counts with an explicit key marker -- a plain 400 can be a
    malformed prompt, and calling that "not configured" would send
    the operator chasing the wrong fix.
    """
    status = None
    for attr in ("code", "status_code", "status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            status = value
            break
    response = getattr(exc, "response", None)
    if status is None and response is not None:
        value = getattr(response, "status_code", None)
        if isinstance(value, int):
            status = value
    text = str(exc).lower()
    if response is not None:
        text += " " + str(getattr(response, "text", "") or "").lower()
    if any(marker in text for marker in _INVALID_KEY_MARKERS):
        return True
    return status in (401, 403)


def generate_text(contents, timeout_seconds=None) -> str:
    """Generate text from a prompt string or [prompt, PIL image] list.

    Raises GeminiNotConfigured when no API key is set or the provider
    rejects it as invalid, GeminiUnavailable for any other provider
    failure. The raw provider detail is logged here (sanitised, key
    value never) and never propagates to callers/clients.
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
    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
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
    try:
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
    except Exception as exc:
        # Raw detail -> server log only, sanitised. The client gets
        # one of the two clean messages above, never this text and
        # never a fabricated answer.
        logger.error(
            "Gemini provider error (%s): %s",
            type(exc).__name__,
            sanitize_provider_detail(exc, api_key),
        )
        if is_invalid_key_error(exc):
            raise GeminiNotConfigured(
                "GEMINI_API_KEY was rejected by the provider"
            ) from None
        raise GeminiUnavailable("Gemini provider call failed") from None
    return response.text or ""
