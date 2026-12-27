"""P0 security tests: auth on every route, uid from token, rate limit,
fail-closed Firebase config. All external services are mocked in
conftest.py; no real Firebase/Nemotron/Groq call is made."""

from unittest import mock

import pytest

from conftest import USER1_TOKEN, USER2_TOKEN, auth_header

USER1 = auth_header(USER1_TOKEN)
USER2 = auth_header(USER2_TOKEN)


# ---------- Public routes ----------

def test_health_is_public(client):
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_root_is_public(client):
    resp = client.get("/")
    assert resp.status_code == 200


# ---------- 401: missing / invalid token ----------

@pytest.mark.parametrize(
    "method,path,kwargs",
    [
        ("GET", "/api/v1/users/leaderboard", {}),
        ("GET", "/api/v1/questions/topics?subject=Physics", {}),
        ("GET", "/api/v1/progress/overall/user1", {}),
        ("GET", "/api/v1/ml/recommendations/user1", {}),
        ("POST", "/api/v1/users/update-coins", {"json": {"uid": "user1", "amount": 10}}),
        ("POST", "/api/v1/users/update-streak?uid=user1", {}),
        ("POST", "/api/v1/questions/chat", {"json": {"doubt": "why?"}}),
        ("POST", "/api/v1/mentor/ask", {"json": {"query": "hi", "uid": "user1"}}),
        ("POST", "/api/v1/rag/generate-flashcards",
         {"json": {"subject": "Physics", "topic": "Optics"}}),
    ],
)
def test_missing_token_is_401(client, method, path, kwargs):
    resp = client.request(method, path, **kwargs)
    assert resp.status_code == 401


def test_invalid_token_is_401_with_generic_message(client):
    resp = client.get(
        "/api/v1/users/leaderboard",
        headers={"Authorization": "Bearer not-a-real-token"},
    )
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Invalid or expired authentication token."
    # Internal verification exception text must not leak.
    assert "internal verification detail" not in resp.text


def test_malformed_authorization_header_is_401(client):
    for header in ["Token abc", "Bearer", "Bearer a b", ""]:
        resp = client.get(
            "/api/v1/users/leaderboard", headers={"Authorization": header}
        )
        assert resp.status_code == 401, header


def test_deleted_signup_route_is_gone(client):
    resp = client.post(
        "/api/v1/auth/signup",
        json={"email": "a@example.com", "password": "x", "full_name": "A"},
        headers=USER1,
    )
    assert resp.status_code == 404


# ---------- 403: someone else's uid ----------

def test_other_users_uid_in_body_is_403(client, db):
    resp = client.post(
        "/api/v1/users/update-coins",
        json={"uid": "user2", "amount": 1000},
        headers=USER1,
    )
    assert resp.status_code == 403
    assert db.store["users"]["user2"]["jeeCoins"] == 50  # unchanged


def test_other_users_uid_in_path_is_403(client):
    resp = client.get("/api/v1/progress/overall/user2", headers=USER1)
    assert resp.status_code == 403
    resp = client.get("/api/v1/ml/performance-analysis/user2", headers=USER1)
    assert resp.status_code == 403


def test_other_users_uid_in_query_is_403(client):
    resp = client.post("/api/v1/users/update-streak?uid=user2", headers=USER1)
    assert resp.status_code == 403


def test_other_users_memory_is_403(client):
    resp = client.post(
        "/api/v1/users/save-memory",
        json={"uid": "user2", "topic": "Optics", "context": "weak"},
        headers=USER1,
    )
    assert resp.status_code == 403


# ---------- Own data works, uid from token ----------

def test_own_coins_update_succeeds(client, db):
    resp = client.post(
        "/api/v1/users/update-coins",
        json={"uid": "user1", "amount": 50, "reason": "battle", "battleId": "battle-win"},
        headers=USER1,
    )
    assert resp.status_code == 200
    assert resp.json()["newBalance"] == 150
    assert db.store["users"]["user1"]["jeeCoins"] == 150
    assert db.store["users"]["user2"]["jeeCoins"] == 50


def test_coins_update_without_body_uid_uses_token_uid(client, db):
    resp = client.post(
        "/api/v1/users/update-coins",
        json={"amount": 10, "battleId": "battle-win"},
        headers=USER2,
    )
    assert resp.status_code == 200
    assert resp.json()["newBalance"] == 60
    assert db.store["users"]["user2"]["jeeCoins"] == 60


def test_own_progress_and_leaderboard_and_topics(client):
    assert client.get(
        "/api/v1/progress/overall/user1", headers=USER1
    ).status_code == 200
    resp = client.get("/api/v1/users/leaderboard", headers=USER1)
    assert resp.status_code == 200
    assert resp.json()["leaderboard"][0]["coins"] == 100
    resp = client.get(
        "/api/v1/questions/topics?subject=Physics", headers=USER1
    )
    assert resp.status_code == 200
    assert resp.json()["topics"]


def test_own_memory_save_succeeds_without_llm(client, db):
    # No existing ai_memory -> handler does not call the AI provider.
    resp = client.post(
        "/api/v1/users/save-memory",
        json={"topic": "Optics", "context": "lens formula"},
        headers=USER1,
    )
    assert resp.status_code == 200
    assert "Optics" in db.store["users"]["user1"]["ai_memory"]


def test_mentor_uses_token_uid_and_mocked_llm(client):
    from app.api.v1.endpoints import mentor

    with mock.patch.object(
        mentor, "generate_text", return_value="Dekho bhai, simple hai."
    ):
        resp = client.post(
            "/api/v1/mentor/ask",
            json={"query": "rotation samjhao"},  # no uid in body
            headers=USER1,
        )
    assert resp.status_code == 200
    assert "simple" in resp.json()["response"]


