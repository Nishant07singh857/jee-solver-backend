"""Admin panel backend + server-side logout.

Gate: ``admin`` claim ``is True`` or uid in ADMIN_ALLOWED_UIDS /
METRICS_ALLOWED_UIDS (one shared gate, metrics included). No token
401, signed-in student 403, admin 200. Approve/reject must flip the
real ``reviewStatus`` in Firestore and stamp the audit fields.
Logout must call Firebase ``revoke_refresh_tokens`` for the token uid
(mocked -- no real Firebase anywhere in this suite).
"""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import firebase_admin.auth as fb_auth
import pytest

from conftest import USER1_TOKEN, USER2_TOKEN, auth_header

U1 = auth_header(USER1_TOKEN)
U2 = auth_header(USER2_TOKEN)
ADMIN = auth_header("admin-claim-token")
BACKEND_ROOT = Path(__file__).resolve().parents[1]

ADMIN_GET_ROUTES = (
    "/api/v1/admin/overview",
    "/api/v1/admin/questions/review",
    "/api/v1/admin/users",
)


@pytest.fixture(autouse=True)
def _clean_admin_env(monkeypatch):
    monkeypatch.delenv("ADMIN_ALLOWED_UIDS", raising=False)
    monkeypatch.delenv("METRICS_ALLOWED_UIDS", raising=False)


@pytest.fixture()
def admin_claim(monkeypatch):
    """A token whose verified claims carry admin=True (uid 'boss')."""
    real_verify = fb_auth.verify_id_token

    def fake_verify(token, check_revoked=False):
        if token == "admin-claim-token":
            return {"uid": "boss", "email": "boss@example.com",
                    "admin": True}
        if token == "fake-admin-token":
            # Truthy is not enough: the claim must be exactly True.
            return {"uid": "sneaky", "admin": "true"}
        return real_verify(token, check_revoked=check_revoked)

    monkeypatch.setattr(fb_auth, "verify_id_token", fake_verify)


def _seed_questions(db):
    db.store["questions"] = {
        "q_pending1": {
            "subject": "Physics", "topic": "Optics",
            "difficulty": "Medium",
            "question": "Pending question one?",
            "options": ["a", "b", "c", "d"], "answer_index": 1,
            "correctAnswer": "b", "hint": "think",
            "explanation": "Step 1: diya gaya data rakho. Step 2: formula se hisaab karo. Final answer: b. Common mistake: unit bhoolna.", "source": "ai_generated",
            "reviewStatus": "pending_review",
            "generatedAtEpoch": 1700000000,
        },
        "q_pending2": {
            "subject": "Maths", "topic": "Trigonometry",
            "question": "Pending question two?",
            "options": ["w", "x", "y", "z"], "answer_index": 0,
            "correctAnswer": "w", "explanation": "Step 1: diya gaya data rakho. Step 2: formula se hisaab karo. Final answer: b. Common mistake: unit bhoolna.",
            "source": "admin_import",
            "reviewStatus": "pending_review",
        },
        "q_approved": {
            "subject": "Chemistry", "topic": "Atoms",
            "question": "Already approved?",
            "options": ["1", "2", "3", "4"], "answer_index": 2,
            "correctAnswer": "3", "source": "ai_generated",
            "reviewStatus": "approved",
        },
    }


# ---------------- gate ----------------

def test_admin_routes_require_token(client):
    for route in ADMIN_GET_ROUTES:
        assert client.get(route).status_code == 401, route
    assert client.post(
        "/api/v1/admin/questions/q_x/approve").status_code == 401
    assert client.post(
        "/api/v1/admin/questions/q_x/reject").status_code == 401
    assert client.post("/api/v1/auth/logout").status_code == 401


def test_admin_routes_forbid_normal_user(client, db):
    _seed_questions(db)
    for route in ADMIN_GET_ROUTES:
        assert client.get(route, headers=U1).status_code == 403, route
    assert client.post(
        "/api/v1/admin/questions/q_pending1/approve",
        headers=U1).status_code == 403
    # The forbidden attempt changed nothing.
    assert db.store["questions"]["q_pending1"]["reviewStatus"] == \
        "pending_review"


