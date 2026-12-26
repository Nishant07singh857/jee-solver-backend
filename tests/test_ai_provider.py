"""AI provider layer: Nemotron VL main, Groq backup (2026-12-26).

User decision: AI runs only on Groq + Nemotron, free tiers only.
These tests pin the routing: Nemotron first, Groq on failure or
timeout inside one shared deadline, honest errors when both
fail, vision payload shape, and the Groq User-Agent header its
edge requires. Everything is mocked; no real provider call.
"""

from unittest import mock

import pytest
import requests


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


_OK = {"choices": [{"message": {"content": "jawab"}}]}


def _capture(calls, outcomes):
    def post(url, headers=None, json=None, timeout=None):
        calls.append({"url": url, "headers": headers or {},
                      "json": json, "timeout": timeout})
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    return post


def test_nemotron_is_main_and_groq_not_called_on_success(monkeypatch):
    from app.core import ai_client

    monkeypatch.setenv("NVIDIA_API_KEY", "test-nvidia")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq")
    calls = []
    with mock.patch.object(ai_client._SESSION, "post",
                           side_effect=_capture(calls, [_FakeResponse(_OK)])):
        assert ai_client.generate_text("sawal") == "jawab"
    assert len(calls) == 1
    assert "integrate.api.nvidia.com" in calls[0]["url"]
    assert calls[0]["json"]["model"] == (
        "nvidia/nemotron-3.5-super-vl-120b-a12b")


def test_groq_backup_on_nemotron_failure_with_user_agent(monkeypatch):
    from app.core import ai_client

    monkeypatch.setenv("NVIDIA_API_KEY", "test-nvidia")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq")
    calls = []
    outcomes = [requests.exceptions.ConnectionError("down"),
                _FakeResponse(_OK)]
    with mock.patch.object(ai_client._SESSION, "post",
                           side_effect=_capture(calls, outcomes)):
        result = ai_client.chat_completion("sawal")
    assert result["provider"] == "groq"
    assert "api.groq.com" in calls[1]["url"]
    assert calls[1]["json"]["model"] == "qwen/qwen3.8-27b"
    # Groq's edge 403s without a browser-like User-Agent.
    assert "Mozilla" in calls[1]["headers"].get("User-Agent", "")


def test_groq_backup_on_nemotron_timeout(monkeypatch):
    from app.core import ai_client

    monkeypatch.setenv("NVIDIA_API_KEY", "test-nvidia")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq")
    calls = []
    outcomes = [requests.exceptions.Timeout("slow"),
                _FakeResponse(_OK)]
    with mock.patch.object(ai_client._SESSION, "post",
                           side_effect=_capture(calls, outcomes)):
        assert ai_client.generate_text("sawal") == "jawab"
    # One shared deadline: primary slice + backup remainder <= 25.
    assert calls[0]["timeout"] < 25
    assert calls[1]["timeout"] <= 25


def test_both_providers_fail_is_unavailable_no_leak(monkeypatch):
    from app.core import ai_client

    monkeypatch.setenv("NVIDIA_API_KEY", "test-nvidia")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq")
    calls = []
    outcomes = [requests.exceptions.ConnectionError("secret-detail"),
                requests.exceptions.ConnectionError("secret-detail")]
    with mock.patch.object(ai_client._SESSION, "post",
                           side_effect=_capture(calls, outcomes)):
        with pytest.raises(ai_client.AIUnavailable) as caught:
            ai_client.generate_text("sawal")
    assert "secret-detail" not in str(caught.value)


def test_groq_only_when_nvidia_key_missing(monkeypatch):
    from app.core import ai_client

    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "test-groq")
    calls = []
    with mock.patch.object(ai_client._SESSION, "post",
                           side_effect=_capture(calls, [_FakeResponse(_OK)])):
        assert ai_client.generate_text("sawal") == "jawab"
    assert "api.groq.com" in calls[0]["url"]


def test_vision_payload_is_image_url_data_uri(monkeypatch):
    from PIL import Image

    from app.core import ai_client

    monkeypatch.setenv("NVIDIA_API_KEY", "test-nvidia")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    image = Image.new("RGB", (8, 8), color=(255, 255, 255))
    calls = []
    with mock.patch.object(ai_client._SESSION, "post",
                           side_effect=_capture(calls, [_FakeResponse(_OK)])):
        assert ai_client.generate_text(["photo solve karo", image]) == "jawab"
    content = calls[0]["json"]["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "photo solve karo"}
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/")


def test_model_env_override_and_timeout_cap(monkeypatch):
    from app.core import ai_client

    monkeypatch.setenv("NVIDIA_API_KEY", "test-nvidia")
    monkeypatch.setenv("NVIDIA_MODEL", "nvidia/custom-model")
    monkeypatch.setenv("AI_TIMEOUT_SECONDS", "600")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    calls = []
    with mock.patch.object(ai_client._SESSION, "post",
                           side_effect=_capture(calls, [_FakeResponse(_OK)])):
        ai_client.generate_text("sawal")
    assert calls[0]["json"]["model"] == "nvidia/custom-model"
    # Env cannot raise the timeout past the 25s hard cap.
    assert calls[0]["timeout"] <= 25


def test_reasoning_think_block_stripped():
    from app.core.ai_client import extract_text

    body = {"data": {"choices": [{"message": {
        "content": "<think>soch raha hoon</think>Asli jawab"}}]}}
    assert extract_text(body) == "Asli jawab"


def test_empty_completion_is_unavailable_not_fabricated(monkeypatch):
    from app.core import ai_client

    monkeypatch.setenv("NVIDIA_API_KEY", "test-nvidia")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    calls = []
    empty = {"choices": [{"message": {"content": ""}}]}
    with mock.patch.object(ai_client._SESSION, "post",
                           side_effect=_capture(calls, [_FakeResponse(empty)])):
        with pytest.raises(ai_client.AIUnavailable):
            ai_client.generate_text("sawal")
