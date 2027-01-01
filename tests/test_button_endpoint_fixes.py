"""Button-endpoint fixes: corrupt-PNG 400 (not 500), provider
failures as a clean 502 envelope, and a server-side LLM deadline so
generate-quiz / questions/chat answer 502/504 within ~25s (inside
the frontend's 30s timeout) instead of hanging past 120s retrying.

All providers are mocked; no real Nemotron/Groq call is made.
"""

import io
import time
from unittest import mock

import pytest
import requests
from PIL import Image

from conftest import USER1_TOKEN, auth_header

USER1 = auth_header(USER1_TOKEN)
SECRET_MARKER = "INTERNAL-SECRET-MARKER-must-not-leak"


def _png_bytes(size=(64, 64)):
    buf = io.BytesIO()
    Image.new("RGB", size, color=(10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


def _corrupt_crc_png_bytes():
    """A real PNG with one IDAT CRC byte flipped.

    Pillow's verify() raises SyntaxError ("broken PNG file (bad
    header checksum in b'IDAT')") for this, which used to escape
    upload validation as a 500.
    """
    data = bytearray(_png_bytes())
    offset = 8  # PNG signature
    while offset < len(data):
        length = int.from_bytes(data[offset:offset + 4], "big")
        chunk_type = bytes(data[offset + 4:offset + 8])
        if chunk_type == b"IDAT":
            crc_pos = offset + 8 + length
            data[crc_pos] ^= 0xFF
            return bytes(data)
        offset += 12 + length
    raise AssertionError("no IDAT chunk in generated PNG")


# ---------- 1. Corrupt PNG is a 400 on every upload endpoint ----------

UPLOAD_ENDPOINTS = [
    "/api/v1/solutions/solve-image",
    "/api/v1/rag/photo-solve",
]


@pytest.mark.parametrize("path", UPLOAD_ENDPOINTS)
def test_corrupt_crc_png_rejected_400_not_500(client, path):
    resp = client.post(
        path,
        files={"file": ("photo.png", _corrupt_crc_png_bytes(), "image/png")},
        headers=USER1,
    )
    assert resp.status_code == 400, resp.text
    assert "not a valid image" in resp.json()["detail"]
    assert resp.json()["code"] == "bad_request"


# ---------- 2. Provider failure is a clean 502, no leak ----------

PROVIDER_FAILURE_CASES = [
    ("photo-solve", "/api/v1/rag/photo-solve", "rag_features", "file"),
    ("solve-image", "/api/v1/solutions/solve-image", "solutions", "file"),
]


@pytest.mark.parametrize(
    "path,module_name,payload",
    [(c[1], c[2], c[3]) for c in PROVIDER_FAILURE_CASES],
    ids=[c[0] for c in PROVIDER_FAILURE_CASES],
)
def test_provider_failure_is_502_clean_envelope(
    client, path, module_name, payload
):
    import importlib

    module = importlib.import_module(f"app.api.v1.endpoints.{module_name}")
    kwargs = (
        {"files": {"file": ("q.png", _png_bytes((8, 8)), "image/png")}}
        if payload == "file" else payload
    )
    with mock.patch.object(
        module, "generate_text", side_effect=RuntimeError(SECRET_MARKER)
    ):
        resp = client.post(path, headers=USER1, **kwargs)
    assert resp.status_code == 502, resp.text
    assert resp.json()["code"] == "bad_gateway"
    assert SECRET_MARKER not in resp.text


# ---------- 3. LLM deadline: slow/failing providers ----------

class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


_GROQ_OK = {"choices": [{"message": {"content": "ok"}}]}
_NEMOTRON_OK = {"choices": [{"message": {"content": "ok"}}]}




def test_llm_call_slow_provider_504_without_fallback(monkeypatch):
    from app.core import ai_client

    calls = []

    def slow_post(url, headers=None, json=None, timeout=None):
        calls.append(timeout)
        time.sleep(timeout)
        raise requests.exceptions.Timeout(SECRET_MARKER)

    started = time.monotonic()
    with mock.patch.object(ai_client._SESSION, "post", side_effect=slow_post):
        with pytest.raises(ai_client.AITimeout):
            ai_client.chat_completion("prompt", timeout_seconds=0.3)
    elapsed = time.monotonic() - started
    assert len(calls) == 2
    assert all(c <= 0.3 for c in calls)
    assert elapsed < 3



def test_llm_call_late_success_is_504(monkeypatch):
    from app.core import ai_client

    def late_post(url, headers=None, json=None, timeout=None):
        time.sleep(0.6)
        return _FakeResponse(_GROQ_OK)

    with mock.patch.object(ai_client._SESSION, "post", side_effect=late_post):
        with pytest.raises(ai_client.AITimeout):
            ai_client.chat_completion("prompt", timeout_seconds=0.3)



def test_llm_call_fast_nemotron_failure_falls_back_to_groq():
    from app.core import ai_client

    timeouts = []
    responses = [
        requests.exceptions.ConnectionError(SECRET_MARKER),
        _FakeResponse(_GROQ_OK),
    ]

    def fake_post(url, headers=None, json=None, timeout=None):
        timeouts.append(timeout)
        outcome = responses.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    with mock.patch.object(ai_client._SESSION, "post", side_effect=fake_post):
        result = ai_client.chat_completion("prompt", timeout_seconds=120)
    assert result["provider"] == "groq"
    assert len(timeouts) == 2
    assert all(c <= 25 for c in timeouts)



def test_llm_call_both_providers_fail_502_no_leak():
    from app.core import ai_client

    def failing_post(url, headers=None, json=None, timeout=None):
        raise requests.exceptions.ConnectionError(SECRET_MARKER)

    with mock.patch.object(ai_client._SESSION, "post", side_effect=failing_post):
        with pytest.raises(ai_client.AIUnavailable) as excinfo:
            ai_client.chat_completion("prompt")
    assert SECRET_MARKER not in str(excinfo.value)



def test_llm_call_non_json_body_is_502(monkeypatch):
    from app.core import ai_client

    monkeypatch.delenv("GROQ_API_KEY", raising=False)

    def fake_post(url, headers=None, json=None, timeout=None):
        return _FakeResponse(ValueError(SECRET_MARKER))

    with mock.patch.object(ai_client._SESSION, "post", side_effect=fake_post):
        with pytest.raises(ai_client.AIUnavailable) as excinfo:
            ai_client.chat_completion("prompt")
    assert SECRET_MARKER not in str(excinfo.value)



def test_llm_session_has_no_transport_retry():
    from app.core import ai_client

    adapter = ai_client._SESSION.get_adapter("https://example.com")
    assert adapter.max_retries.total == 0


def test_chat_is_closed_honest_410(client):
    resp = client.post(
        "/api/v1/questions/chat",
        json={"doubt": "why?"},
        headers=USER1,
    )
    assert resp.status_code == 410, resp.text
    assert "JARVIS" in resp.text


def test_photo_solve_two_calls_share_one_deadline(client, monkeypatch):
    from app.api.v1.endpoints import rag_features

    monkeypatch.setattr(rag_features, "_PROVIDER_DEADLINE_SECONDS", 0.4)
    timeouts = []
    answers = iter(["What is 2+2?", "The answer is 4."])

    def slow_generate(contents, timeout_seconds=None, **kwargs):
        timeouts.append(timeout_seconds)
        time.sleep(0.3)  # Each call alone fits; together they don't.
        return next(answers)

    started = time.monotonic()
    with mock.patch.object(
        rag_features, "generate_text", side_effect=slow_generate
    ):
        resp = client.post(
            "/api/v1/rag/photo-solve",
            files={"file": ("q.png", _png_bytes((8, 8)), "image/png")},
            headers=USER1,
        )
    elapsed = time.monotonic() - started
    assert resp.status_code == 504, resp.text
    assert resp.json()["code"] == "gateway_timeout"
    assert len(timeouts) == 2
    assert timeouts[0] <= 0.4
    assert timeouts[1] < timeouts[0]
    assert elapsed < 5



def test_generate_quiz_loads_from_database_no_ai(client):
    started = time.monotonic()
    resp = client.post(
        "/api/v1/questions/generate-quiz",
        json={"subject": "Physics", "mode": "quick", "topic": "random"},
        headers=USER1,
    )
    elapsed = time.monotonic() - started
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 5
    assert "database" in body["message"]
    assert elapsed < 5


