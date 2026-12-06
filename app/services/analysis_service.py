import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

from bson import ObjectId

from app import repositories as repo
from app.config import settings
from app.services.ai_service import AIError, AIService
from app.services.scraper import VacancyScraper

log = logging.getLogger(__name__)


def _cap_per_source(vacancies: list[dict], limit: int) -> list[dict]:
    counts: dict[str, int] = {}
    capped = []
    for vacancy in vacancies:
        source = str(vacancy.get("source") or vacancy.get("source_id") or "unknown")
        source = source.partition("_")[0].casefold()
        if counts.get(source, 0) >= limit:
            continue
        counts[source] = counts.get(source, 0) + 1
        capped.append(vacancy)
    return capped


class ProfileError(Exception):
    """Профиль не готов к поиску (нет резюме / должностей)."""


class SearchBusyError(Exception):
    """У пользователя уже идёт поиск."""


@dataclass
class AnalysisItem:
    vacancy: dict
    analysis: dict | None        # None, если анализ не удался
    cached: bool = False         # True, если результат взят из analysis_logs без обращения к ИИ
    error: str | None = None
    rejected: bool = False       # вакансия найдена, но ИИ счёл её неподходящей под резюме: не показывать
    best_available: bool = False # True, если подходят только варианты ниже порога


@dataclass
class Ranking:
    ranked: list[dict]           # подходящие под резюме, лучшие первыми
    rejected: list[dict]         # отсеянные: оценка ниже порога
    scores: dict                 # {vacancy _id: оценка 0-100}
    screened: bool               # False, если ИИ не смог оценить (тогда отбор не применялся)


PlanCallback = Callable[[int, int], Awaitable[None]]
StageCallback = Callable[[str], Awaitable[None]]

STAGE_READING = "Читаю ваше резюме…"
STAGE_SEARCHING = "Ищу вакансии на доступных источниках…"
STAGE_MATCHING = "Подбираю подходящие под резюме…"


