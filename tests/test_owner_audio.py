"""Replay a real encrypted browser and Assist contract with fake local speaker vectors."""

import base64
import json
import math
import os
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi.testclient import TestClient

from neo_core.config import Settings
from neo_core.core.approvals import Origin
from neo_core.db.store import InMemoryStore
from neo_core.llm.router import ToolCall
from neo_core.main import create_app
from neo_core.voice.assist_bridge import AssistAudioBridge
from neo_core.voice.models import ES
from neo_core.voice.verifier import (
    HUD_MATCHER,
    Retry,
    check_words,
    consistent_trio,
    isolated_reference,
    matches,
    matches_centroid,
    phrase,
)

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


def start_fourth_reading(browser, inconsistent=()):
    row = browser.send("start", True, transport=encode(browser.secret))
    for i in range(1, 4):
        pcm = b"x" * len(PCM) if i in inconsistent else PCM
        row = browser.send("sample", True, code=row["code"], pcm=encode(pcm))
    assert row["reading"] == 4 and not row["repair"]
    return row["code"]


@pytest.mark.parametrize("index", [1, 2, 3])
def test_repair_only_isolated_reference_then_require_new_check(browser, index):
    audio = browser.gate.audio
    code = start_fourth_reading(browser, [index])
    repair = browser.send("sample", True, code=code, pcm=encode(PCM))
    assert repair["repair"] and repair["reading"] == index
    assert repair["code"] != code and not audio.identity
    assert audio.stage["samples"][index - 1] == OTHER
    browser.send("sample", True, True, code=code, pcm=encode(PCM))
    assert "retry" in browser.send("sample", True, code=repair["code"], pcm=encode(b""))
    assert audio.stage["samples"][index - 1] == OTHER
    check = browser.send("sample", True, code=repair["code"], pcm=encode(PCM))
    assert check["reading"] == 4 and not check["repair"]
    assert check["code"] not in (code, repair["code"]) and not audio.identity
    browser.send("sample", True, True, code=repair["code"], pcm=encode(PCM))
    assert "retry" in browser.send("sample", True, code=check["code"], pcm=encode(b"x" * len(PCM)))
    assert not audio.identity
    assert browser.send("sample", True, code=check["code"], pcm=encode(PCM))["paired"]
    assert audio._profile()["samples"] == [VOICE] * 3
    browser.gate.tools.execute.assert_not_called()


@pytest.mark.parametrize("inconsistent", [[], [1, 2]])
def test_unclear_mismatch_keeps_all_references_and_allows_restart(browser, inconsistent):
    audio = browser.gate.audio
    code = start_fourth_reading(browser, inconsistent)
    samples = list(audio.stage["samples"])
    pcm = PCM if inconsistent else b"x" * len(PCM)
    reply = browser.send("sample", True, code=code, pcm=encode(pcm))
    if inconsistent:
        assert reply == {"restart_required": True}
        assert browser.send("sample", True, code=code, pcm=encode(PCM)) == reply
    else:
        assert "tres muestras" in reply["retry"]
    assert not audio.identity and audio.stage["samples"] == samples
    assert audio.stage["code"] == code and "repair" not in audio.stage
    first = browser.send("start", True, transport=encode(os.urandom(32)))
    assert first["reading"] == 1 and not audio.stage["samples"]


def test_inconsistent_repair_stays_on_same_reading_until_consistent(browser):
    audio = browser.gate.audio
    code = start_fourth_reading(browser, [2])
    repair = browser.send("sample", True, code=code, pcm=encode(PCM))
    samples = list(audio.stage["samples"])
    for _ in range(3):
        response = browser.send("sample", True, code=repair["code"], pcm=encode(b"x" * len(PCM)))
        assert "Conservo las otras dos" in response["retry"]
        assert audio.stage["samples"] == samples
        assert audio.stage["repair"] == 1 and audio.stage["code"] == repair["code"]
        assert not audio.identity
    final = browser.send("sample", True, code=repair["code"], pcm=encode(PCM))
    assert final["reading"] == 4 and not final["repair"] and not audio.identity
    assert browser.send("sample", True, code=final["code"], pcm=encode(PCM))["paired"]


def test_centroid_enrollment_and_verification_agree(browser):
    audio = browser.gate.audio
    varied = [0.82, math.sqrt(1 - 0.82**2)] + [0.0] * 254
    assert not matches(varied, [VOICE] * 3)
    assert matches_centroid(varied, [VOICE] * 3)
    code = start_fourth_reading(browser)
    audio.verifier.extract = lambda pcm, code: varied
    assert browser.send("sample", True, code=code, pcm=encode(PCM))["paired"]
    assert audio._profile()["matcher"] == HUD_MATCHER
    browser.origin = Origin("web", "hud_main", browser.client.cookies["neo_conversation"])
    row = browser.propose()
    assert browser.send("verify", digest=row["digest"], pcm=encode(PCM))["settled"]
    browser.gate.tools.execute.assert_awaited_once()


@pytest.mark.parametrize("version", [None, "future-version"])
def test_unversioned_profiles_keep_old_rule_and_unknown_versions_fail_closed(browser, version):
    browser.enroll()
    audio = browser.gate.audio
    profile = audio._profile()
    del profile["matcher"]
    if version:
        profile["matcher"] = version
    original = Fernet(audio._read("hud-wrap")).encrypt(json.dumps(profile).encode())
    audio.store._file("hud-owner").write_bytes(original)
    row = browser.propose()
    audio.verifier.extract = lambda pcm, code: [0.82, math.sqrt(1 - 0.82**2)] + [0.0] * 254
    assert "retry" in browser.send("verify", digest=row["digest"], pcm=encode(PCM))
    browser.gate.tools.execute.assert_not_called()
    audio.verifier.extract = lambda pcm, code: VOICE
    result = browser.send("verify", digest=row["digest"], pcm=encode(PCM))
    assert audio._read("hud-owner") == original
    if version:
        assert "retry" in result
        browser.gate.tools.execute.assert_not_called()
    else:
        assert result["settled"]
        browser.gate.tools.execute.assert_awaited_once()


