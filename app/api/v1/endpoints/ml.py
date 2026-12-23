"""Performance analysis from the user's real Firestore data.

Despite the historical ``/ml`` name there is no trained model in this
codebase, so these endpoints report descriptive statistics computed
from ``quizResults`` / ``userProgress`` (see
``app.services.analytics_service``) and say so plainly:
``predicted_score`` / ``predicted_rank_range`` are ``null`` rather than
invented numbers, and a user with no data gets an explicit empty state.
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
            detail="Performance data is temporarily unavailable. "
                   "Please try again later.",
        ) from None


@router.get("/performance-analysis/{user_id}")
def get_performance_analysis(user_id: str, current_user: dict = Depends(enforce_read_rate_limit)):
    return {
        "success": True,
        "data": analytics_service.performance_analysis(
            _user_data(user_id, current_user)
        ),
    }


@router.get("/recommendations/{user_id}")
def get_recommendations(user_id: str, current_user: dict = Depends(enforce_read_rate_limit)):
    result = analytics_service.recommendations(_user_data(user_id, current_user))
    return {
        "status": "success",
        "has_data": result["has_data"],
        "message": result["message"],
        "weak_areas": result["weak_areas"],
        "data": result["recommendations"],
    }
