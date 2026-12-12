"""Reproduce the two morning failures with no live devices, bot, weather or speech API."""

import asyncio
import io
import json
import wave
from collections import Counter
from datetime import datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from neo_core.config import Settings
from neo_core.core.incident_digest import spoken_incidents, summarize_events
from neo_core.core.scheduler import NeoScheduler, ProactiveNotification
from neo_core.db.store import InMemoryStore
from neo_core.llm.router import LLMRouter
from neo_core.main import AppContainer, create_app
from neo_core.tools.home_assistant import HomeAssistantClient

NOW = datetime(2026, 12, 12, 8, 36, tzinfo=ZoneInfo("Europe/Madrid"))
WAKE = {"id": 4, "label": "Despertador", "actions": {"lights": {"enabled": False}}}


def settings(**overrides):
    return Settings(
        _env_file=None,
        timezone="Europe/Madrid",
        ha_token="",
        llm_api_key="",
        ha_media_player="media_player.habitacion",
        tts_enabled=True,
        **overrides,
    )


def notification():
    return ProactiveNotification(
        "neo_wake_4", "morning_briefing", "Buenos días", "Son las 08:36.", NOW.isoformat()
    )


def playing(url):
    return {"state": "playing", "attributes": {"media_content_id": url}}


def test_night_summary_names_rooms_and_preserves_critical_alerts():
    events = []
    for lamp, count in (("kitchen_light_1", 8), ("kitchen_light_2", 8), ("dicroico_2", 2)):
        events.extend(
            [
                {
                    "source": "home_assistant",
                    "severity": "warning",
                    "title": f"Entidad HA 'light.{lamp}' en estado unavailable",
                }
            ]
            * count
        )
    for i in range(4):
        events.append(
            {
                "source": "home_assistant",
                "severity": "critical",
                "title": f"Home Assistant inaccesible (http://10.0.0.{i}/api)",
            }
        )
    digest = summarize_events(events)
    assert (digest["total"], digest["distinct"]) == (22, 7)
    text = spoken_incidents(digest)
    assert text.startswith("Alerta crítica.")
    assert "la cocina y el salón" in text
    assert all(t not in text for t in ("10.0.", "light.", "unavailable", "home_assistant", "veces"))
    assert text.count("cocina") == 1


async def test_one_recording_when_weather_takes_longer_than_old_cutoff(monkeypatch):
    cfg = settings()

    async def weather(_cfg):
        await asyncio.sleep(0.25)
        return {
            "city": "Madrid",
            "current": {"temperature_c": 0.9, "condition": "despejado"},
            "today": {"temp_max_c": 13.3},
            "advice": ["Le vendrá bien un abrigo."],
        }

    monkeypatch.setattr("neo_core.core.scheduler.fetch_weather", weather)
    app = AppContainer(cfg, store=InMemoryStore())
    app.ha = AsyncMock()
    app.ha.get_raw_entity.return_value = playing("clip")
    app.broadcaster.speak_on_house_speaker = AsyncMock(
        return_value={"ok": True, "audio_url": "clip"}
    )
    try:
        n = await app.scheduler._run_routine(WAKE, NOW, reminder=False)
        assert len(app.scheduler.recent_notifications) == 1
        app.broadcaster.speak_on_house_speaker.assert_awaited_once()
        assert n.body == app.broadcaster.speak_on_house_speaker.await_args.args[0]
        assert n.body.startswith("Buenos días, señor. Son las 08:36.")
        assert "En Madrid estamos a un grado." in n.body and "13 grados" in n.body
        assert "abrigo" in n.body and "°C" not in n.body
        assert "agenda despejada" not in n.body.lower()
        assert n.delivery["speaker"] == "playing"
    finally:
        await app.close()


