"""Single AI provider layer: Nemotron VL first, Groq backup.

Both providers speak the OpenAI-compatible chat-completions shape
over plain HTTPS (``requests``), so no provider SDK is needed:

1. NVIDIA Nemotron 3.5 Super VL 120B (``NVIDIA_API_KEY``,
   model override ``NVIDIA_MODEL``) -- text and photo/vision.
2. Groq (``GROQ_API_KEY``, model override ``GROQ_MODEL``) --
   fast backup when Nemotron fails or times out. Groq needs a
   browser-like User-Agent header or its edge returns 403.

One overall deadline (``AI_TIMEOUT_SECONDS``, default 25, hard
cap 25 -- inside the frontend's 30s request timeout) covers both
attempts: when both providers are configured the primary gets
the first slice of the budget so a hang still leaves time for
the backup, and a response landing after the deadline is a
failure, not a late success. Raw provider detail is server-log
only (sanitised, key value never); callers/clients only ever see
the two clean detail strings below.
"""

from __future__ import annotations

import base64
import io
import logging
import os
import re
import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)

NVIDIA_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
NVIDIA_DEFAULT_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_DEFAULT_MODEL = "qwen/qwen3.8-27b"
# Vision fallback on Groq (the text backup models cannot see photos).
GROQ_DEFAULT_VISION_MODEL = "meta-llama/llama-4-scout-17b-16e-instruct"

MAX_PROMPT_CHARS = 100_000
# Default cap sized for a full step-wise answer (given -> steps ->
# Final Answer -> Remember) so it is not cut off mid-working;
# answer calls also pass a floor (app/core/answer_format.py).
MAX_OUTPUT_TOKENS = 4096
DEFAULT_TIMEOUT_SECONDS = 25
HARD_TIMEOUT_CAP_SECONDS = 25.0
# Share of the budget the primary may consume when a backup is
# configured, so a primary hang still leaves the backup time.
_PRIMARY_BUDGET_SHARE = 0.6

_GROQ_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

_SESSION = requests.Session()
_SESSION.mount(
    "https://",
    HTTPAdapter(
        # No transport retry: LLM POSTs are not idempotent and a
        # retry restarts the timeout clock. The one bounded retry
        # is the Nemotron -> Groq fallback inside one deadline.
        max_retries=Retry(total=0, raise_on_status=False)
    ),
)

# The only two provider-failure messages a client ever sees.
# main.py's 5xx handler passes these exact strings through and
# replaces every other 5xx detail with a generic message.
AI_NOT_CONFIGURED_DETAIL = (
    "AI service is not configured right now. Please try again later."
)
AI_UNAVAILABLE_DETAIL = (
    "AI service is unavailable right now. Please try again later."
)


class AINotConfigured(RuntimeError):
    """No provider key set, or every configured key was rejected.

    Callers map this to 503 + AI_NOT_CONFIGURED_DETAIL: an operator
    must fix the key, retrying in a few seconds will not help.
    """


class AIUnavailable(RuntimeError):
    """Providers failed for a non-configuration reason (quota, 5xx,
    network, timeout). Callers map this to 502/504 +
    AI_UNAVAILABLE_DETAIL."""


class AITimeout(AIUnavailable):
    """The overall deadline was spent. Callers may map to 504."""


_SECRET_PATTERNS = (
    re.compile(r"gsk_[0-9A-Za-z_-]+"),
    re.compile(r"nvapi-[0-9A-Za-z_-]+"),
    re.compile(r"(?i)bearer\s+\S+"),
    re.compile(r"(?i)(api[_-]?key)(\s*[:=]\s*)\S+"),
)


def sanitize_provider_detail(text, secret=None) -> str:
    """Provider error text safe for server logs: key material removed."""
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
    "incorrect api key",
    "unauthorized",
)