def test_admin_claim_must_be_exactly_true(client, admin_claim):
    resp = client.get(
        "/api/v1/admin/overview",
        headers=auth_header("fake-admin-token"))
    assert resp.status_code == 403


def test_admin_claim_grants_access(client, admin_claim):
    for route in ADMIN_GET_ROUTES:
        assert client.get(route, headers=ADMIN).status_code == 200, route
    # Metrics shares the same gate.
    assert client.get("/api/v1/metrics", headers=ADMIN).status_code == 200
    assert client.get("/api/v1/metrics", headers=U1).status_code == 403


def test_env_allowlist_grants_access(client, monkeypatch):
    monkeypatch.setenv("ADMIN_ALLOWED_UIDS", "someone-else, user1")
    assert client.get(
        "/api/v1/admin/overview", headers=U1).status_code == 200
    assert client.get(
        "/api/v1/admin/overview", headers=U2).status_code == 403


def test_metrics_allowlist_is_the_same_gate(client, monkeypatch):
    # An operator configured only for metrics (pre-admin-panel) is an
    # admin under the shared gate, and vice versa.
    monkeypatch.setenv("METRICS_ALLOWED_UIDS", "user2")
    assert client.get(
        "/api/v1/admin/overview", headers=U2).status_code == 200
    assert client.get("/api/v1/metrics", headers=U2).status_code == 200


# ---------------- overview ----------------

def test_overview_counts_are_real(client, db, admin_claim):
    _seed_questions(db)
    db.store["quizResults"] = {"qr_1": {"userId": "user1"},
                               "qr_2": {"userId": "user2"}}
    db.store["mockAttempts"] = {"m1": {"uid": "user1"}}
    resp = client.get("/api/v1/admin/overview", headers=ADMIN)
    assert resp.status_code == 200
    body = resp.json()
    counts = body["counts"]
    assert counts["users"] == 2
    assert counts["questions"] == 3
    assert counts["questionsPendingReview"] == 2
    assert counts["quizResults"] == 2
    assert counts["battles"] == 3  # seeded finished battles
    assert counts["mockAttempts"] == 1
    assert counts["assessmentAttempts"] == 0
    assert counts["notifications"] == 0
    assert body["unavailable"] == []


# ---------------- review queue + approve/reject ----------------

def test_review_queue_lists_only_pending(client, db, admin_claim):
    _seed_questions(db)
    resp = client.get("/api/v1/admin/questions/review", headers=ADMIN)
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 2
    ids = {q["id"] for q in body["questions"]}
    assert ids == {"q_pending1", "q_pending2"}
    first = next(q for q in body["questions"] if q["id"] == "q_pending1")
    # Reviewer sees the key + provenance.
    assert first["correctAnswer"] == "b"
    assert first["answer_index"] == 1
    assert first["reviewStatus"] == "pending_review"
    # Limit is honoured and bounded.
    resp = client.get(
        "/api/v1/admin/questions/review?limit=1", headers=ADMIN)
    assert resp.json()["count"] == 1
    assert client.get(
        "/api/v1/admin/questions/review?limit=0",
        headers=ADMIN).status_code == 422
    assert client.get(
        "/api/v1/admin/questions/review?limit=101",
        headers=ADMIN).status_code == 422


def test_approve_flips_status_and_stamps_audit(client, db, admin_claim):
    _seed_questions(db)
    resp = client.post(
        "/api/v1/admin/questions/q_pending1/approve", headers=ADMIN)
    assert resp.status_code == 200
    body = resp.json()
    assert body["reviewStatus"] == "approved"
    assert body["previousReviewStatus"] == "pending_review"
    assert body["reviewedBy"] == "boss"
    stored = db.store["questions"]["q_pending1"]
    assert stored["reviewStatus"] == "approved"
    assert stored["reviewedBy"] == "boss"
    assert "reviewedAt" in stored
    assert isinstance(stored["reviewedAtEpoch"], int)
    # It leaves the review queue.
    queue = client.get(
        "/api/v1/admin/questions/review", headers=ADMIN).json()
    assert {q["id"] for q in queue["questions"]} == {"q_pending2"}


