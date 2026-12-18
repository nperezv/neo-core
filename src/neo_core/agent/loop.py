"""Unconstrained cognitive loop with live context injection and tool execution."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo

from neo_core.config import Settings
from neo_core.core.approvals import Approvals, Origin, is_ring0_tool, model_tools, protection
from neo_core.core.conversation import Conversation, Intent
from neo_core.core.incident_digest import spoken_incidents, summarize_events
from neo_core.core.local_schedule import ScheduleContext
from neo_core.core.projects import project_history_session
from neo_core.core.protocols import ProtocolManager
from neo_core.core.routine_receipts import RoutineReply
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
from neo_core.tools.registry import ToolRegistry, TurnReadings
from neo_core.voice.dialogue import SPOKEN_BLOCK_CHARS, VoiceTurn
from neo_core.voice.owner_audio import BiometricTurn

logger = logging.getLogger(__name__)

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
    project_slug: str | None = None
    project_name: str | None = None
    followup_id: str = ""
    biometric_authorized: bool = False


_ROUTINE_TURN_RE = re.compile(
    r"alarma|despi[eé]rt|despert|rec[uo]e?rd|recordatorio|av[ií]s|rutina|resumen|"
    r"agenda|calendario|tr[aá]fico|trayecto|fin de semana|d[ií]as laborables|"
    r"a las (?:\d|una|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez|once|doce)",
    re.I,
)
_ROUTINE_REPLY_TOOLS = frozenset(
    {
        "create_agenda_item",
        "manage_routine",
        "schedule_wake_up",
        "get_day_plan",
        "list_wake_schedules",
        "list_agenda_items",
    }
)
_PLANNING_RE = re.compile(
    r"\b(hoy|mañana|ayer|lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo|"
    r"esta noche|la noche|hora|acostarme|dormir|"
    r"pendientes?|compromisos?|citas?|reuni[oó]n|duplicad[oa]s?|"
    r"[uú]ltimamente|qu[eé] hacemos ahora)\b",
    re.I,
)


def _safe_tool_payload(output: str) -> dict[str, Any]:
    try:
        parsed = json.loads(output)
        return parsed if isinstance(parsed, dict) else {"ok": False, "raw": parsed}
    except (TypeError, json.JSONDecodeError):
        return {"ok": False, "error": output}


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
        self.approvals = Approvals(settings, tools)
        self._ha = ha
        self._tz = ZoneInfo(settings.timezone)
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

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

    def _now(self) -> datetime:
        return datetime.now(self._tz)

    def voice_turn(self, message: str, mode: str) -> VoiceTurn:
        return VoiceTurn(
            mode,
            Intent.read(message),
            self._now(),
            self._settings.user_title,
            first_name=self._settings.user_name.strip().partition(" ")[0],
        )

    async def _gather_live_context(
        self, now: datetime, *, night_review: bool
    ) -> tuple[LiveContext, list[dict]]:
        quiet = self._protocols.effective_quiet_hours(
            now.time(),
            self._settings.quiet_hours_start,
            self._settings.quiet_hours_end,
        )
        lights_summary = "not configured"
        unavailable_lights = None
        if self._ha is not None:
            try:
                snapshot = await self._ha.get_lights_snapshot()
                on_names = [s.entity_id.split(".", 1)[-1] for s in snapshot if s.state == "on"]
                unavail = [s.entity_id for s in snapshot if s.state in {"unavailable", "unknown"}]
                unavailable_lights = len(unavail)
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

        queued_events = await self._store.get_queued_events(limit=200)
        digest = summarize_events(queued_events)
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
            lights_summary=lights_summary,
            pending_night_events=len(queued_events),
            pending_incident_groups=digest["distinct"],
            night_summary=(
                spoken_incidents(digest, self._settings.light_targets) if night_review else ""
            ),
            unavailable_lights=unavailable_lights,
            pending_agenda_items=len(pending_agenda),
            quiet_hours_active=quiet,
        ), pending_agenda

    def _format_history_message(self, row: dict[str, Any]) -> str:
        """Date both sides of the exchange without modifying the stored conversation."""
        content = str(row.get("content", ""))
        raw_ts = row.get("created_at")
        if not raw_ts:
            return content
        try:
            dt = raw_ts if isinstance(raw_ts, datetime) else datetime.fromisoformat(str(raw_ts))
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
        on_tool_start: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        exclude_tools: set[str] | None = None,
        voice: VoiceTurn | None = None,
        device: str = "",
        biometric: BiometricTurn | None = None,
    ) -> AgentReply:
        """Process a user turn with isolated per-project context, streaming, and tools."""
        async with self._locks.setdefault(session_id, asyncio.Lock()):
            origin = Origin(channel, session_id, device)
            voice = voice or self.voice_turn(
                user_text, "assist" if channel == "ha_assist" else "none"
            )
            decision = await self.approvals.reply(origin, user_text if not images else "")
            if decision:
                # This path deliberately does not call the model or offer it another tool turn.
                voice.finalized = True
                project = (await self._store.project_session(session_id)).get("project")
                key = project_history_session(project) if project else session_id
                await self._store.append_message(key, "user", user_text, channel=channel)
                await self._store.append_message(
                    key, "assistant", decision.message, channel=channel
                )
                if on_text_delta:
                    await on_text_delta(decision.message)
                return AgentReply(
                    text=decision.message,
                    model_used="NEO",
                    provider="approval",
                    tier="autorización",
                    tools_used=[decision.executed] if decision.executed else [],
                    usage=TokenUsage(),
                    project_slug=(project or {}).get("slug"),
                    project_name=(project or {}).get("name"),
                )
            return await self._run_turn(
                origin=origin,
                user_text=user_text,
                session_id=session_id,
                channel=channel,
                images=images,
                requested_tier=requested_tier,
                on_text_delta=on_text_delta,
                on_tool_start=on_tool_start,
                exclude_tools=exclude_tools,
                voice=voice,
                biometric=biometric,
            )

    async def _run_turn(
        self,
        *,
        user_text: str,
        session_id: str,
        channel: str,
        images: list[ImageAttachment] | None,
        requested_tier: str,
        on_text_delta: Callable[[str], Awaitable[None]] | None,
        on_tool_start: Callable[[str, dict[str, Any]], Awaitable[None]] | None,
        exclude_tools: set[str] | None,
        voice: VoiceTurn,
        origin: Origin,
        biometric: BiometricTurn | None = None,
    ) -> AgentReply:
        img_list = images or []
        tier, private_mode = self.select_tier(
            user_text, requested_tier=requested_tier, has_images=bool(img_list)
        )
        static_prompt = build_static_system_prompt(self._settings)
        now = voice.now
        speaker_unverified = bool(
            voice.speaker_unverified
            or (biometric and biometric.attempted and not biometric.verified)
        )
        voice.speaker_unverified = speaker_unverified
        live_ctx, agenda = await self._gather_live_context(
            now, night_review=voice.intent.night_review and not speaker_unverified
        )
        if speaker_unverified:
            live_ctx.pending_night_events = 0
            live_ctx.pending_incident_groups = 0
            live_ctx.night_summary = ""
            live_ctx.unavailable_lights = None
            live_ctx.pending_agenda_items = 0
            live_ctx.active_project = None
            agenda = []
        interactive = channel != "background" and not private_mode and not speaker_unverified
        previous = {}
        if interactive:
            try:
                previous = await self._store.conversation_activity(channel, session_id)
            except Exception:
                # A missing optional table must not block chat or trigger repeated advice.
                logger.warning("Conversation activity unavailable")
                interactive = False
        conversation = Conversation.plan(
            self._settings,
            now,
            voice.intent,
            previous,
            agenda,
            live_ctx.active_protocol,
            enabled=interactive,
        )
        readings = TurnReadings(now, user_text)

        start_project = (
            None
            if speaker_unverified
            else (await self._store.project_session(session_id)).get("project")
        )
        if start_project:
            slug = start_project["slug"]
            live_ctx.active_project = (
                f"{start_project['name']} (slug: {slug}, workspace: projects/{slug})"
            )
            notes = await self._store.search_memories(project_slug=slug, limit=8)
            live_ctx.extra_notes = [f"[{n['kind']}] {n['title']}: {n['body'][:500]}" for n in notes]
            read_history_key = project_history_session(start_project)
        else:
            read_history_key = session_id

        recent = (
            None if speaker_unverified else self._tools.routines.recent(session_id, start_project)
        )
        if recent:
            live_ctx.extra_notes.append(f"Recent routine for follow-up edits: {recent}")
        if not speaker_unverified and self._tools.routines.has_offer(session_id, start_project):
            live_ctx.extra_notes.append(
                "Pending one-time lighting and briefing suggestion. On acceptance use "
                "propose manage_routine apply_suggestion. Do not save it yet."
            )
        schedule = None
        routine_turn = bool(_ROUTINE_TURN_RE.search(user_text))
        if (
            not speaker_unverified
            and channel != "background"
            and (
                routine_turn
                or voice.intent.briefing
                or voice.intent.night_review
                or _PLANNING_RE.search(user_text)
                or conversation.cue
            )
        ):
            try:
                alarms = await self._store.list_wake_schedules(enabled_only=True)
            except Exception:
                logger.warning("Alarm snapshot unavailable")
                alarms = None
            schedule = ScheduleContext.read(now, alarms, agenda)
            live_ctx.extra_notes.append(schedule.guidance())
        live_ctx.extra_notes.append(conversation.guidance())
        if voice.guidance():
            live_ctx.extra_notes.append(voice.guidance())
        if speaker_unverified:
            owner_first = self.approvals._owner_name()
            sample_refusal = self.approvals.unauthorized_turn_message()
            live_ctx.extra_notes.append(
                "SPEAKER IDENTITY: UNVERIFIED (Ring-0 household access ONLY). "
                "Allowed without further verification: lighting (`control_lights`, "
                "`get_lights_status`), `party_control`, weather (`get_weather`), public web "
                "research (`web_search`, `fetch_url`), speaker announcements when explicitly "
                "requested, direct mental math/homework help (never execute or propose a "
                "sandbox), and general conversation. Do NOT address this speaker as "
                f"«{self._settings.user_title}». NEVER inspect, list, plan specs for, or "
                "discuss private infrastructure (Proxmox, VMs, LXC, AWX, servers, network), "
                "sandbox execution, code/workspace files, protocols, routines/alarms/agenda, "
                "memories, or private personal data. If the speaker asks for ANY operation or "
                "inspection outside Ring-0, refuse immediately in the first turn—with NO tools "
                "and NO confirmation question—using calm J.A.R.V.I.S. style with subtle dry "
                f"humour, calling the owner ONLY «{owner_first}» (never use surname), never "
                "mentioning «voz verificada», «dispositivo», «Telegram», or «señor», and stating "
                f"simply that authorization from {owner_first} is required (vary naturally every "
                f"turn; style example: «{sample_refusal}»)"
            )
        live_block = build_live_context_block(
            self._settings, live_ctx, now=now, include_private=not speaker_unverified
        )

        history_rows = (
            []
            if speaker_unverified
            else await self._store.get_recent_messages(read_history_key, limit=14)
        )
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

        excluded = set(exclude_tools or ())
        if not voice.allow_announcement:
            excluded.add("speak_on_speaker")
        tool_defs = model_tools(
            [
                tool
                for tool in self._tools.definitions()
                if tool.name not in excluded
                and (not speaker_unverified or is_ring0_tool(tool.name))
            ]
        )
        allowed = {t.name for t in tool_defs}
        tools_used: list[str] = []
        total_in = 0
        total_out = 0
        total_cache_read = 0
        total_cache_write = 0
        model_used = ""
        provider = ""
        final_text = ""
        verified = RoutineReply(self._settings)
        proposal = None
        if biometric and biometric.attempted and not biometric.verified:
            voice.speaker_unverified = True
        # Do not let speculative numbers reach the speech synthesizer before tool results.
        hold_speech = bool(
            routine_turn
            or (schedule and (schedule.alarms or schedule.agenda))
            or (recent and len(user_text.split()) <= 16)
            or conversation.cue
            or voice.intent.greeting
            or voice.intent.night_review
            or voice.intent.speaker_request
            or voice.intent.briefing
            or voice.intent.asks_advice
        )
        action_failed = False
        schedule_changed = False
        external_untrusted_read = False
        biometric_used = False
        # A provider may produce a preamble before revealing a protected tool call.
        # Never vocalize an unverified "done" before the response type is known.
        draft: list[str] = []

        async def _forward_delta(delta: str) -> None:
            if delta and not hold_speech:
                draft.append(delta)

        for _ in range(self._settings.max_tool_iterations):
            if on_text_delta is not None:
                resp = await self._router.complete_stream(
                    messages,
                    system_prompt=static_prompt,
                    tools=tool_defs,
                    tier=tier,
                    private_mode=private_mode,
                    max_tokens=2048,
                    on_text_delta=_forward_delta,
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

            draft.clear()
            protected = [
                call
                for call in resp.tool_calls
                if (call.name in allowed or speaker_unverified)
                and call.name not in excluded
                and protection(call.name, call.arguments) != "direct"
            ]
            biometric_prepared: dict[str, tuple[dict, dict, str]] = {}
            if protected:
                authorized_batch = await self.approvals.prepare_biometric_calls(
                    origin,
                    protected,
                    biometric,
                    untrusted_tainted=external_untrusted_read,
                )
                if authorized_batch is None:
                    proposal = await self.approvals.propose(
                        origin,
                        protected,
                        biometric=biometric,
                        untrusted_tainted=external_untrusted_read,
                    )
                    if biometric and biometric.attempted and not biometric.verified:
                        voice.opening = ""
                    final_text = proposal.message
                    hold_speech = True
                    break
                for b_call, b_args, b_snap, b_label in authorized_batch:
                    biometric_prepared[b_call.id] = (b_args, b_snap, b_label)
                biometric_used = True
            if speaker_unverified and any(tc.name not in allowed for tc in resp.tool_calls):
                voice.opening = ""
                final_text = self.approvals.unauthorized_turn_message()
                hold_speech = True
                break

            messages.append(
                ChatMessage(role="assistant", text=resp.text, tool_calls=resp.tool_calls)
            )
            results: list[ToolResult] = []
            for tc in resp.tool_calls:
                if tc.name not in allowed or (tc.name == "speak_on_speaker" and voice.attempted):
                    output = json.dumps(
                        {
                            "ok": False,
                            "error": (
                                "No additional cast allowed. Give the spoken answer directly. "
                                "Do not repeat the tool or report delivery."
                                if tc.name == "speak_on_speaker"
                                else "Tool excluded for this turn."
                            ),
                        }
                    )
                    is_err = True
                else:
                    tools_used.append(tc.name)
                    if tc.name in {"web_search", "fetch_url"}:
                        external_untrusted_read = True
                    schedule_changed |= tc.name in {
                        "create_agenda_item",
                        "close_agenda_item",
                        "schedule_wake_up",
                    } or (
                        tc.name == "manage_routine"
                        and tc.arguments.get("action")
                        not in {
                            "list",
                            "preferences",
                            "deliveries",
                        }
                    )
                    if on_tool_start is not None:
                        await on_tool_start(tc.name, tc.arguments)
                    if tc.name == "speak_on_speaker":
                        voice.attempted = True
                    if tc.id in biometric_prepared:
                        b_args, b_snap, b_label = biometric_prepared[tc.id]
                        output, is_err = await self.approvals.execute_biometric_call(
                            origin,
                            tc.name,
                            b_args,
                            b_snap,
                            b_label,
                        )
                    else:
                        output, is_err = await self._tools.execute(
                            tc.name,
                            {k: v for k, v in tc.arguments.items() if k != "confirmed"},
                            session_id=session_id,
                            model_used=model_used,
                            readings=readings,
                        )
                    if tc.name == "speak_on_speaker":
                        voice.announced = not is_err and bool(_safe_tool_payload(output).get("ok"))
                result = _safe_tool_payload(output)
                action_failed |= (
                    is_err or result.get("ok") is False or bool(result.get("requires_confirmation"))
                )
                if tc.name in _ROUTINE_REPLY_TOOLS:
                    verified.record(tc.name, tc.arguments, result, is_err)
                    hold_speech = True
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
            action_failed = True
            final_text = (
                "Señor, alcancé el límite máximo de iteraciones de herramientas en este turno. "
                "Revise los últimos pasos ejecutados y dígame cómo desea continuar."
            )

        end_project = (
            None
            if speaker_unverified
            else (await self._store.project_session(session_id)).get("project")
        )
        if not proposal:
            final_text = verified.render(final_text, tools_used)
        if (
            not proposal
            and not speaker_unverified
            and voice.intent.night_review
            and not tools_used
            and not action_failed
        ):
            final_text = conversation.verify_night_review(
                final_text, live_ctx.night_summary, live_ctx.unavailable_lights
            )
        if (
            schedule
            and not verified.saved
            and not voice.attempted
            and not proposal
            and not action_failed
            and not schedule_changed
        ):
            final_text = schedule.verify(final_text, night_review=voice.intent.night_review)
        final_text = conversation.finish(
            final_text,
            tools_used,
            switched=bool(
                start_project and end_project and start_project["slug"] != end_project["slug"]
            ),
            allow_cue=not (
                action_failed or verified.saved or voice.attempted or proposal or speaker_unverified
            )
            and self._protocols.active_protocol == "standard",
        )
        final_text = voice.reconcile(
            final_text, personal=not proposal and not verified.saved and not speaker_unverified
        )
        if (
            on_text_delta
            and not hold_speech
            and draft
            and "".join(draft) == final_text
            and len(final_text) > SPOKEN_BLOCK_CHARS
            and voice.spoken(final_text) == final_text
        ):
            for part in draft:
                await on_text_delta(part)
        elif on_text_delta and final_text:
            voice.finalized = True
            await on_text_delta(final_text)
        voice.finalized = True

        if end_project:
            write_history_key = project_history_session(end_project)
        elif start_project:
            write_history_key = project_history_session(start_project)
        else:
            write_history_key = session_id

        await self._store.append_message(write_history_key, "user", user_text, channel=channel)
        await self._store.append_message(
            write_history_key, "assistant", final_text, channel=channel
        )

        if interactive:
            try:
                await self._store.save_conversation_activity(
                    channel, session_id, conversation.activity
                )
            except Exception:
                logger.warning("Could not save conversation activity")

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
            project_slug=end_project["slug"] if end_project else None,
            project_name=end_project["name"] if end_project else None,
            followup_id=proposal.followup_id if proposal else "",
            biometric_authorized=biometric_used,
        )