def is_invalid_key_error(exc) -> bool:
    """True when a provider error means the API key itself is bad.

    401/403 from an AI provider is an auth/config problem. A 400
    only counts with an explicit key marker -- a plain 400 can be
    a malformed prompt.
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
    if status in (401, 403):
        return True
    return status == 400 and any(m in text for m in _INVALID_KEY_MARKERS)


def _model(env_name: str, default: str) -> str:
    model = os.getenv(env_name, "").strip() or default
    if not re.fullmatch(r"[A-Za-z0-9._/-]{1,120}", model):
        logger.warning("Ignoring invalid %s value", env_name)
        return default
    return model


def _output_token_cap(floor: int = 0) -> int:
    try:
        configured = int(os.getenv("AI_MAX_OUTPUT_TOKENS", "") or MAX_OUTPUT_TOKENS)
    except ValueError:
        configured = MAX_OUTPUT_TOKENS
    return max(128, min(max(configured, floor), 8192))


def _budget_seconds(timeout_seconds) -> float:
    if timeout_seconds is None:
        try:
            timeout_seconds = float(
                os.getenv("AI_TIMEOUT_SECONDS", "") or DEFAULT_TIMEOUT_SECONDS
            )
        except ValueError:
            timeout_seconds = DEFAULT_TIMEOUT_SECONDS
    try:
        budget = float(timeout_seconds)
    except (TypeError, ValueError):
        budget = DEFAULT_TIMEOUT_SECONDS
    if budget != budget or budget <= 0:  # NaN / non-positive
        budget = DEFAULT_TIMEOUT_SECONDS
    return min(budget, HARD_TIMEOUT_CAP_SECONDS)


def ai_configured() -> bool:
    """True when at least one provider key is present (health)."""
    return bool(
        (os.getenv("NVIDIA_API_KEY") or "").strip()
        or (os.getenv("GROQ_API_KEY") or "").strip()
    )


def _providers(has_image: bool):
    """Configured providers in order: Nemotron VL, then Groq."""
    providers = []
    nvidia_key = (os.getenv("NVIDIA_API_KEY") or "").strip()
    if nvidia_key:
        providers.append({
            "name": "nemotron",
            "url": NVIDIA_URL,
            "key": nvidia_key,
            "model": _model("NVIDIA_MODEL", NVIDIA_DEFAULT_MODEL),
            "headers": {},
        })
    groq_key = (os.getenv("GROQ_API_KEY") or "").strip()
    if groq_key:
        model = (
            _model("GROQ_VISION_MODEL", GROQ_DEFAULT_VISION_MODEL)
            if has_image
            else _model("GROQ_MODEL", GROQ_DEFAULT_MODEL)
        )
        providers.append({
            "name": "groq",
            "url": GROQ_URL,
            "key": groq_key,
            "model": model,
            "headers": {"User-Agent": _GROQ_USER_AGENT},
        })
    return providers


def _image_data_url(image) -> str:
    """PIL image -> data URL for the OpenAI vision content shape."""
    buffer = io.BytesIO()
    fmt = (getattr(image, "format", None) or "JPEG").upper()
    if fmt not in ("JPEG", "PNG", "WEBP"):
        fmt = "JPEG"
    to_save = image
    if fmt == "JPEG" and getattr(image, "mode", "RGB") not in ("RGB", "L"):
        to_save = image.convert("RGB")
    to_save.save(buffer, format=fmt)
    mime = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}[fmt]
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _messages(contents):
    """Prompt string or [prompt, PIL image] -> chat messages."""
    if isinstance(contents, str):
        return [{"role": "user", "content": contents}], False
    parts = []
    has_image = False
    for item in contents:
        if isinstance(item, str):
            parts.append({"type": "text", "text": item})
        else:
            has_image = True
            parts.append({
                "type": "image_url",
                "image_url": {"url": _image_data_url(item)},
            })
    if not has_image:
        text = "\n".join(p["text"] for p in parts)
        return [{"role": "user", "content": text}], False
    return [{"role": "user", "content": parts}], True


def chat_completion(contents, timeout_seconds=None, force_json=False,
                    min_output_tokens=0, temperature=0.7,
                    output_token_cap=None) -> dict:
    """One chat completion: Nemotron first, Groq backup.

    Returns ``{"provider": name, "data": <OpenAI-shaped body>}``.
    Raises AINotConfigured (no key / every key rejected),
    AITimeout (deadline spent), AIUnavailable (anything else).
    Raw provider detail never propagates.
    """
    prompt_chars = (
        len(contents) if isinstance(contents, str)
        else sum(len(c) for c in contents if isinstance(c, str))
        if isinstance(contents, (list, tuple)) else 0
    )
    if prompt_chars > MAX_PROMPT_CHARS:
        raise ValueError("Prompt exceeds the maximum allowed size")
    messages, has_image = _messages(contents)
    if force_json:
        messages.insert(0, {
            "role": "system",
            "content": (
                "You are a JSON generating API. Always return a "
                "valid JSON object/array."
            ),
        })
    providers = _providers(has_image)
    if not providers:
        logger.error("No AI provider key configured (NVIDIA_API_KEY / GROQ_API_KEY)")
        raise AINotConfigured("No AI provider key is configured")

    budget = _budget_seconds(timeout_seconds)
    deadline = time.monotonic() + budget
    saw_invalid_key = False
    saw_timeout = False

    for index, provider in enumerate(providers):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            saw_timeout = True
            break
        # Primary leaves room for the backup; last provider gets
        # everything that is left.
        attempt_timeout = (
            remaining * _PRIMARY_BUDGET_SHARE
            if index < len(providers) - 1 else remaining
        )
        headers = {
            "Authorization": f"Bearer {provider['key']}",
            "Content-Type": "application/json",
            **provider["headers"],
        }
        payload = {
            "model": provider["model"],
            "messages": messages,
            "temperature": temperature,
            "max_tokens": (output_token_cap if output_token_cap is not None
                           else _output_token_cap(min_output_tokens)),
        }
        if force_json and provider["name"] == "groq":
            payload["response_format"] = {"type": "json_object"}
        try:
            resp = _SESSION.post(
                provider["url"], headers=headers, json=payload,
                timeout=attempt_timeout,
            )
            resp.raise_for_status()
            data = resp.json()
        except requests.exceptions.Timeout:
            saw_timeout = True
            logger.error("%s timeout; trying backup if any", provider["name"])
            continue
        except ValueError:
            logger.error("%s returned a non-JSON response", provider["name"])
            continue
        except requests.exceptions.RequestException as exc:
            logger.error(
                "%s provider error (%s): %s",
                provider["name"], type(exc).__name__,
                sanitize_provider_detail(
                    getattr(getattr(exc, "response", None), "text", "")
                    or exc,
                    provider["key"],
                ),
            )
            if is_invalid_key_error(exc):
                saw_invalid_key = True
            continue
        if time.monotonic() > deadline:
            saw_timeout = True
            logger.error("%s answered after the deadline", provider["name"])
            continue
        if not extract_text({"data": data}):
            # HTTP 200 with empty/error-shaped content is a provider
            # failure, not a success: fall through to the backup.
            logger.error(
                "%s returned an empty completion; trying backup if any",
                provider["name"],
            )
            continue
        return {"provider": provider["name"], "data": data}

    if saw_invalid_key and not saw_timeout:
        raise AINotConfigured("Every configured AI provider key was rejected")
    if saw_timeout:
        raise AITimeout("AI providers timed out")
    raise AIUnavailable("AI provider call failed")


def extract_text(ai_resp: dict) -> str:
    """Text out of an OpenAI-shaped chat completion body.

    Provider payloads are untrusted shape-wise: empty/missing
    choices/message/content yields "" (callers 502/fallback),
    never an IndexError 500. Reasoning models may put the answer
    after a think block; the visible content is what counts.
    """
    data = ai_resp.get("data", ai_resp) if isinstance(ai_resp, dict) else {}
    choices = data.get("choices") or [{}]
    message = (choices[0] or {}).get("message", {}) or {}
    text = message.get("content", "") or ""
    text = text.strip() if isinstance(text, str) else ""
    if "</think>" in text:
        text = text.rsplit("</think>", 1)[-1].strip()
    if text.startswith("```"):
        text = text.strip().strip("`")
        text = text.replace("json", "", 1).strip()
    return text


def generate_text(contents, timeout_seconds=None,
                  min_output_tokens=0) -> str:
    """Generate text from a prompt string or [prompt, PIL image] list.

    ``min_output_tokens`` floors the output cap (answer calls pass
    it so a step-wise answer cannot be truncated by a low
    ``AI_MAX_OUTPUT_TOKENS``); the overall deadline is unchanged.
    Raises AINotConfigured / AITimeout / AIUnavailable; the raw
    provider detail is logged (sanitised) and never propagates.
    An empty completion is AIUnavailable, not a fabricated answer.
    """
    result = chat_completion(
        contents, timeout_seconds=timeout_seconds,
        min_output_tokens=min_output_tokens,
    )
    text = extract_text(result)
    if not text:
        logger.error("%s returned an empty completion", result["provider"])
        raise AIUnavailable("AI provider returned an empty response")
    return text
