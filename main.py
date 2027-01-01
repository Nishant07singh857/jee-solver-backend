import json
import logging
import os
import re
import threading
import time
import uuid

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.auth import get_current_user, require_admin
from app.core.cache import cache_stats
from app.core.env_validation import validate_environment
from app.core.error_tracking import init_error_tracking
from app.core.firebase_init import init_firebase
from app.core.ai_client import (
    AI_NOT_CONFIGURED_DETAIL,
    AI_UNAVAILABLE_DETAIL,
    ai_configured,
    sanitize_provider_detail,
)
from app.core.rate_limit import (
    begin_charge_tracking,
    end_charge_tracking,
    enforce_read_rate_limit,
    refund_llm_charges,
)
from app.core.request_context import request_id_var as _request_id_var

logger = logging.getLogger(__name__)

load_dotenv()

# --- Structured logging with request ids (P3) -------------------------
# Every log line carries the request id (or "-" outside a request) so
# a client-visible failure can be traced to server logs via the
# X-Request-ID response header. Query strings are never logged (they
# can carry uids); only method + path + status + duration.
class _RequestIdFilter(logging.Filter):
    def filter(self, record):
        record.request_id = _request_id_var.get()
        return True


logging.basicConfig(
    level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format=(
        "%(asctime)s %(levelname)s %(name)s "
        "[req=%(request_id)s] %(message)s"
    ),
)
for _handler in logging.getLogger().handlers:
    _handler.addFilter(_RequestIdFilter())

# Fail fast on misconfiguration (bad CORS, typo'd limits, ...) before
# touching Firebase or serving traffic. Messages name variables only,
# never values.
validate_environment()

# Env-gated error tracking: bina SENTRY_DSN ke no-op (SDK import hi
# nahi hota); DSN ho toh PII-scrubbed Sentry (app/core/error_tracking).
init_error_tracking()

# Fail closed: without valid env-supplied Firebase credentials the app
# does not start. Credential files inside the repo are never loaded.
# This must run before importing the endpoint routers, some of which
# create a Firestore client at import time.
init_firebase()

# Interactive docs/OpenAPI are disabled so that the only public routes
# are `/`, `/api/v1/health`, `/api/v1/ready` (plus the
# `/health` + `/ready` probe aliases); every API route
# requires a verified
# Firebase ID token (router-level dependency below, plus per-handler
# dependencies where the uid or rate limiting is needed).
app = FastAPI(
    title="JEE Solver API",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    # Runtime L-1: slash redirects reflected the Host header into an
    # absolute Location (cache-poisoning/open-redirect surface).
    # No redirects: a trailing-slash path is a plain 404 envelope.
    redirect_slashes=False,
)

from app.api.v1.endpoints import questions, solutions, progress, ml, mentor, examiner, users, rag_features, assessment, notifications, admin, auth_session


def get_allowed_origins() -> list:
    """CORS origins from ``ALLOWED_ORIGINS`` (comma-separated).

    Defaults to the local frontend plus the live production frontend
    (the Render deploy sets no CORS env, and the live site must work
    out of the box). A wildcard entry is dropped
    (never honoured): credentialed CORS with ``*`` is unsafe, so
    production must list its real frontend origin(s) explicitly, e.g.
    ``ALLOWED_ORIGINS=https://app.example.com``.
    """
    raw = os.getenv(
        "ALLOWED_ORIGINS",
        "http://localhost:3000,https://jee-solver-frontend.vercel.app",
    )
    origins = []
    for origin in raw.split(","):
        origin = origin.strip().rstrip("/")
        if not origin:
            continue
        if origin == "*":
            logger.warning(
                "Ignoring '*' in ALLOWED_ORIGINS: list explicit origins instead"
            )
            continue
        if os.getenv("APP_ENV", "").strip().lower() == "production" and (
            "://localhost" in origin or "://127.0.0.1" in origin
        ):
            continue
        origins.append(origin)
    return origins


class _EnvelopeCORSMiddleware(CORSMiddleware):
    """CORS with the standard error envelope on preflight rejection.

    Starlette answers a disallowed preflight with plain text
    ("Disallowed CORS origin"); runtime F-8 wants the same
    {detail, code, requestId} envelope as every other error.
    Allowed preflights and actual requests are untouched.
    """

    def preflight_response(self, *args, **kwargs):
        response = super().preflight_response(*args, **kwargs)
        if response.status_code != 400:
            return response
        body = json.dumps({
            "detail": "Disallowed CORS origin",
            "code": "cors_origin_disallowed",
            "requestId": _request_id_var.get(),
        }).encode()
        headers = [
            (k, v) for k, v in response.raw_headers
            if k.lower() not in (b"content-length", b"content-type")
        ]
        headers.append((b"content-type", b"application/json"))
        headers.append((b"content-length", str(len(body)).encode()))
        from starlette.responses import Response

        return Response(
            content=body, status_code=400, headers=dict(
                (k.decode("latin-1"), v.decode("latin-1"))
                for k, v in headers
            ),
        )


