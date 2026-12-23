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

Defaults: all three preferences default ON (reminders and the weekly
report are the point of the feature); the user can turn each off in
Profile -> Notification preferences, and every creation re-reads the
stored preferences, so opting out takes effect on the next event.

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
import os
import time
import uuid
from typing import Optional

from firebase_admin import firestore

logger = logging.getLogger(__name__)

DEFAULT_PREFERENCES = {
    "emailReminders": True,
    "pushReminders": True,
    "weeklyReport": True,
}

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
    doc = db.collection("users").document(uid).get()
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
        not link.startswith("/") or link.startswith("//") or len(link) > 200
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
            "notification skipped for uid=%s type=%s: preferences off",
            uid, event_type,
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
        "idempotencyKey": idempotency_key,
        "channels": channels,
        "deliveryStatus": _delivery_status(channels),
    }

    @firestore.transactional
    def _create(transaction):
        existing = transaction.get(ref)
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
            "notification creation failed uid=%s type=%s", uid, event_type
        )


def retry_pending_notifications(db, limit: int = 50) -> dict:
    """Outbox retry pass for a future worker/cron (none runs yet).

    Picks up records whose delivery is ``pending``/``failed`` (and
    ``not_configured`` once a provider env appears), respects the
    per-channel backoff and attempt cap, and re-runs the adapter.
    Without a provider this is a no-op that leaves statuses honest.
    """
    limit = max(1, min(int(limit), 200))
    now = int(time.time())
    candidates = {}
    for status in ("pending", "failed", "not_configured"):
        for snap in (
            db.collection("notifications")
            .where("deliveryStatus", "==", status)
            .limit(limit)
            .stream()
        ):
            candidates[snap.id] = snap.to_dict() or {}
    retried = 0
    for notification_id, record in list(candidates.items())[:limit]:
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
        _attempt_delivery(db, notification_id, record)
        retried += 1
    return {"examined": len(candidates), "retried": retried}
