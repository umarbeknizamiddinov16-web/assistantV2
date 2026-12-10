import asyncio
import hashlib
import logging
import re
import unicodedata
from datetime import datetime, timezone
from urllib.parse import quote_plus, urlparse

import httpx

from app import repositories as repo
from app.config import settings
from app.utils import strip_html

log = logging.getLogger(__name__)

CITY_ALIASES = {
    "tashkent": ("ташкент",),
    "almaty": ("алматы",),
    "bishkek": ("бишкек",),
    "dushanbe": ("душанбе",),
    "ashgabat": ("ашхабад", "ашгабат"),
}
CITY_COUNTRY_CODES = {
    "tashkent": "UZ",
    "ташкент": "UZ",
    "almaty": "KZ",
    "алматы": "KZ",
    "bishkek": "KG",
    "бишкек": "KG",
    "dushanbe": "TJ",
    "душанбе": "TJ",
    "ashgabat": "TM",
    "ашхабад": "TM",
    "ашгабат": "TM",
}
COUNTRY_ALIASES = {
    "UZ": ("uzbekistan", "узбекистан", "ozbekiston", "ўзбекистон"),
    "KZ": ("kazakhstan", "казахстан", "qazaqstan", "қазақстан"),
    "KG": ("kyrgyzstan", "кыргызстан", "qyrgyzstan"),
    "TJ": ("tajikistan", "таджикистан", "tojikiston", "тоҷикистон"),
    "TM": ("turkmenistan", "туркменистан", "türkmenistan"),
}
COUNTRY_SEARCH_NAMES = {
    "UZ": "Uzbekistan",
    "KZ": "Kazakhstan",
    "KG": "Kyrgyzstan",
    "TJ": "Tajikistan",
    "TM": "Turkmenistan",
}


def _source_search_location(filters: dict) -> str:
    selected = _selected_location(filters)
    if selected:
        country, city = selected
        return f"{city}, {COUNTRY_SEARCH_NAMES[country]}"
    return str(filters.get("location") or "").strip()


def _normalize_location(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value).casefold()
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def _selected_location(filters: dict) -> tuple[str, str] | None:
    country = str(filters.get("country") or "").strip().upper()
    city = str(filters.get("city") or "").strip()
    if not country and not city:
        return None
    if country not in COUNTRY_SEARCH_NAMES or not city:
        raise VacancySearchError("Выберите страну и город для поиска вакансий.")
    return country, city


def _matches_selected_location(vacancy: dict, filters: dict) -> bool:
    selected = _selected_location(filters)
    if selected is None:
        return True

    country, city = selected
    location = _normalize_location(str(vacancy.get("location") or ""))
    if not location:
        return False
    if vacancy.get("remote") and (
        location.strip() in {"anywhere", "anywhere in the world"}
        or re.search(r"\b(worldwide|global|everywhere)\b", location)
    ):
        return True
    result_country = str(vacancy.get("country_code") or "").strip().upper()
    if result_country and result_country != country:
        return False
    country_identified = result_country == country
    for other_country, aliases in COUNTRY_ALIASES.items():
        if any(f" {alias} " in f" {location} " for alias in aliases):
            if other_country != country:
                return False
            country_identified = True
    normalized_city = _normalize_location(city)
    if not country_identified and CITY_COUNTRY_CODES.get(normalized_city) == country:
        country_identified = True
    if not country_identified:
        return False

    aliases = {normalized_city, *CITY_ALIASES.get(normalized_city, ())}
    components = [
        _normalize_location(component).strip()
        for component in re.split(r"[,;|/]", location)
    ]
    city_suffixes = (" city", " shahar", " shahri", " город")
    return any(
        component in aliases
        or any(component == f"{alias}{suffix}" for alias in aliases for suffix in city_suffixes)
        for component in components
    )


