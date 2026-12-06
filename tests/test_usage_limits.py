import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from mongomock_motor import AsyncMongoMockClient

from app.db import mongo
from app.services import usage_limits
from app.services.usage_limits import UsageLimitExceeded


@pytest.fixture
def usage_db(monkeypatch):
    monkeypatch.setattr(mongo, "db", AsyncMongoMockClient(tz_aware=True)["usage-test"])


def run(coro):
    return asyncio.run(coro)


def test_free_chat_quota_resets_daily_and_after_fifteen_days(usage_db):
    account = {
        "user_key": -10,
        "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
    }
    now = datetime(2026, 1, 1, 10, tzinfo=timezone.utc)

    async def scenario():
        for _ in range(10):
            current = await usage_limits.consume(account, "chat", now=now)
        assert current["chat"]["daily_used"] == 10
        assert current["chat"]["period_used"] == 10
        with pytest.raises(UsageLimitExceeded, match="Дневной лимит"):
            await usage_limits.consume(account, "chat", now=now)

        for day in range(1, 10):
            next_day = now + timedelta(days=day)
            for _ in range(10):
                current = await usage_limits.consume(account, "chat", now=next_day)
        assert current["chat"]["period_used"] == 100
        with pytest.raises(UsageLimitExceeded, match="Лимит на период"):
            await usage_limits.consume(account, "chat", now=now + timedelta(days=10))

        period_end = await usage_limits.snapshot(account, now=now + timedelta(days=15))
        assert period_end["chat"]["period_used"] == 0

    run(scenario())


def test_search_daily_limit_depends_on_plan(usage_db):
    now = datetime.now(timezone.utc)
    expected_limits = {
        "free": 4,
        "sprint": 7,
        "full_search": 9,
        "career_growth": 4,
    }

    async def scenario():
        for index, (plan, expected) in enumerate(expected_limits.items()):
            account = {
                "user_key": -20 - index,
                "plan": plan,
                "created_at": now,
                "subscription_started_at": now,
                "subscription_expires_at": now + timedelta(days=30),
            }
            if plan == "free":
                account.pop("subscription_expires_at")
            for _ in range(expected):
                usage = await usage_limits.consume(account, "search", now=now)
            assert usage["search"]["daily_limit"] == expected
            assert usage["search"]["daily_used"] == expected
            assert usage["search"]["period_limit"] is None
            with pytest.raises(UsageLimitExceeded):
                await usage_limits.consume(account, "search", now=now)

    run(scenario())


def test_paid_plan_quotas_and_voice_session_reservation(usage_db):
    now = datetime.now(timezone.utc)
    sprint = {
        "user_key": -11,
        "plan": "sprint",
        "created_at": now - timedelta(days=3),
        "subscription_started_at": now - timedelta(days=3),
        "subscription_expires_at": now + timedelta(days=12),
    }

    async def scenario():
        usage = await usage_limits.snapshot(sprint, now=now)
        assert usage["chat"]["daily_limit"] == 50
        assert usage["chat"]["period_limit"] == 700
        assert usage["analysis"]["daily_limit"] == 25
        assert usage["analysis"]["period_limit"] == 200
        assert usage["voice"]["daily_limit"] == 10
        assert usage["voice"]["period_limit"] == 15
        assert usage["voice"]["session_limit"] == 5

        after_session = await usage_limits.consume(
            sprint, "voice", amount=usage_limits.LIVE_SESSION_MINUTES, now=now
        )
        assert after_session["voice"]["daily_used"] == 5
        assert after_session["voice"]["period_used"] == 5
        assert await usage_limits.refund(
            sprint, "voice", amount=usage_limits.LIVE_SESSION_MINUTES, now=now
        )
        refunded = await usage_limits.snapshot(sprint, now=now)
        assert refunded["voice"]["daily_used"] == 0
        assert refunded["voice"]["period_used"] == 0

    run(scenario())


def test_thirty_day_plan_uses_monthly_quotas(usage_db):
    now = datetime.now(timezone.utc)
    account = {
        "user_key": -12,
        "plan": "full_search",
        "subscription_started_at": now - timedelta(days=4),
        "subscription_expires_at": now + timedelta(days=26),
    }

    async def scenario():
        usage = await usage_limits.snapshot(account, now=now)
        assert usage["chat"]["daily_limit"] == 80
        assert usage["chat"]["period_limit"] == 1500
        assert usage["analysis"]["period_limit"] == 400
        assert usage["voice"]["period_limit"] == 35

    run(scenario())
