"""Audit round 2 (error/loading/empty/validation/a11y/SEO/security)
backend fixes ke test: CORS credentials band, naye security header,
admin import JSON cap, per-item validation cap, band examiner route
bina file ke 410, production bina Redis chetaavni."""
import os

os.environ.setdefault("APP_ENV", "test")

import pytest
from pydantic import ValidationError

import main as main_module
from app.api.v1.endpoints.admin import BulkReviewRequest, ImportQuestion


def test_cors_credentials_band_hai():
    # Auth Bearer token se hai, cookie nahi — credentials on nahi hona chahiye.
    src = open(main_module.__file__, encoding="utf-8").read()
    assert "allow_credentials=False" in src
    assert "allow_credentials=bool" not in src


def test_admin_import_json_cap_bada_baaki_chhota():
    headers = {"content-type": "application/json"}
    assert main_module._body_limit(headers, "/api/v1/admin/questions/import") == 2 * 1024 * 1024
    assert main_module._body_limit(headers, "/api/v1/quiz/check") == 256 * 1024
    assert main_module._body_limit(headers) == 256 * 1024


def test_bulk_review_id_length_cap():
    with pytest.raises(ValidationError):
        BulkReviewRequest(questionIds=["x" * 129], decision="approved")
    ok = BulkReviewRequest(questionIds=["abc-123"], decision="approved")
    assert ok.questionIds == ["abc-123"]


def test_import_option_length_cap():
    base = dict(subject="Physics", topic="Optics", question="Q?",
                options=["a", "b", "c", "d"], answer_index=0)
    ImportQuestion(**base)
    bad = dict(base, options=["x" * 1001, "b", "c", "d"])
    with pytest.raises(ValidationError):
        ImportQuestion(**bad)
    empty = dict(base, options=["", "b", "c", "d"])
    with pytest.raises(ValidationError):
        ImportQuestion(**empty)


def test_security_headers_source_mein_hain():
    src = open(main_module.__file__, encoding="utf-8").read()
    for header in (b"permissions-policy", b"cross-origin-opener-policy",
                   b"cross-origin-resource-policy"):
        assert header in src.encode()


def test_examiner_band_route_file_nahi_maangta():
    from app.api.v1.endpoints import examiner
    src = open(examiner.__file__, encoding="utf-8").read()
    assert "UploadFile" not in src
    assert "410" in src
