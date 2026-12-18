"""Encrypted, device-bound audio. No transcripts or model arguments can enter this route."""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import logging
import math
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from cryptography.fernet import InvalidToken
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from neo_core.config import Settings
from neo_core.core.voice_policy import simple_python
from neo_core.voice.pair import INVITATION_TTL, OwnerDevice, _write
from neo_core.voice.profile import VoiceProfile, decode, secret
from neo_core.voice.verifier import (
    HUD_MATCHER,
    LEGACY_MATCHER,
    MAX_BYTES,
    MAX_COMMAND_BYTES,
    RATE,
    TITANET_DIM,
    TITANET_MATCHER,
    Retry,
    Verifier,
    challenge,
    consistent_trio,
    isolated_reference,
    matches,
    matches_centroid,
    phrase,
    unit,
)

if TYPE_CHECKING:
    from neo_core.core.approvals import Approvals, Origin

MAX_PACKET = MAX_BYTES * 4 // 3 + 4096
MAX_CMD_PACKET = MAX_COMMAND_BYTES * 4 // 3 + 4096
REPLY_WINDOW = 35
REQUEST = b"neo.owner.pcm.1.request"
RESPONSE = b"neo.owner.pcm.1.response"


@dataclass(frozen=True, slots=True)
class BiometricTurn:
    """Single-turn owner voice verification attached to a spoken HUD command."""

    verified: bool = False
    attempted: bool = False
    identity: str = ""
    prompt: str = ""
    heard: str = ""
    reason: str = ""
    device: str = ""


