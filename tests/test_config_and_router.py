"""Tests for typed Settings and multi-provider LLMRouter."""

import inspect
from types import SimpleNamespace

import pytest
from anthropic.resources.messages import AsyncMessages

from neo_core.config import Settings
from neo_core.llm.router import (
    ChatMessage,
    ImageAttachment,
    LLMRouter,
    ModelTier,
    ToolCall,
    ToolDefinition,
    ToolResult,
    _to_anthropic_messages,
    _to_openai_messages,
)


def test_settings_placeholder_and_provider_detection() -> None:
    cfg = Settings(
        llm_api_key="sk-ant-replace-with-your-key",
        ha_token="replace_with_long_lived_access_token",
    )
    assert cfg.llm_configured is False
    assert cfg.ha_configured is False
    assert cfg.resolved_provider == "anthropic"

    or_cfg = Settings(
        llm_api_key="sk-or-v1-real",
        llm_base_url="https://openrouter.ai/api/v1",
        ha_token="real-ha-token",
    )
    assert or_cfg.llm_configured is True
    assert or_cfg.ha_configured is True
    assert or_cfg.resolved_provider == "openai"


def test_settings_invalid_quiet_hours_raises() -> None:
    with pytest.raises(ValueError):
        Settings(quiet_hours_start="invalid-time")


def test_llm_router_selects_tier_and_private_fallback() -> None:
    cfg = Settings(
        llm_api_key="sk-ant-real",
        model_fast="claude-haiku-5-5",
        model_engineer="claude-sonnet-5.5",
        local_model="qwen3.5:9b",
        local_ollama_url="http://10.100.99.100:11434/v1",
    )
    router = LLMRouter(cfg)

    fast = router.resolve_endpoint(ModelTier.FAST)
    assert fast.provider == "anthropic"
    assert fast.model == "claude-haiku-5-5"

    eng = router.resolve_endpoint(ModelTier.ENGINEER)
    assert eng.model == "claude-sonnet-5.5"

    priv = router.resolve_endpoint(ModelTier.ENGINEER, private_mode=True)
    assert priv.provider == "openai"
    assert priv.tier == ModelTier.LOCAL
    assert priv.model == "qwen3.5:9b"


def test_message_converters_handle_images_and_tools() -> None:
    msgs = [
        ChatMessage(
            role="user",
            text="Check this error",
            images=[ImageAttachment(media_type="image/png", base64_data="AAAA")],
        ),
        ChatMessage(
            role="assistant",
            text="",
            tool_calls=[ToolCall(id="tc_1", name="get_weather", arguments={})],
        ),
        ChatMessage(
            role="tool_results",
            tool_results=[ToolResult(tool_call_id="tc_1", name="get_weather", content="{}")],
        ),
    ]

    ant = _to_anthropic_messages(msgs)
    assert ant[0]["content"][0]["type"] == "image"
    assert ant[1]["content"][0]["type"] == "tool_use"
    assert ant[2]["content"][0]["type"] == "tool_result"

    oai = _to_openai_messages(msgs, "sys")
    assert oai[0] == {"role": "system", "content": "sys"}
    assert oai[1]["content"][0]["type"] == "image_url"
    assert oai[2]["tool_calls"][0]["function"]["name"] == "get_weather"
    assert oai[3]["role"] == "tool"


@pytest.mark.asyncio
async def test_anthropic_complete_matches_real_sdk_signature(monkeypatch) -> None:
    cfg = Settings(llm_api_key="sk-ant-test")
    router = LLMRouter(cfg)
    captured_kwargs: dict = {}

    class DummyMessages:
        async def create(self, **kwargs):
            inspect.signature(AsyncMessages.create).bind(None, **kwargs)
            captured_kwargs.update(kwargs)
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text="A su servicio, señor.")],
                model="claude-haiku-5-5",
                usage=SimpleNamespace(
                    input_tokens=50,
                    output_tokens=12,
                    cache_read_input_tokens=40,
                    cache_creation_input_tokens=0,
                ),
            )

    dummy_client = SimpleNamespace(messages=DummyMessages(), close=lambda: None)
    monkeypatch.setattr(router, "_get_anthropic_client", lambda _ep: dummy_client)

    tools = [
        ToolDefinition(
            name="get_weather",
            description="Get weather",
            input_schema={"type": "object", "properties": {}},
        )
    ]
    res = await router.complete(
        [ChatMessage(role="user", text="hola neo")],
        system_prompt="You are NEO.",
        tools=tools,
    )
    assert res.text == "A su servicio, señor."
    assert "temperature" not in captured_kwargs
    assert captured_kwargs["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert captured_kwargs["tools"][0]["cache_control"] == {"type": "ephemeral"}
