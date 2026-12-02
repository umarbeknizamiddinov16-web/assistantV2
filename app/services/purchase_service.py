import asyncio
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from app.config import settings
from app.db import mongo
from app.services.email_service import EmailDeliveryError, send_email

SPRINT_DAYS = 15
PIN_MINUTES = 10
MAX_PIN_ATTEMPTS = 5
EMAIL_NOT_CONFIGURED = (
    "Не настроена отправка PIN: задайте на сервере GMAIL_ADDRESS "
    "(адрес отправителя) и GMAIL_APP_PASSWORD (пароль приложения Google). "
    "PIN будет отправлен на email, указанный при регистрации."
)
PURCHASES_DISABLED = (
    "Активация тарифов отключена: реальная платежная система ещё не подключена."
)
PLANS = {
    "sprint": {"title": "Sprint", "days": 15},
    "full_search": {"title": "Полный поиск", "days": 30},
    "career_growth": {"title": "Карьерный рост", "days": 30},
}


class PurchaseError(Exception):
    """Purchase confirmation could not be completed."""


def ensure_purchase_flow_enabled() -> None:
    if settings.app_env != "development":
        raise PurchaseError(PURCHASES_DISABLED)


def ensure_email_configured() -> None:
    ensure_purchase_flow_enabled()
    if not settings.purchase_demo_mode and (not settings.gmail_address or not settings.gmail_app_password):
        raise PurchaseError(EMAIL_NOT_CONFIGURED)


def _pin_hash(account_id, pin: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}:{account_id}:{pin}".encode()).hexdigest()


def _send_email(to: str, pin: str, plan_title: str = "Sprint", plan_days: int = SPRINT_DAYS) -> None:
    ensure_email_configured()
    body = (
        f"Ваш PIN: {pin}\n\n"
        f"Введите его в SmartAI в течение {PIN_MINUTES} минут.\n"
        f"Это тестовая активация тарифа «{plan_title}» на {plan_days} дней: деньги не списываются."
    )
    try:
        send_email(to, f"PIN для активации тарифа «{plan_title}» SmartAI", body)
    except EmailDeliveryError as e:
        raise PurchaseError("Не удалось отправить PIN через Gmail. Проверьте настройки почты и попробуйте ещё раз.") from e


async def request_pin(account: dict, plan: str = "sprint") -> None:
    if plan not in PLANS:
        raise PurchaseError("Выбран неизвестный тариф.")
    ensure_email_configured()
    now = datetime.now(timezone.utc)
    previous = await mongo.purchase_pins.find_one({"_id": account["_id"]})
    created_at = previous.get("created_at") if previous else None
    if created_at and created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    in_window = bool(created_at and now - created_at < timedelta(hours=1))
    request_count = previous.get("request_count", 0) if previous and in_window else 0
    if request_count >= 3:
        raise PurchaseError("PIN можно запрашивать не чаще трёх раз в час.")
    window_start = created_at if in_window else now
    request_id = secrets.token_hex(16)
    pin_record = {
        "request_id": request_id,
        "demo_mode": settings.purchase_demo_mode,
        "plan": plan,
        "expires_at": now + timedelta(minutes=PIN_MINUTES),
        "cleanup_at": window_start + timedelta(hours=1),
        "attempts": 0,
        "created_at": window_start,
        "request_count": request_count + 1,
    }
    if not settings.purchase_demo_mode:
        pin = f"{secrets.randbelow(1_000_000):06d}"
        salt = secrets.token_hex(16)
        pin_record["pin_hash"] = _pin_hash(account["_id"], pin, salt)
        pin_record["pin_salt"] = salt
    pin_update = {"$set": pin_record}
    if settings.purchase_demo_mode:
        pin_update["$unset"] = {"pin_hash": "", "pin_salt": ""}
    await mongo.purchase_pins.update_one({"_id": account["_id"]}, pin_update, upsert=True)
    if not settings.purchase_demo_mode:
        await asyncio.to_thread(
            _send_email, account["email"], pin, PLANS[plan]["title"], PLANS[plan]["days"]
        )


async def confirm_pin(account_id, pin: str) -> tuple[str, datetime]:
    ensure_purchase_flow_enabled()
    if len(pin) != 6 or not pin.isdigit():
        raise PurchaseError("Введите шестизначный PIN.")
    now = datetime.now(timezone.utc)
    record = await mongo.purchase_pins.find_one(
        {"_id": account_id, "expires_at": {"$gt": now}, "attempts": {"$lt": MAX_PIN_ATTEMPTS}}
    )
    if not record:
        raise PurchaseError("PIN истёк или больше недоступен. Запросите новый.")
    demo_mode = record.get("demo_mode", False)
    record_match = (
        {"request_id": record["request_id"]}
        if record.get("request_id")
        else {"pin_hash": record["pin_hash"]}
    )
    if not demo_mode and not hmac.compare_digest(
        record["pin_hash"], _pin_hash(account_id, pin, record["pin_salt"])
    ):
        await mongo.purchase_pins.update_one(
            {"_id": account_id, **record_match, "attempts": {"$lt": MAX_PIN_ATTEMPTS}},
            {"$inc": {"attempts": 1}},
        )
        raise PurchaseError("Неверный PIN.")
    plan = record.get("plan", "sprint")
    if plan not in PLANS:
        raise PurchaseError("Для этого PIN не найден тариф. Запросите новый.")
    consume_filter = {
        "_id": account_id,
        "expires_at": {"$gt": now},
    }
    consume_filter.update(record_match)
    consumed = await mongo.purchase_pins.find_one_and_delete(consume_filter)
    if not consumed:
        raise PurchaseError("PIN уже использован или истёк. Запросите новый.")

    account = await mongo.web_accounts.find_one({"_id": account_id})
    if not account:
        raise PurchaseError("Аккаунт не найден.")
    current_expiry = account.get("subscription_expires_at")
    if current_expiry and current_expiry.tzinfo is None:
        current_expiry = current_expiry.replace(tzinfo=timezone.utc)
    start = current_expiry if current_expiry and current_expiry > now else now
    expires_at = start + timedelta(days=PLANS[plan]["days"])
    subscription_started_at = account.get("subscription_started_at")
    if not current_expiry or current_expiry <= now or not subscription_started_at:
        subscription_started_at = now
    await mongo.web_accounts.update_one(
        {"_id": account_id},
        {"$set": {
            "plan": plan,
            "subscription_started_at": subscription_started_at,
            "subscription_expires_at": expires_at,
            "updated_at": now,
        }},
    )
    return plan, expires_at
