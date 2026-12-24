"""P3 final integration tests: battle rules, readiness, error tracking.

Sab mock hai — asal Firebase/Redis/Sentry call ek bhi nahi.
Rules ka asal compile/deploy owner ka hai (firebase-tools/console);
yahan sirf text invariants bandhe hain taaki koi future edit battle
client-write chup-chaap wapas na khol de.
"""

import re
from pathlib import Path
from unittest import mock

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_ROOT = BACKEND_ROOT.parent / "frontend"

# Cross-repo contract checks: they only run in the combined
# workspace where the frontend checkout sits beside the backend.
# In the standalone backend repo (CI) there is no sibling frontend,
# so skip instead of failing on missing files.
requires_frontend = pytest.mark.skipif(
    not FRONTEND_ROOT.is_dir(),
    reason="sibling frontend checkout not present (standalone backend repo)",
)


def _rules():
    return (BACKEND_ROOT / "firestore.rules").read_text()


def _block(rules, header):
    start = rules.index(header)
    # Block ka ant: agla match ya default-deny, jo pehle aaye.
    rest = rules[start + len(header):]
    ends = [i for i in (rest.find("\n    match /"),
                        rest.find("\n    // Default deny")) if i != -1]
    return rest[:min(ends)] if ends else rest


def test_battle_rules_server_write_only():
    rules = _rules()
    block = _block(rules, "match /battles/{battleId} {")
    # Participant sirf get; list/create/update/delete sab band.
    assert "allow get: if isParticipant(resource.data);" in block
    assert "allow list, create, update, delete: if false;" in block
    # Purane client-write helpers/allow bilkul gayab.
    assert "validPlayer" not in rules
    for verb in ("allow create", "allow update", "allow delete",
                 "allow list: if signedIn"):
        assert verb not in block, verb


def test_battle_private_explicit_deny():
    rules = _rules()
    block = _block(rules, "match /battlePrivate/{battleId} {")
    assert "allow read, write: if false;" in block


def test_ready_shallow_by_default(client, monkeypatch):
    monkeypatch.delenv("HEALTH_DEEP_CHECK", raising=False)
    resp = client.get("/api/v1/ready")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ready", "checks": {"config": "ok"}}


def test_ready_deep_check_ok_no_secret_leak(client, monkeypatch):
    monkeypatch.setenv("HEALTH_DEEP_CHECK", "true")
    monkeypatch.delenv("REDIS_URL", raising=False)
    # conftest ka fake Firestore hi client() se aata hai.
    resp = client.get("/api/v1/ready")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ready"
    assert body["checks"]["firestore"] == "ok"
    assert body["checks"]["aiKeyConfigured"] == "ok"
    # Key ki value kahin nahi.
    assert "test-placeholder" not in resp.text


def test_ready_deep_check_failure_503_names_only(client, monkeypatch):
    monkeypatch.setenv("HEALTH_DEEP_CHECK", "true")
    monkeypatch.delenv("REDIS_URL", raising=False)
    import firebase_admin.firestore as fs

    def boom():
        raise RuntimeError("internal detail that must not leak")

    with mock.patch.object(fs, "client", boom):
        resp = client.get("/api/v1/ready")
    assert resp.status_code == 503
    assert resp.json()["checks"]["firestore"] == "error"
    assert "must not leak" not in resp.text


def test_error_tracking_off_without_dsn(monkeypatch):
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    from app.core import error_tracking

    assert error_tracking.init_error_tracking() is False
    assert error_tracking.error_tracking_enabled() is False


def test_error_tracking_scrub_removes_tokens_and_user():
    from app.core.error_tracking import _scrub

    event = {
        "request": {
            "headers": {"Authorization": "Bearer x", "Cookie": "y",
                        "X-Request-ID": "abc"},
            "query_string": "uid=secret",
            "data": {"password": "secret"},
            "cookies": {"a": "b"},
        },
        "user": {"id": "uid-1"},
    }
    out = _scrub(event)
    assert out["request"]["headers"] == {"X-Request-ID": "abc"}
    assert "query_string" not in out["request"]
    assert "data" not in out["request"]
    assert "cookies" not in out["request"]
    assert "user" not in out


def test_env_validation_rejects_bad_deep_check_and_dsn(monkeypatch):
    from app.core.env_validation import EnvConfigError, validate_environment

    monkeypatch.setenv("HEALTH_DEEP_CHECK", "maybe")
    try:
        validate_environment()
        raise AssertionError("should have raised")
    except EnvConfigError as exc:
        assert "HEALTH_DEEP_CHECK" in str(exc)
        assert "maybe" not in str(exc)  # value kabhi nahi
    monkeypatch.delenv("HEALTH_DEEP_CHECK")
    monkeypatch.setenv("SENTRY_DSN", "not a url")
    try:
        validate_environment()
        raise AssertionError("should have raised")
    except EnvConfigError as exc:
        assert "SENTRY_DSN" in str(exc)


@requires_frontend
def test_frontend_null_auth_guards_present():
    # Har page/component jo auth/db chhoota hai, wahan guard hai.
    guarded = {
        "pages/battle.js": "isFirebaseInitialized",
        "pages/dashboard.js": "isFirebaseInitialized",
        "pages/leaderboard.js": "isFirebaseInitialized",
        "pages/login.js": "isFirebaseInitialized",
        # offline-quiz bhi seedha auth/db nahi chhoota (local bank +
        # apiPost offline-result), guard apiAuth mein hai.
        "pages/offline-quiz.js": "apiPost",
        "pages/profile.js": "isFirebaseInitialized",
        "pages/progress.js": "isFirebaseInitialized",
        "pages/results.js": "isFirebaseInitialized",
        "pages/revision.js": "isFirebaseInitialized",
        "pages/quiz.js": "auth?.currentUser",
        # VoiceMentor seedha auth nahi chhoota: har call apiPost se
        # jaati hai, aur null-auth guard lib/apiAuth.js mein hai
        # (neeche alag se pin kiya gaya hai).
        "components/VoiceMentor.js": "apiPost",
        "pages/_app.js": "firebaseConfigError",
    }
    api_auth = (FRONTEND_ROOT / "lib/apiAuth.js").read_text()
    assert "!isFirebaseInitialized || !auth" in api_auth
    assert "AUTH_REQUIRED" in api_auth
    for rel, needle in guarded.items():
        text = (FRONTEND_ROOT / rel).read_text()
        assert needle in text, rel
        # Bina guard wala seedha auth.currentUser kahin nahi bacha.
        assert not re.search(r"(?<!\?)\bauth\.currentUser", text), rel


@requires_frontend
def test_frontend_no_font_awesome():
    for base in ("pages", "components", "styles", "lib"):
        for path in (FRONTEND_ROOT / base).rglob("*.js"):
            text = path.read_text()
            assert "fas fa-" not in text, path
            assert "font-awesome" not in text, path
    for path in (FRONTEND_ROOT / "styles").rglob("*.css"):
        assert "font-awesome" not in path.read_text(), path


@requires_frontend
def test_practice_offline_no_reward_path():
    for rel in ("pages/practice.js", "pages/offline-quiz.js",
                "components/QuestionList.js"):
        text = (FRONTEND_ROOT / rel).read_text()
        for needle in ("coin", "jeeCoins", "update-coins", "battleWins"):
            assert needle.lower() not in text.lower(), (rel, needle)
