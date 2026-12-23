"""P2 tests: server-scored mock, store catalog/unlock enforcement.

Mock: start returns questions without the answer key, submit scores
server-side (+4/-1/0), coins 50+2*correct once per attempt and once
per UTC day, repeat submit is idempotent, other users' attempts 404.
Store: catalog contract, coming_soon items cannot be bought, avatar
selection is enforced against the server unlock record, advanced
mock gate, premium_rag mentor context enforcement.
All external services mocked in conftest.py.
"""

from unittest import mock

from conftest import USER1_TOKEN, USER2_TOKEN, auth_header

USER1 = auth_header(USER1_TOKEN)
USER2 = auth_header(USER2_TOKEN)


def _start(client, headers=USER1, **body):
    resp = client.post("/api/v1/users/mock/start", json=body, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _answers_for(start_body, correct_ids=(), wrong_ids=()):
    """Build submit answers: correct/wrong by question id, rest blank."""
    from app.services.mock_bank import bank_by_id

    bank = bank_by_id()
    answers = []
    for q in start_body["questions"]:
        if q["id"] in correct_ids:
            idx = q["options"].index(bank[q["id"]]["correctAnswer"])
            answers.append({"questionId": q["id"], "selectedIndex": idx})
        elif q["id"] in wrong_ids:
            correct_idx = q["options"].index(bank[q["id"]]["correctAnswer"])
            wrong_idx = next(
                i for i, opt in enumerate(q["options"])
                if opt != bank[q["id"]]["correctAnswer"]
            )
            assert wrong_idx != correct_idx
            answers.append({"questionId": q["id"], "selectedIndex": wrong_idx})
    return answers


# ---------- Mock start: real bank size, no answer key ----------

def test_mock_start_serves_real_bank_without_answer_key(client):
    body = _start(client)
    # The whole existing bank is 29 questions -- not 75.
    assert body["total"] == 29
    assert len(body["questions"]) == 29
    assert body["maxScore"] == 29 * 4
    assert body["durationSeconds"] == 180 * 60
    subjects = {}
    for q in body["questions"]:
        subjects[q["subject"]] = subjects.get(q["subject"], 0) + 1
        # No answer key / hint / explanation leaks before submit.
        assert set(q) == {"id", "subject", "topic", "question", "options"}
        assert len(q["options"]) == 4
    assert subjects == {"Physics": 13, "Chemistry": 8, "Maths": 8}
    # Attempt is stored server-side for scoring.
    assert body["attemptId"]


def test_mock_start_requires_auth_and_valid_difficulty(client):
    assert client.post("/api/v1/users/mock/start", json={}).status_code == 401
    assert client.post(
        "/api/v1/users/mock/start",
        json={"difficulty": "impossible"}, headers=USER1,
    ).status_code == 422
    assert client.post(
        "/api/v1/users/mock/start",
        json={"uid": "user2"}, headers=USER1,
    ).status_code == 403


# ---------- Mock submit: server scoring + coins ----------

def test_mock_submit_scores_and_awards_server_side(client, db):
    start = _start(client)
    ids = [q["id"] for q in start["questions"]]
    answers = _answers_for(start, correct_ids=ids[:10], wrong_ids=ids[10:15])
    # Client-asserted score fields are rejected outright
    # (extra=forbid, runtime F-4) and award nothing.
    resp = client.post(
        "/api/v1/users/mock/submit",
        json={"attemptId": start["attemptId"], "answers": answers,
              "correct": 29, "score": 116, "coins": 999999},
        headers=USER1,
    )
    assert resp.status_code == 422, resp.text
    assert db.store["users"]["user1"]["jeeCoins"] == 100
    resp = client.post(
        "/api/v1/users/mock/submit",
        json={"attemptId": start["attemptId"], "answers": answers},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["correct"] == 10
    assert body["incorrect"] == 5
    assert body["unattempted"] == 14
    assert body["score"] == 10 * 4 - 5
    assert body["total"] == 29 and body["maxScore"] == 116
    assert body["amountAwarded"] == 50 + 2 * 10
    assert body["coinAwardEligible"] is True
    assert body["newBalance"] == 100 + 70
    assert db.store["users"]["user1"]["jeeCoins"] == 170
    # Answer key is revealed only now, per question.
    assert len(body["results"]) == 29
    assert all("correctAnswer" in r and "explanation" in r
               for r in body["results"])
    assert "percentile" not in body  # no cohort data; never invented


def test_mock_submit_repeat_is_idempotent(client, db):
    start = _start(client)
    ids = [q["id"] for q in start["questions"]]
    payload = {"attemptId": start["attemptId"],
               "answers": _answers_for(start, correct_ids=ids[:5])}
    first = client.post("/api/v1/users/mock/submit", json=payload,
                        headers=USER1).json()
    assert first["amountAwarded"] == 60
    # Repeat with DIFFERENT (all-correct) answers: stored result wins.
    payload2 = {"attemptId": start["attemptId"],
                "answers": _answers_for(start, correct_ids=ids)}
    second = client.post("/api/v1/users/mock/submit", json=payload2,
                         headers=USER1)
    assert second.status_code == 200
    body = second.json()
    assert body["alreadySubmitted"] is True
    assert body["amountAwarded"] == 0
    assert body["coinsAwarded"] == 0  # runtime F-7: authoritative 0 on resubmit
    assert body["correct"] == 5
    assert db.store["users"]["user1"]["jeeCoins"] == 160


def test_mock_coins_once_per_day_farming_blocked(client, db):
    # First attempt of the day awards; start+submit-empty farming
    # afterwards scores but awards 0.
    for attempt_no in range(3):
        start = _start(client)
        resp = client.post(
            "/api/v1/users/mock/submit",
            json={"attemptId": start["attemptId"], "answers": []},
            headers=USER1,
        )
        body = resp.json()
        assert body["correct"] == 0 and body["score"] == 0
        if attempt_no == 0:
            assert body["amountAwarded"] == 50
            assert body["coinAwardEligible"] is True
        else:
            assert body["amountAwarded"] == 0
            assert body["coinAwardEligible"] is False
    assert db.store["users"]["user1"]["jeeCoins"] == 150
    # A different user still has their own daily award.
    start = _start(client, headers=USER2)
    body = client.post(
        "/api/v1/users/mock/submit",
        json={"attemptId": start["attemptId"], "answers": []},
        headers=USER2,
    ).json()
    assert body["amountAwarded"] == 50


def test_mock_submit_other_users_attempt_and_unknown_404(client):
    start = _start(client)
    assert client.post(
        "/api/v1/users/mock/submit",
        json={"attemptId": start["attemptId"], "answers": []},
        headers=USER2,
    ).status_code == 404
    assert client.post(
        "/api/v1/users/mock/submit",
        json={"attemptId": "no-such-attempt", "answers": []},
        headers=USER1,
    ).status_code == 404
    assert client.post(
        "/api/v1/users/mock/submit",
        json={"attemptId": start["attemptId"], "answers": []},
    ).status_code == 401


def test_mock_submit_validation_errors(client):
    start = _start(client)
    qid = start["questions"][0]["id"]
    # Unknown question in answers.
    assert client.post(
        "/api/v1/users/mock/submit",
        json={"attemptId": start["attemptId"],
              "answers": [{"questionId": "not_in_attempt",
                           "selectedIndex": 0}]},
        headers=USER1,
    ).status_code == 400
    # Duplicate answer.
    assert client.post(
        "/api/v1/users/mock/submit",
        json={"attemptId": start["attemptId"],
              "answers": [{"questionId": qid, "selectedIndex": 0},
                          {"questionId": qid, "selectedIndex": 1}]},
        headers=USER1,
    ).status_code == 400
    # Option index out of range for a 4-option question.
    assert client.post(
        "/api/v1/users/mock/submit",
        json={"attemptId": start["attemptId"],
              "answers": [{"questionId": qid, "selectedIndex": 9}]},
        headers=USER1,
    ).status_code == 400
    # None of the failed submits consumed the attempt.
    resp = client.post(
        "/api/v1/users/mock/submit",
        json={"attemptId": start["attemptId"], "answers": []},
        headers=USER1,
    )
    assert resp.status_code == 200


def test_mock_submit_expired_attempt_410(client, db):
    start = _start(client)
    db.store["mockAttempts"][start["attemptId"]]["expiresAtEpoch"] = 1
    resp = client.post(
        "/api/v1/users/mock/submit",
        json={"attemptId": start["attemptId"], "answers": []},
        headers=USER1,
    )
    assert resp.status_code == 410
    assert db.store["users"]["user1"]["jeeCoins"] == 100


# ---------- Store catalog + coming_soon honesty ----------

def test_store_catalog_contract(client, db):
    db.store["users"]["user1"].update(
        {"jeeCoins": 700, "unlocked_items": ["avatar_ninja"]})
    resp = client.get("/api/v1/users/store/catalog", headers=USER1)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["jeeCoins"] == 700
    assert body["unlocked_items"] == ["avatar_ninja"]
    items = {i["item_id"]: i for i in body["items"]}
    assert items["avatar_ninja"]["price"] == 500
    assert items["avatar_ninja"]["status"] == "available"
    assert items["avatar_ninja"]["unlocked"] is True
    assert items["avatar_einstein"]["unlocked"] is False
    # Features that do not work yet are not sold as unlocks.
    assert items["premium_rag"]["status"] == "coming_soon"
    assert items["hard_mock"]["status"] == "coming_soon"
    assert client.get("/api/v1/users/store/catalog").status_code == 401


def test_coming_soon_items_cannot_be_purchased(client, db):
    db.store["users"]["user1"]["jeeCoins"] = 100000
    for item_id in ("premium_rag", "hard_mock"):
        resp = client.post(
            "/api/v1/users/store/purchase",
            json={"item_id": item_id}, headers=USER1,
        )
        assert resp.status_code == 409, resp.text
    # No charge, no unlock.
    assert db.store["users"]["user1"]["jeeCoins"] == 100000
    assert "unlocked_items" not in db.store["users"]["user1"]


def test_pre_p2_unlock_of_coming_soon_item_is_kept(client, db):
    # Someone who bought hard_mock before P2 keeps the unlock record
    # and re-"buying" charges nothing.
    db.store["users"]["user1"].update(
        {"jeeCoins": 300, "unlocked_items": ["hard_mock"]})
    resp = client.post(
        "/api/v1/users/store/purchase",
        json={"item_id": "hard_mock"}, headers=USER1,
    )
    assert resp.status_code == 200
    assert resp.json()["alreadyUnlocked"] is True
    assert db.store["users"]["user1"]["jeeCoins"] == 300


# ---------- Avatar enforcement ----------

def test_avatar_select_requires_unlock(client, db):
    resp = client.post(
        "/api/v1/users/profile/avatar",
        json={"avatar_id": "avatar_ninja"}, headers=USER1,
    )
    assert resp.status_code == 403
    assert "selectedAvatar" not in db.store["users"]["user1"]

    db.store["users"]["user1"].update(
        {"jeeCoins": 600, "unlocked_items": ["avatar_ninja"]})
    resp = client.post(
        "/api/v1/users/profile/avatar",
        json={"avatar_id": "avatar_ninja"}, headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["selectedAvatar"] == "avatar_ninja"
    assert db.store["users"]["user1"]["selectedAvatar"] == "avatar_ninja"
    # The other avatar is still locked.
    assert client.post(
        "/api/v1/users/profile/avatar",
        json={"avatar_id": "avatar_einstein"}, headers=USER1,
    ).status_code == 403
    # Clearing back to default always works.
    resp = client.post(
        "/api/v1/users/profile/avatar",
        json={"avatar_id": None}, headers=USER1,
    )
    assert resp.status_code == 200
    assert resp.json()["selectedAvatar"] is None


def test_avatar_select_rejects_non_avatar_and_unknown(client):
    for bad in ("premium_rag", "hard_mock", "avatar_god", "free"):
        assert client.post(
            "/api/v1/users/profile/avatar",
            json={"avatar_id": bad}, headers=USER1,
        ).status_code == 400
    assert client.post(
        "/api/v1/users/profile/avatar",
        json={"avatar_id": "avatar_ninja"},
    ).status_code == 401


def test_purchase_then_avatar_end_to_end(client, db):
    db.store["users"]["user1"]["jeeCoins"] = 500
    resp = client.post(
        "/api/v1/users/store/purchase",
        json={"item_id": "avatar_ninja"}, headers=USER1,
    )
    assert resp.status_code == 200 and resp.json()["newBalance"] == 0
    resp = client.post(
        "/api/v1/users/profile/avatar",
        json={"avatar_id": "avatar_ninja"}, headers=USER1,
    )
    assert resp.status_code == 200


# ---------- Advanced mock gate (hard_mock enforcement) ----------

def test_advanced_mock_coming_soon_409(client, db):
    # Even a pre-P2 unlock holder gets the honest coming-soon answer:
    # there is no advanced question set yet.
    db.store["users"]["user1"]["unlocked_items"] = ["hard_mock"]
    resp = client.post(
        "/api/v1/users/mock/start",
        json={"difficulty": "advanced"}, headers=USER1,
    )
    assert resp.status_code == 409


def test_advanced_mock_gate_enforces_unlock_when_available(client, db, monkeypatch):
    from app.api.v1.endpoints import users

    monkeypatch.setitem(users.STORE_CATALOG["hard_mock"], "status", "available")
    # Without the unlock: 403.
    resp = client.post(
        "/api/v1/users/mock/start",
        json={"difficulty": "advanced"}, headers=USER1,
    )
    assert resp.status_code == 403
    # With the unlock: starts.
    db.store["users"]["user1"]["unlocked_items"] = ["hard_mock"]
    resp = client.post(
        "/api/v1/users/mock/start",
        json={"difficulty": "advanced"}, headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["difficulty"] == "advanced"


# ---------- premium_rag enforcement in mentor context size ----------

def test_premium_rag_unlock_widens_mentor_context(client, db):
    from app.api.v1.endpoints import mentor

    seen_k = []

    def fake_rag_context(query, k, max_chars=6000):
        seen_k.append(k)
        return "textbook chunk"

    with mock.patch.object(mentor, "rag_context", fake_rag_context), \
            mock.patch.object(mentor, "generate_text",
                              return_value="samajh gaya bhai"):
        resp = client.post("/api/v1/mentor/ask",
                           json={"query": "rotation?"}, headers=USER1)
        assert resp.status_code == 200
        db.store["users"]["user1"]["unlocked_items"] = ["premium_rag"]
        resp = client.post("/api/v1/mentor/ask",
                           json={"query": "rotation?"}, headers=USER1)
        assert resp.status_code == 200
    assert seen_k == [2, 5]  # standard vs premium context chunks
