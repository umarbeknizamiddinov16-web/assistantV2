"""ИИ читает резюме до поиска, отбирает вакансии по резюме, чат отвечает строго по теме работы."""
import asyncio

import httpx
import pytest
from bson import ObjectId
from mongomock_motor import AsyncMongoMockClient

from app import repositories as repo
from app.config import settings as app_settings
from app.db import mongo
from app.language import language_instruction
from app.services import analysis_service as svc
from app.services import chat_service as chat_mod
from app.services.ai_service import (
    CHAT_PROMPT, INTERVIEW_PROMPT, OFF_TOPIC_REPLY, PROFILE_PROMPT, SCREEN_PROMPT,
    AIConfigurationError, AIError, AIService,
    validate_career_audit, validate_chat, validate_interview_feedback, validate_interview_question,
    validate_profile, validate_screen,
)
from app.services.scraper import VacancySearchError

PROFILE = {"summary": "Junior Python-разработчик, FastAPI и PostgreSQL.", "level": "junior",
           "roles": ["Python-разработчик"], "skills": ["Python", "FastAPI"], "search_queries": ["Python junior"]}
RESUME = "Python, FastAPI, PostgreSQL, pytest. " * 8


def run(coro):
    return asyncio.run(coro)


def test_ai_service_calls_official_openai_endpoint_with_openai_auth():
    service = AIService()
    asyncio.run(service._client.aclose())
    requests = []

    async def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    service._client = httpx.AsyncClient(
        base_url="https://api.openai.com/v1/",
        headers={"Authorization": "Bearer test"},
        transport=httpx.MockTransport(handler),
    )
    try:
        assert run(service._complete("gpt-4o-mini", "hello")) == "ok"
    finally:
        run(service.aclose())

    assert str(requests[0].url) == "https://api.openai.com/v1/chat/completions"
    assert requests[0].headers["Authorization"] == "Bearer test"


def test_ai_service_calls_openrouter_endpoint_with_openrouter_auth(monkeypatch):
    monkeypatch.setattr(app_settings, "openrouter_api_key", "test-openrouter-key")
    service = AIService()
    requests = []

    async def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    service._openrouter_client = httpx.AsyncClient(
        base_url="https://openrouter.ai/api/v1/",
        headers={"Authorization": "Bearer test-openrouter-key"},
        transport=httpx.MockTransport(handler),
    )

    async def complete():
        try:
            return await service._complete("openrouter/free", "hello", use_openrouter=True)
        finally:
            await service.aclose()

    assert run(complete()) == "ok"
    assert str(requests[0].url) == "https://openrouter.ai/api/v1/chat/completions"
    assert requests[0].headers["Authorization"] == "Bearer test-openrouter-key"


def test_ai_chat_selects_provider_model_and_reports_missing_openrouter_key(monkeypatch):
    monkeypatch.setattr(app_settings, "openrouter_api_key", "test-openrouter-key")
    monkeypatch.setattr(app_settings, "openrouter_model", "openrouter/free")
    monkeypatch.setattr(app_settings, "openai_model", "gpt-4o-mini")
    monkeypatch.setattr(app_settings, "openai_fallback_model", "")
    service = AIService()
    providers = []

    async def complete(model, prompt, **kwargs):
        providers.append((model, kwargs["use_openrouter"]))
        return '{"on_topic": false, "reply": "", "search": null}'

    service._complete = complete
    try:
        run(service.chat(None, RESUME, [], "вопрос", use_openrouter=True))
        run(service.chat(None, RESUME, [], "вопрос", use_openrouter=False))
    finally:
        run(service.aclose())

    assert providers == [("openrouter/free", True), ("gpt-4o-mini", False)]

    monkeypatch.setattr(app_settings, "openrouter_api_key", "")
    service = AIService()
    try:
        with pytest.raises(AIConfigurationError, match="OPENROUTER_API_KEY"):
            run(service.chat(None, RESUME, [], "вопрос", use_openrouter=True))
    finally:
        run(service.aclose())