async def test_followup_waits_until_previous_audio_really_stops():
    app = AppContainer(settings(), store=InMemoryStore())
    app.ha = AsyncMock()
    app.ha.get_raw_entity.side_effect = [playing("greeting"), {"state": "idle"}]
    first = AsyncMock(
        return_value={"ok": True, "audio_url": "greeting", "entity_id": "media_player.a"}
    )
    second = AsyncMock(return_value={"ok": True})
    try:
        await app._cast_serialized(first, reserve_seconds=0.01)
        followup = asyncio.create_task(app._cast_serialized(second))
        await asyncio.sleep(0.1)
        second.assert_not_awaited()
        await asyncio.wait_for(followup, timeout=2)
        assert app.ha.get_raw_entity.await_count == 2
        second.assert_awaited_once()
    finally:
        await app.close()


@pytest.mark.parametrize(
    ("delivery", "consumed"),
    [
        ({"speaker": "failed", "telegram": "failed", "home_assistant": "accepted"}, False),
        ({"speaker": "playing", "audio": "chime", "telegram": "unreachable"}, False),
        ({"speaker": "accepted", "telegram": "unknown"}, False),
        ({"speaker": "playing", "telegram": "failed"}, True),
        ({"speaker": "failed", "telegram": "accepted"}, True),
    ],
)
async def test_failed_or_chime_only_delivery_keeps_night_events(delivery, consumed):
    cfg = settings()
    store = InMemoryStore()
    await store.enqueue_event("ha", "warning", "Conexión perdida", "queued_for_morning")

    async def send(n):
        assert len(await store.get_queued_events()) == 1
        n.delivery.update(delivery)

    scheduler = NeoScheduler(cfg, store, LLMRouter(cfg), on_notify=send)
    row = {**WAKE, "actions": {**WAKE["actions"], "include_weather_advice": False}}
    try:
        n = await scheduler._run_routine(row, NOW, reminder=False)
        assert "Conexión perdida" in n.body
        assert bool(await store.get_queued_events()) is not consumed
    finally:
        await scheduler._router.close()


async def test_slow_light_failure_does_not_block_or_interrupt_voice(monkeypatch):
    cfg = settings()
    ha = AsyncMock()
    release = asyncio.Event()

    async def slow_lights(**kwargs):
        await release.wait()
        return {"lights": {"ok": False}}

    ha.trigger_wake_routine.side_effect = slow_lights
    seen = []

    async def send(n):
        seen.append(n)
        if n.speaker:
            assert not release.is_set()
            release.set()

    scheduler = NeoScheduler(cfg, InMemoryStore(), LLMRouter(cfg), ha, send)
    row = {
        "id": 4,
        "title": "Salir hacia la reunión",
        "actions": {
            "morning_briefing": True,
            "include_weather_advice": False,
            "lights": {"enabled": True, "transition_seconds": 60},
        },
    }
    try:
        await asyncio.wait_for(scheduler._run_routine(row, NOW, reminder=True), timeout=1)
        assert [n.speaker for n in seen] == [True, False]
        assert "Es hora de salir hacia la reunión" in seen[0].body
        assert "verificar" in seen[1].body
        assert seen[0].delivery["lights"] == "failed"
    finally:
        release.set()
        await scheduler._router.close()


class OfflineTTS:
    async def synthesize_mp3(self, text):
        raise OSError("no connection")


async def test_offline_voice_uses_a_single_playable_local_chime(monkeypatch):
    cfg = settings()
    api = create_app(cfg, store=InMemoryStore(), synthesizer=OfflineTTS(), enable_background=False)
    app = api.state.container
    app.ha = AsyncMock()
    app.broadcaster._ha = app.ha
    url = cfg.public_base_url.rstrip("/") + "/v1/voice/alarm.wav"
    app.ha.get_raw_entity.return_value = playing(url)
    try:
        n = notification()
        await app._fanout_notification(n)
        assert n.delivery["audio"] == "chime" and n.delivery["speaker"] == "playing"
        app.ha.play_audio_url.assert_awaited_once_with(cfg.ha_media_player, url)
        follow = ProactiveNotification(
            "neo_wake_4_briefing", n.kind, n.title, "El tiempo", n.created_at
        )
        app._cast_busy_until = 0
        await app._fanout_notification(follow)
        assert follow.delivery["speaker"] == "failed"
        app.ha.play_audio_url.assert_awaited_once()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api)) as http:
            response = await http.get(url)
            assert response.headers["content-type"] == "audio/wav"
            with wave.open(io.BytesIO(response.content)) as wav:
                assert 3 < wav.getnframes() / wav.getframerate() < 5
            part = await http.get(url, headers={"Range": "bytes=0-3"})
            assert part.status_code == 206 and part.content == b"RIFF"
    finally:
        await app.close()


