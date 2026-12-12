"""Tests for night incident grouping, alarm preferences, RoutineReply, and non-blocking wakeups."""

import asyncio
import json
from datetime import UTC, datetime, time
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from neo_core.agent.loop import NeoAgent
from neo_core.config import Settings
from neo_core.core.incident_digest import spoken_incidents, summarize_events
from neo_core.core.protocols import ProtocolManager
from neo_core.core.routine_receipts import RoutineReply, confirmation, verified_sources
from neo_core.core.routines import Routines
from neo_core.core.scheduler import NeoScheduler
from neo_core.db.store import InMemoryStore
from neo_core.llm.router import LLMResponse, LLMRouter, TokenUsage, ToolCall
from neo_core.tools.registry import ToolRegistry

NOW = datetime(2026, 12, 12, 8, tzinfo=ZoneInfo("Europe/Madrid"))  # Saturday (weekend)


def _cfg(**kwargs) -> Settings:
    return Settings(
        _env_file=None,
        timezone="Europe/Madrid",
        ha_token="",
        llm_api_key="",
        quiet_hours_start=time(23),
        quiet_hours_end=time(7),
        **kwargs,
    )


async def test_incident_digest_groups_and_prioritizes_severity(monkeypatch):
    monkeypatch.setattr("neo_core.tools.registry.fetch_weather", AsyncMock(return_value={}))
    empty = summarize_events([])
    assert empty == {"total": 0, "distinct": 0, "groups": []}
    assert "nuevas incidencias pendientes" in spoken_incidents(empty)

    events = [
        {"source": "ha", "severity": "info", "title": "Sensor  reconnected"},
        {"source": "proxmox", "severity": "warning", "title": "CPU high"},
        {"source": "Proxmox ", "severity": "critical", "title": "cpu   HIGH"},
        {"source": "ups", "severity": "high", "title": "On battery"},
        {"source": "ups", "severity": "high", "title": "On battery"},
        {"source": "awx", "severity": "info", "title": "Sync delayed"},
    ]
    digest = summarize_events(events)
    assert digest["total"] == 6
    assert digest["distinct"] == 4
    assert digest["groups"][0]["severity"] == "critical"
    assert digest["groups"][0]["count"] == 2
    assert digest["groups"][1]["source"] == "ups"

    spoken = spoken_incidents(digest)
    assert spoken.startswith("Alerta crítica. CPU high.")
    assert "Tengo más detalles" in spoken
    assert "proxmox," not in spoken and "veces" not in spoken

    store = InMemoryStore()
    for item in events[:3]:
        await store.enqueue_event(
            item["source"], item["severity"], item["title"], "queued_for_morning"
        )
    tools = ToolRegistry(_cfg(), store, ProtocolManager())
    res = await tools._dispatch("get_morning_digest", {}, "web", None)
    assert res["ok"] and res["night_events"]["distinct"] == 2
    assert len(await store.get_queued_events()) == 3


