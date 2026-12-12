"""Offline Home Assistant, traffic, notification and Telegram integration tests."""

import asyncio
from datetime import datetime, time, timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from neo_core.config import Settings
from neo_core.core.day_plan import day_plan, travel_plan
from neo_core.core.routines import Routines
from neo_core.core.scheduler import NeoScheduler, ProactiveNotification
from neo_core.db.store import InMemoryStore
from neo_core.llm.router import LLMRouter
from neo_core.main import AppContainer
from neo_core.tools.home_assistant import HomeAssistantClient

NOW = datetime(2026, 12, 12, 8, tzinfo=ZoneInfo("Europe/Madrid"))
ROUTE = {"route": "oficina", "arrival_at": "2026-12-12T09:00:00+01:00", "buffer_minutes": 10}
REMINDER = {
    "kind": "reminder",
    "title": "Reunión",
    "due_at_iso": "2026-12-12T08:30:00+01:00",
    **ROUTE,
}


def config(**kwargs):
    return Settings(
        _env_file=None,
        timezone="Europe/Madrid",
        ha_token="",
        llm_api_key="",
        ha_calendars=["calendar.private"],
        travel_routes={"oficina": "sensor.journey"},
        quiet_hours_start=time(23),
        quiet_hours_end=time(7),
        **kwargs,
    )


def sensor(minutes=40):
    return {
        "state": str(minutes),
        "attributes": {"unit_of_measurement": "min"},
        "last_updated": NOW.isoformat(),
    }


async def test_calendar_weather_night_opt_out_and_fallback(monkeypatch):
    cfg = config()
    requests = []

    def handler(req):
        requests.append(req)
        assert req.url.path == "/api/calendars/calendar.private"
        assert req.url.params["start"] == "2026-12-12T00:00:00+01:00"
        assert req.url.params["end"] == "2026-12-13T00:00:00+01:00"
        return httpx.Response(
            200, json=[{"summary": "Planificación", "start": {"dateTime": "2026-12-12T09:00:00Z"}}]
        )

    store = InMemoryStore()
    await store.enqueue_event("server", "warning", "Conexión perdida", "queued_for_morning")
    await store.create_agenda_item("event", "Mañana", NOW + timedelta(days=1))
    weather = AsyncMock(
        return_value={
            "current": {"temperature_c": 8, "condition": "lluvia"},
            "today": {"temp_min_c": 3, "temp_max_c": 12},
            "city": "Madrid",
            "advice": ["Lleve paraguas."],
        }
    )
    monkeypatch.setattr("neo_core.core.scheduler.fetch_weather", weather)
    async with httpx.AsyncClient(
        base_url="http://ha.test", transport=httpx.MockTransport(handler)
    ) as client:
        ha = HomeAssistantClient(cfg, client=client)
        scheduler = NeoScheduler(cfg, store, LLMRouter(cfg), ha)
        first = await scheduler.build_morning_briefing(
            now=NOW,
            options={
                "include_calendar": False,
                "include_night_events": False,
                "include_weather_advice": False,
            },
        )
        assert "Conexión" not in first and "Mañana" not in first
        assert not requests and len(await store.get_queued_events()) == 1
        weather.assert_not_awaited()
        preview = await scheduler.build_morning_briefing(now=NOW, preview=True)
        assert "Conexión perdida" in preview and await store.get_queued_events()
        second = await scheduler.build_morning_briefing(now=NOW)
        assert len(requests) == 2
        assert "10:00 · Planificación" in second and "Conexión perdida" in second
        assert "paraguas" in second and "Mañana" not in second
        assert not await store.get_queued_events()
        await scheduler._router.close()


async def test_travel_warning_deduplicates_and_preserves_original():
    cfg = config()
    ha = AsyncMock()
    ha.get_raw_entity.return_value = sensor()
    store = InMemoryStore()
    api = Routines(cfg, store)
    await api.dispatch("create_agenda_item", REMINDER, "tg")
    scheduler = NeoScheduler(cfg, store, LLMRouter(cfg), ha)
    assert await scheduler.check_travel(now=NOW - timedelta(minutes=10)) == 0
    assert (
        sum(await asyncio.gather(scheduler.check_travel(now=NOW), scheduler.check_travel(now=NOW)))
        == 1
    )
    assert await scheduler.check_travel(now=NOW + timedelta(minutes=5)) == 0
    assert "08:10" in scheduler.recent_notifications[0].body
    assert len(await store.list_agenda_items()) == 1
    assert await scheduler.check_due_reminders(now=NOW + timedelta(minutes=30)) == 1
    await scheduler._router.close()


