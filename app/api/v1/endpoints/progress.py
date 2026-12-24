"""Progress analytics computed from the user's real Firestore data.

Reads ``quizResults`` (primary) / ``userProgress`` (fallback) for the
uid from the verified token — see ``app.services.analytics_service``
for the exact schemas. No hardcoded zeros: a user with no data gets an
explicit empty state (``has_data: False``, ``accuracy: None``).
"""

from fastapi import APIRouter, Depends, HTTPException

from app.core.auth import require_same_uid
from app.core.rate_limit import enforce_read_rate_limit
from app.services import analytics_service

router = APIRouter()


def _user_data(user_id: str, current_user: dict):
    uid = require_same_uid(current_user, user_id)
    try:
        return analytics_service.fetch_user_data(uid)
    except analytics_service.AnalyticsUnavailable:
        raise HTTPException(
            status_code=503,
            detail="Analytics data is temporarily unavailable. "
                   "Please try again later.",
        ) from None


@router.get("/overall/{user_id}")
def get_overall_progress(user_id: str, current_user: dict = Depends(enforce_read_rate_limit)):
    return {"status": "success",
            "data": analytics_service.overall(_user_data(user_id, current_user))}


@router.get("/weekly/{user_id}")
def get_weekly_progress(user_id: str, current_user: dict = Depends(enforce_read_rate_limit)):
    result = analytics_service.weekly(_user_data(user_id, current_user))
    return {
        "status": "success",
        "has_data": result["has_data"],
        "message": result["message"],
        "data": result["days"],
    }


@router.get("/topic-heatmap/{user_id}")
def get_topic_heatmap(user_id: str, current_user: dict = Depends(enforce_read_rate_limit)):
    result = analytics_service.topic_heatmap(_user_data(user_id, current_user))
    return {
        "status": "success",
        "has_data": result["has_data"],
        "message": result["message"],
        "data": result["topics"],
    }


@router.get("/subject/{user_id}")
def get_subject_progress(user_id: str, current_user: dict = Depends(enforce_read_rate_limit)):
    result = analytics_service.subject_progress(_user_data(user_id, current_user))
    # Back-compat: the old response had bare subject -> number keys.
    # They now carry the real accuracy, or null when there is no data
    # for that subject (never a fabricated 0). Full counts are under
    # "subjects".
    data = {
        subject: stats["accuracy"]
        for subject, stats in result["subjects"].items()
    }
    data["subjects"] = result["subjects"]
    data["has_data"] = result["has_data"]
    data["message"] = result["message"]
    return {"status": "success", "data": data}
