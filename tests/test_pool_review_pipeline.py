"""1906 pool jaanch pipeline ke niyam: level gate, duplicate, ginati."""
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "review_question_pool",
    Path(__file__).resolve().parents[1] / "scripts"
    / "review_question_pool.py")
pool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pool)

from app.services import mock_bank  # noqa: E402

TOPIC = mock_bank.SYLLABUS_UNITS["Physics"][0]


def row(qid="q1", question="A block slides; find acceleration?", **kw):
    base = {
        "id": qid, "subject": "Physics", "topic": TOPIC,
        "question": question,
        "options": ["1 m/s^2", "2 m/s^2", "3 m/s^2", "4 m/s^2"],
        "answer_index": 1, "explanation": "Step 1: F = 4 N rakho. Step 2: a = F/m = 2 m/s^2. Final answer: 2 m/s^2. Common mistake: mass bhoolna.",
        "hint": "F = ma yaad karo.",
        "source": "ai_generated",
    }
    return {**base, **kw}


def test_legacy_ai_row_is_pending():
    assert pool.effective_status(row()) == "pending_review"
    assert pool.effective_status(
        row(reviewStatus="approved")) == "approved"


def test_analyze_counts_and_duplicates():
    rows = [row("a"), row("b"),  # b, a ka duplicate
            row("c", question="Dusra sawal?", explanation=""),
            row("d", question="Teesra?", reviewStatus="approved")]
    report = pool.analyze(rows, set())
    assert report["total"] == 4
    assert report["byReviewStatus"]["pending_review"] == 3
    assert report["duplicateCount"] == 1
    assert report["duplicates"][0]["id"] == "b"
    assert any("explanation" in p for p in report["structuralProblems"])


def test_batch_balanced_and_pending_only():
    rows = [row(f"p{i}", question=f"P{i}?") for i in range(6)] + [
        row("done", question="Ho gaya?", reviewStatus="approved")]
    batch = pool.select_batch(rows, 4, set())
    assert len(batch) == 4
    assert all(r["id"] != "done" for r in batch)


def test_level_gates():
    r = row()
    err, _ = pool.check_decision(
        r, {"decision": "approved", "level": "wrong"}, set())
    assert err
    err, _ = pool.check_decision(
        r, {"decision": "approved", "level": "light"}, set())
    assert err  # halka bina upgrade approve nahi
    err, merged = pool.check_decision(r, {
        "decision": "approved", "level": "light",
        "corrected": {"question": "Upgraded kathin sawal?"}}, set())
    assert err is None and merged["question"].startswith("Upgraded")
    err, _ = pool.check_decision(
        r, {"decision": "approved", "level": "top"}, set())
    assert err is None


def test_duplicate_and_missing_explanation_blocked():
    r = row()
    err, _ = pool.check_decision(
        r, {"decision": "approved", "level": "top"}, {"q1"})
    assert err
    err, _ = pool.check_decision(
        row(explanation=""), {"decision": "approved", "level": "top"},
        set())
    assert err
    # Sahi karke approve ho sakta hai.
    err, _ = pool.check_decision(row(explanation=""), {
        "decision": "approved", "level": "medium",
        "corrected": {"explanation": "Step 1: F = 4 N rakho. Step 2: a = F/m = 2 m/s^2. Final answer: 2 m/s^2. Common mistake: mass bhoolna."}}, set())
    assert err is None


def test_reject_needs_reason_and_level_summary():
    err, _ = pool.check_decision(
        row(), {"decision": "rejected", "level": "wrong"}, set())
    assert err
    err, _ = pool.check_decision(row(), {
        "decision": "rejected", "level": "wrong",
        "reason": "jawab galat"}, set())
    assert err is None
    summary = pool.level_summary(
        [{"level": "top"}, {"level": "light"}, {"level": "light"}])
    assert summary == {"top": 1, "medium": 0, "light": 2, "wrong": 0}


def test_approve_needs_hint():
    err, _ = pool.check_decision(
        row(hint=""), {"decision": "approved", "level": "top"}, set())
    assert err and "hint" in err
    err, _ = pool.check_decision(row(hint=""), {
        "decision": "approved", "level": "medium",
        "corrected": {"hint": "Pehle ye socho."}}, set())
    assert err is None


class _FakeDoc:
    def __init__(self, store, key):
        self.store, self.key = store, key

    def set(self, data, merge=False):
        self.store[self.key] = {**self.store.get(self.key, {}), **data} \
            if merge else data

    def delete(self):
        self.store.pop(self.key, None)


class _FakeCollection:
    def __init__(self, store):
        self.store = store

    def document(self, key):
        return _FakeDoc(self.store, key)


class _FakeDB:
    def __init__(self):
        self.questions = {"keep": {}, "drop": {}}
        self.audit = {}

    def collection(self, name):
        return _FakeCollection(
            self.audit if name == pool.AUDIT_COLLECTION
            else self.questions)


def test_reject_deletes_with_audit_record():
    rows = [row("keep", hint="Hint."), row("drop", question="Galat?")]
    decisions = [
        {"id": "keep", "decision": "approved", "level": "top"},
        {"id": "drop", "decision": "rejected", "level": "wrong",
         "reason": "jawab galat hai"},
    ]
    # Dry-run: kuch delete nahi.
    db = _FakeDB()
    result = pool.apply_decisions(db, rows, decisions, set())
    assert result["approved"] == 1 and result["deleted"] == 1
    assert "drop" in db.questions and db.audit == {}
    # Apply: audit record pehle, phir questions se delete.
    result = pool.apply_decisions(db, rows, decisions, set(), apply=True)
    assert result["errors"] == [] and result["audited"] == 1
    assert "drop" not in db.questions
    record = db.audit["drop"]
    assert record["action"] == "deleted_after_reject"
    assert record["level"] == "wrong"
    assert record["reason"] == "jawab galat hai"
    assert record["snapshot"]["question"] == "Galat?"
    assert db.questions["keep"]["reviewStatus"] == "approved"
