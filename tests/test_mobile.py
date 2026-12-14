"""Independent Android wire client with disposable keys and a fake sandbox."""

import asyncio
import base64
import json
import os
import secrets
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi.testclient import TestClient

from neo_core.config import Settings
from neo_core.core.approvals import Origin
from neo_core.db.store import InMemoryStore
from neo_core.llm.router import ToolCall
from neo_core.main import create_app

CALL = ToolCall("test", "sandbox_run", {"command": "echo 4", "confirmed": True})
ORIGIN = Origin("web", "test", "browser")
URL = "/v1/approvals/mobile"


def encode(b):
    return base64.urlsafe_b64encode(b).decode()


def public(key):
    return encode(
        key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )


def sign(key, s):
    return encode(key.sign(s.encode(), ec.ECDSA(hashes.SHA256())))


class Phone:
    def __init__(self, client, gate):
        self.client, self.gate = client, gate
        self.code = base64.urlsafe_b64decode(gate.mobile.invite())
        self.keys = {k: ec.generate_private_key(ec.SECP256R1()) for k in ("biometric", "voice")}
        self.secret = os.urandom(32)

    def packet(self, action, **kw):
        iv = os.urandom(12)
        self.nonce = secrets.token_hex(16)
        self.box = AESGCM(self.code if action == "pair" else self.secret)
        if action == "pair":
            kw.update(transport=encode(self.secret), **{k: public(v) for k, v in self.keys.items()})
            kw["proof"] = sign(
                self.keys["biometric"],
                "\n".join(
                    ("NEO-PAIR-V1", self.nonce, kw["transport"], kw["biometric"], kw["voice"])
                ),
            )
        payload = json.dumps(dict(action=action, nonce=self.nonce, **kw)).encode()
        return encode(iv + self.box.encrypt(iv, payload, b"neo.mobile.v1.request"))

    def send(self, token, fail=False):
        r = self.client.post(URL, json={"envelope": token})
        if fail:
            assert r.status_code == 403
            return
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        assert "command" not in r.text
        b = base64.urlsafe_b64decode(r.json()["envelope"])
        data = json.loads(self.box.decrypt(b[:12], b[12:], b"neo.mobile.v1.response"))
        assert data.pop("nonce") == self.nonce
        return data

    def approve(self, p, method="biometric", key=None):
        data = "\n".join(("NEO-MOBILE-V1", method, p["ticket"], p["challenge"], p["digest"]))
        return self.packet(
            "approve",
            ticket=p["ticket"],
            challenge=p["challenge"],
            method=method,
            proof=sign(self.keys[key or method], data),
        )

    def pair(self):
        p = self.packet("pair")
        assert self.send(p) == {"paired": True}
        self.send(p, True)

    def propose(self):
        question = self.client.portal.call(self.gate.propose, ORIGIN, [CALL]).message
        assert question.startswith("Señor, ¿me autoriza") and "Telegram" not in question
        self.gate.notify.assert_not_called()
        (p,) = self.send(self.packet("poll"))["pending"]
        return p


@pytest.fixture
def phone(tmp_path):
    cfg = Settings(
        _env_file=None,
        ha_token="",
        llm_api_key="",
        workspace_root=str(tmp_path / "work"),
        owner_voice_dir=str(tmp_path / "secrets"),
        telegram_bot_token="unused",
        telegram_allowed_user_ids="71",
    )
    app = create_app(cfg, store=InMemoryStore(), enable_background=False)
    with TestClient(app) as client:
        gate = app.state.container.agent.approvals
        gate.notify = AsyncMock()
        gate.tools.execute = AsyncMock(
            return_value=(json.dumps({"ok": True, "stdout": "4\n", "exit_code": 0}), False)
        )
        yield Phone(client, gate)


