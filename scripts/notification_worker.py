"""Notification outbox worker (sweep: retry worker now exists).

Run on a schedule the operator chooses (cron / Cloud Scheduler /
systemd timer), e.g. every 15 minutes:

    python scripts/notification_worker.py --once
    python scripts/notification_worker.py --once --reminders
    python scripts/notification_worker.py --once --weekly

- Default pass: retry_pending_notifications (claim-lease protected,
  oldest first, backoff + attempt cap respected).
- --reminders: create today's study reminders for opted-in users
  who were not active today (idempotent per user per day).
- --weekly: create this ISO week's report notifications for
  opted-in users (idempotent per user per week).

Without an email/push provider adapter, delivery stays honestly
``not_configured`` in the outbox; in-app notifications still work.
Credentials come from the environment only (firebase_init).
"""

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv

load_dotenv()

from firebase_admin import firestore

from app.core.firebase_init import FirebaseConfigError, init_firebase
from app.services.notification_service import (
    create_study_reminders,
    create_weekly_reports,
    retry_pending_notifications,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("notification_worker")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true",
                        help="run one pass and exit (required)")
    parser.add_argument("--reminders", action="store_true",
                        help="also create today's study reminders")
    parser.add_argument("--weekly", action="store_true",
                        help="also create this week's report notifications")
    parser.add_argument("--limit", type=int, default=50)
    args = parser.parse_args()
    if not args.once:
        parser.error("--once is required (schedule this script externally)")
    try:
        init_firebase()
    except FirebaseConfigError as exc:
        logger.error("Firebase configuration error: %s", exc)
        return 1
    db = firestore.client()
    if args.reminders:
        logger.info("study reminders: %s", create_study_reminders(db))
    if args.weekly:
        logger.info("weekly reports: %s", create_weekly_reports(db))
    logger.info(
        "retry pass: %s",
        retry_pending_notifications(db, limit=args.limit),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
