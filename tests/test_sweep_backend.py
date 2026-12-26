"""Final-sweep fixes: dead code removed, gaps closed (2026-12-23).

Har test ek asal fix ko pin karta hai:
- mock_bank validation KeyError ki jagah ValueError + year check
- provider payload ke khaali choices/message/content par IndexError nahi
- weekly analytics: window ke bahar ka data has_data=True nahi deta
- AI_MAX_OUTPUT_TOKENS / BATTLE_DAILY_COIN_CAP env validation
- metrics by_method key space bounded (arbitrary method strings)
- legacy update-coins par bhi daily battle cap (bypass band)
- AINotConfigured har jagah 503 (examiner/solutions/rag bhi)
- firestore.rules: questions pool (answer keys) client-readable nahi
"""

import json
from pathlib import Path
from unittest import mock

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
from conftest import USER1_TOKEN, auth_header

USER1 = auth_header(USER1_TOKEN)


# ---------- mock_bank validation ----------

def _load_bank_from(tmp_path, monkeypatch, questions):
    from app.services import mock_bank

    path = tmp_path / "bank.json"
    path.write_text(json.dumps({"questions": questions}))
    monkeypatch.setattr(mock_bank, "_BANK_PATH", path)
    monkeypatch.setattr(mock_bank, "_cache", None)
    return mock_bank.load_bank()


def _valid_q(**overrides):
    q = {
        "id": "q1", "subject": "Physics", "topic": "Optics",
        "question": "Q?", "options": ["a", "b", "c", "d"],
        "correctAnswer": "a", "year": 2024,
    }
    q.update(overrides)
    return q


def test_mock_bank_missing_topic_is_value_error_not_key_error(
        tmp_path, monkeypatch):
    q = _valid_q()
    del q["topic"]
    with pytest.raises(ValueError, match="blank topic"):
        _load_bank_from(tmp_path, monkeypatch, [q])


def test_mock_bank_invalid_year_rejected(tmp_path, monkeypatch):
    for bad_year in ("2024", 2024.5, True, 1800, None):
        with pytest.raises(ValueError, match="invalid year"):
            _load_bank_from(tmp_path, monkeypatch, [_valid_q(year=bad_year)])
    # Valid bank still loads.
    assert len(_load_bank_from(tmp_path, monkeypatch, [_valid_q()])) == 1


# ---------- provider payload shape ----------

def test_extract_text_empty_provider_shapes():
    from app.api.v1.endpoints.questions import _extract_text

    assert _extract_text({"provider": "groq", "data": {"choices": []}}) == ""
    assert _extract_text({"provider": "nemotron",
                          "data": {"choices": []}}) == ""
    assert _extract_text({"provider": "nemotron", "data": {
        "choices": [{"message": {}}]}}) == ""
    assert _extract_text({"provider": "nemotron", "data": {
        "choices": [{}]}}) == ""
    assert _extract_text({"provider": "nemotron", "data": {}}) == ""
    # Normal shapes still extract.
    assert _extract_text({"provider": "groq", "data": {"choices": [
        {"message": {"content": " hi "}}]}}) == "hi"
    assert _extract_text({"provider": "nemotron", "data": {"choices": [
        {"message": {"content": " yo "}}]}}) == "yo"


# ---------- weekly analytics has_data ----------

def test_weekly_no_quiz_in_window_is_no_data():
    from app.services import analytics_service

    from datetime import datetime, timedelta, timezone

    today = datetime.now(timezone.utc).date()
    old = (today - timedelta(days=30)).isoformat()
    results = [{"completedAt": old, "score": 10, "totalQuestions": 10,
                "correctAnswers": 5, "subject": "Physics"}]
    weekly = analytics_service.weekly({"quiz_results": results}, today)
    assert weekly["has_data"] is False
    assert weekly["message"]
    assert all(d["quizzes"] == 0 for d in weekly["days"])
    # A quiz inside the window flips it back.
    results.append({"completedAt": today.isoformat(), "score": 10,
                    "totalQuestions": 10, "correctAnswers": 5,
                    "subject": "Physics"})
    assert analytics_service.weekly(
        {"quiz_results": results}, today)["has_data"] is True


# ---------- env validation ----------