async def test_alarm_suggestion_vs_persistent_defaults_across_channels_and_restart():
    cfg = _cfg(telegram_bot_token="tok", telegram_allowed_user_ids="101")
    store = InMemoryStore()
    api = Routines(cfg, store)

    sat1 = await api.dispatch(
        "schedule_wake_up",
        {
            "one_shot_date": "2026-12-12",
            "wake_time_hhmm": "08:00",
            "lights_enabled": True,
            "light_target": "entrance",
            "brightness_pct": 65,
            "adaptive_lights": True,
            "transition_seconds": 5,
            "morning_briefing": True,
        },
        "web_tab_1",
    )
    assert sat1["routine"]["actions"]["lights"]["brightness_pct"] == 65
    assert sat1["suggestion"] is None

    # Simulate container restart (RAM focus cleared) + switch channel & project on Monday.
    api.focus.clear()
    mon = await api.dispatch(
        "schedule_wake_up",
        {"one_shot_date": "2026-12-14", "wake_time_hhmm": "07:00"},
        "tg_101",
        project={"slug": "work"},
    )
    # Weekday alarm must not inherit weekend settings.
    assert mon["suggestion"] is None
    assert mon["routine"]["actions"]["lights"]["brightness_pct"] == 40

    # Saturday #2 from Telegram inherits a ONE-TIME suggestion from the previous weekend alarm.
    sat2 = await api.dispatch(
        "schedule_wake_up",
        {"one_shot_date": "2026-12-19", "wake_time_hhmm": "09:00"},
        "tg_101",
        project={"slug": "home"},
    )
    assert sat2["routine"]["actions"]["lights"]["brightness_pct"] == 40
    assert sat2["suggestion"] is not None
    assert sat2["suggestion"]["brightness_pct"] == 65
    assert "¿Prefiere que use esta vez" in sat2["confirmation"]

    # Accept suggestion ONCE -> updates sat2 without saving persistent defaults yet.
    applied = await api.dispatch(
        "manage_routine",
        {"action": "apply_suggestion", "confirmed": True},
        "tg_101",
        project={"slug": "home"},
    )
    assert applied["routine"]["actions"]["lights"]["brightness_pct"] == 65
    assert "¿Guardo estos ajustes" in applied["confirmation"]
    assert (await api.dispatch("manage_routine", {"action": "preferences"}, "web"))[
        "preferences"
    ] == {}

    # Save defaults explicitly -> applies automatically to Saturday #3 on any channel/project.
    saved = await api.dispatch(
        "manage_routine",
        {"action": "save_defaults", "confirmed": True},
        "tg_101",
        project={"slug": "home"},
    )
    assert saved["period"] == "weekend"
    sat3 = await api.dispatch(
        "schedule_wake_up",
        {"one_shot_date": "2026-12-26", "wake_time_hhmm": "09:30"},
        "web_other",
    )
    assert sat3["routine"]["actions"]["lights"]["target"] == "entrance"
    assert sat3["routine"]["actions"]["lights"]["brightness_pct"] == 65
    assert sat3["suggestion"] is None

    # Clear defaults explicitly from another session -> removes stored weekend preference.
    cleared = await api.dispatch(
        "manage_routine",
        {"action": "clear_defaults", "period": "weekend", "confirmed": True},
        "web_other",
    )
    assert cleared["ok"]
    assert (await api.dispatch("manage_routine", {"action": "preferences"}, "tg_101"))[
        "preferences"
    ] == {}


async def test_routine_reply_deterministic_confirmation_and_hold_speech(monkeypatch):
    cfg = _cfg()
    store = InMemoryStore()
    protocols = ProtocolManager()
    tools = ToolRegistry(cfg, store, protocols)
    router = LLMRouter(cfg)
    agent = NeoAgent(cfg, store, router, protocols, tools)

    async def fake_stream(messages, *, on_text_delta=None, **kwargs):
        if messages[-1].role == "user":
            if on_text_delta:
                # Speculative wrong percentage emitted during tool turn must be held back.
                await on_text_delta("Voy a poner la alarma al 90 %.")
            return LLMResponse(
                text="Voy a poner la alarma al 90 %.",
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="schedule_wake_up",
                        arguments={"one_shot_date": "2026-12-12", "wake_time_hhmm": "08:00"},
                    )
                ],
                model="mock",
                provider="mock",
                usage=TokenUsage(),
            )
        if on_text_delta:
            await on_text_delta("Alarma creada al 90 %.")
        return LLMResponse(
            text="Alarma creada al 90 %.",
            tool_calls=[],
            model="mock",
            provider="mock",
            usage=TokenUsage(),
        )

    monkeypatch.setattr(router, "complete_stream", fake_stream)
    deltas: list[str] = []

    async def capture_delta(chunk: str) -> None:
        deltas.append(chunk)

    reply = await agent.chat(
        "Ponme una alarma a las ocho",
        session_id="web",
        on_text_delta=capture_delta,
    )
    assert "40 %" in reply.text
    assert "90 %" not in reply.text
    assert deltas == [reply.text]

    # Mixed day_plan + reminder turn preserves calendar/travel report AND confirmation.
    rr = RoutineReply(cfg)
    rr.record(
        "get_day_plan",
        {},
        {
            "ok": True,
            "calendar": {"configured": False, "unavailable": 0, "events": []},
            "travel_status": "not_requested",
        },
        False,
    )
    routine_ok = {
        "ok": True,
        "routine": {"ref": "reminder:1", "date": "2026-12-12", "time": "08:30", "days_of_week": []},
        "confirmation": confirmation(
            cfg,
            {
                "ref": "reminder:1",
                "label": "Cita",
                "date": "2026-12-12",
                "time": "08:30",
                "days_of_week": [],
                "state": "active",
                "actions": {"lights": {"enabled": False}, "music": {"enabled": False}},
            },
            "reminder",
        ),
    }
    rr.record("create_agenda_item", {"kind": "reminder"}, routine_ok, False)
    combined = rr.render("Ignorado", ["get_day_plan", "create_agenda_item"])
    assert "No hay un calendario externo configurado." in combined
    assert "He programado el recordatorio «Cita»" in combined

    # Unsupported calendar/commute claims get scrubbed when verified sources are missing.
    scrubbed = verified_sources(
        "En Google Calendar tienes libre. El trayecto dura 15 minutos, tienes tiempo de sobra. "
        "Tu nota sigue en agenda.",
        calendar=False,
        travel=False,
    )
    assert "Google Calendar" not in scrubbed
    assert "15 minutos" not in scrubbed
    assert "Tu nota sigue en agenda." in scrubbed
    assert "No tengo datos verificados de un calendario externo." in scrubbed
    assert "Sin una estimación reciente no puedo confirmar el margen de viaje." in scrubbed
    await router.close()


