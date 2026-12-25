"""Notification preferences + in-app notifications (Guide Layer 20).

Contract (coordinator-fixed):
  GET  /api/v1/users/notification-preferences
  PUT  /api/v1/users/notification-preferences
       {emailReminders, pushReminders, weeklyReport} -- strict bools,
       stored as ``notificationPreferences`` on the caller's own user
       doc (uid always from the verified token).
  GET  /api/v1/users/notifications?limit=20   (own only, newest first)
  POST /api/v1/users/notifications/{id}/read  (own only)

The ``notifications`` collection is server-only in firestore.rules;
clients only ever see their own records through these endpoints.
Someone else's notification id and a nonexistent id both answer
404, so ids cannot be probed.
"""

import logging
import re
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from firebase_admin import firestore
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.core.auth import require_same_uid
from app.core.rate_limit import (
    enforce_read_rate_limit,
    enforce_write_rate_limit,
)
from app.services.notification_service import normalize_preferences
from app.core.firestore_txn import txn_get

logger = logging.getLogger(__name__)

router = APIRouter()

_NOTIFICATION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
MAX_LIST_LIMIT = 50
# Unread badge count is capped: past this the UI shows "99+".
UNREAD_COUNT_CAP = 100


class NotificationPreferencesUpdate(BaseModel):
    # Strict: unknown fields and non-boolean values ("yes", 1) are
    # 422, never silently coerced into an unsubscribe/subscribe.
    model_config = ConfigDict(extra="forbid")

    uid: Optional[str] = Field(default=None, max_length=128)
    emailReminders: Optional[StrictBool] = None
    pushReminders: Optional[StrictBool] = None
    weeklyReport: Optional[StrictBool] = None


def _public_notification(notification_id: str, data: dict) -> dict:
    channels = data.get("channels") if isinstance(data.get("channels"), dict) else {}
    return {
        "id": notification_id,
        "type": data.get("type"),
        "title": data.get("title"),
        "body": data.get("body"),
        "link": data.get("link"),
        "read": data.get("read") is True,
        "createdAtEpoch": data.get("createdAtEpoch"),
        # Honest delivery state: "not_configured" means email/push
        # has no provider yet -- the UI must not claim it was sent.
        "deliveryStatus": data.get("deliveryStatus"),
        "channels": {
            name: (state.get("status") if isinstance(state, dict) else None)
            for name, state in channels.items()
        },
    }


