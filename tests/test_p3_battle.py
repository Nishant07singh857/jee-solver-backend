"""P3 server-scored battle tests (all mock, no real Firebase).

Covers: matchmaking (real waiting player, no bot), answer key never
in the public battle doc/response, server scoring, deadline
rejection, answer idempotency, opponent-score tampering, winner +
coins exactly once (win/tie/forfeit), and legacy client-written
battles awarding nothing.
"""

import time

from conftest import USER1_TOKEN, USER2_TOKEN, auth_header

U1 = auth_header(USER1_TOKEN)
U2 = auth_header(USER2_TOKEN)


def _matchmake(client, headers):
    resp = client.post("/api/v1/users/battle/matchmake", json={}, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _started_battle(client):
    """user1 opens a room, user2 joins it; returns battleId."""
    first = _matchmake(client, U1)
    assert first["status"] == "waiting"
    assert first["player2"] is None  # no bot is ever substituted
    second = _matchmake(client, U2)
    assert second["battleId"] == first["battleId"]
    assert second["status"] == "playing"
    assert second["player2"]["uid"] == "user2"
    return first["battleId"]


def _correct_index(db, battle_id, index):
    return db.store["battlePrivate"][battle_id]["questions"][index]["correctIndex"]


def _answer(client, headers, battle_id, index, selected, **extra):
    return client.post(
        f"/api/v1/users/battle/{battle_id}/answer",
        json={"questionIndex": index, "selectedIndex": selected, **extra},
        headers=headers,
    )


def _advance(client, headers, battle_id):
    resp = client.post(
        f"/api/v1/users/battle/{battle_id}/advance", json={}, headers=headers
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _play_question(client, db, battle_id, index, u1_correct=True, u2_correct=False):
    correct = _correct_index(db, battle_id, index)
    options = db.store["battles"][battle_id]["questions"][index]["options"]
    wrong = next(i for i in range(len(options)) if i != correct)
    r1 = _answer(client, U1, battle_id, index, correct if u1_correct else wrong)
    assert r1.status_code == 200, r1.text
    r2 = _answer(client, U2, battle_id, index, correct if u2_correct else wrong)
    assert r2.status_code == 200, r2.text
    # Reveal window elapsed -> server may advance.
    db.store["battles"][battle_id]["bothAnsweredAtEpoch"] = time.time() - 3
    return _advance(client, U1, battle_id)


# ---------- Matchmaking + answer-key hygiene ----------

def test_matchmake_waiting_room_has_no_answer_key(client, db):
    battle = _matchmake(client, U1)
    assert battle["serverScored"] is True
    assert len(battle["questions"]) == 5
    for question in battle["questions"]:
        assert set(question) == {"subject", "topic", "question", "options"}
    stored = db.store["battles"][battle["battleId"]]
    assert "correctAnswer" not in str(stored)
    assert "correctIndex" not in str(stored)
    # The key exists only in the server-only private doc.
    assert len(db.store["battlePrivate"][battle["battleId"]]["questions"]) == 5


def test_matchmake_is_refresh_idempotent_and_expires(client, db):
    first = _matchmake(client, U1)
    again = _matchmake(client, U1)
    assert again["battleId"] == first["battleId"]
    # Expired waiting room: re-queue into a fresh room, old cancelled.
    db.store["battles"][first["battleId"]]["createdAtEpoch"] = time.time() - 3600
    fresh = _matchmake(client, U1)
    assert fresh["battleId"] != first["battleId"]
    assert db.store["battles"][first["battleId"]]["status"] == "cancelled"


def test_battle_routes_require_auth(client):
    assert client.post("/api/v1/users/battle/matchmake", json={}).status_code == 401
    assert client.get("/api/v1/users/battle/whatever").status_code == 401


def test_non_participant_cannot_read_or_answer(client, db):
    # A battle between user1 and a third party, seeded server-side.
    battle_id = _started_battle(client)
    db.store["battles"][battle_id]["player2"]["uid"] = "someone-else"
    assert client.get(f"/api/v1/users/battle/{battle_id}", headers=U2).status_code == 404  # no existence probing (M11)
    assert _answer(client, U2, battle_id, 0, 0).status_code == 403
    assert client.post(
        f"/api/v1/users/battle/{battle_id}/advance", json={}, headers=U2
    ).status_code == 403


# ---------- Scoring ----------

def test_server_scoring_correct_wrong_and_reveal(client, db):
    battle_id = _started_battle(client)
    correct = _correct_index(db, battle_id, 0)
    options = db.store["battles"][battle_id]["questions"][0]["options"]
    wrong = next(i for i in range(len(options)) if i != correct)

    r1 = _answer(client, U1, battle_id, 0, correct)
    assert r1.status_code == 200
    body = r1.json()
    # Points/score hidden until both lock (M11): no correctness
    # inference from a score delta before the reveal.
    assert body["points"] is None
    assert body["isCorrect"] is None
    assert body["correctIndex"] is None
    assert body["battle"]["player1"]["score"] == 0
    assert body["battle"]["player2"]["score"] == 0

    r2 = _answer(client, U2, battle_id, 0, wrong)
    assert r2.json()["points"] == -20
    assert r2.json()["correctIndex"] == correct
    assert 10 <= r2.json()["battle"]["player1"]["score"] <= 100
    assert r2.json()["battle"]["player2"]["score"] == -20


def test_answer_idempotent_same_and_locked_against_change(client, db):
    battle_id = _started_battle(client)
    correct = _correct_index(db, battle_id, 0)
    first = _answer(client, U1, battle_id, 0, correct).json()
    repeat = _answer(client, U1, battle_id, 0, correct)
    assert repeat.status_code == 200
    assert repeat.json()["alreadyAnswered"] is True
    assert first["points"] is None  # hidden until both lock
    assert repeat.json()["battle"]["player1"]["score"] == 0
    # Changing a locked answer (or answering a stale question) fails.
    other = (correct + 1) % len(db.store["battles"][battle_id]["questions"][0]["options"])
    assert _answer(client, U1, battle_id, 0, other).status_code == 409
    assert _answer(client, U1, battle_id, 3, correct).status_code == 409


def test_cannot_change_opponent_score_via_payload(client, db):
    battle_id = _started_battle(client)
    correct = _correct_index(db, battle_id, 0)
    # Tampered payload tries to set scores / impersonate the opponent.
    resp = _answer(
        client, U2, battle_id, 0, correct,
        score=9999, player1={"uid": "user1", "score": -9999},
    )
    # extra=forbid (runtime F-4): tamper fields are a 422 and no
    # score moves for either player.
    assert resp.status_code == 422
    battle = db.store["battles"][battle_id]
    assert battle["player1"]["score"] == 0
    assert battle["player2"]["score"] == 0
    # A clean answer still scores server-side.
    resp = _answer(client, U2, battle_id, 0, correct)
    assert resp.status_code == 200
    battle = db.store["battles"][battle_id]
    assert battle["player1"]["score"] == 0
    # Score applies only after both lock; tamper moved nothing.
    assert battle["player2"]["score"] == 0
    # Claiming the opponent's uid outright is a hard 403.
    assert _answer(client, U2, battle_id, 0, correct, uid="user1").status_code == 403


def test_deadline_rejects_late_answer_and_times_out(client, db):
    battle_id = _started_battle(client)
    correct = _correct_index(db, battle_id, 0)
    db.store["battles"][battle_id]["questionDeadlineEpoch"] = time.time() - 1
    late = _answer(client, U1, battle_id, 0, correct)
    assert late.status_code == 410
    battle = db.store["battles"][battle_id]
    assert battle["player1"]["score"] == 0
    assert battle["currentQuestionIndex"] == 1  # server advanced, timeout 0
    private = db.store["battlePrivate"][battle_id]["answers"]
    assert private["user1"]["0"]["timedOut"] is True
    assert private["user2"]["0"]["timedOut"] is True


def test_advance_not_due_while_question_open(client, db):
    battle_id = _started_battle(client)
    state = _advance(client, U1, battle_id)
    assert state["currentQuestionIndex"] == 0
    assert state["status"] == "playing"


# ---------- Finish: winner + coins exactly once ----------

def test_full_battle_winner_coins_and_wins_once(client, db):
    battle_id = _started_battle(client)
    state = None
    for index in range(5):
        state = _play_question(client, db, battle_id, index)
    assert state["status"] == "finished"
    assert state["winnerUid"] == "user1"
    assert state["coinsAwarded"] == {"user1": 50, "user2": 10}
    assert db.store["users"]["user1"]["jeeCoins"] == 150
    assert db.store["users"]["user2"]["jeeCoins"] == 60
    assert db.store["users"]["user1"]["battleWins"] == 1

    # Repeated advance / state / legacy update-coins: no double award.
    _advance(client, U1, battle_id)
    client.get(f"/api/v1/users/battle/{battle_id}", headers=U1)
    claim = client.post(
        "/api/v1/users/update-coins",
        json={"amount": 50, "reason": "battle_win", "battleId": battle_id},
        headers=U1,
    )
    assert claim.status_code == 200
    assert claim.json()["alreadyClaimed"] is True
    assert db.store["users"]["user1"]["jeeCoins"] == 150
    assert db.store["users"]["user1"]["battleWins"] == 1


def test_tie_awards_25_each_no_battle_win(client, db):
    battle_id = _started_battle(client)
    state = None
    for index in range(5):
        # Both pass every question: 0-0 tie.
        assert _answer(client, U1, battle_id, index, None).status_code == 200
        assert _answer(client, U2, battle_id, index, None).status_code == 200
        db.store["battles"][battle_id]["bothAnsweredAtEpoch"] = time.time() - 3
        state = _advance(client, U2, battle_id)
    assert state["status"] == "finished"
    assert state["winnerUid"] is None
    assert state["coinsAwarded"] == {"user1": 25, "user2": 25}
    assert db.store["users"]["user1"]["jeeCoins"] == 125
    assert "battleWins" not in db.store["users"]["user1"]


def test_forfeit_makes_opponent_winner_once(client, db):
    battle_id = _started_battle(client)
    _play_question(client, db, battle_id, 0)  # user1 ahead
    resp = client.post(f"/api/v1/users/battle/{battle_id}/leave", json={}, headers=U1)
    assert resp.status_code == 200
    state = resp.json()
    assert state["status"] == "finished"
    assert state["winnerUid"] == "user2"
    assert state["coinsAwarded"] == {"user1": 10, "user2": 50}
    again = client.post(f"/api/v1/users/battle/{battle_id}/leave", json={}, headers=U1)
    assert again.json()["coinsAwarded"] == {"user1": 10, "user2": 50}
    assert db.store["users"]["user2"]["jeeCoins"] == 100
    assert db.store["users"]["user2"]["battleWins"] == 1


def test_leave_waiting_room_cancels_without_coins(client, db):
    battle = _matchmake(client, U1)
    resp = client.post(
        f"/api/v1/users/battle/{battle['battleId']}/leave", json={}, headers=U1
    )
    assert resp.json()["status"] == "cancelled"
    assert db.store["users"]["user1"]["jeeCoins"] == 100


def test_legacy_client_written_battle_awards_nothing(client, db):
    db.store["battles"]["legacy-fake"] = {
        "status": "finished",
        "player1": {"uid": "user1", "score": 500, "answered": True},
        "player2": {"uid": "user2", "score": 0, "answered": True},
    }
    resp = client.post(
        "/api/v1/users/update-coins",
        json={"amount": 50, "reason": "battle_win", "battleId": "legacy-fake"},
        headers=U1,
    )
    assert resp.status_code == 400
    assert db.store["users"]["user1"]["jeeCoins"] == 100
