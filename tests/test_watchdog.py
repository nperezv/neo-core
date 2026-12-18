"""Tests for Mark II InfraWatchdog (Docker socket, Proxmox VE, HA entities, Quiet Hours)."""

import json
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from neo_core.config import Settings
from neo_core.core.protocols import ProtocolManager
from neo_core.db.store import InMemoryStore
from neo_core.main import create_app
from neo_core.tools.home_assistant import HomeAssistantClient
from neo_core.tools.watchdog import (
    InfraWatchdog,
    check_docker_containers,
    check_home_assistant_health,
    check_proxmox_cluster,
    collect_host_metrics,
)


@pytest.mark.asyncio
async def test_docker_containers_detects_unhealthy_and_exited_crashes() -> None:
    payload = [
        {"Names": ["/neo-core"], "State": "running", "Status": "Up 2 hours"},
        {"Names": ["/neo-searxng"], "State": "restarting", "Status": "Restarting (1)"},
        {"Names": ["/backup-job"], "State": "exited", "Status": "Exited (0) 5 minutes ago"},
        {"Names": ["/broken-worker"], "State": "running", "Status": "Up 3 minutes (unhealthy)"},
    ]

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(
        base_url="http://docker", transport=httpx.MockTransport(handler)
    ) as client:
        info, issues = await check_docker_containers(Settings(), client=client)

    assert info["available"] is True
    assert info["count"] == 4
    keys = {i.key for i in issues}
    assert keys == {"docker:neo-searxng", "docker:broken-worker"}


