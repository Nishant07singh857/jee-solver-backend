"""P2 tests: legacy coin migration, weighted/Redis rate limiting,
google-genai seam, and an auth smoke test over every route.

Redis is faked in-process (no server, no network); the migration
script is driven against the fake Firestore, never real data.
"""

import sys
from pathlib import Path
from unittest import mock

import pytest

from conftest import USER1_TOKEN, USER2_TOKEN, auth_header

USER1 = auth_header(USER1_TOKEN)
USER2 = auth_header(USER2_TOKEN)
BACKEND_ROOT = Path(__file__).resolve().parents[1]


# ---------- Legacy stats.jeeCoins migration: pure planner ----------

def test_migration_planner_merges_once_and_preserves_stats():
    from app.services.coin_migration import plan_legacy_coin_migration

    data = {"jeeCoins": 100,
            "stats": {"jeeCoins": 250, "totalQuizzes": 7}}
    plan = plan_legacy_coin_migration(data)
    assert plan["jeeCoins"] == 350
    assert plan["legacyCoinsMigrated"] is True
    assert plan["legacyCoinsMergedAmount"] == 250
    assert plan["stats"] == {"jeeCoins": 0, "totalQuizzes": 7}
    # Applying the plan makes the next plan a no-op.
    merged = {**data, **plan}
    assert plan_legacy_coin_migration(merged) is None


def test_migration_planner_edge_cases():
    from app.services.coin_migration import plan_legacy_coin_migration

    assert plan_legacy_coin_migration(None) is None
    assert plan_legacy_coin_migration({}) is None
    assert plan_legacy_coin_migration(
        {"jeeCoins": 5, "legacyCoinsMigrated": True,
         "stats": {"jeeCoins": 999}}) is None
    # Junk legacy values merge as 0 but still set the flag once.
    plan = plan_legacy_coin_migration(
        {"jeeCoins": 5, "stats": {"jeeCoins": "lots"}})
    assert plan["jeeCoins"] == 5 and plan["legacyCoinsMergedAmount"] == 0
    # No stats at all: flag set, balance untouched.
    plan = plan_legacy_coin_migration({"jeeCoins": 42})
    assert plan["jeeCoins"] == 42 and "stats" not in plan
    # Balance cap respected.
    plan = plan_legacy_coin_migration(
        {"jeeCoins": 9_999_999, "stats": {"jeeCoins": 9_999_999}})
    assert plan["jeeCoins"] == 10_000_000


# ---------- Migration via API: session/sync + coin paths ----------

def test_session_sync_migrates_legacy_coins_once(client, db):
    db.store["users"]["user1"].update(
        {"jeeCoins": 100, "stats": {"jeeCoins": 250, "totalQuizzes": 3},
         "unlocked_items": ["avatar_ninja"], "selectedAvatar": "avatar_ninja"})
    resp = client.post("/api/v1/users/session/sync", json={}, headers=USER1)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["jeeCoins"] == 350
    assert body["legacyCoinsMerged"] == 250
    assert body["unlocked_items"] == ["avatar_ninja"]
    assert body["selectedAvatar"] == "avatar_ninja"
    stored = db.store["users"]["user1"]
    assert stored["jeeCoins"] == 350
    assert stored["stats"] == {"jeeCoins": 0, "totalQuizzes": 3}
    assert stored["legacyCoinsMigrated"] is True
    # Second sync: no double merge.
    body = client.post("/api/v1/users/session/sync", json={},
                       headers=USER1).json()
    assert body["jeeCoins"] == 350 and body["legacyCoinsMerged"] == 0
    assert db.store["users"]["user1"]["jeeCoins"] == 350


def test_session_sync_new_user_and_auth(client, db):
    del db.store["users"]["user2"]
    body = client.post("/api/v1/users/session/sync", json={},
                       headers=USER2).json()
    assert body["exists"] is False and body["jeeCoins"] == 0
    assert "user2" not in db.store["users"]  # no partial doc created
    assert client.post("/api/v1/users/session/sync", json={}).status_code == 401
    assert client.post(
        "/api/v1/users/session/sync", json={"uid": "user2"}, headers=USER1
    ).status_code == 403


