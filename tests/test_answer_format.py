"""Step-wise jawab format pakka: JARVIS + photo scanning prompts,
output-token floor, aur admin approve/import explanation gate.

AI sirf JARVIS (Hinglish) aur photo scanning (English) ke liye hai;
dono ke prompt mein ek hi structure lazmi hai: diya gaya
data/Given -> Formula/Concept -> Step 1, Step 2, ... (value rakh
ke, beech ka hisaab skip nahi) -> Final Answer alag line mein ->
ek line Yaad rakho/Remember. Frontend contract (plain-text
``response``/``solution`` fields) badla nahi hai.

Admin gate: naya sawal bina 'Step 1:'/'Step 2:'/'Final answer:'/
'Common mistake:' wali explanation ke approve/import nahi hoga;
purane already-approved sawal par jaanch nahi lagti (serving
band nahi hoti).
"""

import importlib.util
import io
import os
from pathlib import Path
from unittest import mock

import firebase_admin.auth as fb_auth
import pytest
from PIL import Image

from conftest import USER1_TOKEN, auth_header

USER1 = auth_header(USER1_TOKEN)
ADMIN = auth_header("admin-claim-token")
BACKEND_ROOT = Path(__file__).resolve().parents[1]

GOOD_EXPLANATION = (
    "Step 1: v = 10 m/s aur t = 2 s rakho. "
    "Step 2: s = v x t = 10 x 2 = 20 m. "
    "Final answer: 20 m. "
    "Common mistake: unit likhna bhoolna."
)
BAD_EXPLANATION = "Seedha formula lagao, jawab 20 m hai."


@pytest.fixture()
def admin_claim(monkeypatch):
    real_verify = fb_auth.verify_id_token

    def fake_verify(token, check_revoked=False):
        if token == "admin-claim-token":
            return {"uid": "boss", "email": "boss@example.com",
                    "admin": True}
        return real_verify(token, check_revoked=check_revoked)

    monkeypatch.setattr(fb_auth, "verify_id_token", fake_verify)


def _png_bytes():
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), color=(10, 20, 30)).save(
        buf, format="PNG")
    return buf.getvalue()


def _assert_order(text, markers):
    positions = [text.index(marker) for marker in markers]
    assert positions == sorted(positions), markers


# ---------------- format blocks + token floor ----------------

def test_format_blocks_have_full_structure():
    from app.core.answer_format import (
        ENGLISH_ANSWER_FORMAT,
        HINGLISH_ANSWER_FORMAT,
    )

    _assert_order(HINGLISH_ANSWER_FORMAT, [
        "Diya gaya data:", "Formula / Concept:", "Step 1:",
        "Step 2:", "Final Answer:", "Yaad rakho:",
    ])
    assert "beech ka hisaab skip mat karo" in HINGLISH_ANSWER_FORMAT
    assert "zabardasti lamba mat karo" in HINGLISH_ANSWER_FORMAT

    _assert_order(ENGLISH_ANSWER_FORMAT, [
        "Given:", "Formula / Concept:", "Step 1:", "Step 2:",
        "Final Answer:", "Remember:",
    ])
    assert "do not skip any step" in ENGLISH_ANSWER_FORMAT
    assert "keep the steps brief" in ENGLISH_ANSWER_FORMAT


def test_answer_token_floor_survives_low_env():
    from app.core import ai_client
    from app.core.answer_format import ANSWER_MIN_OUTPUT_TOKENS

    assert ANSWER_MIN_OUTPUT_TOKENS == 4096
    assert ai_client.MAX_OUTPUT_TOKENS == 4096
    with mock.patch.dict(os.environ, {"AI_MAX_OUTPUT_TOKENS": "512"}):
        # A low operator cap cannot truncate a step-wise answer.
        assert ai_client._output_token_cap(
            ANSWER_MIN_OUTPUT_TOKENS) == 4096
    # Deadline cap unchanged.
    assert ai_client.HARD_TIMEOUT_CAP_SECONDS == 25.0


# ---------------- JARVIS (mentor) prompt ----------------

