"""Notifications (Guide Layer 20): sahi event, sahi channel, spam nahi.

Channel policy (product decision, enforced here -- callers cannot
override it into spam):

- Achievement events (battle win/result, streak milestone, mock
  complete) are in-app always, push only when ``pushReminders`` is
  on, and NEVER email. Emailing every battle/mock would be spam.
- Study reminders use email (``emailReminders``) and/or push
  (``pushReminders``); if both are off the event is skipped
  entirely -- an in-app reminder seen only after opening the app is
  useless, and the user said no.
- Weekly report is gated by ``weeklyReport`` (off = no event at
  all, the unsubscribe), delivered by email, plus push only when
  ``pushReminders`` is also on.

Defaults: email/push/weekly are opt-IN (sweep M15 consent): a user
who never chose gets in-app notifications only, never email/push.
The user opts in via Profile -> Notification preferences, and every
creation re-reads the stored preferences, so opting out takes
effect on the next event.

Outbox pattern: the notification record is written FIRST (that is
what the in-app bell reads), with a per-channel delivery status.
Email/push delivery is then attempted through an env-gated adapter.
There is no email/push provider configured for this deployment, so
without ``NOTIFICATION_EMAIL_PROVIDER`` / ``NOTIFICATION_PUSH_PROVIDER``
the adapter is an honest no-op: status ``not_configured``, a log
line, and never a fake "sent". The record stays in the outbox, so
when a provider is wired in, ``retry_pending_notifications`` can
deliver the backlog instead of the notification being lost.

Idempotency: callers pass a stable ``idempotency_key`` per real
event (e.g. ``battle:<battleId>``, ``mock:<attemptId>``); the
document id is derived from uid + key, and creation is a
transactional check-and-set, so a retried request / double submit
can never create a duplicate notification.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta, timezone
import os
import time
import uuid
from typing import Optional

from firebase_admin import firestore
from app.core.firestore_txn import txn_get

logger = logging.getLogger(__name__)

DEFAULT_PREFERENCES = {
    "emailReminders": False,
    "pushReminders": False,
    "weeklyReport": False,
}
# Records carry cleanupExpiresAt for an optional Firestore TTL
# policy (genuine 180-day retention; expiresAt is the twin).
NOTIFICATION_TTL_SECONDS = 180 * 24 * 3600

# event_type -> category. Categories drive the channel policy above.
EVENT_CATEGORIES = {
    "battle_win": "achievement",
    "battle_result": "achievement",
    "streak_milestone": "achievement",
    "mock_complete": "achievement",
    "study_reminder": "reminder",
    "weekly_report": "weekly",
}

MAX_TITLE_LENGTH = 120
MAX_BODY_LENGTH = 300
MAX_DELIVERY_ATTEMPTS = 5
# Backoff before a failed delivery may be retried (seconds, by attempt).
_RETRY_BACKOFF_SECONDS = (60, 300, 900, 3600, 21600)

_PROVIDER_ENV = {
    "email": "NOTIFICATION_EMAIL_PROVIDER",
    "push": "NOTIFICATION_PUSH_PROVIDER",
}


def normalize_preferences(raw) -> dict:
    """Stored value -> complete preferences dict.

    Missing/malformed stored values fall back to the defaults; only
    a real stored boolean can turn a channel off (a junk string in
    the doc must not silently unsubscribe or subscribe anyone).
    """
    prefs = dict(DEFAULT_PREFERENCES)
    if isinstance(raw, dict):
        for key in prefs:
            if isinstance(raw.get(key), bool):
                prefs[key] = raw[key]
    return prefs


def get_preferences(db, uid: str) -> dict:
    # Field mask (DB-06): preferences only, not the whole user doc.
    doc = db.collection("users").document(uid).get(
        field_paths=["notificationPreferences"]
    )
    data = (doc.to_dict() or {}) if doc.exists else {}
    return normalize_preferences(data.get("notificationPreferences"))


def _channels_for(event_type: str, prefs: dict, push: bool) -> Optional[dict]:
    """Intended external channels, or None if the event is opted out."""
    category = EVENT_CATEGORIES[event_type]
    if category == "achievement":
        return {"email": False, "push": bool(push and prefs["pushReminders"])}
    if category == "reminder":
        channels = {
            "email": bool(prefs["emailReminders"]),
            "push": bool(push and prefs["pushReminders"]),
        }
        return channels if any(channels.values()) else None
    # weekly
    if not prefs["weeklyReport"]:
        return None
    return {"email": True, "push": bool(push and prefs["pushReminders"])}


def _channel_state(intended: bool) -> dict:
    return {
        "status": "pending" if intended else "skipped",
        "attempts": 0,
        "lastError": None,
        "nextRetryAtEpoch": None,
        "sentAtEpoch": None,
    }


def _delivery_status(channels: dict) -> str:
    statuses = [c["status"] for c in channels.values()]
    if "failed" in statuses:
        return "failed"
    if "pending" in statuses:
        return "pending"
    if "not_configured" in statuses:
        return "not_configured"
    if "sent" in statuses:
        return "sent"
    return "in_app_only"


def _attempt_delivery(db, notification_id: str, record: dict) -> dict:
    """Try the env-gated email/push adapters for one outbox record.

    No provider configured -> ``not_configured`` + log, never "sent".
    A provider name configured but with no adapter implemented yet
    (the current state for every value) -> ``failed`` with
    ``provider_not_implemented`` and a backoff, so the record is
    visibly stuck rather than silently dropped, and the retry
    worker picks it up once a real adapter lands.
    """
    channels = {k: dict(v) for k, v in record["channels"].items()}
    now = int(time.time())
    changed = False
    for channel, state in channels.items():
        if state["status"] not in ("pending", "failed", "not_configured"):
            continue
        if state["attempts"] >= MAX_DELIVERY_ATTEMPTS:
            continue
        provider = os.getenv(_PROVIDER_ENV[channel], "").strip()
        if not provider:
            if state["status"] != "not_configured":
                state["status"] = "not_configured"
                changed = True
            logger.info(
                "notification %s: %s delivery skipped, no provider "
                "configured (%s unset); record kept in outbox",
                notification_id, channel, _PROVIDER_ENV[channel],
            )
            continue
        # A provider is named but no adapter is implemented in this
        # codebase yet. Count the attempt, back off, stay honest.
        state["attempts"] += 1
        state["status"] = "failed"
        state["lastError"] = "provider_not_implemented"
        backoff = _RETRY_BACKOFF_SECONDS[
            min(state["attempts"] - 1, len(_RETRY_BACKOFF_SECONDS) - 1)
        ]
        state["nextRetryAtEpoch"] = now + backoff
        changed = True
        logger.error(
            "notification %s: %s provider %r configured but no adapter "
            "is implemented; will retry after backoff",
            notification_id, channel, provider,
        )
    if changed:
        record = {**record, "channels": channels}
        record["deliveryStatus"] = _delivery_status(channels)
        db.collection("notifications").document(notification_id).set(
            {
                "channels": channels,
                "deliveryStatus": record["deliveryStatus"],
            },
            merge=True,
        )
    return record


def create_notification(
    db,
    uid: str,
    event_type: str,
    title: str,
    body: str,
    *,
    idempotency_key: Optional[str] = None,
    link: Optional[str] = None,
    push: bool = True,
) -> dict:
    """Create one in-app notification (+ outbox record) for ``uid``.

    Returns ``{"created": bool, "skipped": bool, "id": str|None,
    "deliveryStatus": str|None}``. ``push=False`` keeps an
    achievement in-app only (e.g. the losing side of a battle --
    no push rubbing it in). Raises ValueError on an unknown event
    type or oversized text: callers are server code, and a bad call
    is a bug that should be loud in logs, not a user-facing error.
    """
    if event_type not in EVENT_CATEGORIES:
        raise ValueError(f"unknown notification event type: {event_type!r}")
    if not uid or not isinstance(uid, str) or len(uid) > 128:
        raise ValueError("invalid uid")
    title = (title or "").strip()
    body = (body or "").strip()
    if not title or len(title) > MAX_TITLE_LENGTH:
        raise ValueError("invalid notification title")
    if not body or len(body) > MAX_BODY_LENGTH:
        raise ValueError("invalid notification body")
    if link is not None and (
        not link.startswith("/")
        or link.startswith("//")
        or "\\" in link
        or "%5c" in link.lower()
        or any(ord(c) < 32 for c in link)
        or len(link) > 200
    ):
        raise ValueError("notification link must be an internal path")
    if idempotency_key is not None and (
        not idempotency_key or len(idempotency_key) > 200
    ):
        raise ValueError("invalid idempotency key")

    prefs = get_preferences(db, uid)
    intended = _channels_for(event_type, prefs, push)
    if intended is None:
        logger.info(
            "notification skipped type=%s: preferences off", event_type
        )
        return {"created": False, "skipped": True, "id": None,
                "deliveryStatus": None}

    if idempotency_key:
        digest = hashlib.sha256(
            f"{uid}:{idempotency_key}".encode("utf-8")
        ).hexdigest()
        notification_id = f"n_{digest[:40]}"
    else:
        notification_id = f"n_{uuid.uuid4().hex}"
    ref = db.collection("notifications").document(notification_id)
    channels = {name: _channel_state(on) for name, on in intended.items()}
    record = {
        "uid": uid,
        "type": event_type,
        "title": title,
        "body": body,
        "link": link,
        "read": False,
        "readAtEpoch": None,
        "createdAtEpoch": int(time.time()),
        "expiresAt": datetime.now(timezone.utc) + timedelta(seconds=NOTIFICATION_TTL_SECONDS),
        "cleanupExpiresAt": datetime.now(timezone.utc) + timedelta(seconds=NOTIFICATION_TTL_SECONDS),
        "idempotencyKey": idempotency_key,
        "channels": channels,
        "deliveryStatus": _delivery_status(channels),
    }

    @firestore.transactional
    def _create(transaction):
        existing = txn_get(transaction, ref)
        if existing.exists:
            return existing.to_dict() or {}
        transaction.set(ref, record)
        return None

    existing = _create(db.transaction())
    if existing is not None:
        # Duplicate event (retry / double submit): the original
        # record -- including its read state and delivery status --
        # stands. No second notification, no second delivery attempt.
        return {
            "created": False,
            "skipped": False,
            "id": notification_id,
            "deliveryStatus": existing.get("deliveryStatus"),
        }
    record = _attempt_delivery(db, notification_id, record)
    return {
        "created": True,
        "skipped": False,
        "id": notification_id,
        "deliveryStatus": record["deliveryStatus"],
    }


def notify_safely(db, uid: str, event_type: str, title: str, body: str,
                  **kwargs) -> None:
    """Best-effort wrapper for request handlers.

    A notification failure must never fail the battle/mock/streak
    request that triggered it; it is logged instead. The event's
    idempotency key means a later repeat of the triggering call can
    still create the notification exactly once.
    """
    try:
        create_notification(db, uid, event_type, title, body, **kwargs)
    except Exception:
        logger.exception(
            "notification creation failed type=%s", event_type
        )


def retry_pending_notifications(db, limit: int = 50) -> dict:
    """Outbox retry pass, run by scripts/notification_worker.py.

    Oldest first (createdAtEpoch ASC) so old records cannot starve
    behind new ones, and each record is claimed with a lease
    (claimUntilEpoch + claimToken, transactional check-and-set) so
    concurrent workers cannot double-send (sweep M15). Respects the
    per-channel backoff and attempt cap. Without a provider this
    leaves statuses honest (not_configured).
    """
    limit = max(1, min(int(limit), 200))
    now = int(time.time())
    candidates = {}
    for status in ("pending", "failed", "not_configured"):
        for snap in (
            db.collection("notifications")
            .where("deliveryStatus", "==", status)
            .order_by("createdAtEpoch")
            .limit(limit)
            .stream()
        ):
            candidates[snap.id] = snap.to_dict() or {}
    ordered = sorted(
        candidates.items(),
        key=lambda kv: kv[1].get("createdAtEpoch") or 0,
    )[:limit]
    retried = 0
    for notification_id, record in ordered:
        channels = record.get("channels") or {}
        due = any(
            state.get("status") in ("pending", "failed", "not_configured")
            and state.get("attempts", 0) < MAX_DELIVERY_ATTEMPTS
            and (state.get("nextRetryAtEpoch") or 0) <= now
            for state in channels.values()
            if isinstance(state, dict)
        )
        if not due:
            continue
        # Claim lease: only the worker that wins this transaction
        # attempts delivery for this record.
        ref = db.collection("notifications").document(notification_id)
        claim_token = uuid.uuid4().hex

        @firestore.transactional
        def _claim(transaction, ref=ref, token=claim_token):
            doc = txn_get(transaction, ref)
            data = (doc.to_dict() or {}) if doc.exists else {}
            if not doc.exists:
                return None
            claim_until = data.get("claimUntilEpoch") or 0
            if isinstance(claim_until, (int, float)) and claim_until > now:
                return None  # another worker holds the lease
            transaction.set(
                ref,
                {"claimUntilEpoch": now + 300, "claimToken": token},
                merge=True,
            )
            return data

        claimed = _claim(db.transaction())
        if claimed is None:
            continue
        try:
            _attempt_delivery(db, notification_id, claimed)
        finally:
            ref.set(
                {"claimUntilEpoch": None, "claimToken": None}, merge=True
            )
        retried += 1
    return {"examined": len(candidates), "retried": retried}


USER_SCAN_PAGE_SIZE = 500


def _scan_users(db, limit=None):
    """Yield user snapshots, doc-id ordered + cursor-paged (DB-07).

    The old unordered ``limit(200)`` scan meant every user past
    the first window silently never got reminders/weekly reports.
    ``limit=None`` (the worker default) scans everyone in pages;
    an explicit limit caps how many users are examined.
    Projection: only the fields the creators check (DB-06);
    create_notification re-reads preferences itself.
    """
    examined = 0
    cursor = None
    while limit is None or examined < limit:
        page_size = USER_SCAN_PAGE_SIZE
        if limit is not None:
            page_size = min(page_size, limit - examined)
        query = (
            db.collection("users")
            .order_by("__name__")
            .select(["lastActiveDate", "notificationPreferences"])
            .limit(page_size)
        )
        if cursor is not None:
            query = query.start_after(cursor)
        docs = list(query.stream())
        if not docs:
            return
        cursor = docs[-1]
        for doc in docs:
            examined += 1
            yield doc
        if len(docs) < page_size:
            return


def create_study_reminders(db, limit=None, now=None) -> dict:
    """Daily study-reminder creator (features sweep: it did not exist).

    Doc-id ordered, cursor-paged scan of ALL users by default
    (DB-07; pass ``limit`` to cap examined users); a reminder is
    created only for users who opted in (email/push), were not
    active today (UTC date on lastActiveDate), and have not
    already had today's reminder (idempotency key per user per
    day). Run by the worker script on a schedule the operator
    chooses -- this function alone sends nothing without a
    provider (outbox stays honest).
    """
    now_dt = now or datetime.now(timezone.utc)
    today = now_dt.date().isoformat()
    examined = created = 0
    for snap in _scan_users(db, limit):
        examined += 1
        data = snap.to_dict() or {}
        if data.get("lastActiveDate") == today:
            continue
        result = create_notification(
            db, snap.id, "study_reminder",
            "Time to study",
            "A short practice session today keeps your streak and "
            "concepts fresh.",
            idempotency_key=f"study_reminder:{today}",
            link="/practice",
        )
        if result.get("created"):
            created += 1
    return {"examined": examined, "created": created}


def create_weekly_reports(db, limit=None, now=None) -> dict:
    """Weekly-report creator; opt-in only, one per user per ISO week.

    Same paged full scan as reminders (DB-07).
    """
    now_dt = now or datetime.now(timezone.utc)
    iso = now_dt.isocalendar()
    week_key = f"{iso[0]}-W{iso[1]:02d}"
    examined = created = 0
    for snap in _scan_users(db, limit):
        examined += 1
        result = create_notification(
            db, snap.id, "weekly_report",
            "Your weekly JEE report",
            "Open your progress page to see this week's accuracy, "
            "weak topics and streak.",
            idempotency_key=f"weekly_report:{week_key}",
            link="/progress",
        )
        if result.get("created"):
            created += 1
    return {"examined": examined, "created": created}
