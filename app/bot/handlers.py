import html
import io
import logging
from datetime import datetime, timezone

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, LinkPreviewOptions, Message, ReplyKeyboardRemove
from bson import ObjectId
from bson.errors import InvalidId

from app import container
from app import repositories as repo
from app.bot import auth
from app.bot import keyboards as kb
from app.bot.states import ChatStates, FilterStates, InterviewStates, PurchaseStates, ResumeStates
from app.services.ai_service import AIConfigurationError, AIError
from app.services.analysis_service import AnalysisItem, ProfileError, SearchBusyError
from app.services.chat_service import ChatInputError
from app.services.resume_parser import MAX_FILE_BYTES, MAX_RESUME_CHARS, ResumeParseError
from app.services.scraper import VacancySearchError
from app.services.purchase_service import PurchaseError, request_pin, confirm_pin
from app.utils import split_message
from app.web import accounts

log = logging.getLogger(__name__)
router = Router()
router.message.outer_middleware(auth.AccountMiddleware())
router.callback_query.outer_middleware(auth.AccountMiddleware())
NAME_PLACEHOLDER = "[Ваше имя]"
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
esc = html.escape

WELCOME = (
    "👋 Привет! Я помогаю с поиском работы:\n"
    "• оцениваю, насколько резюме подходит вакансии (Match Score);\n"
    "• показываю, каких навыков не хватает;\n"
    "• пишу персональное сопроводительное письмо.\n\n"
    "Начните так:\n0️⃣ Создайте аккаунт (логин, пароль, email) или войдите: он общий с сайтом\n"
    "1️⃣ «📄 Резюме»: пришлите текст или файл (.pdf / .docx / .txt)\n"
    "2️⃣ «⚙️ Фильтры»: должность, город, тип занятости\n3️⃣ «🔍 Поиск вакансий»: ИИ сначала прочитает резюме, "
    "затем покажет только подходящие вакансии\n4️⃣ «💬 Чат с ИИ»: вопросы только о работе и карьере\n"
    "Бесплатно доступен один демо-вопрос интервью; тариф Sprint за $4 открывает карьерный аудит и интервью на 15 дней."
)


async def _safe_edit(message: Message, text: str) -> None:
    try:
        await message.edit_text(text)
    except TelegramBadRequest:  # «message is not modified» и т.п.
        pass


# ---------- меню и команды (без фильтра состояния, поэтому сбрасывают FSM) ----------
@router.message(CommandStart())
@router.message(Command("help"))
async def cmd_start(message: Message, state: FSMContext, account: dict | None = None) -> None:
    await state.clear()
    if not account:
        await message.answer(f"{WELCOME}\n\n{auth.AUTH_PROMPT}", reply_markup=kb.auth_kb())
        return
    await repo.get_or_create_user(account["user_key"])
    await message.answer(WELCOME, reply_markup=kb.main_menu())


@router.message(Command("app"))
@router.message(F.text == kb.BTN_WEBAPP)
async def cmd_open_mini_app(message: Message, state: FSMContext) -> None:
    await state.clear()
    markup = kb.web_app_kb()
    if not markup:
        await message.answer("Mini App пока не настроен. Попробуйте позже.")
        return
    await message.answer("Откройте карьерный кабинет SmartAI:", reply_markup=markup)


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext, account: dict | None = None) -> None:
    await state.clear()
    if account:
        await message.answer("Отменено.", reply_markup=kb.main_menu())
    else:
        await message.answer("Отменено.", reply_markup=kb.auth_kb())


