"""P1 backend-data tests: real analytics, record-progress, generate-quiz
retry cap, input validation. All external services mocked in
conftest.py (fake Firestore, fake tokens); LLM calls mocked here.
No real Firebase/Gemini/Groq call is made.
"""

from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

from conftest import USER1_TOKEN, USER2_TOKEN, auth_header

USER1 = auth_header(USER1_TOKEN)
USER2 = auth_header(USER2_TOKEN)

NOW = datetime.now(timezone.utc)


def _quiz(user_id, subject, questions, days_ago=0):
    """One quizResults doc in the exact shape frontend/pages/quiz.js writes."""
    correct = sum(1 for q in questions if q["isCorrect"])
    return {
        "userId": user_id,
        "quizTitle": f"{subject} - Quick Practice",
        "totalQuestions": len(questions),
        "correctAnswers": correct,
        "accuracy": round(correct / len(questions) * 100) if questions else 0,
        "timeSpent": 300,
        "completedAt": NOW - timedelta(days=days_ago),
        "subject": subject,
        "difficulty": "Medium",
        "questions": questions,
    }


def _q(subject, topic, is_correct):
    return {
        "question": "q?",
        "userAnswer": "a",
        "correctAnswer": "a",
        "isCorrect": is_correct,
        "options": ["a", "b", "c", "d"],
        "explanation": "",
        "hint": "",
        "subject": subject,
        "topic": topic,
        "timeSpentSeconds": 30,
    }


@pytest.fixture()
def seeded(db):
    """user1: 2 quizzes, 10 questions, 6 correct (60%).
    Physics 4/5, Chemistry 2/5 (Equilibrium 0/3 = weak), Maths none.
    user2 has data too — it must never leak into user1's aggregates."""
    db.store["quizResults"] = {
        "r1": _quiz("user1", "Physics", [
            _q("Physics", "Optics", True),
            _q("Physics", "Optics", True),
            _q("Physics", "Kinematics", True),
            _q("Physics", "Kinematics", True),
            _q("Physics", "Kinematics", False),
        ], days_ago=1),
        "r2": _quiz("user1", "Chemistry", [
            _q("Chemistry", "Equilibrium", False),
            _q("Chemistry", "Equilibrium", False),
            _q("Chemistry", "Equilibrium", False),
            _q("Chemistry", "Atomic Structure", True),
            _q("Chemistry", "Atomic Structure", True),
        ], days_ago=0),
        "r3": _quiz("user2", "Maths", [
            _q("Maths", "Vectors", True),
            _q("Maths", "Vectors", True),
        ], days_ago=0),
    }
    return db


# ---------- Analytics: real aggregates ----------

def test_overall_progress_real_aggregates(client, seeded):
    resp = client.get("/api/v1/progress/overall/user1", headers=USER1)
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["has_data"] is True
    assert data["source"] == "quizResults"
    assert data["total_quizzes"] == 2
    assert data["questions_attempted"] == 10
    assert data["correct_answers"] == 6
    assert data["total_score"] == 6
    assert data["accuracy"] == 60.0


def test_subject_progress_real_aggregates(client, seeded):
    resp = client.get("/api/v1/progress/subject/user1", headers=USER1)
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["has_data"] is True
    assert data["Physics"] == 80.0
    assert data["Chemistry"] == 40.0
    assert data["Maths"] is None  # no Maths data: null, not a fake 0
    assert data["subjects"]["Physics"] == {
        "total": 5, "correct": 4, "accuracy": 80.0}
    assert data["subjects"]["Chemistry"]["total"] == 5


def test_topic_heatmap_real_aggregates(client, seeded):
    resp = client.get("/api/v1/progress/topic-heatmap/user1", headers=USER1)
    assert resp.status_code == 200
    body = resp.json()
    assert body["has_data"] is True
    assert body["data"]["Physics"]["Optics"] == {
        "total": 2, "correct": 2, "accuracy": 100.0}
    assert body["data"]["Chemistry"]["Equilibrium"] == {
        "total": 3, "correct": 0, "accuracy": 0.0}
    assert "Maths" not in body["data"]  # user2's data does not leak


def test_weekly_progress_real_trend(client, seeded):
    resp = client.get("/api/v1/progress/weekly/user1", headers=USER1)
    assert resp.status_code == 200
    body = resp.json()
    assert body["has_data"] is True
    days = body["data"]
    assert len(days) == 7
    assert days[-1]["questions"] == 5       # today: Chemistry quiz
    assert days[-1]["accuracy"] == 40.0
    assert days[-2]["questions"] == 5       # yesterday: Physics quiz
    assert days[-2]["accuracy"] == 80.0
    assert days[0]["questions"] == 0
    assert days[0]["accuracy"] is None      # no quiz that day: null


