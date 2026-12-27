"""Built-in PYQ bank -> server session (QA flag 2026-12-23).

The frontend's local JSON bank mode used to score on the client;
record-progress could not verify its ids (not in the Firestore
question pool), so it answered bookmark-only/400 and userProgress
never moved -- dashboard weakness + revision never saw those
attempts. Now POST /questions/bank-quiz serves the same reviewed
bank from the server (app/data/mock_question_bank.json) as a normal
quiz session, and quiz-submit scores it against the server's own
answer key, updating userProgress exactly once.

Everything external is mocked via conftest; no real credential/API.
"""

import json

from conftest import USER1_TOKEN, USER2_TOKEN, auth_header

USER1 = auth_header(USER1_TOKEN)
USER2 = auth_header(USER2_TOKEN)

ANSWER_FIELDS = ("answer_index", "correctAnswer", "explanation")  # hint is served (not the key)


def _bank_entries(subject="Physics", year=2024):
    from app.services import mock_bank

    return [
        q for q in mock_bank.load_bank()
        if q["subject"] == subject and q["year"] == year
    ]


def _start_bank_quiz(client, subject="Physics", year=2024, headers=USER1):
    resp = client.post(
        "/api/v1/questions/bank-quiz",
        json={"subject": subject, "year": year},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_bank_quiz_serves_server_bank_without_answer_key(client, db):
    entries = _bank_entries()
    assert entries  # Physics 2024 exists in the reviewed bank
    body = _start_bank_quiz(client)
    # Same contract shape as generate-quiz, mode "json".
    assert set(body) == {
        "sessionId", "subject", "mode", "total", "expiresAtEpoch",
        "questions", "quizTitle", "message",
    }
    assert body["subject"] == "Physics"
    assert body["mode"] == "json"
    assert body["total"] == len(entries)
    # The bank's own ids, in bank order -- not client-invented.
    assert [q["id"] for q in body["questions"]] == [e["id"] for e in entries]
    for q in body["questions"]:
        assert set(q) == {
            "id", "question", "options", "subject", "topic",
            "difficulty", "hint",
        }
        for field in ANSWER_FIELDS:
            assert field not in q
    assert "correctAnswer" not in json.dumps(body)
    assert "answer_index" not in json.dumps(body)
    # Session stored server-side with the key, owned by the caller.
    session = db.store["quizSessions"][body["sessionId"]]
    assert session["uid"] == "user1"
    assert session["mode"] == "json"
    assert session["status"] == "in_progress"
    for stored, entry in zip(session["questions"], entries):
        assert stored["options"][stored["answer_index"]] == entry["correctAnswer"]


def test_bank_quiz_submit_records_user_progress_once(client, db):
    """The core regression: local PYQ attempts now reach userProgress."""
    entries = _bank_entries()
    body = _start_bank_quiz(client)
    answers = []
    for i, entry in enumerate(entries):
        correct = entry["options"].index(entry["correctAnswer"])
        if i == 0:
            selected = correct                    # correct
        elif i == 1:
            selected = (correct + 1) % 4          # wrong
        else:
            selected = None                       # unattempted
        answers.append({"questionId": entry["id"], "selectedIndex": selected})
    resp = client.post(
        "/api/v1/questions/quiz-submit",
        json={"sessionId": body["sessionId"], "answers": answers},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    result = resp.json()
    assert result["alreadySubmitted"] is False
    assert result["correct"] == 1
    assert result["incorrect"] == 1
    assert result["unattempted"] == len(entries) - 2
    # Key + explanation revealed only after submit.
    assert all("correctIndex" in r and "explanation" in r
               for r in result["results"])
    # userProgress docs exist for the two attempted topics.
    first, second = entries[0], entries[1]
    doc = db.store["userProgress"][f"user1_Physics_{first['topic']}"]
    assert doc["totalAttempts"].value == 1
    assert doc["correctAttempts"].value == 1
    doc = db.store["userProgress"][f"user1_Physics_{second['topic']}"]
    assert doc["totalAttempts"].value == 1
    assert doc["correctAttempts"].value == 0

    # Repeat submit (even all-correct) returns the stored result and
    # does not double-count progress.
    all_correct = [{
        "questionId": e["id"],
        "selectedIndex": e["options"].index(e["correctAnswer"]),
    } for e in entries]
    resp = client.post(
        "/api/v1/questions/quiz-submit",
        json={"sessionId": body["sessionId"], "answers": all_correct},
        headers=USER1,
    )
    assert resp.status_code == 200
    assert resp.json()["alreadySubmitted"] is True
    assert resp.json()["correct"] == 1
    doc = db.store["userProgress"][f"user1_Physics_{first['topic']}"]
    assert doc["totalAttempts"].value == 1


def test_bank_quiz_client_cannot_farm_or_inject(client, db):
    # No token -> 401.
    assert client.post(
        "/api/v1/questions/bank-quiz",
        json={"subject": "Physics", "year": 2024},
    ).status_code == 401
    # Client-supplied questions/answers/correctness are refused
    # (extra="forbid"), never trusted.
    assert client.post(
        "/api/v1/questions/bank-quiz",
        json={"subject": "Physics", "year": 2024,
              "questions": [{"id": "x", "correctAnswer": "a"}]},
        headers=USER1,
    ).status_code == 422
    # Strict types: year as string, unknown subject -> 422.
    assert client.post(
        "/api/v1/questions/bank-quiz",
        json={"subject": "Physics", "year": "2024"}, headers=USER1,
    ).status_code == 422
    assert client.post(
        "/api/v1/questions/bank-quiz",
        json={"subject": "Biology", "year": 2024}, headers=USER1,
    ).status_code == 422
    assert not db.store.get("quizSessions")

    # isCorrect claim inside quiz-submit answers is refused too;
    # scoring comes only from selectedIndex vs the server key.
    body = _start_bank_quiz(client)
    qid = body["questions"][0]["id"]
    assert client.post(
        "/api/v1/questions/quiz-submit",
        json={"sessionId": body["sessionId"], "answers": [
            {"questionId": qid, "selectedIndex": 0, "isCorrect": True}]},
        headers=USER1,
    ).status_code == 422
    # Someone else cannot submit (or probe) this session.
    assert client.post(
        "/api/v1/questions/quiz-submit",
        json={"sessionId": body["sessionId"], "answers": []},
        headers=USER2,
    ).status_code == 404
    assert not db.store.get("userProgress")


def test_bank_quiz_unknown_year_404_no_session(client, db):
    # Physics has no 2019 bank questions: honest 404, nothing served.
    assert _bank_entries("Physics", 2019) == []
    resp = client.post(
        "/api/v1/questions/bank-quiz",
        json={"subject": "Physics", "year": 2019},
        headers=USER1,
    )
    assert resp.status_code == 404
    assert not db.store.get("quizSessions")


def test_bank_quiz_every_subject_year_matches_bank(client, db):
    """Every subject/year slice the frontend offers is servable."""
    from app.services import mock_bank

    slices = {(q["subject"], q["year"]) for q in mock_bank.load_bank()}
    assert slices
    for subject, year in sorted(slices):
        body = _start_bank_quiz(client, subject, year)
        expected = _bank_entries(subject, year)
        # One sitting is capped at 25 sampled questions.
        assert body["total"] == min(25, len(expected))
        served_ids = [q["id"] for q in body["questions"]]
        assert len(set(served_ids)) == len(served_ids)
        assert set(served_ids) <= {e["id"] for e in expected}
        if len(expected) <= 25:
            assert served_ids == [e["id"] for e in expected]
        assert all(q["subject"] == subject for q in body["questions"])
