"""Guide Layer 20 notifications tests (all mock, no real Firebase /
email / push call ever).

Covers: preference defaults + own-only read/write + strict
validation, in-app list (own only, newest first, limit bound),
mark-read (own only, idempotent, other user's id = 404),
idempotent creation (duplicate event -> one notification),
preference-aware channel policy (achievement never emails, reminder
skipped when both channels off, weekly gated by its toggle), the
honest env-gated outbox (no provider -> not_configured, never
"sent"; provider named but unimplemented -> failed + backoff), the
retry pass, and the real server-event hooks (mock submit, streak
milestone, battle forfeit) creating exactly one notification.
"""

import pytest
from conftest import USER1_TOKEN, USER2_TOKEN, auth_header

from app.services.notification_service import (
    create_notification,
    retry_pending_notifications,
)

U1 = auth_header(USER1_TOKEN)
U2 = auth_header(USER2_TOKEN)
PREFS = "/api/v1/users/notification-preferences"
NOTIFS = "/api/v1/users/notifications"


@pytest.fixture(autouse=True)
def _no_providers(monkeypatch):
    monkeypatch.delenv("NOTIFICATION_EMAIL_PROVIDER", raising=False)
    monkeypatch.delenv("NOTIFICATION_PUSH_PROVIDER", raising=False)


def _seed_notification(db, doc_id, uid, created, read=False):
    db.store.setdefault("notifications", {})[doc_id] = {
        "uid": uid,
        "type": "mock_complete",
        "title": f"n-{doc_id}",
        "body": "body",
        "link": "/progress",
        "read": read,
        "createdAtEpoch": created,
        "deliveryStatus": "in_app_only",
        "channels": {
            "email": {"status": "skipped"},
            "push": {"status": "skipped"},
        },
    }


# --- Preferences ------------------------------------------------------

def test_preferences_default_opt_in_off(client):
    resp = client.get(PREFS, headers=U1)
    assert resp.status_code == 200, resp.text
    # Opt-in defaults (sweep M15 consent): no email/push/weekly
    # until the user chooses them.
    assert resp.json()["preferences"] == {
        "emailReminders": False,
        "pushReminders": False,
        "weeklyReport": False,
    }


def test_preferences_require_auth(client):
    assert client.get(PREFS).status_code == 401
    assert client.put(PREFS, json={"weeklyReport": False}).status_code == 401
    assert client.get(NOTIFS).status_code == 401