def test_env_validation_ai_tokens_and_battle_cap(monkeypatch):
    from app.core.env_validation import validate_environment

    monkeypatch.setenv("AI_MAX_OUTPUT_TOKENS", "999999")
    with pytest.raises(RuntimeError, match="AI_MAX_OUTPUT_TOKENS"):
        validate_environment()
    monkeypatch.setenv("AI_MAX_OUTPUT_TOKENS", "abc")
    with pytest.raises(RuntimeError, match="AI_MAX_OUTPUT_TOKENS"):
        validate_environment()
    monkeypatch.delenv("AI_MAX_OUTPUT_TOKENS")

    monkeypatch.setenv("BATTLE_DAILY_COIN_CAP", "-5")
    with pytest.raises(RuntimeError, match="BATTLE_DAILY_COIN_CAP"):
        validate_environment()
    monkeypatch.setenv("BATTLE_DAILY_COIN_CAP", "xyz")
    with pytest.raises(RuntimeError, match="BATTLE_DAILY_COIN_CAP"):
        validate_environment()
    # 0 is a meaningful cap (coins off), must pass.
    monkeypatch.setenv("BATTLE_DAILY_COIN_CAP", "0")
    assert validate_environment() in ("development", "production", "test")


# ---------- metrics method cap ----------

def test_metrics_by_method_bounded(client):
    import main

    before = dict(main._metrics["by_method"])
    for i in range(20):
        client.request(f"CUSTOM{i}", "/api/v1/health")
    after = main._metrics["by_method"]
    new_keys = set(after) - set(before)
    assert new_keys <= {"OTHER"}
    assert after.get("OTHER", 0) >= before.get("OTHER", 0) + 20


# ---------- update-coins daily cap ----------

def test_update_coins_respects_daily_battle_cap(client, db, monkeypatch):
    monkeypatch.setenv("BATTLE_DAILY_COIN_CAP", "30")
    db.store["users"]["user1"]["jeeCoins"] = 100
    battle_id = "battle-win"  # seeded finished server-scored win
    resp = client.post(
        "/api/v1/users/update-coins",
        json={"battleId": battle_id, "amount": 50, "reason": "battle_win"},
        headers=USER1,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # Winner award is 50, capped to the 30/day ceiling.
    assert body["amountAwarded"] == 30
    assert body["newBalance"] == 130
    assert db.store["users"]["user1"]["battleCoinsToday"] == 30


# ---------- AINotConfigured is 503 everywhere ----------

def _png_bytes():
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color=(1, 2, 3)).save(buf, format="PNG")
    return buf.getvalue()


def test_ai_not_configured_is_503_not_500(client, db):
    from app.api.v1.endpoints import examiner, rag_features, solutions
    from app.core.ai_client import AINotConfigured

    def _raise(*args, **kwargs):
        raise AINotConfigured("no key")

    with mock.patch.object(examiner, "generate_text", _raise):
        resp = client.post(
            "/api/v1/examiner/check-attempt",
            files={"file": ("q.png", _png_bytes(), "image/png")},
            data={"subject": "Physics"},
            headers=USER1,
        )
        assert resp.status_code == 503, resp.text
    with mock.patch.object(solutions, "generate_text", _raise):
        resp = client.post(
            "/api/v1/solutions/solve-image",
            files={"file": ("q.png", _png_bytes(), "image/png")},
            headers=USER1,
        )
        assert resp.status_code == 503, resp.text
    with mock.patch.object(rag_features, "generate_text", _raise):
        resp = client.post(
            "/api/v1/rag/generate-mock-test",
            json={"subject": "Physics", "chapter": "Optics",
                  "num_questions": 3},
            headers=USER1,
        )
        assert resp.status_code == 503, resp.text


# ---------- firestore.rules answer-key pool ----------

def test_rules_questions_pool_not_client_readable():
    rules = (BACKEND_ROOT / "firestore.rules").read_text()
    start = rules.index("match /questions/{questionId}")
    block = rules[start:start + 200]
    assert "allow read, write: if false;" in block
    # Battle-cap fields are server-managed like other coin fields.
    assert "'battleCoinsDate'" in rules
    assert "'battleCoinsToday'" in rules