def test_migration_on_store_purchase_uses_merged_balance(client, db):
    # Top-level 100 alone cannot afford the 500 avatar; merged 600 can.
    db.store["users"]["user1"].update(
        {"jeeCoins": 100, "stats": {"jeeCoins": 500}})
    resp = client.post(
        "/api/v1/users/store/purchase",
        json={"item_id": "avatar_ninja"}, headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["newBalance"] == 100
    stored = db.store["users"]["user1"]
    assert stored["jeeCoins"] == 100
    assert stored["legacyCoinsMigrated"] is True
    assert stored["stats"]["jeeCoins"] == 0


def test_migration_on_battle_coins_and_streak(client, db):
    db.store["users"]["user1"].update(
        {"jeeCoins": 0, "stats": {"jeeCoins": 40}})
    resp = client.post(
        "/api/v1/users/update-coins",
        json={"amount": 50, "reason": "battle_win", "battleId": "battle-win"},
        headers=USER1,
    )
    assert resp.json()["newBalance"] == 90  # 0 + 40 legacy + 50 win

    db.store["users"]["user2"].update(
        {"jeeCoins": 5, "stats": {"jeeCoins": 45},
         "lastActiveDate": "2000-01-01", "streak": 0})
    resp = client.post("/api/v1/users/update-streak", headers=USER2)
    assert resp.json()["newBalance"] == 60  # 5 + 45 legacy + 10 daily
    assert db.store["users"]["user2"]["legacyCoinsMigrated"] is True


def test_migration_script_dry_run_and_apply(db):
    sys.path.insert(0, str(BACKEND_ROOT / "scripts"))
    import migrate_legacy_coins

    db.store["users"]["user1"].update(
        {"jeeCoins": 10, "stats": {"jeeCoins": 90}})
    db.store["users"]["user2"].update(
        {"jeeCoins": 20, "legacyCoinsMigrated": True,
         "stats": {"jeeCoins": 0}})
    # Dry-run: reports, writes nothing.
    summary = migrate_legacy_coins.process_users(db, apply=False)
    assert summary == {"scanned": 2, "would_migrate": 1, "coins_merged": 90}
    assert db.store["users"]["user1"]["jeeCoins"] == 10
    # Apply: merges once; re-running is a no-op.
    summary = migrate_legacy_coins.process_users(db, apply=True)
    assert summary["would_migrate"] == 1
    assert db.store["users"]["user1"]["jeeCoins"] == 100
    summary = migrate_legacy_coins.process_users(db, apply=True)
    assert summary["would_migrate"] == 0
    assert db.store["users"]["user1"]["jeeCoins"] == 100


# ---------- Weighted rate limiting (in-memory) ----------

def test_heavy_routes_cost_more_budget(client, monkeypatch):
    from app.api.v1.endpoints import questions

    # Budget 8 units, heavy weight 4: two heavy calls fit, third 429s;
    # standard calls (weight 1) still fit until the budget is spent.
    monkeypatch.setenv("LLM_RATE_LIMIT_MAX_REQUESTS", "8")
    monkeypatch.setenv("LLM_RATE_LIMIT_HEAVY_WEIGHT", "4")
    monkeypatch.delenv("REDIS_URL", raising=False)
    fake_llm = mock.MagicMock(return_value={
        "provider": "groq",
        "data": {"choices": [{"message": {"content": "ok"}}]},
    })
    with mock.patch.object(questions, "_llm_call", fake_llm):
        for _ in range(2):
            resp = client.post(
                "/api/v1/questions/generate-quiz",
                json={"subject": "Physics", "mode": "quick"},
                headers=USER1,
            )
            # Quiz generation itself may 502 on the thin fake reply;
            # what matters is it was not rate-limited.
            assert resp.status_code != 429
        resp = client.post(
            "/api/v1/questions/generate-quiz",
            json={"subject": "Physics", "mode": "quick"}, headers=USER1,
        )
        assert resp.status_code == 429
        assert resp.headers.get("retry-after")
        # Budget fully spent by heavy calls: even chat is limited now.
        resp = client.post("/api/v1/questions/chat",
                           json={"doubt": "why?"}, headers=USER1)
        assert resp.status_code == 429
        # Other user unaffected.
        resp = client.post("/api/v1/questions/chat",
                           json={"doubt": "why?"}, headers=USER2)
        assert resp.status_code == 200


def test_check_rate_limit_weights_unit():
    from fastapi import HTTPException

    from app.core.rate_limit import check_rate_limit, reset_rate_limits

    reset_rate_limits()
    with mock.patch.dict("os.environ",
                         {"LLM_RATE_LIMIT_MAX_REQUESTS": "5",
                          "LLM_RATE_LIMIT_WINDOW_SECONDS": "600"},
                         clear=False):
        import os
        os.environ.pop("REDIS_URL", None)
        check_rate_limit("u", weight=4)
        check_rate_limit("u", weight=1)
        with pytest.raises(HTTPException) as exc:
            check_rate_limit("u", weight=1)
        assert exc.value.status_code == 429
    reset_rate_limits()


# ---------- Redis-backed limiting (fake client, no server) ----------

class _FakeRedisPipeline:
    def __init__(self, client):
        self._client = client
        self._ops = []

    def incrby(self, key, amount):
        self._ops.append(("incrby", key, amount))
        return self

    def expire(self, key, seconds):
        self._ops.append(("expire", key, seconds))
        return self

    def ttl(self, key):
        self._ops.append(("ttl", key, None))
        return self

    def execute(self):
        results = []
        for op, key, amount in self._ops:
            if op == "incrby":
                self._client.counters[key] = (
                    self._client.counters.get(key, 0) + amount)
                results.append(self._client.counters[key])
            elif op == "expire":
                self._client.expiries[key] = amount
                results.append(True)
            else:
                results.append(self._client.expiries.get(key, -1))
        return results


class _FakeRedis:
    def __init__(self):
        self.counters = {}
        self.expiries = {}

    def pipeline(self):
        return _FakeRedisPipeline(self)

    def incrby(self, key, amount):
        self.counters[key] = self.counters.get(key, 0) + amount
        return self.counters[key]


def test_redis_rate_limit_shared_counter(monkeypatch):
    from fastapi import HTTPException

    from app.core import rate_limit

    fake = _FakeRedis()
    monkeypatch.setenv("REDIS_URL", "redis://fake:6379/0")
    monkeypatch.setenv("LLM_RATE_LIMIT_MAX_REQUESTS", "5")
    monkeypatch.setattr(rate_limit, "_get_redis_client", lambda url: fake)
    rate_limit.reset_rate_limits()
    # Re-apply the fake after reset cleared the cached client getter
    # state (the monkeypatched function itself is untouched).
    rate_limit.check_rate_limit("user1", weight=4)
    rate_limit.check_rate_limit("user1", weight=1)
    with pytest.raises(HTTPException) as exc:
        rate_limit.check_rate_limit("user1", weight=1)
    assert exc.value.status_code == 429
    # Blocked request was rolled back; counter stays at the budget.
    assert list(fake.counters.values()) == [5]
    # Keys are per-user; user2 has a fresh budget in the shared store.
    rate_limit.check_rate_limit("user2", weight=5)
    assert len(fake.counters) == 2
    rate_limit.reset_rate_limits()


def test_redis_unavailable_falls_back_to_memory(monkeypatch):
    from app.core import rate_limit

    def broken(url):
        raise ConnectionError("redis down")

    monkeypatch.setenv("REDIS_URL", "redis://fake:6379/0")
    monkeypatch.setenv("LLM_RATE_LIMIT_MAX_REQUESTS", "2")
    monkeypatch.setattr(rate_limit, "_get_redis_client", broken)
    rate_limit.reset_rate_limits()
    # Still limited (per-instance), not unlimited and not a 500.
    rate_limit.check_rate_limit("user1")
    rate_limit.check_rate_limit("user1")
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        rate_limit.check_rate_limit("user1")
    rate_limit.reset_rate_limits()


def test_no_redis_url_never_imports_redis(monkeypatch):
    # Without REDIS_URL the limiter must work even if the redis
    # package were absent: simulate by making its import explode.
    from app.core import rate_limit

    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setitem(sys.modules, "redis", None)
    rate_limit.reset_rate_limits()
    rate_limit.check_rate_limit("user1")
    rate_limit.reset_rate_limits()


# ---------- Nemotron/Groq provider seam ----------

def test_ai_client_nemotron_first_with_model_and_timeout(monkeypatch):
    from app.core import ai_client

    monkeypatch.setenv("NVIDIA_API_KEY", "test-placeholder")
    captured = {}

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": "hello"}}]}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured.update(url=url, headers=headers, json=json,
                        timeout=timeout)
        return FakeResponse()

    with mock.patch.object(ai_client._SESSION, "post",
                           side_effect=fake_post):
        assert ai_client.generate_text("prompt") == "hello"
    assert "integrate.api.nvidia.com" in captured["url"]
    assert captured["json"]["model"] == (
        "nvidia/nemotron-3.5-super-vl-120b-a12b")
    assert captured["json"]["max_tokens"] == 4096
    # Primary gets a slice of the 25s budget so the Groq backup
    # still has time if Nemotron hangs.
    assert 0 < captured["timeout"] <= 25


