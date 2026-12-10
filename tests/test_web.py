import asyncio
import hashlib
import hmac
import json
import re
from types import SimpleNamespace

import pytest
from bson import ObjectId
from datetime import datetime, timedelta, timezone
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request
from urllib.parse import urlencode

from app import container
from app import repositories as repo
from app.services.ai_service import AIError
from app.services.analysis_service import AnalysisItem, ProfileError
from app.services.chat_service import ChatInputError, ChatResult
from app.web import accounts as acc_mod
from app.web import api as web


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(web.settings, "app_env", "development")
    monkeypatch.setattr(web.settings, "purchase_demo_password", "")
    safety_alerts = _AdminCollection()
    monkeypatch.setattr(web.settings, "gmail_address", "sender@example.com")
    monkeypatch.setattr(web.settings, "gmail_app_password", "app-password")
    monkeypatch.setattr(
        web,
        "mongo",
        SimpleNamespace(
            admin_settings=_AdminCollection(),
            admin_safety_alerts=safety_alerts,
            registration_verifications=_AdminCollection(),
        ),
    )
    sent_codes: dict[str, str] = {}

    def fake_send_email(to, _subject, body):
        import re as _re
        match = _re.search(r"(\d{6})", body)
        if match:
            sent_codes[to.lower()] = match.group(1)

    monkeypatch.setattr(web, "send_email", fake_send_email)

    async def no_moderation_flags(_texts):
        return []

    monkeypatch.setattr(web.chat_moderation, "flagged_categories", no_moderation_flags)
    users: dict[int, dict] = {}
    vacancy = {"_id": ObjectId(), "source_id": "hh_1", "title": "Python-разработчик", "company": "Acme", "url": "https://hh.uz/vacancy/1", "skills": ["Python"]}

    async def get_or_create_user(uid):
        return users.setdefault(uid, {"_id": ObjectId(), "telegram_id": uid, "resume_text": "", "filters": dict(repo.DEFAULT_FILTERS),
                                      "interview_trial_used": False})

    async def set_resume(uid, text):
        users[uid]["resume_text"] = text

    async def set_resume_if_empty(uid, text, name=""):
        if users[uid]["resume_text"]:
            return False
        users[uid]["resume_text"] = text
        users[uid]["resume_name"] = name
        return True

    async def clear_resume(uid):
        users[uid]["resume_text"] = ""

    async def update_filters(uid, **fields):
        users[uid]["filters"].update(fields)

    async def claim_interview_trial(uid):
        user = users[uid]
        if user.get("interview_trial_used"):
            return False
        user["interview_trial_used"] = True
        return True

    interview_sessions = {}
    interview_history = {}
    chat_messages = []
    chat_sessions = {}
    usage_records = {}

    async def get_usage_quota_records(user_key, features):
        return {
            feature: dict(record)
            for (record_user, feature), record in usage_records.items()
            if record_user == user_key and feature in features
        }

    async def consume_usage_quota(
        user_key, feature, *, amount, daily_limit, period_limit, day_key, period_key
    ):
        key = (user_key, feature)
        record = usage_records.setdefault(key, {})
        if record.get("day_key") != day_key:
            record.update(day_key=day_key, daily_used=0)
        current_period = period_key or day_key
        if record.get("period_key") != current_period:
            record.update(period_key=current_period, period_used=0)
        record.setdefault("period_used", 0)
        if record["daily_used"] + amount > daily_limit:
            return None
        if period_limit is not None and record["period_used"] + amount > period_limit:
            return None
        record["daily_used"] += amount
        record["period_used"] += amount
        return dict(record)

    async def refund_usage_quota(user_key, feature, *, amount, day_key, period_key):
        record = usage_records.get((user_key, feature))
        current_period = period_key or day_key
        if not record or record.get("day_key") != day_key or record.get("period_key") != current_period:
            return False
        if record.get("daily_used", 0) < amount or record.get("period_used", 0) < amount:
            return False
        record["daily_used"] -= amount
        record["period_used"] -= amount
        return True

    async def save_interview_session(uid, session):
        interview_sessions[uid] = session

    async def get_interview_session(uid):
        return interview_sessions.get(uid)

    async def clear_interview_session(uid):
        interview_sessions.pop(uid, None)

    async def add_interview_history(uid, record):
        stored = {"_id": ObjectId(), **record}
        interview_history.setdefault(uid, []).append(stored)
        return stored["_id"]

    async def get_interview_history(uid, limit=20):
        return list(reversed(interview_history.get(uid, [])[-limit:]))

    async def clear_interview_history(uid):
        interview_history.pop(uid, None)

    async def create_chat_session(user_id):
        session_id = str(ObjectId())
        session = {
            "_id": ObjectId(session_id),
            "user_id": user_id,
            "title": "Новый чат",
            "preview": "",
            "modes": [],
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        }
        chat_sessions[session_id] = session
        return session

    async def get_chat_session(user_id, session_id):
        session = chat_sessions.get(session_id)
        return session if session and session["user_id"] == user_id else None

    async def get_chat_sessions(user_id, limit=100):
        return sorted(
            (session for session in chat_sessions.values() if session["user_id"] == user_id),
            key=lambda session: session["updated_at"],
            reverse=True,
        )[:limit]

    async def delete_chat_session(user_id, session_id):
        session = await get_chat_session(user_id, session_id)
        if not session:
            return False
        chat_sessions.pop(session_id)
        chat_messages[:] = [
            message for message in chat_messages
            if not (message["user_id"] == user_id and message.get("session_id") == session_id)
        ]
        return True

    async def rename_chat_session(user_id, session_id, title):
        session = await get_chat_session(user_id, session_id)
        if not session:
            return False
        session["title"] = title
        session["updated_at"] = datetime.now(timezone.utc)
        return True

    async def get_last_chat_exchange(user_id, session_id):
        messages = [
            message for message in chat_messages
            if message["user_id"] == user_id and message.get("session_id") == session_id
        ]
        if len(messages) < 2:
            return []
        latest = messages[-2:]
        return latest if (
            [message.get("role") for message in latest] == ["user", "assistant"]
            and all(message.get("mode") != "voice" for message in latest)
        ) else []

    async def add_chat_messages(user_id, messages, *, session_id=None):
        docs = [
            {"user_id": user_id, **({"session_id": session_id} if session_id else {}), **message}
            for message in messages
        ]
        chat_messages.extend(docs)
        session = chat_sessions.get(session_id)
        if session and docs:
            user_message = next((message for message in docs if message.get("role") == "user"), None)
            if user_message and session["title"] == "Новый чат":
                session["title"] = user_message["text"][:60]
            session["preview"] = docs[-1]["text"][:160]
            session["updated_at"] = datetime.now(timezone.utc)
            session["modes"] = sorted(set(session["modes"]) | {message.get("mode") for message in docs})

    async def search(uid, on_plan=None, on_stage=None, *, per_source_limit=None):
        if on_plan:
            await on_plan(2, 0)
        yield AnalysisItem(vacancy, {"match_score": 55, "missing_skills": ["Docker"]})
        yield AnalysisItem(vacancy, {"match_score": 91, "missing_skills": []})

    async def get_cover_letter(uid, vid):
        return (vacancy, {"generated_cover_letter": "Здравствуйте! [Ваше имя]"}) if vid == vacancy["_id"] else None

    accts: dict[str, dict] = {}
    sessions: dict[str, dict] = {}

    async def create_account(name, email, password="", login=None, **_kw):
        if email in accts:
            raise acc_mod.AccountConflict("email")
        if login and any(a.get("login") == login for a in accts.values()):
            raise acc_mod.AccountConflict("login")
        a = {"_id": ObjectId(), "email": email, "name": name, "login": login, "user_key": -(len(accts) + 1),
             "password_hash": await acc_mod.hash_password(password), "created_at": datetime.now(timezone.utc),
             "language": _kw.get("language", "ru")}
        if _kw.get("telegram_id") is not None:
            a["telegram_id"] = _kw["telegram_id"]
        accts[email] = a
        return a

    async def get_account_by_email(email):
        return accts.get(email)

    async def get_account_by_telegram(telegram_id):
        return next((a for a in accts.values() if a.get("telegram_id") == telegram_id), None)

    async def claim_login(account_id, login):
        acct = next(a for a in accts.values() if a["_id"] == account_id)
        if acct.get("login") or any(a.get("login") == login for a in accts.values()):
            return False
        acct["login"] = login
        return True

    async def get_account_by_identifier(identifier):
        value = (identifier or "").strip().lower()
        if "@" in value:
            return accts.get(value)
        return next((a for a in accts.values() if a.get("login") == value), None)

    async def create_session(account_id):
        token = f"tok-{len(sessions):040d}"
        sessions[token] = next(a for a in accts.values() if a["_id"] == account_id)
        return token

    async def account_for_token(token):
        return sessions.get(token)

    async def delete_session(token):
        sessions.pop(token, None)

    async def get_account_by_id(account_id):
        return next((a for a in accts.values() if a["_id"] == account_id), None)

    async def set_account_language(account_id, language):
        account = await get_account_by_id(account_id)
        if not account:
            return False
        account["language"] = language
        return True

    monkeypatch.setattr(acc_mod, "create_account", create_account)
    monkeypatch.setattr(acc_mod, "get_account_by_email", get_account_by_email)
    monkeypatch.setattr(acc_mod, "get_account_by_telegram", get_account_by_telegram)
    monkeypatch.setattr(acc_mod, "get_account_by_identifier", get_account_by_identifier)
    monkeypatch.setattr(acc_mod, "claim_login", claim_login)
    monkeypatch.setattr(acc_mod, "create_session", create_session)
    monkeypatch.setattr(acc_mod, "account_for_token", account_for_token)
    monkeypatch.setattr(acc_mod, "delete_session", delete_session)
    monkeypatch.setattr(acc_mod, "get_account_by_id", get_account_by_id)
    monkeypatch.setattr(acc_mod, "set_language", set_account_language)
    monkeypatch.setattr(repo, "get_or_create_user", get_or_create_user)
    monkeypatch.setattr(repo, "set_resume", set_resume)
    monkeypatch.setattr(repo, "set_resume_if_empty", set_resume_if_empty)
    monkeypatch.setattr(repo, "clear_resume", clear_resume)
    monkeypatch.setattr(repo, "update_filters", update_filters)
    monkeypatch.setattr(repo, "claim_interview_trial", claim_interview_trial)
    monkeypatch.setattr(repo, "save_interview_session", save_interview_session)
    monkeypatch.setattr(repo, "get_interview_session", get_interview_session)
    monkeypatch.setattr(repo, "clear_interview_session", clear_interview_session)
    monkeypatch.setattr(repo, "add_interview_history", add_interview_history)
    monkeypatch.setattr(repo, "get_interview_history", get_interview_history)
    monkeypatch.setattr(repo, "clear_interview_history", clear_interview_history)
    monkeypatch.setattr(repo, "add_chat_messages", add_chat_messages)
    monkeypatch.setattr(repo, "create_chat_session", create_chat_session)
    monkeypatch.setattr(repo, "get_chat_session", get_chat_session)
    monkeypatch.setattr(repo, "get_chat_sessions", get_chat_sessions)
    monkeypatch.setattr(repo, "delete_chat_session", delete_chat_session)
    monkeypatch.setattr(repo, "rename_chat_session", rename_chat_session)
    monkeypatch.setattr(repo, "get_last_chat_exchange", get_last_chat_exchange)
    monkeypatch.setattr(repo, "get_usage_quota_records", get_usage_quota_records)
    monkeypatch.setattr(repo, "consume_usage_quota", consume_usage_quota)
    monkeypatch.setattr(repo, "refund_usage_quota", refund_usage_quota)
    monkeypatch.setattr(container.analysis, "search", search)
    monkeypatch.setattr(container.analysis, "get_cover_letter", get_cover_letter)
    web._hits.clear()
    web._featured_cache = (0, {})

    app = FastAPI()
    app.include_router(web.router)
    c = TestClient(app)
    def register_helper(email="ann@example.com", client=None, login=None, name="Анна", password="correct-horse", language="ru"):
        target = client or c
        req = target.post(
            "/api/auth/register/request",
            json={
                "login": login or email.split("@")[0],
                "name": name,
                "email": email,
                "password": password,
                "language": language,
            },
        )
        if req.status_code != 200:
            return req
        return target.post(
            "/api/auth/register/confirm",
            json={"email": email, "code": sent_codes[email.lower()]},
        )

    c.register = register_helper
    c.sent_codes = sent_codes

    def provision_admin(email):
        account = asyncio.run(create_account("Администратор", email, "correct-horse", email.split("@")[0]))
        account["is_admin"] = True
        return account

    c.provision_admin = provision_admin
    c.vacancy_id = str(vacancy["_id"])
    c.users = users
    c.interview_sessions = interview_sessions
    c.accounts = accts
    c.interview_history = interview_history
    c.chat_messages = chat_messages
    c.chat_sessions = chat_sessions
    c.usage_records = usage_records
    c.safety_alerts = safety_alerts
    return c


