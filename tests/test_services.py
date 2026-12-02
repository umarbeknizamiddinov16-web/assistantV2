import asyncio
import logging

import httpx
import pytest
from aiogram.exceptions import TelegramNetworkError
from bson import ObjectId
from pymongo.errors import ConfigurationError

from app import repositories as repo
from app import main as app_main
from app.config import settings
from app.services import analysis_service as svc
from app.services.ai_service import AIError, AIService, ModelUnavailableError, validate_result
from app.services.resume_parser import ResumeParseError, ResumeParser
from app.services.scraper import (
    VacancySearchError,
    VacancyScraper,
    _matches_selected_location,
    extract_contacts,
)


def test_extract_contacts_from_vacancy_description():
    assert extract_contacts("Пишите в Telegram: https://t.me/hr_team или на hr@example.com") == {
        "telegram": "hr_team", "email": "hr@example.com",
    }
    assert extract_contacts("Вакансия без прямых контактов.") == {}


def test_external_vacancy_normalization_keeps_safe_links_and_contacts():
    vacancy = VacancyScraper._normalize_source_job("jsearch", {
        "job_id": "job-1", "title": "QA Engineer", "company": "Acme",
        "job_url": "javascript:alert(1)", "description": "Пишите: hr@example.com",
        "job_is_remote": True, "job_min_salary": 1000, "job_salary_currency": "USD",
    })
    assert vacancy["url"] == "" and vacancy["apply_url"] == ""
    assert vacancy["contacts"]["email"] == "hr@example.com"
    assert vacancy["schedule"] == "удалёнка"
    assert vacancy["salary"] == {"from": 1000, "to": None, "currency": "USD"}


def test_jsearch_country_is_used_for_selected_location():
    vacancy = VacancyScraper._normalize_source_job("jsearch", {
        "job_id": "job-uz", "title": "Python Developer", "job_city": "Tashkent",
        "job_country": "Uzbekistan",
    })
    assert vacancy["country_code"] == "UZ"
    assert _matches_selected_location(vacancy, {"country": "UZ", "city": "Tashkent"})


def test_capital_city_identifies_country_when_source_returns_city_only():
    assert _matches_selected_location(
        {"location": "Tashkent"}, {"country": "UZ", "city": "Tashkent"}
    )
    assert not _matches_selected_location(
        {"location": "Tashkent"}, {"country": "KZ", "city": "Tashkent"}
    )


def test_only_worldwide_remote_vacancies_match_any_selected_city():
    worldwide = VacancyScraper._normalize_source_job("jsearch", {
        "job_id": "global-1", "title": "Python Engineer",
        "job_city": "Anywhere in the world", "job_is_remote": True,
    })
    us_only = VacancyScraper._normalize_source_job("jsearch", {
        "job_id": "us-1", "title": "Python Engineer",
        "job_city": "United States", "job_country": "US", "job_is_remote": True,
    })
    filters = {"country": "UZ", "city": "Tashkent"}
    assert _matches_selected_location(worldwide, filters)
    assert not _matches_selected_location(us_only, filters)


def test_search_rejects_country_without_city():
    with pytest.raises(VacancySearchError, match="Выберите страну и город"):
        asyncio.run(VacancyScraper().search({"keywords": ["Python"], "country": "UZ"}))


def test_search_uses_alternative_sources(monkeypatch):
    scraper = VacancyScraper()
    calls = []
    monkeypatch.setattr(settings, "adzuna_app_id", "")
    monkeypatch.setattr(settings, "adzuna_app_key", "")
    monkeypatch.setattr(settings, "jooble_api_key", "")
    monkeypatch.setattr(settings, "rapidapi_key", "")
    monkeypatch.setattr(settings, "serpapi_api_key", "")

    async def external_results(filters, per_source):
        calls.append((filters, per_source))
        return [{"source_id": "jooble_123", "title": "Python Developer", "source": "jooble"}]

    monkeypatch.setattr(scraper, "_search_other_sources", external_results)

    async def run():
        return await scraper.search(
            {"keywords": ["Python"], "location": "Tashkent", "employment_type": "полная"}
        )

    results = asyncio.run(run())
    assert results[0]["source_id"] == "jooble_123"
    assert calls == [({"keywords": ["Python"], "location": "Tashkent", "employment_type": "полная"}, 5)]


