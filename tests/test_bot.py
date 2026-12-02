import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

from aiogram.types import CallbackQuery, Message

from app import container
from app import repositories as repo
from app.bot import handlers
from app.services.ai_service import AIError
from app.services.analysis_service import AnalysisItem, ProfileError
from app.services.chat_service import ChatInputError, ChatResult
from app.services.scraper import VacancySearchError


ACC = {"user_key": 7, "login": "ann", "name": "Анна", "email": "a@b.co"}


def run(coro):
    return asyncio.run(coro)


def make_message(text="", user_id=7):
    m = MagicMock(spec=Message)
    m.text = text
    m.from_user = MagicMock(id=user_id)
    m.sent = []
    m.statuses = []

    async def answer(body, **kwargs):
        m.sent.append((body, kwargs))
        status = MagicMock(spec=Message)
        status.edit_text = AsyncMock()
        status.edits = status.edit_text
        m.statuses.append(status)
        return status

    m.answer = answer
    m.answer_document = AsyncMock()
    m.edit_text = AsyncMock()
    return m


def make_callback(data, user_id=7):
    cb = MagicMock(spec=CallbackQuery)
    cb.data = data
    cb.from_user = MagicMock(id=user_id)
    cb.message = make_message(user_id=user_id)
    cb.answer = AsyncMock()
    return cb


def make_state():
    state = MagicMock()
    state.clear = AsyncMock()
    state.set_state = AsyncMock()
    return state


class Store:
    """Подмена репозитория в памяти."""

    def __init__(self, monkeypatch, resume=""):
        self.user = {"_id": 1, "resume_text": resume, "resume_name": "cv.pdf" if resume else "",
                     "filters": {"keywords": ["Python"], "location": "Ташкент", "employment_type": "полная"}}

        async def get_or_create_user(_uid):
            return self.user

        async def set_resume_if_empty(_uid, text, name=""):
            if self.user["resume_text"]:
                return False
            self.user["resume_text"], self.user["resume_name"] = text, name
            return True

        async def clear_resume(_uid):
            self.user["resume_text"], self.user["resume_name"] = "", ""

        monkeypatch.setattr(repo, "get_or_create_user", get_or_create_user)
        monkeypatch.setattr(repo, "set_resume_if_empty", set_resume_if_empty)
        monkeypatch.setattr(repo, "clear_resume", clear_resume)


# ---------- поиск: только реальные вакансии ----------
def search_with(monkeypatch, gen):
    monkeypatch.setattr(container.analysis, "search", gen)


def test_search_reports_source_error_without_fabricating_jobs(monkeypatch):
    async def blocked(_uid, on_plan=None, on_stage=None, *, per_source_limit=None):
        raise VacancySearchError("Параметры поиска некорректны.")
        yield  # pragma: no cover

    search_with(monkeypatch, blocked)
    m = make_message()
    run(handlers.cmd_search(m, make_state(), ACC))
    assert len(m.sent) == 1
    status = "\n".join(call.args[0] for call in m.statuses[0].edit_text.await_args_list)
    assert "реальные вакансии" in status and "Параметры поиска" in status


def test_search_reports_when_no_jobs_found(monkeypatch):
    async def empty(_uid, on_plan=None, on_stage=None, *, per_source_limit=None):
        return
        yield  # pragma: no cover

    search_with(monkeypatch, empty)
    m = make_message()
    run(handlers.cmd_search(m, make_state(), ACC))
    status = "\n".join(call.args[0] for call in m.statuses[0].edit_text.await_args_list)
    assert "реальных вакансий" in status
    assert len(m.sent) == 1


def test_search_reports_when_ai_fails_for_all(monkeypatch):
    async def failing(_uid, on_plan=None, on_stage=None, *, per_source_limit=None):
        yield AnalysisItem({"_id": 1, "title": "x"}, None, error="boom")

    search_with(monkeypatch, failing)
    m = make_message()
    run(handlers.cmd_search(m, make_state(), ACC))
    status = "\n".join(call.args[0] for call in m.statuses[0].edit_text.await_args_list)
    assert "ИИ сейчас недоступен" in status
    assert len(m.sent) == 1