class OwnerAudio:
    """One trusted browser and one optional Assist bridge, with separate transport keys."""

    def __init__(self, cfg: Settings):
        self.store = OwnerDevice(cfg)
        self.profile = VoiceProfile(self.store)
        self.verifier = Verifier(cfg.owner_audio_models)
        self.lock = asyncio.Lock()
        self.stage = None
        self.failures: dict[str, int] = {}
        self.recent_replies: dict[bytes, None] = {}
        self.recent_nonces: dict[str, None] = {}

    def _read(self, name):
        return self.profile.read(name)

    def profile_compatible(self, profile: dict | None = None) -> bool:
        try:
            loaded = self._profile() if profile is None else profile
        except (InvalidToken, ValueError, TypeError, OSError):
            return False
        samples = loaded.get("samples") or []
        if self.verifier.uses_titanet:
            return loaded.get("matcher") == TITANET_MATCHER and all(
                len(row) == TITANET_DIM for row in samples
            )
        return loaded.get("matcher", LEGACY_MATCHER) in (
            LEGACY_MATCHER,
            HUD_MATCHER,
            TITANET_MATCHER,
        )

    @property
    def hud_linked(self):
        if self._read("hud-owner") is None:
            return False
        try:
            loaded = self._profile()
            return bool(self.profile.hud_key(loaded)) and self.profile_compatible(loaded)
        except (InvalidToken, ValueError, TypeError, OSError):
            return False

    @property
    def identity(self):
        blob = self._read("hud-owner")
        if blob is not None:
            hud = self._read("hud-device") or b""
            assist = self._read("assist-audio") or b""
            return "audio:" + hashlib.sha256(blob + hud + assist).hexdigest()
        return None

    def invite(self, assist=False):
        if not self.verifier.ready:
            raise ValueError("Faltan los modelos. Reconstruya neo-core con NEO_OWNER_AUDIO=1.")
        if assist:
            if not self.identity or self._read("assist-audio") is not None:
                raise ValueError("Registre primero su voz en NEO o revoque el adaptador antiguo.")
            name = "assist-audio"
        else:
            if self.identity and self.profile.hud_key(self._profile()):
                raise ValueError("Ya hay un navegador vinculado. Use --revoke-hud para cambiarlo.")
            name = "hud-invitation"
        path = self.store._file(name)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        key = secrets.token_bytes(32)
        _write(path, key)
        return base64.urlsafe_b64encode(key).decode()

    def revoke_hud(self):
        self.profile.separate()
        for name in ("hud-invitation", "hud-device"):
            self.store._file(name).unlink(missing_ok=True)
        self.stage = None

    def revoke(self, assist=False, *, keep_assist=False):
        names = [] if keep_assist else ["assist-audio"]
        if not assist:
            names.extend(["hud-invitation", "hud-device", "hud-owner", "hud-wrap"])
        for name in names:
            self.store._file(name).unlink(missing_ok=True)
        self.stage = None

    def _invitation(self):
        path = self.store._file("hud-invitation")
        if not 0 <= time.time() - path.stat().st_mtime < INVITATION_TTL:
            raise ValueError("Expired invitation")
        return path.read_bytes()

    def _profile(self):
        return self.profile.load()

    def _pending(self, gate: Approvals, origin: Origin):
        gate._expire()
        return next((p for p in gate.pending.values() if p.origin == origin and p.challenge), None)

    @staticmethod
    def _pcm(req):
        value = decode(req["pcm"])
        if len(value) > MAX_BYTES or len(value) % 2 or len(value) < RATE * 2 * 3:
            raise Retry("Necesito una lectura completa de entre tres y doce segundos.")
        return value

    def _next_reading(self):
        stage = self.stage
        code = challenge()
        while code in stage["used"]:
            code = challenge()
        stage["used"].add(code)
        stage["code"] = code
        return self._progress()

    def _progress(self):
        stage = self.stage
        if stage["relink"]:
            return {"relink": True, "phrase": phrase(stage["code"]), "code": stage["code"]}
        if stage.get("restart_required"):
            return {"restart_required": True}
        code = stage["code"]
        return {
            "reading": stage.get("repair", len(stage["samples"])) + 1,
            "repair": "repair" in stage,
            "phrase": phrase(code),
            "code": code,
        }

    async def _enroll(self, req, origin, invite):
        enrollment = req.get("enrollment")
        if enrollment is not None and (not isinstance(enrollment, str) or len(enrollment) != 32):
            raise ValueError("Invalid enrollment ID")
        if req["action"] == "start":
            transport = secret(req["transport"])
            if transport == invite:
                raise ValueError("Separate keys required")
            self.stage = {
                "relink": self.identity,
                "transport": transport,
                "origin": origin,
                "enrollment": enrollment,
                "invite": invite,
                "samples": [],
                "used": set(),
            }
            return self._next_reading()
        stage = self.stage
        if (
            not stage
            or stage["origin"] != origin
            or stage["enrollment"] != enrollment
            or stage["invite"] != invite
        ):
            raise ValueError("Invalid enrollment")
        # A dropped response must never cause the browser to resubmit audio.
        # Legacy clients can still enroll, but cannot resume an unidentified session.
        if req["action"] == "progress" and enrollment:
            return self._progress()
        if req["action"] == "sample" and stage.get("restart_required"):
            return self._progress()
        if req["action"] != "sample" or stage["code"] != req["code"]:
            raise ValueError("Invalid reading")
        if stage["relink"]:
            # One challenge per console invitation. A new start cannot reset its budget.
            if stage["relink"] != self.identity:
                raise ValueError("Voice profile changed")
            try:
                sample = await asyncio.to_thread(self.verifier.extract, self._pcm(req), req["code"])
                self._match(sample, self._profile(), hud=True)
            except Retry as exc:
                if self._invitation() == invite:
                    self.store._file("hud-invitation").unlink()
                self.stage = None
                raise Retry("No pude verificar su voz. Genere otro código en la consola.") from exc
            if self.identity != stage["relink"] or self.hud_linked or self._invitation() != invite:
                raise ValueError("Voice profile changed")
            self.store._file("hud-invitation").unlink()
            self.stage = None
            self.profile.bind(stage["transport"])
            return {"paired": True}
        sample = await asyncio.to_thread(self.verifier.extract, self._pcm(req), stage["code"])
        if self._invitation() != invite or self.identity or stage is not self.stage:
            raise ValueError("Invitation changed")
        if "repair" in stage:
            trial = stage["samples"].copy()
            trial[stage["repair"]] = sample
            if not consistent_trio(trial):
                raise Retry(
                    "Esta lectura sigue siendo distinta. Conservo las otras dos. "
                    "Repita la misma frase a la distancia inicial o reinicie las cuatro lecturas."
                )
            stage["samples"] = trial
            del stage["repair"]
            return self._next_reading()
        if len(stage["samples"]) < 3:
            stage["samples"].append(sample)
            return self._next_reading()
        if not matches_centroid(sample, stage["samples"]):
            # A failed check can flag a bad reference, but never becomes one itself.
            index = isolated_reference(sample, stage["samples"])
            if index is not None:
                stage["repair"] = index
                return self._next_reading()
            if not consistent_trio(stage["samples"]):
                # Another fourth reading alone cannot make these references consistent.
                stage["restart_required"] = True
                return self._progress()
            raise Retry(
                "La frase es correcta y las tres muestras iniciales son coherentes. "
                "La cuarta no ha coincidido. Conservo las tres muestras. "
                "Repita solo esta frase con su tono habitual."
            )
        self.store._file("hud-invitation").unlink()
        self.profile.save(stage["samples"], stage["transport"])
        self.stage = None
        return {"paired": True}

    @staticmethod
    def _match(sample, profile, *, hud):
        matcher = profile.get("matcher", LEGACY_MATCHER)
        if matcher not in (LEGACY_MATCHER, HUD_MATCHER, TITANET_MATCHER):
            raise Retry("No reconozco el formato del perfil. No he autorizado la operación.")
        samples = profile.get("samples") or []
        if samples and len(sample) != len(samples[0]):
            raise Retry("El motor de voz cambió a TitaNet. Re-registre su voz una sola vez en NEO.")
        compare = matches_centroid if matcher in (HUD_MATCHER, TITANET_MATCHER) and hud else matches
        if not compare(sample, samples):
            valid_rows = [row for row in samples if len(row) == len(sample)]
            sims = [round(math.sumprod(sample, row), 3) for row in valid_rows]
            centroid_score = None
            if len(valid_rows) == 3:
                try:
                    center = unit(
                        [math.fsum(col) for col in zip(*valid_rows, strict=True)],
                        expected_dim=len(sample),
                    )
                    centroid_score = round(math.sumprod(sample, center), 3)
                except Retry:
                    centroid_score = None
            logging.getLogger(__name__).warning(
                "Owner speaker mismatch: matcher=%s hud=%s centroid=%s sims=%s",
                matcher,
                hud,
                centroid_score,
                sims,
            )
            raise Retry(
                "Entendí la frase, pero no pude verificar su voz. No he autorizado la operación."
            )

    def _reply_seconds(self, gate, p, profile):
        deadline = p.expires - max(0, gate.cfg.approval_ttl_seconds - REPLY_WINDOW)
        if (
            p.origin.channel != "web"
            or not p.short_prompt
            or p.tool != "sandbox_run"
            or gate.cfg.sandbox_allow_local_fallback
            or profile.get("matcher") not in (HUD_MATCHER, TITANET_MATCHER)
            or not self.profile_compatible(profile)
            or self.failures.get(p.key)
        ):
            return 0
        args = json.loads(p.arguments)
        if simple_python(args) != (args.get("command"), p.short_prompt):
            return 0
        return max(0, deadline - gate.clock())

    async def _verify(self, gate, origin, req, profile, identity):
        p = self._pending(gate, origin)
        self.failures = {k: n for k, n in self.failures.items() if k in gate.pending}
        if req["action"] == "inspect":
            if not p:
                return {"pending": False}
            seconds = self._reply_seconds(gate, p, profile)
            return {
                "pending": True,
                "request_id": p.request_id,
                "short_reply": bool(seconds),
                "reply_seconds": seconds,
                "digest": p.digest(),
                "label": p.label,
                # Only arithmetic has a complete human-readable summary. A literal
                # print must still show the exact text the owner is authorizing.
                "summary": p.short_prompt if p.short_prompt.startswith("calcular ") else "",
                "phrase": phrase(p.challenge),
                "attempts": max(0, 3 - self.failures.get(p.key, 0)),
                "seconds": max(0, int(p.expires - gate.clock())),
            }
        brief = req["action"] == "reply"
        if (not brief and req["action"] != "verify") or not p or req.get("digest") != p.digest():
            raise ValueError("Stale proposal")
        if brief and not self._reply_seconds(gate, p, profile):
            raise Retry("La respuesta breve no está disponible. Lea la frase del panel.")
        if self.failures.get(p.key, 0) >= 3:
            raise Retry(
                "Se agotaron los intentos de voz. La solicitud sigue disponible en Android."
            )
        self.failures[p.key] = self.failures.get(p.key, 0) + 1
        accept = True
        if brief:
            pcm = decode(req["pcm"])
            self._claim_pcm(pcm, max_bytes=RATE * 2 * 9)
            sample = await asyncio.to_thread(self.verifier.reply, pcm)
            if gate.clock() >= p.expires - gate.cfg.approval_ttl_seconds + REPLY_WINDOW:
                raise Retry("Ha terminado el plazo de la respuesta breve.")
            accept = sample is not None
        else:
            sample = await asyncio.to_thread(self.verifier.extract, self._pcm(req), p.challenge)
        if accept:
            self._match(sample, profile, hud=origin.channel == "web")
        if self.identity != identity or self._pending(gate, origin) is not p:
            raise Retry("Solicitud cerrada durante la lectura. Consulte el resultado en NEO.")
        return p, accept

    def _claim_pcm(self, pcm: bytes, *, max_bytes: int = MAX_BYTES) -> None:
        if not RATE <= len(pcm) <= max_bytes or len(pcm) % 2:
            raise Retry("Duración de la respuesta no válida.")
        # Only exact byte duplicates. Acoustic replays are bounded via nonce + prompt binding.
        fingerprint = hashlib.sha256(pcm).digest()
        if fingerprint in self.recent_replies:
            raise Retry("Ya recibí ese audio.")
        if len(self.recent_replies) >= 128:
            self.recent_replies.pop(next(iter(self.recent_replies)))
        self.recent_replies[fingerprint] = None

    @staticmethod
    def _decrypt_request(key: bytes, packet: bytes, session: str) -> tuple[AESGCM, dict]:
        cipher = AESGCM(key)
        req = json.loads(cipher.decrypt(packet[:12], packet[12:], REQUEST))
        if (
            not isinstance(req, dict)
            or not isinstance(req.get("nonce"), str)
            or len(req["nonce"]) != 32
        ):
            raise ValueError("Invalid request")
        if req["session"] != session:
            raise ValueError("Wrong session")
        return cipher, req

    async def authorize_turn(
        self, origin: Origin, packet: bytes, prompt_text: str
    ) -> BiometricTurn:
        """Verify an encrypted HUD command PCM against the enrolled TitaNet speaker profile."""
        if (
            origin.channel != "web"
            or not origin.device
            or not self.verifier.ready
            or not self.hud_linked
            or not self.profile_compatible()
            or not 30 <= len(packet) <= MAX_CMD_PACKET
        ):
            return BiometricTurn(verified=False, attempted=True, reason="unavailable")
        async with self.lock:
            identity = self.identity
            if not identity:
                return BiometricTurn(verified=False, attempted=True, reason="no_profile")
            try:
                profile = self._profile()
                key = self.profile.hud_key(profile)
                if not key:
                    return BiometricTurn(verified=False, attempted=True, reason="missing_key")
                _, req = self._decrypt_request(key, packet, origin.session)
                if req.get("action") != "command":
                    return BiometricTurn(verified=False, attempted=True, reason="invalid_action")
                nonce = req["nonce"]
                if nonce in self.recent_nonces:
                    return BiometricTurn(verified=False, attempted=True, reason="replayed_nonce")
                if len(self.recent_nonces) >= 256:
                    self.recent_nonces.pop(next(iter(self.recent_nonces)))
                self.recent_nonces[nonce] = None
                expected_hash = hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()
                if req.get("prompt_sha256") != expected_hash:
                    return BiometricTurn(verified=False, attempted=True, reason="prompt_mismatch")
                pcm = decode(req["pcm"])
                self._claim_pcm(pcm, max_bytes=MAX_COMMAND_BYTES)
                sample, heard = await asyncio.to_thread(self.verifier.command, pcm, prompt_text)
                self._match(sample, profile, hud=True)
                if self.identity != identity:
                    return BiometricTurn(verified=False, attempted=True, reason="profile_changed")
                logging.getLogger(__name__).warning(
                    "Biometric command turn verified: session=%s words=%d",
                    origin.session,
                    len(heard.split()),
                )
                return BiometricTurn(
                    verified=True,
                    attempted=True,
                    identity=identity,
                    prompt=prompt_text,
                    heard=heard,
                    device=origin.device,
                )
            except (InvalidToken, Retry, ValueError, TypeError, KeyError) as exc:
                reason = str(exc) if isinstance(exc, Retry) else "biometric_rejected"
                logging.getLogger(__name__).warning(
                    "Biometric command fallback to 2FA (%s): %s", origin.session, reason
                )
                return BiometricTurn(verified=False, attempted=True, reason=reason)

    async def exchange(
        self,
        packet: bytes,
        gate: Approvals,
        origin: Origin,
        *,
        pairing=False,
        feedback: Callable[..., Awaitable[str | None]] | None = None,
    ) -> bytes:
        if not self.verifier.ready or not 30 <= len(packet) <= MAX_PACKET:
            raise ValueError("Audio unavailable")
        assist = origin.channel == "ha_assist"
        if assist and (
            pairing or origin.device != "assist" or not gate.cfg.assist_api_token.strip()
        ):
            raise ValueError("Assist is not authenticated")
        async with self.lock:
            identity = self.identity
            if pairing:
                if origin.channel != "web" or (identity and self.profile.hud_key(self._profile())):
                    raise ValueError("Cannot enroll")
                key = self._invitation()
            else:
                if not identity:
                    raise ValueError("No profile")
                profile = self._profile()
                key = self._read("assist-audio") if assist else self.profile.hud_key(profile)
                if not key:
                    raise ValueError("Missing adapter key")
            cipher, req = self._decrypt_request(key, packet, origin.session)
            try:
                out = (
                    await self._enroll(req, origin, key)
                    if pairing
                    else await self._verify(gate, origin, req, profile, identity)
                )
            except Retry as exc:
                out = {"retry": str(exc)}
                if not pairing and not assist and req.get("action") in ("reply", "verify"):
                    pending = self._pending(gate, origin)
                    if pending and req.get("digest") == pending.digest():
                        out["attempts"] = max(0, 3 - self.failures.get(pending.key, 0))
        if not isinstance(out, dict):
            # Leave the inference lock before execution. The gate consumes the ticket before I/O.
            proposal, accept = out
            method = "Assist · voz" if assist else "Panel PC · voz"
            if req["action"] == "reply":
                method += " breve" if accept else " · cancelación"
            result = await gate.on_device(proposal.key, proposal.challenge, accept, method=method)
            out = {"settled": True, "message": result.message}
            speak_mode = str(req.get("speak_mode") or "").strip().lower()
            wants_browser = (req.get("speak") is True) or (speak_mode in {"browser", "both"})
            wants_speaker = speak_mode in {"speaker", "both"}
            if (
                feedback
                and req["action"] in ("reply", "verify")
                and (wants_browser or wants_speaker)
                and result.method == method
                and result.executed == "sandbox_run"
            ):
                out["audio_url"] = await feedback(
                    result.spoken or "Revise el resultado de la prueba en el panel, señor.",
                    browser=wants_browser,
                    speaker=wants_speaker,
                )
        iv = secrets.token_bytes(12)
        return iv + cipher.encrypt(
            iv, json.dumps({**out, "nonce": req["nonce"]}).encode(), RESPONSE
        )


