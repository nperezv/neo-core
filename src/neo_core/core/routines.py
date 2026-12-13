"""One editable routine per reminder or alarm, shared by every conversational channel."""

from copy import deepcopy
from datetime import date, datetime, time
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

from neo_core.config import Settings
from neo_core.core.routine_receipts import (
    PERIODS,
    confirmation,
    period_for,
    preferences_text,
    reusable,
)
from neo_core.db.store import NeoStore, Routine
from neo_core.llm.router import ToolDefinition
from neo_core.tools.home_assistant import LIGHT_TARGET_ALIASES

# Alarm preferences belong to the homeowner across web, Telegram, and projects.
PREFS_SCOPE = ("owner", "")


def routine_fields(settings: Settings) -> dict[str, Any]:
    flag = {"type": "boolean"}
    return {
        "lights_enabled": flag,
        "light_target": {"type": "string", "enum": sorted(settings.light_targets)},
        "brightness_pct": {"type": "integer", "minimum": 1, "maximum": 100},
        "transition_seconds": {"type": "integer", "minimum": 0, "maximum": 60},
        "adaptive_lights": flag,
        "music_enabled": flag,
        "media_player": {"type": "string"},
        "media_source": {"type": "string"},
        "morning_briefing": flag,
        "include_weather_advice": flag,
        "include_night_events": flag,
        "include_calendar": flag,
        "speaker": flag,
        "telegram": flag,
        "route": {"type": "string", "description": "Configured route name or empty to clear"},
        "arrival_at": {"type": "string", "description": "ISO local target arrival for travel"},
        "buffer_minutes": {"type": "integer", "minimum": 0, "maximum": 180},
    }


def routine_tool(settings: Settings) -> ToolDefinition:
    return ToolDefinition(
        name="manage_routine",
        description=(
            "List, update, pause, resume, cancel, copy or merge reminders and alarms. "
            "Use deliveries to check recent execution results per channel. "
            "Use update for follow-ups like 'add lights', 'only today', 'also brief me'. "
            "Omit ref for the recent routine in this conversation. List if ambiguous. "
            "Only send changed fields. Copy requires a new date/time. Merge explicitly "
            "named same-time one-shot alarms into a reminder with the requested options. "
            "Use apply_suggestion to accept the offered settings ONCE. Save or clear "
            "weekday/weekend alarm defaults only after explicit user consent. "
            "Use preferences to read current defaults."
        ),
        input_schema={
            "type": "object",
            "required": ["action"],
            "additionalProperties": False,
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "list",
                        "deliveries",
                        "update",
                        "pause",
                        "resume",
                        "cancel",
                        "copy",
                        "merge",
                        "apply_suggestion",
                        "preferences",
                        "save_defaults",
                        "clear_defaults",
                    ],
                },
                "ref": {"type": "string", "description": "Internal reminder:N or alarm:N"},
                "absorb": {"type": "array", "items": {"type": "string"}},
                "confirmed": {"type": "boolean", "description": "Explicit consent to this action"},
                "period": {"type": "string", "enum": ["weekday", "weekend"]},
                "label": {"type": "string"},
                "details": {"type": "string"},
                "date": {"type": "string", "description": "Local YYYY-MM-DD. Clears weekdays."},
                "time": {"type": "string", "description": "Local HH:MM"},
                "days_of_week": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 1, "maximum": 7},
                },
                **routine_fields(settings),
            },
        },
    )


def reference(row: Routine) -> str:
    return ("reminder:" if "kind" in row else "alarm:") + str(row["id"])


def local_dt(raw: str, tz: ZoneInfo) -> datetime:
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo:
        return dt.astimezone(tz)
    local = dt.replace(tzinfo=tz)
    if datetime.fromtimestamp(local.timestamp(), tz) != local:
        raise ValueError("La hora local no existe por el cambio horario.")
    return local


def slot(row: Routine, tz: ZoneInfo) -> tuple[str | None, str, list[int]]:
    if "kind" in row:
        dt = local_dt(row["due_at"], tz)
        return dt.date().isoformat(), dt.strftime("%H:%M"), []
    return row.get("one_shot_date"), row["wake_time"][:5], row["days_of_week"]