def test_endpoints_require_login(client):
    calls = [
        client.get("/api/me"), client.get("/api/search"), client.get("/api/letter/x"),
        client.put("/api/resume", json={"text": "x" * 80}), client.put("/api/filters", json={"keywords": ["a"]}),
        client.post("/api/resume/file?filename=a.txt", content=b"x" * 80), client.delete("/api/resume"),
    ]
    assert [r.status_code for r in calls] == [401] * 7


def test_client_ip_ignores_untrusted_forwarded_header(monkeypatch):
    monkeypatch.setattr(web.settings, "trusted_proxy_ips", "")
    request = Request({
        "type": "http",
        "client": ("198.51.100.10", 12345),
        "headers": [(b"x-forwarded-for", b"203.0.113.42")],
    })
    assert web._client_ip(request) == "198.51.100.10"


def test_client_ip_uses_forwarded_ip_only_from_configured_proxy(monkeypatch):
    monkeypatch.setattr(web.settings, "trusted_proxy_ips", "198.51.100.10")
    request = Request({
        "type": "http",
        "client": ("198.51.100.10", 12345),
        "headers": [(b"x-forwarded-for", b"203.0.113.42")],
    })
    assert web._client_ip(request) == "203.0.113.42"

    malformed = Request({
        "type": "http",
        "client": ("198.51.100.10", 12345),
        "headers": [(b"x-forwarded-for", b"203.0.113.42, 192.0.2.1")],
    })
    assert web._client_ip(malformed) == "198.51.100.10"


def test_production_session_cookie_is_always_secure(client, monkeypatch):
    monkeypatch.setattr(web.settings, "app_env", "production")
    response = client.register()
    assert response.status_code == 200
    assert "secure" in response.headers["set-cookie"].lower()


def test_register_validation(client):
    bad = lambda **kw: client.post("/api/auth/register/request", json={"login": "anna_k", "name": "Анна", "email": "a@b.co", "password": "longenough", **kw})
    assert bad(login="ab").status_code == 422             # слишком короткий логин
    assert bad(login="имя пользователя").status_code == 422
    assert bad(login="-bad").status_code == 422
    assert bad(email="not-an-email").status_code == 422
    assert bad(password="short").status_code == 422
    assert bad(name=" ").status_code == 200                # имя необязательно: подставится логин
    confirm = client.post("/api/auth/register/confirm", json={"email": "a@b.co", "code": client.sent_codes["a@b.co"]})
    assert confirm.status_code == 200
    assert client.get("/api/me").json()["account"]["name"] == "anna_k"


def test_register_email_verification_errors(client):
    req = client.post(
        "/api/auth/register/request",
        json={"login": "verify_user", "email": "verify@example.com", "password": "correct-horse"},
    )
    assert req.status_code == 200
    assert "verify@example.com" in client.sent_codes
    assert client.post("/api/auth/register/confirm", json={"email": "verify@example.com", "code": "000000"}).status_code == 422
    assert client.post("/api/auth/register/confirm", json={"email": "verify@example.com", "code": client.sent_codes["verify@example.com"]}).status_code == 200
    assert client.post("/api/auth/register/confirm", json={"email": "verify@example.com", "code": client.sent_codes["verify@example.com"]}).status_code == 422


def test_language_is_selected_on_registration_and_can_be_changed(client):
    registered = client.register(
        email="uz@example.com",
        login="uz_user",
        language="uz",
    )
    assert registered.status_code == 200
    assert registered.json()["account"]["language"] == "uz"
    assert client.get("/api/me").json()["account"]["language"] == "uz"

    changed = client.patch("/api/account/language", json={"language": "ru"})
    assert changed.status_code == 200 and changed.json() == {"language": "ru"}
    assert client.get("/api/me").json()["account"]["language"] == "ru"
    assert client.patch("/api/account/language", json={"language": "en"}).status_code == 422


@pytest.mark.parametrize("language", ["kk", "ky", "tg", "tk"])
def test_central_asian_languages_are_supported_for_accounts(client, language):
    registered = client.register(
        email=f"{language}@example.com",
        login=f"user_{language}",
        language=language,
    )
    assert registered.status_code == 200
    assert registered.json()["account"]["language"] == language
    assert client.patch("/api/account/language", json={"language": language}).json() == {
        "language": language,
    }


def test_register_login_logout_flow(client):
    r = client.register()
    assert r.status_code == 200 and "sid" in r.cookies
    body = r.json()
    assert body["account"] == {
        "name": "Анна", "login": "ann", "email": "ann@example.com", "language": "ru", "telegram_linked": False,
        "plan": "free", "plan_expires_at": None,
    }
    assert body["onboarded"] is False
    assert "password" not in json.dumps(body)
    assert client.get("/api/me").status_code == 200
    assert client.register().status_code == 409                      # email занят
    assert client.register("ANN@Example.com").status_code == 409     # регистр не важен
    taken = client.register("other@example.com", login="ANN")        # логин тоже уникален без учёта регистра
    assert taken.status_code == 409 and "логин" in taken.json()["detail"].lower()

    client.post("/api/auth/logout")
    assert client.get("/api/me").status_code == 401

    login = lambda **kw: client.post("/api/auth/login", json={"login": "ann", "email": "ann@example.com", "password": "correct-horse", **kw})
    assert login(password="wrong-pass").status_code == 401
    assert login(email="nobody@example.com").status_code == 401
    assert login(login="someone-else").status_code == 401          # логин от другого аккаунта: все три поля должны совпасть
    assert login(email="other@example.com").status_code == 401
    ok = login(login=" ANN ", email=" Ann@example.com ")           # регистр и пробелы не важны
    assert ok.status_code == 200 and client.get("/api/me").status_code == 200
    # вход только по логину или только по почте больше не принимается
    client.post("/api/auth/logout")
    assert client.post("/api/auth/login", json={"login": "ann", "password": "correct-horse"}).status_code == 422
    assert client.post("/api/auth/login", json={"email": "ann@example.com", "password": "correct-horse"}).status_code == 422


def test_email_recovery_resets_login_and_password_once_and_revokes_sessions(client, monkeypatch):
    client.register()
    account = client.accounts["ann@example.com"]
    account["telegram_id"] = 12345
    sent = []
    recovery_store = _AdminCollection()
    sessions = _AdminCollection([{"account_id": account["_id"]}])
    mongo = SimpleNamespace(
        web_accounts=_AdminCollection([account]),
        account_recoveries=recovery_store,
        web_sessions=sessions,
    )
    monkeypatch.setattr(web, "mongo", mongo)
    monkeypatch.setattr(acc_mod, "mongo", mongo)
    monkeypatch.setattr(web.settings, "gmail_address", "sender@example.com")
    monkeypatch.setattr(web.settings, "gmail_app_password", "app-password")
    monkeypatch.setattr(web, "send_email", lambda *args: sent.append(args))

    requested = client.post(
        "/api/auth/recovery/request", json={"email": "ann@example.com"}
    )
    assert requested.status_code == 200
    assert requested.json()["message"] == web.RECOVERY_GENERIC_MESSAGE
    assert sent[0][0] == "ann@example.com"
    code = re.search(r"\b\d{8}\b", sent[0][2]).group()
    assert code not in str(recovery_store.rows[0])

    unknown = client.post(
        "/api/auth/recovery/request", json={"email": "unknown@example.com"}
    )
    assert unknown.status_code == requested.status_code
    assert unknown.json() == requested.json()
    assert len(sent) == 1

    payload = {
        "email": "ann@example.com",
        "code": code,
        "login": "recovered_ann",
        "password": "a-new-long-password",
        "confirmation": "a-new-long-password",
    }
    wrong_code = "00000001" if code == "00000000" else "00000000"
    wrong = client.post(
        "/api/auth/recovery/complete", json={**payload, "code": wrong_code}
    )
    assert wrong.status_code == 422
    assert recovery_store.rows[0]["attempts"] == 1
    completed = client.post("/api/auth/recovery/complete", json=payload)
    assert completed.status_code == 200
    assert account["login"] == "recovered_ann"
    assert "telegram_id" not in account
    assert sessions.rows == []
    assert client.get("/api/me").status_code == 200
    assert client.post("/api/auth/recovery/complete", json=payload).status_code == 422

    login = client.post(
        "/api/auth/login",
        json={"login": "recovered_ann", "email": "ann@example.com", "password": "a-new-long-password"},
    )
    assert login.status_code == 200


def test_admin_account_ids_grant_admin_access_without_using_email(client, monkeypatch):
    account_id = ObjectId()
    monkeypatch.setattr(web.settings, "admin_account_ids", str(account_id))
    account = {"_id": account_id, "email": "owner@example.com"}

    assert web._is_admin(account)
    query = web._admin_user_query("", "all", "all")
    assert {"_id": {"$nin": [account_id]}} in query["$and"]


def test_blacklisted_user_cannot_use_recovery_to_access_account(client, monkeypatch):
    client.register()
    account = client.accounts["ann@example.com"]
    account["admin_blocked"] = True
    old_password_hash = account["password_hash"]
    sent = []
    recovery_store = _AdminCollection()
    mongo = SimpleNamespace(
        web_accounts=_AdminCollection([account]),
        account_recoveries=recovery_store,
        web_sessions=_AdminCollection(),
    )
    monkeypatch.setattr(web, "mongo", mongo)
    monkeypatch.setattr(web.settings, "gmail_address", "sender@example.com")
    monkeypatch.setattr(web.settings, "gmail_app_password", "app-password")
    monkeypatch.setattr(web, "send_email", lambda *args: sent.append(args))

    client.post("/api/auth/recovery/request", json={"email": "ann@example.com"})
    code = re.search(r"\b\d{8}\b", sent[0][2]).group()
    response = client.post(
        "/api/auth/recovery/complete",
        json={
            "email": "ann@example.com",
            "code": code,
            "login": "new_login",
            "password": "a-new-long-password",
            "confirmation": "a-new-long-password",
        },
    )

    assert response.status_code == 403
    assert "чёрный список" in response.json()["detail"].lower()
    assert account["login"] == "ann"
    assert account["password_hash"] == old_password_hash


def test_email_recovery_does_not_send_codes_to_admin_accounts(client, monkeypatch):
    client.register()
    user = client.accounts["ann@example.com"]
    admin = client.provision_admin("admin@example.com")
    admin.pop("is_admin")
    recovery_store = _AdminCollection()
    sent = []
    monkeypatch.setattr(web.settings, "admin_account_ids", str(admin["_id"]))
    mongo = SimpleNamespace(
        web_accounts=_AdminCollection([user, admin]),
        account_recoveries=recovery_store,
        web_sessions=_AdminCollection(),
    )
    monkeypatch.setattr(web, "mongo", mongo)
    monkeypatch.setattr(web.settings, "gmail_address", "sender@example.com")
    monkeypatch.setattr(web.settings, "gmail_app_password", "app-password")
    monkeypatch.setattr(web, "send_email", lambda *args: sent.append(args))

    response = client.post(
        "/api/auth/recovery/request", json={"email": "admin@example.com"}
    )

    assert response.status_code == 200
    assert response.json()["message"] == web.RECOVERY_GENERIC_MESSAGE
    assert sent == [] and recovery_store.rows == []
    completed = client.post(
        "/api/auth/recovery/complete",
        json={
            "email": "admin@example.com",
            "code": "00000000",
            "login": "new_admin",
            "password": "a-new-long-password",
            "confirmation": "a-new-long-password",
        },
    )
    assert completed.status_code == 422
    assert admin["login"] == "admin"


