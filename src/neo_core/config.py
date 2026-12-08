"""Typed configuration loaded from environment variables."""

from datetime import time
from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_LIGHT_TARGETS: dict[str, list[str]] = {
    "primera": ["light.kitchen_light_1"],
    "segunda": ["light.kitchen_light_2"],
    "dicroico1": ["light.dicroico_1"],
    "dicroico2": ["light.dicroico_2"],
    "dicroico3": ["light.dicroico_3"],
    "entrada": ["light.entrance"],
    "cocina": ["light.kitchen_light_1", "light.kitchen_light_2"],
    "ambas": ["light.kitchen_light_1", "light.kitchen_light_2"],
    "salon": ["light.dicroico_1", "light.dicroico_2", "light.dicroico_3"],
    "todas": [
        "light.dicroico_1",
        "light.dicroico_2",
        "light.dicroico_3",
        "light.entrance",
        "light.kitchen_light_1",
        "light.kitchen_light_2",
    ],
    "todas_menos_salon": [
        "light.entrance",
        "light.kitchen_light_1",
        "light.kitchen_light_2",
    ],
    "todas_menos_cocina": [
        "light.dicroico_1",
        "light.dicroico_2",
        "light.dicroico_3",
        "light.entrance",
    ],
    "todas_menos_entrada": [
        "light.dicroico_1",
        "light.dicroico_2",
        "light.dicroico_3",
        "light.kitchen_light_1",
        "light.kitchen_light_2",
    ],
    "salon_cocina": [
        "light.dicroico_1",
        "light.dicroico_2",
        "light.dicroico_3",
        "light.kitchen_light_1",
        "light.kitchen_light_2",
    ],
    "salon_entrada": [
        "light.dicroico_1",
        "light.dicroico_2",
        "light.dicroico_3",
        "light.entrance",
    ],
    "cocina_entrada": [
        "light.kitchen_light_1",
        "light.kitchen_light_2",
        "light.entrance",
    ],
}


def _parse_hhmm(value: str | time) -> time:
    if isinstance(value, time):
        return value
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Expected HH:MM time format, got: {value!r}")
    hour, minute = int(parts[0]), int(parts[1])
    return time(hour=hour, minute=minute)


class Settings(BaseSettings):
    """Runtime settings for NEO Core."""

    model_config = SettingsConfigDict(
        env_prefix="NEO_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: str = "development"
    user_name: str = "Nelson Pérez"
    user_title: str = "señor"
    timezone: str = "Europe/Madrid"
    host: str = "0.0.0.0"
    port: int = 8080

    # LLM Gateway (OpenRouter or any OpenAI-compatible endpoint)
    llm_base_url: str = "https://openrouter.ai/api/v1"
    llm_api_key: str = ""
    model_fast: str = "google/gemini-3.8-flash"
    model_engineer: str = "anthropic/claude-sonnet-5.5"

    # Optional local fallback (when gaming PC / local Ollama is online)
    local_ollama_url: str = "http://10.100.99.100:11434/v1"
    local_model: str = "qwen3.5:9b"

    max_tool_iterations: int = Field(default=8, ge=1, le=20)
    llm_timeout_seconds: float = Field(default=45.0, ge=5.0, le=300.0)

    # PostgreSQL
    pg_dsn: str = "postgresql://neo:cambiar_password_segura@localhost:5432/neo"

    # Home Assistant
    ha_url: str = "http://10.100.30.102"
    ha_token: str = ""
    ha_timeout_seconds: float = Field(default=10.0, ge=1.0, le=60.0)
    light_targets: dict[str, list[str]] = Field(
        default_factory=lambda: dict(DEFAULT_LIGHT_TARGETS)
    )

    # Quiet Hours
    quiet_hours_start: time = time(23, 30)
    quiet_hours_end: time = time(7, 30)

    # Telegram
    telegram_bot_token: str = ""
    telegram_allowed_user_ids: str = ""

    @field_validator("quiet_hours_start", "quiet_hours_end", mode="before")
    @classmethod
    def _validate_hhmm(cls, value: str | time) -> time:
        return _parse_hhmm(value)

    @property
    def ha_configured(self) -> bool:
        """Return True when a real Home Assistant token is configured."""
        return bool(self.ha_token and "reemplazar" not in self.ha_token.lower())

    @property
    def llm_configured(self) -> bool:
        """Return True when a real LLM API key is configured."""
        return bool(self.llm_api_key and "reemplazar" not in self.llm_api_key.lower())


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached settings singleton."""
    return Settings()
