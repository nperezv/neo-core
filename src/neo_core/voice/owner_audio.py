"""Encrypted, device-bound audio. No transcripts or model arguments can enter this route."""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import secrets
import time
from typing import TYPE_CHECKING

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from neo_core.config import Settings
from neo_core.voice.pair import INVITATION_TTL, OwnerDevice, _write
from neo_core.voice.verifier import (
    HUD_MATCHER,
    LEGACY_MATCHER,
    MAX_BYTES,
    RATE,
    Retry,
    Verifier,
    challenge,
    consistent_trio,
    isolated_reference,
    matches,
    matches_centroid,
    phrase,
)

if TYPE_CHECKING:
    from neo_core.core.approvals import Approvals, Origin

MAX_PACKET = MAX_BYTES * 4 // 3 + 4096
REQUEST = b"neo.owner.pcm.1.request"
RESPONSE = b"neo.owner.pcm.1.response"


def decode(text: str) -> bytes:
    if not isinstance(text, str):
        raise ValueError("Invalid encoding")
    return base64.b64decode(text.encode("ascii"), altchars=b"-_", validate=True)


def secret(text: str):
    key = decode(text)
    if len(key) != 32:
        raise ValueError("Invalid key")
    return key


class OwnerAudio:
    """One trusted browser and one optional Assist bridge, with separate transport keys."""

    def __init__(self, cfg: Settings):
        self.store = OwnerDevice(cfg)
        self.verifier = Verifier(cfg.owner_audio_models)
        self.lock = asyncio.Lock()
        self.stage = None
        self.failures: dict[str, int] = {}

    def _read(self, name):
        if self.store.root:
            try:
                return self.store._file(name).read_bytes()
            except FileNotFoundError:
                pass
        return None

    @property
    def identity(self):
        blob = self._read("hud-owner")
        if blob is not None:
            return "audio:" + hashlib.sha256(blob + (self._read("assist-audio") or b"")).hexdigest()
        return None

    def invite(self, assist=False):
        if not self.verifier.ready:
            raise ValueError("Faltan los modelos. Reconstruya neo-core con NEO_OWNER_AUDIO=1.")
        if assist:
            if not self.identity or self._read("assist-audio") is not None:
                raise ValueError("Vincule primero el panel o revoque el adaptador antiguo.")
            name = "assist-audio"
        else:
            if self.identity:
                raise ValueError("Ya hay un perfil de voz del panel. Revóquelo para sustituirlo.")
            name = "hud-invitation"
        path = self.store._file(name)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        key = secrets.token_bytes(32)
        _write(path, key)
        return base64.urlsafe_b64encode(key).decode()

    def revoke(self, assist=False):
        names = ["assist-audio"]
        if not assist:
            names.extend(["hud-invitation", "hud-owner", "hud-wrap"])
        for name in names:
            self.store._file(name).unlink(missing_ok=True)
        self.stage = None

    def _invitation(self):
        path = self.store._file("hud-invitation")
        if not 0 <= time.time() - path.stat().st_mtime < INVITATION_TTL:
            raise ValueError("Expired invitation")
        return path.read_bytes()

    def _profile(self):
        return json.loads(Fernet(self._read("hud-wrap")).decrypt(self._read("hud-owner")))

    def _pending(self, gate: Approvals, origin: Origin):
        gate._expire()
        return next((p for p in gate.pending.values() if p.origin == origin and p.challenge), None)

    @staticmethod
    def _pcm(req):
        value = decode(req["pcm"])
        if len(value) > MAX_BYTES or len(value) % 2 or len(value) < RATE * 2 * 4:
            raise Retry("Necesito una lectura completa de entre cuatro y doce segundos.")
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
        wrap = Fernet.generate_key()
        profile = {
            "matcher": HUD_MATCHER,
            "samples": stage["samples"],
            "key": base64.b64encode(stage["transport"]).decode(),
        }
        self.store._file("hud-invitation").unlink()
        _write(self.store._file("hud-wrap"), wrap)
        _write(self.store._file("hud-owner"), Fernet(wrap).encrypt(json.dumps(profile).encode()))
        self.stage = None
        return {"paired": True}

    async def _verify(self, gate, origin, req, profile, identity):
        p = self._pending(gate, origin)
        self.failures = {k: n for k, n in self.failures.items() if k in gate.pending}
        if req["action"] == "inspect":
            if not p:
                return {"pending": False}
            return {
                "pending": True,
                "digest": p.digest(),
                "label": p.label,
                "phrase": phrase(p.challenge),
                "attempts": max(0, 3 - self.failures.get(p.key, 0)),
                "seconds": max(0, int(p.expires - gate.clock())),
            }
        if req["action"] != "verify" or not p or req.get("digest") != p.digest():
            raise ValueError("Stale proposal")
        if self.failures.get(p.key, 0) >= 3:
            raise Retry(
                "Se agotaron los intentos de voz. La solicitud sigue disponible en Android."
            )
        self.failures[p.key] = self.failures.get(p.key, 0) + 1
        sample = await asyncio.to_thread(self.verifier.extract, self._pcm(req), p.challenge)
        matcher = profile.get("matcher", LEGACY_MATCHER)
        if matcher not in (LEGACY_MATCHER, HUD_MATCHER):
            raise Retry("No reconozco el formato del perfil. No he autorizado la operación.")
        compare = (
            matches_centroid if matcher == HUD_MATCHER and origin.channel == "web" else matches
        )
        if not compare(sample, profile["samples"]):
            raise Retry("La voz no coincide lo suficiente. No he autorizado la operación.")
        if self.identity != identity or self._pending(gate, origin) is not p:
            raise Retry("Solicitud cerrada durante la lectura. Consulte el resultado en NEO.")
        return p

    async def exchange(
        self, packet: bytes, gate: Approvals, origin: Origin, *, pairing=False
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
                if identity or origin.channel != "web":
                    raise ValueError("Cannot enroll")
                key = self._invitation()
            else:
                if not identity:
                    raise ValueError("No profile")
                profile = self._profile()
                key = self._read("assist-audio") if assist else secret(profile["key"])
                if not key:
                    raise ValueError("Missing adapter key")
            cipher = AESGCM(key)
            req = json.loads(cipher.decrypt(packet[:12], packet[12:], REQUEST))
            if (
                not isinstance(req, dict)
                or not isinstance(req.get("nonce"), str)
                or len(req["nonce"]) != 32
            ):
                raise ValueError("Invalid request")
            if req["session"] != origin.session:
                raise ValueError("Wrong session")
            try:
                out = (
                    await self._enroll(req, origin, key)
                    if pairing
                    else await self._verify(gate, origin, req, profile, identity)
                )
            except Retry as exc:
                out = {"retry": str(exc)}
        if not isinstance(out, dict):
            # Leave the inference lock before execution. The gate consumes the ticket before I/O.
            result = await gate.on_device(
                out.key, out.challenge, True, method="Assist · voz" if assist else "Panel PC · voz"
            )
            out = {"settled": True, "message": result.message}
        iv = secrets.token_bytes(12)
        return iv + cipher.encrypt(
            iv, json.dumps({**out, "nonce": req["nonce"]}).encode(), RESPONSE
        )


def main():
    parser = argparse.ArgumentParser(description="Voz del propietario en el servidor doméstico")
    parser.add_argument("--if-needed", action="store_true", help="Conserve un perfil existente.")
    parser.add_argument("--revoke", action="store_true")
    parser.add_argument(
        "--assist", action="store_true", help="Solo el adaptador de audio de Assist"
    )
    args = parser.parse_args()
    owner = OwnerAudio(Settings())
    if args.if_needed and owner.identity:
        print("Ya existe un perfil del HUD. No se ha modificado.")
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