def test_mentor_prompt_is_hinglish_stepwise(monkeypatch):
    from app.api.v1.endpoints import mentor
    from app.core.answer_format import HINGLISH_ANSWER_FORMAT

    seen = {}

    def fake_generate(prompt, **kwargs):
        seen["prompt"] = prompt
        seen["kwargs"] = kwargs
        return "Diya gaya data: ... Final Answer: 20 m."

    monkeypatch.setattr(mentor, "generate_text", fake_generate)
    monkeypatch.setattr(mentor, "rag_context", lambda q, k=2: "")
    result = mentor._ask_mentor_sync("speed wala sawal samjhao", None)

    assert set(result) == {"response"}  # contract unchanged
    prompt = seen["prompt"]
    assert "JARVIS" in prompt and "Hinglish" in prompt
    assert HINGLISH_ANSWER_FORMAT in prompt
    # Purana 3-4 sentence wala cap gaya: steps ke liye jagah hai.
    assert "3-4 short sentences" not in prompt
    assert seen["kwargs"]["min_output_tokens"] == 4096


# ---------------- photo scanning prompts ----------------

def test_solve_image_prompt_is_english_stepwise(client):
    from app.api.v1.endpoints import solutions
    from app.core.answer_format import ENGLISH_ANSWER_FORMAT

    seen = {}

    def fake_generate(contents, **kwargs):
        seen["prompt"] = contents[0]
        seen["kwargs"] = kwargs
        return "Given: ... Final Answer: 20 m."

    with mock.patch.object(solutions, "generate_text", fake_generate):
        resp = client.post(
            "/api/v1/solutions/solve-image",
            files={"file": ("q.png", _png_bytes(), "image/png")},
            headers=USER1,
        )
    assert resp.status_code == 200, resp.text
    assert set(resp.json()) == {"original_query", "solution"}
    assert ENGLISH_ANSWER_FORMAT in seen["prompt"]
    assert "in English" in seen["prompt"]
    assert seen["kwargs"]["min_output_tokens"] == 4096