def describe(row: Routine, tz: ZoneInfo) -> Routine:
    day, clock, days = slot(row, tz)
    actions = row.get("actions", {})
    return {
        "ref": reference(row),
        "label": row.get("title", row.get("label")),
        "date": day,
        "time": clock,
        "days_of_week": days,
        "repeat": "once" if day else "weekly",
        "state": "paused"
        if actions.get("paused")
        else (row.get("status", "active" if row.get("enabled") else "cancelled")),
        "actions": actions,
    }


def set_schedule(row: Routine, args: Routine, tz: ZoneInfo) -> None:
    day, clock, days = slot(row, tz)
    if "date" in args and "days_of_week" in args:
        raise ValueError("Elija fecha única o repetición semanal.")
    if "date" in args:
        day, days = date.fromisoformat(args["date"]).isoformat(), []
    elif "days_of_week" in args:
        day, days = None, args["days_of_week"]
        if not days or any(type(d) is not int or d not in range(1, 8) for d in days):
            raise ValueError("Indique los días de la semana, del 1 al 7.")
        days = sorted(set(days))
    clock = args.get("time", clock)
    if time.fromisoformat(clock).strftime("%H:%M") != clock:
        raise ValueError("La hora debe tener formato HH:MM.")
    when = local_dt(f"{day}T{clock}", tz) if day else None
    if "kind" in row:
        if not when:
            raise ValueError("Para repetir semanalmente utilice una alarma.")
        if "date" in args or "time" in args:
            row["due_at"] = when.isoformat()
    else:
        row.update(wake_time=clock + ":00", days_of_week=days, one_shot_date=day)


def apply_actions(row: Routine, args: Routine, cfg: Settings, tz: ZoneInfo) -> None:
    options = row.setdefault("actions", {})
    reminder = "kind" in row
    lights = options.setdefault("lights", {})
    music = options.setdefault("music", {})
    fields = routine_fields(cfg)
    for k in args.keys() & fields.keys():
        spec, value = fields[k], args[k]
        if spec["type"] == "boolean" and type(value) is not bool:
            raise ValueError(f"{k} debe ser booleano.")
        if spec["type"] == "integer" and (
            type(value) is not int or not spec["minimum"] <= value <= spec["maximum"]
        ):
            raise ValueError(f"Valor fuera de rango para {k}.")
    for key in (
        "morning_briefing",
        "include_weather_advice",
        "include_night_events",
        "include_calendar",
        "speaker",
        "telegram",
    ):
        options[key] = args.get(key, options.get(key, key != "morning_briefing" or not reminder))
    lights["enabled"] = args.get("lights_enabled", lights.get("enabled", not reminder))
    target = args.get("light_target", lights.get("target", cfg.routine_light_target))
    lights["target"] = LIGHT_TARGET_ALIASES.get(target, target)
    if lights["enabled"] and lights["target"] not in cfg.light_targets:
        raise ValueError("Zona de iluminación desconocida.")
    lights["brightness_pct"] = args.get(
        "brightness_pct", lights.get("brightness_pct", cfg.routine_brightness)
    )
    lights["transition_seconds"] = args.get(
        "transition_seconds", lights.get("transition_seconds", cfg.routine_transition_seconds)
    )
    lights["mode"] = "gradual" if lights["transition_seconds"] else "instant"
    lights["adaptive"] = args.get("adaptive_lights", lights.get("adaptive", False))
    music.update(
        enabled=args.get("music_enabled", music.get("enabled", False)),
        media_player=args.get("media_player", music.get("media_player", "") or cfg.ha_media_player),
        source=args.get("media_source", music.get("source", "")),
    )
    if music["enabled"] and not (music["media_player"] and music["source"]):
        raise ValueError("Falta el reproductor o la fuente de música.")
    if args.get("route") == "":
        for key in ("route", "arrival_at", "buffer_minutes", "travel_warned"):
            options.pop(key, None)
    if args.get("route") or options.get("route"):
        route = args.get("route", options.get("route"))
        if not reminder or route not in cfg.travel_routes:
            raise ValueError("Indique una ruta configurada y un recordatorio de salida.")
        arrival = local_dt(args.get("arrival_at") or options.get("arrival_at", ""), tz)
        if arrival <= local_dt(row["due_at"], tz):
            raise ValueError("La llegada debe ser posterior al aviso de salida.")
        options.update(
            route=route,
            arrival_at=arrival.isoformat(),
            buffer_minutes=args.get("buffer_minutes", options.get("buffer_minutes", 10)),
        )
        if args.keys() & {"arrival_at", "buffer_minutes", "route", "date", "time"}:
            options.pop("travel_warned", None)
    elif "arrival_at" in args or "buffer_minutes" in args:
        raise ValueError("Falta la ruta de tráfico.")


