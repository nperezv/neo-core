"""Mark II routine regressions. All services are fakes except opt-in disposable PostgreSQL."""

import asyncio
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from neo_core.agent.loop import NeoAgent
from neo_core.config import Settings
from neo_core.core.protocols import ProtocolManager
from neo_core.core.routines import Routines
from neo_core.core.scheduler import NeoScheduler
from neo_core.db.store import InMemoryStore, PostgresStore
from neo_core.llm.router import LLMResponse, LLMRouter, TokenUsage, ToolCall
from neo_core.tools.home_assistant import HomeAssistantClient
from neo_core.tools.registry import ToolRegistry

WHEN = datetime(2026, 12, 12, 8, 30, tzinfo=ZoneInfo("Europe/Madrid"))
DAY = WHEN.date().isoformat()
NEW = {"title": "Salir a la reunión", "kind": "reminder", "due_at_iso": WHEN.isoformat()}
LIGHTS = {"lights_enabled": True, "light_target": "all", "brightness_pct": 60}
ALARM = {"one_shot_date": DAY, "wake_time_hhmm": "08:30", "morning_briefing": False}
EDIT = "manage_routine"
WAKE = "schedule_wake_up"
CREATE = "create_agenda_item"


def config(**kwargs):
    return Settings(_env_file=None, timezone="Europe/Madrid", llm_api_key="", ha_token="", **kwargs)


async def scenario(store):
    cfg = config()
    api = Routines(cfg, store)
    first, second = await asyncio.gather(*(api.dispatch(CREATE, NEW, "s") for _ in range(2)))
    assert first["item"]["id"] == second["item"]["id"]
    assert {first["reused"], second["reused"]} == {True, False}
    with pytest.raises(ValueError, match="existe"):
        await api.dispatch(WAKE, ALARM, "s")
    with pytest.raises(ValueError, match="aclare"):
        await api.dispatch(EDIT, {"action": "cancel"}, "unrelated")
    with pytest.raises(ValueError, match="aclare"):
        await api.dispatch(EDIT, {"action": "cancel"}, "s", project={"slug": "separate"})
    await api.dispatch(EDIT, {"action": "update", **LIGHTS}, "s")
    result = await api.dispatch(
        EDIT,
        {
            "action": "update",
            "date": DAY,
            "morning_briefing": True,
            "include_weather_advice": False,
        },
        "s",
    )
    assert result["routine"]["repeat"] == "once"
    assert result["routine"]["actions"]["lights"]["target"] == "all"
    assert len(await store.list_agenda_items()) == 1
    assert not await store.list_wake_schedules()
    await api.dispatch(EDIT, {"action": "pause"}, "s")
    assert not await store.claim_due_reminders(WHEN)
    await api.dispatch(EDIT, {"action": "resume"}, "s")
    await api.dispatch(EDIT, {"action": "copy", "date": "2026-12-13"}, "s")
    await api.dispatch(EDIT, {"action": "update", "time": "09:00"}, "s")
    await api.dispatch(EDIT, {"action": "cancel"}, "s")
    assert len(await store.list_agenda_items()) == 1
    fake_ha = AsyncMock()
    fake_ha.trigger_wake_routine.return_value = {"lights": {"ok": True}}
    capture = AsyncMock()
    scheduler = NeoScheduler(cfg, store, LLMRouter(cfg), fake_ha, capture)
    assert (
        sum(await asyncio.gather(*(scheduler.check_due_reminders(now=WHEN) for _ in range(2)))) == 1
    )
    assert await scheduler.check_wake_schedules(now=WHEN) == 0
    fake_ha.trigger_wake_routine.assert_awaited_once()
    assert fake_ha.trigger_wake_routine.await_args.kwargs["brightness_pct"] == 60
    assert fake_ha.trigger_wake_routine.await_args.kwargs["light_target"] == "all"
    capture.assert_awaited_once()
    notification = capture.await_args.args[0]
    assert "Es hora de salir a la reunión" in notification.body
    assert notification.body.count("Buenos días") == 1
    assert notification.delivery["lights"] == "verified"
    assert await scheduler.check_due_reminders(now=WHEN + timedelta(days=2)) == 0

    alarm = await api.dispatch(WAKE, {**ALARM, "days_of_week": [1, 2, 3, 4, 5]}, "s")
    assert alarm["schedule"]["days_of_week"] == []
    stale = (await store.list_wake_schedules())[0]
    await api.dispatch(EDIT, {"action": "pause"}, "s")
    assert not await store.claim_wake(stale, WHEN)
    await api.dispatch(EDIT, {"action": "resume"}, "s")
    scheduler.build_morning_briefing = AsyncMock()
    assert (
        sum(await asyncio.gather(*(scheduler.check_wake_schedules(now=WHEN) for _ in range(2))))
        == 1
    )
    scheduler.build_morning_briefing.assert_not_awaited()
    assert not await store.list_wake_schedules()
    assert await scheduler.check_wake_schedules(now=WHEN + timedelta(days=2)) == 0

    reminder = await store.create_agenda_item("reminder", "Salida", WHEN)
    rows = [
        await store.create_wake_schedule(WHEN.time(), one_shot_date=WHEN.date()) for _ in range(2)
    ]
    merge = {
        "action": "merge",
        "ref": f"reminder:{reminder['id']}",
        "absorb": [f"alarm:{r['id']}" for r in rows],
        "morning_briefing": True,
        **LIGHTS,
    }
    with pytest.raises(ValueError):
        await api.dispatch(EDIT, merge, "s")
    with pytest.raises(ValueError):
        await api.dispatch(EDIT, {**merge, "confirmed": True, "brightness_pct": 120}, "s")
    assert len(await store.list_wake_schedules()) == 2
    merged = await api.dispatch(EDIT, {**merge, "confirmed": True}, "s")
    assert merged["merged"] == merge["absorb"]
    assert not await store.list_wake_schedules()
    assert len(await store.list_agenda_items()) == 1

    weekly = await api.dispatch(
        WAKE,
        {
            "wake_time_hhmm": "09:00",
            "days_of_week": [6],
            "lights_enabled": False,
            "morning_briefing": False,
        },
        "s",
    )
    assert weekly["routine"]["repeat"] == "weekly"
    assert await scheduler.check_wake_schedules(now=WHEN + timedelta(minutes=30)) == 1
    assert await scheduler.check_wake_schedules(now=WHEN + timedelta(days=1, minutes=30)) == 0
    assert await scheduler.check_wake_schedules(now=WHEN + timedelta(days=7, minutes=30)) == 1
    await api.dispatch(EDIT, {"action": "cancel"}, "s")
    assert not await store.list_wake_schedules()
    await store.set_alarm_preferences(("owner", ""), "weekend", {"brightness_pct": 65})
    assert await store.alarm_preferences(("owner", "")) == {"weekend": {"brightness_pct": 65}}
    await store.set_alarm_preferences(("owner", ""), "weekend", None)
    assert await store.alarm_preferences(("owner", "")) == {}
    activity = {"switched": True, "work": 3, "areas": ["automation"], "night": DAY}
    await store.save_conversation_activity("web", "session", activity)
    assert await store.conversation_activity("web", "session") == activity
    assert await store.conversation_activity("telegram", "session") == {}
    assert await store.conversation_activity("web", "other") == {}
    await store.save_conversation_activity("web", "session", {**activity, "work": 5})
    assert (await store.conversation_activity("web", "session"))["work"] == 5
    entry = await store.create_agenda_item("reminder", "Cena", WHEN)
    original = await store.agenda_item(entry["id"])
    different = {**original, "title": "Otra cita"}
    assert not await store.close_agenda_item(entry["id"], "cancelled", expected=different)
    assert await store.agenda_item(entry["id"]) == original
    assert await store.close_agenda_item(entry["id"], "cancelled", expected=original)
    assert not await store.close_agenda_item(entry["id"], "completed", expected=original)
    await scheduler._router.close()