def _signed_telegram_init_data(bot_token: str, telegram_id: int, *, auth_date: int | None = None) -> str:
    fields = {
        "auth_date": str(auth_date or int(datetime.now(timezone.utc).timestamp())),
        "user": json.dumps({"id": telegram_id, "first_name": "Mini"}, separators=(",", ":")),
    }
    data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def test_telegram_webapp_authenticates_the_linked_account(client, monkeypatch):
    bot_token = "test-telegram-token"
    monkeypatch.setattr(web.settings, "telegram_bot_token", bot_token)
    assert client.register().status_code == 200
    client.accounts["ann@example.com"]["telegram_id"] = 12345

    response = client.post(
        "/api/auth/telegram-webapp",
        json={"init_data": _signed_telegram_init_data(bot_token, 12345)},
    )

    assert response.status_code == 200
    assert response.json()["account"]["login"] == "ann"
    assert response.json()["account"]["telegram_linked"] is True
    assert "sid" in response.cookies


def test_telegram_webapp_rejects_tampered_and_expired_init_data(client, monkeypatch):
    bot_token = "test-telegram-token"
    monkeypatch.setattr(web.settings, "telegram_bot_token", bot_token)
    assert client.register().status_code == 200
    client.accounts["ann@example.com"]["telegram_id"] = 12345
    valid = _signed_telegram_init_data(bot_token, 12345)

    tampered = client.post("/api/auth/telegram-webapp", json={"init_data": valid.replace("12345", "99999")})
    expired = client.post(
        "/api/auth/telegram-webapp",
        json={"init_data": _signed_telegram_init_data(bot_token, 12345, auth_date=1)},
    )

    assert tampered.status_code == 401
    assert expired.status_code == 401


def test_telegram_webapp_requires_a_linked_account(client, monkeypatch):
    bot_token = "test-telegram-token"
    monkeypatch.setattr(web.settings, "telegram_bot_token", bot_token)
    response = client.post(
        "/api/auth/telegram-webapp",
        json={"init_data": _signed_telegram_init_data(bot_token, 12345)},
    )
    assert response.status_code == 409


def test_auth_rate_limit(client):
    codes = [client.post("/api/auth/login", json={"login": "xx", "email": "x@y.zz", "password": "bad-password"}).status_code for _ in range(14)]
    assert codes[0] == 401 and codes[-1] == 429


def test_users_are_isolated_and_negative(client):
    client.register()
    client.put("/api/resume", json={"text": "Python разработчик. " * 10})
    other = TestClient(client.app)
    client.register("bob@example.com", other)
    assert other.get("/api/me").json()["resume"]["has"] is False
    assert all(uid < 0 for uid in client.users)


def test_onboarded_flag(client):
    client.register()
    client.put("/api/resume", json={"text": "Опыт Python и SQL. " * 10})
    assert client.get("/api/me").json()["onboarded"] is False
    client.put("/api/filters", json={"keywords": [], "country": "UZ", "city": "Tashkent"})
    assert client.get("/api/me").json()["onboarded"] is True


def test_resume_text_and_validation(client):
    client.register()
    assert client.put("/api/resume", json={"text": "коротко"}).status_code == 422
    r = client.put("/api/resume", json={"text": "Опыт Python и SQL. " * 10})
    assert r.status_code == 200 and r.json()["resume"]["has"]
    assert client.put("/api/resume", json={"text": "Другой текст. " * 10}).status_code == 409
    deleted = client.delete("/api/resume")
    assert deleted.status_code == 200 and deleted.json()["resume"]["has"] is False
    assert client.put("/api/resume", json={"text": "Новое резюме. " * 10}).status_code == 200


def test_resume_file_txt_and_bad_ext(client):
    client.register()
    assert client.post("/api/resume/file?filename=cv.exe", content=b"x" * 100).status_code == 422
    assert client.post("/api/resume/file?filename=cv.txt", content=b"x" * (5 * 1024 * 1024 + 1)).status_code == 413
    ok = client.post("/api/resume/file?filename=cv.txt", content=("Опыт Python. " * 20).encode())
    assert ok.status_code == 200 and ok.json()["resume"]["chars"] > 50
    assert client.post("/api/resume/file?filename=cv.txt", content=("Другое резюме. " * 20).encode()).status_code == 409


def test_filters(client):
    client.register()
    empty = client.put("/api/filters", json={"keywords": [" "], "location": "Ташкент"})
    assert empty.status_code == 200 and empty.json()["filters"]["keywords"] == []
    r = client.put("/api/filters", json={"keywords": ["Python", " QA "], "location": "Самарканд", "employment_type": "Полная"})
    assert r.json()["filters"] == {"keywords": ["Python", "QA"], "location": "Самарканд", "employment_type": "полная"}


def test_extended_filters_are_saved_and_returned(client):
    client.register()
    response = client.put("/api/filters", json={
        "keywords": ["Python"], "employment_type": "полная", "schedule_type": "Удалёнка", "no_experience": True,
    })
    assert response.status_code == 200
    filters = client.get("/api/me").json()["filters"]
    assert filters["employment_type"] == "полная" and filters["schedule_type"] == "удалёнка"
    assert filters["no_experience"] is True


def test_country_city_filter_is_saved_and_city_catalog_is_country_specific(client):
    for country, city in (
        ("UZ", "Tashkent"),
        ("KZ", "Almaty"),
        ("KG", "Bishkek"),
        ("TJ", "Dushanbe"),
        ("TM", "Ashgabat"),
    ):
        cities = client.get(f"/api/locations/cities/{country}")
        assert cities.status_code == 200
        assert cities.json()["country"] == country
        assert any(item["name"] == city for item in cities.json()["cities"])
    assert client.get("/api/locations/cities/XX").status_code == 404

    client.register()
    legacy_city = client.put(
        "/api/filters",
        json={
            "keywords": ["Python"],
            "country": "UZ",
            "city": "Ташкент",
            "employment_type": "полная",
        },
    )
    assert legacy_city.status_code == 422

    response = client.put(
        "/api/filters",
        json={
            "keywords": ["Python"],
            "country": "KZ",
            "city": "Almaty",
            "employment_type": "полная",
        },
    )
    assert response.status_code == 200
    assert response.json()["filters"]["country"] == "KZ"
    assert response.json()["filters"]["city"] == "Almaty"
    assert response.json()["filters"]["location"] == "Almaty"


def test_country_and_city_must_be_selected_together(client):
    client.register()
    response = client.put(
        "/api/filters",
        json={"keywords": ["Python"], "country": "KZ", "location": "Almaty"},
    )
    assert response.status_code == 422
    response = client.put(
        "/api/filters",
        json={"keywords": ["Python"], "country": "KZ", "city": "Bishkek"},
    )
    assert response.status_code == 422


def test_sprint_pin_endpoint_is_explicitly_a_demo_activation(client, monkeypatch):
    client.register()
    monkeypatch.setattr(web.settings, "purchase_demo_mode", True)
    monkeypatch.setattr(web.settings, "gmail_address", "")
    monkeypatch.setattr(web.settings, "gmail_app_password", "")
    selected_plan = []

    async def send_pin(account, plan):
        assert account["email"] == "ann@example.com"
        selected_plan.append(plan)

    async def confirm_pin(account_id, pin):
        assert pin == "012345"
        account = next(a for a in client.accounts.values() if a["_id"] == account_id)
        account["plan"] = selected_plan[-1]
        days = 30 if account["plan"] == "full_search" else 15
        account["subscription_expires_at"] = datetime.now(timezone.utc) + timedelta(days=days)

    monkeypatch.setattr(web, "request_pin", send_pin)
    monkeypatch.setattr(web, "confirm_pin", confirm_pin)
    requested = client.post("/api/purchase/request")
    assert requested.status_code == 200
    assert requested.json()["demo_mode"] is True
    assert "любые 6 цифр" in requested.json()["message"]
    assert "email" not in requested.json()["message"]
    assert selected_plan == ["sprint"]
    activated = client.post("/api/purchase/confirm", json={"pin": "012345"})
    assert activated.status_code == 200
    assert activated.json()["account"]["plan"] == "sprint"
    assert activated.json()["account"]["plan_expires_at"]


def test_purchase_request_passes_selected_plan(client, monkeypatch):
    client.register()
    monkeypatch.setattr(web.settings, "app_env", "development")
    monkeypatch.setattr(web.settings, "gmail_address", "sender@example.com")
    monkeypatch.setattr(web.settings, "gmail_app_password", "test-password")
    selected = []

    async def send_pin(account, plan):
        selected.append((account["email"], plan))

    monkeypatch.setattr(web, "request_pin", send_pin)
    response = client.post("/api/purchase/request", json={"plan": "full_search"})
    assert response.status_code == 200
    assert selected == [("ann@example.com", "full_search")]


def test_purchase_request_explains_missing_gmail_configuration_before_rate_limit(client, monkeypatch):
    client.register()
    monkeypatch.setattr(web.settings, "app_env", "development")
    monkeypatch.setattr(web.settings, "purchase_demo_mode", False)
    monkeypatch.setattr(web.settings, "gmail_address", "")
    monkeypatch.setattr(web.settings, "gmail_app_password", "")

    def unexpected_rate_limit(*_args, **_kwargs):
        pytest.fail("A missing email configuration must not consume the PIN request limit.")

    monkeypatch.setattr(web, "_limit", unexpected_rate_limit)
    response = client.post("/api/purchase/request", json={"plan": "sprint"})
    assert response.status_code == 503
    assert "GMAIL_ADDRESS" in response.json()["detail"]
    assert "GMAIL_APP_PASSWORD" in response.json()["detail"]
    assert "email, указанный при регистрации" in response.json()["detail"]


def test_production_purchase_endpoints_fail_closed(client, monkeypatch):
    client.register()
    monkeypatch.setattr(web.settings, "app_env", "production")
    monkeypatch.setattr(web.settings, "purchase_demo_mode", True)

    requested = client.post("/api/purchase/request", json={"plan": "sprint"})
    confirmed = client.post("/api/purchase/confirm", json={"pin": "123456"})

    assert requested.status_code == 503
    assert confirmed.status_code == 503
    assert "платежная система" in requested.json()["detail"]


def test_production_password_demo_uses_password_confirmation(client, monkeypatch):
    client.register()
    monkeypatch.setattr(web.settings, "app_env", "production")
    monkeypatch.setattr(web.settings, "purchase_demo_password", "demo-pass")
    monkeypatch.setattr(web.settings, "purchase_demo_mode", False)
    selected_plan = []

    async def request_demo(account, plan, *, password_demo=False):
        assert password_demo is True
        selected_plan.append(plan)

    async def confirm_demo(account_id, credential, *, password_demo=False):
        assert password_demo is True
        assert credential == "demo-pass"
        account = next(a for a in client.accounts.values() if a["_id"] == account_id)
        account["plan"] = selected_plan[-1]
        account["subscription_expires_at"] = datetime.now(timezone.utc) + timedelta(days=30)

    monkeypatch.setattr(web, "request_pin", request_demo)
    monkeypatch.setattr(web, "confirm_pin", confirm_demo)

    requested = client.post("/api/purchase/request", json={"plan": "full_search"})
    assert requested.status_code == 200
    assert requested.json()["password_mode"] is True
    assert selected_plan == ["full_search"]
    confirmed = client.post("/api/purchase/confirm", json={"password": "demo-pass"})
    assert confirmed.status_code == 200
    assert confirmed.json()["account"]["plan"] == "full_search"


