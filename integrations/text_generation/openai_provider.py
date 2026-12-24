"""
OpenAI-compatible Text Generation Provider.
Works with both official OpenAI and LocalAI/OpenClaw endpoints.
"""

from typing import Dict, Any, List, Optional, Tuple
import logging
from circuitbreaker import CircuitBreaker, CircuitBreakerError
from openai import (
    APIConnectionError,
    APITimeoutError,
    AsyncOpenAI,
    InternalServerError,
    RateLimitError,
)

from integrations.ai_interface import TextAIProvider, AIRequest, AIResponse

logger = logging.getLogger(__name__)

REFUSAL_MESSAGE = "I can't help with that."
REQUEST_TIMEOUT_S = 120.0
MAX_RETRIES = 1
FAILURE_THRESHOLD = 5
RECOVERY_TIMEOUT_S = 60

# Only backend/transport failures should open the circuit; client errors (e.g. 400s caused by
# a user's oversized prompt) must not take the endpoint away from everyone.
TRANSIENT_ERRORS = (APIConnectionError, APITimeoutError, InternalServerError, RateLimitError)

# Shared per endpoint so callers that construct a provider per request neither leak HTTP
# connection pools nor reset the circuit breaker.
_CLIENTS: Dict[Tuple[str, str], AsyncOpenAI] = {}
_BREAKERS: Dict[str, CircuitBreaker] = {}


def _get_client(base_url: str, api_key: str) -> AsyncOpenAI:
    key = (base_url or "", api_key or "")
    client = _CLIENTS.get(key)
    if client is None:
        client = AsyncOpenAI(
            base_url=base_url,
            api_key=api_key,
            timeout=REQUEST_TIMEOUT_S,
            max_retries=MAX_RETRIES,
        )
        _CLIENTS[key] = client
    return client


def _get_breaker(base_url: str) -> CircuitBreaker:
    key = base_url or ""
    breaker = _BREAKERS.get(key)
    if breaker is None:
        breaker = CircuitBreaker(
            failure_threshold=FAILURE_THRESHOLD,
            recovery_timeout=RECOVERY_TIMEOUT_S,
            expected_exception=TRANSIENT_ERRORS,
            name=f"openai-text:{key}",
        )
        _BREAKERS[key] = breaker
    return breaker


async def close_all_clients() -> None:
    """Close all cached OpenAI clients (call on shutdown)."""
    clients = list(_CLIENTS.values())
    _CLIENTS.clear()
    for client in clients:
        try:
            await client.close()
        except Exception as e:
            logger.warning(f"Error closing OpenAI client: {e}")


def _last_user_text(messages: List[Dict[str, Any]]) -> str:
    for message in reversed(messages):
        if message.get("role") == "user" and isinstance(message.get("content"), str):
            return message["content"]
    return ""


class OpenAITextProvider(TextAIProvider):
    """Provider for OpenAI-compatible chat endpoints."""
    
    def __init__(self, base_url: str, api_key: str, default_model: str):
        self.base_url = base_url
        self.client = _get_client(base_url, api_key)
        self.default_model = default_model
        self._breaker = _get_breaker(base_url)
        
    async def generate(self, request: AIRequest) -> AIResponse:
        """Fallback for simple prompt generation."""
        messages = [{"role": "user", "content": request.prompt}]
        return await self.chat(messages, **(request.options or {}))

    async def chat(self, messages: List[Dict[str, str]], **kwargs) -> AIResponse:
        """Execute chat completion with circuit breaker.

        Requests for sexual content involving minors are refused without calling the model.
        """
        model = kwargs.get("model", self.default_model)

        from utils.sanitization import contains_prohibited_minor_content

        if contains_prohibited_minor_content(_last_user_text(messages)):
            logger.warning("Refused prohibited content request (model not called)")
            return AIResponse(
                content=REFUSAL_MESSAGE,
                provider_metadata={"model": model, "refused": True},
            )

        if self._breaker.opened:
            raise CircuitBreakerError(self._breaker)
        return await self._breaker.call_async(self._chat, messages, **kwargs)

    async def _chat(self, messages: List[Dict[str, str]], **kwargs) -> AIResponse:
        model = kwargs.get("model", self.default_model)
        try:
            response = await self.client.chat.completions.create(
                model=model,
                messages=messages,
                **{k: v for k, v in kwargs.items() if k != "model"}
            )
            content = response.choices[0].message.content if response.choices else None
            return AIResponse(
                content=content or "",
                raw_response=response,
                provider_metadata={"model": model, "usage": getattr(response, "usage", None)}
            )
        except Exception as e:
            logger.error(f"OpenAI chat error (model={model}): {e}")
            raise

    async def health_check(self) -> bool:
        """Verify endpoint connectivity by fetching models."""
        try:
            await self.client.models.list()
            return True
        except Exception as e:
            logger.warning(f"OpenAITextProvider health check failed: {e}")
            return False