def test_fallback_sources_are_filtered_to_selected_city(monkeypatch):
    scraper = VacancyScraper()

    async def external_results(_filters, per_source):
        return [
            {"source_id": "local", "location": "Tashkent, Uzbekistan"},
            {"source_id": "foreign", "location": "Almaty, Kazakhstan"},
            {"source_id": "ambiguous", "location": "Tashkent"},
            {"source_id": "unknown", "location": ""},
        ]

    monkeypatch.setattr(scraper, "_search_other_sources", external_results)

    async def run():
        return await scraper.search({
            "keywords": ["Python"], "country": "UZ", "city": "Tashkent", "location": "Tashkent",
        })

    results = asyncio.run(run())
    assert [vacancy["source_id"] for vacancy in results] == ["local", "ambiguous"]


def test_same_named_city_results_must_match_selected_country(monkeypatch):
    scraper = VacancyScraper()

    async def external_results(_filters, per_source):
        return [
            {"source_id": "uz", "location": "Druzhba, Uzbekistan"},
            {"source_id": "kz", "location": "Druzhba, Kazakhstan"},
        ]

    monkeypatch.setattr(scraper, "_search_other_sources", external_results)

    async def run():
        return await scraper.search({
            "keywords": ["Python"], "country": "UZ", "city": "Druzhba", "location": "Druzhba",
        })

    results = asyncio.run(run())
    assert [vacancy["source_id"] for vacancy in results] == ["uz"]


def test_legacy_hh_vacancy_details_use_saved_data_without_network(monkeypatch):
    scraper = VacancyScraper()

    async def unexpected_request(*_args, **_kwargs):
        raise AssertionError("details must not make an external request")

    monkeypatch.setattr(scraper, "_source_json", unexpected_request)
    details = asyncio.run(scraper.get_vacancy_details({
        "source_id": "hh_123", "title": "Old role", "description": "Saved description",
        "source": "hh.ru", "url": "https://example.com/old-role",
    }))
    assert details["description"] == "Saved description"
    assert details["url"] == "https://example.com/old-role"


def test_adzuna_is_skipped_when_market_does_not_match_selected_country(monkeypatch, caplog):
    scraper = VacancyScraper()
    monkeypatch.setattr(settings, "adzuna_app_id", "configured")
    monkeypatch.setattr(settings, "adzuna_app_key", "configured")
    monkeypatch.setattr(settings, "adzuna_country", "us")
    monkeypatch.setattr(settings, "jooble_api_key", "")
    monkeypatch.setattr(settings, "rapidapi_key", "")
    monkeypatch.setattr(settings, "serpapi_api_key", "")

    async def unexpected_adzuna(*_args):
        raise AssertionError("Adzuna must not query a different country market")

    monkeypatch.setattr(scraper, "_search_adzuna", unexpected_adzuna)
    with caplog.at_level(logging.INFO, logger="app.services.scraper"):
        results = asyncio.run(scraper._search_other_sources(
            {"keywords": ["Python"], "country": "UZ", "city": "Tashkent"},
            per_source=5,
        ))
    assert results == []
    assert "Adzuna skipped" in caplog.text


def test_search_keeps_filling_source_limit_after_location_filter(monkeypatch):
    scraper = VacancyScraper()
    monkeypatch.setattr(settings, "adzuna_app_id", "")
    monkeypatch.setattr(settings, "adzuna_app_key", "")
    monkeypatch.setattr(settings, "jooble_api_key", "")
    monkeypatch.setattr(settings, "rapidapi_key", "configured")
    monkeypatch.setattr(settings, "serpapi_api_key", "")
    requested_limit = []

    async def jsearch(_keyword, _location, limit):
        requested_limit.append(limit)
        jobs = [
            VacancyScraper._normalize_source_job("jsearch", {
                "job_id": f"us-{index}", "title": "Python Engineer",
                "job_city": "United States", "job_country": "US",
            })
            for index in range(5)
        ]
        jobs.append(VacancyScraper._normalize_source_job("jsearch", {
            "job_id": "tashkent", "title": "Python Engineer",
            "job_city": "Tashkent", "job_is_remote": False,
        }))
        return jobs

    async def save(vacancy):
        return vacancy

    monkeypatch.setattr(scraper, "_search_jsearch", jsearch)
    monkeypatch.setattr(repo, "save_vacancy", save)

    results = asyncio.run(scraper._search_other_sources(
        {"keywords": ["Python"], "country": "UZ", "city": "Tashkent"},
        per_source=5,
    ))
    assert requested_limit == [25]
    assert [vacancy["source_id"] for vacancy in results] == ["jsearch_tashkent"]


