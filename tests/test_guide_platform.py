"""Guide platform layers L5/L6/L10/L16/L19/L21 (all mock).

- L5: one additive error envelope {detail, code, requestId};
  OpenAPI/docs stay disabled; API.md covers every live route.
- L6: firestore.indexes.json declares the composite indexes the
  code's queries need; firebase.json wires it.
- L10: routes that had no bucket (topics, update-coins, battle*,
  mock-claim) now sit in the read/write buckets with 429 +
  Retry-After.
- L16: topics is private-cacheable; leaderboard raw rows are
  TTL-cached in-process with per-caller rendering; private
  responses stay no-store.
- L19: /api/v1/metrics is authenticated, aggregate-only.
- L21: matchmake scan is bounded (oldest 50 waiting rooms).
"""

import json
import time
from pathlib import Path
from unittest import mock

from conftest import USER1_TOKEN, USER2_TOKEN, auth_header

U1 = auth_header(USER1_TOKEN)
U2 = auth_header(USER2_TOKEN)
BACKEND_ROOT = Path(__file__).resolve().parents[1]


# ---------------- L5: error envelope + docs surface ----------------

def test_error_envelope_401_detail_unchanged(client):
    resp = client.get("/api/v1/users/leaderboard")
    assert resp.status_code == 401
    body = resp.json()
    assert body["detail"] == "Invalid or expired authentication token."
    assert body["code"] == "unauthorized"
    assert body["requestId"] == resp.headers["x-request-id"]


def test_error_envelope_403_and_unknown_route_404(client):
    resp = client.get("/api/v1/progress/overall/user2", headers=U1)
    assert resp.status_code == 403
    assert resp.json()["code"] == "forbidden"

    resp = client.get("/api/v1/no-such-route", headers=U1)
    assert resp.status_code == 404
    assert resp.json()["code"] == "not_found"
    assert resp.json()["requestId"] == resp.headers["x-request-id"]


def test_error_envelope_422_keeps_detail_list(client):
    resp = client.get(
        "/api/v1/questions/topics?subject=Biology", headers=U1
    )
    assert resp.status_code == 422
    body = resp.json()
    assert isinstance(body["detail"], list) and body["detail"]
    assert body["code"] == "validation_error"
    assert body["requestId"] == resp.headers["x-request-id"]


def test_error_envelope_413_body_too_large(client):
    resp = client.post(
        "/api/v1/users/mock-claim",
        content=b'{"pad":"' + b"x" * (300 * 1024) + b'"}',
        headers={**U1, "Content-Type": "application/json"},
    )
    assert resp.status_code == 413
    body = resp.json()
    assert body["detail"] == "Request body too large."
    assert body["code"] == "payload_too_large"
    assert body["requestId"] == resp.headers["x-request-id"]


def test_openapi_and_docs_disabled(client):
    for path in ("/docs", "/redoc", "/openapi.json",
                 "/api/v1/openapi.json"):
        assert client.get(path).status_code == 404, path
        assert client.get(path, headers=U1).status_code == 404, path


def test_api_md_covers_every_live_route():
    import main

    api_md = (BACKEND_ROOT / "API.md").read_text()
    missing = []
    for route in main.app.routes:
        if not getattr(route, "methods", None):
            continue
        if route.path not in api_md:
            missing.append(route.path)
    assert not missing, f"API.md missing routes: {missing}"


# ---------------- L6: indexes ----------------

def test_firestore_indexes_declared_and_wired():
    indexes = json.loads(
        (BACKEND_ROOT / "firestore.indexes.json").read_text()
    )["indexes"]
    declared = {
        (
            idx["collectionGroup"],
            tuple(
                (f["fieldPath"], f["order"]) for f in idx["fields"]
            ),
        )
        for idx in indexes
    }
    # Equality + order_by queries cannot run without these.
    assert ("battles", (("status", "ASCENDING"),
                        ("createdAtEpoch", "ASCENDING"))) in declared
    assert ("notifications", (("uid", "ASCENDING"),
                              ("createdAtEpoch", "DESCENDING"))) in declared
    # Equality + equality queries the code runs.
    assert ("assessmentAttempts", (("uid", "ASCENDING"),
                                   ("status", "ASCENDING"))) in declared
    assert ("questions", (("subject", "ASCENDING"),
                          ("topic", "ASCENDING"))) in declared
    assert ("notifications", (("uid", "ASCENDING"),
                              ("read", "ASCENDING"))) in declared

    firebase = json.loads((BACKEND_ROOT / "firebase.json").read_text())
    assert firebase["firestore"]["indexes"] == "firestore.indexes.json"
    assert firebase["firestore"]["rules"] == "firestore.rules"