def test_photo_solve_prompts_stepwise(client, monkeypatch):
    from app.api.v1.endpoints import rag_features
    from app.core.answer_format import ENGLISH_ANSWER_FORMAT

    calls = []

    def fake_generate(contents, **kwargs):
        calls.append((contents, kwargs))
        if len(calls) == 1:
            return "A body moves at 10 m/s for 2 s. Find distance."
        return "Given: ... Final Answer: 20 m."

    monkeypatch.setattr(rag_features, "rag_context", lambda q, k=3: "")
    with mock.patch.object(rag_features, "generate_text", fake_generate):
        resp = client.post(
            "/api/v1/rag/photo-solve",
            files={"file": ("q.png", _png_bytes(), "image/png")},
            headers=USER1,
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {
        "success", "extracted_question", "solution",
        "ncert_grounded", "message",
    }
    extract_prompt, extract_kwargs = calls[0][0][0], calls[0][1]
    solve_prompt, solve_kwargs = calls[1]
    # Extract sirf OCR hai: solve/format nahi, par data exact rakho.
    assert "Do not solve it" in extract_prompt
    assert "Preserve every number, unit, symbol and option" \
        in extract_prompt
    assert extract_kwargs.get("min_output_tokens", 0) == 0
    # Solve prompt: poora step-wise format, English, token floor.
    assert ENGLISH_ANSWER_FORMAT in solve_prompt
    assert "Do not invent an NCERT page" in solve_prompt
    assert solve_kwargs["min_output_tokens"] == 4096
    assert solve_kwargs["timeout_seconds"] <= 25.0  # deadline waisa hi


# ---------------- admin explanation gate ----------------

def test_explanation_format_problem_names_missing_markers():
    from app.core.answer_format import explanation_format_problem

    assert explanation_format_problem(GOOD_EXPLANATION) is None
    problem = explanation_format_problem(BAD_EXPLANATION)
    for marker in ("Step 1:", "Step 2:", "Final answer:",
                   "Common mistake:"):
        assert marker in problem
    only_one_step = (
        "Step 1: rakho. Final answer: 20 m. "
        "Common mistake: unit.")
    assert "Step 2:" in explanation_format_problem(only_one_step)
    assert "missing" in explanation_format_problem("")
    assert "missing" in explanation_format_problem(None)


def _seed(db, doc_id, explanation, status="pending_review"):
    db.store.setdefault("questions", {})[doc_id] = {
        "subject": "Physics", "topic": "Optics",
        "question": f"Sawal {doc_id}?", "options": ["a", "b", "c", "d"],
        "answer_index": 1, "explanation": explanation,
        "source": "admin_import", "reviewStatus": status,
    }


def test_approve_good_format_passes_bad_rejected(
        client, db, admin_claim):
    _seed(db, "q_good", GOOD_EXPLANATION)
    _seed(db, "q_bad", BAD_EXPLANATION)

    ok = client.post(
        "/api/v1/admin/questions/q_good/approve", headers=ADMIN)
    assert ok.status_code == 200, ok.text
    assert db.store["questions"]["q_good"]["reviewStatus"] == "approved"

    bad = client.post(
        "/api/v1/admin/questions/q_bad/approve", headers=ADMIN)
    assert bad.status_code == 422, bad.text
    assert "Step 1:" in bad.json()["detail"]
    assert "Common mistake:" in bad.json()["detail"]
    # Reject hua sawal pending hi raha, live nahi gaya.
    assert db.store["questions"]["q_bad"]["reviewStatus"] == \
        "pending_review"


def test_already_approved_legacy_row_not_blocked(
        client, db, admin_claim):
    # Purana pool: pehle se approved, explanation purane format ki.
    # Jaanch sirf naye approve par hai; serving/idempotent re-approve
    # band nahi hota.
    _seed(db, "q_legacy", BAD_EXPLANATION, status="approved")
    resp = client.post(
        "/api/v1/admin/questions/q_legacy/approve", headers=ADMIN)
    assert resp.status_code == 200, resp.text
    assert resp.json()["alreadyInStatus"] is True
    assert db.store["questions"]["q_legacy"]["reviewStatus"] == \
        "approved"


def test_bulk_approve_bad_format_fails_per_id(
        client, db, admin_claim):
    _seed(db, "q_good", GOOD_EXPLANATION)
    _seed(db, "q_bad", BAD_EXPLANATION)
    resp = client.post(
        "/api/v1/admin/questions/bulk-review",
        json={"questionIds": ["q_good", "q_bad"],
              "decision": "approved"},
        headers=ADMIN)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["reviewed"] == 1 and body["failed"] == 1
    failed = next(r for r in body["results"] if not r["success"])
    assert failed["id"] == "q_bad" and failed["statusCode"] == 422
    assert "Step 2:" in failed["detail"]


def _import_row(question, explanation):
    return {
        "subject": "Physics", "topic": "Optics",
        "question": question, "options": ["a", "b", "c", "d"],
        "answer_index": 1, "hint": "h", "explanation": explanation,
    }


def test_admin_import_good_passes_bad_rejected(
        client, db, admin_claim):
    resp = client.post(
        "/api/v1/admin/questions/import",
        json={"questions": [
            _import_row("Achha format wala sawal?", GOOD_EXPLANATION),
            _import_row("Bina steps wala sawal?", BAD_EXPLANATION),
        ]},
        headers=ADMIN)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["imported"] == 1
    assert body["reviewStatus"] == "pending_review"
    assert len(body["invalid"]) == 1
    assert body["invalid"][0]["index"] == 1
    reason = body["invalid"][0]["reason"]
    assert "Step 1:" in reason and "Final answer:" in reason
    stored = list(db.store.get("questions", {}).values())
    assert [r["question"] for r in stored] == \
        ["Achha format wala sawal?"]


def test_import_script_good_passes_bad_rejected():
    spec = importlib.util.spec_from_file_location(
        "import_questions",
        BACKEND_ROOT / "scripts" / "import_questions.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    valid, invalid, duplicates = module.validate_rows([
        _import_row("Script achha sawal?", GOOD_EXPLANATION),
        _import_row("Script bina steps sawal?", BAD_EXPLANATION),
    ])
    assert len(valid) == 1 and duplicates == 0
    assert len(invalid) == 1 and invalid[0]["index"] == 1
    assert "Common mistake:" in invalid[0]["reason"]