def test_free_interview_trial_and_paid_career_audit(client, monkeypatch):
    client.register()
    client.put("/api/resume", json={"text": "Опыт Python и SQL. " * 10})
    client.patch("/api/account/language", json={"language": "uz"})
    ai_languages = []

    async def question(_resume, _target, _history=None, *, language="ru"):
        ai_languages.append(language)
        return {"question": "Как бы вы спроектировали API?", "category": "technical"}

    async def evaluate(_resume, _target, _question, _answer, *, language="ru"):
        ai_languages.append(language)
        return {"score": 80, "feedback": "Уточните обработку ошибок.", "stronger_answer": "Добавлю обработку ошибок.", "next_question": "Как тестировать API?"}

    async def audit(_resume, target, *, language="ru"):
        ai_languages.append(language)
        return {"target": target}

    monkeypatch.setattr(container.ai, "interview_question", question)
    monkeypatch.setattr(container.ai, "evaluate_interview_answer", evaluate)
    monkeypatch.setattr(container.ai, "career_audit", audit)
    assert client.post("/api/career/audit", json={"target_role": "Python"}).status_code == 402
    started = client.post("/api/interview/start", json={"target_role": "Python"})
    assert started.status_code == 200 and started.json()["free_trial"] is True
    assert client.get("/api/interview/session").json()["active"] is True
    assert client.post("/api/interview/start", json={}).status_code == 409
    result = client.post("/api/interview/answer", json={"answer": "Сделаю REST API с валидацией."})
    assert result.status_code == 200 and result.json()["done"] is True
    assert ai_languages[:2] == ["uz", "uz"]
    assert result.json()["summary"]["average_score"] == 80
    history = client.get("/api/interview/history").json()["sessions"]
    assert len(history) == 1 and history[0]["target"] == "Python"
    assert history[0]["turns"][0]["score"] == 80
    assert client.post("/api/interview/start", json={}).status_code == 402

    account = next(iter(client.accounts.values()))
    account["plan"] = "sprint"
    account["subscription_expires_at"] = datetime.now(timezone.utc) + timedelta(days=15)
    assert client.post("/api/career/audit", json={"target_role": "Python"}).json() == {"target": "Python"}
    assert ai_languages[-1] == "uz"


def test_failed_ai_operations_refund_usage(client, monkeypatch):
    client.register()
    client.put("/api/resume", json={"text": "Опыт Python и SQL. " * 10})
    account = client.accounts["ann@example.com"]
    account["plan"] = "sprint"
    account["subscription_expires_at"] = datetime.now(timezone.utc) + timedelta(days=15)

    async def unavailable(*_args, **_kwargs):
        raise AIError("provider unavailable")

    monkeypatch.setattr(container.ai, "career_audit", unavailable)
    audit = client.post("/api/career/audit", json={"target_role": "Python"})
    assert audit.status_code == 503
    assert client.get("/api/me").json()["usage"]["analysis"]["daily_used"] == 0

    monkeypatch.setattr(container.ai, "interview_question", unavailable)
    start = client.post("/api/interview/start", json={"target_role": "Python"})
    assert start.status_code == 503
    assert client.get("/api/me").json()["usage"]["chat"]["daily_used"] == 0

    async def question(*_args, **_kwargs):
        return {"question": "Как проверить API?", "category": "technical"}

    monkeypatch.setattr(container.ai, "interview_question", question)
    started = client.post("/api/interview/start", json={"target_role": "Python"})
    assert started.status_code == 200
    assert client.get("/api/me").json()["usage"]["chat"]["daily_used"] == 1

    monkeypatch.setattr(container.ai, "evaluate_interview_answer", unavailable)
    answer = client.post("/api/interview/answer", json={"answer": "Напишу тесты."})
    assert answer.status_code == 503
    assert client.get("/api/me").json()["usage"]["chat"]["daily_used"] == 1


def test_live_interview_transcript_is_saved_and_archived(client, monkeypatch):
    client.register()
    client.put("/api/resume", json={"text": "Python backend developer. " * 10})
    client.patch("/api/account/language", json={"language": "uz"})

    async def question(_resume, _target, _history=None, *, language="ru"):
        return {"question": "Как обрабатываете сбои API?", "category": "technical"}

    async def create_live_session(sdp, resume, *, interview, language="ru"):
        assert sdp == "offer-sdp" and "Python backend" in resume
        assert interview["target"] == "Python" and interview["current_question"] == "Как обрабатываете сбои API?"
        assert language == "uz" and interview["language"] == "uz"
        return "answer-sdp"

    monkeypatch.setattr(container.ai, "interview_question", question)
    monkeypatch.setattr(web, "create_live_session", create_live_session)
    started = client.post("/api/interview/start", json={"target_role": "Python"})
    assert started.status_code == 200

    headers = {"Origin": "http://testserver"}
    live = client.post("/api/interview/live-session", json={"sdp": "offer-sdp"}, headers=headers)
    assert live.status_code == 200 and live.json()["sdp"] == "answer-sdp"
    assert client.interview_sessions[-1]["mode"] == "voice"

    first_part = [{"role": "assistant", "text": "Как обрабатываете сбои API?"}]
    saved = client.post("/api/interview/live-transcript", json={"messages": first_part}, headers=headers)
    assert saved.status_code == 200 and saved.json()["saved"] == 1
    finished = client.post(
        "/api/interview/finish",
        json={"messages": [{"role": "user", "text": "Проверю логи и метрики."}]},
        headers=headers,
    )
    assert finished.status_code == 200 and finished.json()["saved"] is True
    assert client.get("/api/interview/session").json() == {"active": False}
    history = client.get("/api/interview/history").json()["sessions"]
    assert history[0]["mode"] == "voice"
    assert [message["role"] for message in history[0]["transcript"]] == ["assistant", "user"]


