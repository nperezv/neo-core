"""Tool registry wiring schemas and deterministic executors for NEO."""

import json
import time as time_mod
from dataclasses import asdict
from datetime import date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from neo_core.config import Settings
from neo_core.core.protocols import (
    ConfirmationRequiredError,
    EventSeverity,
    ProtocolManager,
    decide_event_delivery,
)
from neo_core.db.store import NeoStore
from neo_core.llm.router import ToolDefinition
from neo_core.tools.home_assistant import HomeAssistantClient
from neo_core.tools.weather import fetch_weather


def _parse_iso_dt(raw: str, tz: ZoneInfo) -> datetime:
    dt = datetime.fromisoformat(raw.strip())
    return dt if dt.tzinfo else dt.replace(tzinfo=tz)


class ToolRegistry:
    """Exposes deterministic tools to the cognitive loop and audits every invocation."""

    def __init__(
        self,
        settings: Settings,
        store: NeoStore,
        protocols: ProtocolManager,
        ha: HomeAssistantClient | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._protocols = protocols
        self._ha = ha
        self._tz = ZoneInfo(settings.timezone)

    def definitions(self) -> list[ToolDefinition]:
        """Return JSON Schema tool definitions for the LLM."""
        target_keys = sorted(self._settings.light_targets)
        return [
            ToolDefinition(
                name="control_lights",
                description=(
                    "Enciende, apaga o ajusta brillo/color de luces en Home Assistant y verifica "
                    "el estado físico real en la misma llamada. Objetivos válidos: "
                    + ", ".join(target_keys)
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "target": {"type": "string", "enum": target_keys},
                        "turn_on": {"type": "boolean"},
                        "brightness_pct": {"type": "integer", "minimum": 0, "maximum": 100},
                        "color": {
                            "type": "string",
                            "description": (
                                "calida (2700K), neutra (4000K), fria (6000K) o blue, red, "
                                "green, white, purple, pink, yellow, orange"
                            ),
                        },
                    },
                    "required": ["target", "turn_on"],
                },
            ),
            ToolDefinition(
                name="get_lights_status",
                description="Consulta el estado real de las seis luces configuradas de la casa.",
                input_schema={"type": "object", "properties": {}},
            ),
            ToolDefinition(
                name="party_control",
                description=(
                    "Controla o consulta el modo global Party (Off, Disco Sync, Rainbow Wave, "
                    "Breath, Neon Party, Color Chase, Chill Sunset, Tapo Party, Tapo Relax, "
                    "Navidad), velocidad (0.5-10s), intensidad (10-100 paso 5) o temporizador."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["status", "set"]},
                        "mode": {"type": "string"},
                        "speed": {"type": "number"},
                        "brightness": {"type": "integer"},
                        "timer_seconds": {"type": "integer"},
                    },
                    "required": ["action"],
                },
            ),
            ToolDefinition(
                name="get_ha_entity",
                description="Consulta el estado bruto de cualquier entidad en Home Assistant.",
                input_schema={
                    "type": "object",
                    "properties": {"entity_id": {"type": "string"}},
                    "required": ["entity_id"],
                },
            ),
            ToolDefinition(
                name="get_weather",
                description=(
                    "Obtiene clima actual y previsión de 3 días en Madrid (Open-Meteo) "
                    "con recomendaciones prácticas."
                ),
                input_schema={"type": "object", "properties": {}},
            ),
            ToolDefinition(
                name="create_agenda_item",
                description="Crea una tarea (fecha opcional), evento o recordatorio en PostgreSQL.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string", "enum": ["tarea", "evento", "recordatorio"]},
                        "title": {"type": "string"},
                        "due_at_iso": {
                            "type": "string",
                            "description": (
                                "Fecha/hora ISO 8601 (obligatoria para evento/recordatorio)."
                            ),
                        },
                        "details": {"type": "string"},
                        "project_slug": {"type": "string"},
                    },
                    "required": ["kind", "title"],
                },
            ),
            ToolDefinition(
                name="list_agenda_items",
                description="Lista elementos de agenda (pendiente, completado, cancelado o todas).",
                input_schema={
                    "type": "object",
                    "properties": {
                        "status": {
                            "type": "string",
                            "enum": ["pendiente", "completado", "cancelado", "notificado", "todas"],
                        },
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    },
                },
            ),
            ToolDefinition(
                name="close_agenda_item",
                description=(
                    "Marca una tarea/evento/recordatorio pendiente como completado o cancelado."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "item_id": {"type": "integer"},
                        "status": {"type": "string", "enum": ["completado", "cancelado"]},
                    },
                    "required": ["item_id", "status"],
                },
            ),
            ToolDefinition(
                name="schedule_wake_up",
                description=(
                    "Programa un despertador conversacional (recurrente por días de semana "
                    "1=Lunes..7=Domingo o fecha puntual), con opciones de luces, música y briefing."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "wake_time_hhmm": {"type": "string", "description": "Hora HH:MM"},
                        "label": {"type": "string"},
                        "days_of_week": {
                            "type": "array",
                            "items": {"type": "integer", "minimum": 1, "maximum": 7},
                        },
                        "one_shot_date": {"type": "string", "description": "YYYY-MM-DD opcional"},
                        "lights_enabled": {"type": "boolean"},
                        "light_target": {"type": "string"},
                        "brightness_pct": {"type": "integer"},
                        "music_enabled": {"type": "boolean"},
                        "media_player": {"type": "string"},
                        "media_source": {"type": "string"},
                        "morning_briefing": {"type": "boolean"},
                    },
                    "required": ["wake_time_hhmm"],
                },
            ),
            ToolDefinition(
                name="list_wake_schedules",
                description="Lista las alarmas/rutinas de despertador configuradas.",
                input_schema={"type": "object", "properties": {}},
            ),
            ToolDefinition(
                name="log_night_event",
                description=(
                    "Registra un evento en la cola de eventos respetando Quiet Hours para "
                    "incluirlo en el próximo resumen matinal."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "source": {"type": "string"},
                        "severity": {
                            "type": "string",
                            "enum": ["info", "warning", "high", "critical"],
                        },
                        "title": {"type": "string"},
                        "details": {"type": "object"},
                    },
                    "required": ["source", "severity", "title"],
                },
            ),
            ToolDefinition(
                name="get_morning_digest",
                description=(
                    "Compila el briefing matinal actual: eventos nocturnos acumulados, "
                    "clima de Madrid con recomendaciones y agenda pendiente."
                ),
                input_schema={"type": "object", "properties": {}},
            ),
            ToolDefinition(
                name="open_project",
                description=(
                    "Crea o actualiza un expediente de proyecto vivo («Index as: Mark II»)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "slug": {"type": "string"},
                        "name": {"type": "string"},
                        "description": {"type": "string"},
                        "repo_path": {"type": "string"},
                        "set_active": {"type": "boolean"},
                    },
                    "required": ["slug", "name"],
                },
            ),
            ToolDefinition(
                name="list_projects",
                description="Lista proyectos vivos registrados.",
                input_schema={"type": "object", "properties": {}},
            ),
            ToolDefinition(
                name="save_memory",
                description="Guarda un hecho, preferencia, decisión técnica o nota duradera.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "kind": {
                            "type": "string",
                            "enum": ["fact", "preference", "note", "decision", "incident"],
                        },
                        "title": {"type": "string"},
                        "body": {"type": "string"},
                        "project_slug": {"type": "string"},
                    },
                    "required": ["kind", "title", "body"],
                },
            ),
            ToolDefinition(
                name="search_memories",
                description=(
                    "Busca recuerdos, notas y decisiones previas usando búsqueda Full-Text."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                    },
                },
            ),
            ToolDefinition(
                name="create_draft",
                description=(
                    "Guarda un borrador de correo, mensaje o playbook AWX en estado pending_review "
                    "para que el usuario lo revise antes de enviarse o ejecutarse."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "channel": {
                            "type": "string",
                            "enum": ["email", "telegram", "message", "playbook"],
                        },
                        "recipient": {"type": "string"},
                        "subject": {"type": "string"},
                        "body": {"type": "string"},
                    },
                    "required": ["channel", "body"],
                },
            ),
            ToolDefinition(
                name="list_drafts",
                description="Lista borradores pendientes de revisión o historial de borradores.",
                input_schema={
                    "type": "object",
                    "properties": {"status": {"type": "string"}},
                },
            ),
            ToolDefinition(
                name="set_protocol",
                description=(
                    "Cambia el protocolo operativo activo (standard, deep_work, away_guard, "
                    "sleep_mode, incident_room, private_server, clean_slate)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "confirmed": {"type": "boolean"},
                    },
                    "required": ["name"],
                },
            ),
        ]

    async def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        session_id: str,
        model_used: str,
    ) -> tuple[str, bool]:
        """Run the named tool and return (json_output, is_error)."""
        started = time_mod.perf_counter()
        ok = True
        try:
            result = await self._dispatch(name, arguments)
            payload = json.dumps(result, ensure_ascii=False)
        except Exception as exc:
            ok = False
            payload = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

        elapsed_ms = round((time_mod.perf_counter() - started) * 1000)
        try:
            await self._store.record_tool_audit(
                session_id=session_id,
                model_used=model_used,
                tool_name=name,
                ok=ok,
                duration_ms=elapsed_ms,
                summary={"args_keys": sorted(arguments.keys())},
            )
        except Exception:
            pass
        return payload, not ok

    def _require_ha(self) -> HomeAssistantClient:
        if self._ha is None:
            raise RuntimeError("Home Assistant no está configurado (falta NEO_HA_TOKEN en .env).")
        return self._ha

    async def _dispatch(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "control_lights":
            ha = self._require_ha()
            report = await ha.set_lights(
                args["target"],
                turn_on=bool(args["turn_on"]),
                brightness_pct=args.get("brightness_pct"),
                color=args.get("color"),
            )
            return asdict(report)

        if name == "get_lights_status":
            ha = self._require_ha()
            snapshot = await ha.get_lights_snapshot()
            return {"ok": True, "lights": [asdict(item) for item in snapshot]}

        if name == "party_control":
            ha = self._require_ha()
            if args["action"] == "status":
                return {"ok": True, "status": await ha.get_party_status()}
            return await ha.set_party_mode(
                mode=args.get("mode"),
                speed=args.get("speed"),
                brightness=args.get("brightness"),
                timer_seconds=args.get("timer_seconds"),
            )

        if name == "get_ha_entity":
            ha = self._require_ha()
            return {"ok": True, "entity": await ha.get_raw_entity(args["entity_id"])}

        if name == "get_weather":
            return {"ok": True, "weather": await fetch_weather(self._settings)}

        if name == "create_agenda_item":
            kind = args["kind"]
            due_raw = args.get("due_at_iso")
            if kind in {"evento", "recordatorio"} and not due_raw:
                raise ValueError(f"Un {kind} requiere fecha y hora (due_at_iso).")
            due_dt = _parse_iso_dt(due_raw, self._tz) if due_raw else None
            row = await self._store.create_agenda_item(
                kind=kind,
                title=args["title"],
                due_at=due_dt,
                details=args.get("details", ""),
                project_slug=args.get("project_slug"),
            )
            return {"ok": True, "item": row}

        if name == "list_agenda_items":
            items = await self._store.list_agenda_items(
                status=args.get("status", "pendiente"),
                limit=int(args.get("limit", 20)),
            )
            return {"ok": True, "items": items}

        if name == "close_agenda_item":
            row = await self._store.close_agenda_item(int(args["item_id"]), args["status"])
            if not row:
                return {"ok": False, "error": "Elemento no encontrado o ya cerrado."}
            return {"ok": True, "item": row}

        if name == "schedule_wake_up":
            hh, mm = (int(p) for p in args["wake_time_hhmm"].strip().split(":"))
            one_shot = (
                date.fromisoformat(args["one_shot_date"])
                if args.get("one_shot_date")
                else None
            )
            actions = {
                "lights": {
                    "enabled": args.get("lights_enabled", True),
                    "mode": "gradual",
                    "target": args.get("light_target", "salon"),
                    "brightness_pct": args.get("brightness_pct", 40),
                },
                "music": {
                    "enabled": args.get("music_enabled", False),
                    "media_player": args.get("media_player", ""),
                    "source": args.get("media_source", ""),
                },
                "morning_briefing": args.get("morning_briefing", True),
                "include_night_events": True,
                "include_weather_advice": True,
            }
            sched = await self._store.create_wake_schedule(
                time(hour=hh, minute=mm),
                label=args.get("label", "Despertador principal"),
                days_of_week=args.get("days_of_week"),
                one_shot_date=one_shot,
                actions=actions,
            )
            return {"ok": True, "schedule": sched}

        if name == "list_wake_schedules":
            return {"ok": True, "schedules": await self._store.list_wake_schedules(False)}

        if name == "log_night_event":
            now = datetime.now(self._tz)
            quiet = self._protocols.effective_quiet_hours(
                now.time(),
                self._settings.quiet_hours_start,
                self._settings.quiet_hours_end,
            )
            severity = EventSeverity(args["severity"])
            delivery = decide_event_delivery(
                severity,
                is_quiet=quiet,
                user_away=(self._protocols.active_protocol == "away_guard"),
            )
            row = await self._store.enqueue_event(
                source=args["source"],
                severity=severity.value,
                title=args["title"],
                delivery_status=delivery.value,
                payload=args.get("details") or {},
            )
            return {"ok": True, "event": row, "quiet_hours_active": quiet}

        if name == "get_morning_digest":
            events = await self._store.get_queued_events()
            agenda = await self._store.list_agenda_items(status="pendiente", limit=15)
            try:
                weather: dict[str, Any] = await fetch_weather(self._settings)
            except Exception as exc:
                weather = {"error": str(exc)}
            return {
                "ok": True,
                "night_events": events,
                "pending_agenda": agenda,
                "weather": weather,
            }

        if name == "open_project":
            proj = await self._store.upsert_project(
                slug=args["slug"],
                name=args["name"],
                description=args.get("description", ""),
                repo_path=args.get("repo_path", ""),
            )
            if args.get("set_active", True):
                self._protocols.active_project = proj["slug"]
            return {"ok": True, "project": proj}

        if name == "list_projects":
            return {"ok": True, "projects": await self._store.list_projects()}

        if name == "save_memory":
            mem = await self._store.save_memory(
                kind=args["kind"],
                title=args["title"],
                body=args["body"],
                project_slug=args.get("project_slug") or self._protocols.active_project,
            )
            return {"ok": True, "memory": mem}

        if name == "search_memories":
            rows = await self._store.search_memories(
                query=args.get("query", ""), limit=int(args.get("limit", 8))
            )
            return {"ok": True, "memories": rows}

        if name == "create_draft":
            draft = await self._store.create_draft(
                channel=args["channel"],
                recipient=args.get("recipient", ""),
                subject=args.get("subject", ""),
                body=args["body"],
            )
            return {
                "ok": True,
                "draft": draft,
                "note": (
                    "Borrador guardado en pending_review. Muéstralo al usuario antes de enviar."
                ),
            }

        if name == "list_drafts":
            rows = await self._store.list_drafts(status=args.get("status"))
            return {"ok": True, "drafts": rows}

        if name == "set_protocol":
            try:
                spec = self._protocols.activate(
                    args["name"], confirmed=bool(args.get("confirmed", False))
                )
            except ConfirmationRequiredError as exc:
                return {"ok": False, "requires_confirmation": True, "message": str(exc)}
            return {"ok": True, "protocol": asdict(spec)}

        raise ValueError(f"Herramienta desconocida: {name!r}")
