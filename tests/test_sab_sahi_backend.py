"""Sab-sahi backend round (2026-12-25).

1. Provider key missing/invalid -> clean honest 503, raw provider
   text only in sanitised server logs, never to the client, never a
   fabricated answer. Other provider failures -> clean 502.
2. Admin gate: no token 401, normal user 403 with honest detail,
   admin gets data (also covered in test_admin_panel.py).
4. M-14: reject reason saved server-side with audit; undo endpoint
   returns the question to pending_review.
5. DB-20: per-user active quizSessions cap (oldest expires).
6. Leaderboard/progress closed without a token.
3. /health + /ready (and /api/v1/*) work.
"""

import logging
import time
from unittest import mock

import firebase_admin.auth as fb_auth
import pytest
import requests

from conftest import USER1_TOKEN, USER2_TOKEN, auth_header

U1 = auth_header(USER1_TOKEN)
U2 = auth_header(USER2_TOKEN)
ADMIN = auth_header("admin-claim-token")

RAW_PROVIDER = (
    "401 Invalid API key. Please pass a valid API key. "
    "integrate.api.nvidia.com"
)
FAKE_KEY = "nvapi-" + "x" * 30


@pytest.fixture()
def admin_claim(monkeypatch):
    real_verify = fb_auth.verify_id_token

    def fake_verify(token, check_revoked=False):
        if token == "admin-claim-token":
            return {"uid": "boss", "email": "boss@example.com",
                    "admin": True}
        return real_verify(token, check_revoked=check_revoked)

    monkeypatch.setattr(fb_auth, "verify_id_token", fake_verify)
    monkeypatch.delenv("ADMIN_ALLOWED_UIDS", raising=False)
    monkeypatch.delenv("METRICS_ALLOWED_UIDS", raising=False)


class _HttpErrResponse:
    def __init__(self, status_code, text):
        self.status_code = status_code
        self.text = text


def _provider_http_error(status, text):
    err = requests.exceptions.HTTPError(text)
    err.response = _HttpErrResponse(status, text)
    return err


def _post_raising(status, text):
    def post(url, headers=None, json=None, timeout=None):
        raise _provider_http_error(status, text)
    return post


# ---------------- 1. provider error mapping ----------------

def test_invalid_keys_map_to_not_configured(monkeypatch, caplog):
    from app.core import ai_client

    monkeypatch.setenv("NVIDIA_API_KEY", FAKE_KEY)
    monkeypatch.setenv("GROQ_API_KEY", "gsk_" + "y" * 30)
    with mock.patch.object(
            ai_client._SESSION, "post",
            side_effect=_post_raising(
                401, f"{RAW_PROVIDER} key={FAKE_KEY}")):
        with caplog.at_level(logging.ERROR):
            with pytest.raises(ai_client.AINotConfigured):
                ai_client.generate_text("prompt")
    # Raw detail is in the server log, the key value is not.
    assert "Invalid API key" in caplog.text
    assert FAKE_KEY not in caplog.text


def test_other_provider_error_maps_to_unavailable(monkeypatch):
    from app.core import ai_client

    monkeypatch.setenv("NVIDIA_API_KEY", "test-placeholder")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with mock.patch.object(
            ai_client._SESSION, "post",
            side_effect=_post_raising(503, "model overloaded")):
        with pytest.raises(ai_client.AIUnavailable):
            ai_client.generate_text("prompt")


def test_plain_400_is_not_called_not_configured(monkeypatch):
    # A malformed-prompt 400 must not send the operator key-hunting.
    from app.core import ai_client

    monkeypatch.setenv("NVIDIA_API_KEY", "test-placeholder")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with mock.patch.object(
            ai_client._SESSION, "post",
            side_effect=_post_raising(
                400, "invalid argument: contents empty")):
        with pytest.raises(ai_client.AIUnavailable):
            ai_client.generate_text("prompt")


def test_mentor_invalid_key_clean_503_no_raw_leak(client, monkeypatch):
    from app.core import ai_client

    monkeypatch.setenv("NVIDIA_API_KEY", FAKE_KEY)
    monkeypatch.setenv("GROQ_API_KEY", "gsk_" + "y" * 30)
    with mock.patch.object(
            ai_client._SESSION, "post",
            side_effect=_post_raising(401, RAW_PROVIDER)):
        resp = client.post(
            "/api/v1/mentor/ask",
            json={"query": "rotation samjhao"}, headers=U1)
    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"] == (
        "AI service is not configured right now. "
        "Please try again later.")
    assert "Invalid API key" not in resp.text
    assert "integrate.api.nvidia.com" not in resp.text
    assert FAKE_KEY not in resp.text
    assert "response" not in resp.json()  # no fabricated answer