def test_search_reports_unexpected_error_without_fabricating_jobs(monkeypatch):
    async def broken(_uid, on_plan=None, on_stage=None):
        raise RuntimeError("db down")
        yield  # pragma: no cover

    search_with(monkeypatch, broken)
    m = make_message()
    run(handlers.cmd_search(m, make_state(), ACC))
    status = "\n".join(call.args[0] for call in m.statuses[0].edit_text.await_args_list)
    assert "реальные вакансии" in status
    assert len(m.sent) == 1


def test_search_without_resume_shows_warning(monkeypatch):
    async def no_profile(_uid, on_plan=None, on_stage=None, *, per_source_limit=None):
        raise ProfileError("Сначала добавьте резюме")
        yield  # pragma: no cover

    search_with(monkeypatch, no_profile)
    m = make_message()
    run(handlers.cmd_search(m, make_state(), ACC))
    assert "Сначала добавьте резюме" in m.statuses[0].edit_text.await_args.args[0]


# ---------- одно резюме ----------
def test_resume_command_blocks_second_resume(monkeypatch):
    Store(monkeypatch, resume="Опыт Python. " * 10)
    m, state = make_message(), make_state()
    run(handlers.cmd_resume(m, state, ACC))
    assert "уже сохранено" in m.sent[0][0] and m.sent[0][1]["reply_markup"] is not None
    state.set_state.assert_not_awaited()


def test_resume_command_asks_for_resume_when_empty(monkeypatch):
    Store(monkeypatch)
    m, state = make_message(), make_state()
    run(handlers.cmd_resume(m, state, ACC))
    state.set_state.assert_awaited_once()
    assert "Пришлите резюме" in m.sent[0][0]


def test_resume_text_saves_once_and_second_is_rejected(monkeypatch):
    store = Store(monkeypatch)
    first = make_message("Опыт Python и SQL. " * 10)
    run(handlers.resume_text(first, make_state(), ACC))
    assert "сохранено" in first.sent[0][0] and store.user["resume_text"]

    original = store.user["resume_text"]
    second = make_message("Совсем другое резюме. " * 10)
    run(handlers.resume_text(second, make_state(), ACC))
    assert "Сначала удалите" in second.sent[0][0]
    assert store.user["resume_text"] == original


def test_resume_view_sends_text_as_file(monkeypatch):
    Store(monkeypatch, resume="Текст резюме. " * 10)
    cb = make_callback("resume:view")
    run(handlers.on_resume_view(cb, ACC))
    cb.message.answer_document.assert_awaited_once()
    doc = cb.message.answer_document.await_args.args[0]
    assert doc.filename == "cv.txt"


def test_resume_delete_requires_confirmation(monkeypatch):
    store = Store(monkeypatch, resume="Текст резюме. " * 10)
    ask = make_callback("resume:del")
    run(handlers.on_resume_delete(ask))
    assert store.user["resume_text"], "до подтверждения резюме не удаляется"
    assert "Удалить резюме?" in ask.message.edit_text.await_args.args[0]

    cancel = make_callback("resume:del_no")
    run(handlers.on_resume_delete_cancel(cancel, ACC))
    assert store.user["resume_text"]

    yes = make_callback("resume:del_yes")
    run(handlers.on_resume_delete_confirm(yes, ACC))
    assert store.user["resume_text"] == ""

    m = make_message("Новое резюме. " * 10)
    run(handlers.resume_text(m, make_state(), ACC))
    assert "сохранено" in m.sent[0][0] and store.user["resume_text"]


