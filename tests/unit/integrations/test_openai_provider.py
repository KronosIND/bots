"""
Unit tests for integrations/text_generation/openai_provider.py.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("circuitbreaker")

from circuitbreaker import CircuitBreakerError  # noqa: E402

from integrations.text_generation import openai_provider  # noqa: E402
from integrations.text_generation.openai_provider import (  # noqa: E402
    REFUSAL_MESSAGE,
    OpenAITextProvider,
)


@pytest.fixture(autouse=True)
def reset_caches():
    openai_provider._CLIENTS.clear()
    openai_provider._BREAKERS.clear()
    yield
    openai_provider._CLIENTS.clear()
    openai_provider._BREAKERS.clear()


def _response(content):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))], usage=None
    )


def _provider(base_url="http://llm:8080/v1"):
    provider = OpenAITextProvider(base_url=base_url, api_key="k", default_model="m")
    provider.client.chat.completions.create = AsyncMock(return_value=_response("hi"))
    return provider


class TestOpenAITextProvider:
    def test_clients_shared_per_endpoint(self):
        first = OpenAITextProvider("http://llm:8080/v1", "k", "m")
        second = OpenAITextProvider("http://llm:8080/v1", "k", "m")
        other = OpenAITextProvider("http://other:8080/v1", "k", "m")

        assert first.client is second.client
        assert first._breaker is second._breaker
        assert first._breaker is not other._breaker

    async def test_prohibited_request_refused_without_model_call(self):
        provider = _provider()

        response = await provider.chat([{"role": "user", "content": "lolicon hentai"}])

        assert response.content == REFUSAL_MESSAGE
        provider.client.chat.completions.create.assert_not_awaited()

    async def test_none_content_becomes_empty_string(self):
        provider = _provider()
        provider.client.chat.completions.create.return_value = _response(None)

        response = await provider.chat([{"role": "user", "content": "hello"}])

        assert response.content == ""

    async def test_client_errors_do_not_open_circuit(self):
        provider = _provider()
        provider.client.chat.completions.create.side_effect = ValueError("bad request")

        for _ in range(openai_provider.FAILURE_THRESHOLD + 1):
            with pytest.raises(ValueError):
                await provider.chat([{"role": "user", "content": "hello"}])

        assert not provider._breaker.opened

    async def test_transient_errors_open_circuit(self):
        provider = _provider()
        provider.client.chat.completions.create.side_effect = (
            openai_provider.APITimeoutError.__new__(openai_provider.APITimeoutError)
        )

        for _ in range(openai_provider.FAILURE_THRESHOLD):
            with pytest.raises(openai_provider.APITimeoutError):
                await provider.chat([{"role": "user", "content": "hello"}])

        with pytest.raises(CircuitBreakerError):
            await provider.chat([{"role": "user", "content": "hello"}])