def test_ai_client_missing_keys_raises(monkeypatch):
    from app.core import ai_client

    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(ai_client.AINotConfigured):
        ai_client.generate_text("prompt")


def test_no_provider_sdk_anywhere():
    # AI providers are plain HTTPS: no provider SDK in code or
    # requirements.
    for path in list((BACKEND_ROOT / "app").rglob("*.py")) + [
            BACKEND_ROOT / "main.py"]:
        text = path.read_text()
        assert "import google.generativeai" not in text, path
        assert "from google import genai" not in text, path
        assert ".GenerativeModel(" not in text, path
    req = (BACKEND_ROOT / "requirements.txt").read_text()
    assert "google-generativeai==" not in req
    assert "google-genai==" not in req


# ---------- Smoke: every route, auth enforced ----------

def test_every_route_smoke_auth(client):
    import main

    public = {"/", "/api/v1/health", "/api/v1/ready", "/health", "/ready"}
    seen = set()
    for route in main.app.routes:
        methods = getattr(route, "methods", None)
        if not methods:
            continue
        for method in sorted(methods - {"HEAD", "OPTIONS"}):
            path = route.path
            # Fill path params with the caller's own uid shape.
            url = path.replace("{user_id}", "user1")
            resp = client.request(method, url)
            seen.add(path)
            if path in public:
                assert resp.status_code == 200, (method, path)
            else:
                assert resp.status_code == 401, (method, path, resp.status_code)
    # All 43 paths exercised (3 public + 41 protected routes; +5
    # battle, +3 assessment, +1 ready in P3; +4 notifications L20
    # -- GET+PUT share one path -- +1 metrics L19).
    assert len(seen) == 58, seen  # +quiz-submit, +bank-quiz, +notifications/read-all, +offline-result, +5 admin panel routes, +auth/logout, +admin undo, +/health +/ready aliases, +mock/mistake-reason