def test_search_reports_all_configured_sources_unavailable(monkeypatch):
    scraper = VacancyScraper()
    monkeypatch.setattr(settings, "adzuna_app_id", "")
    monkeypatch.setattr(settings, "adzuna_app_key", "")
    monkeypatch.setattr(settings, "jooble_api_key", "configured")
    monkeypatch.setattr(settings, "rapidapi_key", "")
    monkeypatch.setattr(settings, "serpapi_api_key", "")

    async def unavailable(_keyword, _location, _limit):
        request = httpx.Request("POST", "https://jooble.example/jobs")
        response = httpx.Response(403, request=request)
        raise httpx.HTTPStatusError("forbidden", request=request, response=response)

    monkeypatch.setattr(scraper, "_search_jooble", unavailable)
    with pytest.raises(VacancySearchError, match="Jooble HTTP 403"):
        asyncio.run(scraper.search({"keywords": ["Python"]}))
    with pytest.raises(VacancySearchError, match="отключён до перезапуска приложения"):
        asyncio.run(scraper.search({"keywords": ["Python"]}))


def test_authorization_failure_source_is_not_queried_again(monkeypatch):
    scraper = VacancyScraper()
    monkeypatch.setattr(settings, "adzuna_app_id", "")
    monkeypatch.setattr(settings, "adzuna_app_key", "")
    monkeypatch.setattr(settings, "jooble_api_key", "")
    monkeypatch.setattr(settings, "rapidapi_key", "configured")
    monkeypatch.setattr(settings, "serpapi_api_key", "")
    calls = []

    async def unavailable(*_args):
        calls.append("called")
        request = httpx.Request("GET", "https://jsearch.example/jobs")
        response = httpx.Response(401, request=request)
        raise httpx.HTTPStatusError("unauthorized", request=request, response=response)

    monkeypatch.setattr(scraper, "_search_jsearch", unavailable)
    for _ in range(2):
        with pytest.raises(VacancySearchError, match="JSearch HTTP 401"):
            asyncio.run(scraper.search({"keywords": ["Python"]}))
    assert calls == ["called"]


@pytest.mark.parametrize("per_source", [5, 10])
def test_each_external_source_returns_at_most_its_limit(monkeypatch, per_source):
    scraper = VacancyScraper()
    calls = {}
    monkeypatch.setattr(settings, "adzuna_app_id", "configured")
    monkeypatch.setattr(settings, "adzuna_app_key", "configured")
    monkeypatch.setattr(settings, "jooble_api_key", "configured")
    monkeypatch.setattr(settings, "rapidapi_key", "configured")
    monkeypatch.setattr(settings, "serpapi_api_key", "configured")

    def source(name, *args):
        limit = args[-1]
        calls[name] = limit
        return [
            {"source_id": f"{name}_{index}", "location": "Tashkent", "source": name}
            for index in range(20)
        ]

    async def adzuna(keyword, location, limit):
        return source("adzuna", keyword, location, limit)

    async def jooble(keyword, location, limit):
        return source("jooble", keyword, location, limit)

    async def jsearch(keyword, location, limit):
        return source("jsearch", keyword, location, limit)

    async def serpapi(keyword, location, limit):
        return source("serpapi", keyword, location, limit)

    async def save(vacancy):
        return vacancy

    monkeypatch.setattr(scraper, "_search_adzuna", adzuna)
    monkeypatch.setattr(scraper, "_search_jooble", jooble)
    monkeypatch.setattr(scraper, "_search_jsearch", jsearch)
    monkeypatch.setattr(scraper, "_search_serpapi", serpapi)
    monkeypatch.setattr(repo, "save_vacancy", save)

    async def run():
        try:
            return await scraper._search_other_sources(
                {"keywords": ["Python"], "location": "Tashkent"},
                per_source=per_source,
            )
        finally:
            await scraper.aclose()

    vacancies = asyncio.run(run())
    candidate_limit = min(per_source * 5, 50)
    assert calls == {
        source: candidate_limit
        for source in ("adzuna", "jooble", "jsearch", "serpapi")
    }
    assert len(vacancies) == per_source * len(calls)
    assert {vacancy["source"] for vacancy in vacancies} == set(calls)