@router.message(Command("profile"))
@router.message(F.text == kb.BTN_PROFILE)
async def cmd_profile(message: Message, state: FSMContext, account: dict) -> None:
    await state.clear()
    user = await repo.get_or_create_user(account["user_key"])
    f = user["filters"]
    resume = user.get("resume_text") or ""
    await message.answer(
        "👤 <b>Ваш профиль</b>\n"
        f"Аккаунт: {esc(account.get('login') or account['email'])} (общий с сайтом)\n"
        f"Резюме: {'✅ ' + _resume_label(user) if resume else '❌ не добавлено'}\n"
        f"Должности: {esc(', '.join(f['keywords'])) or '—'}\n"
        f"Локация: {esc(f['location']) or '—'}\n"
        f"Тип занятости: {esc(f['employment_type']) or '—'}\n"
        f"График: {esc(f.get('schedule_type') or 'без ограничений')}\n"
        f"Без опыта: {'да' if f.get('no_experience') else 'нет'}"
    )


def _resume_label(user: dict) -> str:
    name = (user.get("resume_name") or "").strip()
    chars = len(user.get("resume_text") or "")
    return f"{esc(name)}, {chars} символов" if name else f"{chars} символов"


def _has_paid_access(account: dict) -> bool:
    expiry = account.get("subscription_expires_at")
    if not expiry:
        return False
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    return expiry > datetime.now(timezone.utc)


@router.message(Command("buy"))
@router.message(F.text == kb.BTN_BUY)
async def cmd_buy(message: Message, state: FSMContext, account: dict) -> None:
    await state.clear()
    try:
        await request_pin(account)
    except PurchaseError as e:
        await message.answer(f"⚠️ {esc(str(e))}")
        return
    await state.set_state(PurchaseStates.pin)
    await message.answer(
        f"PIN отправлен на <b>{esc(account['email'])}</b>. Введите шестизначный код.\n"
        "Это тестовая активация Sprint на 15 дней за $4 без реального списания. Отмена: /cancel"
    )


@router.message(PurchaseStates.pin, F.text)
async def purchase_pin(message: Message, state: FSMContext, account: dict) -> None:
    await auth._forget(message)
    try:
        await confirm_pin(account["_id"], message.text.strip())
    except PurchaseError as e:
        await message.answer(f"⚠️ {esc(str(e))}")
        return
    await state.clear()
    await message.answer(
        "✅ Sprint активирован на 15 дней (тестовый доступ без списания).\n"
        "Быстрый запуск: «🎙 Тренировка интервью» или «🧭 Аудит резюме».",
        reply_markup=kb.main_menu(),
    )


@router.message(Command("audit"))
@router.message(F.text == kb.BTN_AUDIT)
async def cmd_career_audit(message: Message, state: FSMContext, account: dict) -> None:
    await state.clear()
    if not _has_paid_access(account):
        await message.answer("Глубокий аудит входит в Sprint за $4. Нажмите «💳 Sprint — $4» для тестовой активации.")
        return
    user = await repo.get_or_create_user(account["user_key"])
    resume = (user.get("resume_text") or "").strip()
    if not resume:
        await message.answer("Сначала добавьте резюме: «📄 Резюме».")
        return
    target = ", ".join((user.get("filters") or {}).get("keywords") or []) or "целевая роль по резюме"
    try:
        audit = await container.ai.career_audit(resume, target)
    except AIError:
        await message.answer("ИИ сейчас недоступен. Попробуйте позже.")
        return
    parts = ["🧭 <b>Аудит резюме</b>", f"Цель: {esc(target)}"]
    for title, key in (
        ("Сильные стороны", "strengths"),
        ("Пробелы в навыках", "missing_skills"),
        ("Что учить в первую очередь", "priority_plan"),
    ):
        parts += ["", f"<b>{title}</b>"] + [f"• {esc(item)}" for item in audit[key]]
    parts += ["", "<b>Вероятные вопросы интервью</b>"]
    question_types = {"technical": "Технический", "behavioral": "HR/поведенческий", "case": "Практический кейс"}
    parts += [
        f"• {question_types.get(item['type'], 'Вопрос')}: {esc(item['question'])} — акцент: {esc(item['focus'])}"
        for item in audit["interview_questions"]
    ]
    for part in split_message("\n".join(parts), 3500):
        await message.answer(part)


