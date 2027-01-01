"""Final-sweep phase-2 backend fixes (features + quality reports).

Har finding ke liye kam se kam ek pin test. Sab mock hai
(conftest fake Firestore/tokens); asal credential/call kabhi nahi.
"""

import io
import json
from pathlib import Path

import pytest
from PIL import Image

from conftest import USER1_TOKEN, USER2_TOKEN, auth_header

USER1 = auth_header(USER1_TOKEN)
USER2 = auth_header(USER2_TOKEN)
BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _llm_payload(n=10):
    payload = [{
        "question": f"Style Q{i}?", "options": ["a", "b", "c", "d"],
        "answer_index": 1, "topic": "Optics",
        "hint": "h", "explanation": "e",
    } for i in range(n)]
    return {"provider": "nemotron", "data": {"choices": [
        {"message": {"content": json.dumps(payload)}}]}}


# --- Practice PYQ / Coaching modes (exact frontend payloads) ---


def test_pyq_mode_serves_real_bank_year_questions(client, db):
    resp = client.post(
        "/api/v1/questions/generate-quiz",
        json={"subject": "Physics", "mode": "pyq",
              "topic": "pyq_2024"},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["mode"] == "pyq"
    assert body["total"] >= 1
    assert "2024" in body["quizTitle"]
    assert "AI-generated" not in body["quizTitle"]
    assert "database" in body["message"]
    assert all("correctAnswer" not in q for q in body["questions"])



def test_coaching_mode_serves_database_modal_paper(client, db):
    # Approved Firestore pool pehle: seeded approved sawal set me
    # aayein, pending_review (quarantine) wala kabhi nahi; baaki
    # built-in bank se top-up hokar 25 ka modal set bane.
    store = {}
    for i in range(3):
        store[f"approved{i}"] = {
            "subject": "Physics", "topic": "Optics",
            "difficulty": "Medium",
            "question": f"Approved pool question {i}?",
            "options": ["a", "b", "c", "d"], "answer_index": 1,
            "hint": "h", "explanation": "e",
            "reviewStatus": "approved", "source": "manual",
        }
    store["pending0"] = {
        "subject": "Physics", "topic": "Optics",
        "difficulty": "Medium",
        "question": "Pending pool question?",
        "options": ["a", "b", "c", "d"], "answer_index": 1,
        "hint": "h", "explanation": "e",
        "reviewStatus": "pending_review", "source": "ai_generated",
    }
    db.store["questions"] = store
    resp = client.post(
        "/api/v1/questions/generate-quiz",
        json={"subject": "Physics", "mode": "coaching",
              "topic": "coaching_FIITJEE"},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["mode"] == "coaching"
    assert body["total"] == 25
    assert len(body["questions"]) == 25
    # Institute ka nakli dawa nahi: title/message me naam nahi.
    assert body["quizTitle"] == "Physics - Modal Paper Practice"
    assert "FIITJEE" not in body["quizTitle"]
    assert "FIITJEE" not in body["message"]
    assert "database" in body["message"]
    ids = {q["id"] for q in body["questions"]}
    assert len(ids) == 25
    assert {f"approved{i}" for i in range(3)} <= ids
    assert "pending0" not in ids
    for q in body["questions"]:
        assert q["subject"] == "Physics"
        assert len(q["options"]) == 4
        # Answer key client ko kabhi nahi.
        assert "correctAnswer" not in q
        assert "answer_index" not in q
        assert "explanation" not in q
    session = db.store["quizSessions"][body["sessionId"]]
    assert session["mode"] == "coaching"
    assert len(session["questions"]) == 25


def test_coaching_mode_partial_set_honest_message(client, db,
                                                   monkeypatch):
    # Database me 25 se kam hon toh imaandaar partial set + message,
    # AI se sawal invent nahi honge.
    from app.api.v1.endpoints import questions

    bank = [{
        "id": f"bank{i}", "subject": "Physics", "topic": "Optics",
        "difficulty": "Medium", "question": f"Bank question {i}?",
        "options": ["a", "b", "c", "d"], "answer_index": 0,
        "correctAnswer": "a", "hint": "h", "explanation": "e",
    } for i in range(2)]
    monkeypatch.setattr(questions.mock_bank, "load_bank",
                        lambda: bank)
    resp = client.post(
        "/api/v1/questions/generate-quiz",
        json={"subject": "Physics", "mode": "coaching"},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 2
    assert "all the database holds" in body["message"]
    assert all("correctAnswer" not in q for q in body["questions"])


def test_coaching_mode_bad_topic_is_400(client, db):
    for topic in ("coaching_../../etc", "Optics", "coaching_"):
        resp = client.post(
            "/api/v1/questions/generate-quiz",
            json={"subject": "Physics", "mode": "coaching",
                  "topic": topic},
            headers=USER1,
        )
        assert resp.status_code == 400, (topic, resp.text)



def test_pyq_bad_topic_is_400_not_422(client):
    for payload in (
        {"subject": "Physics", "mode": "pyq", "topic": "pyq_abc"},
        {"subject": "Physics", "mode": "pyq", "topic": "2024"},
    ):
        resp = client.post("/api/v1/questions/generate-quiz",
                           json=payload, headers=USER1)
        assert resp.status_code == 400, resp.text


def test_save_memory_long_voice_query_trimmed_not_rejected(client, db):
    long_topic = " ".join(["rotation"] * 60)  # ~540 chars
    resp = client.post(
        "/api/v1/users/save-memory",
        json={"topic": long_topic, "context": "x" * 3000},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["success"] is True


# --- Duplicate correct options in bank ---

def test_bank_has_no_duplicate_options():
    from app.services.mock_bank import load_bank

    for q in load_bank():
        assert len({o.strip() for o in q["options"]}) == 4, q["id"]
    by_id = {q["id"]: q for q in load_bank()}
    assert by_id["2022_phy_1"]["options"].count(
        by_id["2022_phy_1"]["correctAnswer"]) == 1
    assert by_id["2024_chem_5"]["options"].count(
        by_id["2024_chem_5"]["correctAnswer"]) == 1


# --- AI pool quarantine + dedupe ---


def test_imported_questions_quarantined_and_deduped(client, db):
    from app.api.v1.endpoints import questions

    pooled = [{
        "id": None, "subject": "Physics", "topic": "Optics",
        "question": "Imported Q?", "options": ["a", "b", "c", "d"],
        "answer_index": 1, "hint": "h", "explanation": "e",
        "difficulty": "Medium",
    }]
    saved = questions.enrich_and_save_questions(pooled)
    assert saved == 1
    rows = list(db.store["questions"].values())
    assert rows[0]["reviewStatus"] == "pending_review"
    assert rows[0]["source"] == "admin_import"
    assert "correctAnswer" not in rows[0]  # answer_index ek sach
    assert questions._valid_bank_question(rows[0]) is None
    assert questions._valid_bank_question(
        rows[0], allow_quarantined=True) is not None
    before = len(db.store["questions"])
    assert questions.enrich_and_save_questions(pooled) == 0
    assert len(db.store["questions"]) == before


def test_normalize_rejects_duplicate_options():
    from app.api.v1.endpoints import questions

    items = [{
        "question": "Q?", "options": ["a", "a", "b", "c"],
        "answer_index": 0, "topic": "Optics",
    }]
    assert questions._normalize(items, "Physics", None) == []


# --- Server quizResults + rules forge band ---


def test_quiz_submit_writes_server_quiz_result_once(client, db):
    body = client.post(
        "/api/v1/questions/generate-quiz",
        json={"subject": "Physics", "mode": "quick"},
        headers=USER1,
    ).json()
    # Answer from the server session key (test-only peek).
    session = db.store["quizSessions"][body["sessionId"]]
    answers = [{
        "questionId": q["id"],
        "selectedIndex": q["answer_index"],
    } for q in session["questions"]]
    resp = client.post(
        "/api/v1/questions/quiz-submit",
        json={"sessionId": body["sessionId"], "answers": answers},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    results = db.store.get("quizResults", {})
    assert len(results) == 1
    record = next(iter(results.values()))
    assert record["userId"] == "user1"
    assert record["source"] == "server"
    assert record["correctAnswers"] == body["total"]
    client.post(
        "/api/v1/questions/quiz-submit",
        json={"sessionId": body["sessionId"], "answers": answers},
        headers=USER1,
    )
    assert len(db.store["quizResults"]) == 1
    overall = client.get("/api/v1/progress/overall/user1",
                         headers=USER1).json()["data"]
    assert overall["has_data"] is True
    assert overall["total_quizzes"] == 1


def test_rules_quiz_results_and_counters_server_only():
    rules = (BACKEND_ROOT / "firestore.rules").read_text()
    start = rules.index("match /quizResults/{resultId}")
    assert "allow create, update, delete: if false;" in rules[start:start + 500]
    assert "request.resource.data.get('totalAttempts', 0) == 0" in rules
    assert "== resource.data.get('totalAttempts', 0)" in rules
    assert "match /storePurchases/{docId}" in rules
    assert "match /matchmakingClaims/{docId}" in rules


# --- Matchmaking claim ---

def test_matchmake_claim_prevents_second_room(client, db):
    first = client.post("/api/v1/users/battle/matchmake", json={},
                        headers=USER1).json()
    assert first["status"] == "waiting"
    # Simulate a concurrent call that lost the claim race: claim
    # points at the first room, a second room must not open.
    second = client.post("/api/v1/users/battle/matchmake", json={},
                         headers=USER1).json()
    assert second["battleId"] == first["battleId"]
    waiting = [b for b in db.store["battles"].values()
               if b.get("status") == "waiting"
               and (b.get("player1") or {}).get("uid") == "user1"]
    assert len(waiting) == 1
    assert db.store["matchmakingClaims"]["user1"]["battleId"] == first["battleId"]


# --- Ready cache / metrics / throttle / auth ---

def test_ready_deep_result_cached(client, monkeypatch):
    monkeypatch.setenv("HEALTH_DEEP_CHECK", "true")
    monkeypatch.setenv("READY_CACHE_SECONDS", "30")
    first = client.get("/api/v1/ready")
    assert first.status_code == 200
    # Poison the cache: second call must serve cached body, proving
    # no fresh external check per request.
    import main

    main._ready_cache["body"] = {"status": "ready",
                                 "checks": {"config": "cached"}}
    second = client.get("/api/v1/ready")
    assert second.json()["checks"] == {"config": "cached"}


def test_metrics_operator_only(client):
    assert client.get("/api/v1/metrics", headers=USER1).status_code == 403


def test_ip_throttle_bucket_capped_and_xff_hop():
    from app.core import ip_throttle

    ip_throttle.reset_auth_failures()
    for _ in range(500):
        ip_throttle.record_auth_failure("1.2.3.4", "bad-token")
    max_failures, _window, replay = ip_throttle._limits()
    assert len(ip_throttle._ip_failures["1.2.3.4"]) <= max_failures + 1
    bucket = ip_throttle._token_failures[ip_throttle.token_hash("bad-token")]
    assert len(bucket) <= replay + 1
    ip_throttle.reset_auth_failures()


def test_client_ip_trusted_hop_not_spoofable_first(monkeypatch):
    from app.core.ip_throttle import client_ip

    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "1")

    class Req:
        headers = {"x-forwarded-for": "9.9.9.9, 5.6.7.8"}
        client = type("C", (), {"host": "10.0.0.1"})()

    # 1 trusted hop: the proxy-appended last entry wins, not the
    # client-prepended first entry.
    assert client_ip(Req()) == "5.6.7.8"


def test_auth_uses_check_revoked(client, monkeypatch):
    import firebase_admin.auth as fb_auth

    seen = {}

    def fake_verify(token, check_revoked=False):
        seen["check_revoked"] = check_revoked
        return {"uid": "user1", "email": "u1@example.com"}

    monkeypatch.setattr(fb_auth, "verify_id_token", fake_verify)
    resp = client.get("/api/v1/users/leaderboard", headers=USER1)
    assert resp.status_code == 200
    assert seen["check_revoked"] is True


# --- Explanation / chat honest errors ---


def test_explanation_and_chat_closed_honest_410(client):
    resp = client.post(
        "/api/v1/questions/generate-explanation",
        json={"question": "Q?", "options": ["a"],
              "correctAnswer": "a"},
        headers=USER1,
    )
    assert resp.status_code == 410, resp.text
    resp = client.post(
        "/api/v1/questions/chat",
        json={"doubt": "why?"},
        headers=USER1,
    )
    assert resp.status_code == 410, resp.text
    assert "JARVIS" in resp.text


def test_bookmark_cap_enforced(client, db):
    db.store["userBookmarks"] = {
        "user1": {f"q{i}": True for i in range(500)}
    }
    resp = client.post(
        "/api/v1/questions/record-progress",
        json={"questionId": "new-one", "isBookmarked": True},
        headers=USER1,
    )
    assert resp.status_code == 400


def test_record_progress_builtin_bank_id_verifies(client, db):
    from app.services.mock_bank import load_bank

    entry = load_bank()[0]
    correct_index = entry["options"].index(entry["correctAnswer"])
    resp = client.post(
        "/api/v1/questions/record-progress",
        json={"questionId": entry["id"],
              "selectedIndex": correct_index},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["isCorrect"] is True
    assert resp.json()["data"]["progressRecorded"] is True


# --- Store ledger / empty mock ---

def test_store_purchase_writes_ledger(client, db):
    db.store["users"]["user1"]["jeeCoins"] = 1000
    resp = client.post(
        "/api/v1/users/store/purchase",
        json={"item_id": "avatar_ninja"}, headers=USER1)
    assert resp.status_code == 200, resp.text
    ledger = db.store["storePurchases"]["user1_avatar_ninja"]
    assert ledger["price"] == 500
    assert ledger["balanceBefore"] == 1000
    assert ledger["balanceAfter"] == 500


def test_empty_mock_submit_awards_nothing(client, db):
    start = client.post("/api/v1/users/mock/start", json={},
                        headers=USER1).json()
    # 75-sawal mock, 180-minute JEE paper cap.
    assert start["total"] == 75
    assert start["durationSeconds"] == 180 * 60
    body = client.post(
        "/api/v1/users/mock/submit",
        json={"attemptId": start["attemptId"], "answers": []},
        headers=USER1,
    ).json()
    assert body["amountAwarded"] == 0
    assert body["coinAwardEligible"] is False
    assert db.store["users"]["user1"]["jeeCoins"] == 100
    # Resume: starting again after submit mints a fresh attempt;
    # starting twice without submit resumes the same one.
    again = client.post("/api/v1/users/mock/start", json={},
                        headers=USER1).json()
    resumed = client.post("/api/v1/users/mock/start", json={},
                          headers=USER1).json()
    assert resumed["attemptId"] == again["attemptId"]
    assert resumed.get("resumed") is True


# --- Notifications cursor/read-all/consent/link ---

def test_notifications_cursor_and_read_all(client, db):
    for i in range(5):
        db.store.setdefault("notifications", {})[f"n{i}"] = {
            "uid": "user1", "type": "mock_complete", "title": "t",
            "body": "b", "link": "/progress", "read": False,
            "createdAtEpoch": 100 + i, "deliveryStatus": "in_app_only",
            "channels": {},
        }
    page1 = client.get("/api/v1/users/notifications?limit=2",
                       headers=USER1).json()
    assert [n["createdAtEpoch"] for n in page1["notifications"]] == [104, 103]
    assert page1["nextCursor"] == 103
    page2 = client.get(
        f"/api/v1/users/notifications?limit=2&cursor={page1['nextCursor']}",
        headers=USER1).json()
    assert [n["createdAtEpoch"] for n in page2["notifications"]] == [102, 101]
    marked = client.post("/api/v1/users/notifications/read-all",
                         headers=USER1).json()
    assert marked["markedRead"] == 5
    assert client.get("/api/v1/users/notifications",
                      headers=USER1).json()["unreadCount"] == 0


def test_notification_defaults_opt_in_and_link_validation(db):
    from app.services.notification_service import (
        DEFAULT_PREFERENCES, create_notification,
    )

    assert DEFAULT_PREFERENCES == {
        "emailReminders": False, "pushReminders": False,
        "weeklyReport": False,
    }
    with pytest.raises(ValueError):
        create_notification(db, "user1", "battle_win", "t", "b",
                            link="/\\evil.example")


def test_reminder_and_weekly_creators_opt_in_only(db):
    from app.services.notification_service import (
        create_study_reminders, create_weekly_reports,
    )

    # user1 opted in + inactive; user2 default (opted out).
    db.store["users"]["user1"]["notificationPreferences"] = {
        "emailReminders": True, "pushReminders": False,
        "weeklyReport": True,
    }
    db.store["users"]["user1"]["lastActiveDate"] = "2000-01-01"
    result = create_study_reminders(db)
    assert result["created"] == 1
    # Idempotent same day.
    assert create_study_reminders(db)["created"] == 0
    assert create_weekly_reports(db)["created"] == 1
    assert create_weekly_reports(db)["created"] == 0


# --- Upload / AI / mentor / env ---

def test_upload_gif_rejected(client):
    buf = io.BytesIO()
    Image.new("RGB", (4, 4)).save(buf, format="GIF")
    resp = client.post(
        "/api/v1/solutions/solve-image",
        files={"file": ("q.gif", buf.getvalue(), "image/gif")},
        headers=USER1,
    )
    assert resp.status_code == 400


def test_ai_prompt_cap_list_shape():
    from app.core.ai_client import generate_text

    with pytest.raises(ValueError):
        generate_text(["x" * 100_001, object()])


def test_mentor_premium_string_does_not_pass(client, db, monkeypatch):
    from app.api.v1.endpoints import mentor

    db.store["users"]["user1"]["unlocked_items"] = "premium_rag"
    seen = {}

    def fake_rag(query, k):
        seen["k"] = k
        return ""

    monkeypatch.setattr(mentor, "rag_context", fake_rag)
    monkeypatch.setattr(mentor, "generate_text", lambda prompt, **kwargs: "ok bhai")
    resp = client.post("/api/v1/mentor/ask",
                       json={"query": "rotation samjhao"},
                       headers=USER1)
    assert resp.status_code == 200, resp.text
    assert seen["k"] == 2  # not premium 5
    assert client.post("/api/v1/mentor/ask", json={"query": "   "},
                       headers=USER1).status_code == 422


def test_env_validation_new_knobs(monkeypatch):
    from app.core.env_validation import EnvConfigError, validate_environment

    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "99")
    with pytest.raises(EnvConfigError):
        validate_environment()
    monkeypatch.delenv("TRUSTED_PROXY_HOPS")
    monkeypatch.setenv("SENTRY_DSN", "http://public@example.com/1")
    with pytest.raises(EnvConfigError):
        validate_environment()
    monkeypatch.delenv("SENTRY_DSN")
    monkeypatch.setenv("REDIS_URL", "redis://")
    with pytest.raises(EnvConfigError):
        validate_environment()


def test_license_exists():
    text = (BACKEND_ROOT / "LICENSE").read_text()
    assert "MIT License" in text


# --- Contract milan: offline-result server-written history ---

def test_offline_result_server_scores_and_is_exactly_once(client, db):
    from app.services import mock_bank

    bank = mock_bank.load_bank()[:3]
    answers = []
    for q in bank:
        answers.append({
            "questionId": q["id"],
            "selectedIndex": q["options"].index(q["correctAnswer"]),
        })
    payload = {"attemptId": "attempt-milan-1", "answers": answers,
               "timeSpentSeconds": 120}
    resp = client.post("/api/v1/questions/offline-result",
                       json=payload, headers=USER1)
    assert resp.status_code == 200, resp.text
    assert resp.json()["correct"] == 3
    assert resp.json()["alreadyRecorded"] is False
    results = db.store.get("quizResults", {})
    assert len(results) == 1
    record = next(iter(results.values()))
    assert record["source"] == "offline"
    assert record["userId"] == "user1"
    assert record["correctAnswers"] == 3
    assert record["totalQuestions"] == 3
    # Dashboard/progress reader fields maujood hain.
    for field in ("quizTitle", "accuracy", "timeSpent", "completedAt",
                  "subject", "questions"):
        assert field in record
    # Retry same attemptId: duplicate history nahi.
    again = client.post("/api/v1/questions/offline-result",
                        json=payload, headers=USER1)
    assert again.status_code == 200
    assert again.json()["alreadyRecorded"] is True
    assert len(db.store["quizResults"]) == 1
    # Progress analytics offline history bhi gin-ta hai.
    overall = client.get("/api/v1/progress/overall/user1",
                         headers=USER1).json()["data"]
    assert overall["total_quizzes"] == 1


def test_offline_result_rejects_forged_or_unknown(client, db):
    # Client score claim bhej hi nahi sakta (extra field = 422).
    forged = client.post(
        "/api/v1/questions/offline-result",
        json={"attemptId": "attempt-milan-2",
              "answers": [{"questionId": "2022_phy_1",
                           "selectedIndex": 0}],
              "correctAnswers": 99},
        headers=USER1,
    )
    assert forged.status_code == 422
    unknown = client.post(
        "/api/v1/questions/offline-result",
        json={"attemptId": "attempt-milan-3",
              "answers": [{"questionId": "no_such_q",
                           "selectedIndex": 0}]},
        headers=USER1,
    )
    assert unknown.status_code == 400
    dup = client.post(
        "/api/v1/questions/offline-result",
        json={"attemptId": "attempt-milan-4",
              "answers": [{"questionId": "2022_phy_1",
                           "selectedIndex": 0},
                          {"questionId": "2022_phy_1",
                           "selectedIndex": 1}]},
        headers=USER1,
    )
    assert dup.status_code == 400
    assert not db.store.get("quizResults")