class Routines:
    """All changes are resolved under the same store lock, including slot conflicts."""

    def __init__(self, settings: Settings, store: NeoStore):
        self.cfg, self.store = settings, store
        self.tz = ZoneInfo(settings.timezone)
        self.focus: dict[tuple[str, str], tuple[float, str]] = {}
        self.offers: dict[tuple[str, str], dict] = {}

    def recent(self, session: str, project: dict | None = None) -> str | None:
        key = (session, (project or {}).get("slug", ""))
        stamp, ref = self.focus.get(key, (0, ""))
        if ref and monotonic() - stamp < 1800:
            return ref
        self.focus.pop(key, None)
        self.offers.pop(key, None)
        return None

    def has_offer(self, session: str, project: dict | None) -> bool:
        return bool(
            self.recent(session, project)
            and (session, (project or {}).get("slug", "")) in self.offers
        )

    async def _preferences(self, args: dict, ref: str | None) -> dict:
        action = args["action"]
        if action == "preferences":
            return {"ok": True, "preferences": await self.store.alarm_preferences(PREFS_SCOPE)}
        if args.get("confirmed") is not True:
            raise ValueError("Confirme el cambio de preferencias para futuras alarmas.")
        if set(args) - {"action", "ref", "confirmed", "period"}:
            raise ValueError("Primero ajuste la rutina y después guarde sus preferencias.")
        period = args.get("period")
        if action == "clear_defaults":
            if period not in PERIODS:
                raise ValueError("Indique qué preferencias quiere borrar.")
            await self.store.set_alarm_preferences(PREFS_SCOPE, period, None)
            return {
                "ok": True,
                "confirmation": f"He borrado las preferencias para {PERIODS[period]}.",
            }
        selected = {}

        def find(rows: list[dict]) -> list[dict]:
            selected.update(next((r for r in rows if reference(r) == ref), {}))
            return []

        await self.store.edit_routines(find)
        if not selected or not selected.get("actions"):
            raise ValueError("Seleccione la rutina que contiene los ajustes que desea guardar.")
        day, _, days = slot(selected, self.tz)
        period = period or period_for(day, days)
        if period not in PERIODS:
            raise ValueError("Indique si son ajustes de días laborables o de fin de semana.")
        options = reusable(selected["actions"])
        if "lights_enabled" not in options or "morning_briefing" not in options:
            raise ValueError("Faltan los ajustes de luz o resumen.")
        await self.store.set_alarm_preferences(PREFS_SCOPE, period, options)
        return {
            "ok": True,
            "period": period,
            "preferences": options,
            "confirmation": f"Para {PERIODS[period]} he guardado {preferences_text(options)}.",
        }

    async def dispatch(
        self,
        name: str,
        args: Routine,
        session: str,
        project: dict | None = None,
        *,
        expected: dict | None = None,
    ) -> Routine:
        key = (session, (project or {}).get("slug", ""))
        action = {"schedule_wake_up": "alarm", "create_agenda_item": "reminder"}.get(
            name, args.get("action")
        )
        if name == "manage_routine":
            unknown = set(args) - routine_tool(self.cfg).input_schema["properties"].keys()
            if unknown or action in {"alarm", "reminder"}:
                raise ValueError(
                    "Opción de rutina desconocida. Consulte el esquema e inténtelo de nuevo."
                )
        recent = self.recent(session, project)
        ref = args.get("ref") or recent
        if action in {"save_defaults", "clear_defaults", "preferences"}:
            return await self._preferences(args, ref)
        if action == "list":
            agenda = await self.store.list_agenda_items(status="pending", limit=200)
            wakes = await self.store.list_wake_schedules(False)
            records = [r for r in agenda if r["kind"] == "reminder"]
            records.extend(w for w in wakes if w["enabled"] or w["actions"].get("paused"))
            return {
                "ok": True,
                "routines": [describe(r, self.tz) for r in records],
                "recent": self.recent(session, project),
                "routes": sorted(self.cfg.travel_routes),
                "calendar_configured": bool(self.cfg.ha_configured and self.cfg.ha_calendars),
                "suggestion": self.offers.get(key, {}).get("options"),
            }
        if action not in {
            "reminder",
            "alarm",
            "update",
            "copy",
            "cancel",
            "merge",
            "pause",
            "resume",
            "apply_suggestion",
        }:
            raise ValueError("Acción de rutina desconocida.")
        if action in {"cancel", "pause", "resume"} and args.keys() - {"action", "ref", "confirmed"}:
            raise ValueError("Para cambiar opciones use update por separado.")
        if action == "update" and not args.keys() - {"action", "ref"}:
            raise ValueError("Falta el cambio que desea realizar.")
        defaults = await self.store.alarm_preferences(PREFS_SCOPE) if action == "alarm" else {}
        suggested = None
        period = None
        reused = False

        def change(rows: list[Routine]) -> list[Routine]:
            nonlocal reused, suggested, period
            overrides = args
            by_ref = {reference(r): r for r in rows}
            if expected is not None and any(
                by_ref.get(key) != original for key, original in expected.items()
            ):
                raise ValueError("La rutina ha cambiado desde la propuesta.")
            others = []
            if action == "reminder":
                due = local_dt(args["due_at_iso"], self.tz)
                row = dict(
                    kind="reminder",
                    title=args["title"].strip(),
                    details=args.get("details", ""),
                    due_at=due.isoformat(),
                    project_slug=args.get("project_slug"),
                    status="pending",
                    actions={},
                )
            elif action == "alarm":
                row = dict(
                    label=args.get("label", "Primary Wake-up"),
                    enabled=True,
                    one_shot_date=None,
                    days_of_week=[],
                    wake_time="00:00:00",
                    last_triggered_at=None,
                    actions={},
                )
                when = {"time": args["wake_time_hhmm"]}
                if args.get("one_shot_date"):
                    when["date"] = args["one_shot_date"]
                elif args.get("days_of_week"):
                    when["days_of_week"] = args["days_of_week"]
                else:
                    raise ValueError("Indique una fecha concreta o los días de repetición.")
                set_schedule(row, when, self.tz)
                period = period_for(row["one_shot_date"], row["days_of_week"])
                overrides = {**defaults.get(period, {}), **args}
                if (
                    period
                    and period not in defaults
                    and not args.keys() & routine_fields(self.cfg).keys()
                ):
                    source = by_ref.get(recent)
                    if source is not None:
                        s_day, _, s_days = slot(source, self.tz)
                        if period_for(s_day, s_days) != period:
                            source = None
                    if source is None:
                        candidates = [
                            r
                            for r in rows
                            if "kind" not in r
                            and period_for(r.get("one_shot_date"), r["days_of_week"]) == period
                        ]
                        source = max(candidates, key=lambda r: r.get("id", 0), default=None)
                    if source is not None:
                        candidate = reusable(source.get("actions", {}))
                        if (
                            candidate.get("lights_enabled")
                            and "brightness_pct" in candidate
                            and "morning_briefing" in candidate
                        ):
                            suggested = candidate
            else:
                if ref not in by_ref:
                    raise ValueError(
                        "Consulte manage_routine list y aclare qué rutina desea cambiar."
                    )
                row = deepcopy(by_ref[ref])
                opts = row.setdefault("actions", {})
                if action == "apply_suggestion":
                    offer = self.offers.get(key, {})
                    if (
                        args.get("confirmed") is not True
                        or ref != recent
                        or not offer
                        or set(args) - {"action", "ref", "confirmed"}
                        or describe(row, self.tz) != offer["snapshot"]
                    ):
                        raise ValueError("Revise la alarma y confirme la propuesta vigente.")
                    overrides = offer["options"]
                    period = offer["period"]
                if action in {"cancel", "pause", "resume"}:
                    opts["paused"] = action == "pause"
                    if "kind" in row:
                        row["status"] = "cancelled" if action == "cancel" else "pending"
                    else:
                        row["enabled"] = action == "resume"
                    if action != "resume":
                        return [row]
                if action == "copy":
                    if not args.keys() & {"date", "time", "days_of_week"}:
                        raise ValueError("Indique otra fecha u hora para la copia.")
                    row.pop("id")
                    opts.pop("paused", None)
                    if "kind" not in row:
                        row.update(enabled=True, last_triggered_at=None)
                    if opts.get("arrival_at") and "date" in args and "arrival_at" not in args:
                        shift = (
                            date.fromisoformat(args["date"])
                            - local_dt(row["due_at"], self.tz).date()
                        )
                        opts["arrival_at"] = (
                            local_dt(opts["arrival_at"], self.tz) + shift
                        ).isoformat()
                if action == "merge":
                    if (
                        not args.get("absorb")
                        or args.get("confirmed") is not True
                        or "kind" not in row
                    ):
                        raise ValueError("Seleccione las alarmas y confirme antes de unificar.")
                    for source in dict.fromkeys(args["absorb"]):
                        alarm = by_ref.get(source)
                        if (
                            not alarm
                            or "kind" in alarm
                            or slot(alarm, self.tz) != slot(row, self.tz)
                        ):
                            raise ValueError(
                                "Solo se pueden unir alarmas de la misma fecha y hora."
                            )
                        if (
                            alarm["actions"].get("music", {}).get("enabled")
                            and "music_enabled" not in args
                        ):
                            raise ValueError("Confirme la preferencia de música.")
                        if "lights_enabled" not in args or "morning_briefing" not in args:
                            raise ValueError("Especifique luces y resumen antes de unificar.")
                        alarm["enabled"] = False
                        alarm["actions"].update(paused=False, merged_into=ref)
                        others.append(alarm)
                set_schedule(row, args, self.tz)
                if "label" in args:
                    row["title" if "kind" in row else "label"] = args["label"].strip()
                if "details" in args:
                    if "kind" not in row:
                        raise ValueError("Los detalles solo se aplican a recordatorios.")
                    row["details"] = args["details"]
            if not (row.get("title") or row.get("label", "")).strip():
                raise ValueError("El título no puede estar vacío.")
            apply_actions(row, overrides, self.cfg, self.tz)
            for other in rows:
                if other in others or slot(other, self.tz) != slot(row, self.tz):
                    continue
                if "id" in row and reference(row) == reference(other):
                    continue
                same_type = ("kind" in other) == ("kind" in row)
                same_label = (other.get("title") or other.get("label")) == (
                    row.get("title") or row.get("label")
                )
                if same_type and not same_label and "kind" in row:
                    continue
                if (
                    action in {"reminder", "alarm"}
                    and same_type
                    and same_label
                    and (
                        not row.get("project_slug")
                        or row.get("project_slug") == other.get("project_slug")
                    )
                    and row["actions"] == other.get("actions")
                    and row.get("details") == other.get("details")
                ):
                    reused = True
                    return [other]
                if (
                    "id" in row
                    and slot(by_ref[ref], self.tz) == slot(row, self.tz)
                    and action == "update"
                    and not args.keys() & {"lights_enabled", "music_enabled", "morning_briefing"}
                ):
                    continue
                raise ValueError(
                    f"Ya existe {reference(other)} a esa hora. Consulte y actualice "
                    "la rutina existente o aclare la intención."
                )
            return [row, *others]

        saved = await self.store.edit_routines(change)
        primary = saved[0]
        routine = describe(primary, self.tz)
        self.offers.pop(key, None)
        if suggested and not reused and suggested != reusable(routine["actions"]):
            self.offers[key] = {
                "options": suggested,
                "snapshot": deepcopy(routine),
                "period": period,
            }
        else:
            suggested = None
        if action == "cancel":
            self.focus.pop(key, None)
        else:
            self.focus[key] = (monotonic(), reference(primary))
        record_key = "item" if "kind" in primary else "schedule"
        return {
            "ok": True,
            record_key: primary,
            "routine": routine,
            "confirmation": confirmation(self.cfg, routine, action, reused, suggested, period),
            "calendar_configured": bool(self.cfg.ha_configured and self.cfg.ha_calendars),
            "suggestion": suggested,
            "reused": reused,
            "merged": [reference(r) for r in saved[1:]],
        }