@router.message(Command("interview"))
@router.message(F.text == kb.BTN_INTERVIEW)
async def cmd_interview(message: Message, state: FSMContext, account: dict) -> None:
    await state.clear()
    user = await repo.get_or_create_user(account["user_key"])
    resume = (user.get("resume_text") or "").strip()
    if not resume:
        await message.answer("Сначала добавьте резюме: «📄 Резюме».")
        return
    active_session = await repo.get_interview_session(account["user_key"])
    if active_session:
        await state.set_state(InterviewStates.answer)
        await message.answer(
            f"Интервью уже запущено в одном из каналов.\n"
            f"Вопрос: {esc(active_session['current_question'])}\n\nНапишите ответ здесь или продолжите на сайте."
        )
        return
    paid = _has_paid_access(account)
    if not paid and user.get("interview_trial_used"):
        await message.answer("Бесплатный демо-вопрос уже использован. Sprint за $4 откроет интервью на 15 дней.")
        return
    target = ", ".join((user.get("filters") or {}).get("keywords") or []) or "собеседование по резюме"
    try:
        question = await container.ai.interview_question(resume, target)
    except AIError:
        await message.answer("ИИ сейчас недоступен. Попробуйте позже.")
        return
    if not paid and not await repo.claim_interview_trial(account["user_key"]):
        await message.answer("Бесплатный демо-вопрос уже использован. Sprint за $4 откроет интервью на 15 дней.")
        return
    session = {
        "target": target,
        "current_question": question["question"],
        "category": question["category"],
        "turns": [],
        "max_turns": 5 if paid else 1,
        "free_trial": not paid,
    }
    await repo.save_interview_session(account["user_key"], session)
    await state.set_state(InterviewStates.answer)
    note = "\nЭто бесплатный демо-вопрос." if not paid else ""
    await message.answer(f"🎙 <b>Вопрос интервью</b>{note}\n{esc(question['question'])}\n\nНапишите ответ.")


@router.message(InterviewStates.answer, F.text)
async def interview_answer(message: Message, state: FSMContext, account: dict) -> None:
    answer = message.text.strip()[:3000]
    if not answer:
        await message.answer("Напишите ответ текстом.")
        return
    session = await repo.get_interview_session(account["user_key"])
    if not session:
        await state.clear()
        await message.answer("Интервью завершено. Запустите новую тренировку командой /interview.")
        return
    user = await repo.get_or_create_user(account["user_key"])
    resume = user.get("resume_text") or ""
    try:
        result = await container.ai.evaluate_interview_answer(
            resume, session["target"], session["current_question"], answer
        )
    except AIError:
        await message.answer("ИИ сейчас недоступен. Ваш ответ не потерян — попробуйте ещё раз.")
        return
    session["turns"].append({"question": session["current_question"], "answer": answer, "score": result["score"]})
    done = len(session["turns"]) >= session["max_turns"]
    reply = (
        f"Оценка: <b>{result['score']}/100</b>\n{esc(result['feedback'])}\n\n"
        f"<b>Как усилить ответ:</b>\n{esc(result['stronger_answer'])}"
    )
    if done:
        avg = round(sum(turn["score"] for turn in session["turns"]) / len(session["turns"]))
        await repo.clear_interview_session(account["user_key"])
        await state.clear()
        await message.answer(f"{reply}\n\n<b>Итог сессии:</b> {avg}/100\nРекомендации: {esc(result['feedback'])}")
        if session["free_trial"]:
            await message.answer("Хотите продолжить? Sprint за $4 включает 15 дней интервью и аудита резюме.")
        return
    try:
        next_question = await container.ai.interview_question(resume, session["target"], session["turns"])
    except AIError:
        await repo.clear_interview_session(account["user_key"])
        await state.clear()
        await message.answer(f"{reply}\nИнтервью завершено: следующий вопрос сейчас недоступен. Запустите новую тренировку позже.")
        return
    session["current_question"] = next_question["question"]
    session["category"] = next_question["category"]
    await repo.save_interview_session(account["user_key"], session)
    await message.answer(f"{reply}\n\n<b>Следующий вопрос:</b>\n{esc(next_question['question'])}")