def test_put_preferences_persists_and_is_own_only(client, db):
    resp = client.put(
        PREFS,
        json={"emailReminders": False, "pushReminders": True,
              "weeklyReport": False},
        headers=U1,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["preferences"]["emailReminders"] is False
    assert db.store["users"]["user1"]["notificationPreferences"] == {
        "emailReminders": False,
        "pushReminders": True,
        "weeklyReport": False,
    }
    # user2 untouched, still defaults.
    assert "notificationPreferences" not in db.store["users"]["user2"]
    assert client.get(PREFS, headers=U2).json()["preferences"][
        "weeklyReport"] is False
    # Partial update keeps the other fields.
    resp = client.put(PREFS, json={"weeklyReport": True}, headers=U1)
    assert resp.json()["preferences"] == {
        "emailReminders": False,
        "pushReminders": True,
        "weeklyReport": True,
    }


def test_put_preferences_other_uid_forbidden(client, db):
    resp = client.put(
        PREFS, json={"uid": "user2", "weeklyReport": False}, headers=U1
    )
    assert resp.status_code == 403
    assert "notificationPreferences" not in db.store["users"]["user2"]


@pytest.mark.parametrize("payload", [
    {"emailReminders": "yes"},          # string is not a bool
    {"emailReminders": 1},              # int is not a bool
    {"pushReminders": None, "weeklyReport": "off"},
    {"smsReminders": True},             # unknown field
    {"emailReminders": False, "isAdmin": True},
])
def test_put_preferences_strict_validation(client, payload):
    assert client.put(PREFS, json=payload, headers=U1).status_code == 422


def test_put_preferences_empty_is_400(client):
    assert client.put(PREFS, json={}, headers=U1).status_code == 400


def test_malformed_stored_preferences_fall_back_to_defaults(client, db):
    db.store["users"]["user1"]["notificationPreferences"] = {
        "emailReminders": "nope",
        "weeklyReport": False,
    }
    prefs = client.get(PREFS, headers=U1).json()["preferences"]
    assert prefs == {
        "emailReminders": False,  # junk does not subscribe
        "pushReminders": False,
        "weeklyReport": False,    # real bool honoured
    }


# --- In-app list / read ------------------------------------------------

def test_list_own_only_newest_first_with_unread(client, db):
    _seed_notification(db, "a", "user1", 100)
    _seed_notification(db, "b", "user1", 300)
    _seed_notification(db, "c", "user1", 200, read=True)
    _seed_notification(db, "x", "user2", 999)
    resp = client.get(NOTIFS, headers=U1)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [n["id"] for n in body["notifications"]] == ["b", "c", "a"]
    assert body["unreadCount"] == 2
    assert all(n["title"] != "n-x" for n in body["notifications"])


def test_list_limit_bound(client, db):
    for i in range(5):
        _seed_notification(db, f"n{i}", "user1", 100 + i)
    resp = client.get(f"{NOTIFS}?limit=2", headers=U1)
    assert len(resp.json()["notifications"]) == 2
    assert client.get(f"{NOTIFS}?limit=0", headers=U1).status_code == 422
    assert client.get(f"{NOTIFS}?limit=51", headers=U1).status_code == 422
    assert client.get(f"{NOTIFS}?limit=abc", headers=U1).status_code == 422


def test_mark_read_own_idempotent_other_is_404(client, db):
    _seed_notification(db, "mine", "user1", 100)
    _seed_notification(db, "theirs", "user2", 100)
    resp = client.post(f"{NOTIFS}/mine/read", headers=U1)
    assert resp.status_code == 200, resp.text
    assert resp.json()["alreadyRead"] is False
    assert db.store["notifications"]["mine"]["read"] is True
    again = client.post(f"{NOTIFS}/mine/read", headers=U1)
    assert again.json()["alreadyRead"] is True
    # Someone else's id and a nonexistent id look identical.
    assert client.post(f"{NOTIFS}/theirs/read", headers=U1).status_code == 404
    assert client.post(f"{NOTIFS}/nope/read", headers=U1).status_code == 404
    assert db.store["notifications"]["theirs"]["read"] is False


# --- Creation: idempotency + channel policy + outbox -------------------

def test_duplicate_event_creates_one_notification(db):
    first = create_notification(
        db, "user1", "battle_win", "Won", "Coins added",
        idempotency_key="battle:b1", link="/battle",
    )
    second = create_notification(
        db, "user1", "battle_win", "Won", "Coins added",
        idempotency_key="battle:b1", link="/battle",
    )
    assert first["created"] is True
    assert second["created"] is False
    assert first["id"] == second["id"]
    assert len(db.store["notifications"]) == 1


def test_achievement_never_emails_and_push_is_honest_noop(db):
    db.store["users"]["user1"]["notificationPreferences"] = {
        "emailReminders": True, "pushReminders": True,
        "weeklyReport": True,
    }
    result = create_notification(
        db, "user1", "mock_complete", "Done", "Score 40",
        idempotency_key="mock:m1",
    )
    record = db.store["notifications"][result["id"]]
    assert record["channels"]["email"]["status"] == "skipped"
    # No push provider configured: honest not_configured, never sent.
    assert record["channels"]["push"]["status"] == "not_configured"
    assert record["channels"]["push"]["sentAtEpoch"] is None
    assert record["deliveryStatus"] == "not_configured"


def test_push_preference_off_means_in_app_only(db):
    db.store["users"]["user1"]["notificationPreferences"] = {
        "emailReminders": True, "pushReminders": False,
        "weeklyReport": True,
    }
    result = create_notification(
        db, "user1", "streak_milestone", "7 days", "Keep going",
        idempotency_key="streak:7:2026-12-23",
    )
    record = db.store["notifications"][result["id"]]
    assert record["channels"]["push"]["status"] == "skipped"
    assert record["deliveryStatus"] == "in_app_only"


def test_reminder_skipped_when_both_channels_off(db):
    db.store["users"]["user1"]["notificationPreferences"] = {
        "emailReminders": False, "pushReminders": False,
        "weeklyReport": True,
    }
    result = create_notification(
        db, "user1", "study_reminder", "Revise", "Physics revision due",
        idempotency_key="reminder:2026-12-23",
    )
    assert result["skipped"] is True
    assert not db.store.get("notifications")


def test_weekly_report_gated_by_its_toggle(db):
    db.store["users"]["user1"]["notificationPreferences"] = {
        "emailReminders": True, "pushReminders": True,
        "weeklyReport": False,
    }
    result = create_notification(
        db, "user1", "weekly_report", "Your week", "Summary",
        idempotency_key="weekly:2026-W52",
    )
    assert result["skipped"] is True
    assert not db.store.get("notifications")


def test_configured_but_unimplemented_provider_fails_honestly(db, monkeypatch):
    monkeypatch.setenv("NOTIFICATION_EMAIL_PROVIDER", "some-provider")
    db.store["users"]["user1"]["notificationPreferences"] = {
        "emailReminders": True, "pushReminders": True,
        "weeklyReport": True,
    }
    result = create_notification(
        db, "user1", "weekly_report", "Your week", "Summary",
        idempotency_key="weekly:2026-W52",
    )
    record = db.store["notifications"][result["id"]]
    email = record["channels"]["email"]
    assert email["status"] == "failed"
    assert email["lastError"] == "provider_not_implemented"
    assert email["attempts"] == 1
    assert email["nextRetryAtEpoch"] is not None
    assert email["sentAtEpoch"] is None
    assert record["deliveryStatus"] == "failed"


def test_retry_pass_without_provider_never_fakes_sent(db):
    db.store["users"]["user1"]["notificationPreferences"] = {
        "emailReminders": True, "pushReminders": True,
        "weeklyReport": True,
    }
    create_notification(
        db, "user1", "weekly_report", "Your week", "Summary",
        idempotency_key="weekly:2026-W52",
    )
    summary = retry_pending_notifications(db)
    assert summary["examined"] == 1
    record = next(iter(db.store["notifications"].values()))
    assert record["channels"]["email"]["status"] == "not_configured"
    assert record["channels"]["email"]["attempts"] == 0
    assert record["deliveryStatus"] == "not_configured"


def test_create_notification_rejects_bad_input(db):
    with pytest.raises(ValueError):
        create_notification(db, "user1", "spam_blast", "t", "b")
    with pytest.raises(ValueError):
        create_notification(db, "user1", "battle_win", "x" * 121, "b")
    with pytest.raises(ValueError):
        create_notification(
            db, "user1", "battle_win", "t", "b", link="https://evil.example"
        )


# --- Real server-event hooks -------------------------------------------

def test_mock_submit_creates_one_notification(client, db):
    start = client.post("/api/v1/users/mock/start", json={}, headers=U1)
    assert start.status_code == 200, start.text
    attempt_id = start.json()["attemptId"]
    submit = client.post(
        "/api/v1/users/mock/submit",
        json={"attemptId": attempt_id, "answers": []},
        headers=U1,
    )
    assert submit.status_code == 200, submit.text
    # Repeat submit: same attempt, still exactly one notification.
    client.post(
        "/api/v1/users/mock/submit",
        json={"attemptId": attempt_id, "answers": []},
        headers=U1,
    )
    notes = list(db.store.get("notifications", {}).values())
    assert len(notes) == 1
    assert notes[0]["uid"] == "user1"
    assert notes[0]["type"] == "mock_complete"
    listed = client.get(NOTIFS, headers=U1).json()
    assert listed["unreadCount"] == 1


def test_streak_milestone_notifies_once(client, db):
    from datetime import datetime, timedelta, timezone

    yesterday = (
        datetime.now(timezone.utc).date() - timedelta(days=1)
    ).isoformat()
    db.store["users"]["user1"]["streak"] = 6
    db.store["users"]["user1"]["lastActiveDate"] = yesterday
    resp = client.post("/api/v1/users/update-streak", headers=U1)
    assert resp.status_code == 200, resp.text
    assert resp.json()["streak"] == 7
    client.post("/api/v1/users/update-streak", headers=U1)
    notes = list(db.store.get("notifications", {}).values())
    assert len(notes) == 1
    assert notes[0]["type"] == "streak_milestone"


def test_non_milestone_streak_does_not_notify(client, db):
    resp = client.post("/api/v1/users/update-streak", headers=U1)
    assert resp.status_code == 200, resp.text
    assert not db.store.get("notifications")


def test_battle_forfeit_notifies_both_once(client, db):
    first = client.post(
        "/api/v1/users/battle/matchmake", json={}, headers=U1
    ).json()
    second = client.post(
        "/api/v1/users/battle/matchmake", json={}, headers=U2
    ).json()
    battle_id = first["battleId"]
    assert second["battleId"] == battle_id
    leave = client.post(
        f"/api/v1/users/battle/{battle_id}/leave", json={}, headers=U2
    )
    assert leave.status_code == 200, leave.text
    assert "_justFinished" not in leave.json()
    assert "_justFinished" not in db.store["battles"][battle_id]
    # Repeat leave is a no-op: no duplicate notifications.
    client.post(f"/api/v1/users/battle/{battle_id}/leave", json={}, headers=U2)
    notes = list(db.store.get("notifications", {}).values())
    by_uid = {n["uid"]: n for n in notes}
    assert set(by_uid) == {"user1", "user2"}
    assert by_uid["user1"]["type"] == "battle_win"
    assert by_uid["user2"]["type"] == "battle_result"
    # Loser: in-app only, no push.
    assert by_uid["user2"]["channels"]["push"]["status"] == "skipped"
    assert by_uid["user2"]["deliveryStatus"] == "in_app_only"
