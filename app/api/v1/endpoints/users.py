import copy
import logging
import os
import re
import random
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from firebase_admin import firestore
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from app.core.ai_memory import (
    build_memory_merge_prompt,
    fallback_memory,
    sanitize_memory_output,
    sanitize_untrusted_text,
)
from app.core.auth import require_same_uid
from app.core.cache import cache_get, cache_invalidate, cache_set, ttl_from_env
from app.core.ai_client import AINotConfigured, generate_text
from app.core.rate_limit import (
    enforce_llm_rate_limit,
    enforce_read_rate_limit,
    enforce_write_rate_limit,
)
from app.services.coin_migration import (
    MAX_BALANCE,
    _bounded_int,
    merged_balance,
    plan_legacy_coin_migration,
)
from app.services.battle_service import (
    QUESTION_SECONDS,
    WAITING_TTL_SECONDS,
    advance_due,
    is_correct_index,
    pick_battle_questions,
    score_answer,
)
from app.services.mock_bank import (
    bank_by_id, load_bank, pick_balanced, public_question,
)
from app.services.notification_service import notify_safely
from app.core.request_context import current_request_id
from app.core.firestore_txn import txn_get

logger = logging.getLogger(__name__)

router = APIRouter()

# --- Server-side coin economy (P1, SEC-14; P2 mock/store/migration) ---
# The client never decides how many coins it gets. It may only name an
# allowlisted reason; the amount is defined here on the server and must
# match the frontend's battle rewards (frontend/pages/battle.js:
# win=50, tie=25, loss/participation=10). A client-sent ``amount`` is
# accepted only as a consistency check and is otherwise ignored.
COIN_REWARDS = {
    "battle_win": 50,
    "battle_tie": 25,
    "battle_loss": 10,
}
# Legacy generic reason (older clients / default): the amount must be
# exactly one of the real battle rewards, never an arbitrary number.
LEGACY_BATTLE_AMOUNTS = frozenset(COIN_REWARDS.values())
MAX_STREAK = 36_500

# Guide L4/L21 anti-farming: alt accounts battling each other must not
# mint unbounded coins. Battle coin awards are capped per user per UTC
# day (env-tunable); wins still count, only the coin award truncates.
def _daily_battle_award(user_data: dict, award: int, now: int):
    try:
        cap = max(0, int(os.getenv("BATTLE_DAILY_COIN_CAP", "300")))
    except (TypeError, ValueError):
        cap = 300
    today = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
    earned_today = user_data.get("battleCoinsToday", 0) if user_data.get("battleCoinsDate") == today else 0
    try:
        earned_today = max(0, int(earned_today))
    except (TypeError, ValueError):
        earned_today = 0
    allowed = max(0, min(award, cap - earned_today))
    return allowed, {"battleCoinsDate": today, "battleCoinsToday": earned_today + allowed}


# Store catalog: prices AND availability live ONLY here. The client
# sends an item_id; any client-sent price/cost is ignored, so a
# tampered client cannot buy a 5000-coin item for 1 coin.
#
# Availability is honest (P2): an item is "available" only when the
# feature it unlocks actually works and is enforced server-side.
# - avatar_*: enforced by POST /users/profile/avatar (403 unless
#   unlocked; the chosen avatar is stored server-side).
# - premium_rag: mentor context-size enforcement is wired (mentor.py),
#   but the RAG index is not in the repo/deployment, so premium would
#   currently change nothing a user can see -> "coming_soon", purchase
#   refused with 409 and no charge, until the owner deploys the index
#   and flips status here.
# - hard_mock: there is no separate harder question set (the bank
#   is one JEE Main 2026 set, see app/services/mock_bank.py), so an
#   "Advanced Mock"
#   unlock would be selling a label -> "coming_soon", purchase refused
#   with 409 and no charge. The enforcement gate already exists in
#   POST /users/mock/start (difficulty="advanced" requires the unlock)
#   for when a real advanced set lands.
# Users who unlocked a coming_soon item before P2 keep it in
# unlocked_items and it will work when the item becomes available;
# no new sale of an unusable unlock happens.
STORE_CATALOG = {
    "avatar_ninja": {
        "price": 500,
        "name": "Ninja Avatar",
        "description": "Unlock the exclusive Ninja profile avatar.",
        "status": "available",
        "kind": "avatar",
    },
    "avatar_einstein": {
        "price": 1000,
        "name": "Einstein Avatar",
        "description": "Unlock the genius scientist profile avatar.",
        "status": "available",
        "kind": "avatar",
    },
    "premium_rag": {
        "price": 2000,
        "name": "Premium RAG Search",
        "description": (
            "Boost your JARVIS Mentor textbook context. Coming soon: "
            "the textbook search index is not deployed yet."
        ),
        "status": "coming_soon",
        "kind": "feature",
    },
    "hard_mock": {
        "price": 5000,
        "name": "Advanced Mock Test",
        "description": (
            "Unlock the Advanced mock test. Coming soon: the advanced "
            "question set is not ready yet."
        ),
        "status": "coming_soon",
        "kind": "feature",
    },
}

# Mock-test coin rule, server-defined (the old frontend rule in
# mock-results.js: 50 for attempting + 2 per correct answer). Since P2
# the score itself is also server-computed (mock/start + mock/submit),
# and coins are awarded for at most one submitted mock per user per
# UTC day -- otherwise start+submit-empty could farm the base 50
# forever. Later same-day attempts are still scored, they just award
# 0 coins (coinAwardEligible=false in the response).
MOCK_BASE_COINS = 50
MOCK_COINS_PER_CORRECT = 2
# Duration: 3 minutes per question, capped at the 180-minute JEE
# paper length. A full mock samples 25 questions per subject (75
# total, like an NTA paper) from the bank, so it runs 180 minutes.
MOCK_SECONDS_PER_QUESTION = 180
MOCK_QUESTIONS_PER_SUBJECT = 25
MOCK_DURATION_SECONDS = 180 * 60  # legacy ceiling, see mock_start
MOCK_SUBMIT_GRACE_SECONDS = 15 * 60
MOCK_MARKS_CORRECT = 4
MOCK_MARKS_INCORRECT = -1


def _unlocked_items(data: dict) -> list:
    unlocked = data.get("unlocked_items")
    if not isinstance(unlocked, list):
        return []
    seen = []
    for item in unlocked:
        if isinstance(item, str) and item not in seen:
            seen.append(item)
    return seen


def has_unlock(data: dict, item_id: str) -> bool:
    """Server-side unlock check -- the enforcement primitive."""
    return item_id in _unlocked_items(data)


def _migration_updates(data: dict) -> tuple[int, dict]:
    """(effective balance, pending migration field updates).

    Every coin-touching handler computes the balance through here so a
    stranded legacy ``stats.jeeCoins`` balance merges on the user's
    first server call, and folds the returned updates into the same
    transaction write as its own change (exactly-once, see
    app/services/coin_migration.py). Handlers that are about to raise
    must not write the updates first -- a raised transaction aborts.
    """
    plan = plan_legacy_coin_migration(data)
    return merged_balance(data, plan), (plan or {})


class _StrictModel(BaseModel):
    # Runtime F-4: unknown fields are a 422, not silently ignored
    # (e.g. a client-sent price/jeeCoins/isAdmin must fail loudly).
    model_config = ConfigDict(extra="forbid")


def _invalidate_leaderboard() -> None:
    # Runtime F-3: coin changes must not wait out the 30s leaderboard
    # TTL. Called after every successful coin-changing transaction
    # (purchase, battle/mock/streak award, claim, legacy migration).
    # Per-instance only, like the cache itself.
    cache_invalidate("leaderboard:")


class UpdateCoins(_StrictModel):
    # Optional/back-compat only: the authoritative uid is the verified
    # token's. A mismatching value is rejected with 403.
    uid: Optional[str] = Field(default=None, max_length=128)
    # Consistency check only; the server-defined reward is authoritative.
    # Bounds are enforced in _resolve_coin_reward (after the uid check,
    # so a mismatched uid still gets 403, not a validation error).
    amount: Optional[StrictInt] = None
    reason: str = Field(default="battle", min_length=1, max_length=32)
    # Required in the handler (after uid/amount checks, so those keep
    # their 403/400 precedence): one finished battle awards coins once.
    battleId: Optional[str] = Field(
        default=None, min_length=1, max_length=128, pattern=r"^[^/]+$"
    )


class StorePurchase(_StrictModel):
    uid: Optional[str] = Field(default=None, max_length=128)
    item_id: str = Field(..., min_length=1, max_length=64)


class AvatarSelect(_StrictModel):
    uid: Optional[str] = Field(default=None, max_length=128)
    # null / "default" clears the selection back to the default avatar.
    avatar_id: Optional[str] = Field(default=None, max_length=64)


class SessionSync(_StrictModel):
    uid: Optional[str] = Field(default=None, max_length=128)


class MockStart(_StrictModel):
    uid: Optional[str] = Field(default=None, max_length=128)
    difficulty: str = Field(
        default="standard", pattern=r"^(standard|advanced)$"
    )


class MockAnswer(_StrictModel):
    questionId: str = Field(
        ..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"
    )
    # Index into the options list exactly as mock/start returned it;
    # null (or omitting the question) means unattempted.
    selectedIndex: Optional[StrictInt] = Field(default=None, ge=0, le=10)
    # Client-measured seconds the question was on screen. Only an
    # analysis hint (mistake-reason suggestion); never scoring, so a
    # tampered value can only mislabel the student's own review.
    timeSpentSeconds: Optional[StrictInt] = Field(
        default=None, ge=0, le=10_800
    )


class MockMistakeReason(_StrictModel):
    uid: Optional[str] = Field(default=None, max_length=128)
    attemptId: str = Field(
        ..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"
    )
    questionId: str = Field(
        ..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"
    )
    # null clears a previously chosen reason.
    reason: Optional[str] = Field(
        default=None, pattern=r"^(concept|calculation|time|silly)$"
    )


class MockSubmit(_StrictModel):
    uid: Optional[str] = Field(default=None, max_length=128)
    attemptId: str = Field(
        ..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"
    )
    answers: List[MockAnswer] = Field(default_factory=list, max_length=200)


