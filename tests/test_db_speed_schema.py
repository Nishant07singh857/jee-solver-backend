"""Database speed + schema round (2026-12-27).

Sawal load ka raasta: pool page seema zaroorat ke hisaab se,
legacy scan target par rukta hai aur backfill ke baad band ho
sakta hai, built-in bank ek baar load hokar index se serve hota
hai, jawab key client ko kabhi nahi, aur har fact ka ek sach
(answer_index / contentHash / doc id). Sab mock hai.
"""

import pytest

from conftest import USER1_TOKEN, auth_header

USER1 = auth_header(USER1_TOKEN)


def _pool_doc(i, **overrides):
    doc = {
        "subject": "Physics",
        "topic": "Optics",
        "difficulty": "Medium",
        "question": f"Pool question {i}?",
        "options": ["a", "b", "c", "d"],
        "answer_index": 1,
        "hint": "h",
        "explanation": "e",
    }
    doc.update(overrides)
    return doc


def _count_reads(monkeypatch):
    """Wrap _pool_page: documents actually read + page requests."""
    from app.api.v1.endpoints import questions

    reads = {"docs": 0, "pages": []}
    real = questions._pool_page

    def counting(query, cursor, page_size):
        docs = real(query, cursor, page_size)
        reads["docs"] += len(docs)
        reads["pages"].append(page_size)
        return docs

    monkeypatch.setattr(questions, "_pool_page", counting)
    return reads


# --- Pool read seema ---

def test_pool_quick_quiz_reads_only_what_it_needs(db, monkeypatch):
    from app.api.v1.endpoints.questions import _fetch_pool_questions

    db.store["questions"] = {
        f"approved{i}": _pool_doc(
            i, reviewStatus="approved", source="admin_import"
        )
        for i in range(200)
    }
    reads = _count_reads(monkeypatch)
    found = _fetch_pool_questions(db, "Physics", None, target=5)
    assert len(found) == 15  # target*3 candidates for variety
    # Pehle fixed 90-doc page padhta tha; ab sirf 15.
    assert reads["docs"] == 15
    assert reads["pages"] == [15]


def test_pool_coaching_size_reads_75_not_90(db, monkeypatch):
    from app.api.v1.endpoints.questions import _fetch_pool_questions

    db.store["questions"] = {
        f"approved{i}": _pool_doc(
            i, reviewStatus="approved", source="admin_import"
        )
        for i in range(200)
    }
    reads = _count_reads(monkeypatch)
    found = _fetch_pool_questions(db, "Physics", None, target=25)
    assert len(found) == 75
    assert reads["docs"] == 75


def test_pool_dirty_rows_grow_page_and_still_converge(db, monkeypatch):
    from app.api.v1.endpoints.questions import _fetch_pool_questions

    store = {}
    # Pehle 15 approved rows malformed hain (duplicate options).
    for i in range(15):
        store[f"bad{i}"] = _pool_doc(
            i, reviewStatus="approved", options=["a", "a", "b", "c"]
        )
    for i in range(60):
        store[f"good{i}"] = _pool_doc(
            100 + i, reviewStatus="approved"
        )
    db.store["questions"] = store
    reads = _count_reads(monkeypatch)
    found = _fetch_pool_questions(db, "Physics", None, target=5)
    assert len(found) == 15
    assert all(q["id"].startswith("good") for q in found)
    # 15 (sab bad) + 30 (doubled page) -- do round trip, seema mein.
    assert reads["pages"] == [15, 30]
    assert reads["docs"] == 45


def test_pool_legacy_supplement_stops_at_target(db, monkeypatch):
    from app.api.v1.endpoints.questions import _fetch_pool_questions

    store = {}
    for i in range(3):
        store[f"approved{i}"] = _pool_doc(
            i, reviewStatus="approved", source="admin_import"
        )
    for i in range(50):
        store[f"legacy{i}"] = _pool_doc(100 + i, source="manual")
    db.store["questions"] = store
    found = _fetch_pool_questions(db, "Physics", None, target=5)
    # Target pura hote hi rukta hai: 3 approved + 2 legacy = 5,
    # target*3 tak legacy scan nahi ghumta.
    assert len(found) == 5


