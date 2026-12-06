import asyncio
from datetime import datetime, timezone

import pytest
from bson import ObjectId
from mongomock_motor import AsyncMongoMockClient

from app.db import mongo
from app.services import purchase_service
from app.services.purchase_service import PurchaseError


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def purchase_db(monkeypatch):
    monkeypatch.setattr(mongo, "db", AsyncMongoMockClient(tz_aware=True)["purchase-test"])


def test_email_pin_activates_sprint_once_and_counts_wrong_attempts(purchase_db, monkeypatch):
    account_id = ObjectId()
    account = {"_id": account_id, "email": "candidate@example.com"}
    sent = []

    def send_email(address, pin, plan_title, plan_days):
        sent.append((address, pin, plan_title, plan_days))

    monkeypatch.setattr(purchase_service, "_send_email", send_email)
    monkeypatch.setattr(purchase_service.settings, "gmail_address", "sender@example.com")
    monkeypatch.setattr(purchase_service.settings, "gmail_app_password", "test-password")
    monkeypatch.setattr(purchase_service.settings, "app_env", "development")
    monkeypatch.setattr(purchase_service.settings, "purchase_demo_mode", False)

    async def scenario():
        await mongo.web_accounts.insert_one(account)
        await purchase_service.request_pin(account)
        assert sent[0][0] == account["email"]
        with pytest.raises(PurchaseError, match="Неверный PIN"):
            await purchase_service.confirm_pin(account_id, "999999")
        record = await mongo.purchase_pins.find_one({"_id": account_id})
        assert record["attempts"] == 1
        plan, expiry = await purchase_service.confirm_pin(account_id, sent[0][1])
        assert plan == "sprint" and sent[0][2:] == ("Sprint", 15)
        assert expiry > datetime.now(timezone.utc)
        activated = await mongo.web_accounts.find_one({"_id": account_id})
        assert activated["plan"] == "sprint"
        assert abs((activated["subscription_started_at"] - datetime.now(timezone.utc)).total_seconds()) < 2
        assert abs((activated["subscription_expires_at"] - expiry).total_seconds()) < 0.001
        with pytest.raises(PurchaseError, match="истёк или больше недоступен"):
            await purchase_service.confirm_pin(account_id, sent[0][1])

    run(scenario())


def test_pin_request_requires_mail_configuration_outside_demo_mode(purchase_db, monkeypatch):
    account = {"_id": ObjectId(), "email": "candidate@example.com"}
    monkeypatch.setattr(purchase_service.settings, "gmail_address", "")
    monkeypatch.setattr(purchase_service.settings, "gmail_app_password", "")
    monkeypatch.setattr(purchase_service.settings, "app_env", "development")
    monkeypatch.setattr(purchase_service.settings, "purchase_demo_mode", False)

    async def scenario():
        with pytest.raises(PurchaseError, match="GMAIL_ADDRESS.*GMAIL_APP_PASSWORD"):
            await purchase_service.request_pin(account)
        assert await mongo.purchase_pins.count_documents({}) == 0

    run(scenario())


@pytest.mark.parametrize("pin", ["000000", "123456", "999999"])
def test_demo_mode_accepts_any_six_digit_pin_without_sending_email(purchase_db, monkeypatch, pin):
    account_id = ObjectId()
    account = {"_id": account_id, "email": "candidate@example.com"}
    monkeypatch.setattr(purchase_service.settings, "gmail_address", "")
    monkeypatch.setattr(purchase_service.settings, "gmail_app_password", "")
    monkeypatch.setattr(purchase_service.settings, "app_env", "development")
    monkeypatch.setattr(purchase_service.settings, "purchase_demo_mode", True)

    def unexpected_email(*_args, **_kwargs):
        pytest.fail("Demo mode must not send email.")

    monkeypatch.setattr(purchase_service, "_send_email", unexpected_email)

    async def scenario():
        await mongo.web_accounts.insert_one(account)
        await purchase_service.request_pin(account, "full_search")
        record = await mongo.purchase_pins.find_one({"_id": account_id})
        assert record["demo_mode"] is True
        assert record["plan"] == "full_search"
        assert "pin_hash" not in record
        for invalid_pin in ("12345", "12a456", "1234567"):
            with pytest.raises(PurchaseError, match="Введите шестизначный PIN"):
                await purchase_service.confirm_pin(account_id, invalid_pin)
        activated_plan, expiry = await purchase_service.confirm_pin(account_id, pin)
        assert activated_plan == "full_search"
        assert expiry > datetime.now(timezone.utc)
        with pytest.raises(PurchaseError, match="истёк или больше недоступен"):
            await purchase_service.confirm_pin(account_id, pin)

    run(scenario())