@pytest.mark.parametrize(
    ("failure", "expected", "calls"),
    [("offline", "playing", 2), ("400", "failed", 1), ("ambiguous", "unknown", 1)],
)
async def test_retry_only_before_speaker_request_reaches_ha(monkeypatch, failure, expected, calls):
    monkeypatch.setattr("neo_core.core.delivery.CONNECT_BACKOFF", (0,))
    app = AppContainer(settings(), store=InMemoryStore())
    app.ha = AsyncMock()
    app.ha.get_raw_entity.return_value = playing("clip")
    response = httpx.Response(400, request=httpx.Request("POST", "http://test.invalid"))
    error = {
        "offline": httpx.ConnectError("network"),
        "ambiguous": httpx.ReadTimeout("late"),
        "400": httpx.HTTPStatusError("rejected", request=response.request, response=response),
    }[failure]
    app.broadcaster.speak_on_house_speaker = AsyncMock(
        side_effect=[error, {"ok": True, "audio_url": "clip"}]
    )
    app.telegram.broadcast_notification = AsyncMock(return_value="accepted")
    try:
        n = notification()
        await app._fanout_notification(n)
        assert n.delivery["speaker"] == expected
        if failure == "400":
            assert n.delivery["speaker_error"] == "http_400"
        assert app.broadcaster.speak_on_house_speaker.await_count == calls
        app.telegram.broadcast_notification.assert_awaited_once()
        assert n.delivery["telegram"] == "accepted"
    finally:
        await app.close()


async def test_retry_only_disconnected_recipient_and_chunk(monkeypatch):
    monkeypatch.setattr("neo_core.core.delivery.CONNECT_BACKOFF", (0,))
    cfg = settings(telegram_bot_token="fake-token", telegram_allowed_user_ids="101,102")
    app = AppContainer(cfg, store=InMemoryStore())
    await app.telegram._client.aclose()
    counts = Counter()

    def handler(req):
        data = json.loads(req.content)
        key = (data["chat_id"], len(data["text"]) == 3900)
        counts[key] += 1
        if key == (102, False) and counts[key] == 1:
            raise httpx.ConnectTimeout("unreachable")
        return httpx.Response(200, json={"ok": True})

    app.telegram._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    n = ProactiveNotification("alert", "reminder", "NEO", "a" * 4100, NOW.isoformat())
    try:
        assert await app.telegram.broadcast_notification(n) == "accepted"
        assert counts == {(101, True): 1, (101, False): 1, (102, True): 1, (102, False): 2}
        app.telegram._record_connection(False)
        history = app.telegram.connection_history()
        assert history["lost_at"] and not history["recovered_at"]
        app.telegram._record_connection(False)
        assert app.telegram.connection_history() == history
        app.telegram._record_connection(True)
        report = await app.tools._dispatch("manage_routine", {"action": "deliveries"}, "web", None)
        assert report["telegram_polling"]["recovered_at"]
        assert report["telegram_polling"]["lost_at"] == history["lost_at"]
    finally:
        await app.close()


@pytest.mark.parametrize("connected", [True, False])
async def test_wake_retries_light_write_only_on_connect_failure(connected):
    writes = 0

    def handler(req):
        nonlocal writes
        if req.method == "POST":
            writes += 1
            if connected:
                raise httpx.ReadTimeout("result uncertain")
            if writes == 1:
                raise httpx.ConnectError("network")
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"entity_id": "light.entrance", "state": "on"})

    async with httpx.AsyncClient(
        base_url="http://ha.invalid", transport=httpx.MockTransport(handler)
    ) as client:
        ha = HomeAssistantClient(settings(), client=client, verify_delay_s=0)
        report = await ha.trigger_wake_routine(light_target="entrance")
        assert report["lights"]["ok"] is not connected
        assert writes == (1 if connected else 2)