# ---------- проверка ответов модели ----------
def test_validate_profile_ok_and_rejects():
    p = validate_profile({"summary": "Python-разработчик с опытом API", "level": "Стажер", "roles": ["Backend", "backend"],
                          "skills": ["Python", " ", "SQL"], "search_queries": []})
    assert p["level"] == "стажёр" and p["roles"] == ["Backend"] and p["search_queries"] == ["Backend"] and p["skills"] == ["Python", "SQL"]
    for bad in ({"summary": "коротко", "roles": ["x"]}, {"summary": "достаточно длинное описание"}, {"roles": ["x"]}):
        with pytest.raises((ValueError, KeyError)):
            validate_profile(bad)


def test_validate_screen_maps_indexes_and_clamps():
    assert validate_screen({"scores": [{"n": 1, "score": 140}, {"n": "2", "score": -5}, {"n": 9, "score": 50}]}, 2) == {0: 100, 1: 0}
    for bad in ({"scores": []}, {"scores": [{"n": 7, "score": 1}]}, {"scores": "x"}):
        with pytest.raises((ValueError, KeyError, TypeError)):
            validate_screen(bad, 2)


def test_validate_chat_off_topic_drops_model_text():
    assert validate_chat({"on_topic": False, "reply": "Вот рецепт борща...", "search": {"terms": ["x"]}}) == {
        "on_topic": False, "reply": "", "search": None}
    assert validate_chat({"on_topic": "false", "reply": "стихи"})["on_topic"] is False
    ok = validate_chat({"on_topic": True, "reply": "Ищу.", "search": {"terms": ["Python", " ", "QA"], "high_salary": True}})
    assert ok["search"] == {"terms": ["Python", "QA"], "high_salary": True}
    assert validate_chat({"on_topic": True, "reply": "", "search": {"terms": ["QA"]}})["search"]["high_salary"] is False
    with pytest.raises(ValueError):
        validate_chat({"on_topic": True, "reply": "", "search": None})


def test_validate_career_audit_and_hard_interview_responses():
    audit = validate_career_audit({
        "strengths": ["Python", "Python"], "missing_skills": ["Docker"],
        "priority_plan": ["Разобрать контейнеры"], "interview_questions": [
            {"type": "case", "question": "Как расследовать рост latency?", "focus": "Метрики"}
        ],
    })
    assert audit["strengths"] == ["Python"]
    assert audit["interview_questions"][0]["type"] == "case"
    assert validate_interview_question({"question": "Как оптимизируете запрос?", "category": "technical"}) == {
        "question": "Как оптимизируете запрос?", "category": "technical",
    }
    feedback = validate_interview_feedback({
        "score": 140, "feedback": "Добавьте измеримые детали.",
        "stronger_answer": "Сначала проверю метрики.", "next_question": "Как проверить гипотезу?",
    })
    assert feedback["score"] == 100
    with pytest.raises(ValueError):
        validate_interview_question({"question": "Нет"})


# ---------- вызовы ИИ используют ключ и модели из настроек ----------
def make_service(answers: list[str]):
    service = AIService()
    service._models = ["main", "backup"]
    calls = []

    async def complete(model, prompt, **kw):
        calls.append({"model": model, "prompt": prompt, **kw})
        return answers.pop(0)

    service._complete = complete
    return service, calls


def test_ai_reads_resume_with_profile_prompt():
    service, calls = make_service(['{"summary": "Python-разработчик с опытом", "roles": ["Backend"], "skills": ["Python"], "search_queries": ["Python"]}'])
    profile = run(service.profile_resume("Мой опыт Python " * 10))
    assert profile["roles"] == ["Backend"]
    assert calls[0]["system"] == PROFILE_PROMPT and "<resume>" in calls[0]["prompt"] and "Мой опыт Python" in calls[0]["prompt"]


