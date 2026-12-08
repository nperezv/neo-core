"""Unified multi-provider LLM router (Anthropic native with Prompt Caching + OpenAI-compatible)."""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from anthropic import AsyncAnthropic
from openai import AsyncOpenAI

from neo_core.config import Settings


class ModelTier(StrEnum):
    """Cognitive tiers for routing tasks by complexity and privacy."""

    FAST = "fast"
    ENGINEER = "engineer"
    LOCAL = "local"


@dataclass(frozen=True, slots=True)
class ImageAttachment:
    """Base64 image payload for multimodal vision queries."""

    media_type: str
    base64_data: str


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    """Provider-neutral JSON-Schema tool specification."""

    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ToolCall:
    """Normalized tool invocation requested by an LLM."""

    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ToolResult:
    """Normalized tool output returned to the LLM."""

    tool_call_id: str
    name: str
    content: str
    is_error: bool = False


@dataclass(slots=True)
class ChatMessage:
    """Provider-neutral conversation turn."""

    role: str  # "user" | "assistant" | "tool_results"
    text: str = ""
    images: list[ImageAttachment] = field(default_factory=list)
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_results: list[ToolResult] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """Normalized token and prompt-cache usage metrics."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0


@dataclass(slots=True)
class LLMResponse:
    """Normalized model output across Anthropic and OpenAI-compatible backends."""

    text: str
    tool_calls: list[ToolCall]
    model: str
    provider: str
    usage: TokenUsage


@dataclass(frozen=True, slots=True)
class ModelEndpoint:
    """Resolved model identifier and API endpoint parameters."""

    provider: str
    tier: ModelTier
    model: str
    base_url: str
    api_key: str


class LLMRouter:
    """Routes completions across Anthropic native (cached) and OpenAI-compatible backends."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._openai_clients: dict[tuple[str, str], AsyncOpenAI] = {}
        self._anthropic_clients: dict[tuple[str, str], AsyncAnthropic] = {}

    def resolve_endpoint(
        self,
        tier: ModelTier = ModelTier.FAST,
        *,
        private_mode: bool = False,
    ) -> ModelEndpoint:
        """Select provider, model, and endpoint parameters for the given tier and privacy mode."""
        if private_mode or tier == ModelTier.LOCAL:
            return ModelEndpoint(
                provider="openai",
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
            provider=self._settings.resolved_provider,
            tier=tier,
            model=model,
            base_url=self._settings.llm_base_url,
            api_key=self._settings.llm_api_key,
        )

    def _get_anthropic_client(self, endpoint: ModelEndpoint) -> AsyncAnthropic:
        key = (endpoint.base_url, endpoint.api_key)
        if key not in self._anthropic_clients:
            kwargs: dict[str, Any] = {
                "api_key": endpoint.api_key,
                "timeout": self._settings.llm_timeout_seconds,
            }
            if endpoint.base_url and "anthropic.com" in endpoint.base_url:
                kwargs["base_url"] = endpoint.base_url.rstrip("/")
            self._anthropic_clients[key] = AsyncAnthropic(**kwargs)
        return self._anthropic_clients[key]

    def _get_openai_client(self, endpoint: ModelEndpoint) -> AsyncOpenAI:
        key = (endpoint.base_url, endpoint.api_key)
        if key not in self._openai_clients:
            headers = (
                {"X-Title": "NEO-Core"}
                if "openrouter.ai" in endpoint.base_url
                else None
            )
            self._openai_clients[key] = AsyncOpenAI(
                base_url=endpoint.base_url,
                api_key=endpoint.api_key or "missing-key",
                timeout=self._settings.llm_timeout_seconds,
                default_headers=headers,
            )
        return self._openai_clients[key]

    async def complete(
        self,
        messages: list[ChatMessage],
        *,
        system_prompt: str = "",
        tools: list[ToolDefinition] | None = None,
        tier: ModelTier = ModelTier.FAST,
        private_mode: bool = False,
        temperature: float = 0.4,
        max_tokens: int = 2048,
    ) -> LLMResponse:
        """Execute a chat completion with optional tool calling and prompt caching."""
        return await self._dispatch_completion(
            messages,
            system_prompt=system_prompt,
            tools=tools,
            tier=tier,
            private_mode=private_mode,
            temperature=temperature,
            max_tokens=max_tokens,
            on_text_delta=None,
        )

    async def complete_stream(
        self,
        messages: list[ChatMessage],
        *,
        system_prompt: str = "",
        tools: list[ToolDefinition] | None = None,
        tier: ModelTier = ModelTier.FAST,
        private_mode: bool = False,
        temperature: float = 0.4,
        max_tokens: int = 2048,
        on_text_delta: Callable[[str], Awaitable[None]] | None = None,
    ) -> LLMResponse:
        """Execute a streaming completion, invoking on_text_delta as tokens arrive."""
        # Respect test monkeypatches on instance `complete` if `complete_stream` isn't mocked.
        if "complete" in self.__dict__ and "complete_stream" not in self.__dict__:
            resp = await self.complete(
                messages,
                system_prompt=system_prompt,
                tools=tools,
                tier=tier,
                private_mode=private_mode,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            if resp.text and on_text_delta is not None:
                await on_text_delta(resp.text)
            return resp
        return await self._dispatch_completion(
            messages,
            system_prompt=system_prompt,
            tools=tools,
            tier=tier,
            private_mode=private_mode,
            temperature=temperature,
            max_tokens=max_tokens,
            on_text_delta=on_text_delta,
        )

    async def _dispatch_completion(
        self,
        messages: list[ChatMessage],
        *,
        system_prompt: str,
        tools: list[ToolDefinition] | None,
        tier: ModelTier,
        private_mode: bool,
        temperature: float,
        max_tokens: int,
        on_text_delta: Callable[[str], Awaitable[None]] | None,
    ) -> LLMResponse:
        endpoint = self.resolve_endpoint(tier=tier, private_mode=private_mode)
        if endpoint.tier != ModelTier.LOCAL and not self._settings.llm_configured:
            raise RuntimeError(
                "LLM API key is not configured. Set NEO_LLM_API_KEY in your .env file."
            )

        if endpoint.provider == "anthropic":
            return await self._complete_anthropic(
                endpoint=endpoint,
                messages=messages,
                system_prompt=system_prompt,
                tools=tools or [],
                max_tokens=max_tokens,
                on_text_delta=on_text_delta,
            )

        return await self._complete_openai(
            endpoint=endpoint,
            messages=messages,
            system_prompt=system_prompt,
            tools=tools or [],
            temperature=temperature,
            max_tokens=max_tokens,
            on_text_delta=on_text_delta,
        )

    async def _complete_anthropic(
        self,
        *,
        endpoint: ModelEndpoint,
        messages: list[ChatMessage],
        system_prompt: str,
        tools: list[ToolDefinition],
        max_tokens: int,
        on_text_delta: Callable[[str], Awaitable[None]] | None = None,
    ) -> LLMResponse:
        client = self._get_anthropic_client(endpoint)
        anthropic_messages = _to_anthropic_messages(messages)

        kwargs: dict[str, Any] = {
            "model": endpoint.model,
            "max_tokens": max_tokens,
            "messages": anthropic_messages,
        }
        if system_prompt:
            kwargs["system"] = [
                {
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ]
        if tools:
            serialized_tools = [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": t.input_schema,
                }
                for t in tools
            ]
            serialized_tools[-1]["cache_control"] = {"type": "ephemeral"}
            kwargs["tools"] = serialized_tools

        if on_text_delta is not None:
            async with client.messages.stream(**kwargs) as stream:
                async for delta in stream.text_stream:
                    if delta:
                        await on_text_delta(delta)
                raw = await stream.get_final_message()
        else:
            raw = await client.messages.create(**kwargs)

        return _parse_anthropic_message(raw, endpoint.model)

    async def _complete_openai(
        self,
        *,
        endpoint: ModelEndpoint,
        messages: list[ChatMessage],
        system_prompt: str,
        tools: list[ToolDefinition],
        temperature: float,
        max_tokens: int,
        on_text_delta: Callable[[str], Awaitable[None]] | None = None,
    ) -> LLMResponse:
        client = self._get_openai_client(endpoint)
        openai_messages = _to_openai_messages(messages, system_prompt)

        kwargs: dict[str, Any] = {
            "model": endpoint.model,
            "messages": openai_messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if tools:
            kwargs["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.input_schema,
                    },
                }
                for t in tools
            ]
            kwargs["tool_choice"] = "auto"

        if on_text_delta is not None:
            kwargs["stream"] = True
            text_parts: list[str] = []
            tc_acc: dict[int, dict[str, str]] = {}
            model_name = endpoint.model
            usage = TokenUsage()
            stream = await client.chat.completions.create(**kwargs)
            async for chunk in stream:
                if getattr(chunk, "model", None):
                    model_name = chunk.model
                if getattr(chunk, "usage", None):
                    usage = TokenUsage(
                        input_tokens=getattr(chunk.usage, "prompt_tokens", 0) or 0,
                        output_tokens=getattr(chunk.usage, "completion_tokens", 0) or 0,
                    )
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                content = getattr(delta, "content", None) or ""
                if content:
                    text_parts.append(content)
                    await on_text_delta(content)
                for tc_delta in getattr(delta, "tool_calls", None) or []:
                    idx = getattr(tc_delta, "index", 0) or 0
                    slot = tc_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if getattr(tc_delta, "id", None):
                        slot["id"] = tc_delta.id
                    fn = getattr(tc_delta, "function", None)
                    if fn is not None:
                        if getattr(fn, "name", None):
                            slot["name"] += fn.name
                        if getattr(fn, "arguments", None):
                            slot["arguments"] += fn.arguments
            tool_calls = _parse_openai_tool_acc(tc_acc)
            return LLMResponse(
                text="".join(text_parts).strip(),
                tool_calls=tool_calls,
                model=model_name,
                provider=endpoint.provider,
                usage=usage,
            )

        raw = await client.chat.completions.create(**kwargs)
        choice = raw.choices[0].message
        tool_calls = _parse_openai_raw_tool_calls(getattr(choice, "tool_calls", None) or [])

        usage_obj = getattr(raw, "usage", None)
        usage = TokenUsage(
            input_tokens=getattr(usage_obj, "prompt_tokens", 0) or 0,
            output_tokens=getattr(usage_obj, "completion_tokens", 0) or 0,
        )
        return LLMResponse(
            text=(choice.content or "").strip(),
            tool_calls=tool_calls,
            model=getattr(raw, "model", endpoint.model),
            provider=endpoint.provider,
            usage=usage,
        )

    async def close(self) -> None:
        """Close underlying async HTTP clients."""
        for client in self._openai_clients.values():
            await client.close()
        self._openai_clients.clear()
        for client in self._anthropic_clients.values():
            await client.close()
        self._anthropic_clients.clear()


