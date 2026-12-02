import asyncio
import json

import httpx
import pytest

from app.services import chat_moderation


def use_mock_transport(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    original_client = httpx.AsyncClient

    def create_client(**kwargs):
        return original_client(transport=transport, **kwargs)

    monkeypatch.setattr(chat_moderation.httpx, "AsyncClient", create_client)


def test_flagged_categories_returns_only_supported_flags(monkeypatch):
    monkeypatch.setattr(chat_moderation.settings, "openai_api_key", "test-key")

    def handler(request):
        assert request.url.path == "/v1/moderations"
        assert request.headers["Authorization"] == "Bearer test-key"
        assert json.loads(request.content) == {
            "model": chat_moderation.MODERATION_MODEL,
            "input": "A test message",
        }
        return httpx.Response(200, json={"results": [{
            "flagged": True,
            "categories": {"illicit": True, "violence": False, "unknown": True},
        }]})

    use_mock_transport(monkeypatch, handler)

    assert asyncio.run(chat_moderation.flagged_categories(" A test message ")) == ["illicit"]


def test_unflagged_messages_return_no_categories(monkeypatch):
    monkeypatch.setattr(chat_moderation.settings, "openai_api_key", "test-key")

    def handler(_request):
        return httpx.Response(200, json={"results": [{"flagged": False, "categories": {}}]})

    use_mock_transport(monkeypatch, handler)

    assert asyncio.run(chat_moderation.flagged_categories(["A safe message"])) == []


def test_moderation_rejects_malformed_provider_responses(monkeypatch):
    monkeypatch.setattr(chat_moderation.settings, "openai_api_key", "test-key")

    def handler(_request):
        return httpx.Response(200, json={"results": [{"flagged": True, "categories": None}]})

    use_mock_transport(monkeypatch, handler)

    async def check():
        with pytest.raises(chat_moderation.ChatModerationError):
            await chat_moderation.flagged_categories("A message")

    asyncio.run(check())
