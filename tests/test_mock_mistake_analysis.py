"""Mock mistake analysis: galat/chhode sawal mistakeBank mein,
samay+jawab se wajah ka andaza, student ki chuni wajah save.

Pehle mock ke galat sawal mistakeBank mein jaate hi nahi the (sirf
quiz.js likhta tha), isliye mock-results ka "Revise my mistakes"
khaali revision par le jaata tha.
"""

from conftest import USER1_TOKEN, USER2_TOKEN, auth_header

USER1 = auth_header(USER1_TOKEN)
USER2 = auth_header(USER2_TOKEN)


def _start(client, headers=USER1):
    resp = client.post("/api/v1/users/mock/start", json={}, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _wrong_index(question):
    from app.services.mock_bank import bank_by_id

    correct = bank_by_id()[question["id"]]["correctAnswer"]
    return next(
        i for i, opt in enumerate(question["options"]) if opt != correct
    )


def _correct_index(question):
    from app.services.mock_bank import bank_by_id

    correct = bank_by_id()[question["id"]]["correctAnswer"]
    return question["options"].index(correct)


def _submit(client, start, answers, headers=USER1):
    resp = client.post(
        "/api/v1/users/mock/submit",
        json={"attemptId": start["attemptId"], "answers": answers},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_suggested_reason_thresholds():
    from app.api.v1.endpoints.users import _suggested_mistake_reason

    # Sahi jawab par kabhi wajah nahi.
    assert _suggested_mistake_reason("5", "5", True, 0, 10) is None
    # Paas wala number = calculation, samay chahe jo ho.
    assert _suggested_mistake_reason("9.8", "10", False, 0, 300) == "calculation"
    assert _suggested_mistake_reason("-5", "5", False, 0, 300) == "calculation"
    assert _suggested_mistake_reason("50", "5", False, 0, 300) == "calculation"
    # Bahut jaldi galat = silly; dugna budget = time; poora budget
    # kha kar galat = concept; beech mein andaza nahi.
    assert _suggested_mistake_reason("x", "y", False, 0, 15) == "silly"
    assert _suggested_mistake_reason("x", "y", False, 0, 400) == "time"
    assert _suggested_mistake_reason("x", "y", False, 0, 200) == "concept"
    assert _suggested_mistake_reason("x", "y", False, 0, 90) is None
    assert _suggested_mistake_reason("x", "y", False, 0, None) is None
    # Chhoda sawal: poora budget khaya toh time, warna andaza nahi.
    assert _suggested_mistake_reason(None, "y", False, None, 200) == "time"
    assert _suggested_mistake_reason(None, "y", False, None, 5) is None
    assert _suggested_mistake_reason(None, "y", False, None, None) is None


def test_submit_saves_wrong_and_unattempted_to_mistake_bank(client, db):
    start = _start(client)
    questions = start["questions"]
    wrong_q, correct_q = questions[0], questions[1]
    answers = [
        {"questionId": wrong_q["id"],
         "selectedIndex": _wrong_index(wrong_q), "timeSpentSeconds": 12},
        {"questionId": correct_q["id"],
         "selectedIndex": _correct_index(correct_q), "timeSpentSeconds": 60},
        # Baaki sab unattempted (answers mein hi nahi).
    ]
    body = _submit(client, start, answers)
    by_id = {r["questionId"]: r for r in body["results"]}
    assert by_id[wrong_q["id"]]["timeSpentSeconds"] == 12
    assert by_id[wrong_q["id"]]["suggestedReason"] in (
        "silly", "calculation")  # numeric-close pehle aata hai
    assert by_id[wrong_q["id"]]["mistakeReason"] is None
    assert by_id[correct_q["id"]]["suggestedReason"] is None
    # 1 galat + baaki chhode = total-1 mistake docs; sahi wala nahi.
    assert body["mistakesSaved"] == len(questions) - 1
    bank_docs = db.store.get("mistakeBank", {})
    assert len(bank_docs) == len(questions) - 1
    assert f"user1_{correct_q['id']}" not in bank_docs
    doc = bank_docs[f"user1_{wrong_q['id']}"]
    assert doc["userId"] == "user1"
    assert doc["questionId"] == wrong_q["id"]
    assert doc["source"] == "mock"
    assert doc["mistakeReason"] is None
    assert doc["suggestedReason"] == by_id[wrong_q["id"]]["suggestedReason"]
    assert doc["userAnswer"] == wrong_q["options"][_wrong_index(wrong_q)]
    assert doc["reviewCount"] == 0 and doc["mastered"] is False
    assert len(doc["reviewSchedule"]) == 3
    # Chhode sawal ka userAnswer khaali, wajah ka andaza nahi (samay nahi).
    skipped = bank_docs[f"user1_{questions[2]['id']}"]
    assert skipped["userAnswer"] == ""
    assert skipped["suggestedReason"] is None


def test_repeat_submit_does_not_reset_mistake_bank(client, db):
    start = _start(client)
    q = start["questions"][0]
    answers = [{"questionId": q["id"], "selectedIndex": _wrong_index(q)}]
    _submit(client, start, answers)
    # Student wajah chunta hai, phir repeat submit aata hai.
    resp = client.post(
        "/api/v1/users/mock/mistake-reason",
        json={"attemptId": start["attemptId"], "questionId": q["id"],
              "reason": "concept"},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    again = _submit(client, start, answers)
    assert again["alreadySubmitted"] is True
    doc = db.store["mistakeBank"][f"user1_{q['id']}"]
    assert doc["mistakeReason"] == "concept"


def test_mistake_reason_endpoint_saves_and_clears(client, db):
    start = _start(client)
    q = start["questions"][0]
    _submit(client, start,
            [{"questionId": q["id"], "selectedIndex": _wrong_index(q),
              "timeSpentSeconds": 400}])
    resp = client.post(
        "/api/v1/users/mock/mistake-reason",
        json={"attemptId": start["attemptId"], "questionId": q["id"],
              "reason": "time"},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "success": True, "questionId": q["id"],
        "mistakeReason": "time", "inMistakeBank": True,
    }
    assert db.store["mistakeBank"][f"user1_{q['id']}"]["mistakeReason"] == "time"
    attempt = db.store["mockAttempts"][start["attemptId"]]
    entry = next(r for r in attempt["result"]["results"]
                 if r["questionId"] == q["id"])
    assert entry["mistakeReason"] == "time"
    assert entry["suggestedReason"] in ("time", "calculation")
    # Clear: null wapas.
    resp = client.post(
        "/api/v1/users/mock/mistake-reason",
        json={"attemptId": start["attemptId"], "questionId": q["id"],
              "reason": None},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    assert db.store["mistakeBank"][f"user1_{q['id']}"]["mistakeReason"] is None


def test_mistake_reason_endpoint_guards(client, db):
    start = _start(client)
    correct_q, wrong_q = start["questions"][0], start["questions"][1]
    # Submit se pehle tag nahi.
    resp = client.post(
        "/api/v1/users/mock/mistake-reason",
        json={"attemptId": start["attemptId"], "questionId": wrong_q["id"],
              "reason": "silly"},
        headers=USER1,
    )
    assert resp.status_code == 409
    _submit(client, start, [
        {"questionId": correct_q["id"],
         "selectedIndex": _correct_index(correct_q)},
        {"questionId": wrong_q["id"],
         "selectedIndex": _wrong_index(wrong_q)},
    ])
    # Sahi sawal par wajah nahi.
    resp = client.post(
        "/api/v1/users/mock/mistake-reason",
        json={"attemptId": start["attemptId"],
              "questionId": correct_q["id"], "reason": "silly"},
        headers=USER1,
    )
    assert resp.status_code == 400
    # Doosre user ka attempt 404, anjaan sawal 404, galat wajah 422.
    resp = client.post(
        "/api/v1/users/mock/mistake-reason",
        json={"attemptId": start["attemptId"], "questionId": wrong_q["id"],
              "reason": "silly"},
        headers=USER2,
    )
    assert resp.status_code == 404
    resp = client.post(
        "/api/v1/users/mock/mistake-reason",
        json={"attemptId": start["attemptId"], "questionId": "nope123",
              "reason": "silly"},
        headers=USER1,
    )
    assert resp.status_code == 404
    resp = client.post(
        "/api/v1/users/mock/mistake-reason",
        json={"attemptId": start["attemptId"], "questionId": wrong_q["id"],
              "reason": "lazy"},
        headers=USER1,
    )
    assert resp.status_code == 422
    assert client.post(
        "/api/v1/users/mock/mistake-reason",
        json={"attemptId": start["attemptId"], "questionId": wrong_q["id"],
              "reason": "silly"},
    ).status_code == 401


def test_mistake_reason_backfills_old_attempt(client, db):
    # Feature se pehle ka submitted attempt: mistakeBank doc nahi hai,
    # tag karne par backfill ho jaana chahiye.
    start = _start(client)
    q = start["questions"][0]
    _submit(client, start,
            [{"questionId": q["id"], "selectedIndex": _wrong_index(q)}])
    db.store["mistakeBank"].clear()
    resp = client.post(
        "/api/v1/users/mock/mistake-reason",
        json={"attemptId": start["attemptId"], "questionId": q["id"],
              "reason": "calculation"},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["inMistakeBank"] is True
    doc = db.store["mistakeBank"][f"user1_{q['id']}"]
    assert doc["mistakeReason"] == "calculation"
    assert doc["question"] == q["question"]


def test_submit_rejects_absurd_time_spent(client):
    start = _start(client)
    q = start["questions"][0]
    resp = client.post(
        "/api/v1/users/mock/submit",
        json={"attemptId": start["attemptId"], "answers": [
            {"questionId": q["id"], "selectedIndex": 0,
             "timeSpentSeconds": 999999}]},
        headers=USER1,
    )
    assert resp.status_code == 422
