"""Tests for persona prompt builder and FastAPI Step 0 endpoints."""

from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from neo_core.config import Settings
from neo_core.main import create_app
from neo_core.prompts.jarvis_persona import LiveContext, build_system_prompt


def test_build_system_prompt_injects_live_context() -> None:
    cfg = Settings(user_name="Nelson Pérez", user_title="señor", timezone="Europe/Madrid")
    ctx = LiveContext(
        active_protocol="deep_work",
        presence="en casa",
        active_project="awx-homelab",
        lights_summary="cocina apagada, salón al 40%",
        pending_night_events=2,
        pending_agenda_items=3,
        extra_notes=["Nodo proxmox-01 al 82% de RAM"],
    )
    fixed_now = datetime(2026, 12, 8, 9, 15, tzinfo=ZoneInfo("Europe/Madrid"))
    prompt = build_system_prompt(cfg, ctx, now=fixed_now)

    assert "Nelson Pérez" in prompt
    assert "Protocolo activo: deep_work" in prompt
    assert "Proyecto activo: awx-homelab" in prompt
    assert "Eventos acumulados para briefing matinal: 2" in prompt
    assert "Nodo proxmox-01 al 82% de RAM" in prompt


def test_fastapi_step0_endpoints() -> None:
    cfg = Settings(llm_api_key="", ha_token="")
    app = create_app(cfg)

    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        status = client.get("/v1/status")
        assert status.status_code == 200
        data = status.json()
        assert data["active_protocol"] == "standard"
        assert data["integrations"]["llm_configured"] is False

        conflict = client.post("/v1/protocols/clean_slate/activate")
        assert conflict.status_code == 409

        ok = client.post("/v1/protocols/clean_slate/activate", json={"confirmed": True})
        assert ok.status_code == 200
        assert ok.json()["active_protocol"] == "clean_slate"

        lights = client.get("/v1/home/lights")
        assert lights.status_code == 503