# ---------------- L10: previously unlimited routes ----------------

def test_topics_read_bucket_429_retry_after(client, monkeypatch):
    monkeypatch.setenv("READ_RATE_LIMIT_MAX_REQUESTS", "2")
    url = "/api/v1/questions/topics?subject=Physics"
    assert client.get(url, headers=U1).status_code == 200
    assert client.get(url, headers=U1).status_code == 200
    resp = client.get(url, headers=U1)
    assert resp.status_code == 429
    assert int(resp.headers["retry-after"]) >= 1
    assert resp.json()["code"] == "rate_limited"


def test_mock_claim_write_bucket_429(client, monkeypatch):
    monkeypatch.setenv("WRITE_RATE_LIMIT_MAX_REQUESTS", "1")
    first = client.post("/api/v1/users/mock-claim", headers=U1)
    assert first.status_code == 410
    assert first.json()["code"] == "mock_claim_retired"
    second = client.post("/api/v1/users/mock-claim", headers=U1)
    assert second.status_code == 429
    assert int(second.headers["retry-after"]) >= 1


def test_battle_state_read_bucket_429(client, monkeypatch):
    monkeypatch.setenv("READ_RATE_LIMIT_MAX_REQUESTS", "1")
    url = "/api/v1/users/battle/no-such-battle"
    assert client.get(url, headers=U1).status_code == 404
    assert client.get(url, headers=U1).status_code == 429


def test_update_coins_write_bucket_429(client, monkeypatch):
    monkeypatch.setenv("WRITE_RATE_LIMIT_MAX_REQUESTS", "1")
    payload = {"reason": "battle", "battleId": "battle-win",
               "amount": 50}
    first = client.post(
        "/api/v1/users/update-coins", json=payload, headers=U1
    )
    assert first.status_code == 200, first.text
    second = client.post(
        "/api/v1/users/update-coins", json=payload, headers=U1
    )
    assert second.status_code == 429
    assert int(second.headers["retry-after"]) >= 1


def test_every_protected_route_has_a_rate_limit_bucket():
    """No authenticated route is unlimited (L10 inventory)."""
    import main
    from app.core import rate_limit

    buckets = {
        rate_limit.enforce_llm_rate_limit,
        rate_limit.enforce_light_llm_rate_limit,
        rate_limit.enforce_heavy_llm_rate_limit,
        rate_limit.enforce_read_rate_limit,
        rate_limit.enforce_write_rate_limit,
    }

    def calls(dependant):
        out = []
        for dep in dependant.dependencies:
            out.append(dep.call)
            out.extend(calls(dep))
        return out

    unlimited = []
    for route in main.app.routes:
        if not getattr(route, "methods", None):
            continue
        if route.path in ("/", "/api/v1/health", "/api/v1/ready", "/health", "/ready"):
            continue
        if not buckets.intersection(calls(route.dependant)):
            unlimited.append(route.path)
    assert not unlimited, f"routes without a rate-limit bucket: {unlimited}"


# ---------------- L16: caching ----------------

def test_topics_private_cacheable_others_no_store(client):
    resp = client.get(
        "/api/v1/questions/topics?subject=Chemistry", headers=U1
    )
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "private, max-age=3600"

    # Per-caller/private responses are never cacheable.
    resp = client.get("/api/v1/users/leaderboard", headers=U1)
    assert resp.headers["cache-control"] == "no-store"
    resp = client.get("/api/v1/users/store/catalog", headers=U1)
    assert resp.headers["cache-control"] == "no-store"
    # Even an error on the cacheable path is no-store.
    resp = client.get("/api/v1/questions/topics?subject=X", headers=U1)
    assert resp.status_code == 422
    assert resp.headers["cache-control"] == "no-store"


def test_leaderboard_cache_serves_without_db_and_renders_per_user(client):
    from app.api.v1.endpoints import users

    first = client.get("/api/v1/users/leaderboard", headers=U1)
    assert first.status_code == 200
    assert first.json()["leaderboard"][0]["isCurrentUser"] is True

    # Warm cache: Firestore down, leaderboard still answers, and the
    # per-caller flag is rendered for user2 -- not user1's cached one.
    with mock.patch.object(
        users.firestore, "client",
        side_effect=RuntimeError("db down"),
    ):
        second = client.get("/api/v1/users/leaderboard", headers=U2)
    assert second.status_code == 200
    rows = second.json()["leaderboard"]
    assert rows[0]["isCurrentUser"] is False
    assert rows[1]["isCurrentUser"] is True
    assert all("docId" not in row and "uid" not in row for row in rows)