def test_one_external_source_failure_does_not_hide_other_sources(monkeypatch, caplog):
    scraper = VacancyScraper()
    monkeypatch.setattr(settings, "adzuna_app_id", "")
    monkeypatch.setattr(settings, "adzuna_app_key", "")
    monkeypatch.setattr(settings, "jooble_api_key", "configured")
    monkeypatch.setattr(settings, "rapidapi_key", "configured")
    monkeypatch.setattr(settings, "serpapi_api_key", "")

    async def unavailable(_keyword, _location, _limit):
        request = httpx.Request("GET", "https://jsearch.example/jobs")
        response = httpx.Response(401, request=request)
        response.raise_for_status()

    async def available(_keyword, _location, _limit):
        return [{"source_id": "jooble_1", "location": "Tashkent"}]

    async def save(vacancy):
        return vacancy

    monkeypatch.setattr(scraper, "_search_jsearch", unavailable)
    monkeypatch.setattr(scraper, "_search_jooble", available)
    monkeypatch.setattr(repo, "save_vacancy", save)

    async def run():
        try:
            return await scraper._search_other_sources(
                {"keywords": ["Python"], "location": "Tashkent"},
                per_source=5,
            )
        finally:
            await scraper.aclose()

    with caplog.at_level(logging.WARNING, logger="app.services.scraper"):
        vacancies = asyncio.run(run())
    assert [vacancy["source_id"] for vacancy in vacancies] == ["jooble_1"]
    assert "JSearch vacancy source failed" in caplog.text
    assert "status=401" in caplog.text


def test_search_returns_only_external_sources(monkeypatch):
    scraper = VacancyScraper()
    async def external_results(_filters, per_source):
        assert per_source == 5
        return [{"source_id": "jsearch_1", "source": "jsearch", "location": "Tashkent"}]

    monkeypatch.setattr(scraper, "_search_other_sources", external_results)

    async def run():
        return await scraper.search({"keywords": ["Python"], "location": "Tashkent"})

    assert [vacancy["source_id"] for vacancy in asyncio.run(run())] == ["jsearch_1"]


def test_ai_service_uses_fallback_model(monkeypatch):
    service = AIService()
    service._models = ["unavailable", "working"]
    called = []

    async def complete(model, _prompt, **_kw):
        called.append(model)
        if model == "unavailable":
            raise ModelUnavailableError("model unavailable")
        return '{"match_score": 80, "missing_skills": [], "cover_letter": "' + "x" * 60 + '"}'

    monkeypatch.setattr(service, "_complete", complete)

    async def run():
        try:
            return await service.analyze("резюме", {"title": "Вакансия"})
        finally:
            await service.aclose()

    result = asyncio.run(run())
    assert called == ["unavailable", "working"]
    assert result["match_score"] == 80


def test_validate_result_ok_and_clamp():
    r = validate_result({"match_score": 140, "missing_skills": ["FastAPI", "fastapi", " "], "cover_letter": "x" * 60})
    assert r["match_score"] == 100 and r["missing_skills"] == ["FastAPI"]


@pytest.mark.parametrize(
    "bad",
    [{"match_score": 5, "missing_skills": "git", "cover_letter": "x" * 60},
     {"match_score": 5, "missing_skills": [], "cover_letter": "коротко"},
     {"missing_skills": [], "cover_letter": "x" * 60}],
)
def test_validate_result_rejects(bad):
    with pytest.raises((ValueError, KeyError, TypeError)):
        validate_result(bad)


def test_resume_parser_txt_cp1251_and_errors():
    p = ResumeParser()
    text = ("Опыт работы: Python, SQL, Git. " * 5).encode("cp1251")
    assert "Python" in asyncio.run(p.parse(text, "cv.txt"))
    with pytest.raises(ResumeParseError):
        asyncio.run(p.parse(b"x", "cv.exe"))
    with pytest.raises(ResumeParseError):
        asyncio.run(p.parse(b"short", "cv.txt"))