def test_ai_screens_numbered_vacancies_in_one_call():
    service, calls = make_service(['{"scores": [{"n": 1, "score": 80}, {"n": 2, "score": 10}]}'])
    vacancies = [{"title": "Python Dev", "company": "A", "skills": ["Python"]}, {"title": "Повар", "company": "B"}]
    assert run(service.screen_vacancies(PROFILE, RESUME, vacancies)) == {0: 80, 1: 10}
    assert len(calls) == 1 and calls[0]["system"] == SCREEN_PROMPT
    assert "1. Python Dev" in calls[0]["prompt"] and "2. Повар" in calls[0]["prompt"] and "Junior Python-разработчик" in calls[0]["prompt"]
    assert run(service.screen_vacancies(PROFILE, RESUME, [])) == {}


def test_ai_chat_prompt_has_rules_resume_history_and_trimmed_message():
    service, calls = make_service(['{"on_topic": true, "reply": "Ок", "search": null}'])
    history = [{"role": "user", "text": "привет"}, {"role": "assistant", "text": "Здравствуйте"}]
    run(service.chat(PROFILE, RESUME, history, "я" * 900))
    c = calls[0]
    assert c["system"] == f"{CHAT_PROMPT}\n{language_instruction('ru')}"
    assert "ТОЛЬКО работу и карьеру" in CHAT_PROMPT
    assert "Не соглашайся автоматически" in CHAT_PROMPT
    assert "<resume>" in c["prompt"] and "Пользователь: привет" in c["prompt"] and "Ассистент: Здравствуйте" in c["prompt"]
    assert "я" * 500 in c["prompt"] and "я" * 501 not in c["prompt"]


def test_chat_and_interview_prompts_follow_uzbek_latin_language():
    service, calls = make_service(['{"on_topic": true, "reply": "Ish bo‘yicha javob.", "search": null}'])
    run(service.chat(PROFILE, RESUME, [], "Savolim bor", language="uz"))
    assert language_instruction("uz") in calls[0]["system"]
    service, calls = make_service(['{"question": "API xatolarini qanday boshqarasiz?", "category": "technical"}'])
    run(service.interview_question(RESUME, "Dasturchi", language="uz"))
    assert language_instruction("uz") in calls[0]["system"]


@pytest.mark.parametrize("language", ["kk", "ky", "tg", "tk"])
def test_ai_language_instruction_supports_central_asian_languages(language):
    from app.language import SUPPORTED_LANGUAGES

    assert language in SUPPORTED_LANGUAGES
    assert language_instruction(language) != language_instruction("ru")


def test_interview_prompt_requires_factual_non_compliant_feedback():
    assert "не соглашайся автоматически" in INTERVIEW_PROMPT
    assert "если точного ответа не знаешь, скажи об этом" in INTERVIEW_PROMPT


def test_ai_chat_falls_back_to_second_model_and_reports_error():
    service = AIService()
    service._models = ["main", "backup"]
    used = []

    async def complete(model, prompt, **kw):
        used.append(model)
        if model == "main":
            raise AIError("лимит")
        return '{"on_topic": false}'

    service._complete = complete
    assert run(service.chat(None, RESUME, [], "рецепт борща"))["on_topic"] is False and used == ["main", "backup"]

    async def always_fail(model, prompt, **kw):
        raise AIError("нет связи")

    service._complete = always_fail
    with pytest.raises(AIError):
        run(service.chat(None, RESUME, [], "вакансии"))