@router.get("/notification-preferences")
def get_notification_preferences(
    current_user: dict = Depends(enforce_read_rate_limit),
):
    uid = current_user["uid"]
    try:
        db = firestore.client()
        doc = db.collection("users").document(uid).get()
        data = (doc.to_dict() or {}) if doc.exists else {}
        return {
            "success": True,
            "preferences": normalize_preferences(
                data.get("notificationPreferences")
            ),
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("get notification preferences failed")
        raise HTTPException(
            status_code=500,
            detail="Could not load notification preferences. Please try again later.",
        )


@router.put("/notification-preferences")
def put_notification_preferences(
    request: NotificationPreferencesUpdate,
    current_user: dict = Depends(enforce_write_rate_limit),
):
    uid = require_same_uid(current_user, request.uid)
    updates = {
        key: getattr(request, key)
        for key in ("emailReminders", "pushReminders", "weeklyReport")
        if getattr(request, key) is not None
    }
    if not updates:
        raise HTTPException(
            status_code=400,
            detail=(
                "Send at least one of emailReminders, pushReminders, "
                "weeklyReport."
            ),
        )
    try:
        db = firestore.client()
        user_ref = db.collection("users").document(uid)

        @firestore.transactional
        def work(transaction):
            doc = txn_get(transaction, user_ref)
            data = (doc.to_dict() or {}) if doc.exists else {}
            preferences = normalize_preferences(
                data.get("notificationPreferences")
            )
            preferences.update(updates)
            transaction.set(
                user_ref,
                {"notificationPreferences": preferences},
                merge=True,
            )
            return preferences

        preferences = work(db.transaction())
        return {"success": True, "preferences": preferences}
    except HTTPException:
        raise
    except Exception:
        logger.exception("put notification preferences failed")
        raise HTTPException(
            status_code=500,
            detail="Could not save notification preferences. Please try again later.",
        )



def _unread_count(query) -> int:
    """Exact unread count via aggregation, capped fallback.

    Count aggregation avoids streaming up to UNREAD_COUNT_CAP
    whole docs for a badge number (DB-06); the fallback (fake /
    older SDK) keeps the explicit cap the UI renders as "99+".
    """
    count_method = getattr(query, "count", None)
    if callable(count_method):
        try:
            result = count_method().get()
            first = result[0]
            if isinstance(first, (list, tuple)):
                first = first[0]
            return int(getattr(first, "value", first))
        except Exception:
            logger.exception("unread count aggregation failed")
    return sum(
        1 for _ in query.select(["read"])
        .limit(UNREAD_COUNT_CAP).stream()
    )


@router.get("/notifications")
def list_notifications(
    limit: int = Query(default=20, ge=1, le=MAX_LIST_LIMIT),
    cursor: Optional[int] = Query(default=None, ge=0),
    current_user: dict = Depends(enforce_read_rate_limit),
):
    uid = current_user["uid"]
    try:
        db = firestore.client()
        # Composite index (uid ASC, createdAtEpoch DESC) declared in
        # firestore.indexes.json. Cursor pagination (M15): pass the
        # previous page's nextCursor (a createdAtEpoch) to get older
        # items; one extra row detects whether another page exists.
        query = (
            db.collection("notifications")
            .where("uid", "==", uid)
            .order_by("createdAtEpoch", direction=firestore.Query.DESCENDING)
            # Projection (DB-06): outbox internals (claim lease,
            # idempotency key, expiry) never leave Firestore.
            .select([
                "type", "title", "body", "link", "read",
                "createdAtEpoch", "deliveryStatus", "channels",
            ])
        )
        if cursor is not None:
            query = query.where("createdAtEpoch", "<", cursor)
        snaps = list(query.limit(limit + 1).stream())
        has_more = len(snaps) > limit
        snaps = snaps[:limit]
        items = [
            _public_notification(snap.id, snap.to_dict() or {})
            for snap in snaps
        ]
        next_cursor = (
            items[-1]["createdAtEpoch"]
            if has_more and items
            and isinstance(items[-1].get("createdAtEpoch"), int)
            else None
        )
        unread_query = (
            db.collection("notifications")
            .where("uid", "==", uid)
            .where("read", "==", False)
        )
        unread_count = _unread_count(unread_query)
        return {
            "success": True,
            "notifications": items,
            "unreadCount": unread_count,
            "nextCursor": next_cursor,
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("list notifications failed")
        raise HTTPException(
            status_code=500,
            detail="Could not load notifications. Please try again later.",
        )


@router.post("/notifications/read-all")
def mark_all_notifications_read(
    current_user: dict = Depends(enforce_write_rate_limit),
):
    """Mark own unread notifications read (bounded batch of 100)."""
    uid = current_user["uid"]
    try:
        db = firestore.client()
        snaps = list(
            db.collection("notifications")
            .where("uid", "==", uid)
            .where("read", "==", False)
            .order_by("__name__")
            .select(["read"])
            .limit(100)
            .stream()
        )
        now = int(time.time())
        # One WriteBatch (DB-17): 100 separate sets could half-
        # apply; a batch is atomic within the 500-op limit.
        batch = db.batch()
        for snap in snaps:
            batch.set(
                db.collection("notifications").document(snap.id),
                {"read": True, "readAtEpoch": now},
                merge=True,
            )
        batch.commit()
        return {"success": True, "markedRead": len(snaps)}
    except HTTPException:
        raise
    except Exception:
        logger.exception("mark all notifications read failed")
        raise HTTPException(
            status_code=500,
            detail="Could not mark notifications read. Please try again later.",
        )


@router.post("/notifications/{notification_id}/read")
def mark_notification_read(
    notification_id: str,
    current_user: dict = Depends(enforce_write_rate_limit),
):
    uid = current_user["uid"]
    if not _NOTIFICATION_ID_RE.match(notification_id):
        raise HTTPException(status_code=404, detail="Notification not found.")
    try:
        db = firestore.client()
        ref = db.collection("notifications").document(notification_id)

        @firestore.transactional
        def work(transaction):
            doc = txn_get(transaction, ref)
            data = (doc.to_dict() or {}) if doc.exists else {}
            # Missing and someone else's look identical: 404.
            if not doc.exists or data.get("uid") != uid:
                raise HTTPException(
                    status_code=404, detail="Notification not found."
                )
            if data.get("read") is True:
                return {"success": True, "id": notification_id,
                        "read": True, "alreadyRead": True}
            transaction.set(
                ref,
                {"read": True, "readAtEpoch": int(time.time())},
                merge=True,
            )
            return {"success": True, "id": notification_id,
                    "read": True, "alreadyRead": False}

        return work(db.transaction())
    except HTTPException:
        raise
    except Exception:
        logger.exception("mark notification read failed")
        raise HTTPException(
            status_code=500,
            detail="Could not mark the notification as read. Please try again later.",
        )