def test_leaderboard_cache_ttl_zero_disables(client, monkeypatch):
    from app.api.v1.endpoints import users

    monkeypatch.setenv("LEADERBOARD_CACHE_TTL_SECONDS", "0")
    assert client.get(
        "/api/v1/users/leaderboard", headers=U1
    ).status_code == 200
    with mock.patch.object(
        users.firestore, "client",
        side_effect=RuntimeError("db down"),
    ):
        resp = client.get("/api/v1/users/leaderboard", headers=U1)
    assert resp.status_code == 500
    assert resp.json()["code"] == "internal_error"


def test_cache_unit_expiry_invalidate_stats():
    from app.core import cache

    cache.reset_cache()
    cache.cache_set("k", {"v": 1}, ttl_seconds=60)
    assert cache.cache_get("k") == {"v": 1}
    # Backdate the entry: expired reads miss and evict.
    cache._entries["k"] = (time.monotonic() - 1, {"v": 1})
    assert cache.cache_get("k") is None
    cache.cache_set("leaderboard:20", [1], ttl_seconds=60)
    cache.cache_set("other", [2], ttl_seconds=60)
    cache.cache_invalidate("leaderboard:")
    assert cache.cache_get("leaderboard:20") is None
    assert cache.cache_get("other") == [2]
    # ttl 0 never stores.
    cache.cache_set("never", 1, ttl_seconds=0)
    assert cache.cache_get("never") is None
    stats = cache.cache_stats()
    assert stats["hits"] >= 2 and stats["misses"] >= 3
    cache.reset_cache()


# ---------------- L19: metrics ----------------

def test_metrics_requires_auth_and_is_aggregate_only(client, monkeypatch):
    assert client.get("/api/v1/metrics").status_code == 401
    # Operator-only (M5): a plain student gets 403.
    assert client.get("/api/v1/metrics", headers=U1).status_code == 403
    monkeypatch.setenv("METRICS_ALLOWED_UIDS", "user1")
    client.get("/api/v1/users/leaderboard", headers=U1)
    resp = client.get("/api/v1/metrics", headers=U1)
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    body = resp.json()
    assert body["status"] == "ok"
    metrics = body["metrics"]
    assert metrics["requests"] >= 2
    assert metrics["byStatusClass"]["2xx"] >= 1
    assert metrics["byMethod"]["GET"] >= 2
    assert metrics["uptimeSeconds"] >= 0
    assert set(metrics["cache"]) == {"entries", "hits", "misses"}
    # No PII / paths / config in the signal.
    assert "user1" not in resp.text
    assert "/api/v1/users" not in resp.text
    assert "leaderboard:20" not in resp.text


def test_health_ready_still_public_and_shallow(client):
    assert client.get("/api/v1/health").json()["status"] == "ok"
    ready = client.get("/api/v1/ready")
    assert ready.status_code == 200
    assert ready.json() == {"status": "ready", "checks": {"config": "ok"}}


# ---------------- L21: bounded matchmake scan ----------------

def test_matchmake_expires_stale_rooms_and_joins_fresh(client, db):
    now = time.time()
    # 50 expired waiting rooms (oldest) fill the bounded scan; a
    # fresh joinable room sits just past the cap. Sweep H5: stale
    # rooms are expired during the scan and the rescan joins the
    # fresh room instead of starving behind the clog.
    for i in range(50):
        db.store["battles"][f"expired-{i}"] = {
            "status": "waiting",
            "serverScored": True,
            "player1": {"uid": f"other-{i}", "name": "X", "score": 0,
                        "answered": False},
            "player2": None,
            "questions": [],
            "currentQuestionIndex": 0,
            "createdAtEpoch": now - 3600 + i,
        }
    db.store["battles"]["fresh-room"] = {
        "status": "waiting",
        "serverScored": True,
        "player1": {"uid": "someone", "name": "Y", "score": 0,
                    "answered": False},
        "player2": None,
        "questions": [],
        "currentQuestionIndex": 0,
        "createdAtEpoch": now,
    }
    resp = client.post(
        "/api/v1/users/battle/matchmake", json={}, headers=U1
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "playing"
    assert body["battleId"] == "fresh-room"
    assert body["player2"]["uid"] == "user1"
    assert db.store["battles"]["expired-0"]["status"] == "cancelled"
