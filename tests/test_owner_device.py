"""Replay the panel, trusted PC and server with synthetic vectors and an isolated tool."""

import asyncio
import importlib.util
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from neo_core.config import Settings
from neo_core.core.approvals import Approvals, Origin
from neo_core.core.protocols import ProtocolManager
from neo_core.db.store import InMemoryStore
from neo_core.llm.router import LLMResponse, TokenUsage, ToolCall
from neo_core.main import create_app
from neo_core.tools.registry import ToolRegistry
from neo_core.voice.pair import OwnerDevice

spec = importlib.util.spec_from_file_location(
    "station", Path(__file__).resolve().parents[1] / "desktop" / "voice_owner.py"
)
pc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pc)
ORIGIN = Origin("web", "mercurio", "device")
CALL = ToolCall("test", "sandbox_run", {"command": 'python -c "print(2+2)"', "confirmed": True})
VOICE = [1, 0] + [0] * 126
OTHER = [0, 1] + [0] * 126


def settings(tmp_path, **options):
    return Settings(
        _env_file=None,
        ha_token="",
        llm_api_key="",
        workspace_root=str(tmp_path / "work"),
        owner_voice_dir=str(tmp_path / "secrets"),
        **options,
    )


def answer():
    return LLMResponse(
        text="", tool_calls=[CALL], model="mock", provider="mock", usage=TokenUsage()
    )


def heard(challenge):
    text = pc.phrase(challenge)
    return {
        "text": text,
        "spk": VOICE,
        "spk_frames": 530,
        "result": [{"word": w, "conf": 0.97} for w in text.split()],
    }


def test_phrase_must_match_and_speaker_must_be_consistent():
    pc.verify(pc.features(heard("abcd"), "abcd"), [VOICE] * 3)
    for result in [
        heard("abce"),
        {**heard("abcd"), "spk_frames": 80},
        {**heard("abcd"), "result": []},
        {**heard("abcd"), "text": "no confirmo"},
        {**heard("abcd"), "spk": [float("nan")] * 128},
    ]:
        with pytest.raises(ValueError):
            pc.features(result, "abcd")
    with pytest.raises(ValueError):
        pc.verify(OTHER, [VOICE] * 3)
    with pytest.raises(ValueError):
        pc.phrase("0000")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows desktop encryption")
def test_windows_dpapi_roundtrip():
    sample = os.urandom(64)
    blob = pc.protect(sample)
    assert sample not in blob
    assert pc.protect(blob, decrypt=True) == sample


def test_pc_browser_voice_and_server_without_telegram(tmp_path, monkeypatch):
    cfg = settings(tmp_path)
    store = InMemoryStore()
    app = create_app(cfg, store=store, enable_background=False)
    (tmp_path / "server.txt").write_text("http://testserver")
    device = pc.Station(tmp_path)
    # No disk profile is created. The real station still builds/validates both encrypted envelopes.
    monkeypatch.setattr(device, "save", lambda: None)
    device.cfg = {"samples": [VOICE] * 3, "verified": True}
    envelopes = []
    with TestClient(app) as client:
        c = app.state.container
        gate = c.agent.approvals
        gate.notify = AsyncMock()
        c.router.complete = AsyncMock(return_value=answer())
        tool = AsyncMock(return_value={"ok": True, "exit_code": 0, "stdout": "4\n"})
        monkeypatch.setattr(c.tools._workshop, "run_sandbox", tool)

        class Link:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def post(self, url, json, **kw):
                envelopes.append(json)
                return client.post(url, json=json)

        monkeypatch.setitem(sys.modules, "requests", SimpleNamespace(Session=Link))

        def send(text):
            return client.post("/v1/chat", json={"message": text, "session_id": "mercurio"}).json()[
                "reply"
            ]

        def status():
            return client.get("/v1/approvals/status?session_id=mercurio").json()

        invitation = OwnerDevice(cfg).invite()
        device.link(invitation)
        assert client.get("/v1/status").json()["integrations"]["owner_voice_paired"]
        assert client.post("/v1/approvals/device", json=envelopes[1]).status_code == 403
        assert "Señor, ¿me autoriza" in send("Calcula dos y dos en el sandbox")
        for text in (
            "sí",
            "ya",
            "aprobado",
            "soy Nelson",
            "aprobada en telegram pero no veo nada",
            "si te autorizo",
            "sitio autorizo",
            "sí adelante",
        ):
            assert "he recibido texto" in send(text)
        assert c.router.complete.await_count == 1 and len(gate.pending) == 1
        assert status()["waiting"] and not status()["receipt"]
        (pending,) = device.exchange("poll")["pending"]
        pending["until"] = time.monotonic() + 80
        assert "sandbox_run" in pending["label"]
        with pytest.raises(ValueError):
            device.authorize(pending, OTHER)
        invalid = device.exchange("approve", ticket=pending["ticket"], challenge="bad")
        assert "no está disponible" in invalid["message"]
        tool.assert_not_called()
        result = device.authorize(
            pending, pc.features(heard(pending["challenge"]), pending["challenge"])
        )
        assert "resultado es 4" in result["message"] and "código 0" in result["message"]
        assert not status()["waiting"] and status()["message"] == result["message"]
        assert send("ya") == result["message"]
        assert c.router.complete.await_count == 1
        assert not device.exchange("poll")["pending"]
        client.post("/v1/approvals/device", json=envelopes[-2])
        tool.assert_awaited_once()
        gate.notify.assert_not_called()
        assert all(set(body) == {"envelope"} for body in envelopes)
        assert "resultado es 4" in str(await_messages(store))
        client.cookies.clear()
        assert not status()["receipt"]
        with pytest.raises(ValueError):
            OwnerDevice(cfg).invite()
        gate.device.revoke()
        assert client.post("/v1/approvals/device", json=envelopes[-1]).status_code == 403