RESUME_EXISTS = (
    "📄 <b>Резюме уже сохранено</b>\n{label}\n\n"
    "Можно хранить только одно резюме. Чтобы добавить другое, сначала удалите это."
)
RESUME_EXISTS_SHORT = "⚠️ Резюме уже сохранено. Сначала удалите его через «📄 Резюме», потом можно добавить новое."


@router.message(Command("logout"))
@router.message(F.text == kb.BTN_LOGOUT)
async def cmd_logout(message: Message, state: FSMContext, account: dict) -> None:
    """Отвязывает этот Telegram от аккаунта. Сам аккаунт и его данные остаются, войти можно снова."""
    await state.clear()
    await accounts.unlink_telegram(message.from_user.id)
    await message.answer(
        f"🚪 Вы вышли из аккаунта <b>{esc(account.get('login') or account['email'])}</b>.\n"
        "Данные сохранены в аккаунте: войдите снова командой /login или на сайте.",
        reply_markup=ReplyKeyboardRemove(),
    )
    await message.answer(auth.AUTH_PROMPT, reply_markup=kb.auth_kb())


@router.message(Command("resume"))
@router.message(F.text == kb.BTN_RESUME)
async def cmd_resume(message: Message, state: FSMContext, account: dict) -> None:
    user = await repo.get_or_create_user(account["user_key"])
    if (user.get("resume_text") or "").strip():
        await state.clear()  # второе резюме добавить нельзя: показываем текущее с кнопками
        await message.answer(RESUME_EXISTS.format(label=_resume_label(user)), reply_markup=kb.resume_kb())
        return
    await state.set_state(ResumeStates.waiting)
    await message.answer("Пришлите резюме текстом или файлом (.pdf / .docx / .txt, до 5 МБ).\nОтмена: /cancel")


@router.message(Command("filters"))
@router.message(F.text == kb.BTN_FILTERS)
async def cmd_filters(message: Message, state: FSMContext, account: dict) -> None:
    await repo.get_or_create_user(account["user_key"])
    await state.set_state(FilterStates.keywords)
    await message.answer(
        "Шаг 1/5. Введите желаемые должности через запятую.\n"
        "Например: <i>Разнорабочий, Стажер Python</i>\nОтмена: /cancel"
    )


# ---------- резюме ----------
@router.message(ResumeStates.waiting, F.document)
async def resume_file(message: Message, state: FSMContext, bot: Bot, account: dict) -> None:
    doc = message.document
    if doc.file_size and doc.file_size > MAX_FILE_BYTES:
        await message.answer("Файл слишком большой (максимум 5 МБ).")
        return
    buf = io.BytesIO()
    await bot.download(doc, destination=buf)
    try:
        text = await container.resume_parser.parse(buf.getvalue(), doc.file_name or "")
    except ResumeParseError as e:
        await message.answer(f"⚠️ {esc(str(e))}")
        return
    name = " ".join((doc.file_name or "").split())[:120]
    await _save_resume_once(message, state, text, name, account)


@router.message(ResumeStates.waiting, F.text)
async def resume_text(message: Message, state: FSMContext, account: dict) -> None:
    try:
        text = container.resume_parser.normalize(message.text)
    except ResumeParseError:
        await message.answer("Слишком коротко. Опишите опыт, навыки и образование подробнее.")
        return
    await _save_resume_once(message, state, text[:MAX_RESUME_CHARS], "", account)


async def _save_resume_once(message: Message, state: FSMContext, text: str, name: str, account: dict) -> None:
    """Сохраняет резюме, только если его ещё нет (атомарно): второе добавить нельзя."""
    saved = await repo.set_resume_if_empty(account["user_key"], text, name)
    await state.clear()
    if not saved:
        await message.answer(RESUME_EXISTS_SHORT, reply_markup=kb.resume_kb())
        return
    await message.answer(f"✅ Резюме сохранено ({len(text)} символов). Теперь можно искать вакансии.")