@pytest.mark.asyncio
async def test_proxmox_cluster_audits_nodes_guests_and_storage() -> None:
    pve_data = {
        "data": [
            {
                "type": "node",
                "node": "pmadinf",
                "status": "online",
                "cpu": 0.14,
                "mem": 40,
                "maxmem": 100,
            },
            {
                "type": "node",
                "node": "pve-bak",
                "status": "offline",
                "cpu": 0.0,
                "mem": 0,
                "maxmem": 100,
            },
            {"type": "lxc", "vmid": 106, "status": "running"},
            {"type": "qemu", "vmid": 200, "status": "stopped"},
            {
                "type": "storage",
                "node": "pmadinf",
                "storage": "local-lvm",
                "status": "available",
                "disk": 91,
                "maxdisk": 100,
            },
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "PVEAPIToken=root@pam!neo-ro=secret-token"
        assert request.url.path == "/api2/json/cluster/resources"
        return httpx.Response(200, json=pve_data)

    cfg = Settings(
        pve_url="https://10.100.30.10:8006",
        pve_token_id="root@pam!neo-ro",
        pve_token_secret="secret-token",
    )
    async with httpx.AsyncClient(
        base_url=cfg.pve_url, transport=httpx.MockTransport(handler)
    ) as client:
        info, issues = await check_proxmox_cluster(cfg, client=client)

    assert info["ok"] is True
    assert info["guests"] == {"running": 1, "stopped": 1, "total": 2}
    keys = {i.key for i in issues}
    assert "pve:node:pve-bak" in keys
    assert "pve:storage:pmadinf:local-lvm" in keys


def test_disk_warning_threshold_is_independent_of_runner(monkeypatch):
    cfg = Settings(_env_file=None, watchdog_disk_warn_pct=85)
    for pct in (84, 85, 96):
        usage = SimpleNamespace(used=pct, total=100, free=100 - pct)
        monkeypatch.setattr("neo_core.tools.watchdog.shutil.disk_usage", lambda _, u=usage: u)
        _, issues = collect_host_metrics(cfg)
        assert any(i.key == "host:disk_root" for i in issues) == (pct >= 85)


@pytest.mark.asyncio
async def test_watchdog_deduplicates_alerts_respects_quiet_hours_and_records_recovery(
    monkeypatch,
) -> None:
    # This scenario counts the speaker's transitions independently of the test host.
    monkeypatch.setattr("neo_core.tools.watchdog.collect_host_metrics", lambda _: ({}, []))
    tz = ZoneInfo("Europe/Madrid")
    states = [
        {"entity_id": "light.kitchen_light_1", "state": "on", "attributes": {"brightness": 180}},
        {"entity_id": "light.kitchen_light_2", "state": "on", "attributes": {"brightness": 180}},
        {"entity_id": "light.dicroico_1", "state": "on", "attributes": {"brightness": 180}},
        {"entity_id": "light.dicroico_2", "state": "on", "attributes": {"brightness": 180}},
        {"entity_id": "light.dicroico_3", "state": "on", "attributes": {"brightness": 180}},
        {"entity_id": "light.entrance", "state": "on", "attributes": {"brightness": 180}},
        {"entity_id": "media_player.mi_smart_speaker_lite1372", "state": "unavailable"},
    ]
    speaker_state = "unavailable"

    def ha_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/states":
            return httpx.Response(200, json=states)
        if request.url.path == "/api/states/media_player.mi_smart_speaker_lite1372":
            return httpx.Response(
                200,
                json={
                    "entity_id": "media_player.mi_smart_speaker_lite1372",
                    "state": speaker_state,
                },
            )
        return httpx.Response(404)

    cfg = Settings(
        ha_url="http://ha.local",
        ha_token="test-token",
        ha_media_player="media_player.mi_smart_speaker_lite1372",
    )
    store = InMemoryStore()
    await store.initialize()
    ha_client = httpx.AsyncClient(
        base_url="http://ha.local",
        transport=httpx.MockTransport(ha_handler),
    )
    ha = HomeAssistantClient(cfg, client=ha_client, verify_delay_s=0.0)

    immediate_alerts: list[str] = []

    async def on_alert(issue, _when):
        immediate_alerts.append(issue.key)

    wd = InfraWatchdog(cfg, store, ProtocolManager(), ha, on_immediate_alert=on_alert)

    # 1. During Quiet Hours (03:00), warning is queued for Morning Briefing, NOT pushed immediately
    night_dt = datetime(2026, 12, 9, 3, 0, tzinfo=tz)
    async with ha:
        ha_info, ha_issues = await check_home_assistant_health(cfg, ha)
        assert ha_info["ok"] is True
        assert any(i.key == "ha:entity:media_player.mi_smart_speaker_lite1372" for i in ha_issues)

        r1 = await wd.run_once(now=night_dt)
        assert len(r1["new_alerts"]) == 1
        assert immediate_alerts == []
        queued = await store.get_queued_events()
        assert len(queued) == 1

        # 2. Second sweep while still broken does NOT duplicate queued event
        r2 = await wd.run_once(now=night_dt)
        assert r2["new_alerts"] == []
        assert len(await store.get_queued_events()) == 1

        # 3. Speaker comes back online -> cleared & silent recovery logged
        speaker_state = "idle"
        r3 = await wd.run_once(now=datetime(2026, 12, 9, 10, 0, tzinfo=tz))
        assert "ha:entity:media_player.mi_smart_speaker_lite1372" in r3["recovered"]

        # 4. Physical wall-switched smart lights turning unavailable log silently (INFO),
        #    NEVER triggering immediate speaker/Telegram notifications even during daytime.
        states[2]["state"] = "unavailable"
        immediate_alerts.clear()
        r4 = await wd.run_once(now=datetime(2026, 12, 9, 12, 0, tzinfo=tz))
        assert any("light.dicroico_1" in msg for msg in r4["new_alerts"])
        assert immediate_alerts == []


@pytest.mark.asyncio
async def test_infra_endpoints_and_check_system_health_tool() -> None:
    cfg = Settings(llm_api_key="sk-ant-test", ha_token="")
    app = create_app(cfg, enable_background=False)
    with TestClient(app) as client:
        h = client.get("/v1/infra/health")
        assert h.status_code == 200
        body = h.json()
        assert "host" in body
        assert "disk_used_pct" in body["host"]

        run = client.post("/v1/infra/watchdog/run")
        assert run.status_code == 200
        assert "new_alerts" in run.json()

        tool_names = {d.name for d in app.state.container.tools.definitions()}
        assert "check_system_health" in tool_names

    raw, is_err = await app.state.container.tools.execute(
        "check_system_health", {}, session_id="t", model_used="t"
    )
    assert is_err is False
    assert "host" in json.loads(raw)
