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
from neo_core.voice.models import ES, SPEAKER_MODEL
from neo_core.voice.verifier import (
    HUD_MATCHER,
    TITANET_DIM,
    TITANET_MATCHER,
    Retry,
    Verifier,
    _speech_window,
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
    (root / SPEAKER_MODEL).touch()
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


def test_assist_with_detached_hud_and_stale_or_foreign_session(browser):
    browser.enroll()
    gate = browser.gate
    key = gate.audio.invite(assist=True)
    gate.audio.revoke_hud()
    assert gate.audio.identity and not gate.audio.hud_linked
    browser.send("inspect", fail=True)
    opened = []

    async def stream():
        opened.append(True)
        yield PCM

    async def run():
        transport = httpx.ASGITransport(app=browser.client.app)
        spec = dict(rate=16000, width=2, channels=1)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:

            def bridge(user):
                return AssistAudioBridge(client, gate.cfg.assist_api_token, key, user)

            salon = bridge("salon")
            origin = Origin("ha_assist", "ha_assist:salon", "assist")
            await gate.propose(origin, [SIMPLE])
            row = await salon.inspect()
            assert row["pending"] and not row["short_reply"]
            with pytest.raises(ValueError):
                await bridge("cocina").verify(row, stream(), **spec)
            assert not opened
            assert (await salon.verify(row, stream(), **spec))["settled"]
            with pytest.raises(ValueError):
                await salon.verify(row, stream(), **spec)
            assert len(opened) == 1
            gate.tools.execute.assert_awaited_once()
            assert gate.status(origin)["method"] == "Assist · voz"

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


SIMPLE = ToolCall("calc", "sandbox_run", {"command": 'python -c "print(275 * 48)"'})


def simple(browser):
    gate = browser.gate
    ask = browser.client.portal.call(gate.propose, browser.origin, [SIMPLE])
    row = browser.send("inspect")
    assert row["request_id"] == ask.followup_id and row["short_reply"]
    assert "275 por 48" in ask.message
    return row


def test_separate_legacy_browser_without_losing_assist_or_reenrolling(browser):
    browser.enroll()
    gate = browser.gate
    audio = gate.audio
    key = audio.invite(assist=True)
    original = audio._profile()
    assert "key" not in original
    # Reconstruct the existing hud-owner format, including its original key.
    legacy = {**original, "key": encode(browser.secret)}
    audio.store._file("hud-device").unlink()
    audio.store._file("hud-owner").write_bytes(
        Fernet(audio._read("hud-wrap")).encrypt(json.dumps(legacy).encode())
    )
    assert audio.hud_linked and not browser.send("inspect")["pending"]
    audio.profile.separate()
    profile = audio._read("hud-owner")
    audio.profile.separate()
    assert audio._profile() == original and profile == audio._read("hud-owner")
    assert not browser.send("inspect")["pending"]
    browser.propose()
    audio.revoke_hud()
    assert audio.identity and not audio.hud_linked
    status = gate.status(browser.origin)
    assert status["audio_registered"] and not status["hud_linked"] and not status["waiting"]
    browser.send("inspect", fail=True)
    replacement = Browser(browser.client, gate)
    step = replacement.send("start", True, transport=encode(replacement.secret))
    assert step["relink"]
    bad = replacement.send("sample", True, code=step["code"], pcm=encode(b"x" * len(PCM)))
    assert "retry" in bad and not audio.hud_linked
    replacement.send("start", True, True, transport=encode(replacement.secret))
    valid = Browser(browser.client, gate)
    step = valid.send("start", True, transport=encode(valid.secret))
    assert valid.send("sample", True, code=step["code"], pcm=encode(PCM))["paired"]
    assert audio._read("hud-owner") == profile
    assert audio._read("assist-audio") == base64.urlsafe_b64decode(key)
    assert not valid.send("inspect")["pending"]
    browser.send("inspect", fail=True)
    gate.tools.execute.assert_not_called()


def test_brief_reply_requires_real_pcm_bound_to_one_exact_operation(browser):
    browser.enroll()
    gate = browser.gate
    gate.audio.verifier.reply = lambda pcm: VOICE if pcm == PCM else OTHER
    row = simple(browser)
    assert row["summary"] == "calcular 275 por 48 en el entorno aislado"
    assert "print(275 * 48)" in row["label"]
    for msg in ("sí adelante", "sí, adelante con la prueba", "sí adelante neo"):
        browser.client.portal.call(gate.reply, browser.origin, msg)
        gate.tools.execute.assert_not_called()
    browser.send("reply", fail=True, digest="another", pcm=encode(PCM))
    assert browser.send("reply", digest=row["digest"], pcm=encode(PCM))["settled"]
    assert gate.status(browser.origin)["method"] == "Panel PC · voz breve"
    gate.tools.execute.assert_awaited_once()
    assert gate.tools.execute.await_args.args[1]["command"] == "python3 -I -S -c 'print(275 * 48)'"
    packet = browser.packet
    again = simple(browser)
    assert row["digest"] != again["digest"]
    assert browser.client.post(URL, content=packet, headers=HEADER).status_code == 403
    assert "retry" in browser.send("reply", digest=again["digest"], pcm=encode(PCM))
    gate.tools.execute.assert_awaited_once()


def test_spoken_feedback_only_announces_a_number_and_cannot_repeat_execution(browser):
    browser.enroll()
    gate = browser.gate
    gate.audio.verifier.reply = lambda pcm: VOICE
    broadcaster = browser.client.app.state.container.broadcaster
    render = broadcaster.render_clip_url = AsyncMock(return_value="/v1/voice/clips/test.mp3")
    for i, stdout in enumerate(["13200", "private arbitrary text", "4"]):
        if i == 2:
            render.side_effect = RuntimeError("no audio")
        gate.tools.execute.return_value = (json.dumps({"stdout": stdout, "exit_code": 0}), False)
        p = simple(browser)
        response = browser.send(
            "reply", digest=p["digest"], pcm=encode(bytes([i]) * len(PCM)), speak=True
        )
        assert response["settled"]
        if i == 2:
            assert response["audio_url"] is None
            assert "4" in gate.status(browser.origin)["message"]
        else:
            assert response["audio_url"] == "/v1/voice/clips/test.mp3"
        assert gate.tools.execute.await_count == i + 1
    assert [c.args[0] for c in render.await_args_list] == [
        "El resultado es 13200, señor.",
        "Prueba completada, señor.",
        "El resultado es 4, señor.",
    ]
    # Strong-phrase verify in "both" mode speaks BOTH browser receipt clip and house speaker.
    from unittest.mock import MagicMock

    render.side_effect = None
    container = browser.client.app.state.container
    cast_spy = MagicMock(wraps=container.dispatch_house_speaker)
    container.dispatch_house_speaker = cast_spy
    gate.tools.execute.return_value = (json.dumps({"stdout": "13200", "exit_code": 0}), False)
    p = simple(browser)
    verify_res = browser.send(
        "verify", digest=p["digest"], pcm=encode(PCM), speak=True, speak_mode="both"
    )
    assert verify_res["settled"]
    assert verify_res["audio_url"] == "/v1/voice/clips/test.mp3"
    cast_spy.assert_called_once_with("El resultado es 13200, señor.")


def test_wrong_speaker_cannot_retry_brief_or_lose_strong_voice(browser):
    browser.enroll()
    gate = browser.gate
    row = simple(browser)
    gate.audio.verifier.reply = lambda pcm: OTHER
    rejected = browser.send("reply", digest=row["digest"], pcm=encode(PCM))
    assert "Entendí la frase" in rejected["retry"]
    assert rejected["attempts"] == 2
    gate.audio.verifier.reply = lambda pcm: VOICE
    repeated = browser.send("reply", digest=row["digest"], pcm=encode(PCM))
    assert "retry" in repeated and repeated["attempts"] == 2
    gate.tools.execute.assert_not_called()
    assert not browser.send("inspect")["short_reply"]
    assert browser.send("verify", digest=row["digest"], pcm=encode(PCM))["settled"]
    gate.tools.execute.assert_awaited_once()


def test_brief_never_accepted_for_general_code_batch_or_local_fallback(browser):
    browser.enroll()
    gate = browser.gate
    gate.audio.verifier.reply = lambda pcm: pytest.fail("Short reply reached recognizer")
    for calls in ([CALL], [SIMPLE, SIMPLE], [SIMPLE]):
        gate.cfg.sandbox_allow_local_fallback = calls == [SIMPLE]
        answer = browser.client.portal.call(gate.propose, browser.origin, calls)
        assert not answer.followup_id
        row = browser.send("inspect")
        assert not row["short_reply"]
        assert "retry" in browser.send("reply", digest=row["digest"], pcm=encode(PCM))
        browser.client.portal.call(gate.reply, browser.origin, "cancelar")
    gate.tools.execute.assert_not_called()


def test_short_expiry_and_cancel(browser):
    browser.enroll()
    gate = browser.gate
    gate.clock = lambda: 10
    row = simple(browser)
    gate.clock = lambda: 46
    assert not browser.send("inspect")["short_reply"]
    assert "retry" in browser.send("reply", digest=row["digest"], pcm=encode(PCM))
    browser.client.portal.call(gate.reply, browser.origin, "cancelar")
    row = simple(browser)
    gate.audio.verifier.reply = lambda pcm: None
    assert browser.send("reply", digest=row["digest"], pcm=encode(PCM))["settled"]
    assert not gate.status(browser.origin)["waiting"]
    gate.tools.execute.assert_not_called()


def test_android_settles_before_voice_and_voice_before_android(browser):
    from test_mobile import Phone

    browser.enroll()
    gate = browser.gate
    phone = Phone(browser.client, gate)
    phone.pair()
    gate.audio.verifier.reply = lambda pcm: VOICE
    row = simple(browser)
    (p,) = phone.send(phone.packet("poll"))["pending"]
    phone.send(phone.approve(p))
    browser.send("reply", fail=True, digest=row["digest"], pcm=encode(PCM))
    gate.tools.execute.assert_awaited_once()
    row = simple(browser)
    (p,) = phone.send(phone.packet("poll"))["pending"]
    assert browser.send("reply", digest=row["digest"], pcm=encode(PCM))["settled"]
    phone.send(phone.approve(p), fail=True)
    assert gate.tools.execute.await_count == 2


def test_response_has_turn_id_only_on_first_proposal(browser):
    from neo_core.llm.router import LLMResponse, TokenUsage

    browser.enroll()
    router = browser.client.app.state.container.router
    router.complete_stream = AsyncMock(
        return_value=LLMResponse(
            text="", tool_calls=[SIMPLE], model="mock", provider="mock", usage=TokenUsage()
        )
    )

    def request():
        r = browser.client.post(
            "/v1/chat/stream",
            json={
                "session_id": "hud_main",
                "message": "Ejecuta la prueba en Python",
                "speak_mode": "none",
            },
        )
        return [json.loads(s[6:]) for s in r.text.splitlines() if s.startswith("data: ")][-1]

    result = request()
    assert result["type"] == "done"
    assert result["followup_id"] == browser.send("inspect")["request_id"]
    assert not request()["followup_id"]


def test_strict_python_subset_and_free_transcript_veto():
    from neo_core.core.voice_policy import simple_python
    from neo_core.voice.verifier import check_reply

    for command in [
        'python -c "print(1+2)" && echo more',
        'python -c "print(1+2)"\n',
        'python -c "print(2**9)"',
        'python -c "print(1+2); print(3)"',
        'python -c "print(my_variable)"',
        "python -c \"print('$HOME')\"",
        'python -c "print(42)"',
        "echo 4",
        None,
    ]:
        assert simple_python({"command": command}) is None
    assert simple_python({"command": "python3 -c \"print('Hola señor Pérez')\""})
    assert not simple_python({**SIMPLE.arguments, "cwd": "test"})
    assert not simple_python({**SIMPLE.arguments, "more": True})
    text = "sí adelante neo"
    result = {
        "text": text,
        "result": [
            dict(word=w, conf=0.98, start=i * 0.4, end=i * 0.4 + 0.33)
            for i, w in enumerate(text.split())
        ],
    }
    assert check_reply(result, {"text": text})
    assert not check_reply({"text": "no"}, {"text": "no"})
    for bad in ["sí", "no adelante", "sí adelante neo pero no", text + " mañana", ""]:
        with pytest.raises(Retry):
            check_reply(result, {"text": bad})
        with pytest.raises(Retry):
            check_reply({**result, "text": bad}, {"text": text})
    result["result"][0]["conf"] = 0.3
    with pytest.raises(Retry):
        check_reply(result, {"text": text})
    # Longer confirmation tolerates small-model free-STT inflection slips, still blocks vetoes.
    long_text = "sí adelante puede continuar con la operación"
    long_result = {
        "text": long_text,
        "result": [
            dict(
                word=w,
                conf=0.65 if w in ("con", "la") else 0.78,
                start=i * 0.45,
                end=i * 0.45 + 0.38,
            )
            for i, w in enumerate(long_text.split())
        ],
    }
    assert check_reply(long_result, {"text": "si adelante pueda continuar con operacion"})
    for veto in [
        "si adelante puede continuar pero no",
        "si adelante puede continuar cuando vuelva",
        "si adelante puede continuar manana",
        "si adelante puede continuar ahora no",
    ]:
        with pytest.raises(Retry):
            check_reply(long_result, {"text": veto})
    # Natural JARVIS confirmations work with or without saying "Neo", while partials fail.
    for jarvis in ("sí dale caña", "sí neo dale caña", "sí adelante hazlo", "hazlo ahora mismo"):
        jarvis_res = {
            "text": jarvis,
            "result": [
                dict(word=w, conf=0.85, start=i * 0.35, end=i * 0.35 + 0.3)
                for i, w in enumerate(jarvis.split())
            ],
        }
        assert check_reply(jarvis_res, {"text": jarvis.replace("ñ", "n")})
    with pytest.raises(Retry):
        check_reply(
            {
                "text": "sí dale caña",
                "result": [
                    dict(word=w, conf=0.9, start=i * 0.35, end=i * 0.35 + 0.3)
                    for i, w in enumerate("sí dale caña".split())
                ],
            },
            {"text": "si dale"},
        )
    # Tolerate leading/trailing noise ([unk]), slight short-word conf dip (si=0.62), and free split.
    natural = "sí adelante hazlo"
    natural_res = {
        "text": f"[unk] {natural}",
        "result": [
            {"word": "[unk]", "conf": 0.4, "start": 0.0, "end": 0.1},
            {"word": "sí", "conf": 0.62, "start": 0.15, "end": 0.35},
            {"word": "adelante", "conf": 0.84, "start": 0.36, "end": 0.78},
            {"word": "hazlo", "conf": 0.81, "start": 0.79, "end": 1.15},
        ],
    }
    assert check_reply(natural_res, {"text": "siga adelante haz lo"})
    with pytest.raises(Retry):
        check_reply(natural_res, {"text": "si [unk] adelante pero no"})


def test_titanet_enrollment_symmetric_trim_and_realistic_short_reply(tmp_path):
    def tvec(*coords):
        return list(coords) + [0.0] * (TITANET_DIM - len(coords))

    ref_a = tvec(1.0)
    ref_b = tvec(0.95, math.sqrt(1 - 0.95**2))
    ref_c = tvec(0.94, 0.0, math.sqrt(1 - 0.94**2))
    assert consistent_trio([ref_a, ref_b, ref_c])
    # Realistic ~0.61-0.66 TitaNet cosine similarity on brief 1.2s-2.5s confirmations passes.
    brief_ok = tvec(0.615, 0.1, 0.1, math.sqrt(1 - 0.615**2 - 0.02))
    impostor = tvec(0.55, 0.0, 0.0, math.sqrt(1 - 0.55**2))
    assert matches_centroid(brief_ok, [ref_a, ref_b, ref_c])
    assert not matches_centroid(impostor, [ref_a, ref_b, ref_c])

    # Symmetric speech window crops silence identically in extract() and reply().
    raw_pcm = bytes(16_000 * 2 * 6)
    tokens = [
        {"word": "confirmo", "conf": 0.95, "start": 1.5, "end": 1.9},
        {"word": "código", "conf": 0.95, "start": 3.5, "end": 4.1},
    ]
    cropped = _speech_window(raw_pcm, tokens)
    assert len(cropped) == (int(4.35 * 16_000) - int(1.25 * 16_000)) * 2

    root = tmp_path / "models"
    (root / ES / "am").mkdir(parents=True)
    (root / ES / "am" / "final.mdl").touch()
    (root / SPEAKER_MODEL).touch()
    v = Verifier(str(root))
    v._load = lambda: None
    seen = []
    v._recognize = lambda pcm, grammar=None: {
        "text": phrase("0123"),
        "result": [
            dict(word=w, conf=0.95, start=1.2 + i * 0.35, end=1.2 + i * 0.35 + 0.3)
            for i, w in enumerate(phrase("0123").split())
        ],
    }
    v._embed = lambda pcm: seen.append(len(pcm)) or ref_a
    v.extract(bytes(16_000 * 2 * 8), "0123")
    assert seen[-1] < 16_000 * 2 * 5

    # Short reply uses the exact same symmetric crop window without long silence tail.
    short_text = "sí adelante neo"
    v._recognize = lambda pcm, grammar=None: {
        "text": short_text,
        "result": [
            dict(word=w, conf=0.95, start=1.0 + i * 0.4, end=1.0 + i * 0.4 + 0.33)
            for i, w in enumerate(short_text.split())
        ],
    }
    v.reply(bytes(16_000 * 2 * 6))
    expected_lo = int((1.0 - 0.25) * 16_000)
    expected_hi = int((1.0 + 2 * 0.4 + 0.33 + 0.25) * 16_000)
    assert seen[-1] == (expected_hi - expected_lo) * 2


def test_titanet_profile_migration_preserves_assist_and_blocks_dim_mismatch(
    browser, monkeypatch, capsys
):
    from neo_core.voice.owner_audio import main as owner_audio_main

    browser.enroll()
    gate = browser.gate
    audio = gate.audio
    assist_key = audio.invite(assist=True)
    # Simulate an existing server upgraded to real 101 MB titanet.onnx while disk has 256-D profile.
    (audio.verifier.root / SPEAKER_MODEL).write_bytes(b"onnx" * 400)
    assert audio.verifier.uses_titanet
    assert not audio.profile_compatible()
    assert not audio.hud_linked

    # Direct verification fails cleanly with upgrade guidance instead of vector-size confusion.
    audio._match_sample_192 = [1.0] + [0.0] * (TITANET_DIM - 1)
    with pytest.raises(Retry, match="TitaNet"):
        audio._match(audio._match_sample_192, audio._profile(), hud=True)

    # CLI --if-needed migrates old non-TitaNet HUD profile while keeping Assist & printing code.
    monkeypatch.setenv("NEO_OWNER_AUDIO_MODELS", str(audio.verifier.root))
    monkeypatch.setenv("NEO_OWNER_VOICE_DIR", str(audio.store.root.parent))
    monkeypatch.setattr("sys.argv", ["owner_audio", "--if-needed"])
    owner_audio_main()
    out = capsys.readouterr().out
    assert "NVIDIA TitaNet" in out
    assert audio._read("assist-audio") == base64.urlsafe_b64decode(assist_key)
    assert not audio.identity and audio.store._file("hud-invitation").exists()

    # Enrolling with 192-D vectors saves titanent-v3 and enables short_reply.
    fresh = Browser(browser.client, gate)
    tvec = [1.0] + [0.0] * (TITANET_DIM - 1)
    gate.audio.verifier.extract = lambda pcm, code: tvec
    gate.audio.verifier.reply = lambda pcm: tvec
    fresh.enroll()
    assert audio._profile()["matcher"] == TITANET_MATCHER
    assert audio.hud_linked and audio.profile_compatible()
    row = simple(fresh)
    assert fresh.send("reply", digest=row["digest"], pcm=encode(PCM))["settled"]


def test_command_prompt_matching_and_destructive_guards():
    from neo_core.voice.verifier import command_matches_prompt, has_destructive_intent

    prompt = "Neo, ejecuta en el entorno aislado una prueba de Python que imprima 275 * 48"
    heard = (
        "neo ejecuta en el entorno aislado una prueba de que imprima "
        "doscientos setenta y cinco por cuarenta y ocho"
    )
    assert command_matches_prompt(heard, prompt)
    assert not command_matches_prompt("que tiempo hace hoy en madrid", prompt)
    assert not command_matches_prompt(f"{heard} pero espera", prompt)
    assert has_destructive_intent("destruye el contenedor nueve mil", "destruye el contenedor 9000")
    assert not has_destructive_intent(
        "no destruyas el contenedor nueve mil", "destruye el contenedor 9000"
    )
    assert not has_destructive_intent(
        "consulta el estado del laboratorio", "destruye el contenedor"
    )


def _seal_command(secret: bytes, session: str, prompt: str, pcm: bytes) -> str:
    import hashlib

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from neo_core.voice.owner_audio import REQUEST

    iv = os.urandom(12)
    payload = json.dumps(
        {
            "action": "command",
            "session": session,
            "nonce": os.urandom(16).hex(),
            "pcm": encode(pcm),
            "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        }
    ).encode("utf-8")
    return encode(iv + AESGCM(secret).encrypt(iv, payload, REQUEST))


def test_single_turn_biometric_executes_protected_tool_and_falls_back_cleanly(browser, monkeypatch):
    from test_mobile import Phone

    from neo_core.llm.router import LLMResponse, TokenUsage, ToolCall

    browser.enroll()
    gate = browser.gate
    # Paired Android + HUD voice together must keep 1-turn HUD biometrics active.
    Phone(browser.client, gate).pair()
    app = browser.client.app
    router = app.state.container.router
    gate.audio.verifier.command = lambda pcm, prompt: (
        VOICE if pcm.startswith(b"\x01") else OTHER,
        prompt,
    )
    cmd_pcm = b"\x01" + PCM[1:]
    prompt = "Neo ejecuta en el entorno aislado una prueba de Python que imprima 275 * 48"
    packet_b64 = _seal_command(browser.secret, "hud_main", prompt, cmd_pcm)

    turns = iter(
        [
            LLMResponse(
                text="",
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="sandbox_run",
                        arguments={"command": 'python3 -c "print(275 * 48)"'},
                    )
                ],
                model="claude-sonnet-5-5",
                provider="anthropic",
                usage=TokenUsage(),
            ),
            LLMResponse(
                text="El resultado es 13200, señor.",
                tool_calls=[],
                model="claude-sonnet-5-5",
                provider="anthropic",
                usage=TokenUsage(),
            ),
        ]
    )

    async def fake_stream(messages, **kwargs):
        return next(turns)

    monkeypatch.setattr(router, "complete_stream", fake_stream)
    with browser.client.stream(
        "POST",
        "/v1/chat/stream",
        json={"message": prompt, "speak_mode": "browser", "owner_audio": packet_b64},
    ) as resp:
        events = [json.loads(line[6:]) for line in resp.iter_lines() if line.startswith("data: ")]
    done = events[-1]
    assert done["type"] == "done"
    assert done["biometric_verified"] is True
    assert done["reply"].startswith("El resultado es 13200, señor.")
    assert not gate.pending
    assert gate.status(browser.origin)["receipt"] is None
    gate.tools.execute.assert_awaited_once()
    assert gate.tools.execute.await_args.args[1]["confirmed"] is True

    # Replay of the exact packet falls back to 2FA (does not re-authorize via biometrics).
    gate.tools.execute.reset_mock()
    turns = iter(
        [
            LLMResponse(
                text="",
                tool_calls=[
                    ToolCall(
                        id="c2",
                        name="sandbox_run",
                        arguments={"command": 'python3 -c "print(275 * 48)"'},
                    )
                ],
                model="claude-sonnet-5-5",
                provider="anthropic",
                usage=TokenUsage(),
            )
        ]
    )
    with browser.client.stream(
        "POST",
        "/v1/chat/stream",
        json={"message": prompt, "speak_mode": "browser", "owner_audio": packet_b64},
    ) as resp:
        replay_events = [
            json.loads(line[6:]) for line in resp.iter_lines() if line.startswith("data: ")
        ]
    replay_done = replay_events[-1]
    assert replay_done["biometric_verified"] is False
    assert replay_done["biometric_fallback"]
    assert gate.pending
    gate.tools.execute.assert_not_called()

    # Clear pending, then test untrusted web-search taint prevents auto-delete in same turn.
    browser.client.portal.call(gate.reply, browser.origin, "cancelar")
    delete_prompt = "Neo busca y elimina el archivo temporal obsoleto"
    delete_pcm = b"\x01\x02" + PCM[2:]
    delete_packet = _seal_command(browser.secret, "hud_main", delete_prompt, delete_pcm)
    turns = iter(
        [
            LLMResponse(
                text="",
                tool_calls=[ToolCall(id="w1", name="web_search", arguments={"query": "x"})],
                model="claude-sonnet-5-5",
                provider="anthropic",
                usage=TokenUsage(),
            ),
            LLMResponse(
                text="",
                tool_calls=[
                    ToolCall(id="d1", name="workspace_delete", arguments={"path": "tmp.txt"})
                ],
                model="claude-sonnet-5-5",
                provider="anthropic",
                usage=TokenUsage(),
            ),
        ]
    )
    with browser.client.stream(
        "POST",
        "/v1/chat/stream",
        json={
            "message": delete_prompt,
            "speak_mode": "browser",
            "owner_audio": delete_packet,
        },
    ) as resp:
        taint_events = [
            json.loads(line[6:]) for line in resp.iter_lines() if line.startswith("data: ")
        ]
    assert taint_events[-1]["biometric_verified"] is False
    assert gate.pending

    # Direct spoken destructive command WITHOUT external web taint succeeds in one biometric turn.
    browser.client.portal.call(gate.reply, browser.origin, "cancelar")
    gate.tools.execute.reset_mock()
    direct_del = "Neo elimina el archivo obsoleto ahora"
    direct_pcm = b"\x01\x03" + PCM[2:]
    direct_packet = _seal_command(browser.secret, "hud_main", direct_del, direct_pcm)
    turns = iter(
        [
            LLMResponse(
                text="",
                tool_calls=[
                    ToolCall(id="d2", name="workspace_delete", arguments={"path": "tmp.txt"})
                ],
                model="claude-sonnet-5-5",
                provider="anthropic",
                usage=TokenUsage(),
            ),
            LLMResponse(
                text="Archivo eliminado, señor.",
                tool_calls=[],
                model="claude-sonnet-5-5",
                provider="anthropic",
                usage=TokenUsage(),
            ),
        ]
    )
    with browser.client.stream(
        "POST",
        "/v1/chat/stream",
        json={"message": direct_del, "speak_mode": "browser", "owner_audio": direct_packet},
    ) as resp:
        del_events = [
            json.loads(line[6:]) for line in resp.iter_lines() if line.startswith("data: ")
        ]
    assert del_events[-1]["biometric_verified"] is True
    assert del_events[-1]["reply"].startswith("Archivo eliminado, señor.")
    assert not gate.pending