@router.message(ResumeStates.waiting)
async def resume_other(message: Message) -> None:
    await message.answer("Пришлите текст или файл .pdf / .docx / .txt.")


# ---------- фильтры (FSM) ----------
@router.message(FilterStates.keywords, F.text)
async def filters_keywords(message: Message, state: FSMContext, account: dict) -> None:
    keywords = [k.strip() for k in message.text.split(",") if k.strip()][:10]
    if not keywords:
        await message.answer("Укажите хотя бы одну должность.")
        return
    await repo.update_filters(account["user_key"], keywords=keywords)
    await state.set_state(FilterStates.location)
    await message.answer(
        "Шаг 2/5. Выберите город или введите свой текстом:", reply_markup=kb.location_kb()
    )


async def _ask_employment(message: Message, state: FSMContext) -> None:
    await state.set_state(FilterStates.employment)
    await message.answer("Шаг 3/5. Выберите тип занятости:", reply_markup=kb.employment_kb())


async def _ask_schedule(message: Message, state: FSMContext) -> None:
    await state.set_state(FilterStates.schedule)
    await message.answer("Шаг 4/5. Выберите график и формат:", reply_markup=kb.schedule_kb())


async def _ask_experience(message: Message, state: FSMContext) -> None:
    await state.set_state(FilterStates.experience)
    await message.answer("Шаг 5/5. Нужны только вакансии без опыта?", reply_markup=kb.experience_kb())


@router.callback_query(FilterStates.location, F.data.startswith("loc:"))
async def filters_location_btn(cb: CallbackQuery, state: FSMContext, account: dict) -> None:
    value = kb.LOCATIONS.get(cb.data.split(":", 1)[1])
    if not value or not isinstance(cb.message, Message):
        await cb.answer()
        return
    await repo.update_filters(account["user_key"], location=value)
    await cb.answer()
    await _safe_edit(cb.message, f"📍 Локация: {esc(value)}")
    await _ask_employment(cb.message, state)


@router.message(FilterStates.location, F.text)
async def filters_location_text(message: Message, state: FSMContext, account: dict) -> None:
    await repo.update_filters(account["user_key"], location=message.text.strip()[:100])
    await _ask_employment(message, state)


@router.callback_query(FilterStates.employment, F.data.startswith("emp:"))
async def filters_employment(cb: CallbackQuery, state: FSMContext, account: dict) -> None:
    value = kb.EMPLOYMENT.get(cb.data.split(":", 1)[1])
    if not value or not isinstance(cb.message, Message):
        await cb.answer()
        return
    await repo.update_filters(account["user_key"], employment_type=value)
    await cb.answer()
    await _safe_edit(cb.message, f"✅ Тип занятости: {esc(value)}")
    await _ask_schedule(cb.message, state)


@router.callback_query(FilterStates.schedule, F.data.startswith("schedule:"))
async def filters_schedule(cb: CallbackQuery, state: FSMContext, account: dict) -> None:
    values = {"none": "", "full": "полный день", "part": "неполный день", "remote": "удалёнка", "hybrid": "гибрид"}
    value = values.get(cb.data.split(":", 1)[1])
    if value is None or not isinstance(cb.message, Message):
        await cb.answer()
        return
    await repo.update_filters(account["user_key"], schedule_type=value)
    await cb.answer()
    await _safe_edit(cb.message, f"✅ График: {esc(value or 'без ограничений')}")
    await _ask_experience(cb.message, state)


@router.callback_query(FilterStates.experience, F.data.startswith("experience:"))
async def filters_experience(cb: CallbackQuery, state: FSMContext, account: dict) -> None:
    value = cb.data.split(":", 1)[1]
    if value not in {"yes", "no"} or not isinstance(cb.message, Message):
        await cb.answer()
        return
    no_experience = value == "yes"
    await repo.update_filters(account["user_key"], no_experience=no_experience)
    await state.clear()
    await cb.answer("Сохранено")
    await _safe_edit(
        cb.message,
        f"✅ Фильтры сохранены. Без опыта: {'да' if no_experience else 'нет'}.\nТеперь жмите «🔍 Поиск вакансий».",
    )


