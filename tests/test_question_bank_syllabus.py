"""Question bank vs JEE Main 2026 syllabus (2026-12-27 expansion).

The bank grew from 29 to 162 served questions (exactly 3 for every
JEE Main 2026 syllabus unit), then the verified daily round of
2026-12-27, 2026-12-28, 2026-12-29, 2026-12-30, 2026-12-31, 2027-01-01 and 2027-01-02 daily rounds added 100 each: 862 served
(Physics 274, Chemistry 313,
  Maths 275), at least 3 per unit (20 Physics + 20 Chemistry + 14 Maths).
Topics removed from JEE Main but kept in JEE Advanced stay in the
file flagged ``jee-advanced-only`` and are never served.
"""

import collections

from app.services import mock_bank

DELETED_MAIN_CHAPTERS = {
    "States of Matter", "Solid State", "Surface Chemistry", "Hydrogen",
    "s-Block Elements", "Environmental Chemistry", "Polymers",
    "Chemistry in Everyday Life", "Communication Systems",
    "Mathematical Induction", "Mathematical Reasoning",
}


def test_bank_covers_every_syllabus_unit_with_at_least_three_questions():
    bank = mock_bank.load_bank()
    assert len(bank) == 862
    assert collections.Counter(q["subject"] for q in bank) == {
        "Physics": 274, "Chemistry": 313, "Maths": 275,
    }
    counts = collections.Counter((q["subject"], q["topic"]) for q in bank)
    for subject, units in mock_bank.SYLLABUS_UNITS.items():
        for unit in units:
            assert counts[(subject, unit)] >= 3, (subject, unit)
    assert len(counts) == 54


def test_no_deleted_chapter_is_served():
    topics = {q["topic"] for q in mock_bank.load_bank()}
    assert not (topics & DELETED_MAIN_CHAPTERS)
    all_units = {u for units in mock_bank.SYLLABUS_UNITS.values() for u in units}
    assert not (all_units & DELETED_MAIN_CHAPTERS)
    assert topics <= all_units


def test_advanced_only_questions_are_flagged_and_hidden():
    served_ids = {q["id"] for q in mock_bank.load_bank()}
    hidden = [q for q in mock_bank._load_all()
              if q.get("syllabus") == "jee-advanced-only"]
    # Carnot engine, radioactive decay chain, SF6 hydrolysis.
    assert {q["id"] for q in hidden} == {
        "2023_phy_3", "2024_phy_4", "2024_chem_4",
    }
    assert not ({q["id"] for q in hidden} & served_ids)
    # Still resolvable by id so pre-existing attempts can be scored.
    by_id = mock_bank.bank_by_id()
    assert all(q["id"] in by_id for q in hidden)


def test_bank_questions_are_well_formed_and_unique():
    bank = mock_bank._load_all()
    assert len({q["id"] for q in bank}) == len(bank)
    texts = [" ".join(q["question"].lower().split()) for q in bank]
    assert len(set(texts)) == len(texts)
    for q in bank:
        assert len(q["options"]) == 4
        assert len({o.strip() for o in q["options"]}) == 4
        assert q["correctAnswer"] in q["options"]
        assert q["hint"].strip() and q["explanation"].strip()


def test_pick_balanced_samples_per_subject():
    bank = mock_bank.load_bank()
    mock = mock_bank.pick_balanced(bank, 25)
    assert collections.Counter(q["subject"] for q in mock) == {
        "Physics": 25, "Chemistry": 25, "Maths": 25,
    }
    diagnostic = mock_bank.pick_balanced(bank, 10)
    assert collections.Counter(q["subject"] for q in diagnostic) == {
        "Physics": 10, "Chemistry": 10, "Maths": 10,
    }


def test_topics_endpoint_list_is_the_2026_syllabus():
    from app.api.v1.endpoints.questions import NTA_SYLLABUS

    assert NTA_SYLLABUS == mock_bank.SYLLABUS_UNITS
    assert {k: len(v) for k, v in NTA_SYLLABUS.items()} == {
        "Physics": 20, "Chemistry": 20, "Maths": 14,
    }
