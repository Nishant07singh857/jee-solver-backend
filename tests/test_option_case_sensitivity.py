"""Options distinct check case-sensitive hai (2026-12-29 regression).

Physics symbol options -- r/R, M/m, Wd/D vs WD/d -- sirf case mein
alag hain; lower() wala distinct check unhein duplicate maan kar sahi
premium sawal gate par rok deta tha. Har gate par exact text (strip ke
baad, case-sensitive) distinct hona chahiye: case-differing options
valid, strip ke baad bilkul same options ab bhi reject.
"""

import importlib.util
import json
from pathlib import Path

import firebase_admin.auth as fb_auth
import pytest

from conftest import auth_header

ADMIN = auth_header("admin-claim-token")
BACKEND_ROOT = Path(__file__).resolve().parents[1]

# r aur R alag physical quantities hain -- ye chaaron distinct hain.
CASE_OPTIONS = ["r", "R", "2R", "R/2"]
# Strip ke baad pehle do bilkul same -- ye ab bhi duplicate hai.
DUPLICATE_OPTIONS = ["r", " r ", "R", "2R"]


@pytest.fixture()
def admin_claim(monkeypatch):
    """A token whose verified claims carry admin=True (uid 'boss')."""
    real_verify = fb_auth.verify_id_token

    def fake_verify(token, check_revoked=False):
        if token == "admin-claim-token":
            return {"uid": "boss", "email": "boss@example.com",
                    "admin": True}
        return real_verify(token, check_revoked=check_revoked)

    monkeypatch.setattr(fb_auth, "verify_id_token", fake_verify)


def _bank_entry(options):
    return {
        "id": "case_test_1", "subject": "Physics", "topic": "Optics",
        "question": "Radius r wali ring ka moment of inertia?",
        "options": options, "correctAnswer": options[1],
        "hint": "h", "explanation": "Step 1: diya gaya data rakho. Step 2: formula se hisaab karo. Final answer: b. Common mistake: unit bhoolna.", "difficulty": "Medium",
        "year": 2026,
    }


# --- mock_bank: bank load validation + serving row ---

def test_mock_bank_load_accepts_case_differing_options(tmp_path, monkeypatch):
    from app.services import mock_bank

    bank_file = tmp_path / "bank.json"
    bank_file.write_text(json.dumps(
        {"questions": [_bank_entry(CASE_OPTIONS)]}), encoding="utf-8")
    monkeypatch.setattr(mock_bank, "_BANK_PATH", bank_file)
    monkeypatch.setattr(mock_bank, "_cache", None)
    assert [q["id"] for q in mock_bank._load_all()] == ["case_test_1"]


def test_mock_bank_load_rejects_exact_duplicate_options(tmp_path, monkeypatch):
    from app.services import mock_bank

    bank_file = tmp_path / "bank.json"
    bank_file.write_text(json.dumps(
        {"questions": [_bank_entry(DUPLICATE_OPTIONS)]}), encoding="utf-8")
    monkeypatch.setattr(mock_bank, "_BANK_PATH", bank_file)
    monkeypatch.setattr(mock_bank, "_cache", None)
    with pytest.raises(ValueError, match="duplicate options"):
        mock_bank._load_all()


def test_mock_bank_normalized_row_case_differing_options():
    from app.services import mock_bank

    row = mock_bank._normalized_row(_bank_entry(CASE_OPTIONS))
    assert row is not None
    assert row["options"] == CASE_OPTIONS
    assert row["answer_index"] == 1
    assert mock_bank._normalized_row(_bank_entry(DUPLICATE_OPTIONS)) is None


# --- admin: approve gate + import gate ---

def _approval_row(options):
    return {
        "subject": "Physics", "topic": "Optics",
        "question": "Radius r wali ring ka moment of inertia?",
        "options": options, "answer_index": 1, "explanation": "Step 1: diya gaya data rakho. Step 2: formula se hisaab karo. Final answer: b. Common mistake: unit bhoolna.",
    }


def test_admin_approval_accepts_case_differing_options():
    from app.api.v1.endpoints.admin import _approval_problem

    assert _approval_problem(_approval_row(CASE_OPTIONS)) is None
    assert _approval_problem(_approval_row(DUPLICATE_OPTIONS)) == \
        "options must be 4 distinct non-empty texts"


def test_admin_import_case_differing_options(client, db, admin_claim):
    def payload(question, options):
        return {"questions": [{
            "subject": "Physics", "topic": "Optics", "question": question,
            "options": options, "answer_index": 1,
            "hint": "h", "explanation": "Step 1: diya gaya data rakho. Step 2: formula se hisaab karo. Final answer: b. Common mistake: unit bhoolna.",
        }]}

    resp = client.post(
        "/api/v1/admin/questions/import",
        json=payload("Case wala sawal?", CASE_OPTIONS), headers=ADMIN,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["imported"] == 1
    assert resp.json()["invalid"] == []

    resp = client.post(
        "/api/v1/admin/questions/import",
        json=payload("Duplicate wala sawal?", DUPLICATE_OPTIONS),
        headers=ADMIN,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["imported"] == 0
    assert resp.json()["invalid"] == [{
        "index": 0, "reason": "options must be 4 distinct non-empty texts",
    }]


# --- questions: generated normalize + stored-row serving validation ---

def test_questions_normalize_case_differing_options():
    from app.api.v1.endpoints import questions

    items = [{
        "question": "Q?", "options": CASE_OPTIONS,
        "answer_index": 1, "topic": "Optics",
    }]
    out = questions._normalize(items, "Physics", None)
    assert len(out) == 1
    assert out[0]["options"] == CASE_OPTIONS

    items[0]["options"] = DUPLICATE_OPTIONS
    assert questions._normalize(items, "Physics", None) == []


def test_questions_valid_bank_question_case_differing_options():
    from app.api.v1.endpoints import questions

    row = {
        "subject": "Physics", "topic": "Optics", "question": "Q?",
        "options": CASE_OPTIONS, "answer_index": 1,
        "reviewStatus": "approved", "source": "admin_import",
    }
    valid = questions._valid_bank_question(row)
    assert valid is not None
    assert valid["options"] == CASE_OPTIONS
    assert valid["answer_index"] == 1

    row["options"] = DUPLICATE_OPTIONS
    assert questions._valid_bank_question(row) is None


# --- scripts/import_questions: offline import validation ---

def test_import_script_case_differing_options():
    spec = importlib.util.spec_from_file_location(
        "import_questions", BACKEND_ROOT / "scripts" / "import_questions.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def row(question, options):
        return {
            "subject": "Physics", "topic": "Optics", "question": question,
            "options": options, "answer_index": 1,
            "hint": "h", "explanation": "Step 1: diya gaya data rakho. Step 2: formula se hisaab karo. Final answer: b. Common mistake: unit bhoolna.",
        }

    valid, invalid, duplicates = module.validate_rows([
        row("Case wala sawal?", CASE_OPTIONS),
        row("Duplicate wala sawal?", DUPLICATE_OPTIONS),
    ])
    assert len(valid) == 1 and duplicates == 0
    assert invalid == [{
        "index": 1, "reason": "options must be 4 distinct non-empty texts",
    }]