# ---------- поиск и карточки ----------
def _score_bar(score: int) -> str:
    filled = round(score / 10)
    return "▓" * filled + "░" * (10 - filled)


def _score_icon(score: int) -> str:
    return "🟢" if score >= 70 else "🟡" if score >= 40 else "🔴"


def render_card(item: AnalysisItem) -> str:
    v, a = item.vacancy, item.analysis
    score = a["match_score"]
    missing = a.get("missing_skills") or []
    matched = a.get("matched_skills") or []
    lines = [
        f"<b>{esc(v['title'])}</b>",
        f"🏢 {esc(v.get('company') or '—')}",
        "",
        f"{_score_icon(score)} Match Score: <b>{score}%</b>  {_score_bar(score)}",
        "⚠️ <b>Не хватает:</b> " + esc(", ".join(missing)) if missing else "✅ Ключевые требования закрыты",
    ]
    if matched:
        lines += ["✅ <b>Уже подходит:</b> " + esc(", ".join(matched))]
    if v.get("url"):
        lines += ["", f'🔗 <a href="{esc(v["url"], quote=True)}">Открыть вакансию</a>']
    return "\n".join(lines)


@router.message(Command("search"))
@router.message(F.text == kb.BTN_SEARCH)
async def cmd_search(message: Message, state: FSMContext, account: dict) -> None:
    await state.clear()
    status = await message.answer("🤖 Начинаю: сначала ИИ прочитает ваше резюме…")

    async def on_plan(n_new: int, n_cached: int) -> None:
        if n_new:
            await _safe_edit(status, f"🤖 Анализирую вакансий: {n_new}. Карточки приходят по мере готовности…")
        elif n_cached:
            await _safe_edit(status, "Новых вакансий нет. Показываю ранее проанализированные (без затрат на ИИ).")

    async def on_stage(text: str) -> None:
        await _safe_edit(status, f"🤖 {esc(text)}")

    shown = failed = rejected = 0
    try:
        async for item in container.analysis.search(
            account["user_key"],
            on_plan=on_plan,
            on_stage=on_stage,
            per_source_limit=10 if _has_paid_access(account) else 5,
        ):
            if item.rejected:  # ИИ счёл вакансию неподходящей под резюме: не показываем
                rejected += 1
                continue
            if item.analysis is None:
                failed += 1
                continue
            await message.answer(
                render_card(item),
                reply_markup=kb.letter_kb(str(item.vacancy["_id"])),
                link_preview_options=NO_PREVIEW,
            )
            shown += 1
    except ProfileError as e:
        await _safe_edit(status, f"⚠️ {esc(str(e))}")
        return
    except SearchBusyError:
        await _safe_edit(status, "⏳ Предыдущий поиск ещё выполняется, подождите немного.")
        return
    except VacancySearchError as e:
        log.warning("Ошибка поиска реальных вакансий: %s", e)
        await _safe_edit(status, f"😕 Не удалось получить реальные вакансии: {esc(str(e))}")
        return
    except Exception:  # noqa: BLE001
        log.exception("Ошибка поиска")
        await _safe_edit(status, "😕 Не удалось получить реальные вакансии. Попробуйте позже.")
        return

    if shown:
        tail = f" (не удалось проанализировать: {failed})" if failed else ""
        await _safe_edit(status, f"✅ Готово: показано вакансий: {shown}{tail}.")
    elif failed:
        await _safe_edit(status, "😕 ИИ сейчас недоступен; реальные вакансии не удалось проанализировать.")
    elif rejected:
        await _safe_edit(
            status,
            f"Найдено реальных вакансий: {rejected}, но ни одна не подошла под резюме. "
            "Измените должности в «⚙️ Фильтры».",
        )
    else:
        await _safe_edit(
            status,
            "На доступных источниках не нашлось реальных вакансий по вашим фильтрам. "
            "Измените должность или город.",
        )


