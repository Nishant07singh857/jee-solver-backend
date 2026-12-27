"""DB-design audit fixes (2026-12-25): TTL safety, scale scans,
bookmark shape, mock claim, doc-size budget, indexes.

Har fix ke liye pin test. Sab mock hai (conftest fake Firestore);
asal credential/call kabhi nahi.
"""

import json
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

from conftest import USER1_TOKEN, USER2_TOKEN, auth_header

USER1 = auth_header(USER1_TOKEN)
USER2 = auth_header(USER2_TOKEN)
BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _pool_doc(i, **overrides):
    doc = {
        "subject": "Physics",
        "topic": "Optics",
        "difficulty": "Medium",
        "question": f"Pool question {i}?",
        "options": ["a", "b", "c", "d"],
        "answer_index": 1,
        "correctAnswer": "b",
        "hint": "h",
        "explanation": "e",
    }
    doc.update(overrides)
    return doc


# --- DB-02: TTL cleanup field, terminal docs never deleted ---

def test_quiz_session_cleanup_field_and_submit_nulls_it(client, db):
    resp = client.post(
        "/api/v1/questions/bank-quiz",
        json={"subject": "Physics", "year": 2024},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    session_id = resp.json()["sessionId"]
    session = db.store["quizSessions"][session_id]
    assert session["cleanupExpiresAt"] is not None
    assert "expiresAt" not in session  # ek sach: cleanupExpiresAt only

    answers = [
        {"questionId": q["id"], "selectedIndex": 0}
        for q in resp.json()["questions"]
    ]
    submit = client.post(
        "/api/v1/questions/quiz-submit",
        json={"sessionId": session_id, "answers": answers},
        headers=USER1,
    )
    assert submit.status_code == 200, submit.text
    session = db.store["quizSessions"][session_id]
    assert session["status"] == "submitted"
    # Submitted history must survive any TTL policy.
    assert session["cleanupExpiresAt"] is None
    assert "expiresAt" not in session
    # Snapshot rows carry questionId now (dedupe/join key).
    result = db.store["quizResults"][f"qr_{session_id}"]
    assert result["questions"][0]["questionId"]


def test_mock_attempt_cleanup_and_submit_nulls_it(client, db):
    start = client.post(
        "/api/v1/users/mock/start", json={}, headers=USER1
    ).json()
    attempt = db.store["mockAttempts"][start["attemptId"]]
    assert attempt["cleanupExpiresAt"] is not None
    submit = client.post(
        "/api/v1/users/mock/submit",
        json={"attemptId": start["attemptId"], "answers": []},
        headers=USER1,
    )
    assert submit.status_code == 200, submit.text
    attempt = db.store["mockAttempts"][start["attemptId"]]
    assert attempt["status"] == "submitted"
    assert attempt["cleanupExpiresAt"] is None
    assert "expiresAt" not in attempt


def test_assessment_attempt_cleanup_and_submit_nulls_it(client, db):
    start = client.post(
        "/api/v1/users/assessment/start", json={}, headers=USER1
    ).json()
    attempt = db.store["assessmentAttempts"][start["attemptId"]]
    assert attempt["cleanupExpiresAt"] is not None
    submit = client.post(
        "/api/v1/users/assessment/submit",
        json={"attemptId": start["attemptId"], "answers": []},
        headers=USER1,
    )
    assert submit.status_code == 200, submit.text
    attempt = db.store["assessmentAttempts"][start["attemptId"]]
    assert attempt["cleanupExpiresAt"] is None
    assert "expiresAt" not in attempt


def test_battle_and_private_share_cleanup_then_finish_nulls(client, db):
    created = client.post(
        "/api/v1/users/battle/matchmake", json={}, headers=USER1
    ).json()
    battle_id = created["battleId"]
    battle = db.store["battles"][battle_id]
    private = db.store["battlePrivate"][battle_id]
    assert battle["cleanupExpiresAt"] is not None
    # Same cleanup time: neither doc can orphan the other.
    assert private["cleanupExpiresAt"] == battle["cleanupExpiresAt"]

    joined = client.post(
        "/api/v1/users/battle/matchmake", json={}, headers=USER2
    ).json()
    assert joined["battleId"] == battle_id
    left = client.post(
        f"/api/v1/users/battle/{battle_id}/leave",
        json={}, headers=USER1,
    )
    assert left.status_code == 200, left.text
    battle = db.store["battles"][battle_id]
    private = db.store["battlePrivate"][battle_id]
    assert battle["status"] == "finished"
    assert battle["cleanupExpiresAt"] is None
    assert "expiresAt" not in battle
    assert private["cleanupExpiresAt"] is None
    assert "expiresAt" not in private


def test_cancelled_waiting_room_cleanup_on_both_docs(client, db):
    created = client.post(
        "/api/v1/users/battle/matchmake", json={}, headers=USER1
    ).json()
    battle_id = created["battleId"]
    client.post(
        f"/api/v1/users/battle/{battle_id}/leave",
        json={}, headers=USER1,
    )
    battle = db.store["battles"][battle_id]
    private = db.store["battlePrivate"][battle_id]
    assert battle["status"] == "cancelled"
    assert battle["cleanupExpiresAt"] is not None
    assert private["cleanupExpiresAt"] == battle["cleanupExpiresAt"]


def test_deployment_ttl_and_rotation_docs_are_safe():
    text = (BACKEND_ROOT / "DEPLOYMENT.md").read_text()
    assert "only on `cleanupExpiresAt`" in text
    assert "TTL policies on `expiresAt` in" not in text
    # Stale step gone; rotation order inventory -> new -> verify
    # -> revoke.
    assert "git rm serviceAccountKey.json" not in text
    order = [
        text.index("**Inventory"),
        text.index("**Issue a new key.**"),
        text.index("**Switch every consumer**"),
        text.index("**Verify before revoking:**"),
        text.index("**Revoke the old key**"),
        text.index("**History purge decision"),
    ]
    assert order == sorted(order)


# --- DB-03: pool query filter-then-limit, legacy supplement ---

def test_pool_approved_not_pushed_out_by_pending_backlog(db):
    from app.api.v1.endpoints.questions import _fetch_pool_questions

    store = {}
    for i in range(150):
        store[f"pending{i}"] = _pool_doc(
            i, reviewStatus="pending_review", source="ai_generated"
        )
    for i in range(5):
        store[f"approved{i}"] = _pool_doc(
            1000 + i, reviewStatus="approved", source="ai_generated"
        )
    db.store["questions"] = store
    found = _fetch_pool_questions(db, "Physics", None, target=5)
    assert {q["id"] for q in found} == {
        f"approved{i}" for i in range(5)
    }


def test_pool_legacy_rows_without_review_status_still_serve(db):
    from app.api.v1.endpoints.questions import _fetch_pool_questions

    store = {}
    for i in range(120):
        store[f"pending{i}"] = _pool_doc(
            i, reviewStatus="pending_review", source="ai_generated"
        )
    for i in range(4):
        # Legacy bank rows: no reviewStatus, not AI-generated.
        store[f"legacy{i}"] = _pool_doc(2000 + i, source="manual")
    # Legacy AI row without approval stays quarantined.
    store["legacy-ai"] = _pool_doc(3000, source="ai_generated")
    db.store["questions"] = store
    found = _fetch_pool_questions(db, "Physics", "Optics", target=5)
    assert {q["id"] for q in found} == {
        f"legacy{i}" for i in range(4)
    }


# --- DB-01: bookmark canonical shape + dual-shape reader ---

def test_bookmark_write_canonical_object_and_remove_deletes(client, db):
    db.store["userBookmarks"] = {
        "user1": {"old-true": True, "old-false": False}
    }
    resp = client.post(
        "/api/v1/questions/record-progress",
        json={"questionId": "2024_phy_1", "isBookmarked": True},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    value = db.store["userBookmarks"]["user1"]["2024_phy_1"]
    assert isinstance(value, dict)
    assert value["questionId"] == "2024_phy_1"
    assert value["question"]
    assert value["options"]
    assert isinstance(value["bookmarkedAtEpoch"], int)

    resp = client.post(
        "/api/v1/questions/record-progress",
        json={"questionId": "2024_phy_1", "isBookmarked": False},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    # Removal deletes the key; it never writes False.
    assert "2024_phy_1" not in db.store["userBookmarks"]["user1"]


def test_bookmark_unknown_id_minimal_object(client, db):
    resp = client.post(
        "/api/v1/questions/record-progress",
        json={"questionId": "unknown-q", "isBookmarked": True},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    value = db.store["userBookmarks"]["user1"]["unknown-q"]
    assert value["questionId"] == "unknown-q"
    assert "question" not in value


def test_normalize_bookmarks_dual_shape():
    from app.api.v1.endpoints.questions import _normalize_bookmarks

    data = {
        "a": True,
        "b": False,
        "c": {"question": "Q?", "bookmarkedAt": "2026-01-01"},
        "d": None,
        "e": "junk",
        "What is 2+2?": {"question": "What is 2+2?"},
    }
    out = _normalize_bookmarks(data)
    assert out["a"] is None  # bookmarked, no details
    assert "b" not in out and "d" not in out and "e" not in out
    assert out["c"]["question"] == "Q?"
    assert "What is 2+2?" in out  # legacy text key still read
    assert _normalize_bookmarks(None) == {}


def test_bookmark_cap_counts_only_active(client, db):
    # 500 legacy false entries must not block a new bookmark.
    db.store["userBookmarks"] = {
        "user1": {f"q{i}": False for i in range(500)}
    }
    resp = client.post(
        "/api/v1/questions/record-progress",
        json={"questionId": "new-one", "isBookmarked": True},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text


# --- DB-05: userProgress kind + analytics separation ---

def test_progress_write_stamps_kind(client, db):
    db.store["questions"] = {"q123": _pool_doc(1)}
    resp = client.post(
        "/api/v1/questions/record-progress",
        json={"questionId": "q123", "selectedIndex": 1},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    doc = db.store["userProgress"]["user1_Physics_Optics"]
    assert doc["kind"] == "topic_aggregate"
    marker = db.store["progressRecords"]["user1_q123"]
    assert marker["cleanupExpiresAt"] is not None
    assert "expiresAt" not in marker


def test_analytics_excludes_revision_docs(db):
    from app.services.analytics_service import (
        _is_topic_aggregate, fetch_user_data, overall,
    )

    db.store["quizResults"] = {}
    db.store["userProgress"] = {
        "user1_Physics_Optics": {
            "userId": "user1", "kind": "topic_aggregate",
            "subject": "Physics", "topic": "Optics",
            "totalAttempts": 10, "correctAttempts": 7,
        },
        "user1_Chemistry_Atoms": {  # legacy, no kind
            "userId": "user1", "subject": "Chemistry",
            "topic": "Atoms", "totalAttempts": 4,
            "correctAttempts": 2,
        },
        "user1_revision_q1": {
            "userId": "user1", "kind": "revision",
            "questionId": "q1", "subject": "Physics",
            "topic": "Optics", "totalAttempts": 0,
            "correctAttempts": 0, "revisedCount": 3,
        },
        "user1_revision_q2": {  # legacy revision, no kind
            "userId": "user1", "questionId": "q2",
            "subject": "Physics", "topic": "Optics",
            "totalAttempts": 0, "correctAttempts": 0,
            "revisedCount": 1,
        },
    }
    data = fetch_user_data("user1", db=db)
    assert len(data["user_progress"]) == 2
    summary = overall(data)
    assert summary["questions_attempted"] == 14
    assert summary["correct_answers"] == 9
    assert _is_topic_aggregate({"kind": "revision"}) is False
    assert _is_topic_aggregate(
        {"kind": "topic_aggregate", "questionId": "q"}
    ) is False  # revision markers win over forged kind


# --- DB-09: mock claim race ---

def test_mock_start_claim_doc_and_resume(client, db):
    first = client.post(
        "/api/v1/users/mock/start", json={}, headers=USER1
    ).json()
    claim = db.store["mockClaims"]["user1__standard"]
    assert claim["attemptId"] == first["attemptId"]
    second = client.post(
        "/api/v1/users/mock/start", json={}, headers=USER1
    ).json()
    assert second["attemptId"] == first["attemptId"]
    assert second.get("resumed") is True
    assert len(db.store["mockAttempts"]) == 1


def test_mock_start_returns_claimed_attempt_not_new(client, db):
    # Simulate the race winner: claim + in-progress attempt exist
    # before this start call; it must adopt, not mint.
    from app.services.mock_bank import load_bank

    bank = load_bank()
    db.store["mockAttempts"] = {
        "winner-attempt": {
            "uid": "user1", "difficulty": "standard",
            "status": "in_progress",
            "questionIds": [bank[0]["id"]],
            "optionOrders": {bank[0]["id"]: [0, 1, 2, 3]},
            "createdAtEpoch": int(time.time()),
            "expiresAtEpoch": int(time.time()) + 3600,
            "durationSeconds": 180,
        }
    }
    db.store["mockClaims"] = {
        "user1__standard": {
            "uid": "user1", "attemptId": "winner-attempt",
            "difficulty": "standard",
            "claimedAtEpoch": int(time.time()),
        }
    }
    resp = client.post(
        "/api/v1/users/mock/start", json={}, headers=USER1
    ).json()
    assert resp["attemptId"] == "winner-attempt"
    assert resp.get("resumed") is True
    assert len(db.store["mockAttempts"]) == 1


# --- DB-07: ordered/paged scans ---

def test_leaderboard_fill_includes_no_coin_users(client, db):
    users = {
        "user1": {"jeeCoins": 100, "displayName": "User One"},
        "user2": {"jeeCoins": 50, "displayName": "User Two"},
    }
    for i in range(600):
        users[f"new{i:04d}"] = {"displayName": f"New {i}"}
    db.store["users"] = users
    board = client.get(
        "/api/v1/users/leaderboard?limit=10", headers=USER1
    ).json()["leaderboard"]
    assert len(board) == 10
    assert board[0]["coins"] == 100
    assert sum(1 for row in board if row["coins"] == 0) == 8


def test_admin_users_ordered_pagination(client, db, monkeypatch):
    monkeypatch.setenv("ADMIN_ALLOWED_UIDS", "user1")
    users = {}
    for uid in ["u-c", "u-a", "u-b", "u-e", "u-d"]:
        users[uid] = {"displayName": uid, "jeeCoins": 1,
                      "ai_memory": "private"}
    users["user1"] = {"displayName": "Admin", "jeeCoins": 9}
    db.store["users"] = users
    page1 = client.get(
        "/api/v1/admin/users?limit=2&offset=0", headers=USER1
    ).json()
    page2 = client.get(
        "/api/v1/admin/users?limit=2&offset=2", headers=USER1
    ).json()
    ids1 = [u["uid"] for u in page1["users"]]
    ids2 = [u["uid"] for u in page2["users"]]
    assert ids1 == sorted(ids1) and ids2 == sorted(ids2)
    assert not set(ids1) & set(ids2)  # no duplicates across pages
    assert page1["hasMore"] is True
    assert "ai_memory" not in json.dumps(page1)


def test_notification_scan_covers_all_users(db):
    from app.services.notification_service import (
        create_study_reminders,
    )

    users = {}
    for i in range(250):
        users[f"u{i:04d}"] = {
            "lastActiveDate": "2000-01-01",
            "notificationPreferences": {
                "emailReminders": True, "pushReminders": False,
                "weeklyReport": False,
            },
        }
    db.store["users"] = users
    result = create_study_reminders(db)
    assert result == {"examined": 250, "created": 250}
    # Explicit limit still caps examined users.
    capped = create_study_reminders(db, limit=10)
    assert capped["examined"] == 10
    assert capped["created"] == 0  # idempotent


def test_mark_all_read_batch(client, db):
    db.store["notifications"] = {
        f"n{i}": {
            "uid": "user1", "type": "mock_complete", "title": "t",
            "body": "b", "link": "/progress", "read": False,
            "createdAtEpoch": 100 + i,
            "deliveryStatus": "in_app_only", "channels": {},
        }
        for i in range(5)
    }
    resp = client.post(
        "/api/v1/users/notifications/read-all", headers=USER1
    )
    assert resp.json()["markedRead"] == 5
    assert all(
        n["read"] for n in db.store["notifications"].values()
    )


# --- DB-08: doc-size aggregate budget ---

def test_fit_questions_to_budget_truncates_then_drops():
    from app.api.v1.endpoints.questions import (
        SESSION_DOC_BUDGET_BYTES, _estimate_doc_bytes,
        _fit_questions_to_budget,
    )

    questions = [
        {
            "id": f"q{i}", "question": "x" * 5000,
            "options": ["y" * 1000] * 4, "answer_index": 0,
            "correctAnswer": "y" * 1000, "hint": "h" * 2000,
            "explanation": "e" * 10000,
            "subject": "Physics", "topic": "Optics",
        }
        for i in range(30)
    ]
    fitted = _fit_questions_to_budget(questions)
    assert _estimate_doc_bytes(fitted) <= SESSION_DOC_BUDGET_BYTES
    assert len(fitted) >= 1
    # Question/options are never truncated (scoring depends on them).
    assert len(fitted[0]["question"]) == 5000
    # Originals untouched.
    assert len(questions[0]["explanation"]) == 10000


def test_bookmark_budget_guard():
    from app.api.v1.endpoints.questions import _check_bookmark_budget

    current = {
        f"q{i}": {"question": "x" * 5000, "options": ["y" * 1000] * 4}
        for i in range(200)
    }
    with pytest.raises(HTTPException) as exc:
        _check_bookmark_budget(
            current, "new", {"questionId": "new"}
        )
    assert exc.value.status_code == 400


# --- DB-14 / indexes + rules shape ---

def test_indexes_used_and_field_overrides():
    data = json.loads(
        (BACKEND_ROOT / "firestore.indexes.json").read_text()
    )
    declared = {
        (idx["collectionGroup"],
         tuple(f["fieldPath"] for f in idx["fields"]))
        for idx in data["indexes"]
    }
    # Extra index removed; used indexes present.
    assert ("quizSessions", ("uid", "status")) not in declared
    assert ("questions",
            ("subject", "reviewStatus", "topic")) in declared
    assert ("userProgress", ("userId", "kind")) in declared
    assert ("mistakeBank",
            ("userId", "mastered", "nextReviewDate")) in declared
    overrides = {
        (o["collectionGroup"], o["fieldPath"])
        for o in data["fieldOverrides"]
    }
    assert ("quizResults", "questions") in overrides
    assert ("battlePrivate", "answers") in overrides
    assert ("users", "ai_memory") in overrides
    # Queried fields must never be exempted.
    queried = {
        ("questions", "subject"), ("questions", "topic"),
        ("questions", "reviewStatus"), ("users", "jeeCoins"),
        ("quizResults", "userId"), ("quizResults", "completedAt"),
        ("userProgress", "userId"), ("userProgress", "kind"),
        ("mistakeBank", "mastered"),
        ("mistakeBank", "nextReviewDate"),
        ("notifications", "uid"), ("notifications", "read"),
        ("battles", "status"), ("mockAttempts", "uid"),
    }
    assert not overrides & queried
    for override in data["fieldOverrides"]:
        assert override["indexes"] == []


def test_rules_bookmark_mistake_progress_shapes():
    rules = (BACKEND_ROOT / "firestore.rules").read_text()
    # Canonical bookmark shape documented; legacy tolerated.
    assert "canonical" in rules
    assert "hasOnly([true])" not in rules
    # mistakeBank questionId + dedupe reset fields.
    assert "'questionId'" in rules
    assert "'reviewSchedule'" in rules
    # userProgress kind discriminator.
    assert "'topic_aggregate', 'revision'" in rules
    # mockClaims server-only.
    assert "match /mockClaims/" in rules