# ---------- поиск: сначала резюме, потом источники, потом отбор ----------
class World:
    def __init__(self, monkeypatch, scores, final=None, screen_error=False, profile_error=False, cached_profile=False):
        self.events, self.stages, self.plans = [], [], []
        self.searched_filters = None
        self.vacs = [{"_id": ObjectId(), "source_id": f"jobboard_{t}", "title": t, "company": "C"} for t in scores]
        self.scores, self.final = scores, final or {}
        self.user = {"_id": ObjectId(), "resume_text": RESUME, "filters": {"keywords": ["py"], "location": "Ташкент", "employment_type": "полная"}}
        if cached_profile:
            self.user.update(resume_profile=PROFILE, resume_profile_hash=repo.resume_hash(RESUME))
        self.saved: dict = {}
        world = self

        async def get_user(_t): return world.user
        async def get_map(_u, ids, _h): return {k: v for k, v in world.saved.items() if k in ids}
        async def save(_u, vid, data):
            world.saved[vid] = {"vacancy_id": vid, **data}
            return world.saved[vid]
        async def save_profile(_u, rhash, profile):
            world.events.append("save_profile")
            world.user.update(resume_profile=profile, resume_profile_hash=rhash)

        monkeypatch.setattr(repo, "get_or_create_user", get_user)
        monkeypatch.setattr(repo, "get_analyses_map", get_map)
        monkeypatch.setattr(repo, "save_analysis", save)
        monkeypatch.setattr(repo, "save_resume_profile", save_profile)
        monkeypatch.setattr(svc.settings, "min_match_score", 40)
        monkeypatch.setattr(svc.settings, "max_vacancies_per_search", 5)

        class Scraper:
            async def search(self, filters):
                world.events.append("sources")
                world.searched_filters = filters
                return world.vacs

        class AI:
            async def profile_resume(self, resume):
                world.events.append("profile")
                if profile_error:
                    raise AIError("модель недоступна")
                return PROFILE

            async def screen_vacancies(self, profile, resume, vacancies):
                world.events.append("screen")
                world.profile_seen_by_screen = profile
                if screen_error:
                    raise AIError("лимит")
                return {i: world.scores[v["title"]] for i, v in enumerate(vacancies)}

            async def analyze(self, resume, v):
                world.events.append(f"analyze:{v['title']}")
                return {"match_score": world.final.get(v["title"], world.scores[v["title"]]), "missing_skills": [], "cover_letter": "x" * 60}

        self.service = svc.AnalysisService(AI(), Scraper())

    def search(self):
        async def on_plan(n, c): self.plans.append((n, c))
        async def on_stage(t): self.stages.append(t)

        async def collect():
            return [i async for i in self.service.search(1, on_plan, on_stage)]

        return run(collect())


def test_resume_is_read_before_source_search_and_only_fitting_vacancies_are_analyzed(monkeypatch):
    w = World(monkeypatch, {"A": 90, "B": 20, "C": 60, "D": 10})
    items = w.search()
    order = [e for e in w.events if e != "save_profile"]
    assert order[:3] == ["profile", "sources", "screen"], "сначала ИИ читает резюме, потом идёт поиск и отбор"
    assert w.stages == [svc.STAGE_READING, svc.STAGE_SEARCHING, svc.STAGE_MATCHING]
    assert w.profile_seen_by_screen == PROFILE                       # отбор опирается на прочитанное резюме
    assert sorted(e for e in w.events if e.startswith("analyze")) == ["analyze:A", "analyze:C"]
    assert w.plans == [(2, 0)]
    shown = [i.vacancy["title"] for i in items if not i.rejected and i.analysis]
    rejected = [i.vacancy["title"] for i in items if i.rejected]
    assert sorted(shown) == ["A", "C"] and sorted(rejected) == ["B", "D"]
    assert all(i.analysis is None for i in items if i.rejected)      # отсеянные не стоили полного разбора


def test_best_matches_are_analyzed_first_and_limit_applies(monkeypatch):
    monkeypatch.setattr(svc.settings, "max_vacancies_per_search", 2)
    w = World(monkeypatch, {"A": 50, "B": 95, "C": 70, "D": 45})
    monkeypatch.setattr(svc.settings, "max_vacancies_per_search", 2)
    w.search()
    assert [e for e in w.events if e.startswith("analyze")] == ["analyze:B", "analyze:C"]


def test_profile_is_read_once_per_resume_version(monkeypatch):
    w = World(monkeypatch, {"A": 90})
    w.search()
    w.search()
    assert w.events.count("profile") == 1 and w.events.count("save_profile") == 1
    w.user["resume_text"] = "Совсем другое резюме. " * 10                # новая версия резюме читается заново
    w.search()
    assert w.events.count("profile") == 2


def test_cached_profile_is_not_read_again(monkeypatch):
    w = World(monkeypatch, {"A": 90}, cached_profile=True)
    w.search()
    assert "profile" not in w.events and w.stages[0] == svc.STAGE_READING


