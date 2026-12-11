"""Unconstrained cognitive loop with live context injection and tool execution."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from neo_core.config import Settings
from neo_core.core.protocols import ProtocolManager
from neo_core.db.store import NeoStore
from neo_core.llm.router import (
    ChatMessage,
    ImageAttachment,
    LLMRouter,
    ModelTier,
    TokenUsage,
    ToolResult,
)
from neo_core.prompts.jarvis_persona import (
    LiveContext,
    build_live_context_block,
    build_static_system_prompt,
)
from neo_core.tools.home_assistant import HomeAssistantClient
from neo_core.tools.registry import ToolRegistry

_ENGINEERING_HINTS: tuple[str, ...] = (
    "playbook",
    "awx",
    "ansible",
    "terraform",
    "kubernetes",
    "dockerfile",
    "docker-compose",
    "arquitectura",
    "programa",
    "código",
    "codigo",
    "script",
    "python",
    "golang",
    "rust",
    "bash",
    "sql",
    "debug",
    "stack trace",
    "investiga",
    "proxmox",
    "systemd",
    "ansible-lint",
    "sandbox",
    "workspace",
    "pytest",
    "repositorio",
    "github",
    "refactor",
    "cloud-init",
    "laboratorio",
    "snapshot",
)


@dataclass(slots=True)
class AgentReply:
    """Final cognitive response plus execution telemetry."""

    text: str
    model_used: str
    provider: str
    tier: str
    tools_used: list[str] = field(default_factory=list)
    usage: TokenUsage = field(default_factory=TokenUsage)


class NeoAgent:
    """Orchestrates multi-turn reasoning, tool execution, and memory persistence."""

    def __init__(
        self,
        settings: Settings,
        store: NeoStore,
        router: LLMRouter,
        protocols: ProtocolManager,
        tools: ToolRegistry,
        ha: HomeAssistantClient | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._router = router
        self._protocols = protocols
        self._tools = tools
        self._ha = ha
        self._tz = ZoneInfo(settings.timezone)

    def select_tier(
        self,
        user_text: str,
        *,
        requested_tier: str = "auto",
        has_images: bool = False,
    ) -> tuple[ModelTier, bool]:
        """Choose model tier and privacy flag based on protocol, request, and task complexity."""
        spec = self._protocols.current_spec
        if spec.private_mode:
            return ModelTier.LOCAL, True

        if requested_tier in {
            ModelTier.FAST.value,
            ModelTier.ENGINEER.value,
            ModelTier.LOCAL.value,
        }:
            return ModelTier(requested_tier), False

        if spec.preferred_model_tier == ModelTier.ENGINEER.value:
            return ModelTier.ENGINEER, False

        lowered = user_text.lower()
        if has_images or any(hint in lowered for hint in _ENGINEERING_HINTS):
            return ModelTier.ENGINEER, False

        return ModelTier.FAST, False

    async def _gather_live_context(self) -> LiveContext:
        now = datetime.now(self._tz)
        quiet = self._protocols.effective_quiet_hours(
            now.time(),
            self._settings.quiet_hours_start,
            self._settings.quiet_hours_end,
        )
        lights_summary = "not configured"
        if self._ha is not None:
            try:
                snapshot = await self._ha.get_lights_snapshot()
                on_names = [s.entity_id.split(".", 1)[-1] for s in snapshot if s.state == "on"]
                unavail = [s.entity_id for s in snapshot if s.state in {"unavailable", "unknown"}]
                if not on_names and not unavail:
                    lights_summary = "all off"
                else:
                    parts = []
                    if on_names:
                        parts.append("on: " + ", ".join(on_names))
                    if unavail:
                        parts.append("unavailable: " + ", ".join(unavail))
                    lights_summary = "; ".join(parts)
            except Exception:
                lights_summary = "error querying Home Assistant"

        queued_events = await self._store.get_queued_events(limit=50)
        pending_agenda = await self._store.list_agenda_items(status="pending", limit=50)
        presence = (
            "away"
            if self._protocols.active_protocol == "away_guard"
            else "sleeping"
            if self._protocols.active_protocol == "sleep_mode"
            else "home"
        )
        return LiveContext(
            active_protocol=self._protocols.active_protocol,
            presence=presence,
            active_project=self._protocols.active_project,
            lights_summary=lights_summary,
            pending_night_events=len(queued_events),
            pending_agenda_items=len(pending_agenda),
            quiet_hours_active=quiet,
        )

    def _format_history_message(self, row: dict[str, Any]) -> str:
        """Stamp historical user turns with their local time so state shifts read coherently."""
        content = str(row.get("content", ""))
        if row.get("role") != "user":
            return content
        raw_ts = row.get("created_at")
        if not raw_ts:
            return content
        try:
            dt = (
                raw_ts
                if isinstance(raw_ts, datetime)
                else datetime.fromisoformat(str(raw_ts))
            )
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=self._tz)
            local_label = dt.astimezone(self._tz).strftime("%Y-%m-%d %H:%M")
            return f"[Turn @ {local_label}]\n{content}"
        except (TypeError, ValueError):
            return content

    async def chat(
        self,
        user_text: str,
        *,
        session_id: str = "default",
        channel: str = "web",
        images: list[ImageAttachment] | None = None,
        requested_tier: str = "auto",
        on_text_delta: Callable[[str], Awaitable[None]] | None = None,
        on_tool_start: Callable[[str], Awaitable[None]] | None = None,
        exclude_tools: set[str] | None = None,
    ) -> AgentReply:
        """Process a user turn with open reasoning, tool calls, and optional token streaming."""
        img_list = images or []
        tier, private_mode = self.select_tier(
            user_text, requested_tier=requested_tier, has_images=bool(img_list)
        )
        static_prompt = build_static_system_prompt(self._settings)
        live_ctx = await self._gather_live_context()
        live_block = build_live_context_block(self._settings, live_ctx)

        history_rows = await self._store.get_recent_messages(session_id, limit=14)
        messages: list[ChatMessage] = [
            ChatMessage(role=row["role"], text=self._format_history_message(row))
            for row in history_rows
            if row["role"] in {"user", "assistant"}
        ]
        messages.append(
            ChatMessage(
                role="user",
                text=f"{live_block}\n\n[USER MESSAGE]\n{user_text}",
                images=img_list,
            )
        )

        excluded = exclude_tools or set()
        tool_defs = [t for t in self._tools.definitions() if t.name not in excluded]
        tools_used: list[str] = []
        total_in = 0
        total_out = 0
        total_cache_read = 0
        total_cache_write = 0
        model_used = ""
        provider = ""
        final_text = ""

        for _ in range(self._settings.max_tool_iterations):
            if on_text_delta is not None:
                resp = await self._router.complete_stream(
                    messages,
                    system_prompt=static_prompt,
                    tools=tool_defs,
                    tier=tier,
                    private_mode=private_mode,
                    max_tokens=2048,
                    on_text_delta=on_text_delta,
                )
            else:
                resp = await self._router.complete(
                    messages,
                    system_prompt=static_prompt,
                    tools=tool_defs,
                    tier=tier,
                    private_mode=private_mode,
                    max_tokens=2048,
                )
            model_used = resp.model
            provider = resp.provider
            total_in += resp.usage.input_tokens
            total_out += resp.usage.output_tokens
            total_cache_read += resp.usage.cache_read_tokens
            total_cache_write += resp.usage.cache_creation_tokens

            if not resp.tool_calls:
                final_text = resp.text
                break

            messages.append(
                ChatMessage(role="assistant", text=resp.text, tool_calls=resp.tool_calls)
            )
            results: list[ToolResult] = []
            for tc in resp.tool_calls:
                tools_used.append(tc.name)
                if on_tool_start is not None:
                    await on_tool_start(tc.name)
                output, is_err = await self._tools.execute(
                    tc.name,
                    tc.arguments,
                    session_id=session_id,
                    model_used=model_used,
                )
                results.append(
                    ToolResult(
                        tool_call_id=tc.id,
                        name=tc.name,
                        content=output,
                        is_error=is_err,
                    )
                )
            messages.append(ChatMessage(role="tool_results", tool_results=results))
        else:
            final_text = (
                "Señor, alcancé el límite máximo de iteraciones de herramientas en este turno. "
                "Revise los últimos pasos ejecutados y dígame cómo desea continuar."
            )

        await self._store.append_message(session_id, "user", user_text, channel=channel)
        await self._store.append_message(session_id, "assistant", final_text, channel=channel)

        return AgentReply(
            text=final_text,
            model_used=model_used,
            provider=provider,
            tier=tier.value,
            tools_used=tools_used,
            usage=TokenUsage(
                input_tokens=total_in,
                output_tokens=total_out,
                cache_read_tokens=total_cache_read,
                cache_creation_tokens=total_cache_write,
            ),
        )
