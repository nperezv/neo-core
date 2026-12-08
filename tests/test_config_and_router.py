"""Tests for typed Settings and multi-tier LLMRouter."""

import pytest

from neo_core.config import Settings
from neo_core.llm.router import LLMRouter, ModelTier


def test_settings_placeholder_detection() -> None:
    cfg = Settings(
        llm_api_key="sk-or-v1-reemplazar-por-tu-clave",
        ha_token="reemplazar_por_long_lived_access_token",
    )
    assert cfg.llm_configured is False
    assert cfg.ha_configured is False

    configured = Settings(llm_api_key="sk-real-key", ha_token="real-ha-token")
    assert configured.llm_configured is True
    assert configured.ha_configured is True


def test_settings_invalid_quiet_hours_raises() -> None:
    with pytest.raises(ValueError):
        Settings(quiet_hours_start="invalid-time")


def test_llm_router_selects_tier_and_private_fallback() -> None:
    cfg = Settings(
        llm_api_key="sk-test",
        model_fast="google/gemini-3.8-flash",
        model_engineer="anthropic/claude-sonnet-5.5",
        local_model="qwen3.5:9b",
        local_ollama_url="http://10.100.99.100:11434/v1",
    )
    router = LLMRouter(cfg)

    fast = router.resolve_endpoint(ModelTier.FAST)
    assert fast.model == "google/gemini-3.8-flash"
    assert fast.tier == ModelTier.FAST

    eng = router.resolve_endpoint(ModelTier.ENGINEER)
    assert eng.model == "anthropic/claude-sonnet-5.5"
    assert eng.tier == ModelTier.ENGINEER

    priv = router.resolve_endpoint(ModelTier.ENGINEER, private_mode=True)
    assert priv.tier == ModelTier.LOCAL
    assert priv.model == "qwen3.5:9b"
    assert priv.base_url == "http://10.100.99.100:11434/v1"