# ---------- Rate limit ----------

def test_llm_rate_limit_429_per_user(client, monkeypatch):
    from app.api.v1.endpoints import questions

    monkeypatch.setenv("LLM_RATE_LIMIT_MAX_REQUESTS", "3")
    monkeypatch.setenv("LLM_RATE_LIMIT_WINDOW_SECONDS", "600")
    fake_llm = mock.MagicMock(
        return_value={
            "provider": "groq",
            "data": {"choices": [{"message": {"content": "mocked reply"}}]},
        }
    )
    with mock.patch.object(questions, "_llm_call", fake_llm):
        for _ in range(3):
            resp = client.post(
                "/api/v1/questions/chat",
                json={"doubt": "why?"},
                headers=USER1,
            )
            assert resp.status_code == 200
        resp = client.post(
            "/api/v1/questions/chat", json={"doubt": "why?"}, headers=USER1
        )
        assert resp.status_code == 429
        assert "Rate limit" in resp.json()["detail"]
        # A different user has a separate bucket.
        resp = client.post(
            "/api/v1/questions/chat", json={"doubt": "why?"}, headers=USER2
        )
        assert resp.status_code == 200


# ---------- Route inventory: only / and health are public ----------

def _dependency_calls(dependant):
    calls = []
    for dep in dependant.dependencies:
        calls.append(dep.call)
        calls.extend(_dependency_calls(dep))
    return calls


def test_route_inventory_all_protected_except_root_and_health():
    import main
    from app.core.auth import get_current_user

    public, protected = [], []
    for route in main.app.routes:
        methods = getattr(route, "methods", None)
        if not methods:
            continue
        calls = _dependency_calls(route.dependant)
        if get_current_user in calls:
            protected.append(route.path)
        else:
            public.append(route.path)

    assert sorted(public) == ["/", "/api/v1/health", "/api/v1/ready", "/health", "/ready"]
    # 23 (P1) + session/sync, store/catalog, profile/avatar,
    # mock/start, mock/submit (P2); mock-claim kept as retired 410.
    # +5 battle, +3 assessment (P3); +4 notifications (L20),
    # +1 metrics (L19).
    assert len(protected) == 54, protected  # +quiz-submit, +bank-quiz, +notifications/read-all (sweep), +offline-result (milan), +5 admin panel routes, +auth/logout, +admin undo, +mock/mistake-reason
    assert "/api/v1/auth/signup" not in protected + public


def test_llm_routes_have_rate_limit_dependency():
    import main
    from app.core.rate_limit import (
        enforce_heavy_llm_rate_limit,
        enforce_light_llm_rate_limit,
        enforce_llm_rate_limit,
    )

    # P2 weighted limits: heavy routes (quiz generation, vision,
    # multi-call RAG) carry the heavy dependency, the rest standard.
    expected_heavy = {
        "/api/v1/questions/generate-quiz",
        "/api/v1/solutions/solve-image",
        "/api/v1/examiner/check-attempt",
        "/api/v1/rag/generate-mock-test",
        "/api/v1/rag/photo-solve",
    }
    expected_standard = {
        "/api/v1/questions/chat",
        "/api/v1/mentor/ask",
        "/api/v1/rag/generate-flashcards",
        "/api/v1/users/save-memory",
    }
    found_heavy, found_standard, found_light = set(), set(), set()
    for route in main.app.routes:
        if not getattr(route, "methods", None):
            continue
        calls = _dependency_calls(route.dependant)
        if enforce_heavy_llm_rate_limit in calls:
            found_heavy.add(route.path)
        if enforce_llm_rate_limit in calls:
            found_standard.add(route.path)
        if enforce_light_llm_rate_limit in calls:
            found_light.add(route.path)
    assert found_heavy == expected_heavy
    assert found_standard == expected_standard
    # Runtime F-2: explanations have their own generous bucket.
    assert found_light == {"/api/v1/questions/generate-explanation"}


# ---------- Fail-closed Firebase config ----------

def test_firebase_config_missing_credentials_fails_closed(monkeypatch):
    from app.core.firebase_init import FirebaseConfigError, init_firebase

    monkeypatch.delenv("FIREBASE_SERVICE_ACCOUNT_JSON", raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    with pytest.raises(FirebaseConfigError):
        init_firebase()


def test_firebase_config_invalid_json_fails_without_leaking(monkeypatch):
    from app.core.firebase_init import FirebaseConfigError, init_firebase

    monkeypatch.setenv(
        "FIREBASE_SERVICE_ACCOUNT_JSON", "not-json-SECRET-MARKER"
    )
    with pytest.raises(FirebaseConfigError) as excinfo:
        init_firebase()
    assert "SECRET-MARKER" not in str(excinfo.value)


def test_firebase_config_repo_internal_credential_path_rejected(
    monkeypatch,
):
    from pathlib import Path

    from app.core.firebase_init import FirebaseConfigError, init_firebase

    monkeypatch.delenv("FIREBASE_SERVICE_ACCOUNT_JSON", raising=False)
    inside = Path(__file__).resolve().parents[1] / "serviceAccountKey.json"
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(inside))
    with pytest.raises(FirebaseConfigError):
        init_firebase()


def test_firebase_config_valid_shape_json_initialises(monkeypatch):
    # FIREBASE_SERVICE_ACCOUNT_JSON is the fake-shaped JSON from conftest;
    # Certificate/initialize_app are mocked there.
    from app.core.firebase_init import init_firebase

    assert init_firebase() is not None
