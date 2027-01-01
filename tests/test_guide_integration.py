"""Guide integration: anti-farming cap + AI output-token cap (mock)."""
import os
from unittest import mock


def test_daily_battle_cap_truncates_and_resets_next_day():
    from app.api.v1.endpoints import users
    now = 1766534400  # fixed epoch
    with mock.patch.dict(os.environ, {"BATTLE_DAILY_COIN_CAP": "300"}):
        allowed, upd = users._daily_battle_award({}, 50, now)
        assert allowed == 50 and upd["battleCoinsToday"] == 50
        allowed, upd = users._daily_battle_award(
            {"battleCoinsDate": upd["battleCoinsDate"], "battleCoinsToday": 280}, 50, now)
        assert allowed == 20 and upd["battleCoinsToday"] == 300
        allowed, _ = users._daily_battle_award(
            {"battleCoinsDate": upd["battleCoinsDate"], "battleCoinsToday": 300}, 50, now)
        assert allowed == 0
        allowed, _ = users._daily_battle_award(
            {"battleCoinsDate": "2000-01-01", "battleCoinsToday": 300}, 50, now)
        assert allowed == 50



def test_ai_output_token_cap_bounds():
    from app.core import ai_client
    with mock.patch.dict(os.environ, {"AI_MAX_OUTPUT_TOKENS": "999999"}):
        assert ai_client._output_token_cap() == 8192
    with mock.patch.dict(os.environ, {"AI_MAX_OUTPUT_TOKENS": "junk"}):
        assert ai_client._output_token_cap() == 4096
    with mock.patch.dict(os.environ, {"AI_MAX_OUTPUT_TOKENS": "512"}):
        assert ai_client._output_token_cap() == 512


