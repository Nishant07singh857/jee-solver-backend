"""Server-scored 1v1 battle: pure rules (P3).

The battle used to be client-scored: ``frontend/pages/battle.js``
picked Physics questions from the bundled JSON (answer key included),
wrote both scores into the Firestore battle doc itself, and only the
coin award was server-verified (against those client-written scores).

Now the server owns the whole battle:

- Matchmaking, question selection and option shuffling happen here
  from the same 29-question bank the mock uses
  (``app/services/mock_bank.py`` -- Physics 13 / Chemistry 8 /
  Maths 8; no questions invented). The public battle document carries
  only the answer-key-free question view (no id, no correctAnswer,
  no hint/explanation); the correct indexes live in the server-only
  ``battlePrivate/{battleId}`` document, which Firestore rules
  default-deny to clients.
- Each question has a server deadline (``QUESTION_SECONDS`` from when
  the server opened it). Answers after the deadline are rejected;
  the speed bonus is computed from server time, never a client timer.
- Scoring (unchanged from the old client rule): correct =
  10..100 scaled by time remaining, wrong = -20, timeout = 0.
- Winner and coins are decided by the server at finish, with the P1
  rewards (win 50 / tie 25 / loss 10, ``COIN_REWARDS`` in
  ``endpoints/users.py``), awarded exactly once per player per battle
  through the same ``coinAwards`` idempotency docs as before.
- There is no bot and no rating/Elo: matchmaking is first-come
  against a real waiting player, a waiting room expires after
  ``WAITING_TTL_SECONDS``, and the UI says so honestly. No rating is
  shown or stored because no rating system exists.

This module is the pure, testable core; the Firestore transaction
orchestration lives in the battle section of
``app/api/v1/endpoints/users.py``.
"""

from __future__ import annotations

import random

BATTLE_QUESTION_COUNT = 5
QUESTION_SECONDS = 30
# Reveal window after both players have locked an answer, before the
# server advances (the old client waited 2s so players could see the
# correct option; the key is only revealed once both answers are in).
REVEAL_SECONDS = 2
# A waiting room nobody joins expires; the client then re-queues.
# No bot is substituted -- ever.
WAITING_TTL_SECONDS = 60

POINTS_WRONG = -20
POINTS_CORRECT_MIN = 10
POINTS_CORRECT_MAX = 100


def pick_battle_questions(bank: list[dict], rng: random.Random | None = None):
    """Pick the battle set; return (public_questions, private_record).

    ``public_questions`` is safe to store in the client-readable
    battle doc: subject/topic/question/options only -- no question
    id (so the bundled practice data cannot be keyed by id), no
    answer key, no hint/explanation. Options are shuffled once, the
    same order for both players (fairness); ``private_record`` maps
    each position to its question id and correct option index and
    must only ever be stored server-side.
    """
    rng = rng or random.SystemRandom()
    chosen = rng.sample(bank, min(BATTLE_QUESTION_COUNT, len(bank)))
    public = []
    private = []
    for question in chosen:
        order = list(range(len(question["options"])))
        rng.shuffle(order)
        options = [question["options"][i] for i in order]
        public.append(
            {
                "subject": question["subject"],
                "topic": question["topic"],
                "question": question["question"],
                "options": options,
            }
        )
        private.append(
            {
                "questionId": question["id"],
                "correctIndex": options.index(question["correctAnswer"]),
                # All indexes whose text is the correct answer, so
                # scoring never depends on which identical option a
                # player picked (defence in depth; bank validation
                # now rejects duplicates outright).
                "correctIndexes": [
                    i for i, o in enumerate(options)
                    if o == question["correctAnswer"]
                ],
            }
        )
    return public, private


def score_answer(*, is_correct: bool, seconds_remaining: float) -> int:
    """Points for one locked answer, from server-measured time left.

    Preserves the old client rule (max 100 for an instant answer,
    min 10 for a last-second correct answer, -20 wrong), but the
    remaining time now comes from the server deadline.
    """
    if not is_correct:
        return POINTS_WRONG
    remaining = max(0.0, min(float(QUESTION_SECONDS), seconds_remaining))
    scaled = int(remaining * POINTS_CORRECT_MAX / QUESTION_SECONDS)
    return max(POINTS_CORRECT_MIN, min(POINTS_CORRECT_MAX, scaled))



def is_correct_index(private_question: dict, selected) -> bool:
    """True if ``selected`` is any correct option index."""
    if selected is None:
        return False
    indexes = private_question.get("correctIndexes")
    if isinstance(indexes, list) and indexes:
        return selected in indexes
    return selected == private_question.get("correctIndex")


def advance_due(battle: dict, now: float) -> bool:
    """Whether the server may move a playing battle to the next state.

    Due when the question deadline has passed (unanswered players
    time out for 0), or both players answered and the reveal window
    has elapsed. Not due while anyone can still legitimately answer.
    """
    if battle.get("status") != "playing":
        return False
    player1 = battle.get("player1") or {}
    player2 = battle.get("player2") or {}
    if player1.get("answered") and player2.get("answered"):
        both_at = battle.get("bothAnsweredAtEpoch")
        if isinstance(both_at, (int, float)) and now >= both_at + REVEAL_SECONDS:
            return True
    deadline = battle.get("questionDeadlineEpoch")
    return isinstance(deadline, (int, float)) and now >= deadline