def test_paid_interview_session_stops_when_subscription_expires(client, monkeypatch):
    client.register()
    client.put("/api/resume", json={"text": "Опыт Python и SQL. " * 10})
    account = next(iter(client.accounts.values()))
    account["plan"] = "sprint"
    account["subscription_expires_at"] = datetime.now(timezone.utc) + timedelta(days=1)

    async def question(_resume, _target, _history=None, *, language="ru"):
        return {"question": "Расскажите о проекте.", "category": "behavioral"}

    async def unexpected_evaluation(*_args):
        pytest.fail("Expired paid interview answers must be rejected before evaluation.")

    monkeypatch.setattr(container.ai, "interview_question", question)
    monkeypatch.setattr(container.ai, "evaluate_interview_answer", unexpected_evaluation)
    started = client.post("/api/interview/start", json={})
    assert started.status_code == 200 and started.json()["free_trial"] is False

    account["subscription_expires_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert client.get("/api/interview/session").status_code == 402
    assert client.post("/api/interview/start", json={}).status_code == 402
    assert client.post("/api/interview/answer", json={"answer": "Мой проект."}).status_code == 402


def test_search_requires_profile_then_streams(client):
    client.register()
    assert client.get("/api/search").status_code == 422
    client.put("/api/resume", json={"text": "Опыт Python и SQL. " * 10})

    r = client.get("/api/search")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    events = []
    for block in r.text.strip().split("\n\n"):
        lines = dict(l.split(": ", 1) for l in block.split("\n") if ": " in l)
        events.append((lines["event"], json.loads(lines["data"])))
    assert [e for e, _ in events] == ["plan", "card", "card", "done"]
    assert events[1][1]["match_score"] == 55
    assert events[1][1]["missing_skills"] == ["Docker"]
    assert "matched_skills" in events[1][1] and events[-1][1]["shown"] == 2
    assert client.get("/api/me").json()["usage"]["search"]["daily_used"] == 1


def test_search_refunds_quota_when_no_vacancies_are_shown(client, monkeypatch):
    async def empty_search(_uid, on_plan=None, on_stage=None, *, per_source_limit=None):
        if False:
            yield None

    client.register()
    client.put("/api/resume", json={"text": "Опыт Python и SQL. " * 10})
    client.put("/api/filters", json={"keywords": ["Python"]})
    monkeypatch.setattr(container.analysis, "search", empty_search)

    response = client.get("/api/search")
    assert response.status_code == 200 and "event: done" in response.text
    assert client.get("/api/me").json()["usage"]["search"]["daily_used"] == 0


def test_search_rate_limit(client, monkeypatch):
    client.register()
    monkeypatch.setattr(web.settings, "web_searches_per_hour", 1)
    client.put("/api/resume", json={"text": "Опыт Python и SQL. " * 10})
    client.put("/api/filters", json={"keywords": ["Python"]})
    assert client.get("/api/search").status_code == 200
    assert client.get("/api/search").status_code == 429


def test_web_search_uses_plan_specific_per_source_limits(client, monkeypatch):
    limits = []

    async def search(_uid, on_plan=None, on_stage=None, *, per_source_limit=None):
        limits.append(per_source_limit)
        if False:
            yield None

    client.register()
    client.put("/api/resume", json={"text": "Опыт Python и SQL. " * 10})
    client.put("/api/filters", json={"keywords": ["Python"]})
    monkeypatch.setattr(container.analysis, "search", search)

    assert client.get("/api/search").status_code == 200
    account = next(iter(client.accounts.values()))
    account["subscription_expires_at"] = datetime.now(timezone.utc) + timedelta(days=1)
    assert client.get("/api/search").status_code == 200

    assert limits == [5, 10]


def test_search_reports_source_error_without_demo_fallback(client, monkeypatch):
    async def blocked_search(_uid, on_plan=None, on_stage=None, *, per_source_limit=None):
        if False:
            yield None
        raise web.VacancySearchError("Некорректные параметры поиска")

    client.register()
    client.put("/api/resume", json={"text": "Опыт Python и SQL. " * 10})
    client.put("/api/filters", json={"keywords": ["Python"]})
    monkeypatch.setattr(container.analysis, "search", blocked_search)

    response = client.get("/api/search")
    assert response.status_code == 200
    assert '"code": "search_unavailable"' in response.text
    assert "демонстрационные примеры" not in response.text.lower()
    assert client.get("/api/me").json()["usage"]["search"]["daily_used"] == 0


def test_letter(client, monkeypatch):
    client.register()
    assert client.get("/api/me").json()["account"]["plan"] == "free"
    async def no_details(_vacancy):
        return None

    monkeypatch.setattr(container.scraper, "get_vacancy_details", no_details)
    assert client.get(f"/api/letter/{client.vacancy_id}").json()["text"] == "Здравствуйте! Анна"
    assert client.get(f"/api/letter/{ObjectId()}").status_code == 409
    assert client.get("/api/letter/not-an-id").status_code == 404


def test_vacancy_details(client, monkeypatch):
    details = {
        "title": "Python-разработчик", "company": "Acme", "description": "Разработка сервисов",
        "skills": ["Python"], "location": "Ташкент", "salary": None, "experience": "1–3 года",
        "employment": "Полная занятость", "schedule": "Полный день", "published_at": "",
        "url": "https://hh.uz/vacancy/1", "professional_roles": ["Программист"],
    }

    async def get_details(vacancy):
        assert vacancy["source_id"] == "hh_1"
        return details

    async def get_vacancy(vacancy_id):
        return {"_id": vacancy_id, "source_id": "hh_1"} if str(vacancy_id) == client.vacancy_id else None

    monkeypatch.setattr(container.scraper, "get_vacancy_details", get_details)
    monkeypatch.setattr(repo, "get_vacancy", get_vacancy)
    response = client.get(f"/api/vacancy/{client.vacancy_id}")
    assert response.status_code == 200
    assert response.json()["description"] == "Разработка сервисов"
    assert response.json()["id"] == client.vacancy_id
    assert client.get("/api/vacancy/not-an-id").status_code == 404
    assert client.get(f"/api/vacancy/{ObjectId()}").status_code == 404

    async def unavailable(_vacancy):
        return None

    monkeypatch.setattr(container.scraper, "get_vacancy_details", unavailable)
    assert client.get(f"/api/vacancy/{client.vacancy_id}").status_code == 404


def test_featured_vacancies_use_selected_country_and_city(client, monkeypatch):
    async def search(filters, limit=None, *, per_source_limit=None):
        assert filters["keywords"] and filters["location"] == "Tashkent"
        assert filters["country"] == "UZ" and filters["city"] == "Tashkent"
        assert limit == 8
        assert per_source_limit == 8
        return [{
            "_id": ObjectId(), "title": "QA Engineer", "company": "Real Company",
            "url": "https://jobs.example/vacancy/123", "skills": ["SQL"], "description": "Тестирование",
        }]

    monkeypatch.setattr(web, "_featured_cache", (0, {}))
    monkeypatch.setattr(container.scraper, "search", search)
    response = client.get("/api/vacancies/featured")
    assert response.status_code == 200
    assert response.json()["items"][0]["title"] == "QA Engineer"
    assert response.json()["items"][0]["url"] == "https://jobs.example/vacancy/123"


def test_featured_reports_source_error_without_fabricating_jobs(client, monkeypatch):
    async def blocked_search(_filters, limit=None, *, per_source_limit=None):
        raise web.VacancySearchError("Ошибка поиска")

    monkeypatch.setattr(web, "_featured_cache", (0, {}))
    monkeypatch.setattr(container.scraper, "search", blocked_search)
    response = client.get("/api/vacancies/featured")
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "unavailable"
    assert body["items"] == []
    assert "Ошибка поиска" in body["notice"]


def test_featured_reports_unexpected_error_without_fabricating_jobs(client, monkeypatch):
    async def broken_search(_filters, limit=None, *, per_source_limit=None):
        raise RuntimeError("БД недоступна")

    monkeypatch.setattr(web, "_featured_cache", (0, {}))
    monkeypatch.setattr(container.scraper, "search", broken_search)
    response = client.get("/api/vacancies/featured")
    assert response.status_code == 200
    assert response.json()["source"] == "unavailable"
    assert response.json()["items"] == []


def test_featured_returns_no_items_when_sources_find_nothing(client, monkeypatch):
    async def empty_search(_filters, limit=None, *, per_source_limit=None):
        return []

    monkeypatch.setattr(web, "_featured_cache", (0, {}))
    monkeypatch.setattr(container.scraper, "search", empty_search)
    body = client.get("/api/vacancies/featured").json()
    assert body["source"] == "live"
    assert body["items"] == []
    assert "реальных вакансий" in body["notice"]


def test_demo_vacancy_endpoints_are_removed(client):
    assert client.get("/api/vacancies/demo").status_code == 404
    assert client.get("/api/vacancy/demo-python-backend").status_code == 404


def test_resume_keeps_file_name_and_full_text(client):
    client.register()
    text = "Опыт Python. " * 120
    ok = client.post("/api/resume/file?filename=C:%5Cdocs%5Cmy cv.txt", content=text.encode())
    assert ok.status_code == 200
    resume = ok.json()["resume"]
    assert resume["name"] == "my cv.txt"
    assert len(resume["preview"]) < resume["chars"]
    full = client.get("/api/resume").json()
    assert full["name"] == "my cv.txt" and full["text"].startswith("Опыт Python.") and full["chars"] == resume["chars"]
    client.delete("/api/resume")
    assert client.get("/api/resume").status_code == 404


def test_resume_full_text_requires_login(client):
    assert client.get("/api/resume").status_code == 401


def test_vacancy_details_fall_back_to_saved_data_on_source_error(client, monkeypatch):
    async def blocked(_vacancy):
        raise web.VacancySearchError("Источник недоступен")

    async def get_vacancy(vacancy_id):
        return {
            "_id": vacancy_id, "source_id": "hh_1", "title": "Frontend", "company": "Acme",
            "requirements": "React", "responsibilities": "Верстка", "skills": ["React"],
            "url": "https://hh.uz/vacancy/1",
        }

    monkeypatch.setattr(container.scraper, "get_vacancy_details", blocked)
    monkeypatch.setattr(repo, "get_vacancy", get_vacancy)
    response = client.get(f"/api/vacancy/{client.vacancy_id}")
    assert response.status_code == 200
    body = response.json()
    assert body["title"] == "Frontend" and "Верстка" in body["description"] and "React" in body["description"]
    assert body["notice"] and body["url"] == "https://hh.uz/vacancy/1"


# ---------- чат с ИИ ----------
class FakeChat:
    def __init__(self):
        self.asked, self.error, self.messages = [], None, []
        self.session_ids = []
        self.previous_exchanges = []
        self.languages = []

    async def ask(self, uid, text, *, use_openrouter=True, allow_no_resume=False, previous_exchange=None):
        self.asked.append((uid, text, use_openrouter, allow_no_resume))
        self.previous_exchanges.append(previous_exchange)
        if self.error:
            raise self.error
        return ChatResult("Ответ по теме.", [{"id": "v1", "title": "Python Dev", "company": "Acme", "url": "", "skills": [],
                                                  "salary": "1 000 UZS", "match_score": 80, "is_demo": False}], notice="заметка")

    async def ask_web(
        self, uid, text, *, use_openrouter=True, session_id=None, previous_exchange=None, language="ru"
    ):
        self.session_ids.append(session_id)
        self.languages.append(language)
        return await self.ask(
            uid, text, use_openrouter=use_openrouter, allow_no_resume=True,
            previous_exchange=previous_exchange,
        )

    async def history(self, uid, session_id=None):
        return self.messages

    async def clear(self, uid):
        self.messages = []


@pytest.fixture
def fake_chat(monkeypatch):
    fake = FakeChat()
    monkeypatch.setattr(container, "chat", fake)
    return fake


def test_chat_requires_login(client, fake_chat):
    assert [client.get("/api/chat").status_code, client.post("/api/chat", json={"message": "привет"}).status_code,
            client.delete("/api/chat").status_code] == [401, 401, 401]
    assert fake_chat.asked == []


def test_chat_returns_reply_and_vacancies(client, fake_chat):
    client.register()
    r = client.post("/api/chat", json={"message": "Какие работы с высокой зарплатой?"})
    assert r.status_code == 200
    body = r.json()
    assert body["reply"] == "Ответ по теме." and body["off_topic"] is False and body["notice"] == "заметка"
    assert body["vacancies"][0]["title"] == "Python Dev" and body["vacancies"][0]["match_score"] == 80
    assert fake_chat.asked == [
        (client.users and next(iter(client.users)), "Какие работы с высокой зарплатой?", True, True)
    ]
    assert fake_chat.session_ids[0] in client.chat_sessions
    assert client.safety_alerts.rows == []


def test_chat_receives_account_language(client, fake_chat):
    client.register()
    assert client.patch("/api/account/language", json={"language": "uz"}).status_code == 200
    response = client.post("/api/chat", json={"message": "Ish bo‘yicha savol"})
    assert response.status_code == 200
    assert fake_chat.languages == ["uz"]


def test_paid_chat_uses_openai_provider(client, fake_chat):
    client.register()
    account = next(iter(client.accounts.values()))
    account["subscription_expires_at"] = datetime.now(timezone.utc) + timedelta(days=1)
    response = client.post("/api/chat", json={"message": "Вопрос"})
    assert response.status_code == 200
    assert fake_chat.asked[0][2] is False


def test_chat_errors_are_reported_without_breaking(client, fake_chat):
    client.register()
    for error, code in ((ChatInputError("Слишком длинное сообщение."), 422), (ProfileError("Сначала добавьте резюме."), 422),
                        (AIError("лимит"), 503)):
        fake_chat.error = error
        r = client.post("/api/chat", json={"message": "вопрос"})
        assert r.status_code == code and r.json()["detail"]
    assert "недоступен" in r.json()["detail"] and "лимит" not in r.json()["detail"]   # внутренняя причина не раскрывается
    assert client.post("/api/chat", json={"message": "x" * 2001}).status_code == 422
    assert client.post("/api/chat", json={}).status_code == 422
    assert client.get("/api/me").json()["usage"]["chat"]["daily_used"] == 0


def test_flagged_chat_message_creates_metadata_only_safety_alert(client, fake_chat, monkeypatch):
    client.register()
    message = "A potentially harmful message for the moderation test."

    async def flagged(text):
        assert text == message
        return ["illicit"]

    monkeypatch.setattr(web.chat_moderation, "flagged_categories", flagged)
    response = client.post("/api/chat", json={"message": message})

    assert response.status_code == 200
    alert = client.safety_alerts.rows[0]
    assert alert["account_id"] == str(client.accounts["ann@example.com"]["_id"])
    assert alert["source"] == "text" and alert["categories"] == ["illicit"]
    assert "created_at" in alert
    assert message not in str(alert)
    assert "ann@example.com" not in str(alert)
    assert fake_chat.asked[0][1] == message


def test_chat_is_not_sent_when_moderation_is_unavailable(client, fake_chat, monkeypatch):
    client.register()

    async def unavailable(_text):
        raise web.chat_moderation.ChatModerationError("service unavailable")

    monkeypatch.setattr(web.chat_moderation, "flagged_categories", unavailable)
    response = client.post("/api/chat", json={"message": "A message"})

    assert response.status_code == 503
    assert "не отправлено" in response.json()["detail"]
    assert fake_chat.asked == []
    assert client.get("/api/me").json()["usage"]["chat"]["daily_used"] == 0


def test_chat_is_rate_limited(client, fake_chat):
    client.register()
    account = client.accounts["ann@example.com"]
    account["plan"] = "full_search"
    account["subscription_expires_at"] = datetime.now(timezone.utc) + timedelta(days=30)
    codes = [client.post("/api/chat", json={"message": "вопрос"}).status_code for _ in range(22)]
    assert codes[:20] == [200] * 20 and 429 in codes[20:]


def test_usage_limits_are_exposed_and_search_stops_after_four_runs_for_free(client):
    client.register()
    usage = client.get("/api/me").json()["usage"]
    assert usage["chat"]["daily_limit"] == 10
    assert usage["chat"]["period_limit"] == 100
    assert usage["search"]["daily_limit"] == 4
    assert usage["voice"]["session_limit"] == 5

    client.put("/api/resume", json={"text": "Опыт Python и SQL. " * 10})
    client.put("/api/filters", json={"keywords": ["Python"]})
    responses = [client.get("/api/search") for _ in range(5)]
    assert all(response.status_code == 200 for response in responses[:4])
    assert responses[4].status_code == 429
    assert "4 поиска" in responses[4].json()["detail"]
    assert client.get("/api/me").json()["usage"]["search"]["daily_used"] == 4


def test_chat_daily_limit_and_paid_plan_quotas(client, fake_chat):
    client.register()
    free_responses = [client.post("/api/chat", json={"message": "вопрос"}) for _ in range(11)]
    assert all(response.status_code == 200 for response in free_responses[:10])
    assert free_responses[10].status_code == 429
    assert "Дневной лимит" in free_responses[10].json()["detail"]

    account = client.accounts["ann@example.com"]
    account["plan"] = "sprint"
    account["subscription_started_at"] = datetime.now(timezone.utc)
    account["subscription_expires_at"] = datetime.now(timezone.utc) + timedelta(days=15)
    sprint_usage = client.get("/api/me").json()["usage"]
    assert sprint_usage["chat"]["daily_limit"] == 50
    assert sprint_usage["chat"]["period_limit"] == 700
    assert sprint_usage["analysis"]["daily_limit"] == 25
    assert sprint_usage["analysis"]["period_limit"] == 200
    assert sprint_usage["voice"]["daily_limit"] == 10
    assert sprint_usage["voice"]["period_limit"] == 15


def test_chat_history_and_clear(client, fake_chat):
    client.register()
    fake_chat.messages = [{"role": "user", "text": "привет", "vacancies": [], "notice": ""}]
    assert client.get("/api/chat").json()["messages"][0]["text"] == "привет"
    assert client.delete("/api/chat").json() == {"messages": []}
    assert client.get("/api/chat").json()["messages"] == []


def test_chat_sessions_are_listed_and_scoped_to_the_owner(client):
    client.register()
    headers = {"Origin": "http://testserver"}
    created = client.post("/api/chat/sessions", headers=headers)
    assert created.status_code == 200
    session_id = created.json()["session"]["id"]
    assert client.get("/api/chat/sessions").json()["sessions"][0]["id"] == session_id

    client.register(email="bob@example.com")
    assert client.get("/api/chat/sessions").json()["sessions"] == []
    assert client.delete(f"/api/chat/sessions/{session_id}", headers=headers).status_code == 404


def test_chat_session_can_be_renamed_by_its_owner(client):
    headers = {"Origin": "http://testserver"}
    client.register()
    created = client.post("/api/chat/sessions", headers=headers)
    session_id = created.json()["session"]["id"]
    renamed = client.patch(
        f"/api/chat/sessions/{session_id}",
        json={"title": "  Поиск   Python  "},
        headers=headers,
    )
    assert renamed.status_code == 200 and renamed.json()["title"] == "Поиск Python"
    assert client.get("/api/chat/sessions").json()["sessions"][0]["title"] == "Поиск Python"
    assert client.patch(
        f"/api/chat/sessions/{session_id}",
        json={"title": "Чужой чат"},
        headers={"Origin": "https://attacker.example"},
    ).status_code == 403
    assert client.patch(
        "/api/chat/sessions/invalid",
        json={"title": "Название"},
        headers=headers,
    ).status_code == 404


def test_chat_edit_and_retry_require_latest_exchange_and_consume_quota(client, fake_chat):
    client.register()
    headers = {"Origin": "http://testserver"}
    created = client.post("/api/chat/sessions", headers=headers)
    session_id = created.json()["session"]["id"]
    client.chat_messages.extend([
        {
            "user_id": client.users[next(iter(client.users))]["_id"],
            "session_id": session_id, "role": "user", "text": "Старый вопрос", "mode": "text",
        },
        {
            "user_id": client.users[next(iter(client.users))]["_id"],
            "session_id": session_id, "role": "assistant", "text": "Старый ответ", "mode": "text",
        },
    ])

    edited = client.post(
        "/api/chat",
        json={"message": "Исправленный вопрос", "session_id": session_id, "action": "edit"},
    )
    assert edited.status_code == 200 and edited.json()["action"] == "edit"
    assert fake_chat.previous_exchanges[-1][0]["text"] == "Старый вопрос"
    assert edited.json()["usage"]["chat"]["daily_used"] == 1

    retried = client.post(
        "/api/chat",
        json={"message": "Старый вопрос", "session_id": session_id, "action": "retry"},
    )
    assert retried.status_code == 200 and retried.json()["action"] == "retry"
    assert fake_chat.previous_exchanges[-1][0]["text"] == "Старый вопрос"
    assert retried.json()["usage"]["chat"]["daily_used"] == 2

    invalid = client.post(
        "/api/chat",
        json={"message": "Другой текст", "session_id": session_id, "action": "retry"},
    )
    assert invalid.status_code == 409
    assert client.get("/api/me").json()["usage"]["chat"]["daily_used"] == 2


def test_chat_retry_after_failed_reply_refunds_quota(client, fake_chat):
    client.register()
    fake_chat.error = AIError("provider unavailable")
    first = client.post("/api/chat", json={"message": "Вопрос"})
    assert first.status_code == 503
    assert client.get("/api/me").json()["usage"]["chat"]["daily_used"] == 0

    fake_chat.error = None
    retry = client.post(
        "/api/chat",
        json={"message": "Вопрос", "session_id": fake_chat.session_ids[-1], "action": "retry"},
    )
    assert retry.status_code == 200
    assert retry.json()["usage"]["chat"]["daily_used"] == 1


def test_live_chat_requires_login_and_resume(client, monkeypatch):
    request = {"sdp": "offer-sdp"}
    headers = {"Origin": "http://testserver"}
    assert client.post("/api/chat/live-session", json=request, headers=headers).status_code == 401
    client.register()
    assert client.post("/api/chat/live-session", json=request, headers=headers).status_code == 422

    client.put("/api/resume", json={"text": "Python backend developer with API and database experience. " * 3})
    client.patch("/api/account/language", json={"language": "uz"})
    async def create_session(sdp, resume, *, language="ru"):
        assert sdp == "offer-sdp"
        assert "Python backend developer" in resume
        assert language == "uz"
        return "answer-sdp"

    monkeypatch.setattr(web, "create_live_session", create_session)
    response = client.post("/api/chat/live-session", json=request, headers=headers)
    assert response.status_code == 200 and response.json()["sdp"] == "answer-sdp"
    assert response.json()["session_limit_minutes"] == 5
    assert response.json()["usage"]["voice"]["daily_remaining"] == 0
    assert client.post("/api/chat/live-session", json=request, headers=headers).status_code == 429


def test_failed_live_session_refunds_reserved_minutes(client, monkeypatch):
    client.register()
    client.put("/api/resume", json={"text": "Python backend developer with API and database experience. " * 3})

    async def unavailable(*_args, **_kwargs):
        raise web.LiveSessionError("provider unavailable")

    monkeypatch.setattr(web, "create_live_session", unavailable)
    response = client.post(
        "/api/chat/live-session",
        json={"sdp": "offer-sdp"},
        headers={"Origin": "http://testserver"},
    )
    assert response.status_code == 502
    usage = client.get("/api/me").json()["usage"]["voice"]
    assert usage["daily_used"] == 0 and usage["period_used"] == 0


def test_voice_chat_transcript_is_saved_to_chat_history(client):
    client.register()
    response = client.post(
        "/api/chat/voice-transcript",
        json={"messages": [{"role": "user", "text": "Расскажите о вакансии."},
                           {"role": "assistant", "text": "Уточните целевую должность."}]},
        headers={"Origin": "http://testserver"},
    )
    assert response.status_code == 200 and response.json()["saved"] == 2
    assert response.json()["session_id"] in client.chat_sessions
    assert [message["role"] for message in client.chat_messages] == ["user", "assistant"]
    assert [message["mode"] for message in client.chat_messages] == ["voice", "voice"]


def test_voice_transcript_moderates_only_user_messages(client, monkeypatch):
    client.register()
    received = []

    async def flagged(texts):
        received.extend(texts)
        return ["violence"]

    monkeypatch.setattr(web.chat_moderation, "flagged_categories", flagged)
    response = client.post(
        "/api/chat/voice-transcript",
        json={"messages": [
            {"role": "user", "text": "User voice transcript"},
            {"role": "assistant", "text": "Assistant response"},
        ]},
        headers={"Origin": "http://testserver"},
    )

    assert response.status_code == 200
    assert received == ["User voice transcript"]
    alert = client.safety_alerts.rows[0]
    assert alert["source"] == "voice"
    assert alert["categories"] == ["violence"]
    assert "User voice transcript" not in str(alert)


def test_live_chat_rejects_cross_origin(client, monkeypatch):
    client.register()
    client.put("/api/resume", json={"text": "Python backend developer with API and database experience. " * 3})
    called = False

    async def create_session(*_args):
        nonlocal called
        called = True
        return "answer-sdp"

    monkeypatch.setattr(web, "create_live_session", create_session)
    response = client.post(
        "/api/chat/live-session",
        json={"sdp": "offer-sdp"},
        headers={"Origin": "https://attacker.example"},
    )
    assert response.status_code == 403 and not called


def test_search_stream_reports_stages_and_rejected(client, monkeypatch):
    async def staged(uid, on_plan=None, on_stage=None, *, per_source_limit=None):
        await on_stage("Читаю ваше резюме…")
        await on_stage("Подбираю подходящие под резюме…")
        await on_plan(0, 0)
        yield AnalysisItem({"_id": ObjectId(), "title": "Повар", "company": "X"}, None, rejected=True)

    client.register()
    client.put("/api/resume", json={"text": "Опыт Python и SQL. " * 10})
    client.put("/api/filters", json={"keywords": ["Python"]})
    monkeypatch.setattr(container.analysis, "search", staged)
    text = client.get("/api/search").text
    assert "event: stage" in text and "Читаю ваше резюме" in text and "Подбираю подходящие под резюме" in text
    assert text.index("Читаю ваше резюме") < text.index("Подбираю подходящие")
    assert '"rejected": 1' in text and '"shown": 0' in text and '"failed": 0' in text and "event: card" not in text


def test_search_stream_marks_best_available_results(client, monkeypatch):
    async def staged(uid, on_plan=None, on_stage=None, *, per_source_limit=None):
        await on_plan(1, 0)
        yield AnalysisItem(
            {"_id": ObjectId(), "title": "Python Dev", "company": "Acme"},
            {"match_score": 25, "missing_skills": [], "matched_skills": []},
            best_available=True,
        )

    client.register()
    client.put("/api/resume", json={"text": "Опыт Python и SQL. " * 10})
    client.put("/api/filters", json={"keywords": ["Python"]})
    monkeypatch.setattr(container.analysis, "search", staged)
    text = client.get("/api/search").text

    assert "event: card" in text and '"match_score": 25' in text
    assert '"best_available": true' in text and '"shown": 1' in text


class _AdminCursor:
    def __init__(self, rows):
        self.rows = list(rows)

    def sort(self, key, direction=1):
        self.rows.sort(key=lambda row: row.get(key) or datetime.min.replace(tzinfo=timezone.utc), reverse=direction < 0)
        return self

    def skip(self, count):
        self.rows = self.rows[count:]
        return self

    def limit(self, count):
        self.rows = self.rows[:count]
        return self

    async def to_list(self, length=None):
        return self.rows[:length] if length is not None else list(self.rows)


class _AdminCollection:
    def __init__(self, rows=None):
        self.rows = list(rows or [])

    @classmethod
    def _matches(cls, row, query):
        for key, expected in query.items():
            if key == "$and":
                if not all(cls._matches(row, branch) for branch in expected):
                    return False
                continue
            if key == "$or":
                if not any(cls._matches(row, branch) for branch in expected):
                    return False
                continue
            actual = row.get(key)
            if isinstance(expected, dict):
                if "$in" in expected and actual not in expected["$in"]:
                    return False
                if "$nin" in expected and actual in expected["$nin"]:
                    return False
                if "$gt" in expected and (actual is None or actual <= expected["$gt"]):
                    return False
                if "$gte" in expected and (actual is None or actual < expected["$gte"]):
                    return False
                if "$lt" in expected and (actual is None or actual >= expected["$lt"]):
                    return False
                if "$lte" in expected and (actual is None or actual > expected["$lte"]):
                    return False
                if "$exists" in expected and ((key in row) != expected["$exists"]):
                    return False
                if "$ne" in expected and actual == expected["$ne"]:
                    return False
                if "$type" in expected:
                    if expected["$type"] == "number" and (
                        isinstance(actual, bool) or not isinstance(actual, (int, float))
                    ):
                        return False
                if "$regex" in expected and not re.search(
                    expected["$regex"], str(actual or ""), re.I if expected.get("$options") == "i" else 0
                ):
                    return False
            elif actual != expected:
                return False
        return True

    def find(self, query=None, projection=None):
        query = query or {}
        rows = [dict(row) for row in self.rows if self._matches(row, query)]
        if projection and projection.get("password_hash") == 0:
            for row in rows:
                row.pop("password_hash", None)
        return _AdminCursor(rows)

    async def find_one(self, query, projection=None):
        rows = await self.find(query, projection).limit(1).to_list(1)
        return rows[0] if rows else None

    async def count_documents(self, query):
        return sum(1 for row in self.rows if self._matches(row, query))

    async def insert_one(self, row):
        stored = dict(row)
        stored.setdefault("_id", ObjectId())
        self.rows.append(stored)
        return SimpleNamespace(inserted_id=stored["_id"])

    async def update_one(self, query, update, upsert=False):
        for row in self.rows:
            if self._matches(row, query):
                row.update(update.get("$set", {}))
                for key, amount in update.get("$inc", {}).items():
                    row[key] = row.get(key, 0) + amount
                for key in update.get("$unset", {}):
                    row.pop(key, None)
                return SimpleNamespace(matched_count=1, modified_count=1)
        if upsert:
            row = dict(query)
            row.update(update.get("$set", {}))
            self.rows.append(row)
            return SimpleNamespace(matched_count=0, modified_count=1, upserted_id=row.get("_id"))
        return SimpleNamespace(matched_count=0, modified_count=0)

    async def delete_one(self, query):
        for index, row in enumerate(self.rows):
            if self._matches(row, query):
                self.rows.pop(index)
                return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)

    async def delete_many(self, query):
        before = len(self.rows)
        self.rows[:] = [row for row in self.rows if not self._matches(row, query)]
        return SimpleNamespace(deleted_count=before - len(self.rows))


