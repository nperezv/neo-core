"""Short spoken confirmations generated from persisted values, never model guesses."""

import re
from datetime import date

from neo_core.config import Settings

DAYS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
MONTHS = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
)
PERIODS = {"weekend": "los fines de semana", "weekday": "los días laborables"}
ZONES = {
    "living_room": "el salón",
    "all": "toda la casa",
    "entrance": "la entrada",
    "kitchen": "la cocina",
    "living_room_kitchen": "el salón y la cocina",
    "living_room_entrance": "el salón y la entrada",
    "kitchen_entrance": "la cocina y la entrada",
}


def period_for(day: str | None, days: list[int]) -> str | None:
    weekdays = [date.fromisoformat(day).isoweekday()] if day else days
    if not weekdays:
        return None
    if all(d in (6, 7) for d in weekdays):
        return "weekend"
    if all(1 <= d <= 5 for d in weekdays):
        return "weekday"
    return None


def reusable(actions: dict) -> dict:
    """Only these fields may cross from one routine to another."""
    lights = actions.get("lights") or {}
    fields = {
        "lights_enabled": "enabled",
        "light_target": "target",
        "brightness_pct": "brightness_pct",
        "transition_seconds": "transition_seconds",
        "adaptive_lights": "adaptive",
    }
    options = {k: lights[v] for k, v in fields.items() if v in lights}
    for key in (
        "morning_briefing",
        "include_calendar",
        "include_weather_advice",
        "include_night_events",
    ):
        if key in actions:
            options[key] = actions[key]
    return options


def lighting(options: dict) -> str:
    if not options.get("lights_enabled"):
        return "sin luces"
    target = options.get("light_target", "")
    zone = ZONES.get(target, target.replace("_", " "))
    seconds = options.get("transition_seconds", 0)
    pct = options.get("brightness_pct", 40)
    fade = f" en {seconds} segundos" if seconds else ""
    if options.get("adaptive_lights"):
        return f"luz adaptable en {zone} hasta el {pct} %{fade}"
    return f"luces en {zone} al {pct} %{fade}"


def preferences_text(options: dict) -> str:
    brief = "con" if options.get("morning_briefing") else "sin"
    return f"{lighting(options)} y {brief} resumen matinal"


def describe_time(routine: dict) -> str:
    if routine["date"]:
        day = date.fromisoformat(routine["date"])
        when = f"solo el {DAYS[day.weekday()]} {day.day} de {MONTHS[day.month - 1]}"
    else:
        days = routine["days_of_week"]
        when = {
            tuple(range(1, 8)): "todos los días",
            tuple(range(1, 6)): "de lunes a viernes",
            (6, 7): "los fines de semana",
        }.get(tuple(days))
        if not days:
            return f"a las {routine['time']}"
        if not when:
            when = "cada " + ", ".join(DAYS[d - 1] for d in days)
    return f"{when} a las {routine['time']}"


def confirmation(
    cfg: Settings,
    routine: dict,
    action: str,
    reused: bool = False,
    suggested: dict | None = None,
    period: str | None = None,
) -> str:
    reminder = routine["ref"].startswith("reminder:")
    noun = "el recordatorio" if reminder else "la alarma"
    verb = {
        "pause": "He pausado",
        "cancel": "He cancelado",
        "resume": "He reanudado",
        "update": "He actualizado",
        "merge": "He unificado los avisos en",
        "apply_suggestion": "He actualizado",
        "copy": "He copiado",
    }.get(action, "He programado")
    label = routine.get("label")
    what = f" «{label}»" if label and label not in ("Primary Wake-up", "Alarma") else ""
    if reused:
        verb = "Ya estaba previsto" if reminder else "Ya estaba prevista"
    parts = [f"{verb} {noun}{what}, {describe_time(routine)}."]
    if action in ("cancel", "pause"):
        return parts[0]
    if routine["state"] == "paused":
        parts.append("Sigue en pausa.")
    actions = routine["actions"]
    options = reusable(actions)
    if options.get("lights_enabled") or not reminder or action == "update":
        lights = lighting(options)
        parts.append(lights[0].upper() + lights[1:] + ".")
    if actions.get("morning_briefing"):
        sources = ["su agenda de NEO"]
        if actions.get("include_weather_advice"):
            sources.append("el tiempo")
        if actions.get("include_night_events"):
            sources.append("las incidencias agrupadas")
        if actions.get("include_calendar") and cfg.ha_calendars and cfg.ha_configured:
            sources.append("la consulta del calendario externo")
        sources_text = (
            ", ".join(sources[:-1]) + " y " + sources[-1] if len(sources) > 1 else sources[0]
        )
        parts.append(f"Resumen con {sources_text}.")
    elif not reminder or action in ("update", "merge"):
        parts.append("Sin resumen matinal.")
    if not reminder or actions.get("music", {}).get("enabled") or action in ("update", "merge"):
        parts.append("Con música." if actions.get("music", {}).get("enabled") else "Sin música.")
    channels = []
    missing = []
    if reminder or actions.get("morning_briefing"):
        if actions.get("speaker", True):
            ready = cfg.ha_configured and cfg.ha_media_player and cfg.tts_enabled
            (channels if ready else missing).append("altavoz")
        if actions.get("telegram", True):
            ready = cfg.telegram_configured and cfg.allowed_telegram_ids
            (channels if ready else missing).append("Telegram")
        if channels:
            parts.append("Aviso por " + " y ".join(channels) + ".")
        if missing:
            parts.append("Falta configurar " + " y ".join(missing) + ".")
        if not channels and not missing:
            parts.append("Sin aviso de voz ni Telegram.")
    if actions.get("route"):
        parts.append("Comprobaré el trayecto si hay datos recientes.")
    if suggested:
        parts.append(
            f"¿Prefiere que use esta vez {preferences_text(suggested)}, como en su rutina anterior?"
        )
    elif action == "apply_suggestion" and period:
        parts.append(f"¿Guardo estos ajustes de luces y resumen para {PERIODS[period]}?")
    return " ".join(parts)


