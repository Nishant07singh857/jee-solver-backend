"""Audit-round regression tests.

AI only for JARVIS + photo scanning; database questions with
answer + solution; store coming-soon items removed; admin bulk
review + approval gate; dedupe/import planning; AI empty-200
fallback to the backup provider.
"""

import json
import sys
from pathlib import Path
from unittest import mock

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "scripts"))

import firebase_admin.auth as fb_auth
import pytest
from conftest import USER1_TOKEN, auth_header

USER1 = auth_header(USER1_TOKEN)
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


def test_closed_ai_routes_return_honest_410(client):
    cases = [
        ("/api/v1/questions/chat", {"doubt": "why?"}),
        ("/api/v1/questions/generate-explanation",
         {"question": "2+2?", "options": ["4"]}),
        ("/api/v1/rag/generate-flashcards",
         {"subject": "Physics", "topic": "Optics", "count": 5}),
        ("/api/v1/rag/generate-mock-test",
         {"subject": "Physics", "chapter": "Optics",
          "num_questions": 5}),
    ]
    for path, body in cases:
        resp = client.post(path, json=body, headers=USER1)
        assert resp.status_code == 410, (path, resp.text)
    resp = client.post(
        "/api/v1/examiner/check-attempt",
        files={"file": ("a.png", b"x", "image/png")}, headers=USER1)
    assert resp.status_code == 410
    # Coaching option band nahi hai: student ko wahi option milta
    # hai, bas sawal AI ki jagah database se aate hain -- 25-sawal
    # modal set, answer key ke bina, institute ka nakli dawa nahi.
    resp = client.post(
        "/api/v1/questions/generate-quiz",
        json={"subject": "Physics", "mode": "coaching",
              "topic": "coaching_X"}, headers=USER1)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["mode"] == "coaching"
    assert body["total"] == 25
    assert len(body["questions"]) == 25
    assert body["quizTitle"] == "Physics - Modal Paper Practice"
    assert all("correctAnswer" not in q and "answer_index" not in q
               for q in body["questions"])


def test_ai_calls_only_in_jarvis_and_photo_paths():
    allowed = {"mentor.py", "solutions.py", "rag_features.py",
               "ai_client.py"}
    offenders = []
    for path in (BACKEND_ROOT / "app").rglob("*.py"):
        if "generate_text(" in path.read_text() \
                and path.name not in allowed:
            offenders.append(str(path))
    assert offenders == []


def test_bank_every_question_has_answer_and_solution():
    data = json.loads(
        (BACKEND_ROOT / "app/data/mock_question_bank.json").read_text())
    rows = data["questions"]
    assert len(rows) == 665
    served = [r for r in rows if r["syllabus"] == "jee-main-2026"]
    assert len(served) == 662
    seen = set()
    for row in rows:
        assert row["correctAnswer"] in row["options"], row["id"]
        assert len({o.strip() for o in row["options"]}) == 4, \
            row["id"]
        assert row["explanation"].strip(), row["id"]
        assert "Answer:" not in row["explanation"][-12:], row["id"]
        key = (row["subject"], " ".join(row["question"].lower().split()))
        assert key not in seen, row["id"]
        seen.add(key)


def _seed_pending(db, doc_id="q_new", **overrides):
    row = {
        "subject": "Physics", "topic": "Optics",
        "question": "A lens question?", "options": ["a", "b", "c", "d"],
        "answer_index": 2, "explanation": "Step 1: diya gaya data rakho. Step 2: formula se hisaab karo. Final answer: b. Common mistake: unit bhoolna.",
        "source": "daily_import", "reviewStatus": "pending_review",
    }
    row.update(overrides)
    db.store.setdefault("questions", {})[doc_id] = row
    return row


def test_approve_gate_refuses_missing_solution(client, db, admin_claim):
    _seed_pending(db, explanation="")
    resp = client.post(
        "/api/v1/admin/questions/q_new/approve", headers=ADMIN)
    assert resp.status_code == 422
    assert db.store["questions"]["q_new"]["reviewStatus"] == \
        "pending_review"


def test_bulk_review_partial_failure_is_honest(client, db, admin_claim):
    _seed_pending(db, "q_ok")
    _seed_pending(db, "q_bad", topic="Not A Unit")
    resp = client.post(
        "/api/v1/admin/questions/bulk-review",
        json={"questionIds": ["q_ok", "q_bad", "q_missing"],
              "decision": "approved"}, headers=ADMIN)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["reviewed"] == 1 and body["failed"] == 2
    assert db.store["questions"]["q_ok"]["reviewStatus"] == "approved"
    assert db.store["questions"]["q_bad"]["reviewStatus"] == \
        "pending_review"


def test_import_requires_solution(client, db, admin_claim):
    resp = client.post(
        "/api/v1/admin/questions/import",
        json={"questions": [{
            "subject": "Physics", "topic": "Optics",
            "question": "No solution here?",
            "options": ["a", "b", "c", "d"], "answer_index": 0,
        }]}, headers=ADMIN)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["imported"] == 0
    assert "solution" in body["invalid"][0]["reason"]


def test_import_validation_100_rows():
    import import_questions
    from app.services import mock_bank

    rows = []
    i = 0
    for subject, topics in mock_bank.SYLLABUS_UNITS.items():
        for topic in topics:
            for k in range(2):
                i += 1
                rows.append({
                    "subject": subject, "topic": topic,
                    "question": f"Check {i}: {i}+{k}?",
                    "options": [str(i + k), "x", "y", "z"],
                    "answer_index": 0,
                    "explanation": (f"Step 1: {i} aur {k} jodo. Step 2: jod "
                                f"likho. Final answer: {i + k}. "
                                "Common mistake: galat jod."),
                })
    valid, invalid, duplicates = import_questions.validate_rows(rows[:100])
    assert len(valid) == 100 and invalid == [] and duplicates == 0


def test_dedupe_plans():
    import dedupe_database as dedupe

    q_plan = dedupe.plan_question_dedupe([
        ("q1", {"subject": "Physics", "question": "Same?",
                "reviewStatus": "pending_review"}),
        ("q2", {"subject": "Physics", "question": "same?",
                "reviewStatus": "approved", "explanation": "x"}),
        ("q3", {"subject": "Physics", "question": "Other?"}),
    ])
    assert q_plan == [("q2", ["q1"])]
    m_plan = dedupe.plan_mistake_dedupe([
        ("random1", {"userId": "u1", "questionId": "qq",
                     "reviewCount": 3, "mastered": True}),
        ("u1_qq", {"userId": "u1", "questionId": "qq",
                   "reviewCount": 1, "mastered": False}),
    ])
    assert m_plan == [("u1_qq",
                       {"reviewCount": 3, "mastered": True},
                       ["random1"])]


def test_empty_200_falls_back_to_backup(monkeypatch):
    from app.core import ai_client

    monkeypatch.setenv("NVIDIA_API_KEY", "test-nvidia")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq")
    calls = []

    class Resp:
        def __init__(self, text):
            self._text = text

        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": self._text}}]}

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(url)
        return Resp("" if len(calls) == 1 else "backup answer")

    with mock.patch.object(ai_client._SESSION, "post", fake_post):
        assert ai_client.generate_text("prompt") == "backup answer"
    assert len(calls) == 2