class AnalysisService:
    """Оркестратор: ИИ читает резюме -> вакансии из источников -> отбор -> подробный разбор."""

    def __init__(self, ai: AIService, scraper: VacancyScraper) -> None:
        self.ai = ai
        self.scraper = scraper
        self._sem = asyncio.Semaphore(settings.ai_concurrency)
        self._busy: set[int] = set()

    async def ensure_profile(self, user: dict, *, use_openrouter: bool = False) -> dict | None:
        """Шаг 1: ИИ читает резюме и составляет профиль кандидата. Читается один раз на версию резюме.

        None, если ИИ сейчас недоступен: тогда поиск и чат продолжат работать без профиля.
        """
        rhash = repo.resume_hash(user["resume_text"])
        if user.get("resume_profile") and user.get("resume_profile_hash") == rhash:
            return user["resume_profile"]
        try:
            if use_openrouter:
                profile = await self.ai.profile_resume(user["resume_text"], use_openrouter=True)
            else:
                profile = await self.ai.profile_resume(user["resume_text"])
        except AIError as e:
            log.warning("ИИ не смог прочитать резюме: %s", e)
            return None
        except Exception:  # noqa: BLE001
            log.exception("Неожиданная ошибка при чтении резюме")
            return None
        try:
            await repo.save_resume_profile(user["_id"], rhash, profile)
        except Exception:  # noqa: BLE001 — профиль не критичен, просто прочитаем заново в следующий раз
            log.exception("Не удалось сохранить профиль резюме")
        return profile

    async def rank_vacancies(
        self,
        profile: dict | None,
        user: dict,
        vacancies: list[dict],
        done: dict | None = None,
        *,
        use_openrouter: bool = False,
    ) -> Ranking:
        """Шаг 3: одним запросом оценивает найденные вакансии по резюме и оставляет подходящие."""
        done = done or {}
        scores: dict = {v["_id"]: done[v["_id"]]["match_score"] for v in vacancies if v["_id"] in done}
        unscored = [v for v in vacancies if v["_id"] not in done]
        screened = True
        if unscored:
            raw: dict[int, int] = {}
            try:
                if use_openrouter:
                    raw = await self.ai.screen_vacancies(
                        profile, user["resume_text"], unscored, use_openrouter=True
                    )
                else:
                    raw = await self.ai.screen_vacancies(profile, user["resume_text"], unscored)
            except AIError as e:
                log.warning("ИИ не смог отобрать вакансии: %s", e)
            except Exception:  # noqa: BLE001
                log.exception("Неожиданная ошибка отбора вакансий")
            if not raw:
                return Ranking(list(vacancies), [], scores, screened=False)  # без оценок сохраняем порядок источников
            for i, score in raw.items():
                scores[unscored[i]["_id"]] = score

        threshold = settings.min_match_score
        ranked, rejected = [], []
        for idx, v in enumerate(vacancies):
            score = scores.get(v["_id"])
            (rejected if score is not None and score < threshold else ranked).append((score, idx, v))
        # лучшие первыми; у вакансий, которые ИИ пропустил, оценки нет: они в конце и проверятся подробным разбором
        ranked.sort(key=lambda t: (t[0] is None, -(t[0] or 0), t[1]))
        return Ranking([v for *_, v in ranked], [v for *_, v in rejected], scores, screened)

    async def search(
        self,
        telegram_id: int,
        on_plan: PlanCallback | None = None,
        on_stage: StageCallback | None = None,
        *,
        per_source_limit: int | None = None,
    ) -> AsyncIterator[AnalysisItem]:
        """Асинхронно отдаёт результаты по мере готовности.

        Порядок: ИИ читает резюме -> поиск на доступных источниках -> отбор по резюме -> подробный разбор лучших.
        on_stage(text) сообщает, на каком этапе поиск. on_plan(n_to_analyze, n_from_cache) вызывается один раз
        до начала подробного разбора. Отсеянные вакансии приходят как AnalysisItem(rejected=True).
        Исключения: ProfileError, SearchBusyError, VacancySearchError.
        """
        if telegram_id in self._busy:
            raise SearchBusyError
        self._busy.add(telegram_id)
        tasks: list[asyncio.Task] = []

        async def stage(text: str) -> None:
            if on_stage:
                await on_stage(text)

        try:
            user = await repo.get_or_create_user(telegram_id)
            if not (user.get("resume_text") or "").strip():
                raise ProfileError("Сначала добавьте резюме: «📄 Резюме».")

            rhash = repo.resume_hash(user["resume_text"])
            await stage(STAGE_READING)
            profile = await self.ensure_profile(user)

            search_filters = {**repo.DEFAULT_FILTERS, **(user.get("filters") or {})}
            if not search_filters.get("keywords"):
                profile = profile or {}
                search_filters["keywords"] = (
                    profile.get("search_queries") or profile.get("roles") or []
                )
                if not search_filters["keywords"]:
                    raise ProfileError(
                        "Не удалось определить подходящие должности по резюме. "
                        "Укажите их в фильтрах и повторите поиск."
                    )

            await stage(STAGE_SEARCHING)
            if per_source_limit is None:
                vacancies = await self.scraper.search(search_filters)
            else:
                vacancies = await self.scraper.search(
                    search_filters,
                    per_source_limit=per_source_limit,
                )
            if per_source_limit is not None:
                vacancies = _cap_per_source(vacancies, per_source_limit)
            done = await repo.get_analyses_map(user["_id"], [v["_id"] for v in vacancies], rhash)

            await stage(STAGE_MATCHING)
            ranking = await self.rank_vacancies(profile, user, vacancies, done)

            limit = len(vacancies) if per_source_limit is not None else settings.max_vacancies_per_search
            best_available = not ranking.ranked and bool(ranking.rejected)
            if best_available:
                positions = {v["_id"]: index for index, v in enumerate(vacancies)}
                closest = sorted(
                    ranking.rejected,
                    key=lambda v: (-ranking.scores[v["_id"]], positions[v["_id"]]),
                )
                ranking.ranked = closest[:limit]
                ranking.rejected = closest[limit:]

            fresh = [v for v in ranking.ranked if v["_id"] not in done][:limit]
            cached = [] if fresh else [
                AnalysisItem(v, done[v["_id"]], cached=True, best_available=best_available)
                for v in ranking.ranked[:limit]
            ]

            if on_plan:
                await on_plan(len(fresh), len(cached))

            for v in ranking.rejected:
                yield AnalysisItem(v, None, rejected=True)
            for item in cached:
                yield item

            tasks = [asyncio.create_task(self._analyze_one(user, rhash, v)) for v in fresh]
            for fut in asyncio.as_completed(tasks):
                item = await fut
                if item.analysis and item.analysis["match_score"] < settings.min_match_score and not best_available:
                    item.rejected = True  # подробный разбор показал, что вакансия не подходит
                item.best_available = best_available
                yield item
        finally:
            for t in tasks:
                t.cancel()
            self._busy.discard(telegram_id)

    async def _analyze_one(self, user: dict, rhash: str, vacancy: dict) -> AnalysisItem:
        async with self._sem:
            try:
                result = await self.ai.analyze(user["resume_text"], vacancy)
            except AIError as e:
                log.error("Анализ вакансии %s не удался: %s", vacancy["source_id"], e)
                return AnalysisItem(vacancy, None, error=str(e))
            except Exception as e:  # noqa: BLE001
                log.exception("Неожиданная ошибка анализа %s", vacancy["source_id"])
                return AnalysisItem(vacancy, None, error=str(e))
        doc = await repo.save_analysis(
            user["_id"],
            vacancy["_id"],
            {
                "match_score": result["match_score"],
                "missing_skills": result["missing_skills"],
                "matched_skills": result.get("matched_skills") or [],
                "generated_cover_letter": result["cover_letter"],
                "resume_hash": rhash,
                "model": settings.openai_model,
            },
        )
        return AnalysisItem(vacancy, doc)

    async def get_cover_letter(self, telegram_id: int, vacancy_id: ObjectId) -> tuple[dict, dict] | None:
        """Готовое письмо из analysis_logs (без обращения к ИИ). None, если анализа нет или резюме сменилось."""
        user = await repo.get_or_create_user(telegram_id)
        vacancy = await repo.get_vacancy(vacancy_id)
        if not vacancy or not user.get("resume_text"):
            return None
        analysis = await repo.get_analysis(user["_id"], vacancy_id, repo.resume_hash(user["resume_text"]))
        return (vacancy, analysis) if analysis else None