async def test_reminder_and_alarm_lifecycle():
    await scenario(InMemoryStore())


async def test_different_appointments_stay_independent_and_invalid_edits_roll_back():
    store = InMemoryStore()
    api = Routines(config(), store)
    await api.dispatch(CREATE, NEW, "s")
    await api.dispatch(CREATE, {**NEW, "title": "Recoger paquete"}, "t")
    assert len(store.agenda) == 2
    for edit in [
        {"brightness_pct": 0},
        {"date": "2026-03-29", "time": "02:30"},
        {"light_target": "unknown", "lights_enabled": True},
        {"music_enabled": True},
        {"day": "2026-12-13"},
        {"transition_seconds": -1},
        {"time": "25:00"},
    ]:
        with pytest.raises(ValueError):
            await api.dispatch(EDIT, {"action": "update", **edit}, "s")
    assert store.agenda[0]["due_at"] == WHEN.isoformat()
    await api.dispatch(EDIT, {"action": "update", "time": "09:00"}, "s")
    assert store.agenda[1]["due_at"] == WHEN.isoformat()
    assert not store.agenda[0]["actions"]["lights"]["enabled"]


async def test_alarm_recurrence_becomes_once_without_losing_options():
    store = InMemoryStore()
    api = Routines(config(), store)
    await api.dispatch(WAKE, {"wake_time_hhmm": "08:30", "days_of_week": [1, 2], **LIGHTS}, "voice")
    result = await api.dispatch(
        EDIT, {"action": "update", "date": DAY, "morning_briefing": False}, "voice"
    )
    assert result["routine"]["days_of_week"] == []
    assert result["routine"]["actions"]["lights"]["target"] == "all"
    assert len(store.wake_schedules) == 1
    api.focus.clear()
    rows = await api.dispatch(EDIT, {"action": "list"}, "tg")
    ref = rows["routines"][0]["ref"]
    await api.dispatch(EDIT, {"action": "pause", "ref": ref}, "tg")
    assert not await store.list_wake_schedules()
    await api.dispatch(EDIT, {"action": "resume"}, "tg")
    assert len(await store.list_wake_schedules()) == 1
    await api.dispatch(EDIT, {"action": "cancel"}, "tg")
    assert not await store.list_wake_schedules()


