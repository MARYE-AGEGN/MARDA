from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from backend.providers.base import ProviderMessage, ProviderUnavailableError
from backend.providers.gemini import GeminiProvider


def _collect(provider: GeminiProvider, messages):
    async def run() -> list[str]:
        return [chunk async for chunk in provider.stream(messages)]

    return asyncio.run(run())


def test_gemini_streams_text_and_keeps_key_out_of_url() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("x-goog-api-key")
        seen["body"] = json.loads(request.content)
        body = (
            'data: {"candidates":[{"content":{"parts":[{"text":"Hel"}]}}]}\n\n'
            'data: {"candidates":[{"content":{"parts":[{"text":"lo"}]}}]}\n\n'
        )
        return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})

    provider = GeminiProvider("secret-key", transport=httpx.MockTransport(handler))
    chunks = _collect(
        provider,
        [
            ProviderMessage("system", "Be brief."),
            ProviderMessage("user", "Hi"),
            ProviderMessage("assistant", "Hey"),
            ProviderMessage("user", "Say hello"),
        ],
    )
    assert "".join(chunks) == "Hello"
    assert "secret-key" not in str(seen["url"])
    assert seen["key"] == "secret-key"
    body = seen["body"]
    assert body["systemInstruction"]["parts"][0]["text"] == "Be brief."
    assert [c["role"] for c in body["contents"]] == ["user", "model", "user"]


def test_gemini_reports_rejected_key_and_missing_key() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(403, json={"error": {}}))
    with pytest.raises(ProviderUnavailableError):
        _collect(GeminiProvider("bad", transport=transport), [ProviderMessage("user", "Hi")])
    with pytest.raises(ProviderUnavailableError):
        _collect(GeminiProvider(""), [ProviderMessage("user", "Hi")])


def test_gemini_routes_vertex_express_aq_keys_cleanly() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("x-goog-api-key", "")
        body = 'data: {"candidates":[{"content":{"parts":[{"text":"OK"}]}}]}\n\n'
        return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})

    chunks = _collect(
        GeminiProvider("AQ.test-vertex-key", transport=httpx.MockTransport(handler)),
        [ProviderMessage("user", "Reply with OK")],
    )
    assert "".join(chunks) == "OK"
    assert seen["url"].startswith("https://aiplatform.googleapis.com/v1/publishers/google/models/")
    assert seen["key"] == "AQ.test-vertex-key"
