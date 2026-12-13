"""Per-turn conversation decisions. Only the user's own activity contributes to fatigue cues."""

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from neo_core.config import Settings
from neo_core.core.local_schedule import local_datetime
from neo_core.core.protocols import is_quiet_time


def words(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text.casefold())
    plain = "".join(char for char in plain if not unicodedata.combining(char))
    return " ".join(re.findall(r"[a-z0-9]+", plain))


def daypart(now: datetime) -> str:
    if 5 <= now.hour < 13:
        return "morning"
    if 13 <= now.hour < 20:
        return "afternoon"
    return "night"


_GREETING = re.compile(
    r"^(?:(?:hola|oye|hey) )?(?:neo )?(buenos dias|buenas tardes|buenas noches|"
    r"buenas|hola|que tal|estas ahi|sigues ahi|gracias|hasta manana|me voy a dormir)\b"
)
_WORK = re.compile(
    r"\b(trabaj\w*|proyect\w*|disen\w*|programar|programando|implementar|implementa|"
    r"desarroll\w*|configur\w*|despleg\w*|desplieg\w*|prueb\w*|probar|codigo|servidor\w*|"
    r"laboratorio|kubernetes|proxmox|ansible|awx|docker|github|repositorio|python|"
    r"otra cosa mas|una cosa mas|otro tema|seguimos con|vamos a empezar)\b"
)
_URGENT = re.compile(
    r"\b(urgente|emergencia|incidente|incidencia|critico|critica|alerta|caid[oa]|"
    r"averia|no responde|no funciona|sin red|sin conexion|fall\w*|produccion|"
    r"auxilio|socorro|peligro|cae la red|sin servicio)\b"
)
_DISMISS = re.compile(
    r"\b(no insistas|no me recuerdes (?:que descanse|lo de dormir)|"
    r"no me (?:mandes|envies) a (?:dormir|la cama)|no me lo recuerdes mas|"
    r"dejame (?:seguir|trabajar)|no me digas que (?:descanse|me vaya a dormir)|"
    r"no quiero (?:descansar|dormir|parar)|quiero seguir trabajando)\b"
)
_REST_WORDS = re.compile(
    r"\b(descans\w*|dormir|duerma|acost\w*|la cama|una pausa|dejarlo por hoy|"
    r"dejem\w* por hoy|retom\w* manana|cerrar el dia)\b"
)
_AREAS = {
    "infrastructure": (
        r"\b(proxmox|laboratorio|servidor\w*|kubernetes|docker|red)\b",
        ("pve_lab_",),
    ),
    "automation": (r"\b(awx|playbook\w*|ansible)\b", ("awx_",)),
    "development": (
        r"\b(python|codigo|github|repositorio|pruebas|programar)\b",
        ("workspace_", "sandbox_"),
    ),
    "project": (r"\b(proyecto\w*|diseno)\b", ("open_project", "resume_project")),
    "home": (
        r"\b(luces|domotica|altavoz|home assistant)\b",
        ("control_lights", "get_lights_status"),
    ),
}


@dataclass(frozen=True, slots=True)
class Intent:
    greeting: str
    social_only: bool
    briefing: bool
    work: bool
    areas: tuple[str, ...]
    urgent: bool
    scheduling: bool
    dismiss: bool
    more: bool
    speaker_request: bool
    night_review: bool
    asks_advice: bool

    @classmethod
    def read(cls, text: str) -> "Intent":
        msg = words(text)
        start = _GREETING.match(msg)
        greeting = start[1] if start else ""
        remainder = msg[start.end() :].strip() if start else msg
        scheduling = bool(
            re.search(
                r"\b(alarma|despertador|despiertame|recuerdame|recordatorio|avisame|rutina)\b", msg
            )
        )
        retrospective = re.search(
            r"\b(en que (?:hemos|estuvimos|estabamos)|que hemos (?:hecho|terminado|avanzado)|"
            r"que (?:nos )?queda pendiente|repaso de lo trabajado)\b",
            msg,
        )
        work = bool(_WORK.search(msg)) and not retrospective
        return cls(
            greeting=greeting,
            social_only=bool(start) and remainder in {"", "neo", "senor", "muchas gracias"},
            briefing=not scheduling
            and bool(
                re.search(
                    r"\b(resumen matinal|pasado la noche|que me espera (?:hoy|manana)|"
                    r"mi jornada|como se presenta (?:el dia|la manana)|"
                    r"acabo de despertarme|que ha (?:pasado|ocurrido) "
                    r"(?:esta noche|de madrugada))\b",
                    msg,
                )
                or (
                    not work
                    and re.search(
                        r"\bponme al dia(?: neo)?(?:$| (?:con|sobre) "
                        r"(?:mi agenda|el tiempo|la noche|mis compromisos)\b)",
                        msg,
                    )
                )
            ),
            work=work,
            areas=tuple(area for area, (pattern, _) in _AREAS.items() if re.search(pattern, msg)),
            urgent=bool(_URGENT.search(msg)),
            scheduling=scheduling,
            dismiss=bool(_DISMISS.search(msg)),
            more=bool(
                re.search(
                    r"\b(solo una cosa mas|seguimos|sigamos|continuemos|otra mas|"
                    r"que hacemos ahora|a por otra)\b",
                    msg,
                )
            ),
            speaker_request=bool(re.search(r"\b(altavoz|altavoces|anuncia|por megafonia)\b", msg)),
            night_review=bool(
                re.search(
                    r"\b(como (?:llevamos|va) la noche|antes de acostarme|puedo dormir "
                    r"tranquil[oa]|algo (?:en casa )?que deba preocuparme)\b",
                    msg,
                )
            ),
            asks_advice=bool(
                re.search(
                    r"\b(que (?:me )?(?:recomiendas|aconsejas|opinas|crees|harias)|"
                    r"crees que|que deberiamos|hemos trabajado bastante)\b",
                    msg,
                )
            ),
        )


