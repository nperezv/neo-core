"""Tests for NeoAgent tiering, ToolRegistry, and proactive NeoScheduler."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from neo_core.agent.loop import NeoAgent
from neo_core.config import Settings
from neo_core.core.protocols import ProtocolManager
from neo_core.core.scheduler import NeoScheduler, ProactiveNotification
from neo_core.db.store import InMemoryStore
from neo_core.llm.router import LLMResponse, LLMRouter, ModelTier, TokenUsage
from neo_core.tools.registry import ToolRegistry


@pytest.mark.asyncio
async def test_agent_select_tier_auto_escalates_for_engineering() -> None:
    cfg = Settings(llm_api_key="sk-ant-test")
    store = InMemoryStore()
    protocols = ProtocolManager()
    router = LLMRouter(cfg)
    tools = ToolRegistry(cfg, store, protocols)
    agent = NeoAgent(cfg, store, router, protocols, tools)

    assert agent.select_tier("Apaga la luz de la cocina") == (ModelTier.FAST, False)
    assert agent.select_tier("Ayúdame con un playbook para AWX") == (ModelTier.ENGINEER, False)
    assert agent.select_tier("Mira esta captura", has_images=True) == (ModelTier.ENGINEER, False)

    protocols.activate("private_server")
    assert agent.select_tier("Any message") == (ModelTier.LOCAL, True)


@pytest.mark.asyncio
async def test_tools_night_events_wake_schedule_and_morning_briefing(monkeypatch) -> None:
    async def offline_weather(_settings):
        return {"error": "offline test"}

    monkeypatch.setattr("neo_core.core.scheduler.fetch_weather", offline_weather)
    tz = ZoneInfo("Europe/Madrid")
    cfg = Settings(llm_api_key="", weather_city="Madrid")
    store = InMemoryStore()
    protocols = ProtocolManager()
    router = LLMRouter(cfg)
    tools = ToolRegistry(cfg, store, protocols)

    # Sleep mode enforces Quiet Hours even during daytime tests
    await tools.execute("set_protocol", {"name": "sleep_mode"}, session_id="s1", model_used="m")
    out, is_err = await tools.execute(
        "log_night_event",
        {
            "source": "watchdog",
            "severity": "high",
            "title": "Postgres container restarted at 03:14",
        },
        session_id="s1",
        model_used="m",
    )
    assert is_err is False
    assert "queued_for_morning" in out

    # Schedule wake-up for 07:30 every day
    _, is_err = await tools.execute(
        "schedule_wake_up",
        {
            "wake_time_hhmm": "07:30",
            "days_of_week": [1, 2, 3, 4, 5, 6, 7],
            "lights_enabled": True,
        },
        session_id="s1",
        model_used="m",
    )
    assert is_err is False

    # Create a due reminder
    past_due = (datetime.now(tz) - timedelta(minutes=1)).isoformat()
    _, is_err = await tools.execute(
        "create_agenda_item",
        {"kind": "reminder", "title": "Review AWX playbook", "due_at_iso": past_due},
        session_id="s1",
        model_used="m",
    )
    assert is_err is False

    # Create a project, memory, and HITL draft
    _, is_err = await tools.execute(
        "open_project",
        {"slug": "mark-ii", "name": "Homelab AWX", "set_active": True},
        session_id="s1",
        model_used="m",
    )
    assert is_err is False
    _, is_err = await tools.execute(
        "save_memory",
        {"kind": "decision", "title": "AWX Inventory", "body": "Use Vault for secrets."},
        session_id="s1",
        model_used="m",
    )
    assert is_err is False
    mem_out, _ = await tools.execute(
        "search_memories", {"query": "Vault"}, session_id="s1", model_used="m"
    )
    assert "AWX Inventory" in mem_out

    draft_out, _ = await tools.execute(
        "create_draft",
        {"channel": "email", "recipient": "ops@example.com", "subject": "Notice", "body": "Hello"},
        session_id="s1",
        model_used="m",
    )
    assert "pending_review" in draft_out

    # Test proactive scheduler notifications
    received: list[ProactiveNotification] = []

    async def capture(notif: ProactiveNotification) -> None:
        notif.delivery["telegram"] = "accepted"
        received.append(notif)

    scheduler = NeoScheduler(cfg, store, router, on_notify=capture)
    reminders_sent = await scheduler.check_due_reminders()
    assert reminders_sent == 1

    wake_dt = datetime(2026, 12, 8, 7, 30, tzinfo=tz)
    wakes_fired = await scheduler.check_wake_schedules(now=wake_dt)
    assert wakes_fired == 1
    assert any(n.kind == "morning_briefing" for n in received)
    assert await store.get_queued_events() == []


@pytest.mark.asyncio
async def test_agent_stamps_both_sides_of_history_with_local_time(monkeypatch) -> None:
    cfg = Settings(llm_api_key="sk-ant-test", ha_token="", timezone="Europe/Madrid")
    store = InMemoryStore(timezone="Europe/Madrid")
    protocols = ProtocolManager()
    router = LLMRouter(cfg)
    tools = ToolRegistry(cfg, store, protocols)
    agent = NeoAgent(cfg, store, router, protocols, tools)

    await store.append_message("s_hist", "user", "hola Neo")
    store.chat_history[0]["created_at"] = "2026-12-11T13:34:00+00:00"
    await store.append_message("s_hist", "assistant", "Buenas tardes, señor. Son las 14:34.")
    store.chat_history[1]["created_at"] = "2026-12-11T13:34:12+00:00"

    captured_messages = []

    async def fake_complete(messages, **kwargs):
        captured_messages.extend(messages)
        return LLMResponse(
            text="Anotado.",
            tool_calls=[],
            model="claude-haiku-5-5",
            provider="anthropic",
            usage=TokenUsage(),
        )

    monkeypatch.setattr(router, "complete", fake_complete)
    await agent.chat("seguimos", session_id="s_hist")

    assert captured_messages[0].role == "user"
    assert captured_messages[0].text == "[Turn @ 2026-12-11 14:34]\nhola Neo"
    assert captured_messages[1].role == "assistant"
    assert captured_messages[1].text == (
        "[Turn @ 2026-12-11 14:34]\nBuenas tardes, señor. Son las 14:34."
    )
    assert store.chat_history[1]["content"] == "Buenas tardes, señor. Son las 14:34."
