"""Read-only local dates for conversation. Scheduling and delivery stay in the scheduler."""

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from neo_core.core.routine_receipts import DAYS


def local_day(day: date, today: date) -> str:
    relative = {-1: "ayer", 0: "hoy", 1: "mañana"}.get((day - today).days)
    label = f"{DAYS[day.weekday()]} {day.isoformat()}"
    return f"{relative} ({label})" if relative else label


def date_context(now: datetime) -> str:
    today = now.date()
    return " · ".join(local_day(today + timedelta(days=d), today) for d in (-1, 0, 1))


def local_datetime(value: object, now: datetime) -> datetime:
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=now.tzinfo)
    return parsed.astimezone(now.tzinfo)


def next_alarm(row: dict, now: datetime) -> datetime | None:
    """Mirror the scheduler's local weekday, one-shot priority and once-a-day guard."""
    if not row.get("enabled") or (row.get("actions") or {}).get("paused"):
        return None
    clock = time.fromisoformat(str(row["wake_time"])).replace(second=0, microsecond=0)
    once = row.get("one_shot_date")
    triggered = row.get("last_triggered_at")
    last = local_datetime(triggered, now).date() if triggered else None
    if once:
        dates = [date.fromisoformat(str(once))]
    else:
        dates = [
            now.date() + timedelta(days=i)
            for i in range(8)
            if (now.date() + timedelta(days=i)).isoweekday() in (row.get("days_of_week") or [])
        ]
    for day in dates:
        if day == last:
            continue
        target = datetime.combine(day, clock, now.tzinfo)
        if target < now.replace(second=0, microsecond=0):
            continue
        # A local wall time can be skipped during the spring transition.
        if datetime.fromtimestamp(target.timestamp(), now.tzinfo) == target:
            return target
    return None