async def test_scheduler_immediate_wake_alert_without_duplicate_greeting(monkeypatch):
    cfg = _cfg(travel_routes={"oficina": "sensor.route"})
    store = InMemoryStore()
    await Routines(cfg, store).dispatch(
        "schedule_wake_up",
        {
            "one_shot_date": "2026-12-12",
            "wake_time_hhmm": "08:00",
            "lights_enabled": True,
            "morning_briefing": True,
        },
        "web",
    )

    # Simulate a briefing slower than the wake budget without slowing down the suite.
    monkeypatch.setattr("neo_core.core.scheduler._WAKE_JOIN_SECONDS", 0.15)
    # Case 1: fast lights, slow briefing -> wake fires immediately, followup drops dup.
    ha_fast = AsyncMock()
    ha_fast.trigger_wake_routine.return_value = {"lights": {"ok": True}}
    monkeypatch.setattr(
        "neo_core.core.scheduler.fetch_weather",
        AsyncMock(
            return_value={
                "current": {"temperature_c": 9, "condition": "despejado"},
                "today": {"temp_min_c": 4, "temp_max_c": 14},
                "city": "Madrid",
                "advice": [],
            }
        ),
    )

    emitted = []

    async def capture(notif):
        emitted.append((datetime.now(UTC), notif))

    scheduler = NeoScheduler(cfg, store, LLMRouter(cfg), ha_fast, capture)

    async def slow_briefing(**kwargs):
        await asyncio.sleep(0.3)
        return "Buenos días, señor. Son las 08:00.\nClima en Madrid: 9 °C.\nAgenda despejada."

    monkeypatch.setattr(scheduler, "build_morning_briefing", slow_briefing)
    assert await scheduler.check_wake_schedules(now=NOW) == 1
    assert len(emitted) == 2
    first_ts, first = emitted[0]
    second_ts, second = emitted[1]
    assert (second_ts - first_ts).total_seconds() >= 0.1
    assert first.body == "Buenos días, señor. Son las 08:00."
    assert first.delivery["lights"] == "verified"
    assert second.id == f"{first.id}_briefing"
    assert second.title == "NEO | Resumen matinal"
    assert not second.body.startswith("Buenos días")
    assert "Clima en Madrid: 9 °C." in second.body
    await scheduler._router.close()

    # Case 2: slow briefing AND slow lights failing later -> failure warning sent in followup.
    store2 = InMemoryStore()
    await Routines(cfg, store2).dispatch(
        "schedule_wake_up",
        {
            "one_shot_date": "2026-12-12",
            "wake_time_hhmm": "08:00",
            "lights_enabled": True,
            "morning_briefing": True,
        },
        "web",
    )
    ha_slow_fail = AsyncMock()

    async def slow_fail(**kwargs):
        await asyncio.sleep(0.25)
        raise TimeoutError

    ha_slow_fail.trigger_wake_routine.side_effect = slow_fail
    emitted2 = []

    async def capture2(notif):
        emitted2.append((datetime.now(UTC), notif, json.dumps(notif.delivery)))

    scheduler2 = NeoScheduler(cfg, store2, LLMRouter(cfg), ha_slow_fail, capture2)
    monkeypatch.setattr(scheduler2, "build_morning_briefing", slow_briefing)
    assert await scheduler2.check_wake_schedules(now=NOW) == 1
    assert len(emitted2) == 2
    _, wake_notif, wake_snap = emitted2[0]
    _, brief_notif, _ = emitted2[1]
    assert json.loads(wake_snap)["devices"] == "pending"
    assert "devices" not in wake_notif.delivery
    assert wake_notif.delivery["lights"] == "unavailable"
    assert "No he podido verificar todas las luces." in brief_notif.body
    await scheduler2._router.close()