def test_pool_legacy_scan_can_be_switched_off_after_backfill(
        db, monkeypatch):
    from app.api.v1.endpoints.questions import _fetch_pool_questions

    store = {
        f"legacy{i}": _pool_doc(i, source="manual") for i in range(10)
    }
    db.store["questions"] = store
    # Default: legacy rows serve hoti hain (working same).
    assert len(_fetch_pool_questions(db, "Physics", None, 5)) == 5
    # Backfill ke baad owner switch off karta hai: doosri query
    # aur uske double reads band.
    monkeypatch.setenv("QUESTION_POOL_LEGACY_SCAN", "off")
    assert _fetch_pool_questions(db, "Physics", None, 5) == []


# --- Built-in bank index/cache ---

def test_bank_indexes_match_full_scan():
    from app.services import mock_bank

    bank = mock_bank.load_bank()
    for subject in ("Physics", "Chemistry", "Maths"):
        expected = [q for q in bank if q["subject"] == subject]
        assert list(mock_bank.bank_slice(subject)) == expected
        for year in (2022, 2023, 2024, 2026):
            assert list(mock_bank.bank_slice(subject, year=year)) == [
                q for q in expected if q["year"] == year
            ]
        topic = expected[0]["topic"]
        assert list(mock_bank.bank_slice(subject, topic=topic)) == [
            q for q in expected if q["topic"] == topic
        ]
    entry = bank[0]
    assert mock_bank.served_entry(entry["id"]) is entry
    assert mock_bank.served_entry("no-such-id") is None
    assert mock_bank.correct_index(entry["id"]) == \
        entry["options"].index(entry["correctAnswer"])


def test_bank_by_id_is_shared_and_read_only():
    from app.services import mock_bank

    first = mock_bank.bank_by_id()
    assert first is mock_bank.bank_by_id()  # dobara nahi banta
    with pytest.raises(TypeError):
        first["poison"] = {}
    # load_bank ki list caller shuffle kar sakta hai, cache surakshit.
    rows = mock_bank.load_bank()
    rows.clear()
    assert len(mock_bank.load_bank()) == 862


def test_cached_normalized_row_copy_and_identity():
    from app.services import mock_bank

    entry = mock_bank.load_bank()[0]
    row = mock_bank.cached_normalized_row(entry)
    assert row["id"] == entry["id"]
    assert row["options"][row["answer_index"]] == row["correctAnswer"]
    row["options"][0] = "poison"
    row["question"] = "poison"
    fresh = mock_bank.cached_normalized_row(entry)
    assert fresh["question"] == entry["question"]
    assert "poison" not in fresh["options"]
    # Look-alike dict (same id) ko cache ka jawab nahi milta.
    assert mock_bank.cached_normalized_row(dict(entry)) is None


def test_content_hash_one_formula_everywhere():
    import importlib.util
    from pathlib import Path

    from app.api.v1.endpoints.questions import _content_hash
    from app.services import mock_bank

    spec = importlib.util.spec_from_file_location(
        "dedupe_migration",
        Path(__file__).resolve().parents[1]
        / "scripts" / "dedupe_migration.py",
    )
    dm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dm)
    data = {"subject": "Physics", "question": "What  is 2+2?"}
    assert dm.question_content_key(data) == \
        mock_bank.content_hash("Physics", "What  is 2+2?")
    assert _content_hash("Physics", "What  is 2+2?") == \
        mock_bank.content_hash("Physics", "what is 2+2?")


# --- Jawab key kabhi client ko nahi + session ek sach ---

