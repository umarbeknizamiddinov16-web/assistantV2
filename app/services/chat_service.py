"""Чат с ИИ строго о работе и карьере.

ИИ получает резюме и профиль кандидата, отвечает по теме и, если пользователь хочет увидеть вакансии,
сообщает термины для поиска. Вакансии ищутся на доступных источниках, сверяются с резюме, и показываются
только подходящие. Вопросы не по теме получают фиксированный отказ: текст модели для них не используется.
"""
import logging
from dataclasses import dataclass, field

from app import repositories as repo
from app.language import localized
from app.services.ai_service import OFF_TOPIC_REPLY, AIService
from app.services.analysis_service import AnalysisService, ProfileError
from app.services.scraper import VacancyScraper, VacancySearchError
from app.utils import format_salary

log = logging.getLogger(__name__)

MAX_MESSAGE = 500   # символов в одном сообщении пользователя
MAX_CARDS = 5       # вакансий в одном ответе


class ChatInputError(Exception):
    """Сообщение пользователя не принято (пустое или слишком длинное)."""


@dataclass
class ChatResult:
    reply: str
    vacancies: list[dict] = field(default_factory=list)
    off_topic: bool = False
    notice: str = ""


def _card(vacancy: dict, score: int | None) -> dict:
    return {
        "id": str(vacancy["_id"]),
        "title": vacancy.get("title") or "",
        "company": vacancy.get("company") or "",
        "url": vacancy.get("url") or "",
        "skills": (vacancy.get("skills") or [])[:6],
        "salary": format_salary(vacancy.get("salary")),
        "match_score": score,
    }


