"""Read bounded calendar and travel summaries from explicitly configured HA entities."""

import asyncio
import math
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from neo_core.config import Settings
from neo_core.core.routines import local_dt
from neo_core.tools.home_assistant import HomeAssistantClient


async def calendar_summary(cfg: Settings, ha: HomeAssistantClient | None, day: date) -> dict:
    tz = ZoneInfo(cfg.timezone)
    start = datetime.combine(day, time(), tz)
    events = []
    unavailable = 0
    for entity in cfg.ha_calendars:
        if not ha:
            unavailable += 1
            continue
        try:
            async with asyncio.timeout(5):
                rows = await ha.calendar_events(
                    entity, start.isoformat(), (start + timedelta(days=1)).isoformat()
                )
            for entry in rows:
                raw = entry.get("start") or {}
                stamp = (raw.get("dateTime") or raw.get("date")) if isinstance(raw, dict) else raw
                if not stamp:
                    continue
                events.append(
                    {
                        "start": local_dt(stamp, tz).isoformat(),
                        "title": str(entry.get("summary") or "Cita")[:180],
                    }
                )
        except Exception:
            unavailable += 1
    return {
        "configured": bool(cfg.ha_calendars),
        "unavailable": unavailable,
        "events": sorted(events, key=lambda e: e["start"])[:20],
    }


async def travel_plan(
    cfg: Settings, ha: HomeAssistantClient | None, options: dict, now: datetime
) -> dict:
    route = options["route"]
    sensor = cfg.travel_routes.get(route, "")
    if not ha or not sensor.startswith("sensor."):
        raise ValueError("No hay sensor de trayecto configurado para esa ruta.")
    arrival = local_dt(options["arrival_at"], ZoneInfo(cfg.timezone))
    margin = options.get("buffer_minutes", 10)
    if type(margin) is not int or not 0 <= margin <= 180:
        raise ValueError("Margen no válido.")
    async with asyncio.timeout(6):
        raw = await ha.get_raw_entity(sensor)
    unit = raw.get("attributes", {}).get("unit_of_measurement")
    factor = {"min": 1, "minutes": 1, "s": 1 / 60, "h": 60}.get(unit)
    if not factor or not raw.get("last_updated"):
        raise ValueError("Falta la unidad o la fecha de la estimación.")
    age = now.astimezone(UTC) - datetime.fromisoformat(raw["last_updated"]).astimezone(UTC)
    if age < -timedelta(minutes=1) or age > timedelta(minutes=30):
        raise ValueError("La estimación del viaje no es reciente.")
    minutes = math.ceil(float(raw["state"]) * factor)
    if not 0 < minutes <= 1440:
        raise ValueError("Duración del viaje fuera de rango.")
    departure = (arrival.astimezone(UTC) - timedelta(minutes=minutes + margin)).astimezone(
        ZoneInfo(cfg.timezone)
    )
    return {
        "route": route,
        "travel_minutes": minutes,
        "buffer_minutes": margin,
        "arrival_at": arrival.isoformat(),
        "depart_by": departure.isoformat(),
        "observed_at": raw["last_updated"],
    }


async def day_plan(cfg: Settings, ha: HomeAssistantClient | None, args: dict) -> dict[str, Any]:
    now = datetime.now(ZoneInfo(cfg.timezone))
    day = date.fromisoformat(args["date"]) if args.get("date") else now.date()
    data = {
        "ok": True,
        "calendar": await calendar_summary(cfg, ha, day),
        "routes": sorted(cfg.travel_routes),
        "travel_status": "not_requested" if cfg.travel_routes else "not_configured",
    }
    if args.get("route"):
        if not args.get("arrival_at"):
            raise ValueError("Indique la hora de llegada para estimar la salida.")
        try:
            data["estimate"] = await travel_plan(cfg, ha, args, now)
            data["travel_status"] = "estimated"
        except Exception:
            data["estimate_unavailable"] = True
            data["travel_status"] = "unavailable"
    return data