def _parse_anthropic_message(raw: Any, fallback_model: str) -> LLMResponse:
    text_parts: list[str] = []
    tool_calls: list[ToolCall] = []
    for block in raw.content:
        btype = getattr(block, "type", "")
        if btype == "text":
            text_parts.append(block.text)
        elif btype == "tool_use":
            args = block.input if isinstance(block.input, dict) else {}
            tool_calls.append(ToolCall(id=block.id, name=block.name, arguments=args))

    usage_obj = getattr(raw, "usage", None)
    usage = TokenUsage(
        input_tokens=getattr(usage_obj, "input_tokens", 0) or 0,
        output_tokens=getattr(usage_obj, "output_tokens", 0) or 0,
        cache_read_tokens=getattr(usage_obj, "cache_read_input_tokens", 0) or 0,
        cache_creation_tokens=getattr(usage_obj, "cache_creation_input_tokens", 0) or 0,
    )
    return LLMResponse(
        text="\n".join(p for p in text_parts if p).strip(),
        tool_calls=tool_calls,
        model=getattr(raw, "model", fallback_model),
        provider="anthropic",
        usage=usage,
    )


def _safe_parse_json_args(raw_args: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw_args or "{}")
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _parse_openai_raw_tool_calls(raw_calls: list[Any]) -> list[ToolCall]:
    return [
        ToolCall(
            id=tc.id,
            name=tc.function.name,
            arguments=_safe_parse_json_args(tc.function.arguments or "{}"),
        )
        for tc in raw_calls
    ]


