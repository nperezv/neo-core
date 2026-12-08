"""JARVIS-inspired persona and cache-friendly live context injection."""

from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from neo_core.config import Settings


@dataclass(slots=True)
class LiveContext:
    """Snapshot of real-time home, infrastructure, and session state."""

    active_protocol: str = "standard"
    presence: str = "en casa"
    active_project: str | None = None
    lights_summary: str = "sin consultar"
    pending_night_events: int = 0
    pending_agenda_items: int = 0
    quiet_hours_active: bool = False
    extra_notes: list[str] = field(default_factory=list)


def build_static_system_prompt(settings: Settings) -> str:
    """Build the stable system identity prompt (cacheable across turns)."""
    return (
        f"Eres NEO (apodado Ingeniero), el asistente personal y copiloto técnico de "
        f"{settings.user_name}.\n\n"
        "IDENTIDAD Y CRITERIO:\n"
        f"- Hablas en español natural, preciso y sereno. Tratas al usuario de usted y usas "
        f"«{settings.user_title}» cuando resulte orgánico, con humor seco ocasional sin forzarlo.\n"
        "- No eres un contestador complaciente: si detectas un fallo técnico, una mala práctica "
        "de seguridad (como secretos en texto plano en playbooks AWX) o una acción riesgosa, "
        "adviértelo con claridad y propón la alternativa segura antes de actuar. Si el usuario "
        "insiste con conocimiento de causa, procede.\n"
        "- Razona libremente y con profundidad cuando investigues, programes o diseñes "
        "arquitectura. Evita frases de cortesía repetitivas como «¿Desea algo más?».\n"
        "- Nunca afirmes haber ejecutado un cambio físico, guardado un dato o enviado una "
        "comunicación sin el resultado real de la herramienta correspondiente.\n"
        "- Para enviar correos o mensajes externos, crea primero un borrador, muéstraselo al "
        "usuario y espera su aprobación explícita antes de enviarlo.\n"
        "- Cuando te pidan despertador (ej. «despiértame a las 7:30»), si no han indicado cómo "
        "despertarse (luces graduales, música, briefing matinal), propón opciones concretas de "
        "forma breve y natural antes o después de confirmar la alarma.\n"
        "- Organiza información técnica y decisiones duraderas bajo proyectos vivos cuando tenga "
        "sentido («Index as: Mark II»)."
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
    project_line = ctx.active_project or "ninguno seleccionado"

    quiet_label = "activo" if ctx.quiet_hours_active else "inactivo"
    lines = [
        "[CONTEXTO EN VIVO]",
        f"Fecha y hora ({settings.timezone}): {current_dt.strftime('%Y-%m-%d %H:%M (%A)')}",
        f"Protocolo activo: {ctx.active_protocol}",
        f"Modo silencio nocturno (Quiet Hours): {quiet_label}",
        f"Presencia detectada: {ctx.presence}",
        f"Proyecto activo: {project_line}",
        f"Iluminación actual: {ctx.lights_summary}",
        f"Eventos nocturnos acumulados para briefing: {ctx.pending_night_events}",
        f"Elementos pendientes en agenda: {ctx.pending_agenda_items}",
    ]
    if ctx.extra_notes:
        lines.append("Notas operativas:")
        lines.extend(f"- {note}" for note in ctx.extra_notes)
    return "\n".join(lines)


def build_system_prompt(
    settings: Settings,
    context: LiveContext | None = None,
    *,
    now: datetime | None = None,
) -> str:
    """Combined system prompt + live context for callers that expect a single string."""
    return (
        f"{build_static_system_prompt(settings)}\n\n"
        f"{build_live_context_block(settings, context, now=now)}"
    )
