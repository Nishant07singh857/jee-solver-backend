"""Instant practice check: turant sahi/galat + solution, pehla lock."""

from conftest import USER1_TOKEN, USER2_TOKEN, auth_header
from test_runtime_fixes import _generate_quiz, _seed_bank

USER1 = auth_header(USER1_TOKEN)
USER2 = auth_header(USER2_TOKEN)


def _check(client, session_id, qid, idx, headers=USER1):
    return client.post(
        "/api/v1/questions/quiz-check",
        json={
            "sessionId": session_id,
            "questionId": qid,
            "selectedIndex": idx,
        },
        headers=headers,
    )


def test_quiz_check_instant_wrong_reveals_answer_and_solution(client, db):
    _seed_bank(db)
    body = _generate_quiz(client)
    q = body["questions"][0]
    correct = db.store["questions"][q["id"]]["answer_index"]
    wrong = (correct + 1) % 4
    resp = _check(client, body["sessionId"], q["id"], wrong)
    assert resp.status_code == 200, resp.text
    row = resp.json()
    assert row["isCorrect"] is False
    assert row["selectedIndex"] == wrong
    assert row["correctIndex"] == correct
    assert row["correctAnswer"] == q["options"][correct]
    assert row["explanation"]
    assert row["alreadyChecked"] is False


def test_quiz_check_first_answer_locks_and_submit_uses_locked(client, db):
    _seed_bank(db)
    body = _generate_quiz(client)
    q = body["questions"][0]
    correct = db.store["questions"][q["id"]]["answer_index"]
    wrong = (correct + 1) % 4
    assert _check(client, body["sessionId"], q["id"], wrong).status_code == 200
    # Reveal ke baad sahi option check karne par bhi locked galat hi milega.
    again = _check(client, body["sessionId"], q["id"], correct)
    assert again.status_code == 200
    assert again.json()["alreadyChecked"] is True
    assert again.json()["selectedIndex"] == wrong
    assert again.json()["isCorrect"] is False
    # Submit me sahi index bhejne par bhi locked galat score hoga.
    resp = client.post(
        "/api/v1/questions/quiz-submit",
        json={
            "sessionId": body["sessionId"],
            "answers": [{"questionId": q["id"], "selectedIndex": correct}],
        },
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    result = resp.json()
    row = next(r for r in result["results"] if r["questionId"] == q["id"])
    assert row["selectedIndex"] == wrong
    assert row["isCorrect"] is False
    assert result["correct"] == 0


def test_quiz_check_correct_and_guards(client, db):
    _seed_bank(db)
    body = _generate_quiz(client)
    q = body["questions"][0]
    correct = db.store["questions"][q["id"]]["answer_index"]
    # Dusre user / unknown session = 404, unknown question / bad index = 400.
    assert _check(client, body["sessionId"], q["id"], correct, USER2).status_code == 404
    assert _check(client, "nope123", q["id"], correct).status_code == 404
    assert _check(client, body["sessionId"], "not-in-quiz", 0).status_code == 400
    assert _check(client, body["sessionId"], q["id"], 9).status_code == 400
    resp = _check(client, body["sessionId"], q["id"], correct)
    assert resp.status_code == 200
    assert resp.json()["isCorrect"] is True
    # Check se progress nahi badhta; woh sirf submit par ek baar.
    assert "userProgress" not in db.store or not db.store["userProgress"]
    # Submit ke baad check = 409.
    client.post(
        "/api/v1/questions/quiz-submit",
        json={"sessionId": body["sessionId"], "answers": []},
        headers=USER1,
    )
    assert _check(client, body["sessionId"], body["questions"][1]["id"], 0).status_code == 409