def _admin_mongo_for(client):
    quota_rows = [
        {"user_key": user_key, "feature": feature, **record}
        for (user_key, feature), record in client.usage_records.items()
    ]
    async def ping():
        return True

    return SimpleNamespace(
        ping=ping,
        web_accounts=_AdminCollection(client.accounts.values()),
        web_sessions=_AdminCollection(),
        users=_AdminCollection(client.users.values()),
        usage_limits=_AdminCollection(quota_rows),
        vacancies=_AdminCollection(),
        chat_messages=_AdminCollection(client.chat_messages),
        chat_sessions=_AdminCollection(client.chat_sessions.values()),
        analysis_logs=_AdminCollection(),
        interview_history=_AdminCollection(client.interview_history.values()),
        purchase_pins=_AdminCollection(),
        admin_audit_log=_AdminCollection(),
        admin_settings=_AdminCollection(),
        admin_pending_actions=_AdminCollection(),
        admin_safety_alerts=_AdminCollection(),
    )


def test_admin_panel_requires_explicit_admin_role(client, monkeypatch):
    client.register()
    monkeypatch.setattr(web.settings, "admin_emails", "root@example.com")
    assert client.get("/api/admin/overview").status_code == 403
    assert client.register("root@example.com").status_code == 409
    assert client.get("/api/admin/overview").status_code == 403
    client.post("/api/auth/logout")
    assert client.get("/api/admin/overview").status_code == 401


