"""P1 security tests: CORS allowlist, upload validation, generic error
responses, input caps, numeric bounds and server-defined coin rewards.

All external services are mocked in conftest.py; no real
Firebase/Nemotron/Groq call is made.
"""

import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest
from PIL import Image

from conftest import USER1_TOKEN, USER2_TOKEN, auth_header

USER1 = auth_header(USER1_TOKEN)
USER2 = auth_header(USER2_TOKEN)
BACKEND_ROOT = Path(__file__).resolve().parents[1]
SECRET_MARKER = "INTERNAL-SECRET-MARKER-must-not-leak"


def _png_bytes(size=(8, 8)):
    buf = io.BytesIO()
    Image.new("RGB", size, color=(10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


def _mock_ai(module, text="mocked AI reply"):
    # P2: endpoints call the shared google-genai helper; mock that seam.
    return mock.patch.object(module, "generate_text", return_value=text)


# ---------- CORS ----------

def test_cors_allowed_origin_gets_header(client):
    resp = client.get(
        "/api/v1/health", headers={"Origin": "http://localhost:3000"}
    )
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == "http://localhost:3000"
    # Audit round 2: auth Bearer token se hai, cookie nahi jaati,
    # isliye credentials header ab nahi aana chahiye.
    assert resp.headers.get("access-control-allow-credentials") in (None, "false")


def test_cors_blocked_origin_gets_no_header(client):
    resp = client.get(
        "/api/v1/health", headers={"Origin": "https://evil.example.com"}
    )
    assert resp.status_code == 200
    assert "access-control-allow-origin" not in resp.headers


def test_cors_preflight_blocked_origin(client):
    resp = client.options(
        "/api/v1/users/leaderboard",
        headers={
            "Origin": "https://evil.example.com",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert resp.headers.get("access-control-allow-origin") != "https://evil.example.com"


def test_allowed_origins_parsing_drops_wildcard(monkeypatch):
    import main

    monkeypatch.setenv(
        "ALLOWED_ORIGINS", "https://app.example.com/, *, http://localhost:3000"
    )
    assert main.get_allowed_origins() == [
        "https://app.example.com",
        "http://localhost:3000",
    ]
    monkeypatch.delenv("ALLOWED_ORIGINS")
    # Default: local dev + live production frontend (Render sets no
    # CORS env, live site must work out of the box).
    assert main.get_allowed_origins() == [
        "http://localhost:3000",
        "https://jee-solver-frontend.vercel.app",
    ]
    monkeypatch.setenv("APP_ENV", "production")
    assert main.get_allowed_origins() == [
        "https://jee-solver-frontend.vercel.app"
    ]


# ---------- Upload validation ----------

UPLOAD_ENDPOINTS = [
        "/api/v1/rag/photo-solve",
    "/api/v1/solutions/solve-image",
]


@pytest.mark.parametrize("path", UPLOAD_ENDPOINTS)
def test_upload_wrong_type_rejected_despite_image_content_type(client, path):
    # Plain text masquerading as an image via Content-Type/filename.
    resp = client.post(
        path,
        files={"file": ("photo.png", b"this is not an image", "image/png")},
        headers=USER1,
    )
    assert resp.status_code == 400
    assert "not a valid image" in resp.json()["detail"]


@pytest.mark.parametrize("path", UPLOAD_ENDPOINTS)
def test_upload_too_large_rejected_413(client, path, monkeypatch):
    monkeypatch.setenv("MAX_IMAGE_UPLOAD_BYTES", "64")
    resp = client.post(
        path,
        files={"file": ("photo.png", _png_bytes((64, 64)), "image/png")},
        headers=USER1,
    )
    assert resp.status_code == 413


def test_upload_pixel_bomb_rejected(client, monkeypatch):
    monkeypatch.setenv("MAX_IMAGE_PIXELS", "100")
    resp = client.post(
        "/api/v1/rag/photo-solve",
        files={"file": ("photo.png", _png_bytes((50, 50)), "image/png")},
        headers=USER1,
    )
    assert resp.status_code == 400
    assert "dimensions" in resp.json()["detail"]



def test_upload_valid_image_accepted(client):
    from app.api.v1.endpoints import solutions

    with _mock_ai(solutions, "Step 2 mein galti hai."):
        resp = client.post(
            "/api/v1/solutions/solve-image",
            files={"file": ("attempt.png", _png_bytes(), "image/png")},
            headers=USER1,
        )
    assert resp.status_code == 200, resp.text
    assert "galti" in resp.text


def test_upload_empty_file_rejected(client):
    resp = client.post(
        "/api/v1/solutions/solve-image",
        files={"file": ("empty.png", b"", "image/png")},
        headers=USER1,
    )
    assert resp.status_code == 400


# ---------- Generic error responses (no internal leak) ----------

def test_users_error_does_not_leak_internal_detail(client):
    from app.api.v1.endpoints import users

    with mock.patch.object(
        users.firestore, "client", side_effect=RuntimeError(SECRET_MARKER)
    ):
        resp = client.get("/api/v1/users/leaderboard", headers=USER1)
    assert resp.status_code == 500
    assert SECRET_MARKER not in resp.text


def test_other_endpoint_5xx_detail_sanitised_by_global_handler(client):
    # Provider failure detail must never reach the client: only the
    # allowlisted clean AI-unavailable message (sab-sahi round).
    from app.api.v1.endpoints import mentor

    with mock.patch.object(
        mentor, "generate_text", side_effect=RuntimeError(SECRET_MARKER)
    ):
        resp = client.post(
            "/api/v1/mentor/ask", json={"query": "rotation?"}, headers=USER1
        )
    assert resp.status_code >= 500
    assert SECRET_MARKER not in resp.text
    assert resp.json()["detail"] == (
        "AI service is unavailable right now. "
        "Please try again later.")


def test_upload_ai_error_does_not_leak(client):
    from app.api.v1.endpoints import solutions

    with mock.patch.object(
        solutions, "generate_text", side_effect=RuntimeError(SECRET_MARKER)
    ):
        resp = client.post(
            "/api/v1/solutions/solve-image",
            files={"file": ("q.png", _png_bytes(), "image/png")},
            headers=USER1,
        )
    # Provider/upstream failure is a 502 (like mentor/ask), not 500.
    assert resp.status_code == 502
    assert SECRET_MARKER not in resp.text


# ---------- Server-defined coins / numeric bounds ----------

def test_battle_win_awards_server_defined_50_without_amount(client, db):
    resp = client.post(
        "/api/v1/users/update-coins",
        json={"reason": "battle_win", "battleId": "battle-win"},
        headers=USER1,
    )
    assert resp.status_code == 200
    assert resp.json()["amountAwarded"] == 50
    assert resp.json()["newBalance"] == 150
    assert db.store["users"]["user1"]["jeeCoins"] == 150


@pytest.mark.parametrize(
    "reason,expected",
    [("battle_win", 50), ("battle_tie", 25), ("battle_loss", 10)],
)
def test_battle_rewards_match_frontend_amounts(client, db, reason, expected):
    # Exactly what frontend/pages/battle.js sends.
    resp = client.post(
        "/api/v1/users/update-coins",
        json={"uid": "user1", "amount": expected, "reason": reason,
              "battleId": "battle-" + reason.removeprefix("battle_")},
        headers=USER1,
    )
    assert resp.status_code == 200
    assert db.store["users"]["user1"]["jeeCoins"] == 100 + expected


def test_huge_amount_rejected_balance_unchanged(client, db):
    resp = client.post(
        "/api/v1/users/update-coins",
        json={"amount": 1000000000, "reason": "battle_win"},
        headers=USER1,
    )
    assert resp.status_code == 400
    assert db.store["users"]["user1"]["jeeCoins"] == 100


def test_amount_mismatch_with_server_reward_rejected(client, db):
    resp = client.post(
        "/api/v1/users/update-coins",
        json={"amount": 10, "reason": "battle_win"},
        headers=USER1,
    )
    assert resp.status_code == 400
    assert db.store["users"]["user1"]["jeeCoins"] == 100


def test_unknown_reason_and_negative_amount_rejected(client, db):
    resp = client.post(
        "/api/v1/users/update-coins",
        json={"amount": 50, "reason": "free_money"},
        headers=USER1,
    )
    assert resp.status_code == 400
    resp = client.post(
        "/api/v1/users/update-coins",
        json={"amount": -50, "reason": "battle_win"},
        headers=USER1,
    )
    assert resp.status_code == 400
    assert db.store["users"]["user1"]["jeeCoins"] == 100


def test_legacy_battle_reason_only_real_reward_amounts(client, db):
    resp = client.post(
        "/api/v1/users/update-coins",
        json={"amount": 25, "reason": "battle", "battleId": "battle-tie"},
        headers=USER1,
    )
    assert resp.status_code == 200
    assert db.store["users"]["user1"]["jeeCoins"] == 125
    resp = client.post(
        "/api/v1/users/update-coins",
        json={"amount": 30, "reason": "battle"},
        headers=USER1,
    )
    assert resp.status_code == 400
    assert db.store["users"]["user1"]["jeeCoins"] == 125


def test_leaderboard_limit_capped_and_uid_not_exposed(client):
    assert client.get(
        "/api/v1/users/leaderboard?limit=100000", headers=USER1
    ).status_code == 422
    assert client.get(
        "/api/v1/users/leaderboard?limit=0", headers=USER1
    ).status_code == 422
    resp = client.get("/api/v1/users/leaderboard?limit=25", headers=USER1)
    assert resp.status_code == 200
    rows = resp.json()["leaderboard"]
    assert rows and all("uid" not in row for row in rows)
    assert rows[0]["isCurrentUser"] is True
    assert rows[1]["isCurrentUser"] is False


def test_streak_bonus_and_corrupt_stored_values(client, db):
    yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    db.store["users"]["user1"].update(
        {"streak": 6, "lastActiveDate": yesterday, "jeeCoins": 100}
    )
    resp = client.post("/api/v1/users/update-streak", headers=USER1)
    assert resp.status_code == 200
    # P2 adds newBalance (100 + 10 daily + 100 streak bonus).
    assert resp.json() == {
        "streak": 7, "bonus": 100, "dailyCoins": 10, "newBalance": 210
    }
    assert db.store["users"]["user1"]["jeeCoins"] == 210

    # Client-corrupted stored values must not crash or explode balance.
    db.store["users"]["user2"].update(
        {"streak": "huge", "lastActiveDate": "not-a-date", "jeeCoins": -999}
    )
    resp = client.post("/api/v1/users/update-streak", headers=USER2)
    assert resp.status_code == 200
    assert resp.json()["streak"] == 1
    assert db.store["users"]["user2"]["jeeCoins"] == 10


# ---------- Input length / numeric caps on owned endpoints ----------

def test_save_memory_length_caps(client):
    # Long voice query as topic: trimmed server-side, not a silent
    # 422 (features sweep JARVIS save-memory).
    resp = client.post(
        "/api/v1/users/save-memory",
        json={"topic": "word " * 100, "context": "ok"},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    resp = client.post(
        "/api/v1/users/save-memory",
        json={"topic": "x" * 2001, "context": "ok"},
        headers=USER1,
    )
    assert resp.status_code == 422
    resp = client.post(
        "/api/v1/users/save-memory",
        json={"topic": "Optics", "context": "x" * 4001},
        headers=USER1,
    )
    assert resp.status_code == 422
    resp = client.post(
        "/api/v1/users/save-memory",
        json={"topic": "   ", "context": "ok"},
        headers=USER1,
    )
    assert resp.status_code == 422


def test_rag_input_caps(client):
    resp = client.post(
        "/api/v1/rag/generate-flashcards",
        json={"subject": "Physics", "topic": "Optics", "count": 1000},
        headers=USER1,
    )
    assert resp.status_code == 422
    resp = client.post(
        "/api/v1/rag/generate-flashcards",
        json={"subject": "Physics", "topic": "x" * 101, "count": 5},
        headers=USER1,
    )
    assert resp.status_code == 422
    resp = client.post(
        "/api/v1/rag/generate-mock-test",
        json={"subject": "Physics", "chapter": "Optics", "num_questions": 0},
        headers=USER1,
    )
    assert resp.status_code == 422
    resp = client.post(
        "/api/v1/rag/generate-mock-test",
        json={"subject": "Physics", "chapter": "Optics", "num_questions": 21},
        headers=USER1,
    )
    assert resp.status_code == 422


# ---------- Firestore rules artefacts ----------

def test_firestore_rules_and_firebase_json_present():
    rules = (BACKEND_ROOT / "firestore.rules").read_text()
    assert "rules_version = '2'" in rules
    # Default deny + protected economy fields + participant-only battles.
    assert "match /{document=**}" in rules
    assert "allow read, write: if false;" in rules
    for field in ("jeeCoins", "stats", "unlocked_items", "ai_memory"):
        assert field in rules
    for collection in (
        "users", "quizResults", "mistakeBank", "userProgress",
        "userBookmarks", "battles", "questions",
    ):
        assert f"match /{collection}/" in rules
    config = json.loads((BACKEND_ROOT / "firebase.json").read_text())
    assert config["firestore"]["rules"] == "firestore.rules"