@pytest.mark.parametrize("method", ["biometric", "voice"])
def test_android_first_valid_signature_only(phone, method):
    phone.pair()
    assert phone.client.get("/v1/status").json()["integrations"]["owner_mobile_paired"]
    p = phone.propose()
    phone.send(phone.approve(p, "voice", "biometric"), True)
    phone.send(phone.approve({**p, "digest": "0" * 64}), True)
    phone.send(phone.approve({**p, "challenge": "0000"}), True)
    phone.send(
        phone.packet("approve", ticket=p["ticket"], challenge=p["challenge"], confirmed=True), True
    )
    assert not phone.client.portal.call(phone.gate.telegram, 71, p["ticket"], True).executed
    phone.gate.tools.execute.assert_not_called()
    good = phone.approve(p, method)
    assert "4" in phone.send(good)["message"]
    assert phone.gate.status(ORIGIN)["method"] == (
        "Android · biometría" if method == "biometric" else "Android · voz"
    )
    phone.send(good, True)
    phone.send(phone.approve(p, "voice" if method == "biometric" else "biometric"), True)
    assert not phone.send(phone.packet("poll"))["pending"]
    phone.gate.tools.execute.assert_awaited_once()


def test_decline_expiry_revoke_and_fresh_binding(phone):
    phone.pair()
    with pytest.raises(ValueError):
        phone.gate.mobile.invite()
    p = phone.propose()
    phone.send(phone.packet("decline", ticket=p["ticket"], challenge=p["challenge"]))
    phone.send(phone.approve(p), True)
    p = phone.propose()
    now = phone.gate.pending[p["ticket"]].expires + 1
    phone.gate.clock = lambda: now
    phone.send(phone.approve(p), True)
    p = phone.propose()
    phone.gate.mobile.revoke()
    phone.send(phone.approve(p), True)
    replacement = Phone(phone.client, phone.gate)
    replacement.pair()
    assert not replacement.send(replacement.packet("poll"))["pending"]
    replacement.send(replacement.approve(p), True)
    phone.gate.tools.execute.assert_not_called()


def test_expired_invitation_and_wrong_transport(phone):
    packet = phone.packet("pair")
    phone.send("a" * 80, True)
    os.utime(phone.gate.mobile.storage._file("mobile-invitation"), (0, 0))
    phone.send(packet, True)
    assert not phone.gate.mobile.identity


@pytest.mark.parametrize("winner", ["pc", "phone"])
def test_pc_and_phone_race_same_action(phone, winner):
    gate = phone.gate
    phone.pair()
    key = Fernet.generate_key()
    packet = json.dumps(
        dict(type="request", nonce="1" * 32, action="pair", device=key.decode())
    ).encode()
    invitation = gate.device.invite()
    phone.client.portal.call(
        gate.device.exchange, Fernet(invitation.encode()).encrypt(packet).decode(), gate
    )
    p = phone.propose()

    async def execute(*args, **kwargs):
        await asyncio.sleep(0.01)
        return '{"ok":true,"stdout":"4","exit_code":0}', False

    gate.tools.execute.side_effect = execute

    async def race():
        desktop = gate.on_device(p["ticket"], p["challenge"], True)
        mobile = gate.mobile.exchange(phone.approve(p), gate)
        tasks = [desktop, mobile] if winner == "pc" else [mobile, desktop]
        return await asyncio.gather(*tasks, return_exceptions=True)

    results = phone.client.portal.call(race)
    assert not isinstance(results[0], Exception)
    gate.tools.execute.assert_awaited_once()
    assert not gate.voice_requests()
    assert "4" in gate.status(ORIGIN)["message"]


def test_watch_wakes_on_proposal_acknowledgement_and_close(phone):
    phone.pair()
    gate = phone.gate

    async def check():
        async def watch(seen):
            return await gate.mobile.exchange(phone.packet("poll", seen=seen, watch=True), gate)

        task = asyncio.create_task(watch(""))
        await asyncio.sleep(0.01)
        assert not task.done()
        await gate.propose(ORIGIN, [CALL])
        await asyncio.wait_for(task, 1)
        assert not gate.status(ORIGIN)["mobile_received"]
        row = gate.voice_requests()[0]
        task = asyncio.create_task(watch(row["ticket"]))
        await asyncio.sleep(0.01)
        assert not task.done() and gate.status(ORIGIN)["mobile_received"]
        await gate.on_device(row["ticket"], row["challenge"], False)
        await asyncio.wait_for(task, 1)
        assert not gate.status(ORIGIN)["waiting"]
        assert not gate.mobile._watchers

    phone.client.portal.call(check)