def test_safety_alerts_are_admin_only_and_can_be_acknowledged(client, monkeypatch):
    monkeypatch.setattr(web.settings, "admin_emails", "root@example.com")
    client.provision_admin("root@example.com")
    client.register("person@example.com")
    memory = _admin_mongo_for(client)
    alert_id = ObjectId()
    memory.admin_safety_alerts.rows.append({
        "_id": alert_id,
        "account_id": str(client.accounts["person@example.com"]["_id"]),
        "source": "text",
        "categories": ["illicit"],
        "created_at": datetime.now(timezone.utc),
        "message": "private text must never appear in the admin response",
    })
    monkeypatch.setattr(web, "mongo", memory)

    assert client.get("/api/admin/safety-alerts").status_code == 403
    client.post(
        "/api/auth/login",
        json={"login": "root", "email": "root@example.com", "password": "correct-horse"},
    )
    response = client.get("/api/admin/safety-alerts")
    assert response.status_code == 200
    payload = response.json()
    assert payload["unread"] == 1
    assert payload["items"][0]["id"] == str(alert_id)
    assert payload["items"][0]["account_id"] == str(client.accounts["person@example.com"]["_id"])
    assert set(payload["items"][0]) == {"id", "account_id", "source", "categories", "created_at", "reviewed"}
    assert "person@example.com" not in json.dumps(payload)
    assert "private text must never appear" not in json.dumps(payload)

    url = f"/api/admin/safety-alerts/{alert_id}/acknowledge"
    assert client.post(url, headers={"Origin": "https://attacker.example"}).status_code == 403
    acknowledged = client.post(url, headers={"Origin": "http://testserver"})
    assert acknowledged.status_code == 200
    refreshed = client.get("/api/admin/safety-alerts").json()
    assert refreshed["unread"] == 0 and refreshed["items"][0]["reviewed"] is True
    assert memory.admin_safety_alerts.rows[0]["read_by"] == str(client.accounts["root@example.com"]["_id"])


def test_admin_site_settings_are_persisted_and_gate_registration(client, monkeypatch):
    monkeypatch.setattr(web.settings, "admin_emails", "root@example.com")
    client.provision_admin("root@example.com")
    client.post(
        "/api/auth/login",
        json={"login": "root", "email": "root@example.com", "password": "correct-horse"},
    )
    memory = _admin_mongo_for(client)
    monkeypatch.setattr(web, "mongo", memory)

    assert client.get("/api/site-settings").json() == {
        "registration_enabled": True,
        "announcement": "",
    }
    response = client.patch(
        "/api/admin/settings",
        json={"registration_enabled": False, "announcement": "Плановые работы"},
        headers={"Origin": "http://testserver"},
    )
    assert response.status_code == 200
    assert client.get("/api/admin/settings").json() == {
        "registration_enabled": False,
        "announcement": "Плановые работы",
    }
    assert client.get("/api/site-settings").json() == response.json()
    assert memory.admin_audit_log.rows[-1]["action"] == "site_settings"
    assert memory.admin_audit_log.rows[-1]["status"] == "completed"

    rejected = client.post(
        "/api/auth/register/request",
        json={
            "login": "new_user",
            "email": "new@example.com",
            "password": "correct-horse",
        },
    )
    assert rejected.status_code == 403
    assert "new@example.com" not in client.accounts


def test_admin_can_remove_resume_and_records_non_sensitive_audit(client, monkeypatch):
    monkeypatch.setattr(web.settings, "admin_emails", "root@example.com")
    client.provision_admin("root@example.com")
    client.register("person@example.com")
    target = client.accounts["person@example.com"]
    user = next(row for row in client.users.values() if row["telegram_id"] == target["user_key"])
    user.update({
        "resume_text": "Private resume content",
        "resume_name": "resume.pdf",
        "resume_profile": {"role": "Engineer"},
        "resume_profile_hash": "private-hash",
    })
    client.post(
        "/api/auth/login",
        json={"login": "root", "email": "root@example.com", "password": "correct-horse"},
    )
    memory = _admin_mongo_for(client)
    monkeypatch.setattr(web, "mongo", memory)

    response = client.delete(
        f"/api/admin/users/{target['_id']}/resume",
        headers={"Origin": "http://testserver"},
    )
    assert response.status_code == 200
    assert user["resume_text"] == ""
    assert not {"resume_name", "resume_profile", "resume_profile_hash"} & user.keys()
    assert memory.admin_audit_log.rows[-1]["action"] == "resume_remove"
    assert memory.admin_audit_log.rows[-1]["status"] == "completed"
    assert "Private resume content" not in repr(memory.admin_audit_log.rows)


def test_luna_action_requires_confirmation_and_is_single_use(client, monkeypatch):
    monkeypatch.setattr(web.settings, "admin_emails", "root@example.com")
    client.provision_admin("root@example.com")
    client.register("person@example.com")
    target = client.accounts["person@example.com"]
    client.post(
        "/api/auth/login",
        json={"login": "root", "email": "root@example.com", "password": "correct-horse"},
    )
    memory = _admin_mongo_for(client)
    monkeypatch.setattr(web, "mongo", memory)

    async def propose_action(messages, context):
        assert messages[-1]["content"] == "Заблокируй person@example.com"
        assert context["site_settings"]["registration_enabled"] is True
        return {
            "reply": "Подготовила блокировку. Подтверди действие.",
            "tool_call": {
                "name": "set_account_blocked",
                "arguments": {"email": "person@example.com", "blocked": True},
            },
        }

    monkeypatch.setattr(web.admin_assistant, "generate_response", propose_action)
    headers = {"Origin": "http://testserver"}
    proposal_response = client.post(
        "/api/admin/luna/chat",
        json={"messages": [{"role": "user", "content": "Заблокируй person@example.com"}]},
        headers=headers,
    )
    assert proposal_response.status_code == 200
    proposal = proposal_response.json()["proposal"]
    assert target.get("admin_blocked") is None
    pending = memory.admin_pending_actions.rows[0]
    assert pending["status"] == "pending"

    confirmed = client.post(
        f"/api/admin/luna/actions/{proposal['id']}/confirm",
        headers=headers,
    )
    assert confirmed.status_code == 200
    assert target["admin_blocked"] is True
    assert pending["status"] == "completed"
    assert memory.admin_audit_log.rows[-1]["action"] == "block"

    repeated = client.post(
        f"/api/admin/luna/actions/{proposal['id']}/confirm",
        headers=headers,
    )
    assert repeated.status_code == 409


def test_admin_blacklist_notifies_and_denies_access_until_removed(client, monkeypatch):
    monkeypatch.setattr(web.settings, "admin_emails", "root@example.com")
    client.register("person@example.com")
    target = client.accounts["person@example.com"]
    client.post("/api/auth/logout")
    client.provision_admin("root@example.com")
    client.post(
        "/api/auth/login",
        json={"login": "root", "email": "root@example.com", "password": "correct-horse"},
    )
    memory = _admin_mongo_for(client)
    memory.web_sessions.rows.append({"account_id": target["_id"]})
    monkeypatch.setattr(web, "mongo", memory)
    sent = []
    monkeypatch.setattr(web, "send_email", lambda *args: sent.append(args))
    headers = {"Origin": "http://testserver"}
    endpoint = f"/api/admin/users/{target['_id']}/block"

    blocked = client.patch(endpoint, json={"blocked": True}, headers=headers)
    assert blocked.status_code == 200
    assert blocked.json()["notification_sent"] is True
    assert target["admin_blocked"] is True
    assert memory.web_sessions.rows == []
    assert sent[0][0] == "person@example.com"
    assert "заблокирован" in sent[0][1].lower()
    assert "чёрный список" in sent[0][2].lower()
    listing = client.get("/api/admin/users?status=blocked")
    assert [row["email"] for row in listing.json()["items"]] == ["person@example.com"]

    client.post("/api/auth/logout")
    denied = client.post(
        "/api/auth/login",
        json={"login": "person", "email": "person@example.com", "password": "correct-horse"},
    )
    assert denied.status_code == 403
    assert "чёрный список" in denied.json()["detail"].lower()

    client.post(
        "/api/auth/login",
        json={"login": "root", "email": "root@example.com", "password": "correct-horse"},
    )
    removed = client.patch(endpoint, json={"blocked": False}, headers=headers)
    assert removed.status_code == 200
    assert removed.json()["blocked"] is False
    assert target["admin_blocked"] is False
    assert "admin_blocked_at" not in target

    def email_failure(*_args):
        raise web.EmailDeliveryError("mail unavailable")

    monkeypatch.setattr(web, "send_email", email_failure)
    failed_notice = client.patch(endpoint, json={"blocked": True}, headers=headers)
    assert failed_notice.status_code == 200
    assert failed_notice.json()["notification_sent"] is False
    assert target["admin_blocked"] is True
    client.patch(endpoint, json={"blocked": False}, headers=headers)
    assert client.post(
        "/api/auth/login",
        json={"login": "person", "email": "person@example.com", "password": "correct-horse"},
    ).status_code == 200


def test_admin_can_inspect_users_and_audit_plan_changes(client, monkeypatch):
    monkeypatch.setattr(web.settings, "admin_emails", "root@example.com")
    client.provision_admin("root@example.com")
    client.register("person@example.com")
    client.users[-2]["resume_text"] = "Private resume text for admin review."
    client.post(
        "/api/auth/login",
        json={"login": "root", "email": "root@example.com", "password": "correct-horse"},
    )
    client.usage_records[(-2, "search")] = {"day_key": "2026-11-30", "daily_used": 2, "period_used": 2}
    memory = _admin_mongo_for(client)
    monkeypatch.setattr(web, "mongo", memory)

    overview = client.get("/api/admin/overview")
    assert overview.status_code == 200 and overview.json()["accounts"] == 2
    listing = client.get("/api/admin/users?q=person")
    assert listing.status_code == 200 and listing.json()["total"] == 1
    listed_account = listing.json()["items"][0]
    assert listed_account["email"] == "person@example.com"
    assert "password_hash" not in json.dumps(listing.json())

    target = client.accounts["person@example.com"]
    details = client.get(f"/api/admin/users/{target['_id']}")
    assert details.status_code == 200
    assert details.json()["resume_text"] == "Private resume text for admin review."

    headers = {"Origin": "http://testserver"}
    changed = client.patch(
        f"/api/admin/users/{target['_id']}/subscription",
        json={"plan": "sprint", "days": 15},
        headers=headers,
    )
    assert changed.status_code == 200
    assert target["plan"] == "sprint"
    assert memory.admin_audit_log.rows[-1]["status"] == "completed"
    assert memory.admin_audit_log.rows[-1]["action"] == "subscription"