def test_analysis_flow_reuses_cache_and_reports_errors(monkeypatch):
    user = {"_id": ObjectId(), "resume_text": "резюме " * 20, "filters": {"keywords": ["py"], "location": "Ташкент", "employment_type": "полная"}}
    vacs = [{"_id": ObjectId(), "source_id": f"hh_{i}", "title": f"V{i}", "company": "C"} for i in range(4)]
    saved: dict = {}

    async def get_user(_tid): return user
    async def get_map(_uid, ids, _h): return {k: v for k, v in saved.items() if k in ids}
    async def save(_uid, vid, data):
        saved[vid] = {"vacancy_id": vid, **data}
        return saved[vid]

    monkeypatch.setattr(repo, "get_or_create_user", get_user)
    monkeypatch.setattr(repo, "get_analyses_map", get_map)
    monkeypatch.setattr(repo, "save_analysis", save)

    class FakeScraper:
        async def search(self, _f): return vacs

    class FakeAI:
        calls = 0
        async def analyze(self, _r, v):
            FakeAI.calls += 1
            if v["title"] == "V1":
                raise AIError("boom")
            return {"match_score": 80, "missing_skills": ["Git"], "cover_letter": "x" * 60}

    service = svc.AnalysisService(FakeAI(), FakeScraper())

    async def collect(on_plan=None):
        return [i async for i in service.search(1, on_plan)]

    plans = []
    async def on_plan(n, c): plans.append((n, c))

    first = asyncio.run(collect(on_plan))
    assert plans[-1] == (4, 0) and len(first) == 4
    assert sum(1 for i in first if i.analysis is None) == 1          # V1 упала, но остальные дошли
    assert FakeAI.calls == 4 and not service._busy                   # lock снят

    calls_before = FakeAI.calls
    second = asyncio.run(collect(on_plan))                           # V1 не сохранена -> анализируется заново
    assert FakeAI.calls == calls_before + 1
    assert plans[-1] == (1, 0) and len(second) == 1


def test_profile_error(monkeypatch):
    async def get_user(_t): return {"_id": ObjectId(), "resume_text": "", "filters": {"keywords": []}}
    monkeypatch.setattr(repo, "get_or_create_user", get_user)
    service = svc.AnalysisService(object(), object())

    async def run():
        async for _ in service.search(1):
            pass

    with pytest.raises(svc.ProfileError):
        asyncio.run(run())
    assert not service._busy


def test_long_polling_retries_telegram_network_error(monkeypatch, caplog):
    class FakeBot:
        attempts = 0

        async def delete_webhook(self, *, drop_pending_updates):
            assert drop_pending_updates is False
            self.attempts += 1
            if self.attempts == 1:
                raise TelegramNetworkError(method="deleteWebhook", message="connection reset")

    class FakeDispatcher:
        started = False

        def resolve_used_update_types(self):
            return []

        async def start_polling(self, *_args, **_kwargs):
            self.started = True

    delays = []

    async def fake_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(app_main.asyncio, "sleep", fake_sleep)
    bot, dispatcher = FakeBot(), FakeDispatcher()

    with caplog.at_level(logging.WARNING, logger="app.main"):
        asyncio.run(app_main._run_long_polling(bot, dispatcher))

    assert bot.attempts == 2
    assert dispatcher.started
    assert delays == [5]
    assert "Нет соединения с Telegram API" in caplog.text


def test_mongo_connection_retries_until_ready(monkeypatch):
    attempts = []
    delays = []

    async def fake_connect():
        attempts.append(None)
        return len(attempts) == 2

    async def fake_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(app_main.mongo, "connect", fake_connect)
    monkeypatch.setattr(app_main.asyncio, "sleep", fake_sleep)
    ready = asyncio.Event()

    asyncio.run(app_main._connect_mongo_with_retry(ready))

    assert ready.is_set()
    assert len(attempts) == 2
    assert delays == [5]


def test_mongo_request_failure_returns_retryable_service_unavailable(monkeypatch):
    from fastapi.testclient import TestClient
    from app.web import accounts

    async def unavailable(_token):
        raise ConfigurationError("DNS lookup timeout with private URI details")

    monkeypatch.setattr(accounts, "account_for_token", unavailable)
    client = TestClient(app_main.app)
    client.cookies.set("sid", "x" * 32)
    response = client.get("/api/me")

    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    assert "База данных временно недоступна" in response.json()["detail"]
    assert "DNS lookup timeout with private URI details" not in response.text


@pytest.mark.parametrize(
    ("endpoint", "account_method"),
    [("register", "create_account"), ("login", "authenticate")],
)
def test_mongo_outage_during_auth_returns_retryable_service_unavailable(
    monkeypatch, endpoint, account_method
):
    from fastapi.testclient import TestClient
    from app.web import accounts
    from app.web import api as web

    async def unavailable(*_args, **_kwargs):
        raise ConfigurationError("DNS lookup timeout")

    monkeypatch.setattr(accounts, account_method, unavailable)
    async def default_site_settings():
        return {"registration_enabled": True, "announcement": ""}

    monkeypatch.setattr(web, "_site_settings", default_site_settings)
    client = TestClient(app_main.app)
    response = client.post(
        f"/api/auth/{endpoint}",
        json={
            "login": "anna",
            "name": "Anna",
            "email": "anna@example.com",
            "password": "correct-horse",
        },
    )

    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    assert "База данных временно недоступна" in response.json()["detail"]
