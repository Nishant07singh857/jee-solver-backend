"""Dedupe migration planners + roz-100 import/review raasta."""

import sys
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "scripts")
)

import firebase_admin.auth as fb_auth  # noqa: E402
import pytest  # noqa: E402

import dedupe_migration as dm  # noqa: E402
from conftest import USER1_TOKEN, auth_header  # noqa: E402

ADMIN = auth_header("admin-claim-token")


@pytest.fixture()
def admin_claim(monkeypatch):
    real_verify = fb_auth.verify_id_token

    def fake_verify(token, check_revoked=False):
        if token == "admin-claim-token":
            return {"uid": "boss", "email": "boss@example.com",
                    "admin": True}
        return real_verify(token, check_revoked=check_revoked)

    monkeypatch.setattr(fb_auth, "verify_id_token", fake_verify)
    monkeypatch.delenv("ADMIN_ALLOWED_UIDS", raising=False)
    monkeypatch.delenv("METRICS_ALLOWED_UIDS", raising=False)
USER1 = auth_header(USER1_TOKEN)


def test_user_name_twin_planned_once():
    plan = dm.plan_user_cleanup({"name": "  Asha  "})
    assert plan["displayName"] == "Asha"
    assert plan["_delete"] == ["name"]
    assert dm.plan_user_cleanup({"displayName": "Asha"}) == {}


def test_question_correct_answer_twin_removed():
    plan = dm.plan_question_cleanup({
        "subject": "Physics", "question": "Q?",
        "options": ["a", "b"], "answer_index": 1,
        "correctAnswer": "b",
    })
    assert plan["_delete"] == ["correctAnswer"]
    plan = dm.plan_question_cleanup({
        "options": ["a", "b"], "correctAnswer": "b",
    })
    assert plan["answer_index"] == 1
    # Jawab match na ho toh key invent nahi hoti; row quarantine
    # (pending_review) mein jaati hai taaki review queue mein
    # dikhe, aur correctAnswer twin haath nahi lagta.
    plan = dm.plan_question_cleanup({
        "options": ["a", "b"], "correctAnswer": "z",
    })
    assert plan == {"reviewStatus": "pending_review"}


def test_expires_twin_only_with_cleanup_sach():
    assert dm.plan_twin_cleanup(
        {"expiresAt": 1, "cleanupExpiresAt": None}
    ) == {"_delete": ["expiresAt"]}
    assert dm.plan_twin_cleanup({"expiresAt": 1}) == {}


def test_bookmark_legacy_shapes_canonical():
    plan = dm.plan_bookmark_cleanup({
        "q1": True, "q2": False,
        "q3": {"bookmarkedAt": 123},
        "q4": {"bookmarkedAtEpoch": 5},
    })
    assert plan["q1"] == {"bookmarkedAtEpoch": 0}
    assert plan["q3"] == {"bookmarkedAtEpoch": 123}
    assert "q4" not in plan
    assert plan["_delete"] == ["q2"]


def test_question_keeper_never_downgrades_approved():
    rows = [
        ("a", {"reviewStatus": "pending_review",
               "generatedAtEpoch": 1}),
        ("b", {"reviewStatus": "approved",
               "generatedAtEpoch": 9}),
    ]
    assert dm.pick_question_keeper(rows) == "b"


def _import_payload(n=3):
    return {"questions": [{
        "subject": "Physics", "topic": "Optics",
        "question": f"Roz sawal {i}?",
        "options": ["a", "b", "c", "d"],
        "answer_index": 1,
        "hint": "h", "explanation": "Step 1: diya gaya data rakho. Step 2: formula se hisaab karo. Final answer: b. Common mistake: unit bhoolna.",
    } for i in range(n)]}


def test_admin_import_100_cap_quarantine_and_dedupe(client, db, admin_claim):
    resp = client.post(
        "/api/v1/admin/questions/import",
        json=_import_payload(3), headers=ADMIN,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["imported"] == 3
    assert body["reviewStatus"] == "pending_review"
    rows = list(db.store["questions"].values())
    assert all(r["reviewStatus"] == "pending_review" for r in rows)
    assert all("correctAnswer" not in r for r in rows)
    # Dobara wahi import: sab dohra, kuch naya nahi.
    resp = client.post(
        "/api/v1/admin/questions/import",
        json=_import_payload(3), headers=ADMIN,
    )
    assert resp.json()["imported"] == 0
    assert resp.json()["duplicates"] == 3
    # 100 se zyada ek call mein nahi.
    resp = client.post(
        "/api/v1/admin/questions/import",
        json=_import_payload(101), headers=ADMIN,
    )
    assert resp.status_code == 422
    # Student import nahi kar sakta.
    resp = client.post(
        "/api/v1/admin/questions/import",
        json=_import_payload(1), headers=USER1,
    )
    assert resp.status_code == 403


def test_admin_import_invalid_rows_reported_not_stored(client, db, admin_claim):
    payload = _import_payload(1)
    payload["questions"].append({
        "subject": "Physics", "topic": "Not A Unit",
        "question": "Galat?", "options": ["a", "b", "c", "d"],
        "answer_index": 0,
    })
    payload["questions"].append({
        "subject": "Physics", "topic": "Optics",
        "question": "Dohra option?",
        "options": ["a", "a", "c", "d"], "answer_index": 0,
    })
    resp = client.post(
        "/api/v1/admin/questions/import",
        json=payload, headers=ADMIN,
    )
    body = resp.json()
    assert body["imported"] == 1
    assert len(body["invalid"]) == 2
    assert all("Galat" not in str(r) for r in body["invalid"])


def test_approved_import_served_by_database_quiz(client, db, admin_claim):
    client.post(
        "/api/v1/admin/questions/import",
        json=_import_payload(2), headers=ADMIN,
    )
    # Pending sawal serve nahi hote: quiz sirf bank se aata hai.
    body = client.post(
        "/api/v1/questions/generate-quiz",
        json={"subject": "Physics", "mode": "topic",
              "topic": "Optics"},
        headers=USER1,
    ).json()
    assert all("Roz sawal" not in q["question"]
               for q in body["questions"])
    for qid in list(db.store["questions"]):
        resp = client.post(
            f"/api/v1/admin/questions/{qid}/approve",
            json={}, headers=ADMIN,
        )
        assert resp.status_code == 200, resp.text
    body = client.post(
        "/api/v1/questions/generate-quiz",
        json={"subject": "Physics", "mode": "topic",
              "topic": "Optics"},
        headers=USER1,
    ).json()
    served = [q["question"] for q in body["questions"]]
    assert any("Roz sawal" in q for q in served)