def test_admin_health_user_filters_and_profile_updates(client, monkeypatch):
    monkeypatch.setattr(web.settings, "admin_emails", "root@example.com")
    client.provision_admin("root@example.com")
    client.register("person@example.com")
    client.register("paid@example.com")
    client.post(
        "/api/auth/login",
        json={"login": "root", "email": "root@example.com", "password": "correct-horse"},
    )
    target = client.accounts["person@example.com"]
    paid = client.accounts["paid@example.com"]
    target["admin_blocked"] = True
    paid["plan"] = "sprint"
    paid["subscription_expires_at"] = datetime.now(timezone.utc) + timedelta(days=5)
    memory = _admin_mongo_for(client)
    monkeypatch.setattr(web, "mongo", memory)
    headers = {"Origin": "http://testserver"}

    health = client.get("/api/admin/health")
    assert health.status_code == 200
    assert health.json()["database"] is True
    assert "api_key" not in json.dumps(health.json()).lower()

    blocked = client.get("/api/admin/users?status=blocked")
    assert blocked.status_code == 200
    assert [row["email"] for row in blocked.json()["items"]] == ["person@example.com"]
    subscribed = client.get("/api/admin/users?status=subscribed")
    assert subscribed.status_code == 200
    assert [row["email"] for row in subscribed.json()["items"]] == ["paid@example.com"]

    updated = client.patch(
        f"/api/admin/users/{target['_id']}/profile",
        json={
            "name": "New Name",
            "login": "new_login",
            "email": "new-person@example.com",
            "language": "uz",
        },
        headers=headers,
    )
    assert updated.status_code == 200
    assert target["name"] == "New Name"
    assert target["login"] == "new_login"
    assert target["email"] == "new-person@example.com"
    assert target["language"] == "uz"
    assert memory.admin_audit_log.rows[-1]["action"] == "profile_update"
    reserved_email = client.patch(
        f"/api/admin/users/{target['_id']}/profile",
        json={"name": "New Name", "login": "new_login", "email": "root@example.com"},
        headers=headers,
    )
    assert reserved_email.status_code == 409
    assert target["email"] == "new-person@example.com"


def test_admin_user_sort_plan_filter_and_audit_search(client, monkeypatch):
    monkeypatch.setattr(web.settings, "admin_emails", "root@example.com")
    client.provision_admin("root@example.com")
    client.register("alpha@example.com", login="alpha_user")
    client.register("beta@example.com", login="beta_user")
    client.post(
        "/api/auth/login",
        json={"login": "root", "email": "root@example.com", "password": "correct-horse"},
    )
    alpha = client.accounts["alpha@example.com"]
    beta = client.accounts["beta@example.com"]
    alpha["name"] = "Alpha User"
    beta["name"] = "Beta User"
    alpha["created_at"] = datetime(2026, 11, 1, tzinfo=timezone.utc)
    beta["created_at"] = datetime(2026, 11, 2, tzinfo=timezone.utc)
    alpha["name"] = "=1+1"
    beta["plan"] = "sprint"
    beta["subscription_expires_at"] = datetime.now(timezone.utc) + timedelta(days=4)
    memory = _admin_mongo_for(client)
    monkeypatch.setattr(web, "mongo", memory)

    sorted_users = client.get("/api/admin/users?sort=email&order=asc")
    assert sorted_users.status_code == 200
    assert [row["email"] for row in sorted_users.json()["items"]] == [
        "alpha@example.com", "beta@example.com",
    ]
    assert sorted_users.json()["total"] == 2
    own_account = client.get("/api/admin/users?q=root@example.com")
    assert own_account.status_code == 200
    assert own_account.json()["total"] == 0
    paid = client.get("/api/admin/users?plan=sprint")
    assert [row["email"] for row in paid.json()["items"]] == ["beta@example.com"]

    assert client.get("/api/admin/users/export.csv").status_code == 404
    updated = client.patch(
        f"/api/admin/users/{alpha['_id']}/profile",
        json={"name": "Alpha User", "login": "alpha_user"},
        headers={"Origin": "http://testserver"},
    )
    assert updated.status_code == 200
    audit = client.get("/api/admin/audit?action=profile_update&status=completed")
    assert audit.status_code == 200
    assert audit.json()["total"] == 1
    assert audit.json()["items"][0]["action"] == "profile_update"


def test_admin_user_details_include_safe_metadata_and_password_reset_revokes_sessions(client, monkeypatch):
    monkeypatch.setattr(web.settings, "admin_emails", "root@example.com")
    client.provision_admin("root@example.com")
    client.register("person@example.com")
    target = client.accounts["person@example.com"]
    target.update({
        "telegram_id": 123456,
        "updated_at": datetime(2026, 11, 30, tzinfo=timezone.utc),
        "password_changed_at": datetime(2026, 11, 29, tzinfo=timezone.utc),
        "subscription_started_at": datetime(2026, 11, 28, tzinfo=timezone.utc),
    })
    client.users[-2]["resume_profile"] = {"skills": ["Python", "SQL"]}
    client.users[-2]["interview_trial_used"] = True
    client.chat_sessions["chat-one"] = {
        "_id": "chat-one",
        "user_id": client.users[-2]["_id"],
        "title": "Подготовка к собеседованию",
        "modes": ["text"],
        "created_at": datetime(2026, 11, 28, tzinfo=timezone.utc),
        "updated_at": datetime(2026, 11, 29, tzinfo=timezone.utc),
    }
    for index in range(11):
        client.chat_sessions[f"chat-{index}"] = {
            "_id": f"chat-{index}",
            "user_id": client.users[-2]["_id"],
            "title": f"Чат {index}",
            "modes": ["text"],
            "created_at": datetime(2026, 11, 20, tzinfo=timezone.utc),
            "updated_at": datetime(2026, 11, 20, index, tzinfo=timezone.utc),
        }
    client.interview_history["interview-one"] = {
        "user_key": target["user_key"],
        "target": "Python-разработчик",
        "mode": "text",
        "started_at": datetime(2026, 11, 29, tzinfo=timezone.utc),
        "completed_at": datetime(2026, 11, 29, tzinfo=timezone.utc),
        "turns": [{"score": 4}],
        "transcript": [{"role": "user", "text": "Private interview transcript"}],
        "summary": {"average_score": 4},
    }
    for index in range(10):
        client.interview_history[f"interview-{index}"] = {
            "user_key": target["user_key"],
            "target": f"Специалист {index}",
            "mode": "text",
            "started_at": datetime(2026, 11, 20, tzinfo=timezone.utc),
            "completed_at": datetime(2026, 11, 20, index, tzinfo=timezone.utc),
            "turns": [],
            "summary": {},
        }
    client.post(
        "/api/auth/login",
        json={"login": "root", "email": "root@example.com", "password": "correct-horse"},
    )
    memory = _admin_mongo_for(client)
    memory.web_sessions.rows.extend([
        {"account_id": target["_id"]},
        {"account_id": client.accounts["root@example.com"]["_id"]},
    ])
    monkeypatch.setattr(web, "mongo", memory)

    details = client.get(f"/api/admin/users/{target['_id']}")
    body = details.json()
    assert details.status_code == 200
    assert body["account"]["telegram_id"] == 123456
    assert body["account"]["password_changed_at"] == "2026-11-29T00:00:00+00:00"
    assert body["resume_profile"] == {"skills": ["Python", "SQL"]}
    assert body["recent_chats"][0]["title"] == "Подготовка к собеседованию"
    assert body["recent_interviews"][0]["average_score"] == 4
    assert body["counts"]["chat_sessions"] == 12
    assert "transcript" not in json.dumps(body)
    assert "password_hash" not in json.dumps(body)

    headers = {"Origin": "http://testserver"}
    chat_page = client.get(
        f"/api/admin/users/{target['_id']}/activity?kind=chats&offset=10&limit=10"
    )
    interview_page = client.get(
        f"/api/admin/users/{target['_id']}/activity?kind=interviews&offset=10&limit=10"
    )
    assert chat_page.status_code == 200
    assert chat_page.json()["total"] == 12
    assert len(chat_page.json()["items"]) == 2
    assert interview_page.status_code == 200
    assert interview_page.json()["total"] == 11
    assert len(interview_page.json()["items"]) == 1

    mismatch = client.patch(
        f"/api/admin/users/{target['_id']}/password",
        json={"password": "long-password-123", "confirmation": "different-password"},
        headers=headers,
    )
    assert mismatch.status_code == 422
    changed = client.patch(
        f"/api/admin/users/{target['_id']}/password",
        json={"password": "new-strong-password-123", "confirmation": "new-strong-password-123"},
        headers=headers,
    )
    assert changed.status_code == 200
    assert changed.json() == {"ok": True, "sessions_revoked": True}
    assert "telegram_id" not in target
    assert [row["account_id"] for row in memory.web_sessions.rows] == [
        client.accounts["root@example.com"]["_id"],
    ]
    assert memory.admin_audit_log.rows[-1]["action"] == "password_reset"
    assert "new-strong-password-123" not in repr(memory.admin_audit_log.rows)

    old_password = client.post(
        "/api/auth/login",
        json={"login": "person", "email": "person@example.com", "password": "correct-horse"},
    )
    new_password = client.post(
        "/api/auth/login",
        json={"login": "person", "email": "person@example.com", "password": "new-strong-password-123"},
    )
    assert old_password.status_code == 401
    assert new_password.status_code == 200

    admin_login = client.post(
        "/api/auth/login",
        json={"login": "root", "email": "root@example.com", "password": "correct-horse"},
    )
    assert admin_login.status_code == 200
    memory.web_sessions.rows.append({"account_id": target["_id"]})
    revoked = client.post(
        f"/api/admin/users/{target['_id']}/sessions/revoke",
        json={},
        headers=headers,
    )
    assert revoked.status_code == 200
    assert revoked.json()["revoked"] == 1
    assert [row["account_id"] for row in memory.web_sessions.rows] == [
        client.accounts["root@example.com"]["_id"],
    ]

    unlinked = client.post(
        f"/api/admin/users/{target['_id']}/telegram/unlink",
        json={},
        headers=headers,
    )
    assert unlinked.status_code == 409
    assert "telegram_id" not in target


def test_admin_deletion_requires_email_and_records_audit(client, monkeypatch):
    monkeypatch.setattr(web.settings, "admin_emails", "root@example.com")
    client.provision_admin("root@example.com")
    client.register("person@example.com")
    client.post(
        "/api/auth/login",
        json={"login": "root", "email": "root@example.com", "password": "correct-horse"},
    )
    memory = _admin_mongo_for(client)
    monkeypatch.setattr(web, "mongo", memory)
    target = client.accounts["person@example.com"]
    url = f"/api/admin/users/{target['_id']}"
    headers = {"Origin": "http://testserver"}

    rejected = client.request(
        "DELETE", url, json={"confirm_email": "wrong@example.com"}, headers=headers
    )
    assert rejected.status_code == 422
    removed = client.request(
        "DELETE", url, json={"confirm_email": "person@example.com"}, headers=headers
    )
    assert removed.status_code == 200 and removed.json()["ok"] is True
    assert len(memory.web_accounts.rows) == 1
    assert memory.admin_audit_log.rows[-1]["action"] == "delete_account"
    assert memory.admin_audit_log.rows[-1]["status"] == "completed"