def test_recover_enrollment_without_replaying_samples_or_consuming_requests(browser):
    audio = browser.gate.audio
    enrollment = os.urandom(16).hex()

    def send(action, **kw):
        return browser.send(action, True, enrollment=enrollment, **kw)

    row = send("start", transport=encode(browser.secret))
    for step, pcm in enumerate((PCM, b"x" * len(PCM), PCM, PCM, PCM, PCM)):
        assert send("progress") == row
        assert send("progress") == row
        assert row["reading"] == [1, 2, 3, 4, 2, 4][step]
        assert row["repair"] == (step == 4)
        assert not audio.identity
        code = row["code"]
        row = send("sample", code=code, pcm=encode(pcm))
        send("sample", fail=True, code=code, pcm=encode(pcm))
    assert row == {"paired": True}
    send("progress", fail=True)
    assert browser.send("inspect") == {"pending": False}
    browser.gate.tools.execute.assert_not_called()


def test_progress_is_bound_to_attempt_device_and_invitation(browser):
    first, second = os.urandom(16).hex(), os.urandom(16).hex()
    browser.send("start", True, transport=encode(browser.secret), enrollment=first)
    active = browser.send("start", True, transport=encode(browser.secret), enrollment=second)
    browser.send("progress", True, True)
    browser.send("progress", True, True, enrollment=first)
    browser.send("sample", True, True, enrollment=first, code=active["code"], pcm=encode(PCM))
    assert browser.send("progress", True, enrollment=second) == active
    cookie = browser.client.cookies["neo_conversation"]
    browser.client.cookies.clear()
    browser.send("progress", True, True, enrollment=second)
    browser.client.cookies.clear()
    browser.client.cookies.set("neo_conversation", cookie, domain="testserver.local", path="/")
    assert browser.send("progress", True, enrollment=second) == active
    os.utime(browser.gate.audio.store._file("hud-invitation"), (0, 0))
    browser.send("progress", True, True, enrollment=second)
    assert not browser.gate.audio.identity


def test_repair_does_not_extend_invitation(browser):
    audio = browser.gate.audio
    code = start_fourth_reading(browser, [1])
    repair = browser.send("sample", True, code=code, pcm=encode(PCM))
    os.utime(audio.store._file("hud-invitation"), (0, 0))
    browser.send("sample", True, True, code=repair["code"], pcm=encode(PCM))
    browser.send("start", True, True, transport=encode(browser.secret))
    assert not audio.identity


def test_restart_from_repair_clears_repair_and_completes_enrollment(browser):
    audio = browser.gate.audio
    code = start_fourth_reading(browser, [1])
    repair = browser.send("sample", True, code=code, pcm=encode(PCM))
    assert repair["repair"] and "repair" in audio.stage
    browser.secret = os.urandom(32)
    browser.enroll()
    assert audio._profile()["samples"] == [VOICE] * 3


def test_malformed_non_string_payload_returns_403(browser):
    browser.send("start", True, True, transport=123)
    row = browser.send("start", True, transport=encode(browser.secret))
    browser.send("sample", True, True, code=row["code"], pcm=123)
    assert not browser.gate.audio.identity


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


def test_isolated_reference_handles_realistic_cosine_clusters():
    def vec(*coords):
        return list(coords) + [0.0] * (256 - len(coords))

    s = vec(1.0)
    x = math.sqrt(0.0568)
    r1 = vec(0.88, x, math.sqrt(1 - 0.88**2 - 0.0568))
    r2 = vec(0.89, x, 0.0, math.sqrt(1 - 0.89**2 - 0.0568))
    p = (0.76 - 0.74 * 0.88) / x
    r0 = vec(0.74, p, 0.0, 0.0, math.sqrt(1 - 0.74**2 - p**2))
    assert not matches(s, [r0, r1, r2])
    assert matches_centroid(s, [r0, r1, r2])
    assert isolated_reference(s, [r0, r1, r2]) is None
    assert isolated_reference(r0, [r1, r2, s]) is None
    b1 = (0.70 - 0.85 * 0.88) / x
    borderline = vec(0.85, b1, 0.0, 0.0, math.sqrt(1 - 0.85**2 - b1**2))
    assert isolated_reference(s, [borderline, r1, r2]) is None
    assert isolated_reference(VOICE, [OTHER, OTHER, VOICE]) is None
    assert isolated_reference(s, [OTHER, r1, r2]) == 0


def test_a_strong_center_cannot_mask_inconsistent_individual_support():
    def at(angle):
        x = math.radians(angle)
        return [math.cos(x), math.sin(x)] + [0.0] * 254

    # The center passes in each case. The individual minimum and majority still apply.
    for angles in [(2, 20, 54), (6, 46, 46)]:
        refs = [at(angle) for angle in angles]
        assert consistent_trio(refs)
        x, y = sum(r[0] for r in refs), sum(r[1] for r in refs)
        assert x / math.hypot(x, y) > 0.80
        assert not matches_centroid(VOICE, refs)
    assert not matches_centroid(VOICE, [VOICE, VOICE, OTHER])
    assert not matches_centroid(VOICE, [VOICE, VOICE])
    with pytest.raises(Retry):
        matches_centroid(VOICE, [VOICE, VOICE, [float("nan")] * 256])
