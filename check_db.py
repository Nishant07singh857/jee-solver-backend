"""Read-only database report: question counts by subject/review.

Credentials come only from the environment (see
app/core/firebase_init.py); nothing secret is printed. Exit 1 on
any failure so scripts/CI notice, 0 only on a real report.
"""

import sys


def _count(db, collection, field=None, value=None) -> int:
    query = db.collection(collection)
    if field is not None:
        query = query.where(field, "==", value)
    return query.count().get()[0][0].value


def main() -> int:
    from dotenv import load_dotenv

    load_dotenv()
    from firebase_admin import firestore

    from app.core.firebase_init import FirebaseConfigError, init_firebase

    try:
        init_firebase()
    except FirebaseConfigError as exc:
        print(f"Firebase configuration error: {exc}")
        return 1
    db = firestore.client()
    try:
        print("--- Database Report ---")
        print(f"TOTAL QUESTIONS: {_count(db, 'questions')}")
        for subject in ("Physics", "Chemistry", "Maths"):
            print(f"{subject}: {_count(db, 'questions', 'subject', subject)}")
        for status in ("approved", "pending_review", "rejected"):
            print(
                f"reviewStatus={status}: "
                f"{_count(db, 'questions', 'reviewStatus', status)}"
            )
    except Exception as exc:
        print(f"Error fetching data: {type(exc).__name__}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