class UpdateMemory(_StrictModel):
    uid: Optional[str] = Field(default=None, max_length=128)
    # VoiceMentor sends the whole spoken query as topic; a long
    # query used to 422 and fail silently (features sweep). Accept
    # up to 2000 chars and trim to a 200-char topic server-side.
    topic: str = Field(..., min_length=1, max_length=2000)
    context: str = Field(default="", max_length=4000)

    @field_validator("topic")
    @classmethod
    def _topic_not_blank(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("topic must not be blank")
        if len(value) > 200:
            cut = value[:200].rsplit(" ", 1)[0].strip()
            value = cut or value[:200]
        return value

    @field_validator("context")
    @classmethod
    def _context_trim(cls, value: str) -> str:
        return value[:2000]


def _run_transaction(db, work):
    """Run ``work(transaction)`` in a Firestore transaction.

    Coin balance + idempotency record are read and written atomically,
    so concurrent/duplicate requests cannot double-award or overspend.
    """

    @firestore.transactional
    def _wrapped(transaction):
        return work(transaction)

    return _wrapped(db.transaction())


def _award_ref(db, uid: str, kind: str, ref_id: str):
    # coinAwards docs are server-only: firestore.rules default-denies
    # this collection for clients (Admin SDK bypasses rules).
    return db.collection("coinAwards").document(f"{uid}_{kind}_{ref_id}")


def _resolve_coin_reward(request: UpdateCoins) -> int:
    """Return the server-defined award for an allowlisted reason."""
    if request.amount is not None and not (
        0 <= request.amount <= max(COIN_REWARDS.values())
    ):
        raise HTTPException(
            status_code=400,
            detail="Amount is outside the server-defined reward range.",
        )
    if request.reason in COIN_REWARDS:
        server_amount = COIN_REWARDS[request.reason]
        if request.amount is not None and request.amount != server_amount:
            raise HTTPException(
                status_code=400,
                detail="Amount does not match the server-defined reward for this reason.",
            )
        return server_amount
    if request.reason == "battle":
        if request.amount not in LEGACY_BATTLE_AMOUNTS:
            raise HTTPException(
                status_code=400,
                detail="Amount must be one of the server-defined battle rewards.",
            )
        return request.amount
    raise HTTPException(status_code=400, detail="Unknown coin reward reason.")


@router.post("/session/sync")
def session_sync(
    request: Optional[SessionSync] = None,
    current_user: dict = Depends(enforce_write_rate_limit),
):
    """Call once after login: merge stranded legacy coins, return state.

    This is the migration trigger for the P1 ``stats.jeeCoins`` flag:
    the first sync (or any coin-touching call) merges the legacy
    balance into top-level ``jeeCoins`` exactly once. Response is the
    server's view of the economy state the frontend should render:
    balance, unlocks, selected avatar, streak, battle wins.
    """
    uid = require_same_uid(current_user, request.uid if request else None)
    try:
        db = firestore.client()
        user_ref = db.collection("users").document(uid)

        def work(transaction):
            user_doc = txn_get(transaction, user_ref)
            if not user_doc.exists:
                # Brand-new account: do not create a partial doc here;
                # signup owns profile creation.
                return {
                    "success": True,
                    "exists": False,
                    "jeeCoins": 0,
                    "unlocked_items": [],
                    "selectedAvatar": None,
                    "streak": 0,
                    "battleWins": 0,
                    "legacyCoinsMerged": 0,
                }
            data = user_doc.to_dict() or {}
            balance, migration = _migration_updates(data)
            updates = dict(migration)
            if "jeeCoins" not in data and "jeeCoins" not in updates:
                # Backfill the field (runtime flow 11): without it
                # Firestore order_by excludes the user from the
                # leaderboard entirely. Value is the server-computed
                # balance, so this mints nothing.
                updates["jeeCoins"] = balance
            if updates:
                transaction.set(user_ref, updates, merge=True)
            return {
                "success": True,
                "exists": True,
                "jeeCoins": balance,
                "unlocked_items": _unlocked_items(data),
                "selectedAvatar": data.get("selectedAvatar"),
                "streak": _bounded_int(data.get("streak", 0), maximum=MAX_STREAK),
                "battleWins": _bounded_int(data.get("battleWins", 0)),
                "legacyCoinsMerged": migration.get("legacyCoinsMergedAmount", 0),
            }

        result = _run_transaction(db, work)
        if result.get("legacyCoinsMerged"):
            _invalidate_leaderboard()
        return result
    except HTTPException:
        raise
    except Exception:
        logger.exception("session sync failed")
        raise HTTPException(status_code=500, detail="Could not sync your account. Please try again later.")


@router.post("/update-coins")
def update_coins(request: UpdateCoins, current_user: dict = Depends(enforce_write_rate_limit)):
    """Award server-defined battle coins, once per finished battle.

    The battle document is verified server-side (participant + finished
    + scores), the win/tie/loss outcome is derived from the stored
    scores (not the client's claim), and a coinAwards idempotency doc
    is written in the same transaction as the balance (and battleWins
    on a win) -- so refreshing/repeating the call cannot farm coins,
    and a fabricated battleId awards nothing.
    """
    uid = require_same_uid(current_user, request.uid)
    claimed_award = _resolve_coin_reward(request)
    if not request.battleId:
        raise HTTPException(
            status_code=400,
            detail="battleId is required so a battle can award coins only once.",
        )
    try:
        db = firestore.client()
        user_ref = db.collection("users").document(uid)
        battle_ref = db.collection("battles").document(request.battleId)
        award_ref = _award_ref(db, uid, "battle", request.battleId)

        def work(transaction):
            award_doc = txn_get(transaction, award_ref)
            user_doc = txn_get(transaction, user_ref)
            data = (user_doc.to_dict() or {}) if user_doc.exists else {}
            current, migration = _migration_updates(data)
            if award_doc.exists:
                if migration:
                    transaction.set(user_ref, migration, merge=True)
                return {
                    "success": True,
                    "alreadyClaimed": True,
                    "newBalance": current,
                    "amountAwarded": 0,
                    "reason": request.reason,
                    "battleId": request.battleId,
                }

            battle_doc = txn_get(transaction, battle_ref)
            if not battle_doc.exists:
                raise HTTPException(status_code=404, detail="Battle not found.")
            battle = battle_doc.to_dict() or {}
            players = [battle.get("player1"), battle.get("player2")]
            me = next(
                (pl for pl in players if isinstance(pl, dict) and pl.get("uid") == uid),
                None,
            )
            opponent = next(
                (pl for pl in players if isinstance(pl, dict) and pl.get("uid") != uid),
                None,
            )
            if me is None or opponent is None:
                raise HTTPException(
                    status_code=403,
                    detail="Forbidden: you were not a participant in this battle.",
                )
            if battle.get("status") != "finished":
                raise HTTPException(
                    status_code=400, detail="Battle is not finished yet."
                )
            if battle.get("serverScored") is not True:
                # P3: only server-scored battles award coins. A legacy
                # client-written battle doc (scores asserted by the
                # client) must never convert into coins, even if it
                # predates the rules change that makes battles
                # server-write-only.
                raise HTTPException(
                    status_code=400,
                    detail="This battle was not server-scored, so it awards no coins.",
                )
            my_score = me.get("score")
            op_score = opponent.get("score")
            if (
                isinstance(my_score, bool)
                or isinstance(op_score, bool)
                or not isinstance(my_score, (int, float))
                or not isinstance(op_score, (int, float))
            ):
                raise HTTPException(
                    status_code=400, detail="Battle scores are invalid."
                )
            if my_score > op_score:
                outcome = "battle_win"
            elif my_score == op_score:
                outcome = "battle_tie"
            else:
                outcome = "battle_loss"
            award = COIN_REWARDS[outcome]
            if request.reason in COIN_REWARDS and request.reason != outcome:
                raise HTTPException(
                    status_code=400,
                    detail="Reason does not match the recorded battle result.",
                )
            if claimed_award != award:
                raise HTTPException(
                    status_code=400,
                    detail="Amount does not match the recorded battle result.",
                )

            # Same daily anti-farming cap as the battle-finish path:
            # this legacy claim route must not be a cap bypass.
            award, cap_updates = _daily_battle_award(
                data, award, int(time.time())
            )
            new_total = min(MAX_BALANCE, current + award)
            updates = {**migration, **cap_updates, "jeeCoins": new_total}
            if outcome == "battle_win":
                # Server-side now: rules forbid client battleWins writes.
                updates["battleWins"] = _bounded_int(data.get("battleWins", 0)) + 1
            transaction.set(user_ref, updates, merge=True)
            transaction.set(
                award_ref,
                {
                    "uid": uid,
                    "kind": "battle",
                    "refId": request.battleId,
                    "reason": outcome,
                    "coins": award,
                    "createdAtEpoch": int(time.time()),
                },
            )
            return {
                "success": True,
                "alreadyClaimed": False,
                "newBalance": new_total,
                "amountAwarded": award,
                "reason": outcome,
                "battleId": request.battleId,
            }

        result = _run_transaction(db, work)
        if result.get("amountAwarded"):
            _invalidate_leaderboard()
        if result.get("reason") == "battle_win":
            awarded = result.get("amountAwarded") or 0
            notify_safely(
                db, uid, "battle_win", "You won the battle!",
                (
                    f"Congratulations -- {awarded} battle coins have "
                    "been added to your balance."
                    if awarded > 0
                    else "Congratulations -- no coins were awarded "
                    "(daily battle coin cap reached)."
                ),
                idempotency_key=f"battle:{request.battleId}",
                link="/battle",
            )
        return result
    except HTTPException:
        raise
    except Exception:
        logger.exception("update-coins failed")
        raise HTTPException(status_code=500, detail="Could not update coins. Please try again later.")


# --- Server-scored 1v1 battle (P3) -------------------------------------
# The client never writes the battle document, never sees the answer
# key, and never decides scores/winner/coins:
#   POST /users/battle/matchmake        join a real waiting player or
#                                       open a waiting room (no bot,
#                                       no rating -- neither exists)
#   GET  /users/battle/{id}             participant-only public state
#   POST /users/battle/{id}/answer      lock one answer; server scores
#   POST /users/battle/{id}/advance     move on when due (both answered
#                                       + reveal, or deadline passed);
#                                       finishing awards coins once
#   POST /users/battle/{id}/leave       cancel a waiting room, or
#                                       forfeit a playing battle
# Public state lives in battles/{id} (client-readable by participants
# for realtime sync, client-write denied by rules); correct indexes
# and locked answers live in battlePrivate/{id} (server-only).
# Pure rules: app/services/battle_service.py.

class BattleMatchmake(_StrictModel):
    uid: Optional[str] = Field(default=None, max_length=128)


class BattleAnswer(_StrictModel):
    uid: Optional[str] = Field(default=None, max_length=128)
    questionIndex: StrictInt = Field(..., ge=0, le=20)
    # Index into the options exactly as the battle doc lists them;
    # null is an explicit pass (0 points, answer locked).
    selectedIndex: Optional[StrictInt] = Field(default=None, ge=0, le=10)


class BattleAction(_StrictModel):
    uid: Optional[str] = Field(default=None, max_length=128)


_BATTLE_PUBLIC_FIELDS = (
    "serverScored", "status", "player1", "player2", "questions",
    "currentQuestionIndex", "questionStartedAtEpoch",
    "questionDeadlineEpoch", "bothAnsweredAtEpoch",
    "revealedCorrectIndex", "winnerUid", "coinsAwarded",
    "createdAtEpoch", "waitingExpiresAtEpoch", "finishedAtEpoch",
    "finishReason",
)


def _battle_state(battle_id: str, battle: dict) -> dict:
    """Client-safe battle view: explicit projection (sweep M11).

    Spreading the stored doc let any extra/internal field (scratch
    keys, future private fields) leak or override response metadata.
    Only allowlisted public fields leave the server.
    """
    state = {
        "success": True,
        "battleId": battle_id,
        "serverNowEpoch": time.time(),
    }
    for field in _BATTLE_PUBLIC_FIELDS:
        if field in battle:
            state[field] = battle[field]
    return state


def _participant_key(battle: dict, uid: str) -> Optional[str]:
    for key in ("player1", "player2"):
        player = battle.get(key)
        if isinstance(player, dict) and player.get("uid") == uid:
            return key
    return None


def _battle_display_name(db, current_user: dict, uid: str) -> str:
    """Name from the server record / verified token, never the client."""
    try:
        doc = db.collection("users").document(uid).get(
            field_paths=["displayName"]
        )
        data = (doc.to_dict() or {}) if doc.exists else {}
        name = data.get("displayName")
        if isinstance(name, str) and name.strip():
            return name.strip()[:100]
    except Exception:
        logger.exception("battle display name lookup failed")
    name = current_user.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()[:100]
    # No email-prefix fallback (M11): that leaks part of the
    # account email to the opponent.
    return "Player"


# Battle cleanup / TTL (DB-02): TTL goes on ``cleanupExpiresAt``
# only, never ``expiresAt``. Waiting/playing (abandoned) battles
# and their battlePrivate twin share one cleanup time so neither
# orphans the other; finished battles null both fields (history +
# coin-claim verification must survive); cancelled waiting rooms
# get a short cleanup window on both docs.
BATTLE_CLEANUP_SECONDS = 24 * 3600
BATTLE_CANCELLED_CLEANUP_SECONDS = 7 * 24 * 3600


def _battle_cleanup_time(battle: dict, now: float):
    created = battle.get("createdAtEpoch")
    base = created if isinstance(created, (int, float)) else now
    return datetime.fromtimestamp(
        base + BATTLE_CLEANUP_SECONDS, timezone.utc
    )


def _ensure_battle_cleanup(battle: dict, private=None, now=None):
    """Stamp cleanup fields on legacy in-flight docs if missing."""
    now = time.time() if now is None else now
    if battle.get("status") in ("finished",):
        battle["expiresAt"] = None
        battle["cleanupExpiresAt"] = None
        if private is not None:
            private["expiresAt"] = None
            private["cleanupExpiresAt"] = None
        return
    cleanup = battle.get("cleanupExpiresAt")
    if cleanup is None and battle.get("status") != "cancelled":
        cleanup = _battle_cleanup_time(battle, now)
        battle["cleanupExpiresAt"] = cleanup
        battle.setdefault("expiresAt", cleanup)
    if private is not None and private.get("cleanupExpiresAt") is None:
        private["cleanupExpiresAt"] = cleanup
        private.setdefault("expiresAt", cleanup)


def _finish_battle(transaction, db, battle_id, battle, winner_uid,
                   reason, now, private=None):
    """Mark finished + award P1 coins/battleWins exactly once.

    Caller must already have read the battle, both user docs and both
    coinAwards docs inside this transaction (Firestore reads precede
    writes); they are passed via ``battle['_txn']`` scratch that this
    function removes before the battle doc is written. Coins:
    win 50 / tie 25 / loss 10 (COIN_REWARDS); a forfeit makes the
    remaining player the winner regardless of the score so far.
    """
    scratch = battle.pop("_txn")
    battle.pop("_justFinished", None)
    battle["status"] = "finished"
    battle["finishedAtEpoch"] = now
    battle["winnerUid"] = winner_uid
    battle["finishReason"] = reason
    coins = {}
    for key in ("player1", "player2"):
        player = battle.get(key)
        if not isinstance(player, dict):
            continue
        player_uid = player["uid"]
        if winner_uid is None:
            outcome = "battle_tie"
        elif player_uid == winner_uid:
            outcome = "battle_win"
        else:
            outcome = "battle_loss"
        award = COIN_REWARDS[outcome]
        user_data, award_exists = scratch[player_uid]
        if award_exists:
            coins[player_uid] = 0
            continue
        current, migration = _migration_updates(user_data)
        award, cap_updates = _daily_battle_award(user_data, award, now)
        updates = {
            **migration,
            **cap_updates,
            "jeeCoins": min(MAX_BALANCE, current + award),
        }
        if outcome == "battle_win":
            updates["battleWins"] = _bounded_int(user_data.get("battleWins", 0)) + 1
        transaction.set(
            db.collection("users").document(player_uid), updates, merge=True
        )
        transaction.set(
            _award_ref(db, player_uid, "battle", battle_id),
            {
                "uid": player_uid,
                "kind": "battle",
                "refId": battle_id,
                "reason": outcome,
                "coins": award,
            },
        )
        coins[player_uid] = award
    battle["coinsAwarded"] = coins
    # Terminal (DB-02): finished battle + its private twin are
    # history; cleanup must never delete either (orphan/private
    # leak and lost coin-claim verification otherwise).
    battle["expiresAt"] = None
    battle["cleanupExpiresAt"] = None
    transaction.set(db.collection("battles").document(battle_id), battle)
    if private is not None:
        # Caller already read/mutated the private doc: write it
        # once, whole, with cleanup nulled.
        private["expiresAt"] = None
        private["cleanupExpiresAt"] = None
        transaction.set(
            db.collection("battlePrivate").document(battle_id), private
        )
    else:
        transaction.set(
            db.collection("battlePrivate").document(battle_id),
            {"expiresAt": None, "cleanupExpiresAt": None},
            merge=True,
        )
    # In-memory only (set after the doc write): the caller notifies
    # both players once, outside the transaction. Popped before any
    # response is built, so it never reaches Firestore or clients.
    battle["_justFinished"] = True
    return battle


def _read_finish_scratch(transaction, db, battle_id, battle):
    """Read both players' user + coinAward docs (pre-write reads)."""
    scratch = {}
    for key in ("player1", "player2"):
        player = battle.get(key)
        if not isinstance(player, dict):
            continue
        player_uid = player["uid"]
        user_doc = txn_get(transaction, db.collection("users").document(player_uid))
        award_doc = txn_get(transaction, _award_ref(db, player_uid, "battle", battle_id))
        scratch[player_uid] = (
            (user_doc.to_dict() or {}) if user_doc.exists else {},
            award_doc.exists,
        )
    battle["_txn"] = scratch


def _apply_locked_points(battle: dict, private: dict, index: int) -> None:
    """Apply locked-but-unapplied points to public scores.

    Scores are only applied once both players answered (or the
    deadline passes), so neither player can infer correctness from
    a score delta before the reveal (sweep M11). Each private
    answer carries ``applied`` so this is idempotent.
    """
    answers = private.get("answers") or {}
    for key in ("player1", "player2"):
        player = battle.get(key)
        if not isinstance(player, dict):
            continue
        locked = (answers.get(player.get("uid")) or {}).get(str(index))
        if isinstance(locked, dict) and not locked.get("applied"):
            points = locked.get("points", 0)
            if isinstance(points, (int, float)) and not isinstance(points, bool):
                player["score"] = player.get("score", 0) + points
            locked["applied"] = True


def _advance_battle(db, battle_id: str, uid: str) -> dict:
    """Advance if due (deadline / both answered + reveal); else no-op.

    Idempotent: concurrent or repeated calls after the move see the
    new question (not due) or the finished battle and change nothing,
    so coins can only be awarded by the single finishing transition.
    Unanswered players time out for 0 on the deadline.
    """
    battle_ref = db.collection("battles").document(battle_id)
    private_ref = db.collection("battlePrivate").document(battle_id)

    def work(transaction):
        battle_doc = txn_get(transaction, battle_ref)
        if not battle_doc.exists:
            raise HTTPException(status_code=404, detail="Battle not found.")
        battle = battle_doc.to_dict() or {}
        if _participant_key(battle, uid) is None:
            raise HTTPException(
                status_code=403,
                detail="Forbidden: you are not a participant in this battle.",
            )
        now = time.time()
        if not advance_due(battle, now):
            return battle
        private_doc = txn_get(transaction, private_ref)
        private = (private_doc.to_dict() or {}) if private_doc.exists else {}
        _read_finish_scratch(transaction, db, battle_id, battle)

        index = battle["currentQuestionIndex"]
        answers = private.setdefault("answers", {})
        for key in ("player1", "player2"):
            player = battle[key]
            if not player.get("answered"):
                answers.setdefault(player["uid"], {})[str(index)] = {
                    "selectedIndex": None,
                    "points": 0,
                    "timedOut": True,
                    "answeredAtEpoch": now,
                }
                player["answered"] = True
        _apply_locked_points(battle, private, index)
        _ensure_battle_cleanup(battle, private, now)

        if index >= len(battle["questions"]) - 1:
            score1 = battle["player1"]["score"]
            score2 = battle["player2"]["score"]
            winner = None
            if score1 > score2:
                winner = battle["player1"]["uid"]
            elif score2 > score1:
                winner = battle["player2"]["uid"]
            return _finish_battle(
                transaction, db, battle_id, battle, winner, "score",
                now, private=private,
            )
        battle.pop("_txn", None)
        battle["currentQuestionIndex"] = index + 1
        battle["player1"]["answered"] = False
        battle["player2"]["answered"] = False
        battle["questionStartedAtEpoch"] = now
        battle["questionDeadlineEpoch"] = now + QUESTION_SECONDS
        battle["bothAnsweredAtEpoch"] = None
        battle["revealedCorrectIndex"] = None
        transaction.set(private_ref, private)
        transaction.set(battle_ref, battle)
        return battle

    battle = _run_transaction(db, work)
    _notify_battle_finished(db, battle_id, battle)
    return battle


def _notify_battle_finished(db, battle_id, battle):
    """Layer 20: battle khatm -> dono players ko in-app notification.

    Winner ko push bhi (preference on ho toh), haarne wale ko sirf
    in-app -- push se chidhana spam hai. Email kabhi nahi
    (notification_service ki channel policy). Idempotency key battle
    id hai, isliye repeat advance/leave duplicate nahi bana sakta.
    """
    if not battle.pop("_justFinished", None):
        return
    _invalidate_leaderboard()  # battle coins just moved (F-3)
    winner_uid = battle.get("winnerUid")
    for key in ("player1", "player2"):
        player = battle.get(key)
        if not isinstance(player, dict) or not player.get("uid"):
            continue
        player_uid = player["uid"]
        coins = (battle.get("coinsAwarded") or {}).get(player_uid, 0)
        coin_text = (
            f"{coins} coins have been added to your balance."
            if isinstance(coins, int) and coins > 0
            else "No coins were awarded (daily battle coin cap reached)."
        )
        if winner_uid is None:
            notify_safely(
                db, player_uid, "battle_result", "Battle tied",
                f"Your 1v1 battle ended in a tie. {coin_text}",
                idempotency_key=f"battle:{battle_id}",
                link="/battle", push=False,
            )
        elif player_uid == winner_uid:
            notify_safely(
                db, player_uid, "battle_win", "You won the battle!",
                f"Congratulations -- {coin_text}",
                idempotency_key=f"battle:{battle_id}",
                link="/battle",
            )
        else:
            notify_safely(
                db, player_uid, "battle_result", "Battle finished",
                f"Your 1v1 battle has finished. {coin_text}",
                idempotency_key=f"battle:{battle_id}",
                link="/battle", push=False,
            )


def _cancel_waiting_room(db, battle_id: str) -> None:
    ref = db.collection("battles").document(battle_id)

    def cancel(transaction):
        doc = txn_get(transaction, ref)
        data = (doc.to_dict() or {}) if doc.exists else {}
        if data.get("status") == "waiting":
            data["status"] = "cancelled"
            cleanup = datetime.fromtimestamp(
                time.time() + BATTLE_CANCELLED_CLEANUP_SECONDS,
                timezone.utc,
            )
            data["expiresAt"] = cleanup
            data["cleanupExpiresAt"] = cleanup
            transaction.set(ref, data)
            # Private twin shares the cleanup time: no orphan.
            transaction.set(
                db.collection("battlePrivate").document(battle_id),
                {"expiresAt": cleanup, "cleanupExpiresAt": cleanup},
                merge=True,
            )

    _run_transaction(db, cancel)


def _claim_active_battle(db, uid: str, battle_id: str):
    """Deterministic per-user matchmaking claim (sweep H5).

    Returns the battle_id that owns the user's active slot. Two
    concurrent matchmake calls for the same user race on this one
    document: the loser cancels its just-created room and returns
    the winner's battle instead of opening a second room. A claim
    pointing at a finished/cancelled/expired battle is replaced.
    """
    claim_ref = db.collection("matchmakingClaims").document(uid)

    def work(transaction):
        claim_doc = txn_get(transaction, claim_ref)
        claim = (claim_doc.to_dict() or {}) if claim_doc.exists else {}
        existing_id = claim.get("battleId")
        if existing_id and existing_id != battle_id:
            battle_doc = txn_get(transaction, 
                db.collection("battles").document(existing_id)
            )
            battle = (battle_doc.to_dict() or {}) if battle_doc.exists else {}
            status = battle.get("status")
            created = battle.get("createdAtEpoch") or 0
            fresh_waiting = (
                status == "waiting"
                and time.time() - created < WAITING_TTL_SECONDS
            )
            if status == "playing" or fresh_waiting:
                return existing_id
        transaction.set(claim_ref, {
            "uid": uid,
            "battleId": battle_id,
            "claimedAtEpoch": int(time.time()),
        })
        return battle_id

    return _run_transaction(db, work)


def _own_active_battle(db, uid: str, now: float):
    """(battle_id, battle) if the user is already waiting/playing.

    Indexed by player1Uid/player2Uid (declared composite indexes)
    instead of scanning the oldest 100 playing battles, where the
    caller's own battle could fall outside the window (H5). Legacy
    battles without the uid fields fall back to the bounded scan.
    """
    for field in ("player1Uid", "player2Uid"):
        for snap in (
            db.collection("battles")
            .where(field, "==", uid)
            .where("status", "==", "playing")
            .limit(5)
            .stream()
        ):
            battle = snap.to_dict() or {}
            if advance_due(battle, now):
                battle = _advance_battle(db, snap.id, uid)
            if battle.get("status") == "playing":
                return snap.id, battle
    for snap in (
        db.collection("battles")
        .where("player1Uid", "==", uid)
        .where("status", "==", "waiting")
        .limit(5)
        .stream()
    ):
        battle = snap.to_dict() or {}
        created = battle.get("createdAtEpoch") or 0
        if now - created < WAITING_TTL_SECONDS:
            return snap.id, battle
        _cancel_waiting_room(db, snap.id)
    # Legacy fallback: battles created before player*Uid existed.
    for snap in (
        db.collection("battles")
        .where("status", "==", "playing")
        .order_by("createdAtEpoch")
        .limit(100)
        .stream()
    ):
        battle = snap.to_dict() or {}
        if "player1Uid" in battle:
            continue
        if _participant_key(battle, uid) is None:
            continue
        if advance_due(battle, now):
            battle = _advance_battle(db, snap.id, uid)
        if battle.get("status") == "playing":
            return snap.id, battle
        break
    return None


@router.post("/battle/matchmake")
def battle_matchmake(
    request: Optional[BattleMatchmake] = None,
    current_user: dict = Depends(enforce_write_rate_limit),
):
    """Join the oldest fresh waiting room, or open one. No bot/rating.

    Refresh-safe: already waiting/playing returns that battle
    (indexed lookup + per-user claim, so concurrent calls cannot
    open multiple rooms). Stale waiting rooms encountered during
    the bounded scan are expired on the spot and the scan repeats,
    so 50 abandoned rooms cannot clog/starve matchmaking (H5).
    """
    request = request or BattleMatchmake()
    uid = require_same_uid(current_user, request.uid)
    try:
        db = firestore.client()
        now = time.time()
        name = _battle_display_name(db, current_user, uid)
        own = _own_active_battle(db, uid, now)
        if own is not None:
            return _battle_state(own[0], own[1])

        # Bounded scan, oldest first; expire stale rooms and rescan
        # (each pass removes the stale head of the queue).
        for _pass in range(5):
            waiting = [
                (snap.id, snap.to_dict() or {})
                for snap in db.collection("battles")
                .where("status", "==", "waiting")
                .order_by("createdAtEpoch")
                .limit(50)
                .stream()
            ]
            expired_any = False
            for battle_id, battle in waiting:
                created = battle.get("createdAtEpoch") or 0
                fresh = now - created < WAITING_TTL_SECONDS
                creator = (battle.get("player1") or {}).get("uid")
                if not fresh:
                    _cancel_waiting_room(db, battle_id)
                    expired_any = True
                    continue
                if creator == uid:
                    return _battle_state(battle_id, battle)
                if battle.get("player2") is not None:
                    continue

                def join(transaction, ref=db.collection("battles").document(battle_id)):
                    doc = txn_get(transaction, ref)
                    if not doc.exists:
                        return None
                    data = doc.to_dict() or {}
                    if (
                        data.get("status") != "waiting"
                        or data.get("player2") is not None
                        or (data.get("player1") or {}).get("uid") == uid
                        or time.time() - (data.get("createdAtEpoch") or 0)
                        >= WAITING_TTL_SECONDS
                    ):
                        return None
                    started = time.time()
                    data["player2"] = {
                        "uid": uid, "name": name, "score": 0,
                        "answered": False,
                    }
                    data["player2Uid"] = uid
                    data["status"] = "playing"
                    data["questionStartedAtEpoch"] = started
                    data["questionDeadlineEpoch"] = started + QUESTION_SECONDS
                    _ensure_battle_cleanup(data, now=started)
                    transaction.set(ref, data)
                    return data

                joined = _run_transaction(db, join)
                if joined is not None:
                    owner = _claim_active_battle(db, uid, battle_id)
                    if owner != battle_id:
                        # Lost a same-user race: the other call's
                        # battle owns the slot; this joined battle
                        # still proceeds for the opponent, we return
                        # our claimed battle.
                        doc = db.collection("battles").document(owner).get()
                        if doc.exists:
                            return _battle_state(owner, doc.to_dict() or {})
                    return _battle_state(battle_id, joined)
            if not expired_any:
                break

        public_questions, private_questions = pick_battle_questions(load_bank())
        battle_id = uuid.uuid4().hex
        battle = {
            "serverScored": True,
            "status": "waiting",
            "player1": {"uid": uid, "name": name, "score": 0, "answered": False},
            "player1Uid": uid,
            "player2": None,
            "player2Uid": None,
            "questions": public_questions,
            "currentQuestionIndex": 0,
            "questionStartedAtEpoch": None,
            "questionDeadlineEpoch": None,
            "bothAnsweredAtEpoch": None,
            "revealedCorrectIndex": None,
            "winnerUid": None,
            "coinsAwarded": None,
            "createdAtEpoch": now,
            "waitingExpiresAtEpoch": now + WAITING_TTL_SECONDS,
            # Abandoned-doc cleanup only (DB-02): TTL on
            # cleanupExpiresAt, shared with battlePrivate so
            # neither orphans; both nulled when finished.
            "expiresAt": datetime.fromtimestamp(
                now + BATTLE_CLEANUP_SECONDS, timezone.utc
            ),
            "cleanupExpiresAt": datetime.fromtimestamp(
                now + BATTLE_CLEANUP_SECONDS, timezone.utc
            ),
        }
        # Private record first: a public battle must never exist
        # without its server-side answer key.
        db.collection("battlePrivate").document(battle_id).set({
            "questions": private_questions,
            "answers": {},
            "createdAtEpoch": now,
            "expiresAt": battle["expiresAt"],
            "cleanupExpiresAt": battle["cleanupExpiresAt"],
        })
        db.collection("battles").document(battle_id).set(battle)
        owner = _claim_active_battle(db, uid, battle_id)
        if owner != battle_id:
            # Concurrent matchmake won the slot: cancel our room.
            _cancel_waiting_room(db, battle_id)
            doc = db.collection("battles").document(owner).get()
            if doc.exists:
                return _battle_state(owner, doc.to_dict() or {})
        return _battle_state(battle_id, battle)
    except HTTPException:
        raise
    except Exception:
        logger.exception("battle matchmake failed")
        raise HTTPException(status_code=500, detail="Could not find a battle. Please try again later.")


@router.get("/battle/{battle_id}")
def battle_state(battle_id: str, current_user: dict = Depends(enforce_read_rate_limit)):
    """Participant-only public state; lazily advances a due battle."""
    uid = current_user["uid"]
    if "/" in battle_id or len(battle_id) > 128:
        raise HTTPException(status_code=404, detail="Battle not found.")
    try:
        db = firestore.client()
        doc = db.collection("battles").document(battle_id).get()
        if not doc.exists:
            raise HTTPException(status_code=404, detail="Battle not found.")
        battle = doc.to_dict() or {}
        if _participant_key(battle, uid) is None:
            # Same 404 as a missing battle: no existence probing.
            raise HTTPException(status_code=404, detail="Battle not found.")
        if advance_due(battle, time.time()):
            battle = _advance_battle(db, battle_id, uid)
        return _battle_state(battle_id, battle)
    except HTTPException:
        raise
    except Exception:
        logger.exception("battle state failed")
        raise HTTPException(status_code=500, detail="Could not load the battle. Please try again later.")


@router.post("/battle/{battle_id}/answer")
def battle_answer(
    battle_id: str,
    request: BattleAnswer,
    current_user: dict = Depends(enforce_write_rate_limit),
):
    """Lock and score one answer server-side.

    Only the caller's own score can change, exactly once per question:
    resubmitting the same answer is an idempotent no-op, changing it
    is 409, a stale question index is 409, and submitting after the
    server deadline is 410 (the battle is advanced first, so a late
    answer can never score). The correct index is revealed only once
    both players have locked their answers.
    """
    uid = require_same_uid(current_user, request.uid)
    if "/" in battle_id or len(battle_id) > 128:
        raise HTTPException(status_code=404, detail="Battle not found.")
    try:
        db = firestore.client()
        battle_ref = db.collection("battles").document(battle_id)
        private_ref = db.collection("battlePrivate").document(battle_id)

        # Late submission: progress the battle (timeout = 0), then
        # reject. Checked again inside the transaction for races.
        existing = battle_ref.get()
        if existing.exists:
            snapshot = existing.to_dict() or {}
            deadline = snapshot.get("questionDeadlineEpoch")
            if (
                snapshot.get("status") == "playing"
                and snapshot.get("currentQuestionIndex") == request.questionIndex
                and _participant_key(snapshot, uid) is not None
                and isinstance(deadline, (int, float))
                and time.time() > deadline
                and not (snapshot[_participant_key(snapshot, uid)] or {}).get("answered")
            ):
                _advance_battle(db, battle_id, uid)
                raise HTTPException(
                    status_code=410,
                    detail="Time is up for this question. The answer was not counted.",
                )

        def work(transaction):
            battle_doc = txn_get(transaction, battle_ref)
            if not battle_doc.exists:
                raise HTTPException(status_code=404, detail="Battle not found.")
            battle = battle_doc.to_dict() or {}
            key = _participant_key(battle, uid)
            if key is None:
                raise HTTPException(
                    status_code=403,
                    detail="Forbidden: you are not a participant in this battle.",
                )
            if battle.get("status") != "playing":
                raise HTTPException(status_code=409, detail="This battle is not in play.")
            if request.questionIndex != battle.get("currentQuestionIndex"):
                raise HTTPException(
                    status_code=409, detail="That question is no longer open."
                )
            private_doc = txn_get(transaction, private_ref)
            private = (private_doc.to_dict() or {}) if private_doc.exists else {}
            answers = private.setdefault("answers", {})
            mine = answers.setdefault(uid, {})
            index_key = str(request.questionIndex)
            if index_key in mine:
                locked = mine[index_key]
                if locked.get("selectedIndex") != request.selectedIndex:
                    raise HTTPException(
                        status_code=409,
                        detail="Your answer for this question is already locked.",
                    )
                both = bool(
                    battle["player1"].get("answered")
                    and battle["player2"].get("answered")
                )
                return {
                    "success": True,
                    "alreadyAnswered": True,
                    "points": locked.get("points", 0) if both else None,
                    "bothAnswered": both,
                    "correctIndex": battle.get("revealedCorrectIndex") if both else None,
                    "battle": _battle_state(battle_id, battle),
                }
            now = time.time()
            deadline = battle.get("questionDeadlineEpoch")
            if isinstance(deadline, (int, float)) and now > deadline:
                raise HTTPException(
                    status_code=410,
                    detail="Time is up for this question. The answer was not counted.",
                )
            question = battle["questions"][request.questionIndex]
            if request.selectedIndex is not None and request.selectedIndex >= len(
                question["options"]
            ):
                raise HTTPException(status_code=400, detail="Invalid option.")
            private_question = private["questions"][request.questionIndex]
            correct_index = private_question["correctIndex"]
            is_correct = is_correct_index(
                private_question, request.selectedIndex
            )
            points = (
                0
                if request.selectedIndex is None
                else score_answer(
                    is_correct=is_correct, seconds_remaining=deadline - now
                )
            )
            mine[index_key] = {
                "selectedIndex": request.selectedIndex,
                "points": points,
                "timedOut": False,
                "answeredAtEpoch": now,
                "applied": False,
            }
            battle[key]["answered"] = True
            both = bool(
                battle["player1"].get("answered")
                and battle["player2"].get("answered")
            )
            if both:
                battle["bothAnsweredAtEpoch"] = now
                battle["revealedCorrectIndex"] = correct_index
                _apply_locked_points(
                    battle, private, request.questionIndex
                )
            _ensure_battle_cleanup(battle, private, now)
            transaction.set(private_ref, private)
            transaction.set(battle_ref, battle)
            return {
                "success": True,
                "alreadyAnswered": False,
                # Hidden until both answered / reveal (M11).
                "points": points if both else None,
                "isCorrect": (
                    is_correct
                    if both and request.selectedIndex is not None
                    else None
                ),
                "bothAnswered": both,
                "correctIndex": correct_index if both else None,
                "battle": _battle_state(battle_id, battle),
            }

        return _run_transaction(db, work)
    except HTTPException:
        raise
    except Exception:
        logger.exception("battle answer failed")
        raise HTTPException(status_code=500, detail="Could not record your answer. Please try again later.")


@router.post("/battle/{battle_id}/advance")
def battle_advance(
    battle_id: str,
    request: Optional[BattleAction] = None,
    current_user: dict = Depends(enforce_write_rate_limit),
):
    """Move to the next question / finish, if due. Idempotent."""
    request = request or BattleAction()
    uid = require_same_uid(current_user, request.uid)
    if "/" in battle_id or len(battle_id) > 128:
        raise HTTPException(status_code=404, detail="Battle not found.")
    try:
        db = firestore.client()
        return _battle_state(battle_id, _advance_battle(db, battle_id, uid))
    except HTTPException:
        raise
    except Exception:
        logger.exception("battle advance failed")
        raise HTTPException(status_code=500, detail="Could not update the battle. Please try again later.")


@router.post("/battle/{battle_id}/leave")
def battle_leave(
    battle_id: str,
    request: Optional[BattleAction] = None,
    current_user: dict = Depends(enforce_write_rate_limit),
):
    """Cancel your waiting room, or forfeit a playing battle.

    Forfeiting finishes the battle with the opponent as winner (50
    coins + battleWins; the leaver gets the 10-coin loss award),
    exactly once. Leaving a finished/cancelled battle is a no-op.
    """
    request = request or BattleAction()
    uid = require_same_uid(current_user, request.uid)
    if "/" in battle_id or len(battle_id) > 128:
        raise HTTPException(status_code=404, detail="Battle not found.")
    try:
        db = firestore.client()
        battle_ref = db.collection("battles").document(battle_id)

        def work(transaction):
            battle_doc = txn_get(transaction, battle_ref)
            if not battle_doc.exists:
                raise HTTPException(status_code=404, detail="Battle not found.")
            battle = battle_doc.to_dict() or {}
            key = _participant_key(battle, uid)
            if key is None:
                raise HTTPException(
                    status_code=403,
                    detail="Forbidden: you are not a participant in this battle.",
                )
            now = time.time()
            if battle.get("status") == "waiting":
                battle["status"] = "cancelled"
                battle["finishedAtEpoch"] = now
                cleanup = datetime.fromtimestamp(
                    now + BATTLE_CANCELLED_CLEANUP_SECONDS, timezone.utc
                )
                battle["expiresAt"] = cleanup
                battle["cleanupExpiresAt"] = cleanup
                transaction.set(battle_ref, battle)
                transaction.set(
                    db.collection("battlePrivate").document(battle_id),
                    {"expiresAt": cleanup,
                     "cleanupExpiresAt": cleanup},
                    merge=True,
                )
                return battle
            if battle.get("status") != "playing":
                return battle
            _read_finish_scratch(transaction, db, battle_id, battle)
            opponent_key = "player2" if key == "player1" else "player1"
            battle["forfeitedByUid"] = uid
            return _finish_battle(
                transaction, db, battle_id, battle,
                battle[opponent_key]["uid"], "forfeit", now,
            )

        battle = _run_transaction(db, work)
        _notify_battle_finished(db, battle_id, battle)
        return _battle_state(battle_id, battle)
    except HTTPException:
        raise
    except Exception:
        logger.exception("battle leave failed")
        raise HTTPException(status_code=500, detail="Could not leave the battle. Please try again later.")


@router.get("/store/catalog")
def store_catalog(current_user: dict = Depends(enforce_read_rate_limit)):
    """Server catalog + this user's unlock state (render from this).

    The frontend must not hardcode prices/availability: ``status`` is
    "available" or "coming_soon", ``unlocked`` is the server record.
    Balance shown includes any pending legacy merge; the GET
    itself writes nothing.
    """
    uid = current_user["uid"]
    try:
        db = firestore.client()
        user_ref = db.collection("users").document(uid)

        def work(transaction):
            user_doc = txn_get(transaction, user_ref)
            data = (user_doc.to_dict() or {}) if user_doc.exists else {}
            # GET must not write (M12): balance shown includes any
            # pending legacy merge, but persisting it waits for the
            # next write path (session/sync, purchase, ...).
            balance, _migration = _migration_updates(data)
            unlocked = _unlocked_items(data)
            return {
                "success": True,
                "jeeCoins": balance,
                "unlocked_items": unlocked,
                "selectedAvatar": data.get("selectedAvatar"),
                "items": [
                    {
                        "item_id": item_id,
                        "name": item["name"],
                        "description": item["description"],
                        "price": item["price"],
                        "status": item["status"],
                        "kind": item["kind"],
                        "unlocked": item_id in unlocked,
                    }
                    for item_id, item in STORE_CATALOG.items()
                ],
            }

        return _run_transaction(db, work)
    except HTTPException:
        raise
    except Exception:
        logger.exception("store catalog failed")
        raise HTTPException(status_code=500, detail="Could not load the store. Please try again later.")


@router.post("/store/purchase")
def store_purchase(request: StorePurchase, current_user: dict = Depends(enforce_write_rate_limit)):
    """Buy a store item with server-side price, balance check and unlock.

    Price/availability come only from STORE_CATALOG; buying an
    already-unlocked item charges nothing; a coming_soon item is
    refused (409) and never charged -- we do not sell unlocks whose
    feature does not work yet.
    """
    uid = require_same_uid(current_user, request.uid)
    item = STORE_CATALOG.get(request.item_id)
    if item is None:
        raise HTTPException(status_code=400, detail="Unknown store item.")
    price = item["price"]
    try:
        db = firestore.client()
        user_ref = db.collection("users").document(uid)

        ledger_ref = db.collection("storePurchases").document(
            f"{uid}_{request.item_id}"
        )

        def work(transaction):
            user_doc = txn_get(transaction, user_ref)
            if not user_doc.exists:
                # No partial profile creation via purchase (M12).
                raise HTTPException(
                    status_code=409,
                    detail="Profile not found. Please sign in again.",
                )
            data = user_doc.to_dict() or {}
            current, migration = _migration_updates(data)
            unlocked = _unlocked_items(data)
            if request.item_id in unlocked:
                if migration:
                    transaction.set(user_ref, migration, merge=True)
                return {
                    "success": True,
                    "alreadyUnlocked": True,
                    "item_id": request.item_id,
                    "price": price,
                    "status": item["status"],
                    "newBalance": current,
                    "unlocked_items": unlocked,
                }
            if item["status"] != "available":
                raise HTTPException(
                    status_code=409,
                    detail="This item is coming soon and cannot be purchased yet.",
                )
            if current < price:
                raise HTTPException(
                    status_code=400, detail="Not enough JEE Coins for this item."
                )
            new_total = current - price
            new_unlocked = unlocked + [request.item_id]
            transaction.set(
                user_ref,
                {**migration, "jeeCoins": new_total,
                 "unlocked_items": new_unlocked},
                merge=True,
            )
            # Durable purchase ledger/receipt (M12), same transaction.
            transaction.set(ledger_ref, {
                "uid": uid,
                "itemId": request.item_id,
                "price": price,
                "balanceBefore": current,
                "balanceAfter": new_total,
                "purchasedAtEpoch": int(time.time()),
            })
            return {
                "success": True,
                "alreadyUnlocked": False,
                "item_id": request.item_id,
                "price": price,
                "status": item["status"],
                "newBalance": new_total,
                "unlocked_items": new_unlocked,
            }

        result = _run_transaction(db, work)
        if not result.get("alreadyUnlocked"):
            _invalidate_leaderboard()
        return result
    except HTTPException:
        raise
    except Exception:
        logger.exception("store purchase failed")
        raise HTTPException(status_code=500, detail="Could not complete the purchase. Please try again later.")


@router.post("/profile/avatar")
def select_avatar(request: AvatarSelect, current_user: dict = Depends(enforce_write_rate_limit)):
    """Set the profile avatar -- the avatar unlock enforcement point.

    Only an avatar the user actually unlocked (server record) can be
    selected; anything else is 403. ``avatar_id: null`` (or "default")
    clears back to the default avatar. The choice is stored
    server-side as ``selectedAvatar`` (client writes are blocked by
    firestore.rules), so a tampered client cannot wear an avatar it
    never bought.
    """
    uid = require_same_uid(current_user, request.uid)
    avatar_id = request.avatar_id
    if avatar_id in (None, "", "default"):
        avatar_id = None
    elif avatar_id not in STORE_CATALOG or STORE_CATALOG[avatar_id]["kind"] != "avatar":
        raise HTTPException(status_code=400, detail="Unknown avatar.")
    try:
        db = firestore.client()
        user_ref = db.collection("users").document(uid)

        def work(transaction):
            user_doc = txn_get(transaction, user_ref)
            if not user_doc.exists:
                raise HTTPException(
                    status_code=409,
                    detail="Profile not found. Please sign in again.",
                )
            data = user_doc.to_dict() or {}
            if avatar_id is not None and not has_unlock(data, avatar_id):
                raise HTTPException(
                    status_code=403,
                    detail="This avatar is locked. Unlock it in the store first.",
                )
            _balance, migration = _migration_updates(data)
            transaction.set(
                user_ref,
                {**migration, "selectedAvatar": avatar_id},
                merge=True,
            )
            return {
                "success": True,
                "selectedAvatar": avatar_id,
                "unlocked_items": _unlocked_items(data),
            }

        return _run_transaction(db, work)
    except HTTPException:
        raise
    except Exception:
        logger.exception("avatar select failed")
        raise HTTPException(status_code=500, detail="Could not update your avatar. Please try again later.")


# --- Server-scored mock test (P2) --------------------------------------
# Flow: POST /users/mock/start -> server picks the questions, shuffles
# question + option order, stores the attempt (mockAttempts/{id},
# server-only collection) and returns questions WITHOUT the answer
# key. POST /users/mock/submit -> server scores (+4/-1/0), awards
# 50 + 2*correct once per attempt and at most once per UTC day, and
# only then reveals correct answers/explanations. The old
# client-asserted /users/mock-claim is retired (410, no coins).


def _mock_claim_id(uid: str, difficulty: str) -> str:
    """Per-(user, difficulty) active-attempt claim doc id (DB-09).

    Assessment/battle already claim their active slot in a
    transaction; mock start used to query-then-set with no claim,
    so concurrent starts minted several in-progress attempts.
    Per-difficulty keeps the old semantics (a standard attempt
    does not block an advanced one).
    """
    return f"{uid}__{difficulty}"


def _mock_resumable(attempt: dict, uid: str, difficulty: str,
                    now: int) -> bool:
    if attempt.get("uid") != uid:
        return False
    if attempt.get("status") != "in_progress":
        return False
    if attempt.get("difficulty", "standard") != difficulty:
        return False
    try:
        return int(attempt.get("expiresAtEpoch", 0)) > now
    except (TypeError, ValueError):
        return False


def _mock_start_response(attempt_id: str, attempt: dict,
                         resumed: bool):
    """Public start payload from a stored attempt, or None."""
    bank_by = bank_by_id()
    questions = []
    for qid in attempt.get("questionIds") or []:
        question = bank_by.get(qid)
        if question is None:
            continue
        order = (attempt.get("optionOrders") or {}).get(qid) or list(
            range(len(question["options"]))
        )
        questions.append(public_question(
            question, [question["options"][i] for i in order]
        ))
    if not questions:
        return None
    response = {
        "success": True,
        "attemptId": attempt_id,
        "difficulty": attempt.get("difficulty", "standard"),
        "total": len(questions),
        "maxScore": len(questions) * MOCK_MARKS_CORRECT,
        "durationSeconds": (
            attempt.get("durationSeconds")
            or len(questions) * MOCK_SECONDS_PER_QUESTION
        ),
        "startedAtEpoch": attempt.get("createdAtEpoch"),
        "expiresAtEpoch": attempt.get("expiresAtEpoch"),
        "questions": questions,
    }
    if resumed:
        response["resumed"] = True
    return response



# --- Mock mistake analysis ---------------------------------------------
# Har galat/chhoda sawal mistakeBank mein jaata hai (pehle sirf quiz.js
# likhta tha, mock ke galat sawal revision mein aate hi nahi the) aur
# student wajah chun sakta hai: concept / calculation / time / silly.
# System sirf ANDAZA deta hai (suggestedReason) asal samay + jawab se;
# student ka chuna mistakeReason hi sach hai, suggestion kabhi usey
# overwrite nahi karta. Thresholds frontend lib/mistakeReason.js se
# milte hain.
MISTAKE_REASONS = ("concept", "calculation", "time", "silly")
# 20s se kam mein galat = padha hi nahi theek se (silly/rushed).
MISTAKE_FAST_SECONDS = 20
# Budget (180s) ka dugna kha kar bhi galat = samay mein phansa.
MISTAKE_SLOW_SECONDS = 2 * MOCK_SECONDS_PER_QUESTION

_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")
_FRACTION_RE = re.compile(r"^(-?\d+(?:\.\d+)?)\s*/\s*(-?\d+(?:\.\d+)?)$")


def _parse_option_number(text):
    """Option text se pehla number (fraction bhi); na mile toh None."""
    if not isinstance(text, str):
        return None
    stripped = text.strip().replace(",", "")
    frac = _FRACTION_RE.match(stripped)
    if frac:
        denominator = float(frac.group(2))
        return float(frac.group(1)) / denominator if denominator else None
    match = _NUMBER_RE.search(stripped)
    return float(match.group(0)) if match else None


def _numerically_close(selected_text, correct_text) -> bool:
    """Chuna jawab sahi ke paas hai = calculation slip ka sanket.

    Sign flip, 10% ke andar, ya 10/100/1000 ke factor par — ye teen
    asal calculation galtiyon ke aam roop hain. Barabar number close
    nahi hai (woh sahi hota ya unit ka farq hai, andaza nahi lagayenge).
    """
    selected = _parse_option_number(selected_text)
    correct = _parse_option_number(correct_text)
    if selected is None or correct is None or selected == correct:
        return False
    if correct == 0:
        return abs(selected) <= 1
    if selected == -correct:
        return True
    ratio = abs(selected / correct)
    if 0.9 <= ratio <= 1.1:
        return True
    return any(
        abs(ratio - factor) / factor <= 0.02
        or abs(ratio - 1 / factor) * factor <= 0.02
        for factor in (10, 100, 1000)
    )


def _suggested_mistake_reason(selected_text, correct_text, is_correct,
                              selected_index, time_spent_seconds):
    """Samay + jawab se wajah ka andaza, ya None (student hi chune)."""
    if is_correct:
        return None
    spent = time_spent_seconds if isinstance(
        time_spent_seconds, int) else None
    if selected_index is None:
        # Poora budget kha kar chhoda = samay mein atka; bina samay
        # data ke chhode sawal ki wajah ka andaza imaandaar nahi.
        if spent is not None and spent >= MOCK_SECONDS_PER_QUESTION:
            return "time"
        return None
    if _numerically_close(selected_text, correct_text):
        return "calculation"
    if spent is None:
        return None
    if spent <= MISTAKE_FAST_SECONDS:
        return "silly"
    if spent >= MISTAKE_SLOW_SECONDS:
        return "time"
    if spent >= MOCK_SECONDS_PER_QUESTION:
        return "concept"
    return None


def _mistake_review_dates(now: datetime) -> list:
    # quiz.js wala hi 3/7/14 din ka schedule.
    return [
        (now + timedelta(days=days)).isoformat()
        for days in (3, 7, 14)
    ]


def _mistake_bank_data(existing, uid, question, user_answer,
                       suggested_reason, reason, source, now):
    """mistakeBank doc ka data: naya create ya review-cycle reset.

    Deterministic doc id {uid}_{questionId} (DB-04) — ek sawal, ek
    doc. Dobara galat hone par schedule restart hota hai aur purani
    chuni wajah saaf hoti hai (nayi galti, nayi wajah); suggestion
    taaza rehta hai. Caps frontend buildMistakePayload/rules se milte
    hain taaki client baad mein bhi doc padh/update kar sake.
    """
    dates = _mistake_review_dates(now)
    if existing:
        return {
            "userAnswer": (user_answer or "")[:2000],
            "addedAt": now,
            "nextReviewDate": dates[0],
            "reviewSchedule": dates,
            "reviewCount": 0,
            "mastered": False,
            "suggestedReason": suggested_reason,
            "mistakeReason": reason,
            "source": source,
        }
    return {
        "userId": uid,
        "questionId": question["id"],
        "question": str(question.get("question") or "")[:5000],
        "options": [
            str(option)[:1000]
            for option in (question.get("options") or [])[:10]
        ],
        "correctAnswer": str(question.get("correctAnswer") or "")[:2000],
        "userAnswer": (user_answer or "")[:2000],
        "explanation": str(question.get("explanation") or "")[:10000],
        "subject": str(question.get("subject") or "General")[:100],
        "topic": str(question.get("topic") or "Unknown")[:100],
        "addedAt": now,
        "nextReviewDate": dates[0],
        "reviewSchedule": dates,
        "reviewCount": 0,
        "mastered": False,
        "suggestedReason": suggested_reason,
        "mistakeReason": reason,
        "source": source,
    }

@router.post("/mock/start")
def mock_start(
    request: Optional[MockStart] = None,
    current_user: dict = Depends(enforce_write_rate_limit),
):
    """Start a server-scored mock attempt; returns questions, no key.

    A balanced sample of the bank: 25 questions per subject (75
    total, like an NTA paper) drawn at random from the 162-question
    JEE Main 2026 bank -- ``total`` says the real size plainly.
    ``difficulty="advanced"`` is the hard_mock enforcement gate: 409
    while that item is coming_soon, 403 without the unlock once it is
    available.
    """
    request = request or MockStart()
    uid = require_same_uid(current_user, request.uid)
    try:
        db = firestore.client()
        if request.difficulty == "advanced":
            item = STORE_CATALOG["hard_mock"]
            if item["status"] != "available":
                raise HTTPException(
                    status_code=409,
                    detail="The Advanced mock test is coming soon.",
                )
            user_doc = db.collection("users").document(uid).get()
            data = (user_doc.to_dict() or {}) if user_doc.exists else {}
            if not has_unlock(data, "hard_mock"):
                raise HTTPException(
                    status_code=403,
                    detail="The Advanced mock test is locked. Unlock it in the store first.",
                )

        # Resume an unexpired in-progress attempt instead of
        # minting a new one on every retry/refresh (M10). The
        # claim doc is checked first; the bounded query remains
        # as a fallback for pre-claim attempts, and a resumed
        # legacy attempt is adopted into the claim.
        now_check = int(time.time())
        claim_ref = db.collection("mockClaims").document(
            _mock_claim_id(uid, request.difficulty)
        )
        claim_doc = claim_ref.get()
        if claim_doc.exists:
            claimed_id = (claim_doc.to_dict() or {}).get("attemptId")
            if claimed_id:
                doc = db.collection("mockAttempts").document(
                    claimed_id
                ).get()
                attempt = (doc.to_dict() or {}) if doc.exists else {}
                if doc.exists and _mock_resumable(
                    attempt, uid, request.difficulty, now_check
                ):
                    response = _mock_start_response(
                        doc.id, attempt, resumed=True
                    )
                    if response is not None:
                        return response
        for snap in (
            db.collection("mockAttempts")
            .where("uid", "==", uid)
            .where("status", "==", "in_progress")
            .select([
                "uid", "difficulty", "status", "questionIds",
                "optionOrders", "createdAtEpoch", "expiresAtEpoch",
                "durationSeconds",
            ])
            .limit(5)
            .stream()
        ):
            attempt = snap.to_dict() or {}
            if _mock_resumable(
                attempt, uid, request.difficulty, now_check
            ):
                response = _mock_start_response(
                    snap.id, attempt, resumed=True
                )
                if response is not None:
                    claim_ref.set({
                        "uid": uid,
                        "attemptId": snap.id,
                        "difficulty": request.difficulty,
                        "claimedAtEpoch": now_check,
                    })
                    return response
        rng = random.SystemRandom()
        bank = pick_balanced(load_bank(), MOCK_QUESTIONS_PER_SUBJECT, rng)
        attempt_id = uuid.uuid4().hex
        now = int(time.time())
        duration_seconds = min(
            len(bank) * MOCK_SECONDS_PER_QUESTION, MOCK_DURATION_SECONDS
        )
        expires_at = now + duration_seconds + MOCK_SUBMIT_GRACE_SECONDS
        question_ids = []
        option_orders = {}
        for question in bank:
            order = list(range(len(question["options"])))
            rng.shuffle(order)
            question_ids.append(question["id"])
            option_orders[question["id"]] = order
        attempt = {
            "uid": uid,
            "difficulty": request.difficulty,
            "status": "in_progress",
            "questionIds": question_ids,
            "optionOrders": option_orders,
            "createdAtEpoch": now,
            "expiresAtEpoch": expires_at,
            "durationSeconds": duration_seconds,
            # Abandoned-doc cleanup only (DB-02); both nulled on
            # submit so a submitted attempt is never TTL-deleted.
            "expiresAt": datetime.fromtimestamp(expires_at, timezone.utc),
            "cleanupExpiresAt": datetime.fromtimestamp(
                expires_at, timezone.utc
            ),
        }
        attempt_ref = db.collection("mockAttempts").document(attempt_id)

        def claim_work(transaction):
            # Transactional claim (DB-09): concurrent starts race
            # on this one doc; the loser returns the winner's
            # attempt instead of minting a second active attempt.
            claim = txn_get(transaction, claim_ref)
            existing_id = (
                (claim.to_dict() or {}).get("attemptId")
                if claim.exists else None
            )
            if existing_id and existing_id != attempt_id:
                doc = txn_get(transaction, 
                    db.collection("mockAttempts").document(existing_id)
                )
                existing = (doc.to_dict() or {}) if doc.exists else {}
                if doc.exists and _mock_resumable(
                    existing, uid, request.difficulty, now
                ):
                    return existing_id, existing
            transaction.set(attempt_ref, attempt)
            transaction.set(claim_ref, {
                "uid": uid,
                "attemptId": attempt_id,
                "difficulty": request.difficulty,
                "claimedAtEpoch": now,
            })
            return attempt_id, attempt

        final_id, final_attempt = _run_transaction(db, claim_work)
        response = _mock_start_response(
            final_id, final_attempt, resumed=final_id != attempt_id
        )
        if response is None:
            raise HTTPException(
                status_code=500,
                detail="Could not start the mock test. Please try again later.",
            )
        return response
    except HTTPException:
        raise
    except Exception:
        logger.exception("mock start failed")
        raise HTTPException(status_code=500, detail="Could not start the mock test. Please try again later.")


@router.post("/mock/submit")
def mock_submit(request: MockSubmit, current_user: dict = Depends(enforce_write_rate_limit)):
    """Score a mock attempt server-side and award coins once.

    Answers are indexes into the option order mock/start returned.
    Scoring: +4 correct, -1 incorrect, 0 unattempted. Coins:
    50 + 2*correct, once per attempt (repeat submit returns the
    stored result with alreadySubmitted=true and awards 0) and for at
    most one attempt per user per UTC day (later attempts score
    normally with coinAwardEligible=false, amountAwarded=0). No
    percentile is returned: there is no cohort data to compute one
    from, and inventing one was the old lie.
    """
    uid = require_same_uid(current_user, request.uid)
    answers = {}
    for answer in request.answers:
        if answer.questionId in answers:
            raise HTTPException(
                status_code=400,
                detail="Duplicate answer for the same question.",
            )
        answers[answer.questionId] = (
            answer.selectedIndex, answer.timeSpentSeconds)
    try:
        db = firestore.client()
        user_ref = db.collection("users").document(uid)
        attempt_ref = db.collection("mockAttempts").document(request.attemptId)
        bank = bank_by_id()
        today_utc = datetime.now(timezone.utc).date().isoformat()

        def work(transaction):
            attempt_doc = txn_get(transaction, attempt_ref)
            attempt = (attempt_doc.to_dict() or {}) if attempt_doc.exists else {}
            # Missing and someone else's attempt look identical: 404.
            if not attempt_doc.exists or attempt.get("uid") != uid:
                raise HTTPException(
                    status_code=404, detail="Mock attempt not found."
                )
            user_doc = txn_get(transaction, user_ref)
            data = (user_doc.to_dict() or {}) if user_doc.exists else {}
            current, migration = _migration_updates(data)

            if attempt.get("status") == "submitted":
                if migration:
                    transaction.set(user_ref, migration, merge=True)
                stored = dict(attempt.get("result") or {})
                stored["alreadySubmitted"] = True
                stored["amountAwarded"] = 0
                # Runtime F-7: coinsAwarded must not keep showing the
                # first submit's award on a resubmit.
                stored["coinsAwarded"] = 0
                stored["newBalance"] = current
                return stored
            try:
                attempt_expires = int(attempt.get("expiresAtEpoch", 0))
            except (TypeError, ValueError):
                attempt_expires = 0
            if int(time.time()) > attempt_expires:
                raise HTTPException(
                    status_code=410,
                    detail="This mock attempt has expired. Start a new attempt.",
                )

            question_ids = attempt.get("questionIds") or []
            option_orders = attempt.get("optionOrders") or {}
            unknown = set(answers) - set(question_ids)
            if unknown:
                raise HTTPException(
                    status_code=400,
                    detail="Answers contain questions that are not in this attempt.",
                )

            correct = incorrect = unattempted = 0
            results = []
            for qid in question_ids:
                question = bank.get(qid)
                if question is None:  # bank changed mid-attempt; skip safely
                    continue
                order = option_orders.get(qid) or list(
                    range(len(question["options"]))
                )
                shuffled = [question["options"][i] for i in order]
                correct_index = shuffled.index(question["correctAnswer"])
                selected, time_spent = answers.get(qid, (None, None))
                if selected is not None and not (0 <= selected < len(shuffled)):
                    raise HTTPException(
                        status_code=400,
                        detail="Selected option index is out of range.",
                    )
                if selected is None:
                    unattempted += 1
                    is_correct = False
                elif shuffled[selected] == question["correctAnswer"]:
                    # Compare text, not index: two bank questions have
                    # the correct option text duplicated, and picking
                    # either identical option must count as correct.
                    correct += 1
                    is_correct = True
                else:
                    incorrect += 1
                    is_correct = False
                selected_text = (
                    shuffled[selected] if selected is not None else None
                )
                results.append({
                    "questionId": qid,
                    "subject": question["subject"],
                    "topic": question["topic"],
                    "selectedIndex": selected,
                    "correctIndex": correct_index,
                    "correctAnswer": question["correctAnswer"],
                    "isCorrect": is_correct,
                    "hint": question.get("hint", ""),
                    "explanation": question.get("explanation", ""),
                    # Gehra analysis: asal samay + wajah ka andaza.
                    # mistakeReason student baad mein chunta hai
                    # (POST /users/mock/mistake-reason).
                    "timeSpentSeconds": time_spent,
                    "suggestedReason": _suggested_mistake_reason(
                        selected_text, question["correctAnswer"],
                        is_correct, selected, time_spent,
                    ),
                    "mistakeReason": None,
                })

            total = len(results)
            score = (
                correct * MOCK_MARKS_CORRECT
                + incorrect * MOCK_MARKS_INCORRECT
            )
            attempted = correct + incorrect
            # Empty submit earns nothing and does not consume the
            # daily award (M13 alt-account/base-coin farming).
            eligible = (
                attempted > 0
                and data.get("lastMockCoinAwardDate") != today_utc
            )
            award = (
                MOCK_BASE_COINS + MOCK_COINS_PER_CORRECT * correct
                if eligible else 0
            )
            new_total = min(MAX_BALANCE, current + award)
            user_updates = {**migration, "jeeCoins": new_total}
            if eligible:
                user_updates["lastMockCoinAwardDate"] = today_utc
            result = {
                "success": True,
                "attemptId": request.attemptId,
                "alreadySubmitted": False,
                "total": total,
                "correct": correct,
                "incorrect": incorrect,
                "unattempted": unattempted,
                "score": score,
                "maxScore": total * MOCK_MARKS_CORRECT,
                "amountAwarded": award,
                "coinsAwarded": award,
                "coinAwardEligible": eligible,
                "newBalance": new_total,
                "results": results,
            }
            # Galat/chhode sawal mistakeBank mein — wahi transaction,
            # taaki score aur revision list kabhi alag kahani na
            # kahein. Firestore mein saare reads writes se pehle
            # hote hain, isliye existing docs yahan padho.
            now_dt = datetime.now(timezone.utc)
            mistake_writes = []
            for entry in results:
                if entry["isCorrect"]:
                    continue
                question = bank.get(entry["questionId"])
                if question is None:
                    continue
                order = option_orders.get(entry["questionId"]) or list(
                    range(len(question["options"]))
                )
                shuffled = [question["options"][i] for i in order]
                user_answer = (
                    shuffled[entry["selectedIndex"]]
                    if entry["selectedIndex"] is not None else ""
                )
                mistake_ref = db.collection("mistakeBank").document(
                    f"{uid}_{entry['questionId']}"
                )
                existing_doc = txn_get(transaction, mistake_ref)
                mistake_writes.append((
                    mistake_ref,
                    _mistake_bank_data(
                        existing_doc.exists, uid, question, user_answer,
                        entry["suggestedReason"], None, "mock", now_dt,
                    ),
                ))
            result["mistakesSaved"] = len(mistake_writes)
            for mistake_ref, mistake_data in mistake_writes:
                transaction.set(mistake_ref, mistake_data, merge=True)
            transaction.set(user_ref, user_updates, merge=True)
            transaction.set(
                attempt_ref,
                {
                    "status": "submitted",
                    "submittedAtEpoch": int(time.time()),
                    "result": result,
                    # Terminal (DB-02): submitted attempt/result
                    # history must never be TTL-deleted.
                    "expiresAt": None,
                    "cleanupExpiresAt": None,
                },
                merge=True,
            )
            # Audit trail alongside battle awards.
            transaction.set(
                _award_ref(db, uid, "mock", request.attemptId),
                {
                    "uid": uid,
                    "kind": "mock",
                    "refId": request.attemptId,
                    "correct": correct,
                    "total": total,
                    "coins": award,
                    "createdAtEpoch": int(time.time()),
                },
            )
            return result

        result = _run_transaction(db, work)
        if result.get("amountAwarded"):
            _invalidate_leaderboard()
        notify_safely(
            db, uid, "mock_complete", "Mock test complete",
            f"You scored {result.get('score', 0)} "
            f"({result.get('correct', 0)}/{result.get('total', 0)} correct) "
            "in your mock test.",
            idempotency_key=f"mock:{request.attemptId}",
            link="/progress",
        )
        return result
    except HTTPException:
        raise
    except Exception:
        logger.exception("mock submit failed")
        raise HTTPException(status_code=500, detail="Could not submit the mock test. Please try again later.")



@router.post("/mock/mistake-reason")
def mock_mistake_reason(request: MockMistakeReason,
                        current_user: dict = Depends(enforce_write_rate_limit)):
    """Student ki chuni galti-wajah save karo (concept/calculation/
    time/silly, ya null = saaf).

    Sirf apne submitted attempt ke galat/chhode sawal par. Wajah
    attempt result aur mistakeBank dono mein jaati hai; purane
    attempt (mistake-bank feature se pehle ke) ke liye doc yahin
    backfill ho jaata hai, taaki tag kabhi khaali jagah par na lage.
    """
    uid = require_same_uid(current_user, request.uid)
    try:
        db = firestore.client()
        attempt_ref = db.collection("mockAttempts").document(
            request.attemptId)
        bank = bank_by_id()

        def work(transaction):
            attempt_doc = txn_get(transaction, attempt_ref)
            attempt = (attempt_doc.to_dict() or {}) if attempt_doc.exists else {}
            if not attempt_doc.exists or attempt.get("uid") != uid:
                raise HTTPException(
                    status_code=404, detail="Mock attempt not found.")
            if attempt.get("status") != "submitted":
                raise HTTPException(
                    status_code=409,
                    detail="Submit the mock test before tagging mistakes.")
            result = copy.deepcopy(attempt.get("result") or {})
            entry = next(
                (r for r in result.get("results") or []
                 if r.get("questionId") == request.questionId),
                None,
            )
            if entry is None:
                raise HTTPException(
                    status_code=404,
                    detail="That question is not in this attempt.")
            if entry.get("isCorrect"):
                raise HTTPException(
                    status_code=400,
                    detail="That answer was correct, so it has no mistake reason.")
            entry["mistakeReason"] = request.reason

            question = bank.get(request.questionId)
            mistake_ref = db.collection("mistakeBank").document(
                f"{uid}_{request.questionId}")
            existing_doc = txn_get(transaction, mistake_ref)
            in_bank = existing_doc.exists or question is not None
            transaction.set(
                attempt_ref, {"result": result}, merge=True)
            if existing_doc.exists:
                # Sirf wajah badlo — review schedule student ki
                # mehnat hai, tag karne se restart nahi hoga.
                transaction.set(
                    mistake_ref,
                    {"mistakeReason": request.reason},
                    merge=True,
                )
            elif question is not None:
                order = (attempt.get("optionOrders") or {}).get(
                    request.questionId) or list(
                    range(len(question["options"])))
                shuffled = [question["options"][i] for i in order]
                selected = entry.get("selectedIndex")
                user_answer = (
                    shuffled[selected]
                    if isinstance(selected, int)
                    and 0 <= selected < len(shuffled) else ""
                )
                transaction.set(
                    mistake_ref,
                    _mistake_bank_data(
                        False, uid, question, user_answer,
                        entry.get("suggestedReason"), request.reason,
                        "mock", datetime.now(timezone.utc),
                    ),
                    merge=True,
                )
            return {
                "success": True,
                "questionId": request.questionId,
                "mistakeReason": request.reason,
                "inMistakeBank": in_bank,
            }

        return _run_transaction(db, work)
    except HTTPException:
        raise
    except Exception:
        logger.exception("mock mistake reason failed")
        raise HTTPException(status_code=500, detail="Could not save the mistake reason. Please try again later.")

@router.post("/mock-claim")
def mock_claim_retired(current_user: dict = Depends(enforce_write_rate_limit)):
    """Retired (P2): client-asserted mock coins are no longer awarded.

    The old endpoint trusted the client's ``correct`` count, so a
    fresh attemptId could farm up to 200 coins per call. It now
    awards nothing and points at the server-scored flow. Kept as a
    route (410, not 404) so old clients get a clear signal.
    """
    return JSONResponse(
        status_code=410,
        content={
            "detail": (
                "Mock coins are now awarded by server-side scoring. "
                "Start an attempt with POST /api/v1/users/mock/start "
                "and submit answers to POST /api/v1/users/mock/submit."
            ),
            "code": "mock_claim_retired",
            "requestId": current_request_id(),
        },
    )


@router.post("/save-memory")
def save_memory(request: UpdateMemory, current_user: dict = Depends(enforce_llm_rate_limit)):
    """Save a weak topic to the authenticated user's AI memory.

    Stored prompt-injection defence (app/core/ai_memory.py): topic,
    context, existing stored memory and the model's merged output are
    all treated as untrusted data -- sanitised, JSON-isolated in the
    merge prompt, and sanitised again before storage -- so crafted
    text cannot become a standing instruction in later mentor calls.
    Sync handler: Firestore + AI provider calls are blocking, FastAPI runs this
    in the threadpool instead of stalling the event loop.
    """
    uid = require_same_uid(current_user, request.uid)
    safe_topic = sanitize_untrusted_text(request.topic, 200)
    if not safe_topic:
        raise HTTPException(
            status_code=400,
            detail="Topic must describe a study topic.",
        )
    try:
        db = firestore.client()
        user_ref = db.collection("users").document(uid)
        user_doc = user_ref.get()
        existing_memory = ""
        if user_doc.exists:
            stored = (user_doc.to_dict() or {}).get("ai_memory", "")
            existing_memory = sanitize_untrusted_text(stored, 2000)

        if existing_memory and (os.getenv("NVIDIA_API_KEY") or os.getenv("GROQ_API_KEY")):
            try:
                merged = generate_text(
                    build_memory_merge_prompt(
                        existing_memory, safe_topic, request.context
                    )
                )
                new_memory = sanitize_memory_output(merged)
            except Exception:
                # Any AI provider failure (not only not-configured) falls
                # back to the deterministic merge -- save-memory must
                # not 500 because the merge model hiccuped (M19).
                logger.exception("memory merge failed; using fallback")
                new_memory = ""
            if not new_memory:
                # Model output was empty/unsafe: deterministic merge.
                new_memory = sanitize_untrusted_text(
                    f"{existing_memory} Weak in: {safe_topic}.", 2000
                )
        else:
            new_memory = fallback_memory(safe_topic, request.context)
            if existing_memory:
                new_memory = sanitize_untrusted_text(
                    f"{existing_memory} {new_memory}", 2000
                )

        def work(transaction):
            # Compare-and-write: if another save landed while the LLM
            # merge ran, append this topic to the freshest memory
            # instead of silently overwriting that save.
            fresh_doc = txn_get(transaction, user_ref)
            fresh = ""
            if fresh_doc.exists:
                fresh = sanitize_untrusted_text(
                    (fresh_doc.to_dict() or {}).get("ai_memory", ""), 2000
                )
            final = new_memory
            if fresh and fresh != existing_memory:
                final = sanitize_untrusted_text(
                    f"{fresh} Weak in: {safe_topic}.", 2000
                )
            transaction.set(user_ref, {"ai_memory": final}, merge=True)
            return final

        final_memory = _run_transaction(db, work)
        return {"success": True, "memory": final_memory}
    except HTTPException:
        raise
    except Exception:
        logger.exception("save-memory failed")
        raise HTTPException(status_code=500, detail="Could not save memory. Please try again later.")


LEADERBOARD_FILL_PAGE_SIZE = 500
LEADERBOARD_FILL_SCAN_CAP = 5000


@router.get("/leaderboard")
def get_leaderboard(
    limit: int = Query(default=20, ge=1, le=100),
    current_user: dict = Depends(enforce_read_rate_limit),
):
    """Get top players by JEE Coins for the global leaderboard.

    Authenticated only, limit capped at 100, and other users' uids are
    never returned (SEC-13); ``isCurrentUser`` replaces the uid check
    the frontend used for highlighting its own row.

    Cached (L16): the raw top-N rows are identical for every caller,
    so they are held in-process for LEADERBOARD_CACHE_TTL_SECONDS
    (default 30, 0 disables) keyed by limit; ``isCurrentUser`` is
    rendered per request after the lookup and the doc id used for it
    never leaves the server. Coin-changing handlers invalidate the
    cache (runtime F-3), so purchases/awards show immediately on
    this instance; other instances converge within one TTL
    (app/core/cache.py). Users without a jeeCoins field yet are
    included at 0 instead of vanishing from the board.
    The response itself stays ``Cache-Control: no-store`` because it
    is per-caller.
    """
    try:
        ttl = ttl_from_env("LEADERBOARD_CACHE_TTL_SECONDS", 30)
        cache_key = f"leaderboard:{limit}"
        rows = cache_get(cache_key) if ttl > 0 else None
        if rows is None:
            db = firestore.client()
            # Projection (DB-06): only board fields leave Firestore;
            # ai_memory/assessmentHistory/etc. are never read here.
            board_fields = [
                "displayName", "name", "jeeCoins", "streak",
                "battleWins",
            ]
            users_ref = (
                db.collection("users")
                .order_by(
                    "jeeCoins",
                    direction=firestore.Query.DESCENDING,
                )
                .select(board_fields)
                .limit(limit)
            )
            def _row(doc_id, data):
                name = data.get("displayName", data.get("name", "Anonymous"))
                if not isinstance(name, str) or not name.strip():
                    name = "Anonymous"
                return {
                    "docId": doc_id,
                    "name": name.strip()[:100],
                    "coins": _bounded_int(data.get("jeeCoins", 0)),
                    "streak": _bounded_int(
                        data.get("streak", 0), maximum=MAX_STREAK
                    ),
                    "battleWins": _bounded_int(data.get("battleWins", 0)),
                }

            rows = [
                _row(doc.id, doc.to_dict() or {})
                for doc in users_ref.stream()
            ]
            if len(rows) < limit:
                # Runtime flow 11: order_by("jeeCoins") silently
                # excludes users whose doc has no jeeCoins field yet
                # (fresh signup before first coin event). They belong
                # on the board at 0. Fill scan is doc-id ordered and
                # cursor-paged (DB-07) -- the old unordered
                # limit(500) window silently dropped such users
                # once the collection grew past 500. Scan cap is
                # explicit and logged; session/sync backfills
                # jeeCoins so this scan shrinks over time.
                seen = {row["docId"] for row in rows}
                scanned = 0
                cursor = None
                while (
                    len(rows) < limit
                    and scanned < LEADERBOARD_FILL_SCAN_CAP
                ):
                    page_query = (
                        db.collection("users")
                        .order_by("__name__")
                        .select(board_fields)
                        .limit(LEADERBOARD_FILL_PAGE_SIZE)
                    )
                    if cursor is not None:
                        page_query = page_query.start_after(cursor)
                    docs = list(page_query.stream())
                    if not docs:
                        break
                    scanned += len(docs)
                    cursor = docs[-1]
                    for doc in docs:
                        if len(rows) >= limit:
                            break
                        if doc.id in seen:
                            continue
                        data = doc.to_dict() or {}
                        if "jeeCoins" in data:
                            continue  # ranked query covered them
                        rows.append(_row(doc.id, data))
                    if len(docs) < LEADERBOARD_FILL_PAGE_SIZE:
                        break
                if (
                    scanned >= LEADERBOARD_FILL_SCAN_CAP
                    and len(rows) < limit
                ):
                    logger.warning(
                        "leaderboard fill scan cap hit scanned=%d "
                        "rows=%d limit=%d",
                        scanned, len(rows), limit,
                    )
                rows.sort(key=lambda row: -row["coins"])
            if ttl > 0:
                cache_set(cache_key, rows, ttl)

        leaderboard = [
            {
                "rank": rank,
                "name": row["name"],
                "coins": row["coins"],
                "streak": row["streak"],
                "battleWins": row["battleWins"],
                "isCurrentUser": row["docId"] == current_user.get("uid"),
            }
            for rank, row in enumerate(rows, start=1)
        ]
        return {"leaderboard": leaderboard}
    except HTTPException:
        raise
    except Exception:
        logger.exception("leaderboard failed")
        raise HTTPException(status_code=500, detail="Could not load the leaderboard. Please try again later.")


@router.post("/update-streak")
def update_streak(
    uid: Optional[str] = Query(default=None, max_length=128),
    current_user: dict = Depends(enforce_write_rate_limit),
):
    """Update daily login streak for the authenticated user.

    Transactional (P3): the old read-then-write let two concurrent
    calls both see "not counted today" and both award the daily
    coins/bonus. The day boundary is UTC, matching the mock daily
    coin cap, instead of the server's local timezone.
    """
    uid = require_same_uid(current_user, uid)
    try:
        db = firestore.client()
        user_ref = db.collection("users").document(uid)
        today = datetime.now(timezone.utc).date()
        today_str = today.isoformat()
        yesterday_str = (today - timedelta(days=1)).isoformat()

        def work(transaction):
            user_doc = txn_get(transaction, user_ref)
            if not user_doc.exists:
                # displayName from the verified token (runtime flow
                # 13): a streak-created doc used to show "Anonymous"
                # on the leaderboard until a login merge happened.
                new_doc = {"streak": 1, "lastActiveDate": today_str,
                           "jeeCoins": 10}
                name = _battle_display_name(db, current_user, uid)
                if name and name != "Player":
                    new_doc["displayName"] = name
                transaction.set(user_ref, new_doc, merge=True)
                return {"streak": 1, "bonus": 0, "dailyCoins": 10,
                        "newBalance": 10}
            data = user_doc.to_dict() or {}
            last_active = data.get("lastActiveDate", "")
            current_streak = _bounded_int(
                data.get("streak", 0), maximum=MAX_STREAK
            )
            # Legacy stranded coins merge on this daily call too.
            current_coins, migration = _migration_updates(data)
            if last_active == today_str:
                if migration:
                    transaction.set(user_ref, migration, merge=True)
                return {
                    "streak": current_streak,
                    "message": "Already counted today",
                    "newBalance": current_coins,
                }
            if last_active == yesterday_str:
                new_streak = min(MAX_STREAK, current_streak + 1)
            else:
                new_streak = 1  # Reset (incl. malformed stored date)
            bonus = 0
            if new_streak == 7:
                bonus = 100
            elif new_streak == 30:
                bonus = 500
            elif new_streak % 7 == 0:
                bonus = 50
            new_coins = min(MAX_BALANCE, current_coins + 10 + bonus)
            updates = {**migration, "streak": new_streak,
                       "lastActiveDate": today_str, "jeeCoins": new_coins}
            if not data.get("displayName"):
                name = _battle_display_name(db, current_user, uid)
                if name and name != "Player":
                    updates["displayName"] = name
            transaction.set(user_ref, updates, merge=True)
            return {
                "streak": new_streak,
                "bonus": bonus,
                "dailyCoins": 10,
                "newBalance": new_coins,
            }

        result = _run_transaction(db, work)
        if result.get("dailyCoins") or result.get("bonus"):
            _invalidate_leaderboard()
        streak = result.get("streak")
        if isinstance(streak, int) and streak >= 7 and (streak % 7 == 0 or streak == 30):
            # Milestone din hi notify hota hai (roz nahi -- spam).
            # Same-day repeat call bhi same key se dedupe ho jaati hai.
            notify_safely(
                db, uid, "streak_milestone",
                f"{streak}-day streak!",
                f"You have studied {streak} days in a row. "
                "Keep the streak going.",
                idempotency_key=f"streak:{streak}:{today_str}",
                link="/dashboard",
            )
        return result
    except HTTPException:
        raise
    except Exception:
        logger.exception("update-streak failed")
        raise HTTPException(status_code=500, detail="Could not update streak. Please try again later.")