_allowed_origins = get_allowed_origins()
app.add_middleware(
    _EnvelopeCORSMiddleware,
    allow_origins=_allowed_origins,
    # Auth Bearer token se hai, cookie kabhi nahi jaati — isliye
    # credentials band. Origins phir bhi explicit allowlist hi hain.
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
    expose_headers=["Retry-After", "X-Request-ID"],
)


# --- Security headers, request id, body cap (P3 re-audit) -------------
# Pure ASGI middleware, outermost, so even error responses carry the
# headers. This is a JSON API: no framing, no sniffing, no referrer,
# no caching of authenticated responses, CSP that allows nothing.
# HSTS is sent only on https requests (direct or via a proxy's
# X-Forwarded-Proto) so local http development is unaffected.

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_JSON_BODY_LIMIT = 256 * 1024

# The only authenticated response a handler may mark cacheable (L16):
# the static syllabus topics list -- identical for every caller, no
# user data. Everything else under /api/ stays no-store, and a
# handler-set Cache-Control anywhere else is stripped below.
_CACHEABLE_PATHS = frozenset({"/api/v1/questions/topics"})

# --- Aggregate request metrics (L19) -----------------------------------
# Counters only: method + status class + latency totals. No paths
# (they can carry uids/battle ids), no uids, no IPs -- so the
# authenticated /api/v1/metrics signal cannot leak PII. Per-instance;
# a multi-instance deploy sums across instances or scrapes each one.
_metrics_lock = threading.Lock()
_metrics_started = time.monotonic()
_metrics = {
    "requests": 0,
    "by_status_class": {"2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0},
    "by_method": {},
    "rate_limited": 0,
    "latency_ms_total": 0.0,
    # Bounded ring of recent latencies for p95 (M5); fixed size.
    "latency_ring": [],
}
_LATENCY_RING_MAX = 1000


def _record_metric(method: str, status: int, latency_ms: float) -> None:
    if not status:
        return
    with _metrics_lock:
        _metrics["requests"] += 1
        status_class = f"{status // 100}xx"
        if status_class in _metrics["by_status_class"]:
            _metrics["by_status_class"][status_class] += 1
        # Cap the key space: arbitrary client method strings must not
        # grow this dict without bound.
        method = (method or "-").upper()
        if method not in ("GET", "HEAD", "POST", "PUT", "PATCH",
                          "DELETE", "OPTIONS"):
            method = "OTHER"
        _metrics["by_method"][method] = (
            _metrics["by_method"].get(method, 0) + 1
        )
        if status == 429:
            _metrics["rate_limited"] += 1
        _metrics["latency_ms_total"] += latency_ms
        ring = _metrics["latency_ring"]
        ring.append(latency_ms)
        if len(ring) > _LATENCY_RING_MAX:
            del ring[: len(ring) - _LATENCY_RING_MAX]


def _body_limit(headers: dict, path: str = "") -> int:
    raw = os.getenv("MAX_REQUEST_BODY_BYTES", "").strip()
    default = 12 * 1024 * 1024  # 10 MB image + multipart overhead
    try:
        limit = int(raw) if raw else default
        if limit <= 0:
            limit = default
    except ValueError:
        limit = default
    content_type = headers.get("content-type", "")
    if "application/json" in content_type:
        # No legitimate JSON body here is anywhere near 256 KB (every
        # field is length-capped); reject abuse before JSON parsing.
        # Ek apvaad: admin question import — 100 sawal lambe
        # explanation ke saath 256 KB paar kar sakte hain, isliye
        # sirf usi route ko 2 MB cap (auth+admin gate peeche hai).
        if path.endswith("/admin/questions/import"):
            return min(limit, 2 * 1024 * 1024)
        return min(limit, _JSON_BODY_LIMIT)
    return limit


_JSON_MAX_DEPTH = 64


def _json_depth_exceeded(body: bytes) -> bool:
    """True if JSON nesting exceeds the cap (runtime L-10).

    Cheap byte scan that skips string contents/escapes; malformed
    JSON is left for FastAPI's 422. No legitimate payload here nests
    anywhere near 64 deep (deepest: answers lists, ~4).
    """
    depth = 0
    in_string = False
    escaped = False
    for byte in body:
        if in_string:
            if escaped:
                escaped = False
            elif byte == 0x5C:  # backslash
                escaped = True
            elif byte == 0x22:  # quote
                in_string = False
            continue
        if byte == 0x22:
            in_string = True
        elif byte in (0x7B, 0x5B):  # { [
            depth += 1
            if depth > _JSON_MAX_DEPTH:
                return True
        elif byte in (0x7D, 0x5D):  # } ]
            depth = max(0, depth - 1)
    return False


def _safe_path(path: str) -> str:
    """Redact id-like path segments before logging (M5 privacy).

    Battle/notification/user ids in paths must not land in logs;
    route shape is kept for debugging.
    """
    parts = []
    for segment in (path or "").split("/"):
        if (
            segment.startswith(("n_", "q_", "qr_"))
            or re.fullmatch(r"[0-9a-f]{16,}", segment)
            or (len(segment) >= 12 and any(c.isdigit() for c in segment)
                and "-" in segment)
        ):
            parts.append("{id}")
        else:
            parts.append(segment)
    return "/".join(parts)


class SecurityMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        incoming_id = headers.get("x-request-id", "")
        request_id = (
            incoming_id if _REQUEST_ID_RE.match(incoming_id)
            else uuid.uuid4().hex
        )
        token = _request_id_var.set(request_id)
        # F-2: track LLM rate-limit charges made while handling this
        # request so a 4xx outcome can refund them (see rate_limit).
        charge_token = begin_charge_tracking()
        started = time.monotonic()
        status_holder = {"status": 0}

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                # Handler-set Cache-Control survives only on the
                # allowlisted static-data path (and only on 200);
                # everywhere else it is stripped and replaced with
                # no-store below, so private data can never become
                # cacheable by a stray header in a handler.
                keep_cache_control = (
                    scope.get("path", "") in _CACHEABLE_PATHS
                    and message["status"] == 200
                )
                raw = [
                    (k, v) for k, v in message.get("headers", [])
                    if k.lower() not in (
                        b"x-content-type-options", b"x-frame-options",
                        b"referrer-policy", b"content-security-policy",
                        b"x-request-id",
                        b"strict-transport-security",
                        b"permissions-policy",
                        b"cross-origin-opener-policy",
                        b"cross-origin-resource-policy",
                        # Runtime L-2: no server banner. (uvicorn adds
                        # its own at the protocol layer; deploy with
                        # --no-server-header / server_header=False so
                        # it never reaches the wire -- see DEPLOYMENT.)
                        b"server",
                    )
                    and (keep_cache_control
                         or k.lower() != b"cache-control")
                ]
                extra = [
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"content-security-policy",
                     b"default-src 'none'; frame-ancestors 'none'"),
                    (b"permissions-policy",
                     b"camera=(), microphone=(), geolocation=(), payment=()"),
                    (b"cross-origin-opener-policy", b"same-origin"),
                    (b"cross-origin-resource-policy", b"same-site"),
                    (b"x-request-id", request_id.encode()),
                ]
                if scope.get("path", "").startswith("/api/") and not (
                    keep_cache_control
                    and any(k.lower() == b"cache-control" for k, _ in raw)
                ):
                    extra.append((b"cache-control", b"no-store"))
                forwarded_proto = headers.get(
                    "x-forwarded-proto", ""
                ).split(",")[0].strip()
                if scope.get("scheme") == "https" or forwarded_proto == "https":
                    extra.append((
                        b"strict-transport-security",
                        b"max-age=31536000; includeSubDomains",
                    ))
                message = {**message, "headers": raw + extra}
            await send(message)

        limit = _body_limit(headers, scope.get("path", ""))
        # Early reject (M4): a declared Content-Length over the cap
        # is refused before reading a single body byte.
        declared = headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            body = json.dumps({
                "detail": "Request body too large.",
                "code": "payload_too_large",
                "requestId": request_id,
            }).encode()
            await send_with_headers({
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            _record_metric(
                scope.get("method", "-"), 413,
                (time.monotonic() - started) * 1000,
            )
            end_charge_tracking(charge_token)
            _request_id_var.reset(token)
            return
        # Pre-read the body (bounded by limit+1): Starlette turns a
        # receive-side exception into a 400, so enforce the cap here
        # and answer a clean 413 without invoking the app. Buffering
        # is bounded by the same limit the upload validator uses.
        body_chunks = []
        received_bytes = 0
        too_large = False
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                end_charge_tracking(charge_token)
                _request_id_var.reset(token)
                return
            if message["type"] != "http.request":
                continue
            chunk = message.get("body", b"")
            received_bytes += len(chunk)
            if received_bytes > limit:
                too_large = True
                break
            body_chunks.append(chunk)
            if not message.get("more_body"):
                break

        async def replay_receive():
            return {
                "type": "http.request",
                "body": b"".join(body_chunks),
                "more_body": False,
            }

        depth_exceeded = (
            not too_large
            and "application/json" in headers.get("content-type", "")
            and _json_depth_exceeded(b"".join(body_chunks))
        )
        try:
            if depth_exceeded:
                body = json.dumps({
                    "detail": "JSON body is nested too deeply.",
                    "code": "validation_error",
                    "requestId": request_id,
                }).encode()
                await send_with_headers({
                    "type": "http.response.start",
                    "status": 400,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                })
                await send({"type": "http.response.body", "body": body})
                status_holder["status"] = 400
            elif too_large:
                body = json.dumps({
                    "detail": "Request body too large.",
                    "code": "payload_too_large",
                    "requestId": request_id,
                }).encode()
                await send_with_headers({
                    "type": "http.response.start",
                    "status": 413,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                })
                await send({"type": "http.response.body", "body": body})
                status_holder["status"] = 413
            else:
                await self.app(scope, replay_receive, send_with_headers)
        finally:
            latency_ms = (time.monotonic() - started) * 1000
            _record_metric(
                scope.get("method", "-"), status_holder["status"],
                latency_ms,
            )
            logger.info(
                "%s %s -> %s in %.0fms",
                scope.get("method", "-"), _safe_path(scope.get("path", "-")),
                status_holder["status"] or "-",
                latency_ms,
            )
            # F-2 refund: validation/upload/topic 4xx must not spend
            # LLM budget. 429 keeps the charge (it IS the limit) and
            # 5xx keeps it (the model may already have been billed).
            if 400 <= status_holder["status"] < 500 and \
                    status_holder["status"] != 429:
                refund_llm_charges()
            end_charge_tracking(charge_token)
            _request_id_var.reset(token)

app.add_middleware(SecurityMiddleware)


# --- Generic error responses (P1, SEC-11) ------------------------------
# Internal exception details (Firestore/AI-provider/library errors) are logged
# server-side only; clients always get a generic message. The
# HTTPException handler also covers endpoints that still raise
# ``HTTPException(detail=str(e))``: any 5xx detail is replaced with a
# generic message, EXCEPT the exact allowlisted safe details below
# (deliberate, operator/student-meaningful states like "AI service
# is not configured" -- exact-match only, so no provider/internal
# text can ride through). Deliberate 4xx messages pass unchanged.
#
# One error envelope everywhere (L5), additive so existing clients
# that read only ``detail`` keep working:
#   {"detail": <message, or validation error list for 422>,
#    "code": <stable machine-readable code>,
#    "requestId": <same id as the X-Request-ID header, for support>}
# The retired mock-claim route already returns detail+code itself.

_ERROR_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    410: "gone",
    413: "payload_too_large",
    422: "validation_error",
    429: "rate_limited",
    500: "internal_error",
    502: "bad_gateway",
    503: "service_unavailable",
    504: "gateway_timeout",
}


def _error_body(status_code: int, detail) -> dict:
    return {
        "detail": detail,
        "code": _ERROR_CODES.get(status_code, "error"),
        "requestId": _request_id_var.get(),
    }


# Registered on Starlette's base class so routing-level errors
# (unknown path 404, wrong method 405) get the same envelope as
# handler-raised FastAPI HTTPExceptions (a subclass).
_SAFE_5XX_DETAILS = frozenset({
    AI_NOT_CONFIGURED_DETAIL,
    AI_UNAVAILABLE_DETAIL,
    "AI timed out, please try again",
    "AI solver is unavailable right now. Please try again later.",
    "Mentor is unavailable right now. Please try again.",
    "Analytics data is temporarily unavailable. Please try again later.",
    "Admin data is unavailable right now. Please try again later.",
    "Review queue is unavailable right now. Please try again later.",
    "User list is unavailable right now. Please try again later.",
    "Could not save the review right now. Please try again later.",
})


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(
    request: Request, exc: StarletteHTTPException
):
    if exc.status_code >= 500:
        safe_detail = (
            exc.detail if exc.detail in _SAFE_5XX_DETAILS else None
        )
        # Server log keeps the detail (sanitised -- a stray provider
        # message must not land a key in logs either).
        logger.error(
            "HTTP %s on %s %s: %s",
            exc.status_code, request.method, _safe_path(request.url.path),
            sanitize_provider_detail(exc.detail),
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=_error_body(
                exc.status_code,
                safe_detail
                or "Internal server error. Please try again later.",
            ),
            headers=getattr(exc, "headers", None) or {},
        )
    return JSONResponse(
        status_code=exc.status_code,
        content=_error_body(exc.status_code, exc.detail),
        headers=getattr(exc, "headers", None) or {},
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
):
    # ``detail`` keeps FastAPI's list-of-errors shape (existing
    # contract); the envelope fields are added around it. Runtime
    # F-8/L-3: the submitted ``input`` value is stripped -- a
    # 2001-char doubt used to be echoed back in full (bandwidth/log
    # noise, and reflected payloads should not round-trip). Field
    # locations, types and messages remain for the client to act on.
    errors = [
        {k: v for k, v in error.items() if k not in ("input", "ctx")}
        for error in exc.errors()
    ]
    return JSONResponse(
        status_code=422,
        content=_error_body(422, jsonable_encoder(errors)),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception(
        "Unhandled error on %s %s", request.method, _safe_path(request.url.path)
    )
    return JSONResponse(
        status_code=500,
        content=_error_body(
            500, "Internal server error. Please try again later."
        ),
    )


_auth = [Depends(get_current_user)]

app.include_router(questions.router, prefix="/api/v1/questions", tags=["Questions"], dependencies=_auth)
app.include_router(solutions.router, prefix="/api/v1/solutions", tags=["Solutions"], dependencies=_auth)
app.include_router(progress.router, prefix="/api/v1/progress", tags=["Progress"], dependencies=_auth)
app.include_router(ml.router, prefix="/api/v1/ml", tags=["ML Analysis"], dependencies=_auth)
app.include_router(mentor.router, prefix="/api/v1/mentor", tags=["Mentor"], dependencies=_auth)
app.include_router(examiner.router, prefix="/api/v1/examiner", tags=["Examiner"], dependencies=_auth)
app.include_router(users.router, prefix="/api/v1/users", tags=["Users"], dependencies=_auth)
app.include_router(assessment.router, prefix="/api/v1/users", tags=["Assessment"], dependencies=_auth)
app.include_router(notifications.router, prefix="/api/v1/users", tags=["Notifications"], dependencies=_auth)
app.include_router(rag_features.router, prefix="/api/v1/rag", tags=["RAG Features"], dependencies=_auth)
# Admin panel API + server-side logout. Same router-level auth as
# everything else; admin handlers additionally pass the shared
# require_admin gate, logout revokes the caller's refresh tokens.
app.include_router(admin.router, prefix="/api/v1/admin", tags=["Admin"], dependencies=_auth)
app.include_router(auth_session.router, prefix="/api/v1/auth", tags=["Auth"], dependencies=_auth)

@app.api_route("/", methods=["GET", "HEAD"])
def root():
    return {"message": "Welcome to the JEE Solver API. The Question Bank is ready!"}

@app.api_route("/api/v1/health", methods=["GET", "HEAD"])
@app.api_route("/health", methods=["GET", "HEAD"])
def health_check():
    # Liveness only: koi external call nahi, LB health check yahin.
    return {"status": "ok", "message": "API is running"}


@app.get("/api/v1/metrics")
def metrics(request: Request, current_user: dict = Depends(enforce_read_rate_limit)):
    """Aggregate-only operational signal (L19).

    Authenticated + read-rate-limited, and deliberately boring:
    request counts by method/status class, 429 count, mean latency,
    uptime, cache hit/miss totals. No paths, uids, IPs or config
    values, so any signed-in user seeing it learns nothing private.
    Per-instance counters (reset on deploy/restart); alerting should
    scrape /health + /ready and treat this as a sanity signal, not
    the source of truth -- Sentry (SENTRY_DSN) covers errors.
    """
    # Operator-only (M5): aggregate or not, traffic/429/latency is
    # operational data, not for every signed-in student. Same shared
    # admin gate as /api/v1/admin/* (admin claim, or uid in
    # ADMIN_ALLOWED_UIDS / METRICS_ALLOWED_UIDS).
    require_admin(
        current_user, detail="Metrics are restricted to operators."
    )
    with _metrics_lock:
        requests = _metrics["requests"]
        ring = sorted(_metrics["latency_ring"])
        p95 = (
            round(ring[min(len(ring) - 1, int(len(ring) * 0.95))], 1)
            if ring else 0.0
        )
        snapshot = {
            "requests": requests,
            "byStatusClass": dict(_metrics["by_status_class"]),
            "byMethod": dict(_metrics["by_method"]),
            "rateLimited": _metrics["rate_limited"],
            "meanLatencyMs": (
                round(_metrics["latency_ms_total"] / requests, 1)
                if requests else 0.0
            ),
            "p95LatencyMs": p95,
        }
    snapshot["uptimeSeconds"] = int(time.monotonic() - _metrics_started)
    snapshot["cache"] = cache_stats()
    return {"status": "ok", "metrics": snapshot}


# Deep-readiness result cache + per-IP limit (sweep M1): the deep
# check costs a Firestore read + Redis ping, so unauthenticated
# callers must not be able to trigger it per request.
_ready_cache = {"at": 0.0, "status": 200, "body": None}
_ready_lock = threading.Lock()
_ready_hits: dict = {}


def _ready_rate_limited(ip: str) -> bool:
    now = time.monotonic()
    with _ready_lock:
        hits = [t for t in _ready_hits.get(ip, []) if now - t < 60]
        hits.append(now)
        _ready_hits[ip] = hits[-61:]
        if len(_ready_hits) > 10000:
            _ready_hits.clear()
            _ready_hits[ip] = hits
        return len(hits) > 60


@app.api_route("/api/v1/ready", methods=["GET", "HEAD"])
@app.api_route("/ready", methods=["GET", "HEAD"])
def readiness_check(request: Request):
    """Readiness probe (P3 final integration).

    Default mein shallow hai: process up hai aur config validate ho
    chuka hai, isliye ready — koi external call nahi. Operator
    ``HEALTH_DEEP_CHECK=true`` set kare tabhi deep checks chalte
    hain (Firestore read, REDIS_URL ho toh Redis ping, AI key
    maujood hai ya nahi sirf boolean). Deep result
    ``READY_CACHE_SECONDS`` (default 30) cache hota hai aur per-IP
    60/min limit hai, taaki unauthenticated abuse external calls
    na karwa sake. Response mein sirf check ke naam aur ok/error
    jaata hai — exception detail, URL ya secret kabhi nahi.
    """
    from app.core.ip_throttle import client_ip

    if _ready_rate_limited(client_ip(request)):
        return JSONResponse(
            status_code=429,
            content={"status": "rate_limited", "checks": {}},
            headers={"Retry-After": "60"},
        )
    deep = os.getenv("HEALTH_DEEP_CHECK", "").strip().lower() in (
        "1", "true", "yes",
    )
    if not deep:
        return {"status": "ready", "checks": {"config": "ok"}}
    try:
        cache_seconds = max(
            0, min(int(os.getenv("READY_CACHE_SECONDS", "30")), 300)
        )
    except ValueError:
        cache_seconds = 30
    now = time.monotonic()
    with _ready_lock:
        cached = dict(_ready_cache)
    if (
        cached["body"] is not None
        and now - cached["at"] < cache_seconds
    ):
        if cached["status"] != 200:
            return JSONResponse(
                status_code=cached["status"], content=cached["body"]
            )
        return cached["body"]
    checks = {"config": "ok"}
    ok = True
    try:
        from firebase_admin import firestore

        firestore.client().collection("_health").document("ping").get()
        checks["firestore"] = "ok"
    except Exception:
        checks["firestore"] = "error"
        ok = False
    redis_url = os.getenv("REDIS_URL", "").strip()
    if redis_url:
        try:
            import redis

            client = redis.Redis.from_url(
                redis_url, socket_connect_timeout=2, socket_timeout=2
            )
            try:
                client.ping()
            finally:
                client.close()
            checks["redis"] = "ok"
        except Exception:
            checks["redis"] = "error"
            ok = False
    # AI key sirf maujoodgi: value kabhi response/log mein nahi.
    checks["aiKeyConfigured"] = "ok" if ai_configured() else "missing"
    body = {
        "status": "ready" if ok else "not_ready",
        "checks": checks,
    }
    status = 200 if ok else 503
    with _ready_lock:
        _ready_cache.update({"at": now, "status": status, "body": body})
    if not ok:
        return JSONResponse(status_code=503, content=body)
    return body