def main():
    parser = argparse.ArgumentParser(description="Voz del propietario en el servidor doméstico")
    parser.add_argument("--if-needed", action="store_true", help="Conserve un perfil existente.")
    parser.add_argument("--revoke", action="store_true")
    parser.add_argument("--revoke-hud", action="store_true", help="Desvincule solo el navegador.")
    parser.add_argument(
        "--assist", action="store_true", help="Solo el adaptador de audio de Assist"
    )
    args = parser.parse_args()
    owner = OwnerAudio(Settings())
    if args.revoke_hud:
        if args.revoke or args.assist or args.if_needed:
            parser.error("Use --revoke-hud sin otras opciones.")
        owner.revoke_hud()
        print("Navegador desvinculado. Se conservan el perfil de NEO, Assist y Android.")
        return
    if args.if_needed and not args.assist:
        owner.profile.separate()
        if owner.identity and not owner.profile_compatible():
            print(
                "El motor de voz cambió a NVIDIA TitaNet. "
                "Android y Assist se conservan; registre su voz en 4 lecturas."
            )
            owner.revoke(assist=False, keep_assist=True)
    if args.if_needed and (owner._read("assist-audio") if args.assist else owner.hud_linked):
        print("El dispositivo ya está vinculado. Se conserva el perfil de voz de NEO.")
        return
    if args.revoke:
        owner.revoke(args.assist)
        print("Vínculo de audio revocado. Android se conserva.")
        return
    try:
        code = owner.invite(args.assist)
    except ValueError as exc:
        parser.error(str(exc))
    print(
        "Clave privada del adaptador de Assist."
        if args.assist
        else "Código de alta de voz del panel, válido 10 minutos. No lo pegue en el chat."
    )
    print(code)


if __name__ == "__main__":
    main()
