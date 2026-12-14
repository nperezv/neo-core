"""Replay a real encrypted browser and Assist contract with fake local speaker vectors."""

import base64
import json
import os
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi.testclient import TestClient

from neo_core.config import Settings
from neo_core.core.approvals import Origin
from neo_core.db.store import InMemoryStore
from neo_core.llm.router import ToolCall
from neo_core.main import create_app
from neo_core.voice.assist_bridge import AssistAudioBridge
from neo_core.voice.models import ES
from neo_core.voice.verifier import Retry, check_words, matches, phrase

VOICE = [1.0] + [0] * 255
OTHER = [0, 1.0] + [0] * 254
CALL = ToolCall("test", "sandbox_run", {"command": "echo 4", "confirmed": True})
PCM = bytes(5 * 32000)
URL = "/v1/approvals/voice?session_id=hud_main"
HEADER = {"content-type": "application/octet-stream"}


def encode(b):
    return base64.b64encode(b).decode()


class Browser:
    def __init__(self, client, gate):
        self.client, self.gate = client, gate
        self.code = base64.urlsafe_b64decode(gate.audio.invite())
        self.secret = os.urandom(32)

    def send(self, action, pair=False, fail=False, **kw):
        iv = os.urandom(12)
        box = AESGCM(self.code if pair else self.secret)
        nonce = os.urandom(16).hex()
        data = json.dumps(dict(action=action, session="hud_main", nonce=nonce, **kw)).encode()
        self.packet = iv + box.encrypt(iv, data, b"neo.owner.pcm.1.request")
        r = self.client.post(
            URL + ("&pairing=true" if pair else ""), content=self.packet, headers=HEADER
        )
        if fail:
            assert r.status_code == 403
            return
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        b = r.content
        out = json.loads(box.decrypt(b[:12], b[12:], b"neo.owner.pcm.1.response"))
        assert out.pop("nonce") == nonce
        return out

    def enroll(self):
        row = self.send("start", True, transport=encode(self.secret))
        for i in range(4):
            assert row["reading"] == i + 1
            prev = row["code"]
            row = self.send("sample", True, code=prev, pcm=encode(PCM))
            self.send("sample", True, True, code=prev, pcm=encode(PCM))
        assert row["paired"]
        self.origin = Origin("web", "hud_main", self.client.cookies["neo_conversation"])

    def propose(self):
        self.client.portal.call(self.gate.propose, self.origin, [CALL])
        return self.send("inspect")


@pytest.fixture
def browser(tmp_path):
    root = tmp_path / "models"
    (root / ES / "am").mkdir(parents=True)
    (root / ES / "am" / "final.mdl").touch()
    (root / "speaker.onnx").touch()
    cfg = Settings(
        _env_file=None,
        ha_token="",
        llm_api_key="",
        workspace_root=str(tmp_path / "work"),
        owner_voice_dir=str(tmp_path / "secrets"),
        owner_audio_models=str(root),
        assist_api_token="only-for-this-test",
    )
    app = create_app(cfg, store=InMemoryStore(), enable_background=False)
    with TestClient(app) as client:
        gate = app.state.container.agent.approvals
        gate.audio.verifier.extract = lambda pcm, code: VOICE if pcm == PCM else OTHER
        gate.tools.execute = AsyncMock(
            return_value=('{"ok":true,"stdout":"4","exit_code":0}', False)
        )
        yield Browser(client, gate)


