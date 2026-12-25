"""Regression: Firestore Transaction.get() yields snapshots (generator).

Live Render logs (2026-12-25) showed
``AttributeError: 'generator' object has no attribute 'exists'`` on
mock start, battle matchmake, assessment start, store catalog,
session sync and update-streak -- every transactional read treated
the generator as a snapshot. The test fake returned a snapshot, so
the suite stayed green. The fake now yields like the real SDK and
these tests pin the behaviour end to end.
"""

import inspect

from conftest import USER1_TOKEN, auth_header


def test_fake_transaction_get_is_a_generator_like_real_firestore(db):
    ref = db.collection("users").document("user1")
    result = db.transaction().get(ref)
    assert inspect.isgenerator(result)
    snapshot = next(result)
    assert snapshot.exists
    assert snapshot.to_dict()["jeeCoins"] == 100


def test_txn_get_helper_unwraps_generator(db):
    from app.core.firestore_txn import txn_get

    ref = db.collection("users").document("user1")
    snapshot = txn_get(db.transaction(), ref)
    assert snapshot.exists
    assert snapshot.to_dict()["jeeCoins"] == 100

    missing = txn_get(
        db.transaction(), db.collection("users").document("nobody")
    )
    assert not missing.exists


def test_session_sync_survives_generator_transaction(client):
    resp = client.post(
        "/api/v1/users/session/sync",
        json={},
        headers=auth_header(USER1_TOKEN),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["jeeCoins"] == 100


def test_store_catalog_survives_generator_transaction(client):
    resp = client.get(
        "/api/v1/users/store/catalog", headers=auth_header(USER1_TOKEN)
    )
    assert resp.status_code == 200, resp.text


def test_mock_start_survives_generator_transaction(client):
    resp = client.post(
        "/api/v1/users/mock/start",
        json={},
        headers=auth_header(USER1_TOKEN),
    )
    assert resp.status_code == 200, resp.text


def test_assessment_start_survives_generator_transaction(client):
    resp = client.post(
        "/api/v1/users/assessment/start",
        json={},
        headers=auth_header(USER1_TOKEN),
    )
    assert resp.status_code == 200, resp.text


def test_battle_matchmake_survives_generator_transaction(client):
    resp = client.post(
        "/api/v1/users/battle/matchmake",
        json={},
        headers=auth_header(USER1_TOKEN),
    )
    assert resp.status_code == 200, resp.text


def test_update_streak_survives_generator_transaction(client):
    resp = client.post(
        "/api/v1/users/update-streak",
        json={},
        headers=auth_header(USER1_TOKEN),
    )
    assert resp.status_code == 200, resp.text