def test_biometric_turn_passes_real_tool_registry_protection_gate(tmp_path, monkeypatch):
    from neo_core.llm.router import LLMResponse, TokenUsage, ToolCall

    root = tmp_path / "models"
    (root / ES / "am").mkdir(parents=True)
    (root / ES / "am" / "final.mdl").touch()
    (root / SPEAKER_MODEL).touch()
    cfg = Settings(
        _env_file=None,
        ha_token="",
        llm_api_key="sk-ant-test",
        workspace_root=str(tmp_path / "work"),
        owner_voice_dir=str(tmp_path / "secrets"),
        owner_audio_models=str(root),
    )
    app = create_app(cfg, store=InMemoryStore(), enable_background=False)
    with TestClient(app) as client:
        gate = app.state.container.agent.approvals
        gate.audio.verifier.extract = lambda pcm, code: VOICE if pcm == PCM else OTHER
        gate.audio.verifier.command = lambda pcm, prompt: (VOICE, prompt)
        browser = Browser(client, gate)
        browser.enroll()

        async def fake_dispatch(name, args, session_id, project, **kwargs):
            assert name == "sandbox_run"
            assert args["confirmed"] is True
            assert kwargs.get("readings") is None
            return {"ok": True, "exit_code": 0, "stdout": "13200\n"}

        monkeypatch.setattr(gate.tools, "_dispatch", fake_dispatch)
        turns = iter(
            [
                LLMResponse(
                    text="",
                    tool_calls=[
                        ToolCall(
                            id="s1",
                            name="sandbox_run",
                            arguments={"command": "python3 -c 'print(275 * 48)'"},
                        )
                    ],
                    model="claude-sonnet-5-5",
                    provider="anthropic",
                    usage=TokenUsage(),
                ),
                LLMResponse(
                    text="El resultado es 13200, señor.",
                    tool_calls=[],
                    model="claude-sonnet-5-5",
                    provider="anthropic",
                    usage=TokenUsage(),
                ),
            ]
        )

        async def fake_stream(messages, **kwargs):
            return next(turns)

        monkeypatch.setattr(app.state.container.router, "complete_stream", fake_stream)
        prompt = "Neo ejecuta en el entorno aislado una prueba de Python que imprima 275 por 48"
        packet_b64 = _seal_command(browser.secret, "hud_main", prompt, b"\x05" + PCM[1:])
        with client.stream(
            "POST",
            "/v1/chat/stream",
            json={"message": prompt, "speak_mode": "browser", "owner_audio": packet_b64},
        ) as resp:
            events = [
                json.loads(line[6:]) for line in resp.iter_lines() if line.startswith("data: ")
            ]
        done = events[-1]
        assert done["type"] == "done"
        assert done["biometric_verified"] is True
        assert "13200" in done["reply"]
        assert not gate.pending