def test_flashcards_missing_key_clean_503(client, monkeypatch):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    resp = client.post(
        "/api/v1/rag/generate-flashcards",
        json={"subject": "Physics", "topic": "Optics", "count": 3},
        headers=U1)
    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"] == (
        "AI service is not configured right now. "
        "Please try again later.")
    assert "flashcards" not in resp.json()


def test_flashcards_provider_failure_clean_502(client):
    from app.api.v1.endpoints import rag_features
    from app.core.ai_client import AIUnavailable

    with mock.patch.object(
            rag_features, "generate_text",
            side_effect=AIUnavailable(RAW_PROVIDER)):
        resp = client.post(
            "/api/v1/rag/generate-flashcards",
            json={"subject": "Physics", "topic": "Optics", "count": 3},
            headers=U1)
    assert resp.status_code == 502, resp.text
    assert resp.json()["detail"] == (
        "AI service is unavailable right now. Please try again later.")
    assert "integrate.api.nvidia.com" not in resp.text


# ---------------- 1b. provider error mapping (HTTP path) ----------------

class _HttpErrorResponse:
    def __init__(self, status_code, text):
        self.status_code = status_code
        self.text = text


def _http_error(status, text):
    err = requests.exceptions.HTTPError(text)
    err.response = _HttpErrorResponse(status, text)
    return err


def test_llm_call_invalid_key_503_clean(monkeypatch, caplog):
    from app.api.v1.endpoints import questions
    from fastapi import HTTPException

    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("NVIDIA_API_KEY", FAKE_KEY)

    def post(url, headers=None, json=None, timeout=None):
        raise _http_error(401, RAW_PROVIDER + f" {FAKE_KEY}")

    with mock.patch.object(questions.SESSION, "post", side_effect=post):
        with caplog.at_level(logging.ERROR):
            with pytest.raises(HTTPException) as caught:
                questions._llm_call("prompt")
    assert caught.value.status_code == 503
    assert caught.value.detail == (
        "AI service is not configured right now. "
        "Please try again later.")
    assert "Invalid API key" in caplog.text
    assert FAKE_KEY not in caplog.text


def test_llm_call_nemotron_invalid_then_groq_invalid_503(monkeypatch):
    from app.api.v1.endpoints import questions
    from fastapi import HTTPException

    monkeypatch.setenv("GROQ_API_KEY", "gsk_" + "y" * 30)
    monkeypatch.setenv("NVIDIA_API_KEY", FAKE_KEY)

    def post(url, headers=None, json=None, timeout=None):
        if "groq" in url:
            raise _http_error(401, "Invalid API Key")
        raise _http_error(401, RAW_PROVIDER)

    with mock.patch.object(questions.SESSION, "post", side_effect=post):
        with pytest.raises(HTTPException) as caught:
            questions._llm_call("prompt")
    assert caught.value.status_code == 503
    assert "not configured" in caught.value.detail


def test_llm_call_quota_502_unavailable(monkeypatch):
    from app.api.v1.endpoints import questions
    from fastapi import HTTPException

    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("NVIDIA_API_KEY", "test-placeholder")

    def post(url, headers=None, json=None, timeout=None):
        raise _http_error(429, "quota exceeded integrate.api.nvidia.com")

    with mock.patch.object(questions.SESSION, "post", side_effect=post):
        with pytest.raises(HTTPException) as caught:
            questions._llm_call("prompt")
    assert caught.value.status_code == 502
    assert caught.value.detail == (
        "AI service is unavailable right now. Please try again later.")


# ---------------- 2 + 4. admin gate, reject reason, undo ----------------

def _seed_pending(db):
    db.store["questions"] = {
        "q_p1": {
            "subject": "Physics", "topic": "Optics",
            "question": "Pending?", "options": ["a", "b", "c", "d"],
            "answer_index": 1, "correctAnswer": "b",
            "source": "ai_generated",
            "reviewStatus": "pending_review",
        },
    }


