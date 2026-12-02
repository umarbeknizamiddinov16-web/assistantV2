import logging

import httpx

from app.config import settings

log = logging.getLogger(__name__)

MODERATION_MODEL = "omni-moderation-latest"
KNOWN_CATEGORIES = {
    "harassment",
    "harassment/threatening",
    "hate",
    "hate/threatening",
    "illicit",
    "illicit/violent",
    "self-harm",
    "self-harm/intent",
    "self-harm/instructions",
    "sexual",
    "sexual/minors",
    "violence",
    "violence/graphic",
}


class ChatModerationError(Exception):
    """The chat safety classification could not be completed."""


async def flagged_categories(texts: str | list[str]) -> list[str]:
    inputs = [texts] if isinstance(texts, str) else texts
    inputs = [text.strip() for text in inputs if text and text.strip()]
    if not inputs:
        return []
    if not settings.openai_api_key.strip():
        raise ChatModerationError("OPENAI_API_KEY is not configured.")

    payload = {
        "model": MODERATION_MODEL,
        "input": inputs[0] if len(inputs) == 1 else inputs,
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0)) as client:
            response = await client.post(
                "https://api.openai.com/v1/moderations",
                headers={"Authorization": f"Bearer {settings.openai_api_key}"},
                json=payload,
            )
    except httpx.HTTPError as exc:
        log.warning("Chat moderation request failed (%s)", type(exc).__name__)
        raise ChatModerationError("Chat moderation service is unavailable.") from exc

    if response.status_code >= 400:
        log.warning("Chat moderation request failed with HTTP %s", response.status_code)
        raise ChatModerationError(f"Chat moderation returned HTTP {response.status_code}.")

    try:
        results = response.json()["results"]
        if not isinstance(results, list):
            raise TypeError("results is not a list")
        if len(results) != len(inputs):
            raise TypeError("result count does not match input count")
    except (ValueError, KeyError, TypeError) as exc:
        raise ChatModerationError("Chat moderation returned an invalid response.") from exc

    categories = set()
    for result in results:
        if not isinstance(result, dict) or not isinstance(result.get("flagged"), bool):
            raise ChatModerationError("Chat moderation returned an invalid result.")
        result_categories = result.get("categories")
        if not isinstance(result_categories, dict):
            raise ChatModerationError("Chat moderation returned invalid categories.")
        if not result["flagged"]:
            continue
        flagged = [
            category
            for category, is_flagged in result_categories.items()
            if category in KNOWN_CATEGORIES and is_flagged is True
        ]
        categories.update(flagged or ["other_potentially_harmful"])
    return sorted(categories)