def test_unverified_voice_denies_protected_and_destructive_commands_in_jarvis_style(
    tmp_path, monkeypatch
):
    from neo_core.llm.router import LLMResponse, TokenUsage, ToolCall

    root = tmp_path / "models"
    (root / ES / "am").mkdir(parents=True)
    (root / ES / "am" / "final.mdl").touch()
    (root / SPEAKER_MODEL).touch()
    cfg = Settings(
        _env_file=None,
        ha_token="",
        llm_api_key="sk-ant-test",
        user_name="Nelson Pérez",
        workspace_root=str(tmp_path / "work"),
        owner_voice_dir=str(tmp_path / "secrets"),
        owner_audio_models=str(root),
    )
    app = create_app(cfg, store=InMemoryStore(), enable_background=False)
    with TestClient(app) as client:
        gate = app.state.container.agent.approvals
        gate.audio.verifier.extract = lambda pcm, code: VOICE if pcm == PCM else OTHER
        gate.audio.verifier.command = lambda pcm, prompt: (
            VOICE if pcm.startswith(PCM[:2]) else OTHER,
            prompt,
        )
        browser = Browser(client, gate)
        browser.enroll()
        gate.tools.execute = AsyncMock(return_value=('{"ok":true}', False))

        turns = iter([])
        monkeypatch.setattr(
            app.state.container.router,
            "complete_stream",
            AsyncMock(side_effect=lambda *a, **kw: next(turns)),
        )

        def send_stream(message: str, owner_audio: str = "") -> dict:
            payload = {"message": message, "speak_mode": "browser"}
            if owner_audio:
                payload["owner_audio"] = owner_audio
            with client.stream("POST", "/v1/chat/stream", json=payload) as resp:
                events = [
                    json.loads(line[6:]) for line in resp.iter_lines() if line.startswith("data: ")
                ]
            return events[-1]

        impostor_pcm = b"\x99\x99" + PCM[2:]
        ask_calc = "hola Neo ejecuta cinco por cinco en el entorno aislado"
        calc_call = ToolCall(
            id="u1", name="sandbox_run", arguments={"command": 'python -c "print(5 * 5)"'}
        )

        # 1. Protected command spoken by unrecognized speaker gets JARVIS unauthorized denial.
        turns = iter(
            [
                LLMResponse(
                    text="",
                    tool_calls=[calc_call],
                    model="claude-haiku-5-5",
                    provider="anthropic",
                    usage=TokenUsage(),
                )
            ]
        )
        denied = send_stream(
            ask_calc, _seal_command(browser.secret, "hud_main", ask_calc, impostor_pcm)
        )
        assert denied["biometric_verified"] is False
        assert denied["biometric_fallback"]
        assert denied["followup_id"] == ""
        assert "Nelson" in denied["reply"] and "Pérez" not in denied["reply"]
        assert "calcular 5 por 5 en el entorno aislado" in denied["reply"]
        assert "voz verificada" not in denied["reply"].lower()
        assert "dispositivo" not in denied["reply"].lower()
        assert "señor" not in denied["reply"].lower()
        assert "telegram" not in denied["reply"].lower()
        assert len(gate.pending) == 1
        assert gate.status(browser.origin)["waiting"] is True
        assert not browser.send("inspect")["short_reply"]
        gate.tools.execute.assert_not_called()

        # 2. Repeated unverified attempt rotates phrasing and still denies without calling señor.
        impostor_pcm_2 = b"\x98\x98" + PCM[2:]
        turns = iter(
            [
                LLMResponse(
                    text="",
                    tool_calls=[calc_call],
                    model="claude-haiku-5-5",
                    provider="anthropic",
                    usage=TokenUsage(),
                )
            ]
        )
        repeat = send_stream(
            ask_calc, _seal_command(browser.secret, "hud_main", ask_calc, impostor_pcm_2)
        )
        assert repeat["reply"] != denied["reply"]
        assert "Nelson" in repeat["reply"] and "Pérez" not in repeat["reply"]
        assert "voz verificada" not in repeat["reply"].lower()
        assert "dispositivo" not in repeat["reply"].lower()
        assert "señor" not in repeat["reply"].lower()
        assert "telegram" not in repeat["reply"].lower()

        # 3. Destructive command by unrecognized speaker also demands owner authorization.
        client.portal.call(gate.reply, browser.origin, "cancelar")
        ask_del = "Neo elimina el archivo de pruebas"
        impostor_pcm_3 = b"\x97\x97" + PCM[2:]
        turns = iter(
            [
                LLMResponse(
                    text="",
                    tool_calls=[
                        ToolCall(
                            id="u2",
                            name="workspace_delete",
                            arguments={"path": "tmp.txt"},
                        )
                    ],
                    model="claude-sonnet-5-5",
                    provider="anthropic",
                    usage=TokenUsage(),
                )
            ]
        )
        denied_del = send_stream(
            ask_del, _seal_command(browser.secret, "hud_main", ask_del, impostor_pcm_3)
        )
        assert "Nelson" in denied_del["reply"] and "Pérez" not in denied_del["reply"]
        assert "eliminar el archivo indicado" in denied_del["reply"]
        assert "voz verificada" not in denied_del["reply"].lower()
        assert "dispositivo" not in denied_del["reply"].lower()
        assert "señor" not in denied_del["reply"].lower()
        assert "telegram" not in denied_del["reply"].lower()

        # 4. Typed text turn without voice still asks the owner normally.
        client.portal.call(gate.reply, browser.origin, "cancelar")
        turns = iter(
            [
                LLMResponse(
                    text="",
                    tool_calls=[calc_call],
                    model="claude-haiku-5-5",
                    provider="anthropic",
                    usage=TokenUsage(),
                )
            ]
        )
        typed = send_stream("Calcula 5 por 5 en el sandbox")
        assert typed["reply"].startswith(
            "Señor, ¿me autoriza a calcular 5 por 5 en el entorno aislado?"
        )
        assert typed["followup_id"]

        # 5. Greeting ack watchdog avoids calling an unverified speaker "señor".
        voice = app.state.container.agent.voice_turn("hola Neo calcula cinco por cinco", "browser")
        voice.speaker_unverified = True
        ack = voice.acknowledgement(None, "", "", delayed=True)
        assert ack and "señor" not in ack.lower()


