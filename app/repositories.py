import hashlib
from datetime import datetime, timedelta, timezone

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.db import mongo

DEFAULT_FILTERS = {"keywords": [], "location": "Ташкент", "employment_type": "полная"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def resume_hash(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()


# ---------- users ----------
async def get_or_create_user(telegram_id: int) -> dict:
    return await mongo.users.find_one_and_update(
        {"telegram_id": telegram_id},
        {"$setOnInsert": {"created_at": _now(), "filters": dict(DEFAULT_FILTERS), "resume_text": ""}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )


async def set_resume(telegram_id: int, text: str) -> None:
    await mongo.users.update_one({"telegram_id": telegram_id}, {"$set": {"resume_text": text}})


async def set_resume_if_empty(telegram_id: int, text: str, name: str = "") -> bool:
    result = await mongo.users.update_one(
        {
            "telegram_id": telegram_id,
            "$or": [{"resume_text": ""}, {"resume_text": {"$exists": False}}],
        },
        {"$set": {"resume_text": text, "resume_name": name}},
    )
    return result.modified_count == 1


async def clear_resume(telegram_id: int) -> None:
    await mongo.users.update_one(
        {"telegram_id": telegram_id},
        {"$set": {"resume_text": ""}, "$unset": {"resume_name": "", "resume_profile": "", "resume_profile_hash": ""}},
    )


async def update_filters(telegram_id: int, **fields) -> None:
    await mongo.users.update_one(
        {"telegram_id": telegram_id},
        {"$set": {f"filters.{k}": v for k, v in fields.items()}},
    )


async def merge_legacy_user(legacy_key: int, account_key: int) -> dict:
    """Присоединяет данные, которые человек завёл в боте до аккаунтов, к пользователю аккаунта.

    «Старый» пользователь: запись users с telegram_id = Telegram id, не принадлежащая никакому аккаунту.
    Данные аккаунта не перезаписываются: резюме переносится, только если у аккаунта его нет, фильтры только
    если у аккаунта нет должностей. Результаты анализа переносятся вместе с резюме, к которому они относятся.
    Возвращает {"moved": [...], "resume_conflict": bool}.
    """
    result = {"moved": [], "resume_conflict": False}
    if legacy_key == account_key:
        return result
    if await mongo.web_accounts.find_one({"user_key": legacy_key}):
        return result  # это данные другого аккаунта, чужие данные не трогаем
    legacy = await mongo.users.find_one({"telegram_id": legacy_key})
    if not legacy:
        return result
    target = await get_or_create_user(account_key)

    legacy_resume = (legacy.get("resume_text") or "").strip()
    target_resume = (target.get("resume_text") or "").strip()
    resume_settled = True  # резюме перенесено, совпадает с имеющимся или его не было
    if legacy_resume and not target_resume:
        if await set_resume_if_empty(account_key, legacy_resume, legacy.get("resume_name") or ""):
            result["moved"].append("resume")
        else:
            resume_settled = False
    elif legacy_resume and legacy_resume != target_resume:
        resume_settled = False
        result["resume_conflict"] = True

    legacy_filters = legacy.get("filters") or {}
    if legacy_filters.get("keywords") and not (target.get("filters") or {}).get("keywords"):
        await mongo.users.update_one(
            {"telegram_id": account_key}, {"$set": {"filters": {**DEFAULT_FILTERS, **legacy_filters}}}
        )
        result["moved"].append("filters")

    if legacy_resume and resume_settled:
        moved_logs = 0
        for log in await mongo.analysis_logs.find({"user_id": legacy["_id"]}).to_list(None):
            twin = await mongo.analysis_logs.find_one({"user_id": target["_id"], "vacancy_id": log["vacancy_id"]})
            if twin:
                await mongo.analysis_logs.delete_one({"_id": log["_id"]})  # у аккаунта свой анализ этой вакансии
            else:
                await mongo.analysis_logs.update_one({"_id": log["_id"]}, {"$set": {"user_id": target["_id"]}})
                moved_logs += 1
        if moved_logs:
            result["moved"].append("analyses")

    if resume_settled:  # всё, что можно, перенесено: старая запись больше не нужна
        await mongo.users.delete_one({"_id": legacy["_id"]})
    return result


async def save_resume_profile(user_id: ObjectId, rhash: str, profile: dict) -> None:
    """Результат «чтения» резюме ИИ. Привязан к хэшу текста: новое резюме читается заново."""
    await mongo.users.update_one(
        {"_id": user_id}, {"$set": {"resume_profile": profile, "resume_profile_hash": rhash}}
    )


async def claim_interview_trial(user_key: int) -> bool:
    result = await mongo.users.update_one(
        {"telegram_id": user_key, "interview_trial_used": {"$ne": True}},
        {"$set": {"interview_trial_used": True}},
    )
    return result.modified_count == 1


async def save_interview_session(user_key: int, session: dict) -> None:
    await mongo.users.update_one(
        {"telegram_id": user_key}, {"$set": {"interview_session": session}}
    )


async def get_interview_session(user_key: int) -> dict | None:
    user = await mongo.users.find_one({"telegram_id": user_key}, {"interview_session": 1})
    return user.get("interview_session") if user else None


async def clear_interview_session(user_key: int) -> None:
    await mongo.users.update_one({"telegram_id": user_key}, {"$unset": {"interview_session": ""}})


async def add_interview_history(user_key: int, record: dict) -> ObjectId:
    result = await mongo.interview_history.insert_one({"user_key": user_key, **record})
    return result.inserted_id


async def get_interview_history(user_key: int, limit: int = 20) -> list[dict]:
    return await mongo.interview_history.find({"user_key": user_key}).sort(
        [("completed_at", -1), ("_id", -1)]
    ).limit(limit).to_list(None)


async def clear_interview_history(user_key: int) -> None:
    await mongo.interview_history.delete_many({"user_key": user_key})


async def get_usage_quota_records(user_key: int, features: list[str]) -> dict[str, dict]:
    if not features:
        return {}
    records = await mongo.usage_limits.find(
        {"user_key": user_key, "feature": {"$in": features}}
    ).to_list(None)
    return {record["feature"]: record for record in records}


async def consume_usage_quota(
    user_key: int,
    feature: str,
    *,
    amount: int,
    daily_limit: int,
    period_limit: int | None,
    day_key: str,
    period_key: str | None,
) -> dict | None:
    usage = mongo.usage_limits
    quota_id = f"{user_key}:{feature}"
    current_period_key = period_key or day_key
    reset_pipeline = [{
        "$set": {
            "user_key": user_key,
            "feature": feature,
            "day_key": {"$literal": day_key},
            "daily_used": {
                "$cond": [
                    {"$eq": ["$day_key", {"$literal": day_key}]},
                    {"$ifNull": ["$daily_used", 0]},
                    0,
                ]
            },
            "period_key": {"$literal": current_period_key},
            "period_used": {
                "$cond": [
                    {"$eq": ["$period_key", {"$literal": current_period_key}]},
                    {"$ifNull": ["$period_used", 0]},
                    0,
                ]
            },
        }
    }]
    try:
        await usage.update_one({"_id": quota_id}, reset_pipeline, upsert=True)
    except DuplicateKeyError:
        await usage.update_one({"_id": quota_id}, reset_pipeline)

    query = {
        "_id": quota_id,
        "daily_used": {"$lte": daily_limit - amount},
    }
    if period_limit is not None:
        query["period_used"] = {"$lte": period_limit - amount}
    return await usage.find_one_and_update(
        query,
        {"$inc": {"daily_used": amount, "period_used": amount}},
        return_document=ReturnDocument.AFTER,
    )


async def refund_usage_quota(
    user_key: int,
    feature: str,
    *,
    amount: int,
    day_key: str,
    period_key: str | None,
) -> bool:
    current_period_key = period_key or day_key
    result = await mongo.usage_limits.update_one(
        {
            "_id": f"{user_key}:{feature}",
            "day_key": day_key,
            "daily_used": {"$gte": amount},
            "period_key": current_period_key,
            "period_used": {"$gte": amount},
        },
        {"$inc": {"daily_used": -amount, "period_used": -amount}},
    )
    return result.modified_count == 1


# ---------- chat_sessions / chat_messages ----------
def _chat_session_key(user_id: ObjectId, session_id: str) -> ObjectId | str | None:
    if session_id == f"legacy:{user_id}":
        return session_id
    if ObjectId.is_valid(session_id):
        return ObjectId(session_id)
    return None


class ChatSessionNotFound(Exception):
    """A chat session was deleted before its messages could be saved."""


async def create_chat_session(user_id: ObjectId) -> dict:
    now = _now()
    session = {
        "user_id": user_id,
        "title": "Новый чат",
        "preview": "",
        "modes": [],
        "created_at": now,
        "updated_at": now,
    }
    result = await mongo.chat_sessions.insert_one(session)
    return {"_id": result.inserted_id, **session}


async def get_chat_session(user_id: ObjectId, session_id: str) -> dict | None:
    key = _chat_session_key(user_id, session_id)
    if key is None:
        return None
    return await mongo.chat_sessions.find_one({"_id": key, "user_id": user_id})


async def get_chat_sessions(user_id: ObjectId, limit: int = 100) -> list[dict]:
    unthreaded = {"user_id": user_id, "session_id": {"$exists": False}}
    first = await mongo.chat_messages.find(unthreaded).sort("created_at", 1).limit(1).to_list(1)
    if first:
        legacy_id = f"legacy:{user_id}"
        last = await mongo.chat_messages.find(unthreaded).sort(
            [("created_at", -1), ("_id", -1)]
        ).limit(1).to_list(1)
        first_user = await mongo.chat_messages.find({**unthreaded, "role": "user"}).sort(
            [("created_at", 1), ("_id", 1)]
        ).limit(1).to_list(1)
        latest = last[0]
        modes = await mongo.chat_messages.distinct("mode", unthreaded)
        await mongo.chat_sessions.update_one(
            {"_id": legacy_id},
            {
                "$setOnInsert": {
                    "user_id": user_id,
                    "title": " ".join((first_user[0] if first_user else first[0]).get("text", "").split())[:60]
                    or "История чата",
                    "created_at": first[0].get("created_at") or _now(),
                },
                "$set": {
                    "preview": str(latest.get("text") or "")[:160],
                    "modes": [mode for mode in modes if mode in {"text", "voice"}] or ["text"],
                    "updated_at": latest.get("created_at") or _now(),
                },
            },
            upsert=True,
        )
        await mongo.chat_messages.update_many(
            unthreaded, {"$set": {"session_id": legacy_id}}
        )

    return await mongo.chat_sessions.find({"user_id": user_id}).sort(
        [("updated_at", -1), ("_id", -1)]
    ).limit(limit).to_list(None)


async def delete_chat_session(user_id: ObjectId, session_id: str) -> bool:
    key = _chat_session_key(user_id, session_id)
    if key is None:
        return False
    result = await mongo.chat_sessions.delete_one({"_id": key, "user_id": user_id})
    await mongo.chat_messages.delete_many({"user_id": user_id, "session_id": session_id})
    return result.deleted_count == 1


async def rename_chat_session(user_id: ObjectId, session_id: str, title: str) -> bool:
    key = _chat_session_key(user_id, session_id)
    if key is None:
        return False
    result = await mongo.chat_sessions.update_one(
        {"_id": key, "user_id": user_id},
        {"$set": {"title": title, "updated_at": _now()}},
    )
    return result.matched_count == 1


async def get_last_chat_exchange(user_id: ObjectId, session_id: str) -> list[dict]:
    docs = await mongo.chat_messages.find(
        {"user_id": user_id, "session_id": session_id}
    ).sort([("created_at", -1), ("_id", -1)]).limit(2).to_list(None)
    docs.reverse()
    if (
        len(docs) != 2
        or [message.get("role") for message in docs] != ["user", "assistant"]
        or any(message.get("mode") == "voice" for message in docs)
    ):
        return []
    return docs


async def replace_last_chat_exchange(
    user_id: ObjectId,
    session_id: str,
    previous_exchange: list[dict],
    messages: list[dict],
) -> bool:
    if len(previous_exchange) != 2:
        return False
    session_key = _chat_session_key(user_id, session_id)
    if session_key is None:
        return False
    session = await mongo.chat_sessions.find_one({"_id": session_key, "user_id": user_id})
    if not session:
        return False
    current_exchange = await get_last_chat_exchange(user_id, session_id)
    if [message.get("_id") for message in current_exchange] != [
        message.get("_id") for message in previous_exchange
    ]:
        return False
    result = await mongo.chat_messages.delete_many(
        {
            "user_id": user_id,
            "session_id": session_id,
            "_id": {"$in": [message["_id"] for message in previous_exchange]},
        }
    )
    if result.deleted_count != 2:
        return False
    await add_chat_messages(user_id, messages, session_id=session_id)
    return True


async def add_chat_messages(
    user_id: ObjectId, messages: list[dict], *, session_id: str | None = None
) -> None:
    session_key = _chat_session_key(user_id, session_id) if session_id else None
    if session_id and session_key is None:
        raise ValueError("Invalid chat session id.")
    now = _now()
    # у каждого сообщения своё время (Mongo хранит миллисекунды): порядок «вопрос, ответ» не должен зависеть от случая
    docs = [
        {
            "user_id": user_id,
            "created_at": now + timedelta(milliseconds=i),
            **({"session_id": session_id} if session_id else {}),
            **m,
        }
        for i, m in enumerate(messages)
    ]
    if docs:
        session = None
        if session_id:
            session = mongo.chat_sessions
            if not await session.find_one({"_id": session_key, "user_id": user_id}, {"_id": 1}):
                raise ChatSessionNotFound(session_id)
        inserted = await mongo.chat_messages.insert_many(docs)
        if session_id:
            modes = sorted({message.get("mode") for message in messages} & {"text", "voice"})
            updated = await session.update_one(
                {"_id": session_key, "user_id": user_id},
                {
                    "$set": {
                        "preview": str(docs[-1].get("text") or "")[:160],
                        "updated_at": docs[-1]["created_at"],
                    },
                    "$addToSet": {"modes": {"$each": modes}},
                },
            )
            if updated.matched_count != 1:
                await mongo.chat_messages.delete_many(
                    {"_id": {"$in": inserted.inserted_ids}}
                )
                raise ChatSessionNotFound(session_id)
            first_user = next((message for message in messages if message.get("role") == "user"), None)
            if first_user:
                title = " ".join(str(first_user.get("text") or "").split())[:60]
                if title:
                    await session.update_one(
                        {"_id": session_key, "user_id": user_id, "title": "Новый чат"},
                        {"$set": {"title": title}},
                    )


async def get_chat_history(
    user_id: ObjectId, limit: int = 30, *, session_id: str | None = None
) -> list[dict]:
    query = {"user_id": user_id}
    if session_id:
        query["session_id"] = session_id
    docs = await mongo.chat_messages.find(query).sort(
        [("created_at", -1), ("_id", -1)]
    ).limit(limit).to_list(None)
    return list(reversed(docs))


async def clear_chat(user_id: ObjectId, session_id: str | None = None) -> None:
    query = {"user_id": user_id}
    if session_id:
        query["session_id"] = session_id
    if session_id:
        key = _chat_session_key(user_id, session_id)
        if key is not None:
            await mongo.chat_sessions.delete_one({"_id": key, "user_id": user_id})
    else:
        await mongo.chat_sessions.delete_many({"user_id": user_id})
    await mongo.chat_messages.delete_many(query)


# ---------- vacancies ----------
async def get_vacancies_by_source_ids(source_ids: list[str]) -> dict[str, dict]:
    if not source_ids:
        return {}
    docs = await mongo.vacancies.find({"source_id": {"$in": source_ids}}).to_list(None)
    return {d["source_id"]: d for d in docs}


async def save_vacancy(vacancy: dict) -> dict:
    try:
        return await mongo.vacancies.find_one_and_update(
            {"source_id": vacancy["source_id"]},
            {"$set": vacancy},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
    except DuplicateKeyError:  # параллельный upsert той же вакансии
        return await mongo.vacancies.find_one({"source_id": vacancy["source_id"]})


async def get_vacancy(vacancy_id: ObjectId) -> dict | None:
    return await mongo.vacancies.find_one({"_id": vacancy_id})


async def update_vacancy_contacts(vacancy_id: ObjectId, contacts: dict) -> None:
    await mongo.vacancies.update_one({"_id": vacancy_id}, {"$set": {"contacts": contacts}})


# ---------- analysis_logs ----------
async def get_analyses_map(user_id: ObjectId, vacancy_ids: list[ObjectId], rhash: str) -> dict[ObjectId, dict]:
    """Уже готовые анализы для текущей версии резюме: {vacancy_id: analysis}."""
    if not vacancy_ids:
        return {}
    docs = await mongo.analysis_logs.find(
        {"user_id": user_id, "vacancy_id": {"$in": vacancy_ids}, "resume_hash": rhash}
    ).to_list(None)
    return {d["vacancy_id"]: d for d in docs}


async def get_analysis(user_id: ObjectId, vacancy_id: ObjectId, rhash: str) -> dict | None:
    return await mongo.analysis_logs.find_one({"user_id": user_id, "vacancy_id": vacancy_id, "resume_hash": rhash})


async def save_analysis(user_id: ObjectId, vacancy_id: ObjectId, data: dict) -> dict:
    return await mongo.analysis_logs.find_one_and_update(
        {"user_id": user_id, "vacancy_id": vacancy_id},
        {"$set": {**data, "processed_at": _now()}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