# ---------- этапы поиска: сначала резюме ----------
def test_search_shows_stages_and_no_fake_jobs_when_nothing_fits(monkeypatch):
    async def staged(_uid, on_plan=None, on_stage=None, *, per_source_limit=None):
        await on_stage("Читаю ваше резюме…")
        await on_stage("Подбираю подходящие под резюме…")
        await on_plan(0, 0)
        yield AnalysisItem({"_id": 1, "title": "Повар"}, None, rejected=True)
        yield AnalysisItem({"_id": 2, "title": "Курьер"}, None, rejected=True)

    search_with(monkeypatch, staged)
    m = make_message()
    run(handlers.cmd_search(m, make_state(), ACC))
    assert "прочитает ваше резюме" in m.sent[0][0]                      # пользователь сразу видит, с чего начинается поиск
    edits = [c.args[0] for c in m.statuses[0].edit_text.await_args_list]
    assert any("Читаю ваше резюме" in e for e in edits) and any("Подбираю подходящие" in e for e in edits)
    assert edits.index(next(e for e in edits if "Читаю" in e)) < edits.index(next(e for e in edits if "Подбираю" in e))
    assert any("ни одна не подошла под резюме" in e for e in edits)
    assert len(m.sent) == 1
    assert not any("Повар" in body for body, _ in m.sent)               # неподходящие вакансии не показываются


# ---------- чат с ИИ ----------
from app.bot import auth, keyboards as kb  # noqa: E402
from app.bot.states import ChatStates  # noqa: E402


def test_main_menu_includes_configured_telegram_web_app(monkeypatch):
    monkeypatch.setattr(kb.settings, "telegram_web_app_url", "https://smartai.example/")
    menu = kb.main_menu()
    app_button = next(button for row in menu.keyboard for button in row if button.text == kb.BTN_WEBAPP)
    assert app_button.web_app is None
    inline_button = kb.web_app_kb().inline_keyboard[0][0]
    assert inline_button.text == "🌌 Открыть SmartAI"
    assert inline_button.web_app.url == "https://smartai.example/"

    monkeypatch.setattr(kb.settings, "telegram_web_app_url", "")
    assert all(button.text != kb.BTN_WEBAPP for row in kb.main_menu().keyboard for button in row)
    assert kb.web_app_kb() is None


def test_mini_app_handler_sends_inline_button_or_reports_missing_url(monkeypatch):
    message = make_message(kb.BTN_WEBAPP)
    state = make_state()

    monkeypatch.setattr(kb.settings, "telegram_web_app_url", "https://smartai.example/")
    run(handlers.cmd_open_mini_app(message, state))
    assert message.sent[0][1]["reply_markup"].inline_keyboard[0][0].web_app.url == "https://smartai.example/"
    state.clear.assert_awaited_once()

    message = make_message(kb.BTN_WEBAPP)
    monkeypatch.setattr(kb.settings, "telegram_web_app_url", "")
    run(handlers.cmd_open_mini_app(message, make_state()))
    assert "не настроен" in message.sent[0][0]
    assert "reply_markup" not in message.sent[0][1]


CARD = {"id": "abc", "title": "Python Backend", "company": "Acme", "url": "https://hh.uz/1", "skills": ["Python", "SQL"],
        "salary": "1\u00a0000–2\u00a0000 UZS", "match_score": 85, "is_demo": False}


def fake_chat(monkeypatch, result=None, error=None):
    asked = []

    async def ask(uid, text, *, use_openrouter=True):
        asked.append((uid, text, use_openrouter))
        if error:
            raise error
        return result

    monkeypatch.setattr(container.chat, "ask", ask)
    return asked


def test_chat_requires_resume_then_opens(monkeypatch):
    Store(monkeypatch)                                              # резюме нет
    m, state = make_message(), make_state()
    run(handlers.cmd_chat(m, state, ACC))
    state.set_state.assert_not_awaited()
    assert "Сначала добавьте" in m.sent[0][0]

    Store(monkeypatch, resume="Python, SQL. " * 10)
    m, state = make_message(), make_state()
    run(handlers.cmd_chat(m, state, ACC))
    state.set_state.assert_awaited_once_with(ChatStates.active)
    body, kw = m.sent[0]
    assert "только о работе и карьере" in body and kw["reply_markup"].keyboard[0][0].text == kb.BTN_CHAT_EXIT


