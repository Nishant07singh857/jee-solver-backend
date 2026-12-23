"""Env-gated error tracking (Sentry), P3 final integration.

Bina ``SENTRY_DSN`` ke kuch nahi hota: SDK import hi nahi hota, koi
network call nahi, app bilkul pehle jaisa chalta hai. DSN set ho toh
sentry-sdk init hota hai PII band karke: ``send_default_pii=False``
aur ``before_send`` Authorization/Cookie headers, query string,
request body aur user hata deta hai, taaki Firebase token ya uid
kabhi error tracker tak na jaaye. SDK import/init fail ho toh app
rukta nahi — warning log karke bina tracking ke chalta hai (error
tracking kabhi khud outage ki wajah nahi banna chahiye).
"""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

_enabled = False


def _scrub(event, hint=None):
    try:
        request = event.get("request") or {}
        headers = request.get("headers") or {}
        for name in list(headers):
            if name.lower() in ("authorization", "cookie"):
                del headers[name]
        request.pop("query_string", None)
        request.pop("data", None)
        request.pop("cookies", None)
        event.pop("user", None)
    except Exception:
        # Scrub fail ho toh event bhej hi mat — token leak se behtar.
        return None
    return event


def init_error_tracking() -> bool:
    """Init Sentry iff SENTRY_DSN is set. Returns True when enabled."""
    global _enabled
    dsn = os.getenv("SENTRY_DSN", "").strip()
    if not dsn:
        _enabled = False
        return False
    try:
        import sentry_sdk

        integrations = []
        try:
            from sentry_sdk.integrations.fastapi import FastApiIntegration
            from sentry_sdk.integrations.starlette import (
                StarletteIntegration,
            )

            integrations = [StarletteIntegration(), FastApiIntegration()]
        except Exception:
            integrations = []
        sentry_sdk.init(
            dsn=dsn,
            integrations=integrations,
            send_default_pii=False,
            traces_sample_rate=0.0,
            before_send=_scrub,
            environment=os.getenv("APP_ENV", "development"),
        )
    except Exception:
        logger.warning(
            "SENTRY_DSN is set but error tracking failed to "
            "initialise; continuing without it"
        )
        _enabled = False
        return False
    _enabled = True
    logger.info("Error tracking enabled (Sentry, PII scrubbed)")
    return True


def error_tracking_enabled() -> bool:
    return _enabled