def test_ml_performance_analysis_real_and_honest(client, seeded):
    resp = client.get("/api/v1/ml/performance-analysis/user1", headers=USER1)
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["has_data"] is True
    metrics = data["performance_metrics"]
    assert metrics["accuracy"] == 60.0
    assert metrics["total_quizzes"] == 2
    assert metrics["questions_attempted"] == 10
    # No trained model exists: no invented prediction.
    assert metrics["predicted_score"] is None
    assert data["rank_prediction"]["predicted_rank_range"] is None
    weak = {(w["subject"], w["topic"]) for w in data["weak_areas"]}
    assert ("Chemistry", "Equilibrium") in weak
    assert any("Equilibrium" in r for r in data["recommendations"])


def test_ml_recommendations_from_weak_topics(client, seeded):
    resp = client.get("/api/v1/ml/recommendations/user1", headers=USER1)
    assert resp.status_code == 200
    body = resp.json()
    assert body["has_data"] is True
    assert any("Equilibrium" in r for r in body["data"])


def test_analytics_falls_back_to_user_progress(client, db):
    """No quizResults, only per-question userProgress (record-progress)."""
    db.store["userProgress"] = {
        "user1_Physics_Optics": {
            "userId": "user1", "subject": "Physics", "topic": "Optics",
            "totalAttempts": 4, "correctAttempts": 3,
        },
    }
    resp = client.get("/api/v1/progress/overall/user1", headers=USER1)
    data = resp.json()["data"]
    assert data["has_data"] is True
    assert data["source"] == "userProgress"
    assert data["questions_attempted"] == 4
    assert data["accuracy"] == 75.0
    assert data["total_quizzes"] == 0  # stable int schema (sweep M14)


# ---------- Analytics: honest empty state ----------

@pytest.mark.parametrize("path", [
    "/api/v1/progress/overall/user1",
    "/api/v1/progress/weekly/user1",
    "/api/v1/progress/topic-heatmap/user1",
    "/api/v1/progress/subject/user1",
    "/api/v1/ml/performance-analysis/user1",
    "/api/v1/ml/recommendations/user1",
])
def test_analytics_empty_state_is_explicit(client, path):
    """Fresh user (conftest seed has no quiz data): explicit no-data,
    never a hardcoded zero dressed up as a measurement."""
    resp = client.get(path, headers=USER1)
    assert resp.status_code == 200
    body = resp.json()
    data = body["data"] if isinstance(body["data"], dict) else {}
    has_data = data.get("has_data", body.get("has_data"))
    message = data.get("message", body.get("message"))
    assert has_data is False
    assert message and "No quiz data" in message


def test_overall_empty_state_accuracy_is_null_not_zero(client):
    data = client.get(
        "/api/v1/progress/overall/user1", headers=USER1).json()["data"]
    assert data["accuracy"] is None
    assert data["level"] == "No data yet"
    assert data["total_quizzes"] == 0  # a true count, not a fake metric


# ---------- record-progress actually records ----------

