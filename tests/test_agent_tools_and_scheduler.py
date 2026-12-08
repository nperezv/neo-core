"""Tests for NeoAgent tiering, ToolRegistry, and proactive NeoScheduler."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from neo_core.agent.loop import NeoAgent
from neo_core.config import Settings
from neo_core.core.protocols import ProtocolManager
from neo_core.core.scheduler import NeoScheduler, ProactiveNotification
from neo_core.db.store import InMemoryStore
from neo_core.llm.router import LLMRouter, ModelTier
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
    assert agent.select_tier("Cualquier mensaje") == (ModelTier.LOCAL, True)


@pytest.mark.asyncio
async def test_tools_night_events_wake_schedule_and_morning_briefing() -> None:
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
            "title": "Contenedor postgres reiniciado a las 03:14",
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
        {"kind": "recordatorio", "title": "Revisar playbook AWX", "due_at_iso": past_due},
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
        {"kind": "decision", "title": "Inventario AWX", "body": "Usar Vault para secretos."},
        session_id="s1",
        model_used="m",
    )
    assert is_err is False
    mem_out, _ = await tools.execute(
        "search_memories", {"query": "Vault"}, session_id="s1", model_used="m"
    )
    assert "Inventario AWX" in mem_out

    draft_out, _ = await tools.execute(
        "create_draft",
        {"channel": "email", "recipient": "ops@example.com", "subject": "Aviso", "body": "Hola"},
        session_id="s1",
        model_used="m",
    )
    assert "pending_review" in draft_out

    # Test proactive scheduler notifications
    received: list[ProactiveNotification] = []

    async def capture(notif: ProactiveNotification) -> None:
        received.append(notif)

    scheduler = NeoScheduler(cfg, store, router, on_notify=capture)
    reminders_sent = await scheduler.check_due_reminders()
    assert reminders_sent == 1

    wake_dt = datetime(2026, 12, 8, 7, 30, tzinfo=tz)
    wakes_fired = await scheduler.check_wake_schedules(now=wake_dt)
    assert wakes_fired == 1
    assert any(n.kind == "morning_briefing" for n in received)
    assert await store.get_queued_events() == []