def _parse_openai_tool_acc(tc_acc: dict[int, dict[str, str]]) -> list[ToolCall]:
    return [
        ToolCall(
            id=tc_acc[idx]["id"],
            name=tc_acc[idx]["name"],
            arguments=_safe_parse_json_args(tc_acc[idx]["arguments"]),
        )
        for idx in sorted(tc_acc)
        if tc_acc[idx]["name"]
    ]


def _to_anthropic_messages(messages: list[ChatMessage]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role == "user":
            blocks: list[dict[str, Any]] = [
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": img.media_type,
                        "data": img.base64_data,
                    },
                }
                for img in msg.images
            ]
            if msg.text:
                blocks.append({"type": "text", "text": msg.text})
            converted.append({"role": "user", "content": blocks or [{"type": "text", "text": ""}]})
        elif msg.role == "assistant":
            blocks = []
            if msg.text:
                blocks.append({"type": "text", "text": msg.text})
            for tc in msg.tool_calls:
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": tc.id,
                        "name": tc.name,
                        "input": tc.arguments,
                    }
                )
            converted.append(
                {"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]}
            )
        elif msg.role == "tool_results":
            converted.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": r.tool_call_id,
                            "content": r.content,
                            "is_error": r.is_error,
                        }
                        for r in msg.tool_results
                    ],
                }
            )
    return converted


def _to_openai_messages(
    messages: list[ChatMessage], system_prompt: str
) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    if system_prompt:
        converted.append({"role": "system", "content": system_prompt})

    for msg in messages:
        if msg.role == "user":
            if msg.images:
                parts: list[dict[str, Any]] = [
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{img.media_type};base64,{img.base64_data}"},
                    }
                    for img in msg.images
                ]
                if msg.text:
                    parts.append({"type": "text", "text": msg.text})
                converted.append({"role": "user", "content": parts})
            else:
                converted.append({"role": "user", "content": msg.text})
        elif msg.role == "assistant":
            entry: dict[str, Any] = {"role": "assistant", "content": msg.text or None}
            if msg.tool_calls:
                entry["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)},
                    }
                    for tc in msg.tool_calls
                ]
            converted.append(entry)
        elif msg.role == "tool_results":
            for r in msg.tool_results:
                converted.append(
                    {
                        "role": "tool",
                        "tool_call_id": r.tool_call_id,
                        "content": r.content,
                    }
                )
    return converted