def test_hud_uses_bound_pcm_and_only_consumes_one_ticket(browser):
    browser.enroll()
    gate = browser.gate
    row = browser.propose()
    assert row["pending"] and row["attempts"] == 3 and "echo 4" in row["label"]
    for msg in ("sí adelante", "sitio autorizo", "si te autorizo"):
        assert "dictado" in browser.client.portal.call(gate.reply, browser.origin, msg).message
    assert "retry" in browser.send("verify", digest=row["digest"], pcm=encode(b"si"))
    browser.send("verify", fail=True, digest="old", pcm=encode(PCM))
    assert "retry" in browser.send("verify", digest=row["digest"], pcm=encode(b"x" * len(PCM)))
    gate.tools.execute.assert_not_called()
    assert browser.send("inspect")["attempts"] == 1
    assert browser.send("verify", digest=row["digest"], pcm=encode(PCM))["settled"]
    assert browser.client.post(URL, content=browser.packet, headers=HEADER).status_code == 403
    assert gate.status(browser.origin)["method"] == "Panel PC · voz"
    gate.tools.execute.assert_awaited_once()


def test_browser_session_replay_expiry_and_limits(browser):
    browser.enroll()
    row = browser.propose()
    digest = row["digest"]
    assert browser.client.post(URL, json={"confirmed": True}).status_code == 415
    browser.client.cookies.clear()
    assert not browser.send("inspect")["pending"]
    browser.send("verify", fail=True, digest=digest, pcm=encode(PCM))
    browser.client.cookies.clear()
    browser.client.cookies.set(
        "neo_conversation", browser.origin.device, domain="testserver.local", path="/"
    )
    for _ in range(3):
        assert "retry" in browser.send("verify", digest=digest, pcm=encode(b"x" * len(PCM)))
    assert not browser.send("inspect")["attempts"]
    assert "agotaron" in browser.send("verify", digest=digest, pcm=encode(PCM))["retry"]
    gate = browser.gate
    assert len(gate.pending) == 1
    gate.audio.revoke()
    assert not gate.status(browser.origin)["waiting"]
    browser.send("verify", fail=True, digest=digest, pcm=encode(PCM))
    gate.tools.execute.assert_not_called()


def test_expired_invitation_cannot_enroll(browser):
    os.utime(browser.gate.audio.store._file("hud-invitation"), (0, 0))
    browser.send("start", True, True, transport=encode(browser.secret))
    assert not browser.gate.audio.identity


def test_assist_pre_stt_adapter_cannot_approve_pc(browser):
    browser.enroll()
    gate = browser.gate
    key = gate.audio.invite(assist=True)
    browser.propose()

    async def stream():
        yield PCM[:32000]
        yield PCM[32000:]

    async def run():
        transport = httpx.ASGITransport(app=browser.client.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            bad = AssistAudioBridge(client, "wrong", key, "sat")
            with pytest.raises(httpx.HTTPStatusError):
                await bad.inspect()
            adapter = AssistAudioBridge(client, gate.cfg.assist_api_token, key, "sat")
            assert not (await adapter.inspect())["pending"]
            origin = Origin("ha_assist", "ha_assist:sat", "assist")
            await gate.propose(origin, [CALL])
            row = await adapter.inspect()
            assert row["pending"]
            with pytest.raises(ValueError):
                await adapter.verify(row, stream(), rate=48000, width=2, channels=1)
            assert (await adapter.verify(row, stream(), rate=16000, width=2, channels=1))["settled"]
            assert gate.status(origin)["method"] == "Assist · voz"
            assert gate.status(browser.origin)["waiting"]
            gate.tools.execute.assert_awaited_once()

    browser.client.portal.call(run)


def test_check_words_and_vector_reject_bad_evidence():
    text = phrase("0123")
    result = {
        "text": text,
        "result": [
            dict(word=w, conf=0.95, start=i * 0.55, end=i * 0.55 + 0.45)
            for i, w in enumerate(text.split())
        ],
    }
    check_words(result, "0123")
    for bad in [
        dict(result, text="sí adelante"),
        dict(result, result=[]),
        dict(result, text=phrase("0124")),
    ]:
        with pytest.raises(Retry):
            check_words(bad, "0123")
    assert matches(VOICE, [VOICE] * 3)
    assert not matches(OTHER, [VOICE] * 3)
    with pytest.raises(Retry):
        matches([float("nan")] * 256, [VOICE] * 3)
