"""Shared Firestore transaction read helper.

Real Firestore ``Transaction.get(ref)`` returns a *generator* that
yields one snapshot -- unlike ``DocumentReference.get()``, which
returns the snapshot directly. Treating the generator as a snapshot
(``doc.exists``) raised ``AttributeError: 'generator' object has no
attribute 'exists'`` in production on every transactional read
(mock/battle/assessment/store/session/streak all 500'd, 2026-12-25).

Every transactional read in this codebase goes through
:func:`txn_get` so the unwrap lives in exactly one place.
"""


def txn_get(transaction, ref):
    """Read one document inside ``transaction``; return its snapshot.

    Accepts the real SDK's generator result. A plain snapshot result
    is also returned as-is, so test doubles that mimic
    ``DocumentReference.get()`` keep working -- but the suite's fake
    yields like the real SDK (tests/conftest.py), so the generator
    path is the one under test.
    """
    result = transaction.get(ref)
    if hasattr(result, "exists"):
        return result
    for snapshot in result:
        return snapshot
    raise RuntimeError(
        "Firestore transaction.get() yielded no snapshot for a "
        "single-document read"
    )