def extract_contacts(text: str) -> dict[str, str]:
    email = re.search(r"(?<![\w.+-])[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}(?![\w.-])", text or "", re.I)
    telegram = re.search(
        r"(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{5,32})\b|(?<![\w.+-])@([A-Za-z][A-Za-z0-9_]{4,31})\b",
        text or "",
        re.I,
    )
    result = {}
    if telegram:
        result["telegram"] = telegram.group(1) or telegram.group(2)
    if email:
        result["email"] = email.group(0)
    return result


class VacancySearchError(Exception):
    """Поиск не выполнен из-за параметров или недоступных источников."""


class VacancyScraper:
    def __init__(self) -> None:
        self._source_auth_failures: dict[str, int] = {}

    async def search(
        self,
        filters: dict,
        limit: int | None = None,
        *,
        per_source_limit: int = 5,
    ) -> list[dict]:
        _selected_location(filters)
        per_source_limit = min(max(per_source_limit, 1), 10)
        if limit is not None:
            per_source_limit = min(per_source_limit, max(limit, 0))
        additional = await self._search_other_sources(filters, per_source=per_source_limit)
        matching_additional = [
            vacancy for vacancy in additional if _matches_selected_location(vacancy, filters)
        ]
        results = []
        seen_source_ids = set()
        for vacancy in matching_additional:
            source_id = vacancy.get("source_id")
            if source_id and source_id in seen_source_ids:
                continue
            if source_id:
                seen_source_ids.add(source_id)
            results.append(vacancy)
        return results

    async def _search_other_sources(self, filters: dict, per_source: int) -> list[dict]:
        raw_keywords = [str(k).strip() for k in (filters.get("keywords") or []) if str(k).strip()]
        keyword = raw_keywords[0] if raw_keywords else ""
        if not keyword or per_source <= 0:
            return []
        candidate_limit = min(per_source * 5, 50)
        location = _source_search_location(filters)
        search_terms = " ".join(part for part in (keyword, location) if part)
        if filters.get("no_experience"):
            search_terms += " entry level"
        if (filters.get("schedule_type") or "").strip().lower() == "удалёнка":
            search_terms += " remote"
        jobs: list[dict] = []
        sources = []
        source_failures = [
            f"{name} HTTP {status} (источник временно отключён до перезапуска приложения)"
            for name, status in self._source_auth_failures.items()
        ]
        selected = _selected_location(filters)
        adzuna_market = settings.adzuna_country.strip().lower()
        if settings.adzuna_app_id and settings.adzuna_app_key and (
            selected is None or adzuna_market == selected[0].lower()
        ):
            if "Adzuna" not in self._source_auth_failures:
                sources.append(("Adzuna", self._search_adzuna(keyword, location, candidate_limit)))
        elif settings.adzuna_app_id and settings.adzuna_app_key and selected:
            log.info(
                "Adzuna skipped: configured market %s does not match selected country %s",
                adzuna_market,
                selected[0],
            )
        if settings.jooble_api_key:
            if "Jooble" not in self._source_auth_failures:
                sources.append(("Jooble", self._search_jooble(keyword, location, candidate_limit)))
        if settings.rapidapi_key:
            if "JSearch" not in self._source_auth_failures:
                sources.append(("JSearch", self._search_jsearch(keyword, location, candidate_limit)))
        if settings.serpapi_api_key:
            if "SerpApi" not in self._source_auth_failures:
                sources.append(("SerpApi", self._search_serpapi(keyword, location, candidate_limit)))
        results = await asyncio.gather(
            *(request for _, request in sources),
            return_exceptions=True,
        )
        location_mismatches = 0
        for (name, _), result in zip(sources, results):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, Exception):
                status = (
                    result.response.status_code
                    if isinstance(result, httpx.HTTPStatusError)
                    else None
                )
                source_failures.append(
                    f"{name} HTTP {status}" if status else f"{name} ({type(result).__name__})"
                )
                if status in {401, 403}:
                    self._source_auth_failures[name] = status
                log.warning(
                    "%s vacancy source failed: error=%s status=%s",
                    name,
                    type(result).__name__,
                    status or "unavailable",
                )
                continue
            matched_from_source = 0
            for item in result[:candidate_limit]:
                if not _matches_selected_location(item, filters):
                    location_mismatches += 1
                    continue
                if filters.get("no_experience") and item.get("experience"):
                    experience = item["experience"].casefold()
                    if not any(term in experience for term in ("no experience", "entry", "без опыта", "не требуется")):
                        continue
                jobs.append(await repo.save_vacancy(item))
                matched_from_source += 1
                if matched_from_source >= per_source:
                    break
        if not jobs and source_failures:
            message = (
                "Не удалось получить подходящие вакансии. Ошибки источников: "
                + ", ".join(source_failures)
            )
            if self._source_auth_failures:
                message += (
                    ". Проверьте ключи API и доступ к тарифам; после обновления настроек "
                    "перезапустите приложение."
                )
            else:
                message += ". Проверьте подключение и попробуйте позже."
            if location_mismatches:
                message += " Остальные объявления не подтвердили выбранную страну и город."
            raise VacancySearchError(message)
        if not jobs and location_mismatches:
            raise VacancySearchError(
                "Источники вернули вакансии, но не подтвердили выбранную страну и город. "
                "Проверьте фильтр или выберите другое место."
            )
        return jobs

    async def _source_json(self, url: str, *, params: dict | None = None, json_body: dict | None = None,
                           headers: dict | None = None) -> dict:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0), headers=headers) as client:
            response = await client.post(url, json=json_body) if json_body is not None else await client.get(url, params=params)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("source response must be an object")
            return payload

    @staticmethod
    def _normalize_source_job(source: str, item: dict) -> dict:
        description = strip_html(str(item.get("description") or item.get("job_description") or item.get("snippet") or ""))
        url = str(
            item.get("url")
            or item.get("redirect_url")
            or item.get("job_url")
            or item.get("job_apply_link")
            or item.get("job_google_link")
            or ""
        )
        parsed_url = urlparse(url)
        if parsed_url.scheme not in {"https", "http"} or not parsed_url.netloc:
            url = ""
        employer = item.get("company")
        company = (
            employer.get("display_name", "")
            if isinstance(employer, dict)
            else str(employer or item.get("employer_name") or "")
        )
        source_id = item.get("id") or item.get("job_id") or url
        if not source_id:
            identity = "|".join((str(item.get("title") or ""), company, url))
            source_id = hashlib.sha256(identity.encode()).hexdigest()[:20]
        source_id = str(source_id)
        location = (
            item.get("location")
            or item.get("job_location")
            or item.get("job_city")
            or item.get("candidate_required_location")
            or ""
        )
        location_data = location if isinstance(location, dict) else {}
        country_code = (
            item.get("country_code")
            or item.get("countryCode")
            or item.get("job_country")
            or item.get("country")
            or location_data.get("country_code")
            or location_data.get("countryCode")
            or ""
        )
        if isinstance(location, dict):
            location = location.get("display_name") or location.get("name") or ""
        normalized_country = _normalize_location(str(country_code))
        country_code = next(
            (
                code
                for code, aliases in COUNTRY_ALIASES.items()
                if normalized_country == code.casefold()
                or normalized_country == _normalize_location(COUNTRY_SEARCH_NAMES[code])
                or normalized_country in {_normalize_location(alias) for alias in aliases}
            ),
            str(country_code).strip().upper(),
        )
        remote = item.get("job_is_remote")
        is_remote = remote is True or str(remote).casefold() in {
            "true", "yes", "remote",
        }
        schedule = item.get("schedule") or ("удалёнка" if is_remote else "")
        salary = item.get("salary")
        salary_from = item.get("salary_min") or item.get("job_min_salary")
        salary_to = item.get("salary_max") or item.get("job_max_salary")
        currency = item.get("salary_currency") or item.get("job_salary_currency") or ""
        if not salary and (salary_from is not None or salary_to is not None):
            salary = {"from": salary_from, "to": salary_to, "currency": currency}
        skills = item.get("skills") or []
        if isinstance(skills, str):
            skills = [s.strip() for s in skills.split(",") if s.strip()]
        return {
            "source_id": f"{source.lower()}_{source_id[:180]}",
            "title": str(item.get("title") or item.get("job_title") or item.get("name") or "Вакансия"),
            "company": company,
            "description": description[:5000],
            "requirements": "",
            "responsibilities": "",
            "skills": [str(skill)[:80] for skill in skills[:20] if skill],
            "url": url,
            "apply_url": url,
            "contacts": extract_contacts(description),
            "salary": salary,
            "location": str(location),
            "country_code": str(country_code).upper(),
            "remote": is_remote,
            "experience": str(item.get("experience") or item.get("experience_level") or ""),
            "employment": str(item.get("employment_type") or item.get("job_employment_type") or ""),
            "schedule": str(schedule),
            "source": source,
            "scraped_at": datetime.now(timezone.utc),
        }

    async def _search_adzuna(self, keyword: str, location: str, limit: int) -> list[dict]:
        country = re.sub(r"[^a-z]", "", settings.adzuna_country.lower()) or "us"
        payload = await self._source_json(
            f"https://api.adzuna.com/v1/api/jobs/{country}/search/1",
            params={
                "app_id": settings.adzuna_app_id, "app_key": settings.adzuna_app_key,
                "what": keyword, "where": location, "results_per_page": limit,
            },
        )
        items = payload.get("results") or []
        return [self._normalize_source_job("adzuna", item) for item in items[:limit] if isinstance(item, dict)]

    async def _search_jooble(self, keyword: str, location: str, limit: int) -> list[dict]:
        payload = await self._source_json(
            f"https://jooble.org/api/{quote_plus(settings.jooble_api_key)}",
            json_body={"keywords": keyword, "location": location, "page": 1},
        )
        items = payload.get("jobs") or []
        return [self._normalize_source_job("jooble", item) for item in items[:limit] if isinstance(item, dict)]

    async def _search_jsearch(self, keyword: str, location: str, limit: int) -> list[dict]:
        payload = await self._source_json(
            "https://jsearch.p.rapidapi.com/search-v2",
            params={"query": f"{keyword} {location}".strip(), "num_pages": "1"},
            headers={"X-RapidAPI-Key": settings.rapidapi_key, "X-RapidAPI-Host": "jsearch.p.rapidapi.com"},
        )
        raw_data = payload.get("data")
        if isinstance(raw_data, dict):
            items = raw_data.get("jobs") or []
        elif isinstance(raw_data, list):
            items = raw_data
        else:
            items = []
        return [self._normalize_source_job("jsearch", item) for item in items[:limit] if isinstance(item, dict)]

    async def _search_serpapi(self, keyword: str, location: str, limit: int) -> list[dict]:
        payload = await self._source_json(
            "https://serpapi.com/search.json",
            params={"engine": "google_jobs", "q": keyword, "location": location, "api_key": settings.serpapi_api_key},
        )
        items = payload.get("jobs_results") or []
        return [self._normalize_source_job("serpapi", item) for item in items[:limit] if isinstance(item, dict)]

    async def get_vacancy_details(self, vacancy: dict) -> dict:
        return {
            "title": vacancy.get("title") or "",
            "company": vacancy.get("company") or "",
            "description": vacancy.get("description") or "",
            "skills": vacancy.get("skills") or [],
            "location": vacancy.get("location") or "",
            "salary": vacancy.get("salary"),
            "experience": vacancy.get("experience") or "",
            "employment": vacancy.get("employment") or "",
            "schedule": vacancy.get("schedule") or "",
            "published_at": vacancy.get("published_at") or "",
            "url": vacancy.get("apply_url") or vacancy.get("url") or "",
            "professional_roles": [],
            "contacts": vacancy.get("contacts") or {},
            "source": vacancy.get("source") or "job board",
        }

    async def aclose(self) -> None:
        return None