def test_postgres_upgrade_and_lifecycle():
    """Only creates and drops its own random test database on an explicit local server."""
    dsn = os.getenv("NEO_TEST_PG_DSN")
    if not dsn:
        pytest.skip("Set NEO_TEST_PG_DSN to an isolated local cluster to run this test")
    name = "neo_test_" + uuid4().hex
    schema = Path(__file__).resolve().parents[1] / "sql" / "001_init.sql"
    db = make_conninfo(dsn, dbname=name)

    async def exercise():
        store = PostgresStore(db, schema)
        await store.initialize()
        try:
            assert len(await store.list_agenda_items()) == 1
            assert (await store.list_agenda_items())[0]["actions"] == {}
            await store.close_agenda_item(1, "completed")
            r_imm = await store.enqueue_event("ha", "warning", "Light off", "immediate")
            assert r_imm["delivery_status"] == "pending"
            r_sil = await store.enqueue_event("ha", "info", "Recovered", "silent_log")
            assert r_sil["delivery_status"] == "dismissed"
            await scenario(store)
        finally:
            await store.close()

    with psycopg.connect(dsn, autocommit=True) as conn:
        assert conn.info.host in ("127.0.0.1", "localhost", "::1")
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            with psycopg.connect(db) as old:
                old.execute(schema.read_text(encoding="utf-8"))
                old.execute("ALTER TABLE neo_v3.agenda DROP COLUMN actions")
                old.execute("INSERT INTO neo_v3.agenda(kind,title) VALUES('task','Legacy')")
            with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
                runner.run(exercise())
        finally:
            conn.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


async def test_three_voice_turns_use_same_routine(monkeypatch):
    cfg = config()
    store = InMemoryStore()
    protocols = ProtocolManager()
    tools = ToolRegistry(cfg, store, protocols)
    router = LLMRouter(cfg)
    agent = NeoAgent(cfg, store, router, protocols, tools)
    turns = [
        ("Recuérdame salir a las ocho y media", CREATE, NEW),
        ("Añade también las luces", EDIT, {"action": "update", **LIGHTS}),
        (
            "Solo hoy y hazme el resumen",
            EDIT,
            {"action": "update", "date": DAY, "morning_briefing": True},
        ),
    ]

    async def fake(messages, **kwargs):
        calls = []
        if messages[-1].role == "user":
            text, name, arguments = turns.pop(0)
            assert text in messages[-1].text
            if name == EDIT:
                assert "Recent routine for follow-up edits: reminder:1" in messages[-1].text
            assert name in {t.name for t in kwargs["tools"]}
            calls.append(ToolCall(id="t", name=name, arguments=arguments))
        else:
            assert json.loads(messages[-1].tool_results[0].content)["ok"]
        return LLMResponse(
            text="Listo", tool_calls=calls, model="mock", provider="mock", usage=TokenUsage()
        )

    monkeypatch.setattr(router, "complete", fake)
    for phrase, name, _ in list(turns):
        context = dict(session_id="tg_test", channel="telegram", device="tg:test")
        result = await agent.chat(phrase, **context)
        if name == EDIT:
            assert "¿Confirma" in result.text
            accepted = await agent.chat("Sí", **context)
            assert accepted.tools_used == [EDIT]
            assert "actualizado" in accepted.text
    assert not turns
    assert len(store.agenda) == 1 and not store.wake_schedules
    assert store.agenda[0]["actions"]["lights"]["target"] == "all"
    assert store.agenda[0]["actions"]["morning_briefing"]
    await router.close()


async def test_light_transition_on_wire_and_music_without_lights():
    calls = []

    def handler(req):
        if req.method == "POST":
            calls.append((req.url.path, json.loads(req.content)))
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"state": "on", "attributes": {"brightness": 153}})

    async with httpx.AsyncClient(
        base_url="http://ha.test", transport=httpx.MockTransport(handler)
    ) as c:
        ha = HomeAssistantClient(config(), client=c, verify_delay_s=0)
        report = await ha.trigger_wake_routine(
            light_target="all", brightness_pct=60, transition_seconds=4
        )
        assert report["lights"]["verified_count"] == 6
        assert calls[0][1]["transition"] == 4
        await ha.trigger_wake_routine(
            lights_enabled=False, media_player_entity="media_player.a", media_source_id="radio"
        )
        assert len(calls) == 2 and calls[1][0].endswith("play_media")