@pytest.mark.parametrize(
    ("plan", "title", "days"),
    [("full_search", "Полный поиск", 30), ("career_growth", "Карьерный рост", 30)],
)
def test_pin_activates_selected_plan_and_sends_to_registered_email(
    purchase_db, monkeypatch, plan, title, days
):
    account_id = ObjectId()
    account = {"_id": account_id, "email": "registered@example.com"}
    sent = []

    def send_email(address, pin, plan_title, plan_days):
        sent.append((address, pin, plan_title, plan_days))

    monkeypatch.setattr(purchase_service, "_send_email", send_email)
    monkeypatch.setattr(purchase_service.settings, "gmail_address", "sender@example.com")
    monkeypatch.setattr(purchase_service.settings, "gmail_app_password", "test-password")
    monkeypatch.setattr(purchase_service.settings, "app_env", "development")
    monkeypatch.setattr(purchase_service.settings, "purchase_demo_mode", False)

    async def scenario():
        await mongo.web_accounts.insert_one(account)
        await purchase_service.request_pin(account, plan)
        assert sent[0][0] == account["email"]
        activated_plan, expiry = await purchase_service.confirm_pin(account_id, sent[0][1])
        assert activated_plan == plan
        assert sent[0][2:] == (title, days)
        activated = await mongo.web_accounts.find_one({"_id": account_id})
        assert activated["plan"] == plan
        assert round((expiry - datetime.now(timezone.utc)).total_seconds() / 86400) == days

    run(scenario())


def test_production_cannot_request_or_confirm_free_subscription(purchase_db, monkeypatch):
    account_id = ObjectId()
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(purchase_service.settings, "app_env", "production")
    monkeypatch.setattr(purchase_service.settings, "purchase_demo_mode", True)

    async def scenario():
        await mongo.web_accounts.insert_one({"_id": account_id, "email": "candidate@example.com"})
        with pytest.raises(PurchaseError, match="реальная платежная система ещё не подключена"):
            await purchase_service.request_pin({"_id": account_id, "email": "candidate@example.com"})
        await mongo.purchase_pins.insert_one({
            "_id": account_id,
            "request_id": "preexisting-demo-request",
            "demo_mode": True,
            "plan": "sprint",
            "expires_at": now.replace(year=now.year + 1),
            "attempts": 0,
        })
        with pytest.raises(PurchaseError, match="реальная платежная система ещё не подключена"):
            await purchase_service.confirm_pin(account_id, "123456")
        account = await mongo.web_accounts.find_one({"_id": account_id})
        pin = await mongo.purchase_pins.find_one({"_id": account_id})
        assert "plan" not in account
        assert pin["request_id"] == "preexisting-demo-request"

    run(scenario())


def test_production_password_demo_requires_password_and_activates_selected_plan(
    purchase_db, monkeypatch
):
    account_id = ObjectId()
    account = {"_id": account_id, "email": "candidate@example.com"}
    password = "demo-pass"
    monkeypatch.setattr(purchase_service.settings, "app_env", "production")
    monkeypatch.setattr(purchase_service.settings, "purchase_demo_password", password)
    monkeypatch.setattr(purchase_service.settings, "purchase_demo_mode", False)

    def unexpected_email(*_args, **_kwargs):
        pytest.fail("Password demo mode must not send an email.")

    monkeypatch.setattr(purchase_service, "_send_email", unexpected_email)

    async def scenario():
        await mongo.web_accounts.insert_one(account)
        with pytest.raises(PurchaseError, match="реальная платежная система ещё не подключена"):
            await purchase_service.request_pin(account, "full_search")
        await purchase_service.request_pin(account, "full_search", password_demo=True)
        record = await mongo.purchase_pins.find_one({"_id": account_id})
        assert record["password_mode"] is True
        assert record["plan"] == "full_search"
        assert "pin_hash" not in record
        with pytest.raises(PurchaseError, match="Неверный пароль"):
            await purchase_service.confirm_pin(account_id, "wrong", password_demo=True)
        record = await mongo.purchase_pins.find_one({"_id": account_id})
        assert record["attempts"] == 1
        with pytest.raises(PurchaseError, match="реальная платежная система ещё не подключена"):
            await purchase_service.confirm_pin(account_id, password)
        plan, expiry = await purchase_service.confirm_pin(
            account_id, password, password_demo=True
        )
        assert plan == "full_search"
        assert expiry > datetime.now(timezone.utc)
        activated = await mongo.web_accounts.find_one({"_id": account_id})
        assert activated["plan"] == "full_search"

    run(scenario())
