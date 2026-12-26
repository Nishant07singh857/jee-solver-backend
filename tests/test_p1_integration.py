"""P1 integration tests: cross-boundary flags closed in the QA phase.

Store purchase / battle coins are server-side with
Firestore-transaction idempotency; provider key goes in a header, never
the URL; solutions/solve-image response field matches the frontend.
All external services mocked in conftest.py.
"""

import io
import os
from unittest import mock

from PIL import Image

from conftest import USER1_TOKEN, USER2_TOKEN, auth_header

USER1 = auth_header(USER1_TOKEN)
USER2 = auth_header(USER2_TOKEN)


# ---------- Store purchase (server price, balance, unlock) ----------

def test_store_purchase_charges_server_price_not_client_price(client, db):
    db.store["users"]["user1"]["jeeCoins"] = 600
    # Tampered client price is rejected outright (extra=forbid,
    # runtime F-4); nothing is charged.
    resp = client.post(
        "/api/v1/users/store/purchase",
        json={"item_id": "avatar_ninja", "price": 1, "cost": 1},
        headers=USER1,
    )
    assert resp.status_code == 422, resp.text
    assert db.store["users"]["user1"]["jeeCoins"] == 600
    # Clean purchase charges the server price: avatar_ninja is 500.
    resp = client.post(
        "/api/v1/users/store/purchase",
        json={"item_id": "avatar_ninja"},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["price"] == 500
    assert body["newBalance"] == 100
    assert body["unlocked_items"] == ["avatar_ninja"]
    assert db.store["users"]["user1"]["jeeCoins"] == 100
    assert db.store["users"]["user1"]["unlocked_items"] == ["avatar_ninja"]


def test_store_purchase_insufficient_balance_no_charge(client, db):
    # user1 seeded with 100 coins; avatar_einstein costs 1000.
    # (hard_mock is coming_soon since P2 -- covered in P2 tests.)
    resp = client.post(
        "/api/v1/users/store/purchase",
        json={"item_id": "avatar_einstein"},
        headers=USER1,
    )
    assert resp.status_code == 400
    assert db.store["users"]["user1"]["jeeCoins"] == 100
    assert "unlocked_items" not in db.store["users"]["user1"]


def test_store_purchase_already_unlocked_charges_nothing(client, db):
    db.store["users"]["user1"].update(
        {"jeeCoins": 600, "unlocked_items": ["avatar_ninja"]}
    )
    resp = client.post(
        "/api/v1/users/store/purchase",
        json={"item_id": "avatar_ninja"},
        headers=USER1,
    )
    assert resp.status_code == 200
    assert resp.json()["alreadyUnlocked"] is True
    assert db.store["users"]["user1"]["jeeCoins"] == 600


def test_store_purchase_unknown_item_and_other_uid(client, db):
    assert client.post(
        "/api/v1/users/store/purchase",
        json={"item_id": "free_everything"},
        headers=USER1,
    ).status_code == 400
    assert client.post(
        "/api/v1/users/store/purchase",
        json={"uid": "user2", "item_id": "avatar_ninja"},
        headers=USER1,
    ).status_code == 403
    assert client.post(
        "/api/v1/users/store/purchase", json={"item_id": "avatar_ninja"}
    ).status_code == 401


# ---------- Mock claim retired (P2: server-scored mock) ----------
# P1's client-asserted claim could be farmed with fresh attemptIds.
# Since P2 it awards nothing (410); coins come only from
# mock/start + mock/submit server scoring (tests/test_p2_mock_store.py).

def test_mock_claim_retired_awards_nothing(client, db):
    payload = {"attemptId": "attempt-abc-1", "correct": 29, "total": 29,
               "coins": 999999}
    resp = client.post("/api/v1/users/mock-claim", json=payload, headers=USER1)
    assert resp.status_code == 410, resp.text
    assert resp.json()["code"] == "mock_claim_retired"
    assert "mock/start" in resp.json()["detail"]
    # No coins, no award record -- however often it is called.
    resp = client.post("/api/v1/users/mock-claim", json=payload, headers=USER1)
    assert resp.status_code == 410
    assert db.store["users"]["user1"]["jeeCoins"] == 100
    assert db.store.get("coinAwards", {}) == {}


def test_mock_claim_retired_still_requires_auth(client, db):
    assert client.post(
        "/api/v1/users/mock-claim",
        json={"attemptId": "a1", "correct": 10},
    ).status_code == 401
    assert db.store["users"]["user1"]["jeeCoins"] == 100


# ---------- Battle coins (verified battle, idempotency, battleWins) ----------

def test_battle_coins_once_per_battle_and_battle_wins(client, db):
    payload = {"amount": 50, "reason": "battle_win", "battleId": "battle-win"}
    resp = client.post("/api/v1/users/update-coins", json=payload, headers=USER1)
    assert resp.status_code == 200, resp.text
    assert resp.json()["amountAwarded"] == 50
    assert db.store["users"]["user1"]["jeeCoins"] == 150
    assert db.store["users"]["user1"]["battleWins"] == 1
    # Repeat-farming the same battle: no more coins, no more wins.
    resp = client.post("/api/v1/users/update-coins", json=payload, headers=USER1)
    assert resp.json()["alreadyClaimed"] is True
    assert resp.json()["amountAwarded"] == 0
    assert db.store["users"]["user1"]["jeeCoins"] == 150
    assert db.store["users"]["user1"]["battleWins"] == 1


def test_battle_coins_require_real_finished_battle(client, db):
    # No battleId: farming by omission is closed.
    assert client.post(
        "/api/v1/users/update-coins",
        json={"reason": "battle_win"},
        headers=USER1,
    ).status_code == 400
    # Fabricated battleId.
    assert client.post(
        "/api/v1/users/update-coins",
        json={"reason": "battle_win", "battleId": "made-up-battle"},
        headers=USER1,
    ).status_code == 404
    # Unfinished battle.
    db.store["battles"]["battle-live"] = {
        "status": "playing",
        "player1": {"uid": "user1", "score": 100},
        "player2": {"uid": "user2", "score": 0},
    }
    assert client.post(
        "/api/v1/users/update-coins",
        json={"reason": "battle_win", "battleId": "battle-live"},
        headers=USER1,
    ).status_code == 400
    # Claimed win where the stored result is a tie.
    assert client.post(
        "/api/v1/users/update-coins",
        json={"reason": "battle_win", "battleId": "battle-tie"},
        headers=USER1,
    ).status_code == 400
    assert db.store["users"]["user1"]["jeeCoins"] == 100


def test_battle_coins_non_participant_forbidden(client, db):
    db.store["battles"]["battle-others"] = {
        "status": "finished",
        "player1": {"uid": "someone-else", "score": 100},
        "player2": {"uid": "another", "score": 0},
    }
    resp = client.post(
        "/api/v1/users/update-coins",
        json={"reason": "battle_win", "battleId": "battle-others"},
        headers=USER1,
    )
    assert resp.status_code == 403
    assert db.store["users"]["user1"]["jeeCoins"] == 100


# ---------- Provider key in header, never URL query ----------

def test_nemotron_key_sent_as_header_not_url_query(monkeypatch):
    from app.api.v1.endpoints import questions

    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    captured = {}

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured.update(url=url, headers=headers or {})
        return FakeResponse()

    with mock.patch.object(questions.SESSION, "post", side_effect=fake_post):
        result = questions._llm_call("prompt")
    assert result["provider"] == "nemotron"
    assert "?key=" not in captured["url"]
    assert "key=" not in captured["url"]
    assert "integrate.api.nvidia.com" in captured["url"]
    assert captured["headers"].get("Authorization") == (
        "Bearer " + os.environ["NVIDIA_API_KEY"])


# ---------- photo-ai doubt tab contract: solutions/solve-image ----------

def test_solve_image_response_solution_field_matches_frontend(client):
    from app.api.v1.endpoints import solutions

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color=(1, 2, 3)).save(buf, format="PNG")
    with mock.patch.object(
        solutions, "generate_text", return_value="step-by-step solution"
    ):
        resp = client.post(
            "/api/v1/solutions/solve-image",
            files={"file": ("q.png", buf.getvalue(), "image/png")},
            headers=USER1,
        )
    assert resp.status_code == 200, resp.text
    # frontend/pages/photo-ai.js reads res.data.solution (solve.js too).
    assert resp.json()["solution"] == "step-by-step solution"