# ---------- резюме: просмотр и удаление (с подтверждением) ----------
@router.callback_query(F.data == "resume:view")
async def on_resume_view(cb: CallbackQuery, account: dict) -> None:
    if not isinstance(cb.message, Message):
        await cb.answer()
        return
    user = await repo.get_or_create_user(account["user_key"])
    text = (user.get("resume_text") or "").strip()
    if not text:
        await cb.answer("Резюме не добавлено.", show_alert=True)
        return
    await cb.answer()
    stem = (user.get("resume_name") or "").rsplit(".", 1)[0].strip() or "resume"
    await cb.message.answer_document(
        BufferedInputFile(text.encode("utf-8"), filename=f"{stem}.txt"),
        caption=f"📄 Текст вашего резюме ({len(text)} символов)",
    )


@router.callback_query(F.data == "resume:del")
async def on_resume_delete(cb: CallbackQuery) -> None:
    if not isinstance(cb.message, Message):
        await cb.answer()
        return
    await cb.answer()
    try:
        await cb.message.edit_text(
            "🗑 <b>Удалить резюме?</b>\nПосле удаления можно будет добавить одно новое.",
            reply_markup=kb.resume_delete_confirm_kb(),
        )
    except TelegramBadRequest:
        pass


@router.callback_query(F.data == "resume:del_no")
async def on_resume_delete_cancel(cb: CallbackQuery, account: dict) -> None:
    if not isinstance(cb.message, Message):
        await cb.answer()
        return
    user = await repo.get_or_create_user(account["user_key"])
    await cb.answer("Удаление отменено")
    try:
        if (user.get("resume_text") or "").strip():
            await cb.message.edit_text(RESUME_EXISTS.format(label=_resume_label(user)), reply_markup=kb.resume_kb())
        else:
            await cb.message.edit_text("Резюме не добавлено. Нажмите «📄 Резюме», чтобы добавить.")
    except TelegramBadRequest:
        pass


@router.callback_query(F.data == "resume:del_yes")
async def on_resume_delete_confirm(cb: CallbackQuery, account: dict) -> None:
    if not isinstance(cb.message, Message):
        await cb.answer()
        return
    await repo.clear_resume(account["user_key"])
    await cb.answer("Резюме удалено")
    try:
        await cb.message.edit_text("🗑 Резюме удалено. Нажмите «📄 Резюме», чтобы добавить новое.")
    except TelegramBadRequest:
        pass


# ---------- чат с ИИ (только о работе) ----------
CHAT_INTRO = (
    "💬 <b>Чат с ИИ о работе</b>\n"
    "Спрашивайте только о работе и карьере: вакансии, зарплаты, профессии, навыки, резюме, собеседования. "
    "ИИ учитывает ваше резюме.\n\n"
    "Например:\n• Какие вакансии с высокой зарплатой мне подходят?\n• Что добавить в резюме для Junior Python?\n\n"
    "Выход: «⬅️ Выйти из чата» или /cancel"
)


@router.message(Command("chat"))
@router.message(F.text == kb.BTN_CHAT)
async def cmd_chat(message: Message, state: FSMContext, account: dict) -> None:
    user = await repo.get_or_create_user(account["user_key"])
    if not (user.get("resume_text") or "").strip():
        await state.clear()
        await message.answer("ИИ отвечает с учётом вашего резюме. Сначала добавьте его: «📄 Резюме».")
        return
    await state.set_state(ChatStates.active)
    await message.answer(CHAT_INTRO, reply_markup=kb.chat_kb())