@dataclass(frozen=True)
class ScheduleContext:
    """Compact facts. Do not copy titles, notes, identifiers or credentials into live context."""

    now: datetime
    alarms: tuple[datetime, ...]
    agenda: tuple[tuple[str, datetime], ...]
    alarms_known: bool

    @classmethod
    def read(
        cls, now: datetime, alarms: list[dict] | None, agenda: list[dict]
    ) -> "ScheduleContext":
        known = alarms is not None
        wake = []
        for row in alarms or ():
            try:
                due = next_alarm(row, now)
            except (ValueError, KeyError, TypeError):
                known = False
                continue
            if due:
                wake.append(due)
                if not row.get("one_shot_date") and due.date() == now.date():
                    # A weekly alarm can legitimately refer to both today and tomorrow.
                    midnight = datetime.combine(now.date() + timedelta(days=1), time(), now.tzinfo)
                    following = next_alarm(row, midnight)
                    if following and following.date() == midnight.date():
                        wake.append(following)
        items = []
        for row in agenda:
            if row.get("kind") not in {"event", "reminder"} or not row.get("due_at"):
                continue
            if row.get("status", "pending") != "pending" or (row.get("actions") or {}).get(
                "paused"
            ):
                continue
            try:
                due = local_datetime(row["due_at"], now)
            except (ValueError, TypeError):
                continue
            if due >= now.replace(second=0, microsecond=0):
                items.append((row["kind"], due))
        return cls(now, tuple(sorted(wake)), tuple(sorted(items, key=lambda x: x[1])), known)

    def guidance(self) -> str:
        def label(dt: datetime) -> str:
            return f"{local_day(dt.date(), self.now.date())} {dt:%H:%M}"

        facts = ["Upcoming internal schedule, local time. Mention only if relevant."]
        if not self.alarms_known:
            facts.append("Alarm status unavailable. Do not rely on history.")
        elif self.alarms:
            facts.append(
                "Scheduled alarms (delivery unverified): "
                + ", ".join(label(dt) for dt in self.alarms[:4])
                + "."
            )
        else:
            facts.append("No upcoming active alarm found.")
        if self.agenda:
            facts.append(
                "Upcoming agenda: "
                + ", ".join(f"{kind} {label(dt)}" for kind, dt in self.agenda[:8])
                + "."
            )
        if {kind for kind, _ in self.agenda} == {"event", "reminder"}:
            facts.append(
                "Events hold calendar information. Reminders deliver notifications. "
                "Do not treat these different records as duplicates or suggest deleting one."
            )
        return " ".join(facts)

    def verify(self, text: str, *, night_review: bool = False) -> str:
        """Check individual schedule statements without discarding unrelated answers."""
        if not text or any(mark in text for mark in ("`", "«", "»", '"')):
            return text
        pair = (
            len(self.agenda) == 2
            and {kind for kind, _ in self.agenda} == {"event", "reminder"}
            and self.agenda[0][1] == self.agenda[1][1]
        )
        if not pair:
            return self.verify_alarm_day(text)
        when = self.agenda[0][1]
        offset = (when.date() - self.now.date()).days
        day = {0: "hoy", 1: "mañana"}.get(offset)
        if not day:
            return self.verify_alarm_day(text)
        parts = []
        clarified = False
        for line in re.split(r"(?<=[.!?])(?=\s)|(?=\n)", text):
            if re.search(
                r"\b(?:entrada duplicada|evento duplicado|cerrar el evento|cierro el duplicado|"
                r"eliminar el evento|borro el evento)\b",
                line,
                re.I,
            ) and not re.search(r"\b(?:no|sin|evite|evitar)\b", line, re.I):
                if not clarified and not night_review:
                    indent = line[: len(line) - len(line.lstrip())]
                    parts.append(
                        f"{indent}Hay una cita y un recordatorio para {day} "
                        f"a las {when:%H:%M}. Conservaría ambos."
                    )
                    clarified = True
                continue
            if re.search(r"\b(?:hemos estado con|tenemos|figura en) la agenda de\b", line, re.I):
                line = re.sub(
                    r"\bla agenda de (?:hoy|mañana)\b", "la agenda de " + day, line, flags=re.I
                )
            parts.append(line)
        cleaned = "".join(parts).strip()
        return self.verify_alarm_day(cleaned) or "No tengo más información verificada."

    def verify_alarm_day(self, text: str) -> str:
        """Correct only explicit, unambiguous references to an existing alarm, never a request."""
        # A schedule can establish a time, never an acoustic delivery.
        if "alarma" in text.casefold():
            text = re.sub(
                r"\b((?:la|su) (?:alarma (?:de |del )?|del? )[^.!?\n]{0,60}?"
                r"\b\d{1,2}:\d\d) (?:ya )?sonó\b(?!\?)",
                r"\1 estaba prevista",
                text,
                flags=re.I,
            )
        if not self.alarms_known or not self.alarms or "alarma" not in text.casefold():
            return text

        def check(match: re.Match) -> str:
            sentence = match.group()
            if (
                "?" in sentence
                or "¿" in sentence
                or re.search(
                    r"\b(no|si|quizá|ayer|antes|otra|nueva|cambiar|cancelar|programar|"
                    r"programaría|tendría|quería|había|dijo|pidió)\b",
                    sentence,
                    re.I,
                )
            ):
                return sentence
            clocks = {c.zfill(5) for c in re.findall(r"\b(\d{1,2}:\d{2})\b", sentence)}
            if len(clocks) > 1 or sentence.casefold().count("alarma") != 1:
                return sentence
            candidates = [d for d in self.alarms if not clocks or d.strftime("%H:%M") in clocks]
            if len(candidates) != 1:
                return sentence
            offset = (candidates[0].date() - self.now.date()).days
            if offset not in (0, 1):
                return sentence
            right, wrong = ("hoy", "mañana") if offset == 0 else ("mañana", "hoy")
            sentence = re.sub(
                r"\b((?:la|su) alarma (?:de |(?:está |sigue )?"
                rf"(?:programada |prevista )?para )){wrong}\b",
                lambda m: m[1] + right,
                sentence,
                flags=re.I,
            )
            return re.sub(
                r"(\balarma\b[^,.;!?]{0,40}?)\s+(?:seguirá sonando|sonará(?: seguro)?)\b",
                r"\1 está programada",
                sentence,
                flags=re.I,
            )

        return re.sub(r"[^.!?\n]+[.!?]?", check, text)