class RoutineReply:
    """Collect per-turn results. Use the same confirmation for speech, text and history."""

    def __init__(self, cfg: Settings):
        self.cfg = cfg
        self.saved: dict[str, str] = {}
        self.plan: dict | None = None
        self.failure = False

    def record(self, name: str, args: dict, result: dict, failed: bool) -> None:
        if name == "get_day_plan":
            self.plan = result
            return
        writes = (
            name == "schedule_wake_up"
            or (name == "create_agenda_item" and args.get("kind") == "reminder")
            or (
                name == "manage_routine"
                and args.get("action") not in {"list", "preferences", "deliveries"}
            )
        )
        if not writes:
            return
        failed_call = failed or not result.get("ok")
        self.failure = self.failure or failed_call
        if not failed_call and result.get("confirmation"):
            key = result.get("routine", {}).get("ref") or args.get("period", "preferences")
            self.saved[key] = result["confirmation"]
            for ref in result.get("merged", []):
                self.saved.pop(ref, None)

    def render(self, generated: str, tools: list[str]) -> str:
        if self.saved:
            sections = []
            if self.plan and "get_day_plan" in tools:
                if self.plan.get("ok"):
                    sections.append(self._plan_text())
                else:
                    sections.append("No he podido verificar el calendario o la ruta.")
            sections.extend(self.saved.values())
            text = "\n".join(part for part in sections if part)
            if self.failure:
                text += " No he podido completar uno de los cambios solicitados."
            return text
        if self.failure:
            return (
                "No he podido confirmar el cambio. ¿Quiere que revise las rutinas "
                "pendientes antes de intentarlo de nuevo?"
            )
        if self.plan is None:
            return generated
        if not self.plan.get("ok"):
            return "No he podido verificar el calendario o la ruta."
        if set(tools) == {"get_day_plan"}:
            return self._plan_text()
        return verified_sources(
            generated,
            calendar=bool(
                self.plan["calendar"].get("configured")
                and not self.plan["calendar"].get("unavailable")
            ),
            travel=bool(self.plan.get("estimate")),
        )

    def _plan_text(self) -> str:
        assert self.plan
        calendar = self.plan["calendar"]
        parts = []
        if not calendar["configured"]:
            parts.append("No hay un calendario externo configurado.")
        elif calendar.get("unavailable"):
            parts.append("No he podido consultar todos los calendarios.")
        elif not calendar["events"]:
            parts.append("No hay citas en el calendario consultado.")
        parts.extend(f"{e['start'][11:16]} · {e['title']}" for e in calendar["events"])
        if estimate := self.plan.get("estimate"):
            parts.append(
                f"El trayecto se estima en {estimate['travel_minutes']} minutos. "
                f"Con {estimate['buffer_minutes']} minutos de margen, "
                f"le recomiendo salir a las {estimate['depart_by'][11:16]}."
            )
        elif self.plan["travel_status"] != "not_requested":
            parts.append("Sin una estimación reciente no puedo confirmar el margen de viaje.")
        return "\n".join(parts)


def verified_sources(text: str, *, calendar: bool, travel: bool) -> str:
    """Drop unsupported calendar and commute claims from mixed conversational answers."""
    result = []
    missing_calendar = False
    missing_travel = False
    for part in re.split(r"(?<=[.!?])(?=\s)|(?=\n)", text):
        external = not calendar and re.search(r"calendari|google calendar|outlook", part, re.I)
        margin = not travel and re.search(
            r"\bmargen\b|llegar[aá]\w* a tiempo|tiempo (?:de sobra|suficiente)|"
            r"(?:tr[aá]fico|trayecto|viaje).{0,35}\d+\s*(?:min|hora)",
            part,
            re.I,
        )
        missing_calendar |= bool(external)
        missing_travel |= bool(margin)
        if not external and not margin:
            result.append(part)
    if missing_calendar:
        result.append(" No tengo datos verificados de un calendario externo.")
    if missing_travel:
        result.append(" Sin una estimación reciente no puedo confirmar el margen de viaje.")
    return "".join(result).strip()