def test_record_progress_writes_user_progress_doc(client, db):
    # Runtime F-1: progress is recorded only for a server-verified
    # answer (selectedIndex checked against the bank), never from
    # the client's isCorrect claim.
    db.store["questions"]["q123"] = {
        "subject": "Physics", "topic": "Optics",
        "question": "Q?", "options": ["a", "b", "c", "d"],
        "answer_index": 1, "correctAnswer": "b",
    }
    resp = client.post(
        "/api/v1/questions/record-progress",
        # Client claims isCorrect=False and a wrong subject/topic;
        # the server derives all three from the bank row.
        json={"questionId": "q123", "selectedIndex": 1,
              "isCorrect": False, "isBookmarked": True,
              "subject": "Chemistry", "topic": "Atoms"},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["isCorrect"] is True
    assert resp.json()["data"]["progressRecorded"] is True
    assert "demo" not in resp.text.lower()
    doc = db.store["userProgress"]["user1_Physics_Optics"]
    assert doc["userId"] == "user1"          # uid from token
    assert doc["subject"] == "Physics"
    assert doc["topic"] == "Optics"
    # Counters are Firestore Increment sentinels (atomic), value 1.
    assert type(doc["totalAttempts"]).__name__ == "Increment"
    assert type(doc["correctAttempts"]).__name__ == "Increment"
    assert "lastUpdated" in doc
    # Canonical bookmark shape (DB-01): details object, not True.
    bookmark = db.store["userBookmarks"]["user1"]["q123"]
    assert bookmark["questionId"] == "q123"
    assert bookmark["correctAnswer"] == "b"
    assert isinstance(bookmark["bookmarkedAtEpoch"], int)
    # Repeat: already recorded, counters do not move again.
    resp = client.post(
        "/api/v1/questions/record-progress",
        json={"questionId": "q123", "selectedIndex": 0},
        headers=USER1,
    )
    assert resp.json()["data"]["alreadyRecorded"] is True
    assert resp.json()["data"]["progressRecorded"] is False


def test_record_progress_defaults_match_frontend_payload(client, db):
    """Old payload (isCorrect only, unknown id): bookmark-only.

    No attempt is recorded -- the client's correctness claim is not
    trusted and an unknown question cannot be verified.
    """
    resp = client.post(
        "/api/v1/questions/record-progress",
        json={"questionId": "unknown", "isCorrect": False,
              "isBookmarked": False},
        headers=USER2,
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["progressRecorded"] is False
    assert "userProgress" not in db.store or not db.store.get("userProgress")


def test_record_progress_requires_auth_and_valid_input(client):
    resp = client.post(
        "/api/v1/questions/record-progress",
        json={"questionId": "q1", "isCorrect": True, "isBookmarked": False},
    )
    assert resp.status_code == 401
    resp = client.post(
        "/api/v1/questions/record-progress",
        json={"questionId": "a/b", "isCorrect": True},
        headers=USER1,
    )
    assert resp.status_code == 422
    resp = client.post(
        "/api/v1/questions/record-progress",
        json={"questionId": "q1", "isCorrect": True, "subject": "Biology"},
        headers=USER1,
    )
    assert resp.status_code == 422


# ---------- generate-quiz: retry cap, no infinite loop ----------

def test_generate_quiz_stops_after_retry_cap_on_bad_json(client):
    from app.api.v1.endpoints import questions

    calls = {"n": 0}

    def always_bad_json(prompt, timeout_sec=180, force_json=False, min_output_tokens=0):
        calls["n"] += 1
        return {"provider": "gemini", "data": {"candidates": [
            {"content": {"parts": [{"text": "not json at all"}]}}]}}

    with mock.patch.object(questions, "_llm_call", side_effect=always_bad_json):
        resp = client.post(
            "/api/v1/questions/generate-quiz",
            json={"subject": "Physics", "mode": "quick", "topic": "random"},
            headers=USER1,
        )
    assert resp.status_code == 502
    assert calls["n"] == 3  # capped, not an infinite loop


def test_generate_quiz_succeeds_with_valid_json(client):
    from app.api.v1.endpoints import questions

    payload = [{"question": f"Q{i}?", "options": ["a", "b", "c", "d"],
                "answer_index": 0, "topic": "Optics",
                "hint": "h", "explanation": "e"} for i in range(5)]
    import json as _json
    fake = {"provider": "gemini", "data": {"candidates": [
        {"content": {"parts": [{"text": _json.dumps(payload)}]}}]}}
    with mock.patch.object(questions, "_llm_call", return_value=fake) as llm:
        resp = client.post(
            "/api/v1/questions/generate-quiz",
            json={"subject": "Physics", "mode": "quick", "topic": "random"},
            headers=USER1,
        )
    assert resp.status_code == 200
    assert len(resp.json()["questions"]) == 5
    assert llm.call_count == 1


# ---------- Input validation: 422, never 500 ----------

def test_chat_wrong_type_is_422_not_500(client):
    for payload in ({"doubt": 123}, {"doubt": ["why?"]},
                    {"doubt": "why?", "options": "not-a-list"},
                    {"doubt": "why?", "question": 42}):
        resp = client.post("/api/v1/questions/chat", json=payload,
                           headers=USER1)
        assert resp.status_code == 422, payload


def test_chat_input_length_cap(client):
    resp = client.post(
        "/api/v1/questions/chat",
        json={"doubt": "x" * 2001},
        headers=USER1,
    )
    assert resp.status_code == 422


def test_generate_explanation_wrong_type_and_cap(client):
    resp = client.post(
        "/api/v1/questions/generate-explanation",
        json={"question": 123},
        headers=USER1,
    )
    assert resp.status_code == 422
    resp = client.post(
        "/api/v1/questions/generate-explanation",
        json={"question": "x" * 5001},
        headers=USER1,
    )
    assert resp.status_code == 422


def test_generate_quiz_input_caps(client):
    resp = client.post(
        "/api/v1/questions/generate-quiz",
        json={"subject": "Physics", "mode": "quick", "topic": "x" * 201},
        headers=USER1,
    )
    assert resp.status_code == 422


def test_mentor_query_cap_and_type(client):
    resp = client.post(
        "/api/v1/mentor/ask",
        json={"query": "x" * 2001},
        headers=USER1,
    )
    assert resp.status_code == 422
    resp = client.post(
        "/api/v1/mentor/ask",
        json={"query": 123},
        headers=USER1,
    )
    assert resp.status_code == 422


def test_mentor_llm_failure_is_generic_502(client):
    from app.api.v1.endpoints import mentor

    with mock.patch.object(
        mentor, "generate_text",
        side_effect=RuntimeError("internal provider detail that must not leak"),
    ):
        resp = client.post(
            "/api/v1/mentor/ask",
            json={"query": "Optics samjhao", "uid": "user1"},
            headers=USER1,
        )
    assert resp.status_code == 502
    assert "internal provider detail" not in resp.text
