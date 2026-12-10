"""Веб-API: те же сервисы, что и у Telegram-бота, но для браузера.

Аккаунты: логин + email + пароль, серверная сессия в httpOnly-cookie. Аккаунт общий с Telegram-ботом:
бот привязывается к нему по telegram_id, а резюме, фильтры и анализы лежат под user_key аккаунта,
поэтому сайт и бот видят одни и те же данные. Вся существующая логика (репозитории, анализ, письма)
работает без изменений.
"""
import asyncio
import json
import logging
import re
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
from typing import Literal

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, ValidationError
from pymongo.errors import DuplicateKeyError, PyMongoError

from app import container
from app import repositories as repo
from app.config import settings
from app.db import mongo
from app.services.ai_service import AIConfigurationError, AIError
from app.services.email_service import EmailDeliveryError, send_email
from app.services import admin_assistant
from app.services import chat_moderation
from app.services.live_service import LiveSessionError, create_live_session
from app.services.purchase_service import (
    PurchaseError,
    ensure_email_configured,
    ensure_purchase_flow_enabled,
    request_pin,
    confirm_pin,
)
from app.services.analysis_service import AnalysisItem, ProfileError, SearchBusyError
from app.services.chat_service import ChatInputError
from app.services.resume_parser import MAX_FILE_BYTES, MAX_RESUME_CHARS, ResumeParseError
from app.services.scraper import VacancySearchError
from app.services.usage_limits import UsageLimitExceeded
from app.services import usage_limits
from app.web import accounts
from app.web.locations import COUNTRY_NAMES, cities_for_country
from app.web.telegram_webapp import TelegramWebAppAuthError, validate_init_data

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api")

COOKIE = "sid"
RESUME_PREVIEW_CHARS = 600
NAME_PLACEHOLDER = "[Ваше имя]"  # так ИИ подписывает письма

def _client_ip(request: Request) -> str:
    peer_ip = _peer_ip(request)
    trusted_proxy_ips = {ip.strip() for ip in settings.trusted_proxy_ips.split(",") if ip.strip()}
    if peer_ip not in trusted_proxy_ips:
        return peer_ip

    forwarded_for = request.headers.get("x-forwarded-for", "").strip()
    try:
        return str(ip_address(forwarded_for))
    except ValueError:
        log.warning("Trusted proxy sent an invalid X-Forwarded-For value; using peer address.")
        return peer_ip


def _peer_ip(request: Request) -> str:
    peer_ip = request.client.host if request.client else "?"
    try:
        return str(ip_address(peer_ip))
    except ValueError:
        return peer_ip


def _forwarded_header(request: Request, name: str, fallback: str) -> str:
    peer_ip = _peer_ip(request)
    trusted_proxy_ips = {ip.strip() for ip in settings.trusted_proxy_ips.split(",") if ip.strip()}
    if peer_ip not in trusted_proxy_ips:
        return fallback
    return request.headers.get(name, fallback).split(",", 1)[0].strip()


def _ensure_same_origin(request: Request) -> None:
    origin = request.headers.get("origin", "")
    proto = _forwarded_header(request, "x-forwarded-proto", request.url.scheme)
    host = _forwarded_header(request, "x-forwarded-host", request.headers.get("host", request.url.netloc))
    expected_origin = f"{proto}://{host}"
    if origin != expected_origin:
        raise HTTPException(403, "Недопустимый источник запроса.")


def _set_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        COOKIE, token, max_age=accounts.SESSION_DAYS * 86400, httponly=True,
        samesite="lax", secure=settings.app_env == "production", path="/",
    )


async def _account(request: Request) -> dict:
    acc = await accounts.account_for_token(request.cookies.get(COOKIE))
    if not acc:
        raise HTTPException(401, "Войдите в аккаунт.")
    return acc


def _is_admin(account: dict) -> bool:
    configured_ids = {
        account_id.strip().lower()
        for account_id in settings.admin_account_ids.split(",")
        if account_id.strip()
    }
    return account.get("is_admin") is True or str(account.get("_id", "")).lower() in configured_ids


async def _admin_account(request: Request) -> dict:
    account = await _account(request)
    if not _is_admin(account):
        raise HTTPException(403, "Доступ к панели администратора запрещён.")
    return account


def _admin_date(value) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


async def _moderate_chat_content(account: dict, texts: str | list[str], source: str) -> None:
    try:
        categories = await chat_moderation.flagged_categories(texts)
    except chat_moderation.ChatModerationError as exc:
        log.warning("Chat safety check unavailable for account_id=%s: %s", account["_id"], exc)
        raise HTTPException(
            503,
            "Проверка безопасности временно недоступна. Сообщение не отправлено; попробуйте позже.",
        ) from exc
    if categories:
        await mongo.admin_safety_alerts.insert_one({
            "account_id": str(account["_id"]),
            "source": source,
            "categories": categories,
            "created_at": datetime.now(timezone.utc),
        })


def _effective_plan(account: dict, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    expires = account.get("subscription_expires_at")
    if expires and expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if expires and expires > now:
        return account.get("plan") or "sprint"
    return "free"


def _admin_user_summary(
    account: dict, user: dict | None = None, quotas: list[dict] | None = None
) -> dict:
    user = user or {}
    return {
        "id": str(account["_id"]),
        "name": account.get("name") or "",
        "login": account.get("login") or "",
        "email": account.get("email") or "",
        "user_key": account.get("user_key"),
        "telegram_id": account.get("telegram_id"),
        "language": account.get("language") or "ru",
        "created_at": _admin_date(account.get("created_at")),
        "updated_at": _admin_date(account.get("updated_at")),
        "password_changed_at": _admin_date(account.get("password_changed_at")),
        "telegram_linked": bool(account.get("telegram_id")),
        "plan": _effective_plan(account),
        "plan_expires_at": _admin_date(account.get("subscription_expires_at")),
        "plan_started_at": _admin_date(account.get("subscription_started_at")),
        "blocked": bool(account.get("admin_blocked")),
        "blocked_at": _admin_date(account.get("admin_blocked_at")),
        "resume_present": bool(user.get("resume_text")),
        "resume_chars": len(user.get("resume_text") or ""),
        "usage": {
            record.get("feature", ""): {
                "daily_used": record.get("daily_used", 0),
                "period_used": record.get("period_used", 0),
            }
            for record in quotas or []
        },
    }


async def _admin_target(account_id: str) -> dict:
    try:
        object_id = ObjectId(account_id)
    except (InvalidId, TypeError):
        raise HTTPException(404, "Аккаунт не найден.") from None
    target = await mongo.web_accounts.find_one({"_id": object_id}, {"password_hash": 0})
    if not target:
        raise HTTPException(404, "Аккаунт не найден.")
    if _is_admin(target):
        raise HTTPException(409, "Нельзя изменять или удалять аккаунт администратора из панели.")
    return target


async def _begin_admin_action(
    actor: dict, action: str, target_id: str, details: dict | None = None
):
    result = await mongo.admin_audit_log.insert_one({
        "actor_email": actor.get("email", ""),
        "actor_id": str(actor["_id"]),
        "action": action,
        "target_id": target_id,
        "details": details or {},
        "status": "started",
        "created_at": datetime.now(timezone.utc),
    })
    return result.inserted_id


async def _finish_admin_action(audit_id, status: str) -> None:
    await mongo.admin_audit_log.update_one(
        {"_id": audit_id},
        {"$set": {"status": status, "completed_at": datetime.now(timezone.utc)}},
    )


# ---------- ограничения (в памяти процесса) ----------
_hits: dict[str, deque[float]] = defaultdict(deque)
_featured_cache: tuple[float, dict] = (0, {})


def _limit(bucket: str, key: str, limit: int, window: float, message: str) -> None:
    if limit <= 0:
        return
    now = time.monotonic()
    q = _hits[f"{bucket}:{key}"]
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        raise HTTPException(429, message)
    q.append(now)


def _check_search_limit(ip: str, account_id: str) -> None:
    msg = "Слишком много поисков за последний час. Попробуйте позже."
    _limit("search-ip", ip, settings.web_searches_per_hour * 3, 3600, msg)
    _limit("search-acc", account_id, settings.web_searches_per_hour, 3600, msg)


def _check_auth_limit(ip: str) -> None:
    _limit("auth", ip, 12, 900, "Слишком много попыток входа. Подождите 15 минут.")


def _check_recovery_limit(ip: str) -> None:
    _limit("recovery-ip", ip, 5, 3600, "Слишком много запросов на восстановление. Попробуйте позже.")


REGISTER_CODE_TTL = timedelta(minutes=15)
REGISTER_CODE_MAX_ATTEMPTS = 5
REGISTER_CODE_MAX_REQUESTS_PER_HOUR = 5
RECOVERY_CODE_TTL = timedelta(minutes=15)
RECOVERY_MAX_ATTEMPTS = 5
RECOVERY_MAX_REQUESTS_PER_HOUR = 3
RECOVERY_GENERIC_MESSAGE = (
    "Если аккаунт с таким email существует, на него отправлен код. "
    "Проверьте папку «Спам»; код действует 15 минут."
)


# ---------- сериализация ----------
def _profile(user: dict) -> dict:
    resume = user.get("resume_text") or ""
    f = user.get("filters") or {}
    filters = {
        "keywords": f.get("keywords") or [],
        "location": f.get("location") or "",
        "employment_type": f.get("employment_type") or "",
        **({"schedule_type": f["schedule_type"]} if f.get("schedule_type") else {}),
        **({"no_experience": True} if f.get("no_experience") else {}),
    }
    if f.get("country") and f.get("city") and f["city"].casefold() == (f.get("location") or "").casefold():
        filters.update(country=f["country"], city=f["city"])
    return {
        "resume": {
            "has": bool(resume),
            "chars": len(resume),
            "name": (user.get("resume_name") or "") if resume else "",
            "preview": resume[:RESUME_PREVIEW_CHARS],
        },
        "filters": filters,
        "options": {
            "locations": list(COUNTRY_NAMES.values()),
            "countries": [{"code": code, "name": name} for code, name in COUNTRY_NAMES.items()],
            "employment": ["полная", "частичная", "стажировка"],
            "schedules": ["Полный день", "Неполный день", "Удалёнка", "Гибрид"],
        },
    }


def _card(item: AnalysisItem) -> dict:
    v, a = item.vacancy, item.analysis
    return {
        "id": str(v["_id"]),
        "title": v["title"],
        "company": v.get("company") or "",
        "url": v.get("url") or "",
        "skills": v.get("skills") or [],
        "match_score": a["match_score"],
        "missing_skills": a.get("missing_skills") or [],
        "matched_skills": a.get("matched_skills") or [],
        "contacts": v.get("contacts") or {},
        "cached": item.cached,
    }


def _featured_card(vacancy: dict) -> dict:
    return {
        "id": str(vacancy["_id"]),
        "title": vacancy.get("title") or "",
        "company": vacancy.get("company") or "",
        "url": vacancy.get("url") or "",
        "skills": vacancy.get("skills") or [],
        "summary": vacancy.get("description") or "",
        "source": vacancy.get("source") or "job board",
    }


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


# ---------- аккаунт ----------
def _me(acc: dict, user: dict) -> dict:
    p = _profile(user)
    expiry = acc.get("subscription_expires_at")
    if expiry and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    p["account"] = {
        "name": acc["name"],
        "login": acc.get("login") or "",
        "email": acc["email"],
        "language": acc.get("language") or "ru",
        "telegram_linked": bool(acc.get("telegram_id")),
        "plan": acc.get("plan") if expiry and expiry > datetime.now(timezone.utc) else "free",
        "plan_expires_at": expiry.isoformat() if expiry else None,
    }
    p["is_admin"] = _is_admin(acc)
    p["trial_interview_used"] = user.get("interview_trial_used", False)
    p["onboarded"] = p["resume"]["has"] and (
        bool(p["filters"]["keywords"])
        or bool(p["filters"].get("country") and p["filters"].get("city"))
    )
    return p


async def _me_for(acc: dict) -> dict:
    user, usage = await asyncio.gather(
        repo.get_or_create_user(acc["user_key"]),
        usage_limits.snapshot(acc),
    )
    profile = _me(acc, user)
    profile["usage"] = usage
    return profile


async def _consume_usage(
    acc: dict, feature: str, *, amount: int = 1, now: datetime | None = None
) -> dict:
    try:
        return await usage_limits.consume(acc, feature, amount=amount, now=now)
    except UsageLimitExceeded as e:
        raise HTTPException(429, str(e))


async def _refund_usage(acc: dict, feature: str, *, amount: int = 1) -> None:
    refunded = await usage_limits.refund(acc, feature, amount=amount)
    if not refunded:
        log.error("Could not refund %s quota for account_id=%s", feature, acc.get("_id"))


class RegisterIn(BaseModel):
    login: str = Field(max_length=64)
    email: str = Field(max_length=254)
    password: str = Field(max_length=200)
    name: str = Field(default="", max_length=80)
    language: Literal["ru", "uz", "kk", "ky", "tg", "tk"] = "ru"


class RegisterConfirmIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    code: str = Field(pattern=r"^[0-9]{6}$")


class LoginIn(BaseModel):
    login: str = Field(min_length=1, max_length=64)
    email: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=200)


class RecoveryRequestIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class RecoveryCompleteIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    code: str = Field(pattern=r"^[0-9]{8}$")
    login: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=accounts.MIN_RECOVERY_PASSWORD, max_length=200)
    confirmation: str = Field(min_length=accounts.MIN_RECOVERY_PASSWORD, max_length=200)


class TelegramWebAppLoginIn(BaseModel):
    init_data: str = Field(min_length=1, max_length=8192)


LOGIN_RULES = "Логин: 3–32 символа, латинские буквы, цифры и знаки _ . -, начинается с буквы или цифры."
SITE_SETTINGS_ID = "global"
DEFAULT_SITE_SETTINGS = {"registration_enabled": True, "announcement": ""}


async def _site_settings() -> dict:
    stored = await mongo.admin_settings.find_one({"_id": SITE_SETTINGS_ID}) or {}
    return {
        **DEFAULT_SITE_SETTINGS,
        **{
            key: stored[key]
            for key in DEFAULT_SITE_SETTINGS
            if key in stored
        },
    }


@router.get("/site-settings")
async def public_site_settings():
    return await _site_settings()


class AdminSiteSettingsIn(BaseModel):
    registration_enabled: bool
    announcement: str = Field(default="", max_length=280)


class LunaMessageIn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=2000)


class LunaChatIn(BaseModel):
    messages: list[LunaMessageIn] = Field(min_length=1, max_length=10)


class LunaSiteSettingsArgs(BaseModel):
    registration_enabled: bool
    announcement: str = Field(max_length=280)