def test_reject_flips_status_and_stamps_audit(client, db, admin_claim):
    _seed_questions(db)
    resp = client.post(
        "/api/v1/admin/questions/q_pending2/reject", headers=ADMIN)
    assert resp.status_code == 200
    assert resp.json()["reviewStatus"] == "rejected"
    stored = db.store["questions"]["q_pending2"]
    assert stored["reviewStatus"] == "rejected"
    assert stored["reviewedBy"] == "boss"


def test_review_unknown_question_404_and_repeat_is_idempotent(
        client, db, admin_claim):
    _seed_questions(db)
    assert client.post(
        "/api/v1/admin/questions/q_nope/approve",
        headers=ADMIN).status_code == 404
    resp = client.post(
        "/api/v1/admin/questions/q_approved/approve", headers=ADMIN)
    assert resp.status_code == 200
    assert resp.json()["alreadyInStatus"] is True


# ---------------- users list ----------------

def test_admin_users_list_projection_and_pagination(
        client, db, admin_claim):
    db.store["users"]["user1"].update({
        "email": "user1@example.com",
        "createdAtEpoch": 1700000000,
        # Sensitive fields that must never leave through this route.
        "memory": "private mentor memory",
        "notificationPreferences": {"emailReminders": True},
        "unlocked_items": ["avatar_ninja"],
    })
    resp = client.get("/api/v1/admin/users", headers=ADMIN)
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 2
    assert body["hasMore"] is False
    by_uid = {u["uid"]: u for u in body["users"]}
    assert by_uid["user1"]["displayName"] == "User One"
    assert by_uid["user1"]["email"] == "user1@example.com"
    assert by_uid["user1"]["jeeCoins"] == 100
    assert by_uid["user1"]["createdAt"] == 1700000000
    assert by_uid["user2"]["email"] is None  # absent stays absent
    assert "private mentor memory" not in resp.text
    assert "notificationPreferences" not in resp.text
    assert "unlocked_items" not in resp.text
    # Pagination: page 1 of 1, then the rest.
    page1 = client.get(
        "/api/v1/admin/users?limit=1&offset=0", headers=ADMIN).json()
    assert page1["count"] == 1 and page1["hasMore"] is True
    page2 = client.get(
        "/api/v1/admin/users?limit=1&offset=1", headers=ADMIN).json()
    assert page2["count"] == 1 and page2["hasMore"] is False
    assert page1["users"][0]["uid"] != page2["users"][0]["uid"]
    assert client.get(
        "/api/v1/admin/users?limit=101",
        headers=ADMIN).status_code == 422


# ---------------- logout revocation ----------------

def test_logout_revokes_refresh_tokens(client):
    with mock.patch.object(
            fb_auth, "revoke_refresh_tokens") as revoke:
        resp = client.post("/api/v1/auth/logout", headers=U1)
    assert resp.status_code == 200
    assert resp.json() == {"success": True, "revoked": True}
    revoke.assert_called_once_with("user1")


def test_logout_failure_is_honest_503(client):
    with mock.patch.object(
            fb_auth, "revoke_refresh_tokens",
            side_effect=RuntimeError("internal detail")):
        resp = client.post("/api/v1/auth/logout", headers=U1)
    assert resp.status_code == 503
    assert "internal detail" not in resp.text


# ---------------- owner claim script ----------------

def _load_claim_script():
    path = BACKEND_ROOT / "scripts" / "set_admin_claim.py"
    spec = importlib.util.spec_from_file_location(
        "set_admin_claim", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_set_admin_claim_script_merges_and_removes():
    script = _load_claim_script()
    state = {"claims": {"plan": "pro"}}
    fake_auth = SimpleNamespace(
        get_user=lambda uid: SimpleNamespace(
            uid=uid, custom_claims=dict(state["claims"])),
        get_user_by_email=lambda email: SimpleNamespace(uid="uid-9"),
        set_custom_user_claims=lambda uid, claims: state.update(
            claims=dict(claims)),
    )
    # Email resolves to a uid; granting preserves existing claims.
    assert script.resolve_uid(fake_auth, None, "o@example.com") == "uid-9"
    script.set_admin_claim(fake_auth, "uid-9", grant=True)
    assert state["claims"] == {"plan": "pro", "admin": True}
    # Removing deletes only the admin key.
    script.set_admin_claim(fake_auth, "uid-9", grant=False)
    assert state["claims"] == {"plan": "pro"}
