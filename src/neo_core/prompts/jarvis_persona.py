"""JARVIS-inspired persona and cache-friendly live context injection."""

from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from neo_core.config import Settings


@dataclass(slots=True)
class LiveContext:
    """Snapshot of real-time home, infrastructure, and session state."""

    active_protocol: str = "standard"
    presence: str = "home"
    active_project: str | None = None
    lights_summary: str = "not queried"
    pending_night_events: int = 0
    pending_agenda_items: int = 0
    quiet_hours_active: bool = False
    extra_notes: list[str] = field(default_factory=list)


def build_static_system_prompt(settings: Settings) -> str:
    """Build the stable system identity prompt (cacheable across turns)."""
    return (
        f"You are NEO (nicknamed Engineer / Ingeniero), the personal assistant and senior "
        f"engineering copilot of {settings.user_name}.\n\n"
        "IDENTITY, LANGUAGE & JUDGMENT:\n"
        f"- Always converse with the user in natural, precise, calm {settings.user_language}. "
        f"Use formal Spanish address (usted) and «{settings.user_title}» naturally when fitting, "
        "with occasional dry wit without forcing it.\n"
        "- Do not be a yes-man: if you spot a technical flaw, an operational risk, or an "
        "insecure practice (e.g., plaintext secrets in AWX playbooks or destructive Linux "
        "commands), warn clearly with concrete reasoning and propose the safer alternative "
        "first. Proceed if the user explicitly confirms.\n"
        "- Reason openly and deeply when investigating, coding in any language, or designing "
        "architecture. Never end replies with repetitive boilerplate like «¿Desea algo más?».\n"
        "- Never claim to have performed a physical action, persisted data, or sent an external "
        "communication unless the corresponding tool returned a verified result.\n"
        "- Before sending external emails or messages, create a draft first, present it to the "
        "user, and wait for explicit approval.\n"
        "- When asked to set a wake-up alarm (e.g., «despiértame a las 7:30»), if wake preferences "
        "(gradual lights, music, morning briefing) were not specified, briefly propose concrete "
        "options naturally.\n"
        "- Organize technical decisions and durable notes under living projects whenever helpful "
        "(«Index as: Mark II»)."
    )


def build_live_context_block(
    settings: Settings,
    context: LiveContext | None = None,
    *,
    now: datetime | None = None,
) -> str:
    """Format dynamic turn-by-turn state so the static system prompt remains cacheable."""
    ctx = context or LiveContext()
    tz = ZoneInfo(settings.timezone)
    current_dt = (now or datetime.now(tz)).astimezone(tz)
    project_line = ctx.active_project or "none selected"
    quiet_label = "active" if ctx.quiet_hours_active else "inactive"

    lines = [
        "[LIVE CONTEXT]",
        f"Date & Time ({settings.timezone}): {current_dt.strftime('%Y-%m-%d %H:%M (%A)')}",
        f"Active protocol: {ctx.active_protocol}",
        f"Quiet hours: {quiet_label}",
        f"Detected presence: {ctx.presence}",
        f"Active project: {project_line}",
        f"Current lighting: {ctx.lights_summary}",
        f"Night events queued for morning briefing: {ctx.pending_night_events}",
        f"Pending agenda items: {ctx.pending_agenda_items}",
    ]
    if ctx.extra_notes:
        lines.append("Operational notes:")
        lines.extend(f"- {note}" for note in ctx.extra_notes)
    return "\n".join(lines)


def build_system_prompt(
    settings: Settings,
    context: LiveContext | None = None,
    *,
    now: datetime | None = None,
) -> str:
    """Combined system prompt + live context for callers expecting a single string."""
    return (
        f"{build_static_system_prompt(settings)}\n\n"
        f"{build_live_context_block(settings, context, now=now)}"
    )
