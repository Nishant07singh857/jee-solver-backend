"""Per-request id context, shared by main.py and handlers.

main.SecurityMiddleware sets it; error-envelope builders and the
retired mock-claim handler read it so every error body carries the
same requestId as the X-Request-ID response header (runtime F-8:
mock-claim's 410 envelope had no requestId).
"""

from __future__ import annotations

import contextvars

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "request_id", default="-"
)


def current_request_id() -> str:
    return request_id_var.get()
