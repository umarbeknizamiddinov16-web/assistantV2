from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app import repositories as repo

LIVE_SESSION_MINUTES = 5
_DAY_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class UsageSpec:
    daily_limit: int
    period_limit: int | None
    period_days: int | None
    unit: str
    session_limit: int | None = None


class UsageLimitExceeded(Exception):
    """A user has reached a configured AI usage limit."""


def _active_plan(account: dict, now: datetime) -> str:
    expires_at = account.get("subscription_expires_at")
    if expires_at and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at and expires_at > now:
        return account.get("plan") or "sprint"
    return "free"


def _specs_for_plan(plan: str) -> dict[str, UsageSpec]:
    search_daily_limit = {
        "sprint": 7,
        "full_search": 9,
        "career_growth": 4,
    }.get(plan, 4)
    search_unit = "поиска" if search_daily_limit == 4 else "поисков"
    if plan == "sprint":
        chat = UsageSpec(50, 700, 15, "сообщений")
        analysis = UsageSpec(25, 200, 15, "разборов")
        voice = UsageSpec(10, 15, 15, "минут", LIVE_SESSION_MINUTES)
    elif plan in {"full_search", "career_growth"}:
        chat = UsageSpec(80, 1500, 30, "сообщений")
        analysis = UsageSpec(25, 400, 30, "разборов")
        voice = UsageSpec(10, 35, 30, "минут", LIVE_SESSION_MINUTES)
    else:
        chat = UsageSpec(10, 100, 15, "сообщений")
        voice = UsageSpec(5, 15, 15, "минут", LIVE_SESSION_MINUTES)

    specs = {
        "chat": chat,
        "search": UsageSpec(search_daily_limit, None, None, search_unit),
        "voice": voice,
    }
    if plan != "free":
        specs["analysis"] = analysis
    return specs


def _period_key(account: dict, spec: UsageSpec, now: datetime) -> str | None:
    if spec.period_days is None:
        return None
    anchor = account.get("subscription_started_at")
    if not anchor and _active_plan(account, now) != "free":
        expires_at = account.get("subscription_expires_at")
        if expires_at and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at:
            anchor = expires_at - timedelta(days=spec.period_days)
    anchor = anchor or account.get("created_at")
    if anchor and anchor.tzinfo is None:
        anchor = anchor.replace(tzinfo=timezone.utc)
    if not anchor or anchor > now:
        anchor = now
    period_number = max(0, int((now - anchor).total_seconds() // (spec.period_days * _DAY_SECONDS)))
    return f"{spec.period_days}:{anchor.isoformat()}:{period_number}"


def _usage_item(spec: UsageSpec, record: dict | None, day_key: str, period_key: str | None) -> dict:
    record = record or {}
    daily_used = record.get("daily_used", 0) if record.get("day_key") == day_key else 0
    period_used = (
        record.get("period_used", 0)
        if period_key is not None and record.get("period_key") == period_key
        else 0
    )
    return {
        "unit": spec.unit,
        "daily_limit": spec.daily_limit,
        "daily_used": daily_used,
        "daily_remaining": max(0, spec.daily_limit - daily_used),
        "period_limit": spec.period_limit,
        "period_used": period_used,
        "period_remaining": (
            max(0, spec.period_limit - period_used) if spec.period_limit is not None else None
        ),
        "period_days": spec.period_days,
        "session_limit": spec.session_limit,
    }


async def snapshot(account: dict, *, now: datetime | None = None) -> dict[str, dict]:
    now = now or datetime.now(timezone.utc)
    plan = _active_plan(account, now)
    specs = _specs_for_plan(plan)
    day_key = now.strftime("%Y-%m-%d")
    period_keys = {
        feature: _period_key(account, spec, now) for feature, spec in specs.items()
    }
    records = await repo.get_usage_quota_records(account["user_key"], list(specs))
    return {
        feature: _usage_item(spec, records.get(feature), day_key, period_keys[feature])
        for feature, spec in specs.items()
    }


async def consume(
    account: dict,
    feature: str,
    *,
    amount: int = 1,
    now: datetime | None = None,
) -> dict[str, dict]:
    now = now or datetime.now(timezone.utc)
    plan = _active_plan(account, now)
    specs = _specs_for_plan(plan)
    spec = specs.get(feature)
    if spec is None:
        raise UsageLimitExceeded("Этот инструмент недоступен на текущем тарифе.")
    if amount < 1:
        raise ValueError("Usage amount must be positive.")
    if amount > spec.daily_limit or (
        spec.period_limit is not None and amount > spec.period_limit
    ):
        raise ValueError("Usage amount exceeds the configured limit.")

    day_key = now.strftime("%Y-%m-%d")
    period_key = _period_key(account, spec, now)
    record = await repo.consume_usage_quota(
        account["user_key"],
        feature,
        amount=amount,
        daily_limit=spec.daily_limit,
        period_limit=spec.period_limit,
        day_key=day_key,
        period_key=period_key,
    )
    if record is None:
        current = await snapshot(account, now=now)
        usage = current[feature]
        if usage["daily_remaining"] < amount:
            reset = "после 00:00 UTC"
            raise UsageLimitExceeded(
                f"Дневной лимит: {spec.daily_limit} {spec.unit}. Попробуйте снова {reset}."
            )
        raise UsageLimitExceeded(
            f"Лимит на период ({spec.period_days} дней): {spec.period_limit} {spec.unit} исчерпан."
        )
    return await snapshot(account, now=now)


async def refund(
    account: dict,
    feature: str,
    *,
    amount: int,
    now: datetime | None = None,
) -> bool:
    now = now or datetime.now(timezone.utc)
    spec = _specs_for_plan(_active_plan(account, now)).get(feature)
    if spec is None:
        return False
    return await repo.refund_usage_quota(
        account["user_key"],
        feature,
        amount=amount,
        day_key=now.strftime("%Y-%m-%d"),
        period_key=_period_key(account, spec, now),
    )