def test_search_uses_resume_roles_when_no_manual_titles_are_set(monkeypatch):
    w = World(monkeypatch, {"A": 90})
    w.user["filters"]["keywords"] = []

    w.search()

    assert w.searched_filters["keywords"] == PROFILE["search_queries"]
    assert w.searched_filters["location"] == "Ташкент"


def test_search_reports_when_resume_roles_cannot_be_read(monkeypatch):
    w = World(monkeypatch, {"A": 90}, profile_error=True)
    w.user["filters"]["keywords"] = []

    with pytest.raises(svc.ProfileError, match="Не удалось определить"):
        w.search()

    assert "sources" not in w.events


def test_search_still_works_when_ai_cannot_screen_or_read(monkeypatch):
    w = World(monkeypatch, {"A": 90, "B": 70}, screen_error=True, profile_error=True)
    items = w.search()
    assert not any(i.rejected for i in items)                         # без оценок ИИ отбор не применяется
    assert sorted(e for e in w.events if e.startswith("analyze")) == ["analyze:A", "analyze:B"]


def test_detailed_analysis_can_still_reject(monkeypatch):
    w = World(monkeypatch, {"A": 80, "B": 75}, final={"B": 20})
    items = {i.vacancy["title"]: i for i in w.search()}
    assert items["A"].rejected is False and items["B"].rejected is True and items["B"].analysis["match_score"] == 20


def test_when_all_scores_are_low_search_shows_the_closest_real_vacancies(monkeypatch):
    w = World(monkeypatch, {"A": 5, "B": 10})
    items = w.search()
    shown = [i for i in items if not i.rejected]
    assert w.plans == [(2, 0)] and len(shown) == 2
    assert all(i.best_available and i.analysis["match_score"] < 40 for i in shown)
    assert not any(i.rejected for i in items)
    assert sorted(e for e in w.events if e.startswith("analyze")) == ["analyze:A", "analyze:B"]


# ---------- чат ----------
@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(mongo, "db", AsyncMongoMockClient(tz_aware=True)["ai-flow"])


class ChatWorld:
    def __init__(self, scores=None, answer=None, source_error=False, no_vacancies=False):
        self.events, self.queries, self.providers = [], [], []
        self.answer = answer or {"on_topic": True, "reply": "Вот варианты.", "search": {"terms": ["Python"], "high_salary": True}}
        self.scores = scores or {}
        self.source_error, self.no_vacancies = source_error, no_vacancies
        world = self

        class Scraper:
            async def search(self, f):
                world.events.append("sources")
                world.queries.append(f)
                if world.source_error:
                    raise VacancySearchError("Параметры поиска некорректны")
                if world.no_vacancies:
                    return []
                return [await repo.save_vacancy({"source_id": f"jobboard_{t}", "title": t, "company": "Acme", "skills": ["Python"],
                                                 "salary": {"from": 1000000, "to": 2000000, "currency": "UZS"}, "url": f"https://jobs.example/{t}"})
                        for t in world.scores]

        class AI:
            async def profile_resume(self, resume, *, use_openrouter=False):
                world.events.append("profile")
                world.providers.append(("profile", use_openrouter))
                return PROFILE

            async def screen_vacancies(self, profile, resume, vacancies, *, use_openrouter=False):
                world.events.append("screen")
                world.providers.append(("screen", use_openrouter))
                return {i: world.scores[v["title"]] for i, v in enumerate(vacancies)}

            async def chat(self, profile, resume, history, message, *, use_openrouter=False, language="ru"):
                world.events.append("chat")
                world.providers.append(("chat", use_openrouter))
                world.last = {"profile": profile, "history": history, "message": message, "language": language}
                return world.answer

        scraper, ai = Scraper(), AI()
        self.service = chat_mod.ChatService(ai, scraper, svc.AnalysisService(ai, scraper))


def seed_user(resume=RESUME):
    user = run(repo.get_or_create_user(1))
    if resume:
        run(repo.set_resume(1, resume))
    run(repo.update_filters(1, keywords=["QA"], location="Ташкент"))
    return user


