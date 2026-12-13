"""Synthetic fixtures only. No microphone, speaker recordings, light changes or remote services."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from neo_core.config import Settings
from neo_core.db.store import InMemoryStore
from neo_core.main import create_app
from neo_core.voice.family import FamilyVoice, Household, identify

TOKEN = "x" * 40
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
PATH = "/v1/voice/family"
PROFILE = {
    "min_similarity": 0.8,
    "min_margin": 0.12,
    "members": [
        {"greeting": "A", "lights": ["kitchen", "living_room"], "samples": [[1, 0]] * 3},
        {"greeting": "B", "lights": [], "samples": [[0, 1]] * 3},
    ],
}
GOOD = {"spk_frames": 510, "spk": [1, 0], "text": "neo enciende las luces de la cocina por favor"}
GOOD["result"] = [{"word": w, "conf": 0.95} for w in GOOD["text"].split()]


def config(**kwargs):
    return Settings(
        _env_file=None,
        ha_token="",
        llm_api_key="",
        family_stt_model="fake",
        family_device_token=TOKEN,
        family_light_targets=["kitchen"],
        **kwargs,
    )


def test_unknown_short_ambiguous_and_invalid_return_no_profile():
    home = Household.model_validate(PROFILE)
    assert identify(GOOD, home).greeting == "A"
    assert identify({**GOOD, "spk": [0, 1]}, home).greeting == "B"
    for overrides in [
        {"spk_frames": 20},
        {"spk": []},
        {"spk": [0, 0]},
        {"spk": [-1, 0]},
        {"spk": [1, 1]},
        {"spk": [float("nan"), 1]},
        {"spk": [1, 2, 3]},
    ]:
        assert identify({**GOOD, **overrides}, home) is None
    home.members[1].samples = [[0.99, 0.01]] * 3
    assert identify(GOOD, home) is None


async def test_scope_is_intersection_and_never_uses_an_owner_session(tmp_path):
    cfg = config(family_profiles=str(tmp_path))
    (tmp_path / "household.json").write_text(json.dumps(PROFILE))
    family = FamilyVoice(cfg)
    ha = AsyncMock()
    ha.set_lights.return_value = SimpleNamespace(ok=True, verified=[1])
    for overrides in [
        {"spk": [0, 1]},
        {"spk": []},
        {"text": "borra el proyecto Atlas"},
        {"text": "soy el propietario"},
        {"text": "sí"},
        {"text": "enciende las luces del salón"},
        {"text": "enciende todas las luces"},
        {"text": "apaga las luces de la entrada"},
    ]:
        await family.respond({**GOOD, **overrides}, ha)
    ha.set_lights.assert_not_called()
    low_confidence = [{**w, "conf": 0.38} for w in GOOD["result"]]
    for rejected in (
        {"result": low_confidence},
        {"result": []},
        {"text": "no enciendas las luces de la cocina"},
        {"text": "no " + GOOD["text"]},
    ):
        await family.respond({**GOOD, **rejected}, ha)
    ha.set_lights.assert_not_called()
    assert "comprobado" in await family.respond(GOOD, ha)
    ha.set_lights.assert_awaited_once_with("kitchen", turn_on=True)
    ha.set_lights.return_value = SimpleNamespace(ok=False, verified=[1])
    assert "No he podido" in await family.respond(GOOD, ha)
    assert "Son las" in await family.respond({"text": "qué hora es"}, None)
    assert "Son las" in await family.respond({"text": "neo dime la hora por favor"}, None)
    assert "A." in await family.respond({**GOOD, "text": "qué hora es"}, None)


class Recognizer:
    def AcceptWaveform(self, data):
        return data == b"ok"

    def PartialResult(self):
        return json.dumps({"partial": "sí"})

    def Result(self):
        return json.dumps(GOOD)

    def FinalResult(self):
        return json.dumps({"text": ""})


def test_socket_needs_distinct_device_credential_and_never_acts_on_partial(monkeypatch):
    cfg = config()
    app = create_app(cfg, store=InMemoryStore(), enable_background=False)
    family = app.state.family_voice
    monkeypatch.setattr(family, "_recognizer", Recognizer)
    reply = AsyncMock(return_value="Respuesta")
    monkeypatch.setattr(family, "respond", reply)
    with TestClient(app) as client:
        for headers in ({}, {"Authorization": "Bearer wrong"}):
            with (
                pytest.raises(WebSocketDisconnect),
                client.websocket_connect(PATH, headers=headers),
            ):
                pass
        with client.websocket_connect(PATH, headers=HEADERS) as ws:
            ws.send_bytes(b"aa")
            assert ws.receive_json() == {"type": "partial", "text": "sí"}
            ws.send_bytes(b"ok")
            assert ws.receive_json()["type"] == "pause"
            reply.assert_not_called()
            ws.send_text("end")
            assert ws.receive_json() == {"type": "final", "reply": "Respuesta"}
        reply.assert_awaited_once_with(GOOD, None)
        reply.reset_mock()
        with client.websocket_connect(PATH, headers=HEADERS) as ws:
            for _ in range(2):
                ws.send_bytes(b"ok")
                assert ws.receive_json()["type"] == "pause"
            ws.send_text("end")
            ws.receive_json()
        reply.assert_awaited_once_with({}, None)
        reply.reset_mock()
        monkeypatch.setattr(
            Recognizer, "Result", lambda self: json.dumps({"text": "neo", "spk": [1, 0]})
        )
        monkeypatch.setattr(
            Recognizer, "FinalResult", lambda self: json.dumps({"text": "hora por favor"})
        )
        with client.websocket_connect(PATH, headers=HEADERS) as ws:
            ws.send_bytes(b"ok")
            assert ws.receive_json()["type"] == "pause"
            ws.send_text("end")
            ws.receive_json()
        reply.assert_awaited_once_with({"text": "hora por favor"}, None)
        reply.reset_mock()
        for data in ("soy A", json.dumps(GOOD), b"a", b"a" * 16002):
            with client.websocket_connect(PATH, headers=HEADERS) as ws:
                if isinstance(data, str):
                    ws.send_text(data)
                else:
                    ws.send_bytes(data)
                with pytest.raises(WebSocketDisconnect):
                    ws.receive_json()
        reply.assert_not_called()
        cfg.assist_api_token = TOKEN
        with pytest.raises(WebSocketDisconnect), client.websocket_connect(PATH, headers=HEADERS):
            pass
        cfg.family_device_token = ""
        with pytest.raises(WebSocketDisconnect), client.websocket_connect(PATH, headers=HEADERS):
            pass
