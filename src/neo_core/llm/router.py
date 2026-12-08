"""Multi-tier LLM router supporting OpenRouter, direct OpenAI-compatible APIs, and local Ollama."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from openai import AsyncOpenAI

from neo_core.config import Settings


class ModelTier(StrEnum):
    """Cognitive tiers for routing tasks by complexity and privacy."""

    FAST = "fast"
    ENGINEER = "engineer"
    LOCAL = "local"


@dataclass(frozen=True, slots=True)
class ModelEndpoint:
    """Resolved model identifier and API endpoint parameters."""

    tier: ModelTier
    model: str
    base_url: str
    api_key: str


class LLMRouter:
    """Routes chat and tool-calling requests across fast, engineer, and local tiers."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._clients: dict[tuple[str, str], AsyncOpenAI] = {}

    def resolve_endpoint(
        self,
        tier: ModelTier = ModelTier.FAST,
        *,
        private_mode: bool = False,
    ) -> ModelEndpoint:
        """Select the target model and endpoint for the given tier and privacy mode."""
        if private_mode or tier == ModelTier.LOCAL:
            return ModelEndpoint(
                tier=ModelTier.LOCAL,
                model=self._settings.local_model,
                base_url=self._settings.local_ollama_url,
                api_key="ollama",
            )

        model = (
            self._settings.model_engineer
            if tier == ModelTier.ENGINEER
            else self._settings.model_fast
        )
        return ModelEndpoint(
            tier=tier,
            model=model,
            base_url=self._settings.llm_base_url,
            api_key=self._settings.llm_api_key,
        )

    def _get_client(self, endpoint: ModelEndpoint) -> AsyncOpenAI:
        cache_key = (endpoint.base_url, endpoint.api_key)
        if cache_key not in self._clients:
            headers = (
                {"X-Title": "NEO-Core"}
                if "openrouter.ai" in endpoint.base_url
                else {}
            )
            self._clients[cache_key] = AsyncOpenAI(
                base_url=endpoint.base_url,
                api_key=endpoint.api_key or "missing-key",
                timeout=self._settings.llm_timeout_seconds,
                default_headers=headers or None,
            )
        return self._clients[cache_key]

    async def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        tier: ModelTier = ModelTier.FAST,
        private_mode: bool = False,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.4,
    ) -> Any:
        """Execute a chat completion request against the resolved tier endpoint."""
        endpoint = self.resolve_endpoint(tier=tier, private_mode=private_mode)
        if endpoint.tier != ModelTier.LOCAL and not self._settings.llm_configured:
            raise RuntimeError(
                "LLM API key is not configured. Set NEO_LLM_API_KEY in your .env file."
            )

        client = self._get_client(endpoint)
        kwargs: dict[str, Any] = {
            "model": endpoint.model,
            "messages": messages,
            "temperature": temperature,
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"

        return await client.chat.completions.create(**kwargs)

    async def close(self) -> None:
        """Close underlying async HTTP clients."""
        for client in self._clients.values():
            await client.close()
        self._clients.clear()