def test_admin_gate_honest_details(client, db, admin_claim):
    _seed_pending(db)
    assert client.get("/api/v1/admin/overview").status_code == 401
    forbidden = client.get("/api/v1/admin/overview", headers=U1)
    assert forbidden.status_code == 403
    assert forbidden.json()["detail"] == "Admin access required."
    ok = client.get("/api/v1/admin/overview", headers=ADMIN)
    assert ok.status_code == 200
    assert ok.json()["counts"]["questionsPendingReview"] == 1
    # DB-20 visibility: session accumulation is countable.
    assert "quizSessions" in ok.json()["counts"]


def test_reject_reason_saved_with_audit(client, db, admin_claim):
    _seed_pending(db)
    resp = client.post(
        "/api/v1/admin/questions/q_p1/reject",
        json={"reason": "  Galat answer key hai  "}, headers=ADMIN)
    assert resp.status_code == 200, resp.text
    assert resp.json()["reviewStatus"] == "rejected"
    assert resp.json()["reviewReason"] == "Galat answer key hai"
    stored = db.store["questions"]["q_p1"]
    assert stored["reviewStatus"] == "rejected"
    assert stored["reviewReason"] == "Galat answer key hai"
    assert stored["reviewedBy"] == "boss"
    assert "reviewedAt" in stored
    assert isinstance(stored["reviewedAtEpoch"], int)
    assert stored["lastReviewAction"] == "rejected"


def test_reject_without_body_still_works_and_reason_bounded(
        client, db, admin_claim):
    _seed_pending(db)
    resp = client.post(
        "/api/v1/admin/questions/q_p1/reject", headers=ADMIN)
    assert resp.status_code == 200, resp.text
    assert resp.json()["reviewReason"] is None
    assert "reviewReason" not in db.store["questions"]["q_p1"]
    # Oversized reason is a validation error, nothing changes.
    resp = client.post(
        "/api/v1/admin/questions/q_p1/reject",
        json={"reason": "x" * 501}, headers=ADMIN)
    assert resp.status_code == 422
    # Re-reject with a reason updates the audit reason.
    resp = client.post(
        "/api/v1/admin/questions/q_p1/reject",
        json={"reason": "duplicate sawal"}, headers=ADMIN)
    assert resp.status_code == 200
    assert db.store["questions"]["q_p1"]["reviewReason"] == \
        "duplicate sawal"


def test_undo_returns_to_pending_and_clears_reason(
        client, db, admin_claim):
    _seed_pending(db)
    client.post("/api/v1/admin/questions/q_p1/reject",
                json={"reason": "galat"}, headers=ADMIN)
    resp = client.post(
        "/api/v1/admin/questions/q_p1/undo", headers=ADMIN)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["reviewStatus"] == "pending_review"
    assert body["previousReviewStatus"] == "rejected"
    assert body["reviewReason"] is None
    stored = db.store["questions"]["q_p1"]
    assert stored["reviewStatus"] == "pending_review"
    assert "reviewReason" not in stored
    assert stored["reviewUndoneBy"] == "boss"
    assert "reviewUndoneAt" in stored
    assert isinstance(stored["reviewUndoneAtEpoch"], int)
    assert stored["lastReviewAction"] == "undo"
    # Back in the review queue; undo again is idempotent.
    queue = client.get(
        "/api/v1/admin/questions/review", headers=ADMIN).json()
    assert {q["id"] for q in queue["questions"]} == {"q_p1"}
    again = client.post(
        "/api/v1/admin/questions/q_p1/undo", headers=ADMIN)
    assert again.status_code == 200
    assert again.json()["alreadyInStatus"] is True
    # Approve after undo clears any reason for good.
    client.post("/api/v1/admin/questions/q_p1/reject",
                json={"reason": "phir galat"}, headers=ADMIN)
    client.post("/api/v1/admin/questions/q_p1/undo", headers=ADMIN)
    client.post("/api/v1/admin/questions/q_p1/approve", headers=ADMIN)
    stored = db.store["questions"]["q_p1"]
    assert stored["reviewStatus"] == "approved"
    assert "reviewReason" not in stored


def test_undo_gate_and_unknown(client, db, admin_claim):
    _seed_pending(db)
    assert client.post(
        "/api/v1/admin/questions/q_p1/undo").status_code == 401
    assert client.post(
        "/api/v1/admin/questions/q_p1/undo",
        headers=U1).status_code == 403
    assert db.store["questions"]["q_p1"]["reviewStatus"] == \
        "pending_review"
    assert client.post(
        "/api/v1/admin/questions/q_nope/undo",
        headers=ADMIN).status_code == 404


# ---------------- 5. quizSessions cap (DB-20) ----------------