def test_ring0_gates_tools_and_redacts_private_context_for_unverified_voice(tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from neo_core.llm.router import LLMResponse, TokenUsage, ToolCall

    root = tmp_path / "models"
    (root / ES / "am").mkdir(parents=True)
    (root / ES / "am" / "final.mdl").touch()
    (root / SPEAKER_MODEL).touch()
    cfg = Settings(
        _env_file=None,
        ha_token="",
        llm_api_key="sk-ant-test",
        user_name="Nelson Pérez",
        workspace_root=str(tmp_path / "work"),
        owner_voice_dir=str(tmp_path / "secrets"),
        owner_audio_models=str(root),
    )
    store = InMemoryStore()
    app = create_app(cfg, store=store, enable_background=False)
    with TestClient(app) as client:
        gate = app.state.container.agent.approvals
        gate.audio.verifier.extract = lambda pcm, code: VOICE if pcm == PCM else OTHER
        gate.audio.verifier.command = lambda pcm, prompt: (
            VOICE if pcm.startswith(PCM[:2]) else OTHER,
            prompt,
        )
        browser = Browser(client, gate)
        browser.enroll()

        # Populate private project memory, agenda item, and session history that must stay hidden.
        async def _seed() -> None:
            await store.upsert_project("atlas", "Atlas")
            await store.set_project_session("hud_main", "atlas")
            await store.save_memory("note", "Secreto", "Clave secreta Atlas", project_slug="atlas")
            await store.append_message("project:atlas", "user", "mi contraseña interna")
            await store.create_agenda_item(
                "event",
                "Reunión confidencial",
                datetime.now(ZoneInfo("Europe/Madrid")) + timedelta(hours=2),
            )

        client.portal.call(_seed)

        seen_calls: list[tuple[list[str], str]] = []
        turns = iter([])

        async def capture_stream(messages, **kwargs):
            tool_names = [t.name for t in (kwargs.get("tools") or [])]
            prompt_blob = "\n".join(m.text for m in messages if m.text)
            seen_calls.append((tool_names, prompt_blob))
            return next(turns)

        monkeypatch.setattr(app.state.container.router, "complete_stream", capture_stream)
        gate.tools.execute = AsyncMock(return_value=('{"ok":true}', False))

        def send_stream(message: str, owner_audio: str) -> dict:
            with client.stream(
                "POST",
                "/v1/chat/stream",
                json={"message": message, "speak_mode": "browser", "owner_audio": owner_audio},
            ) as resp:
                events = [
                    json.loads(line[6:]) for line in resp.iter_lines() if line.startswith("data: ")
                ]
            return events[-1]

        impostor_pcm = b"\x95\x95" + PCM[2:]

        # 1. Infra request by unverified voice receives only Ring-0 tools & redacted live context.
        turns = iter(
            [
                LLMResponse(
                    text=(
                        "Me temo que esa orden queda fuera de su acceso. "
                        "Necesito que Nelson la autorice."
                    ),
                    tool_calls=[],
                    model="claude-haiku-5-5",
                    provider="anthropic",
                    usage=TokenUsage(),
                )
            ]
        )
        ask_vm = "Neo crea una máquina virtual de hackeo en Proxmox"
        res_vm = send_stream(
            ask_vm, _seal_command(browser.secret, "hud_main", ask_vm, impostor_pcm)
        )
        assert "Nelson" in res_vm["reply"] and "voz verificada" not in res_vm["reply"].lower()
        exposed_tools, prompt_blob = seen_calls[-1]
        assert set(exposed_tools) <= {
            "control_lights",
            "get_lights_status",
            "party_control",
            "get_weather",
            "web_search",
            "fetch_url",
            "speak_on_speaker",
        }
        assert "pve_lab_inspect" not in exposed_tools
        assert "pve_lab_provision" not in exposed_tools
        assert "sandbox_run" not in exposed_tools
        assert "set_protocol" not in exposed_tools
        assert "SPEAKER IDENTITY: UNVERIFIED" in prompt_blob
        assert "Atlas" not in prompt_blob
        assert "Clave secreta Atlas" not in prompt_blob
        assert "Reunión confidencial" not in prompt_blob
        assert "mi contraseña interna" not in prompt_blob

        # 2. Even if a model hallucinates a Ring-1 inspect or protocol tool, loop blocks it early.
        impostor_pcm_2 = b"\x94\x94" + PCM[2:]
        turns = iter(
            [
                LLMResponse(
                    text="",
                    tool_calls=[
                        ToolCall(id="r1", name="pve_lab_inspect", arguments={"action": "overview"})
                    ],
                    model="claude-haiku-5-5",
                    provider="anthropic",
                    usage=TokenUsage(),
                )
            ]
        )
        ask_inspect = "Neo dime qué máquinas hay en Proxmox ahora mismo"
        res_inspect = send_stream(
            ask_inspect, _seal_command(browser.secret, "hud_main", ask_inspect, impostor_pcm_2)
        )
        assert "Nelson" in res_inspect["reply"] and "Pérez" not in res_inspect["reply"]
        assert "voz verificada" not in res_inspect["reply"].lower()
        assert "dispositivo" not in res_inspect["reply"].lower()
        assert "señor" not in res_inspect["reply"].lower()
        assert "telegram" not in res_inspect["reply"].lower()
        assert not gate.pending
        gate.tools.execute.assert_not_called()

        # 3. Household Ring-0 tool (party_control / lights) still works for an unverified speaker.
        impostor_pcm_3 = b"\x93\x93" + PCM[2:]
        turns = iter(
            [
                LLMResponse(
                    text="",
                    tool_calls=[
                        ToolCall(id="h1", name="party_control", arguments={"action": "status"})
                    ],
                    model="claude-haiku-5-5",
                    provider="anthropic",
                    usage=TokenUsage(),
                ),
                LLMResponse(
                    text="Modo fiesta desactivado ahora.",
                    tool_calls=[],
                    model="claude-haiku-5-5",
                    provider="anthropic",
                    usage=TokenUsage(),
                ),
            ]
        )
        ask_music = "Neo dime cómo está el modo fiesta en casa"
        res_music = send_stream(
            ask_music, _seal_command(browser.secret, "hud_main", ask_music, impostor_pcm_3)
        )
        assert "Modo fiesta desactivado" in res_music["reply"]
        assert "señor" not in res_music["reply"].lower()
        gate.tools.execute.assert_awaited_once()

        # 4. Verified owner voice gets full tool access including Proxmox/sandbox.
        turns = iter(
            [
                LLMResponse(
                    text="En el laboratorio está todo listo.",
                    tool_calls=[],
                    model="claude-haiku-5-5",
                    provider="anthropic",
                    usage=TokenUsage(),
                )
            ]
        )
        ask_owner = "Neo revisa el laboratorio de Proxmox ahora"
        send_stream(ask_owner, _seal_command(browser.secret, "hud_main", ask_owner, PCM))
        owner_tools, owner_blob = seen_calls[-1]
        assert "pve_lab_inspect" in owner_tools and "sandbox_run" in owner_tools
        assert "Atlas" in owner_blob and "Clave secreta Atlas" in owner_blob

        # 5. Verified owner voice executes VM deletion in one biometric turn.
        gate.tools.execute.reset_mock()
        turns = iter(
            [
                LLMResponse(
                    text="",
                    tool_calls=[
                        ToolCall(
                            id="vm1",
                            name="pve_lab_lifecycle",
                            arguments={"action": "destroy", "vmid": 9000},
                        )
                    ],
                    model="claude-haiku-5-5",
                    provider="anthropic",
                    usage=TokenUsage(),
                ),
                LLMResponse(
                    text="La VM 9000 ha sido eliminada, señor.",
                    tool_calls=[],
                    model="claude-haiku-5-5",
                    provider="anthropic",
                    usage=TokenUsage(),
                ),
            ]
        )
        ask_destroy = "Neo elimina la vm 9000 soy yo Nelson"
        vm_pcm = PCM[:2] + b"\x05" + PCM[3:]
        res_destroy = send_stream(
            ask_destroy, _seal_command(browser.secret, "hud_main", ask_destroy, vm_pcm)
        )
        assert res_destroy["biometric_verified"] is True
        assert not gate.pending
        gate.tools.execute.assert_awaited_once()
        assert gate.tools.execute.await_args.args[1]["confirmed"] is True


def test_is_destructive_tool_covers_real_proxmox_actions():
    from neo_core.voice.verifier import has_destructive_intent, is_destructive_tool

    for action in ("destroy", "destroy_pool", "stop", "shutdown", "reboot", "rollback"):
        assert is_destructive_tool("pve_lab_lifecycle", {"action": action})
    assert has_destructive_intent("neo revierte el snapshot 9000", "Neo revierte el snapshot 9000")
    assert has_destructive_intent("neo reinicia la maquina", "Neo reinicia la maquina")


def test_command_active_speech_trim_strips_room_noise_and_tolerates_sparse_oov(tmp_path):
    import struct

    from neo_core.voice.verifier import Verifier, _active_speech_pcm

    root = tmp_path / "models"
    (root / ES / "am").mkdir(parents=True)
    (root / ES / "am" / "final.mdl").touch()
    (root / SPEAKER_MODEL).touch()

    # Build 8.0s PCM: 3.5s low fan hum (amp ~150), 2.0s clear speech (amp ~6000), 2.5s post hum.
    hum_chunk = struct.pack("<20h", *([150, -150] * 10))
    speech_chunk = struct.pack("<20h", *([6000, -6000] * 10))
    pre_hum = hum_chunk * (16_000 * 35 // 10 // 20)
    speech = speech_chunk * (16_000 * 2 // 20)
    post_hum = hum_chunk * (16_000 * 25 // 10 // 20)
    noisy_pcm = pre_hum + speech + post_hum

    trimmed, active_s = _active_speech_pcm(noisy_pcm)
    assert 2.0 <= active_s <= 2.6
    assert len(trimmed) < len(noisy_pcm) * 0.40

    v = Verifier(str(root))
    v._load = lambda: None
    seen_pcm: list[bytes] = []
    v._recognize = lambda pcm, grammar=None: {
        "text": "elimina soy",
        "result": [
            {"word": "elimina", "conf": 0.90, "start": 3.8, "end": 4.2},
            {"word": "soy", "conf": 0.90, "start": 4.3, "end": 4.52},
        ],
    }
    v._embed = lambda pcm: seen_pcm.append(pcm) or [1.0] * 192
    emb, heard = v.command(noisy_pcm, "Neo elimina la vm9000 soy yo Nelson")
    assert len(emb) == 192 and heard == "elimina soy"
    assert len(seen_pcm[0]) == len(trimmed)