def await_messages(store):
    return asyncio.run(store.get_recent_messages("mercurio", limit=10))


def test_expired_invitation_and_invalid_key_do_not_activate_device(tmp_path):
    cfg = settings(tmp_path)
    app = create_app(cfg, store=InMemoryStore(), enable_background=False)
    with TestClient(app) as client:
        gate = app.state.container.agent.approvals
        invitation = gate.device.invite()
        token = (
            Fernet(invitation.encode())
            .encrypt(
                json.dumps(
                    {
                        "type": "request",
                        "nonce": "a" * 32,
                        "action": "pair",
                        "device": Fernet.generate_key().decode(),
                    }
                ).encode()
            )
            .decode()
        )
        path = gate.device.root / "pairing"
        os.utime(path, (0, 0))
        assert client.post("/v1/approvals/device", json={"envelope": token}).status_code == 403
        gate.device.invite()
        assert client.post("/v1/approvals/device", json={"envelope": token}).status_code == 403
        assert not gate.device.identity


async def test_link_change_cancels_pending_and_disables_old_callbacks(tmp_path):
    cfg = settings(tmp_path, telegram_bot_token="unused", telegram_allowed_user_ids="71")
    gate = Approvals(cfg, ToolRegistry(cfg, InMemoryStore(), ProtocolManager()))
    gate.notify = AsyncMock()
    gate.tools.execute = AsyncMock()
    await gate.propose(ORIGIN, [CALL])
    (key,) = gate.pending
    invitation = gate.device.invite()
    pair = Fernet(invitation.encode()).encrypt(
        json.dumps(
            {
                "type": "request",
                "nonce": "a" * 32,
                "action": "pair",
                "device": Fernet.generate_key().decode(),
            }
        ).encode()
    )
    await gate.device.exchange(pair.decode(), gate)
    assert not (await gate.telegram(71, key, True)).executed
    assert not gate.pending
    await gate.propose(ORIGIN, [CALL])
    (p,) = gate.voice_requests()
    await gate.on_device(p["ticket"], p["challenge"], False)
    assert "rechazada" in gate.status(ORIGIN)["message"]
    await gate.propose(ORIGIN, [CALL])
    (p,) = gate.voice_requests()
    gate.device.revoke()
    assert not (await gate.on_device(p["ticket"], p["challenge"], True)).executed
    gate.tools.execute.assert_not_called()
    gate.notify.assert_awaited_once()


async def test_telegram_receipt_reaches_origin_and_deduplicates(tmp_path):
    cfg = settings(tmp_path, telegram_bot_token="unused", telegram_allowed_user_ids="71")
    store = InMemoryStore()
    gate = Approvals(cfg, ToolRegistry(cfg, store, ProtocolManager()))
    gate.notify = AsyncMock()
    gate.tools.execute = AsyncMock(return_value=('{"ok":true,"exit_code":0,"stdout":"4"}', False))
    await gate.propose(ORIGIN, [CALL])
    await gate.propose(ORIGIN, [CALL])
    gate.notify.assert_awaited_once()
    (key,) = gate.pending
    assert "Telegram" in (await gate.reply(ORIGIN, "ya")).message
    await gate.telegram(71, key, True)
    receipt = gate.status(ORIGIN)
    assert "resultado es 4" in receipt["message"]
    assert (await gate.reply(ORIGIN, "aprobada en telegram pero no veo nada")).message == receipt[
        "message"
    ]
    gate.tools.execute.assert_awaited_once()
    assert not gate.status(Origin("web", "mercurio", "other"))["receipt"]
    gate.clock = lambda: float("inf")
    assert not gate.status(ORIGIN)["receipt"]


async def test_never_echo_arbitrary_sandbox_output(tmp_path):
    cfg = settings(tmp_path, telegram_bot_token="unused", telegram_allowed_user_ids="71")
    gate = Approvals(cfg, ToolRegistry(cfg, InMemoryStore(), ProtocolManager()))
    gate.notify = AsyncMock()
    gate.tools.execute = AsyncMock(
        return_value=('{"ok":true,"exit_code":0,"stdout":"private text"}', False)
    )
    await gate.propose(ORIGIN, [CALL])
    (key,) = gate.pending
    result = await gate.telegram(71, key, True)
    assert "private" not in result.message and "código 0" in result.message
