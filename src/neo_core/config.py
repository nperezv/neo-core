"""Typed configuration loaded from environment variables."""

import re
from datetime import time
from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_SIGNED_INT_RE = re.compile(r"^[+-]?\d+$")


def _normalize_signed_unit(value: str, unit: str, label: str) -> str:
    raw = value.strip()
    if raw.lower().endswith(unit.lower()):
        raw = raw[: -len(unit)].strip()
    if not _SIGNED_INT_RE.fullmatch(raw):
        raise ValueError(
            f"Invalid TTS {label} {value!r}; expected format like '-6{unit}' or '+0{unit}'."
        )
    return f"{int(raw):+d}{unit}"


def normalize_tts_rate(value: str) -> str:
    """Normalize speech rate into edge-tts format ('+N%' / '-N%')."""
    return _normalize_signed_unit(value, "%", "rate")


def normalize_tts_pitch(value: str) -> str:
    """Normalize speech pitch into edge-tts format ('+NHz' / '-NHz')."""
    return _normalize_signed_unit(value, "Hz", "pitch")


DEFAULT_LIGHT_TARGETS: dict[str, list[str]] = {
    "kitchen_1": ["light.kitchen_light_1"],
    "kitchen_2": ["light.kitchen_light_2"],
    "spot_1": ["light.dicroico_1"],
    "spot_2": ["light.dicroico_2"],
    "spot_3": ["light.dicroico_3"],
    "entrance": ["light.entrance"],
    "kitchen": ["light.kitchen_light_1", "light.kitchen_light_2"],
    "living_room": ["light.dicroico_1", "light.dicroico_2", "light.dicroico_3"],
    "all": [
        "light.dicroico_1",
        "light.dicroico_2",
        "light.dicroico_3",
        "light.entrance",
        "light.kitchen_light_1",
        "light.kitchen_light_2",
    ],
    "all_except_living_room": [
        "light.entrance",
        "light.kitchen_light_1",
        "light.kitchen_light_2",
    ],
    "all_except_kitchen": [
        "light.dicroico_1",
        "light.dicroico_2",
        "light.dicroico_3",
        "light.entrance",
    ],
    "all_except_entrance": [
        "light.dicroico_1",
        "light.dicroico_2",
        "light.dicroico_3",
        "light.kitchen_light_1",
        "light.kitchen_light_2",
    ],
    "living_room_kitchen": [
        "light.dicroico_1",
        "light.dicroico_2",
        "light.dicroico_3",
        "light.kitchen_light_1",
        "light.kitchen_light_2",
    ],
    "living_room_entrance": [
        "light.dicroico_1",
        "light.dicroico_2",
        "light.dicroico_3",
        "light.entrance",
    ],
    "kitchen_entrance": [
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
    user_language: str = "Spanish"
    timezone: str = "Europe/Madrid"
    host: str = "0.0.0.0"
    port: int = 8080

    # LLM Provider & Models
    llm_provider: Literal["auto", "anthropic", "openai"] = "auto"
    llm_base_url: str = "https://api.anthropic.com"
    llm_api_key: str = ""
    model_fast: str = "claude-haiku-5-5"
    model_engineer: str = "claude-sonnet-5-5"

    # Optional local fallback (when gaming PC / local Ollama is online)
    local_ollama_url: str = "http://10.100.99.100:11434/v1"
    local_model: str = "qwen3.5:9b"

    max_tool_iterations: int = Field(default=8, ge=1, le=20)
    llm_timeout_seconds: float = Field(default=45.0, ge=5.0, le=300.0)

    # PostgreSQL
    pg_dsn: str = ""
    pg_required: bool = False

    # Home Assistant
    ha_url: str = "http://10.100.30.102"
    ha_token: str = ""
    ha_timeout_seconds: float = Field(default=10.0, ge=1.0, le=60.0)
    light_targets: dict[str, list[str]] = Field(default_factory=lambda: dict(DEFAULT_LIGHT_TARGETS))

    # Weather (Open-Meteo)
    weather_city: str = "Madrid"
    weather_lat: float = 40.4168
    weather_lon: float = -3.7038

    # Quiet Hours
    quiet_hours_start: time = time(23, 30)
    quiet_hours_end: time = time(7, 30)

    # Conversational cues only. These never schedule an alarm or change a protocol.
    rest_suggestions: bool = True
    rest_after: time = time(23, 30)
    break_after_minutes: int = Field(default=90, ge=30, le=480)

    # Telegram
    telegram_bot_token: str = ""
    telegram_allowed_user_ids: str = ""
    approval_telegram_user_id: int | None = None
    approval_ttl_seconds: int = Field(default=120, ge=30, le=600)
    owner_voice_dir: str = ""
    owner_audio_models: str = ""
    hud_https_ip: str = ""

    # Voice, TTS & Home Assistant Satellite Readiness
    tts_enabled: bool = True
    tts_provider: Literal["edge", "azure"] = "edge"
    azure_speech_region: str = ""
    azure_speech_key: str = Field(default="", repr=False)
    tts_prewarm: bool = False
    family_device_token: str = Field(default="", repr=False)
    family_stt_model: str = ""
    family_speaker_model: str = ""
    family_profiles: str = ""
    family_light_targets: list[str] = Field(default_factory=list)
    tts_voice: str = "es-ES-AlvaroNeural"
    tts_rate: str = "+0%"
    tts_pitch: str = "+0Hz"
    public_base_url: str = "http://10.100.30.106:8080"
    ha_media_player: str = ""
    ha_calendars: list[str] = Field(default_factory=list)
    travel_routes: dict[str, str] = Field(default_factory=dict)
    routine_light_target: str = "living_room"
    routine_brightness: int = Field(default=40, ge=1, le=100)
    routine_transition_seconds: int = Field(default=5, ge=0, le=60)
    assist_api_token: str = ""

    # Web Research (Mark II)
    searxng_url: str = ""
    web_timeout_seconds: float = Field(default=12.0, ge=2.0, le=60.0)

    # Infrastructure Watchdog (Mark II)
    watchdog_enabled: bool = True
    watchdog_interval_seconds: int = Field(default=300, ge=30, le=3600)
    docker_socket_path: str = "/var/run/docker.sock"
    watchdog_ha_entities: str = ""
    watchdog_disk_warn_pct: int = Field(default=85, ge=50, le=99)
    watchdog_mem_warn_pct: int = Field(default=90, ge=50, le=99)
    pve_url: str = ""
    pve_token_id: str = ""
    pve_token_secret: str = ""
    pve_verify_ssl: bool = False

    # Sandbox Coding Workshop (Mark II)
    workspace_root: str = "/workspace"
    workspace_uid: int | None = None
    workspace_gid: int | None = None
    sandbox_socket_path: str = "/run/neo-sandbox/runner.sock"
    sandbox_timeout_seconds: int = Field(default=30, ge=5, le=120)
    sandbox_allow_local_fallback: bool = False

    # Git Playbook Remote Sync (Mark II: optional remote + token for workspace_git push/pull)
    git_playbooks_repo_url: str = ""
    git_username: str = "x-access-token"
    git_token: str = ""

    # AWX / Ansible Copilot (Mark II: Read inspection + confirmed template/job automation)
    awx_url: str = ""
    awx_token: str = ""
    awx_username: str = ""
    awx_password: str = ""
    awx_verify_ssl: bool = False
    awx_timeout_seconds: float = Field(default=12.0, ge=2.0, le=60.0)
    awx_allow_write: bool = False

    # Proxmox VE Lab Orchestrator (Mark II Extension — Pool- & VMID-isolated)
    pve_lab_url: str = ""
    pve_lab_token_id: str = ""
    pve_lab_token_secret: str = ""
    pve_lab_verify_ssl: bool | None = None
    pve_lab_pool: str = "neo-lab"
    pve_lab_vmid_min: int = Field(default=9000, ge=100, le=999999)
    pve_lab_vmid_max: int = Field(default=9999, ge=100, le=999999)
    pve_lab_timeout_seconds: float = Field(default=20.0, ge=5.0, le=120.0)
    pve_lab_ssh_public_key: str = ""
    lab_secrets_dir: str = ""
    pve_managed_vmids: str = ""
    pve_lab_bridge: str = "vmbr0"
    pve_lab_vlan_tag: int | None = Field(default=None, ge=1, le=4094)
    pve_lab_worker_name: str = "docker-worker"
    pve_lab_worker_distro: str = "rocky9"
    pve_lab_worker_memory_mb: int = Field(default=2048, ge=512, le=16384)
    pve_lab_worker_disk_gb: int = Field(default=40, ge=16, le=200)
    pve_lab_worker_http_port: int = Field(default=8877, ge=1024, le=65535)
    pve_lab_worker_browser_image: str = "mcr.microsoft.com/playwright/python:v1.50.0-noble"
    pve_lab_ssh_timeout_seconds: int = Field(default=120, ge=5, le=600)

    # Optional OPNsense Read-Only DHCP/ARP Lookup (fallback IP discovery for Cloud-Init VMs)
    opnsense_url: str = ""
    opnsense_api_key: str = ""
    opnsense_api_secret: str = ""
    opnsense_verify_ssl: bool = False

    # Background Subagent Jobs (Mark II)
    bg_max_concurrent_jobs: int = Field(default=3, ge=1, le=10)
    bg_job_timeout_seconds: int = Field(default=300, ge=30, le=1800)

    @field_validator("quiet_hours_start", "quiet_hours_end", mode="before")
    @classmethod
    def _validate_hhmm(cls, value: str | time) -> time:
        return _parse_hhmm(value)

    @field_validator("tts_rate", mode="before")
    @classmethod
    def _validate_tts_rate(cls, value: str) -> str:
        return normalize_tts_rate(str(value))

    @field_validator("tts_pitch", mode="before")
    @classmethod
    def _validate_tts_pitch(cls, value: str) -> str:
        return normalize_tts_pitch(str(value))

    @field_validator("pve_lab_vlan_tag", mode="before")
    @classmethod
    def _validate_optional_vlan(cls, value: object) -> int | None:
        if value is None or str(value).strip() == "":
            return None
        return int(str(value).strip())

    @property
    def resolved_provider(self) -> Literal["anthropic", "openai"]:
        """Determine whether to use the native Anthropic SDK or OpenAI-compatible client."""
        if self.llm_provider != "auto":
            return self.llm_provider
        if self.llm_api_key.startswith("sk-ant-") or "anthropic.com" in self.llm_base_url:
            return "anthropic"
        return "openai"

    @property
    def ha_configured(self) -> bool:
        """Return True when a real Home Assistant token is configured."""
        lowered = self.ha_token.lower()
        return bool(self.ha_token and "replace" not in lowered and "reemplazar" not in lowered)

    @property
    def llm_configured(self) -> bool:
        """Return True when a real LLM API key is configured."""
        lowered = self.llm_api_key.lower()
        return bool(self.llm_api_key and "replace" not in lowered and "reemplazar" not in lowered)

    @property
    def pg_configured(self) -> bool:
        """Return True when a real Postgres DSN is configured."""
        lowered = self.pg_dsn.lower()
        return bool(
            self.pg_dsn and "change_secure" not in lowered and "cambiar_password" not in lowered
        )

    @property
    def telegram_configured(self) -> bool:
        """Return True when a Telegram bot token is configured."""
        return bool(self.telegram_bot_token.strip())

    @property
    def pve_configured(self) -> bool:
        """Return True when Proxmox VE read-only API token settings are configured."""
        secret = self.pve_token_secret.strip().lower()
        return bool(
            self.pve_url.strip()
            and self.pve_token_id.strip()
            and secret
            and "replace" not in secret
        )

    @property
    def awx_configured(self) -> bool:
        """Return True when AWX URL and non-placeholder credentials are configured."""
        if not self.awx_url.strip():
            return False
        token = self.awx_token.strip().lower()
        has_token = bool(token and "replace" not in token and "reemplazar" not in token)
        pwd = self.awx_password.strip().lower()
        has_basic = bool(
            self.awx_username.strip() and pwd and "replace" not in pwd and "reemplazar" not in pwd
        )
        return has_token or has_basic

    @property
    def effective_pve_lab_url(self) -> str:
        """Return dedicated Lab Proxmox URL or fall back to NEO_PVE_URL."""
        return (self.pve_lab_url or self.pve_url).strip()

    @property
    def effective_pve_lab_verify_ssl(self) -> bool:
        """Return Lab TLS verification override or fall back to NEO_PVE_VERIFY_SSL."""
        return self.pve_verify_ssl if self.pve_lab_verify_ssl is None else self.pve_lab_verify_ssl

    @property
    def git_playbooks_configured(self) -> bool:
        """Return True when a default Git remote URL for playbooks is configured."""
        return bool(self.git_playbooks_repo_url.strip())

    @property
    def opnsense_configured(self) -> bool:
        """Return True when OPNsense API credentials are configured for DHCP/ARP IP lookup."""
        secret = self.opnsense_api_secret.strip().lower()
        return bool(
            self.opnsense_url.strip()
            and self.opnsense_api_key.strip()
            and secret
            and "replace" not in secret
        )

    @property
    def pve_lab_configured(self) -> bool:
        """Return True when dedicated Proxmox Lab token settings are valid."""
        secret = self.pve_lab_token_secret.strip().lower()
        return bool(
            self.effective_pve_lab_url
            and self.pve_lab_token_id.strip()
            and secret
            and "replace" not in secret
            and "reemplazar" not in secret
            and self.pve_lab_pool.strip()
            and self.pve_lab_vmid_min <= self.pve_lab_vmid_max
        )

    @property
    def managed_pve_vmid_set(self) -> set[int]:
        """Parse comma-separated non-lab VMIDs opted into non-destructive management."""
        result: set[int] = set()
        for raw in self.pve_managed_vmids.split(","):
            cleaned = raw.strip()
            if cleaned.isdigit() and int(cleaned) >= 100:
                result.add(int(cleaned))
        return result

    @property
    def watched_ha_entities(self) -> list[str]:
        """Parse optional comma-separated extra HA entity IDs to monitor."""
        return [item.strip() for item in self.watchdog_ha_entities.split(",") if item.strip()]

    @property
    def allowed_telegram_ids(self) -> set[int]:
        """Parse comma-separated Telegram user IDs allowed to control NEO."""
        result: set[int] = set()
        for raw in self.telegram_allowed_user_ids.split(","):
            cleaned = raw.strip()
            if cleaned.lstrip("-").isdigit():
                result.add(int(cleaned))
        return result


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached settings singleton."""
    return Settings()