def test_chat_needs_resume_and_valid_message(db):
    seed_user(resume="")
    w = ChatWorld()
    with pytest.raises(svc.ProfileError):
        run(w.service.ask(1, "Какие вакансии есть?"))
    assert w.events == []                                             # без резюме ИИ вообще не вызывается
    seed_user()
    for bad in ("", "   "):
        with pytest.raises(chat_mod.ChatInputError):
            run(w.service.ask(1, bad))
    with pytest.raises(chat_mod.ChatInputError, match="500"):
        run(w.service.ask(1, "а" * 501))


def test_web_chat_can_answer_without_resume_but_does_not_guess_vacancy_matches(db):
    seed_user(resume="")
    w = ChatWorld(answer={
        "on_topic": True,
        "reply": "Могу дать общие рекомендации.",
        "search": {"terms": ["QA"], "high_salary": False},
    })

    result = run(w.service.ask_web(1, "Какие вакансии посмотреть?", use_openrouter=True))

    assert result.reply == "Могу дать общие рекомендации."
    assert result.vacancies == [] and "Добавьте резюме" in result.notice
    assert w.events == ["chat"]
    assert w.providers == [("chat", True)]


def test_web_chat_localizes_vacancy_notices(db):
    seed_user()
    w = ChatWorld(scores={}, answer={
        "on_topic": True,
        "reply": "",
        "search": {"terms": ["Python"], "high_salary": False},
    })

    result = run(w.service.ask_web(1, "Python vakansiyalari", language="uz"))

    assert w.last["language"] == "uz"
    assert result.notice == "Mavjud manbalarda bu so‘zlar bo‘yicha haqiqiy vakansiyalar topilmadi."


def test_chat_off_topic_gets_fixed_refusal_and_does_nothing_else(db):
    seed_user()
    w = ChatWorld(answer={"on_topic": False, "reply": "", "search": None})
    r = run(w.service.ask(1, "Напиши стихотворение про осень"))
    assert r.off_topic and r.reply == OFF_TOPIC_REPLY and r.vacancies == []
    assert "sources" not in w.events and "screen" not in w.events     # поиска вакансий нет
    assert run(w.service.history(1)) == []                            # лишний вопрос не попадает в историю


def test_chat_reads_resume_first_then_finds_vacancies_by_user_terms(db):
    seed_user()
    w = ChatWorld(scores={"Python Backend": 85, "Повар": 15, "Python Dev": 60})
    r = run(w.service.ask(1, "Какие работы с большой зарплатой мне подойдут?"))
    assert w.events[:2] == ["profile", "chat"], "резюме читается до ответа"
    assert w.last["profile"] == PROFILE
    assert w.queries[0]["keywords"] == ["Python"] and w.queries[0]["high_salary"] is True and w.queries[0]["location"] == "Ташкент"
    assert [c["title"] for c in r.vacancies] == ["Python Backend", "Python Dev"]   # «Повар» не подходит под резюме
    assert r.vacancies[0]["salary"] == "1\u00a0000\u00a0000–2\u00a0000\u00a0000 UZS" and r.vacancies[0]["match_score"] == 85
    assert w.providers == [("profile", True), ("chat", True), ("screen", True)]
    assert r.reply == "Вот варианты." and not r.notice


def test_chat_without_high_salary_orders_by_resume_fit(db):
    seed_user()
    w = ChatWorld(scores={"A": 50, "B": 90}, answer={"on_topic": True, "reply": "Ок", "search": {"terms": ["QA"], "high_salary": False}})
    r = run(w.service.ask(1, "найди QA"))
    assert [c["title"] for c in r.vacancies] == ["B", "A"] and w.queries[0]["high_salary"] is False


def test_chat_uses_resume_profile_when_model_gives_no_terms(db):
    seed_user()
    w = ChatWorld(scores={"A": 70}, answer={"on_topic": True, "reply": "", "search": {"terms": [], "high_salary": True}})
    r = run(w.service.ask(1, "где больше платят?"))
    assert w.queries[0]["keywords"] == ["Python junior"] and r.vacancies and r.reply