def next_event(now: datetime, agenda: list[dict]) -> datetime | None:
    """Only share the time of a real upcoming appointment, never its title or reminder."""
    upcoming = []
    for item in agenda:
        if item.get("kind") != "event" or (item.get("actions") or {}).get("paused"):
            continue
        try:
            local = local_datetime(item.get("due_at"), now)
        except ValueError:
            continue
        if now < local <= now + timedelta(hours=14) and local.time() != time():
            upcoming.append(local)
    return min(upcoming, default=None)


@dataclass(slots=True)
class Conversation:
    """A rolling window, isolated by channel and session. No transcripts or project IDs."""

    now: datetime
    intent: Intent
    activity: dict
    cue: str = ""
    appointment: datetime | None = None
    returning: bool = False
    enabled: bool = True

    @classmethod
    def plan(
        cls,
        cfg: Settings,
        now: datetime,
        intent: Intent,
        previous: dict,
        agenda: list[dict],
        protocol: str,
        *,
        enabled: bool = True,
    ) -> "Conversation":
        stamp = now.timestamp()
        same_window = 0 <= stamp - previous.get("last", 0) <= 45 * 60
        night = (now - timedelta(hours=5)).date().isoformat()
        state = {
            "last": stamp,
            "since": previous.get("since", stamp)
            if same_window and previous.get("work")
            else stamp,
            "work": previous.get("work", 0) if same_window else 0,
            "areas": previous.get("areas", []) if same_window else [],
            "switched": bool(same_window and previous.get("switched")),
            "night": previous.get("night"),
            "pause_until": previous.get("pause_until", 0),
            "focus_until": (
                stamp + 20 * 60
                if intent.urgent or protocol == "incident_room"
                else previous.get("focus_until", 0)
            ),
        }
        plan = cls(now, intent, state, enabled=enabled)
        if not enabled:
            return plan
        last = previous.get("last")
        plan.returning = bool(
            last
            and previous.get("work")
            and 5 <= now.hour < 12
            and 3 * 3600 <= stamp - last <= 18 * 3600
        )
        if intent.dismiss or (intent.more and previous.get("night") == night):
            state["night"] = night
            state["pause_until"] = stamp + 4 * 3600
            return plan
        if (
            not cfg.rest_suggestions
            or protocol != "standard"
            or stamp < state["focus_until"]
            or intent.scheduling
            or intent.night_review
            or intent.social_only
            or intent.speaker_request
            or intent.briefing
            or intent.greeting in {"buenas noches", "gracias", "hasta manana", "me voy a dormir"}
        ):
            return plan
        late = is_quiet_time(now.time(), cfg.rest_after, time(5))
        working = intent.work or (state["work"] and intent.more)
        if late and (working or intent.more) and state["night"] != night:
            appointment = next_event(now, agenda)
            if appointment and appointment.timestamp() - stamp <= 90 * 60:
                return plan
            plan.cue = "night"
            plan.appointment = appointment
        elif (
            not late
            and working
            and state["work"] >= 3
            and (state["switched"] or len(state["areas"]) >= 2)
            and stamp - state["since"] >= cfg.break_after_minutes * 60
            and stamp >= state["pause_until"]
        ):
            plan.cue = "break"
        return plan

    def guidance(self) -> str:
        """Trusted situational facts for the existing model, never a second generation."""
        now = self.now
        notes = [f"Local daypart: {daypart(now)}."]
        if self.enabled and self.activity["work"]:
            elapsed = int((now.timestamp() - self.activity["since"]) / 60)
            notes.append(
                f"Activity in this chat window: {self.activity['work']} prior work requests, "
                f"{len(self.activity['areas'])} distinct areas, {elapsed} min since the first "
                "work request. These are intermittent messages, never measured working time. "
                "Don't recite counters. Don't infer task outcomes from activity."
            )
            if self.activity["switched"]:
                notes.append("The user switched projects. Keep previous project details private.")
        if self.intent.greeting:
            notes.append("Respond naturally to the greeting. Avoid stock processing phrases.")
        if self.intent.night_review:
            notes.append(
                "Night check-in. Answer briefly about fresh observations and queued reports. "
                "Never revive old agenda or project decisions. Only mention an alarm if "
                "explicitly asked or if current data shows a specific problem affecting it. "
                "Never guarantee safety, successful playback or the health of unqueried systems."
            )
        if self.intent.asks_advice:
            notes.append(
                "The user is asking for your judgement. Take a position instead of offering a "
                "menu or asking the user to decide. A request for advice is not approval."
            )
        if self.returning and self.intent.social_only and not self.intent.night_review:
            notes.append(
                "First morning interaction after a work session. If the CURRENT history contains "
                "a concrete unfinished task, offer to resume it in one line. No invented handover."
            )
        if self.intent.briefing:
            notes.append(
                "Briefing: use get_morning_digest once. It includes weather. "
                "Separate overnight reports from live observations. An event and a reminder "
                "may refer to one appointment; avoid offering to merge them or listing device "
                "options. At night don't forecast a dawn which has already passed."
            )
        if self.cue:
            notes.append(
                f"Optional closing cue: {self.cue}. "
                "After answering, suggest sleep at night or a brief daytime pause in a single "
                "sentence. Be direct and caring. Use light dry humour only if welcome. Never "
                "interrupt problem solving or pending approvals. Never claim continuous work, "
                "a saved checkpoint, future monitoring or completed tasks without evidence."
            )
            if self.appointment:
                notes.append(f"Next internal appointment: {self.appointment:%Y-%m-%d %H:%M}.")
        else:
            notes.append("No unsolicited rest suggestion this turn.")
        return " ".join(notes)

    @staticmethod
    def verify_night_review(reply: str, queued_summary: str, unavailable: int | None) -> str:
        """A turn without inspection tools cannot certify safety or live server health."""
        if not re.search(
            r"\b(puede dormir tranquil[oa]|no afecta a la seguridad|"
            r"todo (?:esta|sigue) (?:bien|en orden)|"
            r"(?:servidor|contenedores|sistemas) (?:estan?|siguen?) "
            r"(?:bien|sanos?|operativos?|en orden|estables?))\b",
            words(reply),
        ):
            return reply
        parts = [queued_summary]
        if unavailable is None:
            parts.append("No tengo una lectura actual de las luces.")
        elif unavailable == 1:
            parts.append("Ahora mismo hay una luz que no responde.")
        elif unavailable:
            parts.append(f"Ahora mismo hay {unavailable} luces que no responden.")
        return " ".join(parts)

    def finish(
        self, reply: str, tools: list[str], *, allow_cue: bool, switched: bool = False
    ) -> str:
        if not self.enabled:
            return reply
        self.activity["switched"] |= switched
        domains = set(self.activity["areas"])
        used = {
            area
            for area, (_, prefixes) in _AREAS.items()
            if any(name.startswith(prefixes) for name in tools)
        }
        if self.intent.work or used:
            self.activity["work"] += 1
            domains.update(used)
            domains.update(self.intent.areas)
            self.activity["areas"] = sorted(domains)
        already_suggested = bool(_REST_WORDS.search(words(reply)))
        if (
            not reply.strip()
            or not self.cue
            or not allow_cue
            or _URGENT.search(words(reply))
            or (reply.rstrip().endswith("?") and not already_suggested)
        ):
            return reply
        if self.cue == "night":
            self.activity["night"] = (self.now - timedelta(hours=5)).date().isoformat()
        self.activity["pause_until"] = self.now.timestamp() + 4 * 3600
        if already_suggested:
            return reply
        if self.cue == "break":
            closing = "Ya hemos tocado varios temas. ¿Hacemos una pausa breve?"
        elif self.appointment:
            day = "Mañana" if self.appointment.date() != self.now.date() else "Hoy"
            closing = (
                f"{day} tiene una cita a las {self.appointment:%H:%M}. Le sugiero que descanse."
            )
        elif self.intent.more and self.activity["work"]:
            closing = "Mi propuesta para la última tarea del día es que se vaya a dormir."
        elif self.activity["work"] >= 3:
            closing = "Ya hemos dedicado bastante a esto por hoy. Es hora de descansar."
        else:
            closing = f"Son las {self.now:%H:%M}. Es hora de dormir. Podemos seguir por la mañana."
        return f"{reply.rstrip()}\n\n{closing}"