def _seed_sessions(db, uid, count, status="in_progress",
                   expires_offset=3600):
    now = int(time.time())
    db.store.setdefault("quizSessions", {})
    for i in range(count):
        db.store["quizSessions"][f"sess-{uid}-{i}"] = {
            "uid": uid, "status": status,
            "createdAtEpoch": now - 1000 + i,
            "expiresAtEpoch": now + expires_offset,
            "questions": [],
        }
    return now


def test_quiz_session_cap_expires_oldest(db):
    from app.services.quiz_session_cap import (
        MAX_ACTIVE_QUIZ_SESSIONS, enforce_quiz_session_cap)

    now = _seed_sessions(db, "user1", MAX_ACTIVE_QUIZ_SESSIONS + 2)
    expired = enforce_quiz_session_cap(db, "user1", now=now)
    # Room for one new session: active drops to cap-1.
    assert expired == 3
    statuses = [
        db.store["quizSessions"][f"sess-user1-{i}"]["status"]
        for i in range(MAX_ACTIVE_QUIZ_SESSIONS + 2)
    ]
    assert statuses[:3] == ["expired"] * 3  # oldest first
    assert statuses[3:] == ["in_progress"] * (
        MAX_ACTIVE_QUIZ_SESSIONS - 1)
    # Expired rows carry a cleanup timestamp for TTL collection.
    assert "cleanupExpiresAt" in db.store["quizSessions"]["sess-user1-0"]


def test_quiz_session_cap_ignores_submitted_and_expired(db):
    from app.services.quiz_session_cap import enforce_quiz_session_cap

    now = _seed_sessions(db, "user1", 8, status="submitted")
    _seed_sessions(db, "user2", 8, expires_offset=-10)
    assert enforce_quiz_session_cap(db, "user1", now=now) == 0
    assert enforce_quiz_session_cap(db, "user2", now=now) == 0
    assert all(
        s["status"] == "submitted"
        for s in db.store["quizSessions"].values()
        if s["uid"] == "user1")


def test_quiz_session_cap_failure_never_blocks(db):
    from app.services.quiz_session_cap import enforce_quiz_session_cap

    class BrokenClient:
        def collection(self, name):
            raise RuntimeError("index not enabled yet")

    assert enforce_quiz_session_cap(BrokenClient(), "user1") == 0


def test_bank_quiz_creation_respects_cap(client, db):
    from app.services.quiz_session_cap import MAX_ACTIVE_QUIZ_SESSIONS

    _seed_sessions(db, "user1", MAX_ACTIVE_QUIZ_SESSIONS)
    resp = client.post(
        "/api/v1/questions/bank-quiz",
        json={"subject": "Physics", "year": 2024}, headers=U1)
    assert resp.status_code == 200, resp.text
    active = [
        s for s in db.store["quizSessions"].values()
        if s["uid"] == "user1" and s["status"] == "in_progress"
    ]
    assert len(active) == MAX_ACTIVE_QUIZ_SESSIONS
    new_session = db.store["quizSessions"][resp.json()["sessionId"]]
    assert new_session["schemaVersion"] == 1


# ---------------- 6. leaderboard / progress closed ----------------

def test_leaderboard_and_progress_require_token(client):
    for path in (
        "/api/v1/users/leaderboard",
        "/api/v1/progress/overall/user1",
        "/api/v1/progress/weekly/user1",
        "/api/v1/progress/topic-heatmap/user1",
        "/api/v1/progress/subject/user1",
        "/api/v1/ml/performance-analysis/user1",
        "/api/v1/ml/recommendations/user1",
    ):
        resp = client.get(path)
        assert resp.status_code == 401, (path, resp.status_code)
        assert "user1" not in resp.text or "detail" in resp.json()
    # Signed-in user still gets the leaderboard, without uids.
    resp = client.get("/api/v1/users/leaderboard", headers=U1)
    assert resp.status_code == 200
    assert all("uid" not in row for row in resp.json()["leaderboard"])
    # Another user's progress is forbidden, not leaked.
    assert client.get(
        "/api/v1/progress/overall/user2",
        headers=U1).status_code == 403


# ---------------- 3. health / ready ----------------

def test_health_and_ready_public(client):
    for path in ("/api/v1/health", "/health"):
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert resp.json()["status"] == "ok"
    for path in ("/api/v1/ready", "/ready"):
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert resp.json()["status"] == "ready"
    # Docs/OpenAPI stay closed on the new build.
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404
