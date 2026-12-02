import asyncio
import json

import httpx

from app.services import admin_assistant


def test_luna_uses_configured_openai_key_and_returns_unexecuted_tool_call(monkeypatch):
    observed = {}
    client_type = httpx.AsyncClient

    def handle_request(request):
        observed["url"] = str(request.url)
        observed["authorization"] = request.headers["Authorization"]
        observed["payload"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "output": [{
                    "type": "function_call",
                    "name": "set_account_blocked",
                    "arguments": json.dumps({"email": "person@example.com", "blocked": True}),
                    "call_id": "call_1",
                }],
            },
        )

    transport = httpx.MockTransport(handle_request)

    class ClientFactory:
        def __init__(self, timeout):
            self.client = client_type(transport=transport, timeout=timeout)

        async def __aenter__(self):
            return self.client

        async def __aexit__(self, exc_type, exc_value, traceback):
            await self.client.aclose()

    monkeypatch.setattr(admin_assistant.httpx, "AsyncClient", ClientFactory)
    monkeypatch.setattr(admin_assistant.settings, "openai_api_key", "test-openai-key")
    monkeypatch.setattr(admin_assistant.settings, "openai_admin_assistant_model", "gpt-6-luna")

    result = asyncio.run(admin_assistant.generate_response(
        [{"role": "user", "content": "Block person@example.com"}],
        {"site_settings": {}, "overview": {}},
    ))

    assert observed["url"] == "https://api.openai.com/v1/responses"
    assert observed["authorization"] == "Bearer test-openai-key"
    assert observed["payload"]["model"] == "gpt-6-luna"
    assert observed["payload"]["store"] is False
    assert result["tool_call"]["name"] == "set_account_blocked"
    assert result["tool_call"]["arguments"]["blocked"] is True