class LunaBlockArgs(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    blocked: bool


class LunaResumeArgs(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class LunaPlanArgs(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    plan: Literal["free", "sprint", "full_search", "career_growth"]
    days: int = Field(ge=1, le=365)


LUNA_ACTION_MODELS = {
    "set_site_settings": LunaSiteSettingsArgs,
    "set_account_blocked": LunaBlockArgs,
    "remove_user_resume": LunaResumeArgs,
    "set_account_plan": LunaPlanArgs,
}


async def _save_admin_site_settings(
    actor: dict, registration_enabled: bool, announcement: str
) -> dict:
    announcement = announcement.strip()
    audit_id = await _begin_admin_action(
        actor,
        "site_settings",
        SITE_SETTINGS_ID,
        {
            "registration_enabled": registration_enabled,
            "announcement_characters": len(announcement),
        },
    )
    try:
        await mongo.admin_settings.update_one(
            {"_id": SITE_SETTINGS_ID},
            {"$set": {
                "registration_enabled": registration_enabled,
                "announcement": announcement,
                "updated_at": datetime.now(timezone.utc),
                "updated_by": str(actor["_id"]),
            }},
            upsert=True,
        )
    except PyMongoError:
        await _finish_admin_action(audit_id, "failed")
        log.exception("Admin site settings update failed actor=%s", actor["_id"])
        raise
    await _finish_admin_action(audit_id, "completed")
    return {
        "registration_enabled": registration_enabled,
        "announcement": announcement,
    }


@router.get("/admin/settings")
async def admin_site_settings(request: Request):
    await _admin_account(request)
    return await _site_settings()


@router.patch("/admin/settings")
async def update_admin_site_settings(
    body: AdminSiteSettingsIn, request: Request
):
    _ensure_same_origin(request)
    actor = await _admin_account(request)
    return await _save_admin_site_settings(
        actor, body.registration_enabled, body.announcement,
    )


def _luna_proposal_summary(action: str, arguments: dict) -> str:
    if action == "set_site_settings":
        registration = "разрешить" if arguments["registration_enabled"] else "приостановить"
        notice = arguments["announcement"].strip()
        notice_summary = f"обновить объявление ({len(notice)} символов)" if notice else "очистить объявление"
        return f"Настройки сайта: {registration} регистрацию; {notice_summary}."
    if action == "set_account_blocked":
        verb = "заблокировать" if arguments["blocked"] else "разблокировать"
        return f"Аккаунт {arguments['email']}: {verb}."
    if action == "remove_user_resume":
        return f"Удалить резюме и извлечённый профиль аккаунта {arguments['email']}."
    plan_titles = {
        "free": "Free",
        "sprint": "Sprint",
        "full_search": "Full Search",
        "career_growth": "Career Growth",
    }
    return (
        f"Назначить аккаунту {arguments['email']} тариф "
        f"{plan_titles[arguments['plan']]} на {arguments['days']} дн."
    )


async def _luna_target_by_email(email: str) -> dict:
    email = accounts.normalize_email(email)
    if not accounts.valid_email(email):
        raise HTTPException(422, "Проверьте адрес электронной почты аккаунта.")
    account = await mongo.web_accounts.find_one({"email": email})
    if not account:
        raise HTTPException(404, "Аккаунт с таким email не найден.")
    return await _admin_target(str(account["_id"]))


async def _execute_luna_action(
    actor: dict, action: str, raw_arguments: dict
) -> bool | None:
    model = LUNA_ACTION_MODELS.get(action)
    if model is None:
        raise HTTPException(409, "Предложение содержит неподдерживаемое действие.")
    try:
        arguments = model.model_validate(raw_arguments).model_dump()
    except ValidationError as exc:
        raise HTTPException(409, "Параметры предложения больше не допустимы.") from exc

    if action == "set_site_settings":
        await _save_admin_site_settings(
            actor,
            arguments["registration_enabled"],
            arguments["announcement"],
        )
    elif action == "set_account_blocked":
        target = await _luna_target_by_email(arguments["email"])
        return await _admin_apply_block(actor, target, arguments["blocked"])
    elif action == "remove_user_resume":
        target = await _luna_target_by_email(arguments["email"])
        await _admin_remove_user_resume(actor, target)
    elif action == "set_account_plan":
        target = await _luna_target_by_email(arguments["email"])
        await _admin_apply_subscription(
            actor, target, arguments["plan"], arguments["days"],
        )


@router.post("/admin/luna/chat")
async def admin_luna_chat(body: LunaChatIn, request: Request):
    _ensure_same_origin(request)
    actor = await _admin_account(request)
    _limit("admin-luna", str(actor["_id"]), 20, 300, "Слишком много запросов к Luna. Подождите несколько минут.")
    if body.messages[-1].role != "user":
        raise HTTPException(422, "Последнее сообщение должно быть вашим.")

    now = datetime.now(timezone.utc)
    (
        accounts_count,
        blocked_count,
        active_subscriptions,
        vacancy_count,
        audit_count,
    ) = await asyncio.gather(
        mongo.web_accounts.count_documents({}),
        mongo.web_accounts.count_documents({"admin_blocked": True}),
        mongo.web_accounts.count_documents({
            "subscription_expires_at": {"$gt": now},
            "plan": {"$in": ["sprint", "full_search", "career_growth"]},
        }),
        mongo.vacancies.count_documents({}),
        mongo.admin_audit_log.count_documents({}),
    )
    try:
        result = await admin_assistant.generate_response(
            [message.model_dump() for message in body.messages],
            {
                "site_settings": await _site_settings(),
                "overview": {
                    "accounts": accounts_count,
                    "blocked_accounts": blocked_count,
                    "active_subscriptions": active_subscriptions,
                    "vacancies": vacancy_count,
                    "audit_events": audit_count,
                },
            },
        )
    except admin_assistant.LunaError as exc:
        raise HTTPException(503, str(exc)) from exc

    tool_call = result["tool_call"]
    if not tool_call:
        return {"reply": result["reply"], "proposal": None}
    action = tool_call["name"]
    if not isinstance(action, str):
        raise HTTPException(502, "Luna предложила неподдерживаемое действие.")
    model = LUNA_ACTION_MODELS.get(action)
    if model is None:
        raise HTTPException(502, "Luna предложила неподдерживаемое действие.")
    try:
        parsed_arguments = model.model_validate(tool_call["arguments"])
    except ValidationError as exc:
        log.warning("Luna returned invalid action arguments action=%s", action)
        raise HTTPException(502, "Предложение Luna не прошло проверку параметров.") from exc
    arguments = parsed_arguments.model_dump()
    if "email" in arguments:
        arguments["email"] = accounts.normalize_email(arguments["email"])
        if not accounts.valid_email(arguments["email"]):
            raise HTTPException(502, "В предложении Luna указан некорректный email.")

    pending_count = await mongo.admin_pending_actions.count_documents({
        "actor_id": str(actor["_id"]),
        "status": "pending",
        "expires_at": {"$gt": now},
    })
    if pending_count >= 3:
        raise HTTPException(409, "Сначала подтвердите или отмените одно из ожидающих предложений Luna.")
    expires_at = now + timedelta(minutes=10)
    inserted = await mongo.admin_pending_actions.insert_one({
        "actor_id": str(actor["_id"]),
        "action": action,
        "arguments": arguments,
        "status": "pending",
        "created_at": now,
        "expires_at": expires_at,
    })
    await mongo.admin_audit_log.insert_one({
        "actor_email": actor.get("email", ""),
        "actor_id": str(actor["_id"]),
        "action": "luna_proposal",
        "target_id": str(inserted.inserted_id),
        "details": {"proposed_action": action},
        "status": "completed",
        "created_at": now,
        "completed_at": now,
    })
    return {
        "reply": result["reply"] or "Подготовила действие. Проверьте детали и подтвердите его ниже.",
        "proposal": {
            "id": str(inserted.inserted_id),
            "summary": _luna_proposal_summary(action, arguments),
            "expires_at": expires_at.isoformat(),
        },
    }


@router.post("/admin/luna/actions/{action_id}/confirm")
async def confirm_luna_action(action_id: str, request: Request):
    _ensure_same_origin(request)
    actor = await _admin_account(request)
    try:
        object_id = ObjectId(action_id)
    except (InvalidId, TypeError):
        raise HTTPException(404, "Предложение не найдено.") from None

    now = datetime.now(timezone.utc)
    claimed = await mongo.admin_pending_actions.update_one(
        {
            "_id": object_id,
            "actor_id": str(actor["_id"]),
            "status": "pending",
            "expires_at": {"$gt": now},
        },
        {"$set": {"status": "executing"}},
    )
    if claimed.matched_count != 1:
        raise HTTPException(409, "Предложение уже использовано или срок его действия истёк.")
    proposal = await mongo.admin_pending_actions.find_one({"_id": object_id})
    try:
        notification_sent = await _execute_luna_action(
            actor, proposal["action"], proposal["arguments"],
        )
    except HTTPException:
        await mongo.admin_pending_actions.update_one(
            {"_id": object_id}, {"$set": {"status": "failed"}},
        )
        raise
    except Exception:
        await mongo.admin_pending_actions.update_one(
            {"_id": object_id}, {"$set": {"status": "failed"}},
        )
        log.exception("Luna action execution failed actor=%s action=%s", actor["_id"], proposal["action"])
        raise
    await mongo.admin_pending_actions.update_one(
        {"_id": object_id},
        {"$set": {"status": "completed", "completed_at": datetime.now(timezone.utc)}},
    )
    return {
        "ok": True,
        "message": "Действие выполнено.",
        "notification_sent": notification_sent,
    }


@router.post("/admin/luna/actions/{action_id}/cancel")
async def cancel_luna_action(action_id: str, request: Request):
    _ensure_same_origin(request)
    actor = await _admin_account(request)
    try:
        object_id = ObjectId(action_id)
    except (InvalidId, TypeError):
        raise HTTPException(404, "Предложение не найдено.") from None
    result = await mongo.admin_pending_actions.update_one(
        {
            "_id": object_id,
            "actor_id": str(actor["_id"]),
            "status": "pending",
        },
        {"$set": {"status": "cancelled", "completed_at": datetime.now(timezone.utc)}},
    )
    if result.matched_count != 1:
        raise HTTPException(409, "Предложение уже использовано или отменено.")
    return {"ok": True}


@router.post("/auth/register/request")
async def request_registration_code(body: RegisterIn, request: Request):
    _check_auth_limit(_client_ip(request))
    site_settings = await _site_settings()
    if not site_settings["registration_enabled"]:
        raise HTTPException(403, "Регистрация временно отключена администратором.")
    login, email = accounts.normalize_login(body.login), accounts.normalize_email(body.email)
    if not accounts.valid_login(login):
        raise HTTPException(422, LOGIN_RULES)
    if not accounts.valid_email(email):
        raise HTTPException(422, "Проверьте адрес электронной почты.")
    if accounts.is_admin_email(email) or await accounts.get_account_by_email(email):
        raise HTTPException(409, "Этот email уже зарегистрирован. Войдите в аккаунт.")
    if await accounts.get_account_by_identifier(login):
        raise HTTPException(409, "Этот логин уже занят. Выберите другой.")
    if len(body.password) < accounts.MIN_PASSWORD:
        raise HTTPException(422, f"Пароль должен быть не короче {accounts.MIN_PASSWORD} символов.")
    if not settings.gmail_address.strip() or not settings.gmail_app_password.strip():
        raise HTTPException(503, "Регистрация сейчас недоступна: не настроена отправка почты.")

    now = datetime.now(timezone.utc)
    previous = await mongo.registration_verifications.find_one({"_id": email})
    created_at = previous.get("created_at") if previous else None
    if created_at and created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    in_window = bool(created_at and now - created_at < timedelta(hours=1))
    request_count = previous.get("request_count", 0) if previous and in_window else 0
    if request_count >= REGISTER_CODE_MAX_REQUESTS_PER_HOUR:
        raise HTTPException(429, "Слишком много запросов кода. Попробуйте через час.")

    code = f"{secrets.randbelow(1_000_000):06d}"
    request_id = secrets.token_hex(16)
    name = body.name.strip() or login  # имя попадает в подпись письма; по умолчанию это логин
    window_start = created_at if in_window else now
    pending = {
        "_id": email,
        "email": email,
        "login": login,
        "name": name,
        "language": body.language,
        "password_hash": await accounts.hash_password(body.password),
        "request_id": request_id,
        "code_hash": await accounts.hash_password(code),
        "expires_at": now + REGISTER_CODE_TTL,
        "cleanup_at": window_start + timedelta(hours=2),
        "attempts": 0,
        "created_at": window_start,
        "request_count": request_count + 1,
    }
    await mongo.registration_verifications.update_one(
        {"_id": email},
        {"$set": {k: v for k, v in pending.items() if k != "_id"}, "$unset": {"used_at": ""}},
        upsert=True,
    )
    try:
        await asyncio.to_thread(
            send_email,
            email,
            "Код подтверждения регистрации SmartAI",
            f"Ваш код подтверждения: {code}\n\n"
            "Введите его на странице регистрации SmartAI в течение 15 минут. "
            "Если вы не регистрировались, проигнорируйте это письмо.",
        )
    except EmailDeliveryError:
        log.exception("Registration verification email delivery failed.")
        raise HTTPException(503, "Не удалось отправить код на email. Проверьте адрес и попробуйте ещё раз.")

    return {"ok": True, "email": email, "message": "Код подтверждения отправлен на указанный email."}


@router.post("/auth/register/confirm")
async def confirm_registration(body: RegisterConfirmIn, request: Request, response: Response):
    _check_auth_limit(_client_ip(request))
    site_settings = await _site_settings()
    if not site_settings["registration_enabled"]:
        raise HTTPException(403, "Регистрация временно отключена администратором.")
    email = accounts.normalize_email(body.email)
    if not accounts.valid_email(email):
        raise HTTPException(422, "Проверьте адрес электронной почты.")

    now = datetime.now(timezone.utc)
    pending = await mongo.registration_verifications.find_one({
        "_id": email,
        "expires_at": {"$gt": now},
        "attempts": {"$lt": REGISTER_CODE_MAX_ATTEMPTS},
        "used_at": {"$exists": False},
    })
    invalid_code = HTTPException(422, "Неверный или просроченный код подтверждения.")
    code_valid = await accounts.verify_password(
        body.code,
        pending["code_hash"] if pending else None,
    )
    if not pending or not code_valid:
        if pending:
            await mongo.registration_verifications.update_one(
                {
                    "_id": email,
                    "request_id": pending["request_id"],
                    "attempts": {"$lt": REGISTER_CODE_MAX_ATTEMPTS},
                },
                {"$inc": {"attempts": 1}},
            )
        raise invalid_code

    claimed = await mongo.registration_verifications.update_one(
        {
            "_id": email,
            "request_id": pending["request_id"],
            "expires_at": {"$gt": now},
            "attempts": {"$lt": REGISTER_CODE_MAX_ATTEMPTS},
            "used_at": {"$exists": False},
        },
        {"$set": {"used_at": now}},
    )
    if claimed.modified_count != 1:
        raise invalid_code

    try:
        acc = await accounts.create_account(
            pending["name"],
            email,
            login=pending["login"],
            password_hash=pending["password_hash"],
            language=pending.get("language") or "ru",
        )
    except accounts.AccountConflict as e:
        if e.field == "login":
            raise HTTPException(409, "Этот логин уже занят. Выберите другой.")
        raise HTTPException(409, "Этот email уже зарегистрирован. Войдите в аккаунт.")
    _set_cookie(response, await accounts.create_session(acc["_id"]))
    return await _me_for(acc)


@router.post("/auth/login")
async def login(body: LoginIn, request: Request, response: Response):
    _check_auth_limit(_client_ip(request))
    try:
        acc = await accounts.authenticate(body.login, body.email, body.password)
    except accounts.AuthError as e:
        raise HTTPException(e.status, e.message)
    _set_cookie(response, await accounts.create_session(acc["_id"]))
    return await _me_for(acc)


@router.post("/auth/recovery/request")
async def request_account_recovery(body: RecoveryRequestIn, request: Request):
    ip = _client_ip(request)
    _check_recovery_limit(ip)
    email = accounts.normalize_email(body.email)
    if not accounts.valid_email(email):
        raise HTTPException(422, "Проверьте адрес электронной почты.")
    if not settings.gmail_address.strip() or not settings.gmail_app_password.strip():
        raise HTTPException(503, "Восстановление сейчас недоступно: не настроена отправка почты.")

    account = await mongo.web_accounts.find_one({"email": email})
    if account and not _is_admin(account):
        now = datetime.now(timezone.utc)
        previous = await mongo.account_recoveries.find_one({"_id": account["_id"]})
        created_at = previous.get("created_at") if previous else None
        if created_at and created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        in_window = bool(created_at and now - created_at < timedelta(hours=1))
        request_count = previous.get("request_count", 0) if previous and in_window else 0

        if request_count < RECOVERY_MAX_REQUESTS_PER_HOUR:
            code = f"{secrets.randbelow(100_000_000):08d}"
            request_id = secrets.token_hex(16)
            recovery = {
                "_id": account["_id"],
                "request_id": request_id,
                "code_hash": await accounts.hash_password(code),
                "expires_at": now + RECOVERY_CODE_TTL,
                "cleanup_at": now + timedelta(hours=2),
                "attempts": 0,
                "created_at": created_at if in_window else now,
                "request_count": request_count + 1,
            }
            if previous:
                recovery_fields = {key: value for key, value in recovery.items() if key != "_id"}
                stored = await mongo.account_recoveries.update_one(
                    {"_id": account["_id"], "request_id": previous.get("request_id")},
                    {"$set": recovery_fields},
                )
                can_send = stored.modified_count == 1
            else:
                try:
                    await mongo.account_recoveries.insert_one(recovery)
                    can_send = True
                except DuplicateKeyError:
                    can_send = False

            if can_send:
                try:
                    await asyncio.to_thread(
                        send_email,
                        email,
                        "Код восстановления аккаунта SmartAI",
                        f"Ваш код восстановления: {code}\n\n"
                        "Введите его на странице входа в SmartAI в течение 15 минут. "
                        "Если вы не запрашивали восстановление, проигнорируйте это письмо.",
                    )
                except EmailDeliveryError:
                    log.exception("Account recovery email delivery failed.")
    return {"ok": True, "message": RECOVERY_GENERIC_MESSAGE}


@router.post("/auth/recovery/complete")
async def complete_account_recovery(
    body: RecoveryCompleteIn, request: Request, response: Response
):
    _check_recovery_limit(_client_ip(request))
    email = accounts.normalize_email(body.email)
    login = accounts.normalize_login(body.login)
    if not accounts.valid_email(email):
        raise HTTPException(422, "Проверьте адрес электронной почты.")
    if not accounts.valid_login(login):
        raise HTTPException(422, LOGIN_RULES)
    if body.password != body.confirmation:
        raise HTTPException(422, "Пароли не совпадают.")

    account = await mongo.web_accounts.find_one({"email": email})
    now = datetime.now(timezone.utc)
    recovery = (
        await mongo.account_recoveries.find_one({
            "_id": account["_id"],
            "expires_at": {"$gt": now},
            "attempts": {"$lt": RECOVERY_MAX_ATTEMPTS},
            "used_at": {"$exists": False},
        })
        if account and not _is_admin(account)
        else None
    )
    invalid_code = HTTPException(422, "Неверный или просроченный код восстановления.")
    code_valid = await accounts.verify_password(
        body.code,
        recovery["code_hash"] if recovery else None,
    )
    if not recovery or not code_valid:
        if recovery:
            await mongo.account_recoveries.update_one(
                {
                    "_id": account["_id"],
                    "request_id": recovery["request_id"],
                    "attempts": {"$lt": RECOVERY_MAX_ATTEMPTS},
                },
                {"$inc": {"attempts": 1}},
            )
        raise invalid_code

    if account.get("admin_blocked"):
        raise HTTPException(403, accounts.ACCOUNT_BLOCKED_MESSAGE)

    existing = await mongo.web_accounts.find_one({"login": login})
    if existing and existing["_id"] != account["_id"]:
        raise HTTPException(409, "Этот логин уже занят. Выберите другой.")

    password_hash = await accounts.hash_password(body.password)
    claimed = await mongo.account_recoveries.update_one(
        {
            "_id": account["_id"],
            "request_id": recovery["request_id"],
            "expires_at": {"$gt": now},
            "attempts": {"$lt": RECOVERY_MAX_ATTEMPTS},
            "used_at": {"$exists": False},
        },
        {"$set": {"used_at": now}},
    )
    if claimed.modified_count != 1:
        raise invalid_code

    try:
        updated = await mongo.web_accounts.update_one(
            {"_id": account["_id"]},
            {"$set": {
                "login": login,
                "password_hash": password_hash,
                "password_changed_at": now,
                "updated_at": now,
            }, "$unset": {"telegram_id": ""}},
        )
        if updated.matched_count != 1:
            raise HTTPException(404, "Аккаунт не найден.")
    except DuplicateKeyError as exc:
        await mongo.account_recoveries.update_one(
            {"_id": account["_id"], "request_id": recovery["request_id"]},
            {"$unset": {"used_at": ""}},
        )
        raise HTTPException(409, "Этот логин уже занят. Выберите другой.") from exc
    except PyMongoError:
        log.exception("Account recovery credential update failed account_id=%s", account["_id"])
        raise HTTPException(503, "Не удалось обновить данные аккаунта. Запросите новый код позже.")

    try:
        await mongo.web_sessions.delete_many({"account_id": account["_id"]})
    except PyMongoError:
        log.exception("Account recovery session revocation failed account_id=%s", account["_id"])
        raise HTTPException(503, "Данные обновлены, но не удалось завершить выход из старых сессий.")
    refreshed = await mongo.web_accounts.find_one({"_id": account["_id"]})
    if not refreshed:
        raise HTTPException(404, "Аккаунт не найден.")
    _set_cookie(response, await accounts.create_session(account["_id"]))
    return await _me_for(refreshed)


@router.post("/auth/telegram-webapp")
async def login_telegram_webapp(body: TelegramWebAppLoginIn, request: Request, response: Response):
    _check_auth_limit(_client_ip(request))
    try:
        telegram_user = validate_init_data(body.init_data, settings.telegram_bot_token)
    except TelegramWebAppAuthError as e:
        raise HTTPException(401, "Не удалось подтвердить запуск Telegram Mini App. Откройте его заново из бота.") from e

    account = await accounts.get_account_by_telegram(telegram_user["id"])
    if not account:
        raise HTTPException(
            409,
            "Этот Telegram ещё не привязан к аккаунту. Войдите в бота через /login и откройте Mini App снова.",
        )
    if account.get("admin_blocked"):
        raise HTTPException(403, accounts.ACCOUNT_BLOCKED_MESSAGE)
    _set_cookie(response, await accounts.create_session(account["_id"]))
    return await _me_for(account)


@router.post("/auth/logout")
async def logout(request: Request, response: Response):
    await accounts.delete_session(request.cookies.get(COOKIE))
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


class PurchaseConfirmIn(BaseModel):
    pin: str | None = Field(default=None, max_length=20)
    password: str | None = Field(default=None, max_length=128)


class PurchaseRequestIn(BaseModel):
    plan: Literal["sprint", "full_search", "career_growth"] = "sprint"


@router.post("/purchase/request")
async def purchase_request(request: Request, body: PurchaseRequestIn = PurchaseRequestIn()):
    acc = await _account(request)
    try:
        ensure_email_configured(password_demo=bool(settings.purchase_demo_password))
    except PurchaseError as e:
        raise HTTPException(503, str(e))
    _limit("purchase-request", str(acc["_id"]), 3, 3600, "PIN можно запрашивать не чаще трёх раз в час.")
    try:
        if settings.purchase_demo_password:
            await request_pin(acc, body.plan, password_demo=True)
        else:
            await request_pin(acc, body.plan)
    except PurchaseError as e:
        raise HTTPException(503, str(e))
    if settings.purchase_demo_password:
        return {
            "ok": True,
            "demo_mode": True,
            "password_mode": True,
            "message": "Демо-активация: введите пароль. Реальная оплата не проводится.",
        }
    if settings.purchase_demo_mode:
        return {
            "ok": True,
            "demo_mode": True,
            "password_mode": False,
            "message": "Демо-режим: письмо не отправляется. Введите любые 6 цифр для подтверждения тарифа.",
        }
    return {
        "ok": True,
        "demo_mode": False,
        "password_mode": False,
        "message": f"PIN отправлен на {acc['email']}. Это тестовая активация без списания.",
    }


@router.post("/purchase/confirm")
async def purchase_confirm(body: PurchaseConfirmIn, request: Request):
    acc = await _account(request)
    try:
        ensure_purchase_flow_enabled(password_demo=bool(settings.purchase_demo_password))
    except PurchaseError as e:
        raise HTTPException(503, str(e))
    _limit("purchase-confirm", str(acc["_id"]), 10, 600, "Слишком много попыток. Запросите новый PIN позже.")
    try:
        credential = body.password if body.password is not None else (body.pin or "").strip()
        if settings.purchase_demo_password:
            await confirm_pin(acc["_id"], credential, password_demo=True)
        else:
            await confirm_pin(acc["_id"], credential)
    except PurchaseError as e:
        raise HTTPException(422, str(e))
    refreshed = await accounts.get_account_by_id(acc["_id"])
    if not refreshed:
        raise HTTPException(404, "Аккаунт не найден.")
    return await _me_for(refreshed)


@router.get("/me")
async def me(request: Request):
    return await _me_for(await _account(request))


class AdminSubscriptionIn(BaseModel):
    plan: Literal["free", "sprint", "full_search", "career_growth"]
    days: int = Field(default=30, ge=1, le=365)


class AdminBlockIn(BaseModel):
    blocked: bool


class AdminProfileIn(BaseModel):
    name: str = Field(default="", max_length=80)
    login: str = Field(min_length=1, max_length=64)
    email: str = Field(default="", max_length=254)
    language: Literal["ru", "uz", "kk", "ky", "tg", "tk"] | None = None


class AdminPasswordResetIn(BaseModel):
    password: str = Field(min_length=accounts.MIN_RECOVERY_PASSWORD, max_length=200)
    confirmation: str = Field(min_length=accounts.MIN_RECOVERY_PASSWORD, max_length=200)


class AdminQuotaResetIn(BaseModel):
    feature: Literal["all", "chat", "search", "voice", "analysis"] = "all"


class AdminDeleteIn(BaseModel):
    confirm_email: str = Field(min_length=1, max_length=254)


def _admin_user_query(
    q: str,
    status: str,
    plan: str,
) -> dict:
    conditions = [{"is_admin": {"$ne": True}}]
    configured_admin_ids = [
        ObjectId(account_id.strip())
        for account_id in settings.admin_account_ids.split(",")
        if account_id.strip()
    ]
    if configured_admin_ids:
        conditions.append({"_id": {"$nin": configured_admin_ids}})
    if q.strip():
        pattern = re.escape(q.strip())
        conditions.append({"$or": [
            {"email": {"$regex": pattern, "$options": "i"}},
            {"login": {"$regex": pattern, "$options": "i"}},
            {"name": {"$regex": pattern, "$options": "i"}},
        ]})
    now = datetime.now(timezone.utc)
    if status == "blocked":
        conditions.append({"admin_blocked": True})
    elif status == "subscribed":
        conditions.append({
            "subscription_expires_at": {"$gt": now},
            "plan": {"$in": ["sprint", "full_search", "career_growth"]},
        })
    elif status == "free":
        conditions.append({"$or": [
            {"plan": "free"},
            {"subscription_expires_at": {"$exists": False}},
            {"subscription_expires_at": {"$lte": now}},
        ]})
    if plan != "all":
        conditions.append({"plan": plan})
        if plan != "free":
            conditions.append({"subscription_expires_at": {"$gt": now}})
    return {"$and": conditions} if len(conditions) > 1 else conditions[0] if conditions else {}


@router.get("/admin/overview")
async def admin_overview(request: Request):
    await _admin_account(request)
    now = datetime.now(timezone.utc)
    (
        account_count,
        new_accounts,
        blocked_accounts,
        active_subscriptions,
        vacancies,
        chat_messages,
        audit_events,
        resumes,
        telegram_accounts,
    ) = await asyncio.gather(
        mongo.web_accounts.count_documents({}),
        mongo.web_accounts.count_documents({"created_at": {"$gte": now - timedelta(days=7)}}),
        mongo.web_accounts.count_documents({"admin_blocked": True}),
        mongo.web_accounts.count_documents({
            "subscription_expires_at": {"$gt": now},
            "plan": {"$in": ["sprint", "full_search", "career_growth"]},
        }),
        mongo.vacancies.count_documents({}),
        mongo.chat_messages.count_documents({}),
        mongo.admin_audit_log.count_documents({}),
        mongo.users.count_documents({"resume_text": {"$exists": True, "$ne": ""}}),
        mongo.web_accounts.count_documents({"telegram_id": {"$type": "number"}}),
    )
    return {
        "accounts": account_count,
        "new_accounts_7d": new_accounts,
        "blocked_accounts": blocked_accounts,
        "active_subscriptions": active_subscriptions,
        "vacancies": vacancies,
        "chat_messages": chat_messages,
        "audit_events": audit_events,
        "resumes": resumes,
        "telegram_accounts": telegram_accounts,
    }


@router.get("/admin/health")
async def admin_health(request: Request):
    await _admin_account(request)
    return {
        "checked_at": _admin_date(datetime.now(timezone.utc)),
        "database": await mongo.ping(),
        "providers": {
            "openai": bool(settings.openai_api_key),
            "openrouter": bool(settings.openrouter_api_key),
            "adzuna": bool(settings.adzuna_app_id and settings.adzuna_app_key),
            "jooble": bool(settings.jooble_api_key),
            "jsearch": bool(settings.rapidapi_key),
            "serpapi": bool(settings.serpapi_api_key),
            "telegram": bool(settings.telegram_bot_token),
        },
    }


@router.get("/admin/users")
async def admin_users(
    request: Request,
    q: str = Query(default="", max_length=120),
    status: Literal["all", "blocked", "subscribed", "free"] = "all",
    plan: Literal["all", "free", "sprint", "full_search", "career_growth"] = "all",
    sort: Literal["created_at", "name", "login", "email"] = "created_at",
    order: Literal["asc", "desc"] = "desc",
    page: int = Query(default=1, ge=1, le=100_000),
    limit: int = Query(default=25, ge=1, le=100),
):
    await _admin_account(request)
    query = _admin_user_query(q, status, plan)
    cursor = mongo.web_accounts.find(query, {"password_hash": 0})
    rows = await cursor.sort(sort, -1 if order == "desc" else 1).skip((page - 1) * limit).limit(limit).to_list(length=limit)
    keys = [account["user_key"] for account in rows]
    users, quota_rows, total = await asyncio.gather(
        mongo.users.find({"telegram_id": {"$in": keys}}).to_list(length=len(keys)),
        mongo.usage_limits.find({"user_key": {"$in": keys}}).to_list(length=None),
        mongo.web_accounts.count_documents(query),
    )
    user_by_key = {user["telegram_id"]: user for user in users}
    quotas_by_key: dict[int, list[dict]] = defaultdict(list)
    for quota in quota_rows:
        quotas_by_key[quota["user_key"]].append(quota)
    return {
        "items": [
            _admin_user_summary(
                account,
                user_by_key.get(account["user_key"]),
                quotas_by_key.get(account["user_key"], []),
            )
            for account in rows
        ],
        "total": total,
        "page": page,
        "limit": limit,
    }


@router.get("/admin/users/{account_id}")
async def admin_user_details(account_id: str, request: Request):
    await _admin_account(request)
    try:
        object_id = ObjectId(account_id)
    except (InvalidId, TypeError):
        raise HTTPException(404, "Аккаунт не найден.") from None
    account = await mongo.web_accounts.find_one({"_id": object_id}, {"password_hash": 0})
    if not account:
        raise HTTPException(404, "Аккаунт не найден.")
    user, interviews, interview_count, usage = await asyncio.gather(
        mongo.users.find_one({"telegram_id": account["user_key"]}),
        mongo.interview_history.find(
            {"user_key": account["user_key"]}
        ).sort("completed_at", -1).limit(10).to_list(length=10),
        mongo.interview_history.count_documents({"user_key": account["user_key"]}),
        usage_limits.snapshot(account),
    )
    user = user or {}
    user_id = user.get("_id")
    now = datetime.now(timezone.utc)
    if user_id:
        (
            chat_sessions,
            analyses_count,
            chat_messages_count,
            chat_sessions_count,
            active_sessions_count,
        ) = await asyncio.gather(
            mongo.chat_sessions.find({"user_id": user_id})
            .sort("updated_at", -1).limit(10).to_list(length=10),
            mongo.analysis_logs.count_documents({"user_id": user_id}),
            mongo.chat_messages.count_documents({"user_id": user_id}),
            mongo.chat_sessions.count_documents({"user_id": user_id}),
            mongo.web_sessions.count_documents({
                "account_id": account["_id"], "expires_at": {"$gt": now},
            }),
        )
    else:
        chat_sessions = []
        analyses_count = chat_messages_count = chat_sessions_count = 0
        active_sessions_count = await mongo.web_sessions.count_documents({
            "account_id": account["_id"], "expires_at": {"$gt": now},
        })
    account_summary = _admin_user_summary(account, user, [])
    account_summary["usage"] = usage
    return {
        "account": account_summary,
        "resume_text": user.get("resume_text") or "",
        "resume_name": user.get("resume_name") or "",
        "resume_profile": user.get("resume_profile") or {},
        "filters": user.get("filters") or {},
        "interview_trial_used": bool(user.get("interview_trial_used")),
        "recent_chats": [
            {
                "id": str(session["_id"]),
                "title": session.get("title") or "Чат",
                "modes": session.get("modes") or [],
                "created_at": _admin_date(session.get("created_at")),
                "updated_at": _admin_date(session.get("updated_at")),
            }
            for session in chat_sessions
        ],
        "recent_interviews": [
            {
                "target": interview.get("target") or "",
                "mode": interview.get("mode") or "",
                "free_trial": bool(interview.get("free_trial")),
                "started_at": _admin_date(interview.get("started_at")),
                "completed_at": _admin_date(interview.get("completed_at")),
                "turns": len(interview.get("turns") or []),
                "average_score": (interview.get("summary") or {}).get("average_score"),
            }
            for interview in interviews
        ],
        "counts": {
            "analyses": analyses_count,
            "chat_messages": chat_messages_count,
            "chat_sessions": chat_sessions_count,
            "interviews": interview_count,
            "active_sessions": active_sessions_count,
        },
    }


@router.get("/admin/users/{account_id}/activity")
async def admin_user_activity(
    account_id: str,
    request: Request,
    kind: Literal["chats", "interviews"],
    offset: int = Query(default=0, ge=0, le=1_000_000),
    limit: int = Query(default=10, ge=1, le=25),
):
    await _admin_account(request)
    try:
        object_id = ObjectId(account_id)
    except (InvalidId, TypeError):
        raise HTTPException(404, "Аккаунт не найден.") from None
    account = await mongo.web_accounts.find_one({"_id": object_id}, {"password_hash": 0})
    if not account:
        raise HTTPException(404, "Аккаунт не найден.")

    if kind == "interviews":
        rows, total = await asyncio.gather(
            mongo.interview_history.find({"user_key": account["user_key"]})
            .sort("completed_at", -1).skip(offset).limit(limit).to_list(length=limit),
            mongo.interview_history.count_documents({"user_key": account["user_key"]}),
        )
        items = [
            {
                "target": interview.get("target") or "",
                "mode": interview.get("mode") or "",
                "free_trial": bool(interview.get("free_trial")),
                "started_at": _admin_date(interview.get("started_at")),
                "completed_at": _admin_date(interview.get("completed_at")),
                "turns": len(interview.get("turns") or []),
                "average_score": (interview.get("summary") or {}).get("average_score"),
            }
            for interview in rows
        ]
    else:
        user = await mongo.users.find_one({"telegram_id": account["user_key"]}, {"_id": 1})
        user_id = user.get("_id") if user else None
        if not user_id:
            return {"items": [], "total": 0, "offset": offset, "limit": limit}
        rows, total = await asyncio.gather(
            mongo.chat_sessions.find({"user_id": user_id})
            .sort("updated_at", -1).skip(offset).limit(limit).to_list(length=limit),
            mongo.chat_sessions.count_documents({"user_id": user_id}),
        )
        items = [
            {
                "id": str(session["_id"]),
                "title": session.get("title") or "Чат",
                "modes": session.get("modes") or [],
                "created_at": _admin_date(session.get("created_at")),
                "updated_at": _admin_date(session.get("updated_at")),
            }
            for session in rows
        ]
    return {"items": items, "total": total, "offset": offset, "limit": limit}


@router.patch("/admin/users/{account_id}/profile")
async def admin_update_profile(
    account_id: str, body: AdminProfileIn, request: Request
):
    _ensure_same_origin(request)
    actor = await _admin_account(request)
    target = await _admin_target(account_id)
    login = accounts.normalize_login(body.login)
    if not accounts.valid_login(login):
        raise HTTPException(422, LOGIN_RULES)
    email = accounts.normalize_email(body.email) if body.email.strip() else target["email"]
    if not accounts.valid_email(email):
        raise HTTPException(422, "Проверьте адрес электронной почты.")
    if email != target.get("email") and accounts.is_admin_email(email):
        raise HTTPException(409, "Этот email зарезервирован для администратора.")
    existing = await mongo.web_accounts.find_one({"login": login})
    if existing and existing["_id"] != target["_id"]:
        raise HTTPException(409, "Этот логин уже занят. Выберите другой.")
    existing_email = await mongo.web_accounts.find_one({"email": email})
    if existing_email and existing_email["_id"] != target["_id"]:
        raise HTTPException(409, "Этот email уже используется другим аккаунтом.")

    name = body.name.strip() or login
    language = body.language or target.get("language") or "ru"
    audit_id = await _begin_admin_action(
        actor, "profile_update", account_id,
        {"name": name, "login": login, "email": email, "language": language},
    )
    try:
        await mongo.web_accounts.update_one(
            {"_id": target["_id"]},
            {"$set": {
                "name": name,
                "login": login,
                "email": email,
                "language": language,
                "updated_at": datetime.now(timezone.utc),
            }},
        )
    except DuplicateKeyError as exc:
        await _finish_admin_action(audit_id, "failed")
        raise HTTPException(409, "Этот логин уже занят. Выберите другой.") from exc
    await _finish_admin_action(audit_id, "completed")
    return {"ok": True, "name": name, "login": login, "email": email, "language": language}


@router.patch("/admin/users/{account_id}/password")
async def admin_reset_password(
    account_id: str, body: AdminPasswordResetIn, request: Request
):
    _ensure_same_origin(request)
    actor = await _admin_account(request)
    target = await _admin_target(account_id)
    if body.password != body.confirmation:
        raise HTTPException(422, "Пароли не совпадают.")

    audit_id = await _begin_admin_action(
        actor, "password_reset", account_id, {"sessions_revoked": True},
    )
    now = datetime.now(timezone.utc)
    try:
        password_hash = await accounts.hash_password(body.password)
        await mongo.web_accounts.update_one(
            {"_id": target["_id"]},
            {"$set": {
                "password_hash": password_hash,
                "password_changed_at": now,
                "updated_at": now,
            }, "$unset": {"telegram_id": ""}},
        )
        await mongo.web_sessions.delete_many({"account_id": target["_id"]})
    except Exception:
        await _finish_admin_action(audit_id, "failed")
        log.exception("Admin password reset failed actor=%s target=%s", actor["_id"], target["_id"])
        raise
    await _finish_admin_action(audit_id, "completed")
    return {"ok": True, "sessions_revoked": True}


@router.post("/admin/users/{account_id}/sessions/revoke")
async def admin_revoke_user_sessions(account_id: str, request: Request):
    _ensure_same_origin(request)
    actor = await _admin_account(request)
    target = await _admin_target(account_id)
    audit_id = await _begin_admin_action(
        actor, "sessions_revoke", account_id,
    )
    try:
        result = await mongo.web_sessions.delete_many({"account_id": target["_id"]})
    except Exception:
        await _finish_admin_action(audit_id, "failed")
        log.exception("Admin session revocation failed actor=%s target=%s", actor["_id"], target["_id"])
        raise
    await _finish_admin_action(audit_id, "completed")
    return {"ok": True, "revoked": result.deleted_count}


@router.post("/admin/users/{account_id}/telegram/unlink")
async def admin_unlink_telegram(account_id: str, request: Request):
    _ensure_same_origin(request)
    actor = await _admin_account(request)
    target = await _admin_target(account_id)
    if not target.get("telegram_id"):
        raise HTTPException(409, "К аккаунту не привязан Telegram.")
    audit_id = await _begin_admin_action(actor, "telegram_unlink", account_id)
    try:
        await mongo.web_accounts.update_one(
            {"_id": target["_id"]},
            {"$unset": {"telegram_id": ""}, "$set": {"updated_at": datetime.now(timezone.utc)}},
        )
    except Exception:
        await _finish_admin_action(audit_id, "failed")
        log.exception("Admin Telegram unlink failed actor=%s target=%s", actor["_id"], target["_id"])
        raise
    await _finish_admin_action(audit_id, "completed")
    return {"ok": True}


@router.delete("/admin/users/{account_id}/resume")
async def admin_remove_user_resume(account_id: str, request: Request):
    _ensure_same_origin(request)
    actor = await _admin_account(request)
    target = await _admin_target(account_id)
    await _admin_remove_user_resume(actor, target)
    return {"ok": True}


async def _admin_remove_user_resume(actor: dict, target: dict) -> None:
    user = await mongo.users.find_one({"telegram_id": target["user_key"]})
    if not user or not (user.get("resume_text") or "").strip():
        raise HTTPException(409, "У пользователя нет резюме для удаления.")

    account_id = str(target["_id"])
    audit_id = await _begin_admin_action(
        actor,
        "resume_remove",
        account_id,
        {"resume_characters": len(user.get("resume_text") or "")},
    )
    try:
        result = await mongo.users.update_one(
            {"_id": user["_id"]},
            {
                "$set": {"resume_text": ""},
                "$unset": {
                    "resume_name": "",
                    "resume_profile": "",
                    "resume_profile_hash": "",
                },
            },
        )
        if result.matched_count != 1:
            await _finish_admin_action(audit_id, "failed")
            raise HTTPException(409, "Резюме пользователя уже изменилось.")
    except PyMongoError:
        await _finish_admin_action(audit_id, "failed")
        log.exception("Admin resume removal failed actor=%s target=%s", actor["_id"], account_id)
        raise
    await _finish_admin_action(audit_id, "completed")


@router.get("/admin/audit")
async def admin_audit(
    request: Request,
    q: str = Query(default="", max_length=120),
    action: Literal[
        "all", "block", "unblock", "subscription", "profile_update",
        "reset_usage", "delete_account", "password_reset",
        "sessions_revoke", "telegram_unlink", "site_settings", "resume_remove", "luna_proposal",
    ] = "all",
    status: Literal["all", "started", "completed", "failed"] = "all",
    page: int = Query(default=1, ge=1, le=100_000),
    limit: int = Query(default=50, ge=1, le=200),
):
    await _admin_account(request)
    conditions = []
    if action != "all":
        conditions.append({"action": action})
    if status != "all":
        conditions.append({"status": status})
    if q.strip():
        pattern = re.escape(q.strip())
        conditions.append({"$or": [
            {"actor_email": {"$regex": pattern, "$options": "i"}},
            {"target_id": {"$regex": pattern, "$options": "i"}},
        ]})
    query = {"$and": conditions} if len(conditions) > 1 else conditions[0] if conditions else {}
    events = await mongo.admin_audit_log.find(query).sort("created_at", -1).skip(
        (page - 1) * limit
    ).limit(limit).to_list(length=limit)
    return {
        "items": [
            {
                "id": str(event["_id"]),
                "actor_email": event.get("actor_email", ""),
                "action": event.get("action", ""),
                "target_id": event.get("target_id", ""),
                "details": event.get("details") or {},
                "status": event.get("status", ""),
                "created_at": _admin_date(event.get("created_at")),
                "completed_at": _admin_date(event.get("completed_at")),
            }
            for event in events
        ],
        "total": await mongo.admin_audit_log.count_documents(query),
        "page": page,
        "limit": limit,
    }


@router.get("/admin/safety-alerts")
async def admin_safety_alerts(
    request: Request,
    limit: int = Query(default=50, ge=1, le=100),
):
    await _admin_account(request)
    alerts = await mongo.admin_safety_alerts.find().sort("created_at", -1).limit(
        limit
    ).to_list(length=limit)
    return {
        "items": [
            {
                "id": str(alert["_id"]),
                "account_id": alert["account_id"],
                "source": alert["source"],
                "categories": alert.get("categories") or [],
                "created_at": _admin_date(alert.get("created_at")),
                "reviewed": "read_at" in alert,
            }
            for alert in alerts
        ],
        "unread": await mongo.admin_safety_alerts.count_documents({"read_at": {"$exists": False}}),
    }


@router.post("/admin/safety-alerts/{alert_id}/acknowledge")
async def acknowledge_safety_alert(alert_id: str, request: Request):
    _ensure_same_origin(request)
    actor = await _admin_account(request)
    try:
        object_id = ObjectId(alert_id)
    except (InvalidId, TypeError):
        raise HTTPException(404, "Сигнал безопасности не найден.") from None
    result = await mongo.admin_safety_alerts.update_one(
        {"_id": object_id, "read_at": {"$exists": False}},
        {"$set": {
            "read_at": datetime.now(timezone.utc),
            "read_by": str(actor["_id"]),
        }},
    )
    if result.matched_count == 0 and not await mongo.admin_safety_alerts.find_one({"_id": object_id}):
        raise HTTPException(404, "Сигнал безопасности не найден.")
    return {"ok": True}


@router.patch("/admin/users/{account_id}/block")
async def admin_set_blocked(account_id: str, body: AdminBlockIn, request: Request):
    _ensure_same_origin(request)
    actor = await _admin_account(request)
    target = await _admin_target(account_id)
    notification_sent = await _admin_apply_block(actor, target, body.blocked)
    return {"ok": True, "blocked": body.blocked, "notification_sent": notification_sent}


async def _admin_apply_block(actor: dict, target: dict, blocked: bool) -> bool | None:
    account_id = str(target["_id"])
    was_blocked = bool(target.get("admin_blocked"))
    audit_id = await _begin_admin_action(
        actor, "block" if blocked else "unblock", account_id,
    )
    update = {"$set": {"admin_blocked": blocked, "updated_at": datetime.now(timezone.utc)}}
    if blocked:
        update["$set"].update({
            "admin_blocked_at": datetime.now(timezone.utc),
            "admin_blocked_by": str(actor["_id"]),
        })
    else:
        update["$unset"] = {"admin_blocked_at": "", "admin_blocked_by": ""}
    try:
        await mongo.web_accounts.update_one({"_id": target["_id"]}, update)
        if blocked:
            await mongo.web_sessions.delete_many({"account_id": target["_id"]})
    except PyMongoError:
        await _finish_admin_action(audit_id, "failed")
        log.exception("Admin account block update failed actor=%s target=%s", actor["_id"], account_id)
        raise
    await _finish_admin_action(audit_id, "completed")
    if not blocked or was_blocked:
        return None

    try:
        await asyncio.to_thread(
            send_email,
            target["email"],
            "Ваш аккаунт SmartAI заблокирован",
            f"{accounts.ACCOUNT_BLOCKED_MESSAGE}\n\n"
            "Доступ будет восстановлен, если администратор удалит аккаунт из чёрного списка.",
        )
    except EmailDeliveryError:
        log.exception("Could not send ban notification account_id=%s", account_id)
        return False
    return True


@router.patch("/admin/users/{account_id}/subscription")
async def admin_set_subscription(
    account_id: str, body: AdminSubscriptionIn, request: Request
):
    _ensure_same_origin(request)
    actor = await _admin_account(request)
    target = await _admin_target(account_id)
    await _admin_apply_subscription(actor, target, body.plan, body.days)
    return {"ok": True, "plan": body.plan}


async def _admin_apply_subscription(
    actor: dict, target: dict, plan: str, days: int
) -> None:
    account_id = str(target["_id"])
    now = datetime.now(timezone.utc)
    audit_id = await _begin_admin_action(
        actor, "subscription", account_id, {"plan": plan, "days": days},
    )
    try:
        if plan == "free":
            await mongo.web_accounts.update_one(
                {"_id": target["_id"]},
                {"$set": {"plan": "free", "updated_at": now},
                 "$unset": {"subscription_started_at": "", "subscription_expires_at": ""}},
            )
        else:
            await mongo.web_accounts.update_one(
                {"_id": target["_id"]},
                {"$set": {
                    "plan": plan,
                    "subscription_started_at": now,
                    "subscription_expires_at": now + timedelta(days=days),
                    "updated_at": now,
                }},
            )
    except PyMongoError:
        await _finish_admin_action(audit_id, "failed")
        log.exception("Admin subscription update failed actor=%s target=%s", actor["_id"], account_id)
        raise
    await _finish_admin_action(audit_id, "completed")


@router.post("/admin/users/{account_id}/reset-usage")
async def admin_reset_usage(
    account_id: str, body: AdminQuotaResetIn, request: Request
):
    _ensure_same_origin(request)
    actor = await _admin_account(request)
    target = await _admin_target(account_id)
    query = {"user_key": target["user_key"]}
    if body.feature != "all":
        query["feature"] = body.feature
    audit_id = await _begin_admin_action(
        actor, "reset_usage", account_id, {"feature": body.feature},
    )
    result = await mongo.usage_limits.delete_many(query)
    await _finish_admin_action(audit_id, "completed")
    return {"ok": True, "deleted_records": result.deleted_count}


@router.delete("/admin/users/{account_id}")
async def admin_delete_user(
    account_id: str, body: AdminDeleteIn, request: Request
):
    _ensure_same_origin(request)
    actor = await _admin_account(request)
    target = await _admin_target(account_id)
    if accounts.normalize_email(body.confirm_email) != accounts.normalize_email(target.get("email", "")):
        raise HTTPException(422, "Для подтверждения введите email удаляемого аккаунта.")
    audit_id = await _begin_admin_action(actor, "delete_account", account_id)
    user = await mongo.users.find_one({"telegram_id": target["user_key"]})
    try:
        await mongo.web_sessions.delete_many({"account_id": target["_id"]})
        await mongo.purchase_pins.delete_one({"_id": target["_id"]})
        await mongo.usage_limits.delete_many({"user_key": target["user_key"]})
        await mongo.interview_history.delete_many({"user_key": target["user_key"]})
        if user:
            await mongo.analysis_logs.delete_many({"user_id": user["_id"]})
            await mongo.chat_sessions.delete_many({"user_id": user["_id"]})
            await mongo.chat_messages.delete_many({"user_id": user["_id"]})
            await mongo.users.delete_one({"_id": user["_id"]})
        await mongo.web_accounts.delete_one({"_id": target["_id"]})
    except PyMongoError as exc:
        log.exception("Admin account deletion failed for target=%s", account_id)
        await _finish_admin_action(audit_id, "failed")
        raise HTTPException(503, "Удаление не завершилось. Проверьте журнал действий администратора.") from exc
    await _finish_admin_action(audit_id, "completed")
    return {"ok": True}


@router.get("/locations/cities/{country_code}")
async def location_cities(country_code: str):
    code = country_code.upper()
    if code not in COUNTRY_NAMES:
        raise HTTPException(404, "Список городов для этой страны недоступен.")
    return {"country": code, "cities": cities_for_country(code)}


class LanguageIn(BaseModel):
    language: Literal["ru", "uz", "kk", "ky", "tg", "tk"]


@router.patch("/account/language")
async def update_account_language(body: LanguageIn, request: Request):
    acc = await _account(request)
    if not await accounts.set_language(acc["_id"], body.language):
        raise HTTPException(404, "Аккаунт не найден.")
    return {"language": body.language}


class ResumeIn(BaseModel):
    text: str = Field(max_length=200_000)


@router.put("/resume")
async def put_resume(body: ResumeIn, request: Request):
    acc = await _account(request)
    uid = acc["user_key"]
    user = await repo.get_or_create_user(uid)
    if (user.get("resume_text") or "").strip():
        raise HTTPException(409, "Сначала удалите сохранённое резюме.")
    try:
        text = container.resume_parser.normalize(body.text)
    except ResumeParseError:
        raise HTTPException(422, "Слишком коротко. Опишите опыт, навыки и образование подробнее.")
    if not await repo.set_resume_if_empty(uid, text[:MAX_RESUME_CHARS], ""):
        raise HTTPException(409, "Сначала удалите сохранённое резюме.")
    return await _me_for(acc)


def _clean_filename(filename: str) -> str:
    return " ".join((filename or "").replace("\\", "/").split("/")[-1].split())[:120]


@router.get("/resume")
async def get_resume(request: Request):
    """Полный текст сохранённого резюме (для кнопки «Посмотреть файл»)."""
    acc = await _account(request)
    user = await repo.get_or_create_user(acc["user_key"])
    text = user.get("resume_text") or ""
    if not text.strip():
        raise HTTPException(404, "Резюме не добавлено.")
    return {"name": user.get("resume_name") or "", "chars": len(text), "text": text}


@router.delete("/resume")
async def delete_resume(request: Request):
    acc = await _account(request)
    uid = acc["user_key"]
    await repo.get_or_create_user(uid)
    await repo.clear_resume(uid)
    return await _me_for(acc)


@router.post("/resume/file")
async def post_resume_file(request: Request, filename: str = ""):
    """Тело запроса — сырые байты файла (без multipart, чтобы не тянуть лишние зависимости)."""
    acc = await _account(request)
    uid = acc["user_key"]
    user = await repo.get_or_create_user(uid)
    if (user.get("resume_text") or "").strip():
        raise HTTPException(409, "Сначала удалите сохранённое резюме.")
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_FILE_BYTES:
        raise HTTPException(413, "Файл слишком большой (максимум 5 МБ).")
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_FILE_BYTES:
            raise HTTPException(413, "Файл слишком большой (максимум 5 МБ).")
    try:
        text = await container.resume_parser.parse(bytes(data), filename)
    except ResumeParseError as e:
        raise HTTPException(422, str(e))
    if not await repo.set_resume_if_empty(uid, text, _clean_filename(filename)):
        raise HTTPException(409, "Сначала удалите сохранённое резюме.")
    return await _me_for(acc)


class FiltersIn(BaseModel):
    keywords: list[str] = Field(max_length=10)
    location: str = Field(default="Ташкент", max_length=100)
    country: str = Field(default="", max_length=2)
    city: str = Field(default="", max_length=100)
    employment_type: str = Field(default="полная", max_length=30)
    schedule_type: str = Field(default="", max_length=30)
    no_experience: bool = False


@router.put("/filters")
async def put_filters(body: FiltersIn, request: Request):
    acc = await _account(request)
    uid = acc["user_key"]
    keywords = [k.strip()[:80] for k in body.keywords if k.strip()]
    country = body.country.strip().upper()
    city = body.city.strip()
    if bool(country) != bool(city):
        raise HTTPException(422, "Выберите страну и город.")
    if country and country not in COUNTRY_NAMES:
        raise HTTPException(422, "Выберите страну из списка.")
    await repo.get_or_create_user(uid)
    if country:
        known_cities = {item["name"].casefold() for item in cities_for_country(country)}
        if city.casefold() not in known_cities:
            raise HTTPException(422, "Выберите город из списка выбранной страны.")
    location = city if country else body.location.strip() or "Ташкент"
    await repo.update_filters(
        uid,
        keywords=keywords[:10],
        location=location,
        country=country,
        city=city,
        employment_type=body.employment_type.strip().lower(),
        schedule_type=body.schedule_type.strip().lower(),
        no_experience=body.no_experience,
    )
    return await _me_for(acc)


def _paid(acc: dict) -> bool:
    expiry = acc.get("subscription_expires_at")
    if not expiry:
        return False
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    return expiry > datetime.now(timezone.utc)


def _require_paid(acc: dict) -> None:
    if not _paid(acc):
        raise HTTPException(402, "Функция доступна в тарифе Sprint. Откройте доступ за $4.")


class CareerAuditIn(BaseModel):
    target_role: str = Field(default="", max_length=200)
    vacancy_id: str = Field(default="", max_length=24)


@router.post("/career/audit")
async def career_audit(body: CareerAuditIn, request: Request):
    acc = await _account(request)
    _require_paid(acc)
    user = await repo.get_or_create_user(acc["user_key"])
    resume = (user.get("resume_text") or "").strip()
    if not resume:
        raise HTTPException(422, "Сначала добавьте резюме.")
    target = body.target_role.strip()
    if body.vacancy_id:
        try:
            vacancy = await repo.get_vacancy(ObjectId(body.vacancy_id))
        except InvalidId:
            vacancy = None
        if not vacancy:
            raise HTTPException(404, "Вакансия не найдена.")
        target = (
            f"Должность: {vacancy.get('title', '')}\nКомпания: {vacancy.get('company', '')}\n"
            f"Требования и описание: {vacancy.get('description') or vacancy.get('requirements', '')}\n"
            f"Навыки: {', '.join(vacancy.get('skills') or [])}"
        )
    if not target:
        target = ", ".join((user.get("filters") or {}).get("keywords") or [])
    if not target:
        raise HTTPException(422, "Укажите целевую должность или выберите вакансию.")
    await _consume_usage(acc, "analysis")
    try:
        return await container.ai.career_audit(
            resume, target, language=acc.get("language") or "ru"
        )
    except AIError as e:
        await _refund_usage(acc, "analysis")
        log.warning("Карьерный аудит: ИИ недоступен: %s", e)
        raise HTTPException(503, "ИИ сейчас недоступен. Попробуйте чуть позже.")


class InterviewStartIn(BaseModel):
    target_role: str = Field(default="", max_length=200)


class InterviewAnswerIn(BaseModel):
    answer: str = Field(min_length=1, max_length=3000)


class InterviewLiveSessionIn(BaseModel):
    sdp: str = Field(min_length=1, max_length=64000)


class TranscriptMessageIn(BaseModel):
    role: Literal["user", "assistant"]
    text: str = Field(min_length=1, max_length=4000)


class TranscriptIn(BaseModel):
    messages: list[TranscriptMessageIn] = Field(default_factory=list, max_length=60)
    session_id: str | None = Field(default=None, min_length=1, max_length=64)


def _interview_target(user: dict, requested: str) -> str:
    return requested.strip() or ", ".join((user.get("filters") or {}).get("keywords") or []) or "собеседование по резюме"


def _clean_transcript(messages: list[TranscriptMessageIn]) -> list[dict]:
    return [
        {"role": message.role, "text": message.text.strip()}
        for message in messages
        if message.text.strip()
    ]


async def _archive_interview(user_key: int, session: dict, transcript: list[dict] | None = None) -> str:
    record = {
        "target": str(session.get("target") or "")[:200],
        "mode": session.get("mode") or "text",
        "free_trial": bool(session.get("free_trial")),
        "started_at": session.get("started_at") or datetime.now(timezone.utc),
        "completed_at": datetime.now(timezone.utc),
        "turns": session.get("turns") or [],
        "transcript": transcript if transcript is not None else session.get("voice_transcript") or [],
        "summary": session.get("summary"),
    }
    return str(await repo.add_interview_history(user_key, record))


@router.post("/interview/start")
async def interview_start(body: InterviewStartIn, request: Request):
    acc = await _account(request)
    user = await repo.get_or_create_user(acc["user_key"])
    resume = (user.get("resume_text") or "").strip()
    if not resume:
        raise HTTPException(422, "Сначала добавьте резюме.")
    session = await repo.get_interview_session(acc["user_key"])
    if session and not session.get("free_trial", False):
        _require_paid(acc)
    if session:
        raise HTTPException(409, "У вас уже идёт интервью. Продолжите ответ в открытой сессии.")
    paid = _paid(acc)
    if not paid and user.get("interview_trial_used"):
        raise HTTPException(402, "Бесплатный демо-вопрос уже использован. Откройте доступ за $4.")
    target = _interview_target(user, body.target_role)
    usage = await _consume_usage(acc, "chat")
    try:
        language = acc.get("language") or "ru"
        question = await container.ai.interview_question(resume, target, language=language)
    except AIError as e:
        await _refund_usage(acc, "chat")
        log.warning("Интервью: ИИ недоступен: %s", e)
        raise HTTPException(503, "ИИ сейчас недоступен. Попробуйте чуть позже.")
    if not paid and not await repo.claim_interview_trial(acc["user_key"]):
        await _refund_usage(acc, "chat")
        raise HTTPException(402, "Бесплатный демо-вопрос уже использован. Откройте доступ за $4.")
    session = {
        "target": target,
        "current_question": question["question"],
        "category": question["category"],
        "turns": [],
        "max_turns": 5 if paid else 1,
        "free_trial": not paid,
        "mode": "text",
        "language": language,
        "started_at": datetime.now(timezone.utc),
    }
    await repo.save_interview_session(acc["user_key"], session)
    return {
        "question": question["question"],
        "category": question["category"],
        "free_trial": not paid,
        "usage": usage,
    }


@router.get("/interview/session")
async def interview_session(request: Request):
    acc = await _account(request)
    session = await repo.get_interview_session(acc["user_key"])
    if not session:
        return {"active": False}
    if not session.get("free_trial", False):
        _require_paid(acc)
    return {
        "active": True,
        "question": session["current_question"],
        "category": session.get("category") or "technical",
        "free_trial": session.get("free_trial", False),
        "target": session.get("target") or "",
        "mode": session.get("mode") or "text",
        "voice_transcript": session.get("voice_transcript") or [],
    }


@router.post("/interview/live-session")
async def interview_live_session(body: InterviewLiveSessionIn, request: Request):
    _ensure_same_origin(request)
    acc = await _account(request)
    _check_live_limit(_client_ip(request), str(acc["_id"]))
    session = await repo.get_interview_session(acc["user_key"])
    if not session:
        raise HTTPException(409, "Сначала запустите тренировочное интервью.")
    if not session.get("free_trial", False):
        _require_paid(acc)
    user = await repo.get_or_create_user(acc["user_key"])
    resume = (user.get("resume_text") or "").strip()
    if not resume:
        raise HTTPException(422, "Сначала добавьте резюме для интервью.")
    usage = await _consume_usage(acc, "voice", amount=usage_limits.LIVE_SESSION_MINUTES)
    try:
        answer_sdp = await create_live_session(
            body.sdp, resume, interview=session, language=session.get("language", acc.get("language") or "ru")
        )
    except LiveSessionError as e:
        await usage_limits.refund(
            acc, "voice", amount=usage_limits.LIVE_SESSION_MINUTES
        )
        log.warning("Не удалось создать голосовое интервью: %s", e)
        raise HTTPException(502, "Не удалось запустить голосовое интервью. Можно ответить текстом.")
    session["mode"] = "voice"
    await repo.save_interview_session(acc["user_key"], session)
    return {
        "sdp": answer_sdp,
        "usage": usage,
        "session_limit_minutes": usage_limits.LIVE_SESSION_MINUTES,
    }


@router.post("/interview/live-transcript")
async def interview_live_transcript(body: TranscriptIn, request: Request):
    _ensure_same_origin(request)
    acc = await _account(request)
    session = await repo.get_interview_session(acc["user_key"])
    if not session:
        raise HTTPException(409, "Активное интервью не найдено.")
    messages = _clean_transcript(body.messages)
    if not messages:
        raise HTTPException(422, "Расшифровка интервью пуста.")
    session["voice_transcript"] = [
        *(session.get("voice_transcript") or []),
        *messages,
    ][-60:]
    session["mode"] = "voice"
    await repo.save_interview_session(acc["user_key"], session)
    return {"saved": len(messages)}


@router.post("/interview/finish")
async def interview_finish(body: TranscriptIn, request: Request):
    _ensure_same_origin(request)
    acc = await _account(request)
    session = await repo.get_interview_session(acc["user_key"])
    if not session:
        raise HTTPException(409, "Активное интервью не найдено.")
    transcript = [
        *(session.get("voice_transcript") or []),
        *_clean_transcript(body.messages),
    ][-60:]
    session["summary"] = session.get("summary") or {
        "average_score": None,
        "recommendations": "Голосовое интервью завершено. Разбор ответов доступен в сохранённой расшифровке.",
    }
    history_id = await _archive_interview(acc["user_key"], session, transcript)
    await repo.clear_interview_session(acc["user_key"])
    return {"saved": True, "id": history_id}


@router.get("/interview/history")
async def interview_history(request: Request):
    acc = await _account(request)
    records = await repo.get_interview_history(acc["user_key"])
    return {
        "sessions": [
            {
                "id": str(record["_id"]),
                "target": record.get("target") or "",
                "mode": record.get("mode") or "text",
                "free_trial": bool(record.get("free_trial")),
                "started_at": record.get("started_at"),
                "completed_at": record.get("completed_at"),
                "turns": record.get("turns") or [],
                "transcript": record.get("transcript") or [],
                "summary": record.get("summary"),
            }
            for record in records
        ],
    }


@router.post("/interview/answer")
async def interview_answer(body: InterviewAnswerIn, request: Request):
    acc = await _account(request)
    session = await repo.get_interview_session(acc["user_key"])
    if not session:
        raise HTTPException(409, "Сначала запустите тренировочное интервью.")
    if not session.get("free_trial", False):
        _require_paid(acc)
    answer = body.answer.strip()
    if not answer:
        raise HTTPException(422, "Введите ответ.")
    user = await repo.get_or_create_user(acc["user_key"])
    will_finish = len(session.get("turns") or []) + 1 >= session["max_turns"]
    usage = await _consume_usage(acc, "chat", amount=1 if will_finish else 2)
    try:
        result = await container.ai.evaluate_interview_answer(
            user.get("resume_text") or "",
            session["target"],
            session["current_question"],
            answer,
            language=session.get("language", acc.get("language") or "ru"),
        )
    except AIError as e:
        await _refund_usage(acc, "chat", amount=1 if will_finish else 2)
        log.warning("Разбор ответа интервью: ИИ недоступен: %s", e)
        raise HTTPException(503, "ИИ сейчас недоступен. Ваш ответ не потерян — попробуйте ещё раз.")
    session["turns"].append({
        "question": session["current_question"],
        "category": session.get("category") or "technical",
        "answer": answer,
        "score": result["score"],
        "feedback": result["feedback"],
        "stronger_answer": result["stronger_answer"],
    })
    done = len(session["turns"]) >= session["max_turns"]
    response = {
        "score": result["score"],
        "feedback": result["feedback"],
        "stronger_answer": result["stronger_answer"],
        "done": done,
        "usage": usage,
    }
    if done:
        session["summary"] = {
            "average_score": round(sum(turn["score"] for turn in session["turns"]) / len(session["turns"])),
            "recommendations": result["feedback"],
        }
        response["summary"] = session["summary"]
        await _archive_interview(acc["user_key"], session)
        await repo.clear_interview_session(acc["user_key"])
    else:
        try:
            next_question = await container.ai.interview_question(
                user.get("resume_text") or "",
                session["target"],
                session["turns"],
                language=session.get("language", acc.get("language") or "ru"),
            )
        except AIError as e:
            log.warning("Следующий вопрос интервью: ИИ недоступен: %s", e)
            session["summary"] = {
                "average_score": round(sum(turn["score"] for turn in session["turns"]) / len(session["turns"])),
                "recommendations": result["feedback"],
            }
            response["summary"] = session["summary"]
            response["done"] = True
            response["notice"] = "Следующий вопрос сейчас недоступен; текущий ответ разобран и сохранён."
            await _archive_interview(acc["user_key"], session)
            await repo.clear_interview_session(acc["user_key"])
            return response
        session["current_question"] = next_question["question"]
        session["category"] = next_question["category"]
        response["next_question"] = next_question["question"]
        response["category"] = next_question["category"]
        await repo.save_interview_session(acc["user_key"], session)
    return response


# ---------- актуальные вакансии ----------
@router.get("/vacancies/featured")
async def featured_vacancies(request: Request):
    global _featured_cache
    _limit(
        "featured-ip", _client_ip(request), 20, 60,
        "Слишком много запросов. Попробуйте через минуту.",
    )
    expires_at, cached = _featured_cache
    if time.monotonic() < expires_at:
        return cached

    try:
        vacancies = await container.scraper.search(
            {
                "keywords": ["Python", "JavaScript", "QA", "DevOps", "аналитик данных"],
                "location": "Tashkent",
                "country": "UZ",
                "city": "Tashkent",
                "employment_type": "полная",
            },
            limit=8,
            per_source_limit=8,
        )
    except VacancySearchError as e:
        log.warning("Не удалось загрузить актуальные вакансии: %s", e)
        result = {
            "items": [],
            "source": "unavailable",
            "notice": f"Реальные вакансии сейчас недоступны: {e}",
        }
        _featured_cache = (time.monotonic() + 60, result)
        return result
    except Exception:  # noqa: BLE001 — БД/сеть/формат ответа
        log.exception("Ошибка при загрузке актуальных вакансий")
        return {
            "items": [],
            "source": "unavailable",
            "notice": "Не удалось получить реальные вакансии. Попробуйте позже.",
        }

    if not vacancies:
        result = {
            "items": [],
            "source": "live",
            "notice": "На доступных источниках сейчас нет подходящих реальных вакансий.",
        }
        _featured_cache = (time.monotonic() + 60, result)
        return result

    result = {"items": [_featured_card(vacancy) for vacancy in vacancies], "source": "live"}
    _featured_cache = (time.monotonic() + 900, result)
    return result


@router.get("/vacancy/{vacancy_id}")
async def vacancy_details(vacancy_id: str):
    try:
        oid = ObjectId(vacancy_id)
    except InvalidId:
        raise HTTPException(404, "Вакансия не найдена.")
    vacancy = await repo.get_vacancy(oid)
    if not vacancy:
        raise HTTPException(404, "Вакансия не найдена.")
    try:
        details = await container.scraper.get_vacancy_details(vacancy)
    except VacancySearchError as e:
        log.warning("Не удалось загрузить описание вакансии %s: %s", vacancy_id, e)
        # If a source is unavailable, show the details already saved during search.
        return _stored_details(
            vacancy_id, vacancy,
            "Источник сейчас не отдаёт полное описание, поэтому показаны данные, сохранённые при поиске.",
        )
    if not details:
        raise HTTPException(404, "Вакансия не найдена.")
    details["id"] = vacancy_id
    if details.get("contacts") and details["contacts"] != vacancy.get("contacts"):
        await repo.update_vacancy_contacts(vacancy["_id"], details["contacts"])
    return details


def _stored_details(vacancy_id: str, vacancy: dict, notice: str) -> dict:
    parts = []
    if vacancy.get("responsibilities"):
        parts.append("Обязанности:\n" + vacancy["responsibilities"])
    if vacancy.get("requirements"):
        parts.append("Требования:\n" + vacancy["requirements"])
    description = "\n\n".join(parts) or vacancy.get("description") or ""
    return {
        "id": vacancy_id,
        "title": vacancy.get("title") or "",
        "company": vacancy.get("company") or "",
        "description": description,
        "skills": vacancy.get("skills") or [],
        "location": "",
        "salary": vacancy.get("salary"),
        "experience": "",
        "employment": "",
        "schedule": "",
        "published_at": "",
        "url": vacancy.get("apply_url") or vacancy.get("url") or "",
        "professional_roles": [],
        "contacts": vacancy.get("contacts") or {},
        "source": vacancy.get("source") or "job board",
        "notice": notice,
    }


# ---------- поиск (Server-Sent Events) ----------
@router.get("/search")
async def search(request: Request):
    acc = await _account(request)
    uid = acc["user_key"]
    ip = _client_ip(request)
    # быстрые проверки до начала потока, чтобы вернуть нормальный HTTP-статус
    user = await repo.get_or_create_user(uid)
    if not (user.get("resume_text") or "").strip():
        raise HTTPException(422, "Сначала добавьте резюме.")
    _check_search_limit(ip, str(acc["_id"]))
    search_started_at = datetime.now(timezone.utc)
    await _consume_usage(acc, "search", now=search_started_at)

    queue: asyncio.Queue[tuple[str, dict] | None] = asyncio.Queue()

    async def on_plan(n_new: int, n_cached: int) -> None:
        await queue.put(("plan", {"analyzing": n_new, "cached": n_cached}))

    async def on_stage(text: str) -> None:
        await queue.put(("stage", {"text": text}))

    async def produce() -> None:
        shown = failed = rejected = 0
        best_available = False
        try:
            async for item in container.analysis.search(
                uid,
                on_plan=on_plan,
                on_stage=on_stage,
                per_source_limit=10 if _paid(acc) else 5,
            ):
                best_available = best_available or item.best_available
                if item.rejected:  # ИИ счёл вакансию неподходящей под резюме: не показываем
                    rejected += 1
                    continue
                if item.analysis is None:
                    failed += 1
                    await queue.put(("failed", {"id": str(item.vacancy["_id"])}))
                    continue
                shown += 1
                await queue.put(("card", _card(item)))
            await queue.put(("done", {
                "shown": shown, "failed": failed, "rejected": rejected, "best_available": best_available,
            }))
        except ProfileError as e:
            await queue.put(("error", {"message": str(e)}))
        except SearchBusyError:
            await queue.put(("error", {"message": "Предыдущий поиск ещё выполняется, подождите немного."}))
        except VacancySearchError as e:
            log.warning("Ошибка параметров поиска: %s", e)
            await queue.put(("error", {"message": str(e), "code": "search_unavailable"}))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("Ошибка веб-поиска")
            await queue.put(("error", {"message": "Что-то пошло не так. Попробуйте позже."}))
        finally:
            if shown == 0:
                try:
                    refunded = await usage_limits.refund(
                        acc, "search", amount=1, now=search_started_at
                    )
                    if not refunded:
                        log.error("Не удалось вернуть лимит поиска после отсутствия карточек: account=%s", acc["_id"])
                except PyMongoError:
                    log.exception("Ошибка базы данных при возврате лимита неудачного поиска: account=%s", acc["_id"])
            await queue.put(None)

    async def stream():
        task = asyncio.create_task(produce())
        try:
            while True:
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"  # держим соединение живым за прокси
                    continue
                if msg is None:
                    break
                yield _sse(*msg)
        finally:
            task.cancel()  # пользователь закрыл вкладку, поиск останавливается

    headers = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"}
    return StreamingResponse(stream(), media_type="text/event-stream", headers=headers)


# ---------- чат с ИИ (только о работе) ----------
class ChatIn(BaseModel):
    message: str = Field(max_length=2000)  # точное ограничение и понятная ошибка в ChatService
    session_id: str | None = Field(default=None, min_length=1, max_length=64)
    action: Literal["send", "edit", "retry"] = "send"


class LiveSessionIn(BaseModel):
    sdp: str = Field(min_length=1, max_length=64000)


def _check_chat_limit(ip: str, account_id: str) -> None:
    msg = "Слишком много сообщений. Подождите несколько минут."
    _limit("chat-ip", ip, 60, 600, msg)
    _limit("chat-acc", account_id, 20, 600, msg)


def _check_live_limit(ip: str, account_id: str) -> None:
    _limit("live-ip", ip, 20, 600, "Слишком много запусков голосового чата. Попробуйте позже.")
    _limit("live-account", account_id, 5, 600, "Лимит голосовых сессий исчерпан. Попробуйте через 10 минут.")


@router.get("/chat")
async def chat_history(request: Request, session_id: str | None = None):
    acc = await _account(request)
    if session_id:
        user = await repo.get_or_create_user(acc["user_key"])
        if not await repo.get_chat_session(user["_id"], session_id):
            raise HTTPException(404, "Чат не найден.")
    return {"messages": await container.chat.history(acc["user_key"], session_id=session_id)}


def _chat_session_payload(session: dict) -> dict:
    return {
        "id": str(session["_id"]),
        "title": session.get("title") or "Новый чат",
        "preview": session.get("preview") or "",
        "modes": session.get("modes") or [],
        "created_at": session.get("created_at"),
        "updated_at": session.get("updated_at"),
    }


@router.get("/chat/sessions")
async def chat_sessions(request: Request):
    acc = await _account(request)
    user = await repo.get_or_create_user(acc["user_key"])
    sessions = await repo.get_chat_sessions(user["_id"])
    return {"sessions": [_chat_session_payload(session) for session in sessions]}


@router.post("/chat/sessions")
async def chat_session_create(request: Request):
    _ensure_same_origin(request)
    acc = await _account(request)
    user = await repo.get_or_create_user(acc["user_key"])
    session = await repo.create_chat_session(user["_id"])
    return {"session": _chat_session_payload(session)}


@router.delete("/chat/sessions/{session_id}")
async def chat_session_delete(session_id: str, request: Request):
    _ensure_same_origin(request)
    acc = await _account(request)
    user = await repo.get_or_create_user(acc["user_key"])
    if not await repo.delete_chat_session(user["_id"], session_id):
        raise HTTPException(404, "Чат не найден.")
    return {"deleted": True}


class ChatSessionRenameIn(BaseModel):
    title: str = Field(min_length=1, max_length=60)


@router.patch("/chat/sessions/{session_id}")
async def chat_session_rename(session_id: str, body: ChatSessionRenameIn, request: Request):
    _ensure_same_origin(request)
    acc = await _account(request)
    user = await repo.get_or_create_user(acc["user_key"])
    title = " ".join(body.title.split())
    if not title:
        raise HTTPException(422, "Введите название чата.")
    if not await repo.rename_chat_session(user["_id"], session_id, title):
        raise HTTPException(404, "Чат не найден.")
    return {"id": session_id, "title": title}


@router.post("/chat")
async def chat(body: ChatIn, request: Request):
    acc = await _account(request)
    _check_chat_limit(_client_ip(request), str(acc["_id"]))
    message = " ".join(body.message.split())
    if not message:
        raise HTTPException(422, "Напишите вопрос.")
    if len(message) > 500:
        raise HTTPException(422, "Слишком длинное сообщение: не больше 500 символов.")
    user = await repo.get_or_create_user(acc["user_key"])
    session_id = body.session_id
    previous_exchange = None
    if session_id:
        if not await repo.get_chat_session(user["_id"], session_id):
            raise HTTPException(404, "Чат не найден.")
        if body.action in {"edit", "retry"}:
            previous_exchange = await repo.get_last_chat_exchange(user["_id"], session_id)
            if body.action == "edit" and not previous_exchange:
                raise HTTPException(409, "Изменить можно только последний текстовый вопрос с ответом.")
            if body.action == "retry" and previous_exchange:
                if message != previous_exchange[0].get("text"):
                    raise HTTPException(409, "История чата изменилась. Обновите её перед повтором.")
            elif body.action == "retry":
                previous_exchange = None
            elif body.action == "edit" and message == previous_exchange[0].get("text"):
                raise HTTPException(422, "Измените текст вопроса перед повторной отправкой.")
    elif body.action != "send":
        raise HTTPException(422, "Для изменения или повтора выберите сохранённый чат.")
    await _moderate_chat_content(acc, message, "text")
    usage = await _consume_usage(acc, "chat")
    if not session_id:
        session_id = str((await repo.create_chat_session(user["_id"]))["_id"])
    try:
        result = await container.chat.ask_web(
            acc["user_key"],
            message,
            use_openrouter=not _paid(acc),
            session_id=session_id,
            previous_exchange=previous_exchange,
            language=acc.get("language") or "ru",
        )
    except repo.ChatSessionNotFound:
        await _refund_usage(acc, "chat")
        raise HTTPException(404, "Чат был удалён. Обновите список диалогов.")
    except (ChatInputError, ProfileError) as e:
        await _refund_usage(acc, "chat")
        raise HTTPException(422, str(e))
    except AIConfigurationError as e:
        await _refund_usage(acc, "chat")
        log.error("Чат не настроен: %s", e)
        raise HTTPException(503, str(e))
    except AIError as e:
        await _refund_usage(acc, "chat")
        log.warning("Чат: ИИ недоступен: %s", e)
        raise HTTPException(503, "ИИ сейчас недоступен. Попробуйте чуть позже.")
    return {
        "reply": result.reply,
        "vacancies": result.vacancies,
        "off_topic": result.off_topic,
        "notice": result.notice,
        "session_id": session_id,
        "usage": usage,
        "action": body.action,
    }


@router.post("/chat/live-session")
async def chat_live_session(body: LiveSessionIn, request: Request):
    if not body.sdp.strip():
        raise HTTPException(422, "Не удалось создать SDP-предложение.")
    acc = await _account(request)
    _ensure_same_origin(request)
    _check_live_limit(_client_ip(request), str(acc["_id"]))
    user = await repo.get_or_create_user(acc["user_key"])
    resume = (user.get("resume_text") or "").strip()
    if not resume:
        raise HTTPException(422, "Сначала добавьте резюме для голосового чата.")
    usage = await _consume_usage(acc, "voice", amount=usage_limits.LIVE_SESSION_MINUTES)
    try:
        answer_sdp = await create_live_session(
            body.sdp, resume, language=acc.get("language") or "ru"
        )
    except LiveSessionError as e:
        await usage_limits.refund(
            acc, "voice", amount=usage_limits.LIVE_SESSION_MINUTES
        )
        log.warning("Не удалось создать голосовую сессию: %s", e)
        raise HTTPException(502, "Не удалось запустить голосовой чат. Проверьте настройки OpenAI API и попробуйте позже.")
    return {
        "sdp": answer_sdp,
        "usage": usage,
        "session_limit_minutes": usage_limits.LIVE_SESSION_MINUTES,
    }


@router.post("/chat/voice-transcript")
async def chat_voice_transcript(body: TranscriptIn, request: Request):
    _ensure_same_origin(request)
    acc = await _account(request)
    messages = _clean_transcript(body.messages)
    if not messages:
        raise HTTPException(422, "Расшифровка голосового чата пуста.")
    user = await repo.get_or_create_user(acc["user_key"])
    session_id = body.session_id
    if session_id:
        if not await repo.get_chat_session(user["_id"], session_id):
            raise HTTPException(404, "Чат не найден.")
    else:
        session_id = None
    user_texts = [message["text"] for message in messages if message["role"] == "user"]
    if user_texts:
        await _moderate_chat_content(acc, user_texts, "voice")
    if not session_id:
        sessions = await repo.get_chat_sessions(user["_id"], limit=1)
        session_id = str(sessions[0]["_id"]) if sessions else str(
            (await repo.create_chat_session(user["_id"]))["_id"]
        )
    await repo.add_chat_messages(user["_id"], [{**message, "mode": "voice"} for message in messages], session_id=session_id)
    return {"saved": len(messages), "session_id": session_id}


@router.delete("/chat")
async def chat_clear(request: Request):
    acc = await _account(request)
    await container.chat.clear(acc["user_key"])
    return {"messages": []}


# ---------- письмо ----------
@router.get("/letter/{vacancy_id}")
async def letter(vacancy_id: str, request: Request):
    acc = await _account(request)
    uid = acc["user_key"]
    try:
        oid = ObjectId(vacancy_id)
    except InvalidId:
        raise HTTPException(404, "Вакансия не найдена.")
    found = await container.analysis.get_cover_letter(uid, oid)
    if not found:
        raise HTTPException(409, "Резюме изменилось или анализ устарел. Запустите поиск заново.")
    vacancy, analysis = found
    contacts = vacancy.get("contacts") or {}
    if not contacts:
        try:
            details = await container.scraper.get_vacancy_details(vacancy)
        except VacancySearchError as e:
            log.warning("Не удалось получить контакты вакансии %s: %s", vacancy_id, e)
        else:
            contacts = (details or {}).get("contacts") or {}
            if contacts:
                await repo.update_vacancy_contacts(vacancy["_id"], contacts)
    return {
        "title": vacancy["title"],
        "company": vacancy.get("company") or "",
        "text": analysis["generated_cover_letter"].replace(NAME_PLACEHOLDER, acc["name"]),
        "url": vacancy.get("url") or "",
        "contacts": contacts,
    }