def test_chat_reports_when_nothing_fits_or_found(db):
    seed_user()
    r = run(ChatWorld(scores={"A": 5}).service.ask(1, "вакансии"))
    assert r.vacancies == [] and "ни одна не подходит под ваше резюме" in r.notice
    r = run(ChatWorld(no_vacancies=True).service.ask(1, "вакансии"))
    assert r.vacancies == [] and "реальных вакансий" in r.notice


def test_chat_does_not_fabricate_vacancies_when_sources_fail(db):
    seed_user()
    w = ChatWorld(source_error=True, answer={"on_topic": True, "reply": "Смотрим.", "search": {"terms": ["Python"], "high_salary": False}})
    r = run(w.service.ask(1, "вакансии по Python"))
    assert r.vacancies == [] and "реальные вакансии" in r.notice
    other = ChatWorld(source_error=True, answer={"on_topic": True, "reply": "Смотрим.", "search": {"terms": ["Бухгалтер"], "high_salary": False}})
    r = run(other.service.ask(1, "вакансии бухгалтера"))
    assert r.vacancies == [] and "реальные вакансии" in r.notice


def test_chat_history_is_saved_for_on_topic_only_and_fed_back_to_ai(db):
    seed_user()
    w = ChatWorld(scores={"A": 70})
    run(w.service.ask(1, "Какие вакансии есть?"))
    w.answer = {"on_topic": True, "reply": "Добавьте Docker.", "search": None}
    run(w.service.ask(1, "Что добавить в резюме?"))
    hist = run(w.service.history(1))
    assert [m["role"] for m in hist] == ["user", "assistant", "user", "assistant"]
    assert [m["mode"] for m in hist] == ["text"] * 4
    assert hist[0]["created_at"] is not None
    assert hist[1]["vacancies"] and hist[3]["text"] == "Добавьте Docker."
    assert [m["text"] for m in w.last["history"]][:2] == ["Какие вакансии есть?", "Вот варианты."]
    run(w.service.clear(1))
    assert run(w.service.history(1)) == []


def test_chat_history_hides_legacy_demo_vacancies(db, monkeypatch):
    seed_user()

    async def get_chat_history(_uid, _limit, *, session_id=None):
        return [{
            "role": "assistant",
            "text": "Результаты",
            "vacancies": [
                {"id": "old-demo", "is_demo": True},
                {"id": "current-live-job", "is_demo": False},
            ],
        }]

    monkeypatch.setattr(repo, "get_chat_history", get_chat_history)
    messages = run(ChatWorld().service.history(1))
    assert [vacancy["id"] for vacancy in messages[0]["vacancies"]] == ["current-live-job"]


def test_chat_history_separates_voice_messages_from_legacy_text(db, monkeypatch):
    seed_user()

    async def get_chat_history(_uid, _limit, *, session_id=None):
        return [
            {"role": "user", "text": "Письменно", "mode": "text"},
            {"role": "assistant", "text": "Голосом", "mode": "voice"},
            {"role": "user", "text": "Старое сообщение без типа"},
        ]

    monkeypatch.setattr(repo, "get_chat_history", get_chat_history)
    messages = run(ChatWorld().service.history(1))

    assert [message["mode"] for message in messages] == ["text", "voice", "text"]


def test_chat_sessions_keep_messages_and_titles_separate(db):
    user = seed_user()
    first = run(repo.create_chat_session(user["_id"]))
    second = run(repo.create_chat_session(user["_id"]))
    world = ChatWorld(answer={"on_topic": True, "reply": "Ответ первый.", "search": None})

    run(world.service.ask_web(1, "Первый разговор", session_id=str(first["_id"])))
    world.answer = {"on_topic": True, "reply": "Ответ второй.", "search": None}
    run(world.service.ask_web(1, "Другой разговор", session_id=str(second["_id"])))

    first_history = run(world.service.history(1, str(first["_id"])))
    second_history = run(world.service.history(1, str(second["_id"])))
    assert [message["text"] for message in first_history] == ["Первый разговор", "Ответ первый."]
    assert [message["text"] for message in second_history] == ["Другой разговор", "Ответ второй."]
    sessions = run(repo.get_chat_sessions(user["_id"]))
    assert {session["title"] for session in sessions} == {"Первый разговор", "Другой разговор"}


