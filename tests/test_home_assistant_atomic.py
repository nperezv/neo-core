"""Tests for atomic Home Assistant light execution and verification."""

import json

import httpx
import pytest

from neo_core.config import Settings
from neo_core.tools.home_assistant import HomeAssistantClient


def _make_mock_ha(state_by_entity: dict[str, dict]) -> tuple[HomeAssistantClient, list[dict]]:
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            calls.append({"path": request.url.path, "body": body})
            return httpx.Response(200, json=[])

        if request.method == "GET" and request.url.path == "/api/states":
            return httpx.Response(200, json=list(state_by_entity.values()))

        if request.method == "GET" and request.url.path.startswith("/api/states/"):
            eid = request.url.path.removeprefix("/api/states/")
            if eid not in state_by_entity:
                return httpx.Response(404, json={"message": "Not found"})
            return httpx.Response(200, json=state_by_entity[eid])

        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(base_url="http://ha.local", transport=transport)
    cfg = Settings(ha_url="http://ha.local", ha_token="test-token")
    return HomeAssistantClient(cfg, client=client, verify_delay_s=0.0), calls


@pytest.mark.asyncio
async def test_set_lights_atomic_success_and_kelvin_mapping() -> None:
    states = {
        "light.kitchen_light_1": {
            "entity_id": "light.kitchen_light_1",
            "state": "on",
            "attributes": {"brightness": 204, "color_temp_kelvin": 2700},
        },
        "light.kitchen_light_2": {
            "entity_id": "light.kitchen_light_2",
            "state": "on",
            "attributes": {"brightness": 204, "color_temp_kelvin": 2700},
        },
    }
    ha, calls = _make_mock_ha(states)
    async with ha:
        report = await ha.set_lights(
            "kitchen", turn_on=True, brightness_pct=80, color="warm"
        )

    assert report.ok is True
    assert len(report.verified) == 2
    assert report.verified[0].brightness_pct == 80
    assert calls[0]["path"] == "/api/services/light/turn_on"
    assert calls[0]["body"]["color_temp_kelvin"] == 2700


@pytest.mark.asyncio
async def test_set_lights_supports_spanish_aliases() -> None:
    states = {
        "light.kitchen_light_1": {"entity_id": "light.kitchen_light_1", "state": "on"},
        "light.kitchen_light_2": {"entity_id": "light.kitchen_light_2", "state": "on"},
    }
    ha, calls = _make_mock_ha(states)
    async with ha:
        report = await ha.set_lights("cocina", turn_on=True, brightness_pct=50, color="calida")

    assert report.ok is True
    assert calls[0]["body"]["color_temp_kelvin"] == 2700


@pytest.mark.asyncio
async def test_set_lights_detects_unavailable_and_mismatch() -> None:
    states = {
        "light.dicroico_1": {"entity_id": "light.dicroico_1", "state": "off", "attributes": {}},
        "light.dicroico_2": {
            "entity_id": "light.dicroico_2",
            "state": "unavailable",
            "attributes": {},
        },
        "light.dicroico_3": {"entity_id": "light.dicroico_3", "state": "on", "attributes": {}},
    }
    ha, _ = _make_mock_ha(states)
    async with ha:
        report = await ha.set_lights("living_room", turn_on=False)

    assert report.ok is False
    assert [e.entity_id for e in report.verified] == ["light.dicroico_1"]
    assert [e.entity_id for e in report.unavailable] == ["light.dicroico_2"]
    assert [e.entity_id for e in report.mismatches] == ["light.dicroico_3"]


@pytest.mark.asyncio
async def test_brightness_zero_turns_off() -> None:
    states = {
        "light.entrance": {"entity_id": "light.entrance", "state": "off", "attributes": {}}
    }
    ha, calls = _make_mock_ha(states)
    async with ha:
        report = await ha.set_lights("entrance", turn_on=True, brightness_pct=0)

    assert report.ok is True
    assert calls[0]["path"] == "/api/services/light/turn_off"


@pytest.mark.asyncio
async def test_snapshot_returns_all_configured_lights() -> None:
    states = {
        "light.entrance": {
            "entity_id": "light.entrance",
            "state": "on",
            "attributes": {"brightness": 255},
        }
    }
    ha, _ = _make_mock_ha(states)
    async with ha:
        snapshot = await ha.get_lights_snapshot()

    assert len(snapshot) == 6
    entrance = next(x for x in snapshot if x.entity_id == "light.entrance")
    assert entrance.state == "on"
    assert entrance.brightness_pct == 100


@pytest.mark.asyncio
async def test_set_lights_retries_verification_when_bulb_mid_transition() -> None:
    reads = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal reads
        if request.method == "POST":
            return httpx.Response(200, json=[])
        reads += 1
        brightness = 204 if reads == 1 else 51  # 80% on first poll, 20% on retry
        return httpx.Response(
            200,
            json={
                "entity_id": "light.entrance",
                "state": "on",
                "attributes": {"brightness": brightness},
            },
        )

    client = httpx.AsyncClient(base_url="http://ha.local", transport=httpx.MockTransport(handler))
    cfg = Settings(ha_url="http://ha.local", ha_token="test-token")
    ha = HomeAssistantClient(cfg, client=client, verify_delay_s=0.0, verify_attempts=2)
    async with ha:
        report = await ha.set_lights("entrance", turn_on=True, brightness_pct=20)

    assert report.ok is True
    assert reads == 2
    assert report.verified[0].brightness_pct == 20
