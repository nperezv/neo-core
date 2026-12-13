"""Tests for persona prompt builder, Web HUD, and FastAPI endpoints."""

from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from neo_core.config import Settings
from neo_core.llm.router import LLMResponse, TokenUsage, ToolCall
from neo_core.main import _resolve_schema_sql, create_app
from neo_core.prompts.jarvis_persona import LiveContext, build_system_prompt


def test_build_system_prompt_injects_live_context() -> None:
    cfg = Settings(user_name="Nelson Pérez", user_title="señor", timezone="Europe/Madrid")
    ctx = LiveContext(
        active_protocol="deep_work",
        presence="home",
        active_project="awx-homelab",
        lights_summary="kitchen off, living_room at 40%",
        pending_night_events=2,
        pending_agenda_items=3,
        quiet_hours_active=True,
        extra_notes=["Node proxmox-01 at 82% RAM"],
    )
    fixed_now = datetime(2026, 12, 8, 9, 15, tzinfo=ZoneInfo("Europe/Madrid"))
    prompt = build_system_prompt(cfg, ctx, now=fixed_now)

    assert "Nelson Pérez" in prompt
    assert "NEVER repeat their full name or say «señor Pérez»" in prompt
    assert "Spanish" in prompt
    assert "Active protocol: deep_work" in prompt
    assert "Active project: awx-homelab" in prompt
    assert "Night events queued for morning briefing: 2" in prompt
    assert "Node proxmox-01 at 82% RAM" in prompt
    assert "NEVER recite the time, lighting states" in prompt
    assert "silent background reference only" in prompt
    assert "unsolicited corrections" in prompt
    assert "CANNOT bootstrap `openssh-server`" in prompt
    assert "CANNOT execute `/workspace` files" in prompt
    assert "Natural J.A.R.V.I.S. Onboarding" in prompt
    assert "workspace_delete" in prompt
    assert "debian12-ansible" in prompt
    assert "delete_memory" in prompt
    assert "retomamos lo del GitLab" in prompt


def test_fastapi_endpoints_and_chat_tool_loop(monkeypatch) -> None:
    cfg = Settings(llm_api_key="sk-ant-test", ha_token="")
    app = create_app(cfg, enable_background=False)

    call_count = 0

    async def fake_complete(messages, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return LLMResponse(
                text="",
                tool_calls=[
                    ToolCall(
                        id="call_1",
                        name="create_agenda_item",
                        arguments={"kind": "task", "title": "Review Proxmox backups"},
                    )
                ],
                model="claude-haiku-5-5",
                provider="anthropic",
                usage=TokenUsage(input_tokens=100, output_tokens=30, cache_read_tokens=80),
            )
        return LLMResponse(
            text="Anotado, señor. Tarea registrada para revisar los backups de Proxmox.",
            tool_calls=[],
            model="claude-haiku-5-5",
            provider="anthropic",
            usage=TokenUsage(input_tokens=120, output_tokens=25, cache_read_tokens=90),
        )

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.container.router, "complete", fake_complete)

        hud = client.get("/")
        assert hud.status_code == 200
        assert "NEO // MARK I" in hud.text
        assert "Nueva sesión" in hud.text

        status = client.get("/v1/status")
        assert status.status_code == 200
        assert status.json()["integrations"]["storage_backend"] == "memory"

        chat_res = client.post(
            "/v1/chat",
            json={"message": "Añade una tarea para revisar backups Proxmox"},
        )
        assert chat_res.status_code == 200
        body = chat_res.json()
        assert "Anotado, señor" in body["reply"]
        assert body["tools_used"] == ["create_agenda_item"]
        assert body["usage"]["cache_read_tokens"] == 170

        agenda = client.get("/v1/agenda").json()["items"]
        assert len(agenda) == 1
        assert agenda[0]["title"] == "Review Proxmox backups"

        conflict = client.post("/v1/protocols/clean_slate/activate")
        assert conflict.status_code == 409

        forged = client.post("/v1/protocols/clean_slate/activate", json={"confirmed": True})
        assert forged.status_code == 409
        assert client.get("/v1/protocols").json()["active"] != "clean_slate"

        lights = client.get("/v1/home/lights")
        assert lights.status_code == 503


def test_resolve_schema_sql_finds_init_script() -> None:
    schema_path = _resolve_schema_sql()
    assert schema_path is not None
    assert schema_path.name == "001_init.sql"
    assert schema_path.exists()