def test_chat_message_sends_reply_notice_and_vacancy_cards(monkeypatch):
    asked = fake_chat(monkeypatch, ChatResult("Подойдёт Python.", [CARD, {**CARD, "id": "demo-qa", "is_demo": True, "url": "", "salary": "", "match_score": None}], notice="Не удалось сверить."))
    m = make_message("Какие вакансии с высокой зарплатой?")
    run(handlers.chat_message(m, ACC))
    assert asked == [(7, "Какие вакансии с высокой зарплатой?", True)]
    bodies = [b for b, _ in m.sent]
    assert bodies[0] == "Подойдёт Python." and "Не удалось сверить" in bodies[1]
    real = m.sent[2]
    assert "Python Backend" in real[0] and "1\u00a0000–2\u00a0000 UZS" in real[0] and "85%" in real[0] and "https://hh.uz/1" in real[0]
    assert real[1]["reply_markup"] is None
    assert len(m.sent) == 3 and not any("ДЕМО" in body for body, _ in m.sent)


def test_paid_chat_uses_openai_provider_in_bot(monkeypatch):
    asked = fake_chat(monkeypatch, ChatResult("Ответ"))
    account = {
        **ACC,
        "subscription_expires_at": datetime.now(timezone.utc) + timedelta(days=1),
    }
    run(handlers.chat_message(make_message("Вопрос"), account))
    assert asked == [(7, "Вопрос", False)]


def test_chat_off_topic_sends_only_the_refusal(monkeypatch):
    from app.services.ai_service import OFF_TOPIC_REPLY
    fake_chat(monkeypatch, ChatResult(OFF_TOPIC_REPLY, off_topic=True))
    m = make_message("Расскажи анекдот")
    run(handlers.chat_message(m, ACC))
    assert len(m.sent) == 1 and "только на вопросы о работе и карьере" in m.sent[0][0]


def test_chat_errors_get_short_messages(monkeypatch):
    for error, expected in ((ChatInputError("Слишком длинное сообщение: не больше 500 символов."), "не больше 500"),
                            (ProfileError("Сначала добавьте резюме."), "добавьте резюме"),
                            (AIError("лимит"), "ИИ сейчас недоступен"), (RuntimeError("boom"), "Что-то пошло не так")):
        fake_chat(monkeypatch, error=error)
        m = make_message("вопрос")
        run(handlers.chat_message(m, ACC))
        assert expected in m.sent[0][0] and "boom" not in m.sent[0][0] and "лимит" not in m.sent[0][0]


def test_chat_message_rate_limit(monkeypatch):
    auth._hits.clear()
    asked = fake_chat(monkeypatch, ChatResult("ок"))
    last = None
    for _ in range(22):
        last = make_message("вопрос")
        run(handlers.chat_message(last, ACC))
    assert len(asked) == 20 and "Слишком много сообщений" in last.sent[0][0]
    auth._hits.clear()


def test_chat_exit_returns_main_menu():
    m, state = make_message(kb.BTN_CHAT_EXIT), make_state()
    run(handlers.chat_exit(m, state))
    state.clear.assert_awaited_once()
    assert m.sent[0][1]["reply_markup"].keyboard[0][0].text == kb.BTN_SEARCH
    assert kb.BTN_CHAT in [b.text for row in m.sent[0][1]["reply_markup"].keyboard for b in row]


def test_chat_buttons_are_menu_buttons_so_guests_are_blocked():
    assert kb.BTN_CHAT in kb.MENU_BUTTONS and kb.BTN_CHAT_EXIT in kb.MENU_BUTTONS
