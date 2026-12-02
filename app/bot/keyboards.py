from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup, WebAppInfo
from urllib.parse import quote

from app.config import settings

BTN_SEARCH = "🔍 Поиск вакансий"
BTN_RESUME = "📄 Резюме"
BTN_FILTERS = "⚙️ Фильтры"
BTN_PROFILE = "👤 Профиль"
BTN_LOGOUT = "🚪 Выйти"
BTN_CHAT = "💬 Чат с ИИ"
BTN_CHAT_EXIT = "⬅️ Выйти из чата"
BTN_WEBAPP = "🌌 SmartAI"
BTN_BUY = "💳 Sprint — $4"
BTN_INTERVIEW = "🎙 Тренировка интервью"
BTN_AUDIT = "🧭 Аудит резюме"
MENU_BUTTONS = {BTN_SEARCH, BTN_RESUME, BTN_FILTERS, BTN_PROFILE, BTN_LOGOUT, BTN_CHAT, BTN_CHAT_EXIT, BTN_WEBAPP, BTN_BUY, BTN_INTERVIEW, BTN_AUDIT}

EMPLOYMENT = {"full": "полная", "part": "частичная", "intern": "стажировка"}
LOCATIONS = {"tashkent": "Ташкент", "uz": "Узбекистан"}


def main_menu() -> ReplyKeyboardMarkup:
    keyboard = []
    if settings.telegram_web_app_url:
        keyboard.append([KeyboardButton(text=BTN_WEBAPP)])
    keyboard.extend([
        [KeyboardButton(text=BTN_SEARCH)],
        [KeyboardButton(text=BTN_RESUME), KeyboardButton(text=BTN_FILTERS)],
        [KeyboardButton(text=BTN_CHAT), KeyboardButton(text=BTN_PROFILE)],
        [KeyboardButton(text=BTN_INTERVIEW), KeyboardButton(text=BTN_AUDIT)],
        [KeyboardButton(text=BTN_BUY)],
        [KeyboardButton(text=BTN_LOGOUT)],
    ])
    return ReplyKeyboardMarkup(
        keyboard=keyboard,
        resize_keyboard=True,
    )


def web_app_kb() -> InlineKeyboardMarkup | None:
    if not settings.telegram_web_app_url:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="🌌 Открыть SmartAI",
            web_app=WebAppInfo(url=settings.telegram_web_app_url),
        )
    ]])


def chat_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_CHAT_EXIT)]],
        resize_keyboard=True,
        input_field_placeholder="Вопрос о работе или карьере",
    )


def location_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📍 Ташкент", callback_data="loc:tashkent"),
                InlineKeyboardButton(text="🇺🇿 Весь Узбекистан", callback_data="loc:uz"),
            ]
        ]
    )


def employment_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=label.capitalize(), callback_data=f"emp:{code}")] for code, label in EMPLOYMENT.items()]
    )


def schedule_kb() -> InlineKeyboardMarkup:
    options = [
        ("Без ограничений", "none"), ("Полный день", "full"), ("Неполный день", "part"),
        ("Удалёнка", "remote"), ("Гибрид", "hybrid"),
    ]
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=label, callback_data=f"schedule:{code}")] for label, code in options]
    )


def experience_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Да, без опыта", callback_data="experience:yes"),
        InlineKeyboardButton(text="Любой опыт", callback_data="experience:no"),
    ]])


def letter_kb(vacancy_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="📄 Сгенерировать сопроводительное письмо", callback_data=f"cl:{vacancy_id}")]]
    )


def apply_kb(vacancy: dict, letter: str) -> InlineKeyboardMarkup | None:
    contacts = vacancy.get("contacts") or {}
    buttons = []
    if contacts.get("telegram"):
        buttons.append(InlineKeyboardButton(
            text="Написать HR в Telegram",
            url=f"https://t.me/{quote(contacts['telegram'], safe='')}?text={quote(letter, safe='')}",
        ))
    if vacancy.get("url"):
        buttons.append(InlineKeyboardButton(
            text="Исходная вакансия" if buttons else "Перейти к вакансии и вставить отклик",
            url=vacancy["url"],
        ))
    return InlineKeyboardMarkup(inline_keyboard=[[button] for button in buttons]) if buttons else None


def resume_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="👁 Посмотреть файл", callback_data="resume:view"),
                InlineKeyboardButton(text="🗑 Удалить файл", callback_data="resume:del"),
            ]
        ]
    )


def resume_delete_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Да, удалить", callback_data="resume:del_yes"),
                InlineKeyboardButton(text="↩️ Отмена", callback_data="resume:del_no"),
            ]
        ]
    )


def auth_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📝 Создать аккаунт", callback_data="auth:register"),
                InlineKeyboardButton(text="🔑 Войти", callback_data="auth:login"),
            ]
        ]
    )


def skip_name_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Пропустить", callback_data="auth:skip_name")]]
    )