@pytest.mark.parametrize("payload", [
    {"subject": "Physics", "mode": "quick"},
    {"subject": "Physics", "mode": "coaching",
     "topic": "coaching_FIITJEE"},
    {"subject": "Physics", "mode": "pyq", "topic": "pyq_2024"},
    {"subject": "Chemistry", "mode": "full"},
])
def test_generate_quiz_never_sends_answer_key(client, db, payload):
    resp = client.post(
        "/api/v1/questions/generate-quiz", json=payload, headers=USER1
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["questions"]
    for q in body["questions"]:
        assert "answer_index" not in q
        assert "correctAnswer" not in q
        assert "explanation" not in q
    # Session mein bhi sirf answer_index (correctAnswer twin nahi).
    session = db.store["quizSessions"][body["sessionId"]]
    for stored in session["questions"]:
        assert "answer_index" in stored
        assert "correctAnswer" not in stored


def test_check_and_submit_derive_correct_answer(client, db):
    resp = client.post(
        "/api/v1/questions/generate-quiz",
        json={"subject": "Physics", "mode": "quick"}, headers=USER1,
    )
    body = resp.json()
    session = db.store["quizSessions"][body["sessionId"]]
    first = session["questions"][0]
    expected = first["options"][first["answer_index"]]

    check = client.post(
        "/api/v1/questions/quiz-check",
        json={"sessionId": body["sessionId"],
              "questionId": first["id"],
              "selectedIndex": first["answer_index"]},
        headers=USER1,
    )
    assert check.status_code == 200, check.text
    assert check.json()["correctAnswer"] == expected
    assert check.json()["isCorrect"] is True

    submit = client.post(
        "/api/v1/questions/quiz-submit",
        json={"sessionId": body["sessionId"], "answers": []},
        headers=USER1,
    )
    assert submit.status_code == 200, submit.text
    result = submit.json()["results"][0]
    assert result["correctAnswer"] == expected


def test_pool_import_record_has_no_twin_fields(db):
    from app.api.v1.endpoints import questions

    saved = questions.enrich_and_save_questions([{
        "subject": "Physics", "topic": "Optics",
        "question": "Twin check question?",
        "options": ["a", "b", "c", "d"], "answer_index": 2,
        "correctAnswer": "c", "hint": "h", "explanation": "e",
        "difficulty": "Medium",
    }])
    assert saved == 1
    (doc_id, record), = db.store["questions"].items()
    assert "id" not in record  # doc id hi id hai
    assert "correctAnswer" not in record  # sirf answer_index
    assert record["answer_index"] == 2
    assert record["contentHash"] == questions._content_hash(
        "Physics", "Twin check question?"
    )
    assert doc_id == f"q_{record['contentHash'][:32]}"


# --- Migration schema plans ---

def _migration():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "dedupe_migration",
        Path(__file__).resolve().parents[1]
        / "scripts" / "dedupe_migration.py",
    )
    dm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dm)
    return dm


def test_migration_stamps_review_status_on_legacy_rows():
    dm = _migration()
    base = {
        "subject": "Physics", "question": "Q?",
        "options": ["a", "b", "c", "d"], "answer_index": 1,
    }
    # Legacy manual row aaj serve hoti hai -> approved stamp,
    # serve hona waisa hi, bas approved query se.
    plan = dm.plan_question_cleanup({**base, "source": "manual"})
    assert plan["reviewStatus"] == "approved"
    # AI row bina approval quarantine mein hi rahegi.
    plan = dm.plan_question_cleanup({**base, "source": "ai_generated"})
    assert plan["reviewStatus"] == "pending_review"
    # Pehle se status hai toh kabhi downgrade nahi.
    plan = dm.plan_question_cleanup(
        {**base, "reviewStatus": "rejected",
         "contentHash": dm.question_content_key(base)}
    )
    assert "reviewStatus" not in plan
    # Duplicate id field aur purana galat-format hash saaf hota hai.
    plan = dm.plan_question_cleanup(
        {**base, "id": "q_x", "contentHash": "old-format-hash",
         "reviewStatus": "approved"}
    )
    assert plan["_delete"] == ["id"]
    assert plan["contentHash"] == dm.question_content_key(base)


def test_migration_bookmark_details_never_stripped():
    dm = _migration()
    details = {
        "questionId": "q1", "question": "Q?", "options": ["a", "b"],
        "correctAnswer": "a", "bookmarkedAtEpoch": 5,
    }
    # Canonical details object: koi plan nahi (strip nahi hota).
    assert dm.plan_bookmark_cleanup({"q1": details}) == {}
    # Legacy epoch shape: sirf epoch theek, details bache rehte hain.
    legacy = {**details, "bookmarkedAt": 123}
    del legacy["bookmarkedAtEpoch"]
    plan = dm.plan_bookmark_cleanup({"q1": legacy})
    assert plan["q1"]["bookmarkedAtEpoch"] == 123
    assert plan["q1"]["question"] == "Q?"
    assert "bookmarkedAt" not in plan["q1"]