async def test_missing_stale_or_unconfigured_sensors():
    cfg = config()
    ha = AsyncMock()
    ha.get_raw_entity.return_value = sensor()
    with pytest.raises(ValueError):
        await travel_plan(cfg, ha, {**ROUTE, "route": "unknown"}, NOW)
    ha.get_raw_entity.assert_not_awaited()
    with pytest.raises(ValueError):
        await travel_plan(cfg, ha, ROUTE, NOW + timedelta(hours=1))
    plan = await day_plan(cfg, None, ROUTE)
    assert plan["estimate_unavailable"] and "estimate" not in plan
    assert plan["calendar"]["unavailable"] == 1


async def test_alarm_no_summary_no_telegram_no_speech():
    cfg = config()
    store = InMemoryStore()
    await Routines(cfg, store).dispatch(
        "schedule_wake_up",
        {
            "one_shot_date": "2026-12-12",
            "wake_time_hhmm": "08:00",
            "morning_briefing": False,
            "adaptive_lights": True,
        },
        "s",
    )
    ha = AsyncMock()
    ha.trigger_wake_routine.return_value = {"lights": {"ok": True}}
    capture = AsyncMock()
    scheduler = NeoScheduler(cfg, store, LLMRouter(cfg), ha, capture)
    assert await scheduler.check_wake_schedules(now=NOW) == 1
    ha.trigger_wake_routine.assert_awaited_once()
    assert ha.trigger_wake_routine.await_args.kwargs["color"] == "neutral"
    capture.assert_not_awaited()
    assert scheduler.recent_notifications[0].delivery == {"lights": "verified"}
    await scheduler._router.close()


async def test_ha_outage_does_not_swallow_reminder():
    cfg = config()
    store = InMemoryStore()
    await Routines(cfg, store).dispatch(
        "create_agenda_item", {**REMINDER, "lights_enabled": True}, "tg"
    )
    ha = AsyncMock()
    ha.trigger_wake_routine.side_effect = TimeoutError
    ha.create_persistent_notification.side_effect = TimeoutError
    capture = AsyncMock()
    scheduler = NeoScheduler(cfg, store, LLMRouter(cfg), ha, capture)
    await scheduler.check_due_reminders(now=NOW + timedelta(hours=1))
    n = capture.await_args.args[0]
    assert "Reunión" in n.body and "verificar" in n.body
    assert n.delivery["home_assistant"] == "failed"
    await scheduler._router.close()


@pytest.mark.parametrize("fail", ["speaker", "telegram", "neither", "quiet", "disabled"])
async def test_independent_channels_and_receipts(fail, monkeypatch, caplog):
    cfg = config(
        ha_media_player="media_player.a",
        tts_enabled=True,
        telegram_bot_token="fake-token",
        telegram_allowed_user_ids="101",
    )
    app = AppContainer(cfg, store=InMemoryStore())
    app.ha = AsyncMock()
    app.ha.get_raw_entity.return_value = {
        "state": "playing",
        "attributes": {"media_content_id": "clip"},
    }
    app.broadcaster.speak_on_house_speaker = AsyncMock(
        side_effect=TimeoutError if fail == "speaker" else None,
        return_value={"ok": True, "audio_url": "clip"},
    )
    monkeypatch.setattr(app.protocols, "effective_quiet_hours", lambda *a: fail == "quiet")
    await app.telegram._client.aclose()

    def handler(req):
        assert req.url.path.endswith("/sendMessage")
        return httpx.Response(403 if fail == "telegram" else 200, json={"ok": fail != "telegram"})

    app.telegram._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    n = ProactiveNotification(
        "id",
        "reminder",
        "Aviso",
        "Reunión",
        NOW.isoformat(),
        speaker=fail != "disabled",
        telegram=fail != "disabled",
    )
    try:
        await app.scheduler.emit_custom_notification(n)
        assert n.delivery["speaker"] == {
            "quiet": "quiet",
            "disabled": "disabled",
            "speaker": "failed",
        }.get(fail, "playing")
        assert n.delivery["telegram"] == {"telegram": "failed", "disabled": "disabled"}.get(
            fail, "accepted"
        )
        assert "fake-token" not in caplog.text
        receipt = await app.tools._dispatch("manage_routine", {"action": "deliveries"}, "tg", None)
        assert receipt["recent"][0]["delivery"] == n.delivery
    finally:
        await app.close()