@router.message(F.text == kb.BTN_CHAT_EXIT)
async def chat_exit(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Вы вышли из чата.", reply_markup=kb.main_menu())


def render_chat_card(card: dict) -> str:
    lines = []
    lines += [f"<b>{esc(card['title'])}</b>", f"🏢 {esc(card.get('company') or '—')}"]
    if card.get("salary"):
        lines.append(f"💰 {esc(card['salary'])}")
    if card.get("match_score") is not None:
        lines.append(f"{_score_icon(card['match_score'])} Совпадение с резюме: <b>{card['match_score']}%</b>")
    if card.get("skills"):
        lines.append("🛠 " + esc(", ".join(card["skills"])))
    if card.get("url"):
        lines += ["", f'🔗 <a href="{esc(card["url"], quote=True)}">Открыть вакансию</a>']
    return "\n".join(lines)


@router.message(ChatStates.active, F.text)
async def chat_message(message: Message, account: dict) -> None:
    if auth._limited("chat", account["user_key"], 20, 600):
        await message.answer("Слишком много сообщений. Подождите несколько минут.")
        return
    try:
        await message.bot.send_chat_action(message.chat.id, "typing")
    except Exception:  # noqa: BLE001 — индикатор набора не критичен
        pass
    try:
        result = await container.chat.ask(
            account["user_key"], message.text, use_openrouter=not _has_paid_access(account)
        )
    except (ChatInputError, ProfileError) as e:
        await message.answer(f"⚠️ {esc(str(e))}")
        return
    except AIConfigurationError as e:
        log.error("Чат не настроен: %s", e)
        await message.answer(f"⚠️ {esc(str(e))}")
        return
    except AIError as e:
        log.warning("Чат: ИИ недоступен: %s", e)
        await message.answer("😕 ИИ сейчас недоступен. Попробуйте чуть позже.")
        return
    except Exception:  # noqa: BLE001
        log.exception("Ошибка чата")
        await message.answer("😕 Что-то пошло не так. Попробуйте позже.")
        return

    for part in split_message(esc(result.reply), 3500):
        await message.answer(part)
    if result.notice:
        await message.answer(f"ℹ️ {esc(result.notice)}")
    for card in result.vacancies:
        if card.get("is_demo"):
            continue
        await message.answer(
            render_chat_card(card),
            reply_markup=None,
            link_preview_options=NO_PREVIEW,
        )


@router.message(ChatStates.active)
async def chat_other(message: Message) -> None:
    await message.answer("В чате можно писать только текстом.")


# ---------- письмо по кнопке ----------
@router.callback_query(F.data.startswith("cl:"))
async def on_letter(cb: CallbackQuery, account: dict) -> None:
    if not isinstance(cb.message, Message):
        await cb.answer()
        return
    try:
        vacancy_id = ObjectId(cb.data.split(":", 1)[1])
    except InvalidId:
        await cb.answer()
        return

    found = await container.analysis.get_cover_letter(account["user_key"], vacancy_id)
    if not found:
        await cb.answer("Резюме изменилось или анализ устарел. Запустите поиск заново.", show_alert=True)
        return
    await cb.answer()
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
                vacancy["contacts"] = contacts
                await repo.update_vacancy_contacts(vacancy["_id"], contacts)
    await cb.message.answer(f"✉️ <b>Сопроводительное письмо</b>\n{esc(vacancy['title'])}, {esc(vacancy.get('company') or '')}")
    letter = analysis["generated_cover_letter"].replace(NAME_PLACEHOLDER, account.get("name") or NAME_PLACEHOLDER)
    for part in split_message(letter, 3000):
        await cb.message.answer(f"<pre>{esc(part)}</pre>")  # моноширинный блок: копируется одним нажатием
    if contacts.get("email"):
        await cb.message.answer(
            f"Отправьте письмо на email HR: <b>{esc(contacts['email'])}</b>."
        )
    vacancy["contacts"] = contacts
    application_markup = kb.apply_kb(vacancy, letter)
    if application_markup:
        await cb.message.answer(
            "Выберите способ отклика. Если контакта нет, скопируйте письмо выше и вставьте его на странице вакансии.",
            reply_markup=application_markup,
        )


# хэндлеры регистрации и входа подключаются в конце: они реагируют только на состояния AuthStates и auth:*
router.include_router(auth.router)