class ChatService:
    def __init__(self, ai: AIService, scraper: VacancyScraper, analysis: AnalysisService) -> None:
        self.ai = ai
        self.scraper = scraper
        self.analysis = analysis

    async def ask(
        self, user_key: int, text: str, *, use_openrouter: bool = True, session_id: str | None = None
    ) -> ChatResult:
        return await self._ask(
            user_key, text, use_openrouter=use_openrouter, allow_no_resume=False,
            session_id=session_id, language="ru",
        )

    async def ask_web(
        self,
        user_key: int,
        text: str,
        *,
        use_openrouter: bool = True,
        session_id: str | None = None,
        previous_exchange: list[dict] | None = None,
        language: str = "ru",
    ) -> ChatResult:
        return await self._ask(
            user_key,
            text,
            use_openrouter=use_openrouter,
            allow_no_resume=True,
            session_id=session_id,
            previous_exchange=previous_exchange,
            language=language,
        )

    async def _ask(
        self,
        user_key: int,
        text: str,
        *,
        use_openrouter: bool,
        allow_no_resume: bool,
        session_id: str | None,
        previous_exchange: list[dict] | None = None,
        language: str = "ru",
    ) -> ChatResult:
        """Исключения: ChatInputError, ProfileError (нет резюме), AIError (ИИ недоступен)."""
        text = " ".join((text or "").split())
        if not text:
            raise ChatInputError("Напишите вопрос.")
        if len(text) > MAX_MESSAGE:
            raise ChatInputError(f"Слишком длинное сообщение: не больше {MAX_MESSAGE} символов.")

        user = await repo.get_or_create_user(user_key)
        resume = (user.get("resume_text") or "").strip()
        if not resume and not allow_no_resume:
            raise ProfileError("Сначала добавьте резюме: ИИ отвечает с учётом вашего резюме.")

        profile = await self.analysis.ensure_profile(user, use_openrouter=use_openrouter) if resume else None
        history = [
            {"role": m.get("role"), "text": m.get("text", "")}
            for m in await repo.get_chat_history(user["_id"], 8, session_id=session_id)
        ]
        if previous_exchange and len(history) >= 2:
            history = history[:-2]
        answer = await self.ai.chat(
            profile,
            resume,
            history,
            text,
            use_openrouter=use_openrouter,
            language=language,
        )

        if not answer["on_topic"]:
            refusal = localized(
                language,
                OFF_TOPIC_REPLY,
                "Men faqat ish va kasbga oid savollarga javob beraman: vakansiyalar, maosh, kasblar, "
                "ko‘nikmalar, rezyume, motivatsion xat va suhbatlar. Shu mavzulardan birida savol bering.",
            )
            if previous_exchange:
                raise ChatInputError(
                    f"{refusal} "
                    + localized(
                        language,
                        "Последний обмен оставлен без изменений.",
                        "Oxirgi yozishma o‘zgarishsiz qoldirildi.",
                    )
                )
            # текст отказа наш, а не модели; сам вопрос в историю не попадает и контекст не засоряет
            return ChatResult(refusal, off_topic=True)

        reply = answer["reply"]
        cards: list[dict] = []
        notice = ""
        if answer["search"]:
            if resume:
                cards, notice = await self._find_vacancies(
                    user, profile, answer["search"], use_openrouter=use_openrouter, language=language
                )
            else:
                notice = localized(
                    language,
                    "Добавьте резюме, чтобы подобрать вакансии и оценить совпадение с вашим опытом.",
                    "Vakansiyalarni topish va tajribangizga mosligini baholash uchun rezyume qo‘shing.",
                )
            if not reply:
                reply = (
                    localized(language, "Вот что нашёл по вашему запросу.", "So‘rovingiz bo‘yicha topilganlar:")
                    if cards
                    else localized(
                        language,
                        "Добавьте резюме, чтобы подобрать вакансии по вашему опыту.",
                        "Tajribangizga mos vakansiyalarni topish uchun rezyume qo‘shing.",
                    )
                    if not resume
                    else localized(
                        language,
                        "Подходящих вакансий по запросу не нашёл.",
                        "So‘rov bo‘yicha mos vakansiyalar topilmadi.",
                    )
                )

        messages = [
            {"role": "user", "text": text, "mode": "text"},
            {"role": "assistant", "text": reply, "vacancies": cards, "notice": notice, "mode": "text"},
        ]
        if previous_exchange:
            replaced = await repo.replace_last_chat_exchange(
                user["_id"], session_id, previous_exchange, messages
            )
            if not replaced:
                raise ChatInputError("Чат изменился. Обновите историю и повторите действие.")
        else:
            await repo.add_chat_messages(user["_id"], messages, session_id=session_id)
        return ChatResult(reply, cards, notice=notice)

    async def _find_vacancies(
        self, user: dict, profile: dict | None, search: dict, *, use_openrouter: bool, language: str = "ru"
    ) -> tuple[list[dict], str]:
        filters = user.get("filters") or {}
        terms = search["terms"] or (profile or {}).get("search_queries") or filters.get("keywords") or []
        if not terms:
            return [], localized(
                language,
                "Не понял, какие вакансии искать. Назовите должность или технологию.",
                "Qaysi vakansiyalarni qidirishni tushunmadim. Lavozim yoki texnologiyani ayting.",
            )

        query = {
            "keywords": terms,
            "location": filters.get("location"),
            "employment_type": filters.get("employment_type"),
            "high_salary": bool(search.get("high_salary")),
        }
        try:
            vacancies = await self.scraper.search(query)
        except VacancySearchError as e:
            log.warning("Чат: поиск реальных вакансий недоступен: %s", e)
            return [], localized(
                language,
                f"Не удалось получить реальные вакансии: {e}",
                f"Haqiqiy vakansiyalarni olib bo‘lmadi: {e}",
            )
        except Exception:  # noqa: BLE001
            log.exception("Чат: ошибка поиска вакансий")
            return [], localized(
                language,
                "Не удалось получить реальные вакансии. Попробуйте позже.",
                "Haqiqiy vakansiyalarni olib bo‘lmadi. Keyinroq urinib ko‘ring.",
            )

        if not vacancies:
            return [], localized(
                language,
                "На доступных источниках по этим терминам реальных вакансий не нашлось.",
                "Mavjud manbalarda bu so‘zlar bo‘yicha haqiqiy vakansiyalar topilmadi.",
            )

        ranking = await self.analysis.rank_vacancies(profile, user, vacancies, use_openrouter=use_openrouter)
        fit = {v["_id"] for v in ranking.ranked}
        if query["high_salary"]:
            picked = [v for v in vacancies if v["_id"] in fit]
        else:
            picked = ranking.ranked
        cards = [_card(v, ranking.scores.get(v["_id"])) for v in picked[:MAX_CARDS]]

        if not ranking.screened:
            return cards, localized(
                language,
                "Не удалось сверить вакансии с резюме: показаны найденные по вашим терминам.",
                "Vakansiyalarni rezyume bilan solishtirib bo‘lmadi: so‘rovingiz bo‘yicha topilganlari ko‘rsatildi.",
            )
        if not cards:
            return [], localized(
                language,
                "Вакансии нашлись, но ни одна не подходит под ваше резюме.",
                "Vakansiyalar topildi, ammo hech biri rezyumengizga mos kelmadi.",
            )
        return cards, ""

    async def history(self, user_key: int, session_id: str | None = None) -> list[dict]:
        user = await repo.get_or_create_user(user_key)
        docs = await repo.get_chat_history(user["_id"], 30, session_id=session_id)
        return [
            {
                "id": str(m.get("_id")) if m.get("_id") else None,
                "role": m.get("role"),
                "text": m.get("text", ""),
                "mode": "voice" if m.get("mode") == "voice" else "text",
                "created_at": m.get("created_at"),
                "vacancies": [
                    vacancy for vacancy in m.get("vacancies") or []
                    if not vacancy.get("is_demo")
                ],
                "notice": m.get("notice") or "",
            }
            for m in docs
        ]

    async def clear(self, user_key: int) -> None:
        user = await repo.get_or_create_user(user_key)
        await repo.clear_chat(user["_id"])