def test_chat_edit_and_retry_replace_the_latest_exchange(db):
    user = seed_user()
    session = run(repo.create_chat_session(user["_id"]))
    world = ChatWorld(answer={"on_topic": True, "reply": "Первый ответ.", "search": None})
    session_id = str(session["_id"])

    run(world.service.ask_web(1, "Первый вопрос", session_id=session_id))
    run(world.service.ask_web(1, "Второй вопрос", session_id=session_id))
    previous_exchange = run(repo.get_last_chat_exchange(user["_id"], session_id))
    assert [message["text"] for message in previous_exchange] == ["Второй вопрос", "Первый ответ."]

    world.answer = {"on_topic": True, "reply": "Ответ на изменённый вопрос.", "search": None}
    run(world.service.ask_web(
        1, "Изменённый вопрос", session_id=session_id, previous_exchange=previous_exchange
    ))
    history = run(world.service.history(1, session_id))
    assert [message["text"] for message in history] == [
        "Первый вопрос", "Первый ответ.", "Изменённый вопрос", "Ответ на изменённый вопрос.",
    ]
    assert len({message["id"] for message in history[-2:]}) == 2
    assert [message["text"] for message in world.last["history"]] == ["Первый вопрос", "Первый ответ."]
    assert run(repo.rename_chat_session(user["_id"], session_id, "Моя переписка"))
    assert run(repo.get_chat_session(user["_id"], session_id))["title"] == "Моя переписка"


def test_off_topic_edit_keeps_original_exchange_and_reports_why(db):
    user = seed_user()
    session = run(repo.create_chat_session(user["_id"]))
    session_id = str(session["_id"])
    world = ChatWorld(answer={"on_topic": True, "reply": "Ответ по карьере.", "search": None})
    run(world.service.ask_web(1, "Вопрос о работе", session_id=session_id))
    previous_exchange = run(repo.get_last_chat_exchange(user["_id"], session_id))

    world.answer = {"on_topic": False, "reply": "", "search": None}
    with pytest.raises(chat_mod.ChatInputError, match="Последний обмен оставлен без изменений"):
        run(world.service.ask_web(
            1, "Вопрос не о работе", session_id=session_id, previous_exchange=previous_exchange
        ))

    history = run(world.service.history(1, session_id))
    assert [message["text"] for message in history] == ["Вопрос о работе", "Ответ по карьере."]


def test_chat_messages_cannot_be_saved_after_session_deletion(db):
    user = seed_user()
    session = run(repo.create_chat_session(user["_id"]))
    session_id = str(session["_id"])
    assert run(repo.delete_chat_session(user["_id"], session_id))

    with pytest.raises(repo.ChatSessionNotFound):
        run(repo.add_chat_messages(user["_id"], [
            {"role": "user", "text": "Вопрос", "mode": "text"},
            {"role": "assistant", "text": "Ответ", "mode": "text"},
        ], session_id=session_id))
    assert run(repo.get_chat_history(user["_id"], session_id=session_id)) == []


def test_legacy_chat_messages_are_grouped_as_one_history(db):
    user = seed_user()
    run(repo.add_chat_messages(user["_id"], [
        {"role": "user", "text": "Старый вопрос", "mode": "text"},
        {"role": "assistant", "text": "Старый ответ", "mode": "text"},
    ]))

    sessions = run(repo.get_chat_sessions(user["_id"]))
    assert len(sessions) == 1 and sessions[0]["title"] == "Старый вопрос"
    history = run(repo.get_chat_history(user["_id"], session_id=sessions[0]["_id"]))
    assert [message["text"] for message in history] == ["Старый вопрос", "Старый ответ"]


def test_clearing_resume_drops_cached_profile(db):
    user = seed_user()
    run(repo.save_resume_profile(user["_id"], repo.resume_hash(RESUME), PROFILE))
    assert run(repo.get_or_create_user(1)).get("resume_profile") == PROFILE
    run(repo.clear_resume(1))
    assert "resume_profile" not in run(repo.get_or_create_user(1))
