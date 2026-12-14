"""One Android owner. The encrypted transport alone cannot approve a proposal."""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import secrets
import time
from typing import TYPE_CHECKING

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from neo_core.config import Settings
from neo_core.voice.pair import INVITATION_TTL, OwnerDevice, _write

if TYPE_CHECKING:
    from neo_core.core.approvals import Approvals

REQUEST = b"neo.mobile.v1.request"
RESPONSE = b"neo.mobile.v1.response"


def _b64(value: str) -> bytes:
    return base64.b64decode(value.encode("ascii"), altchars=b"-_", validate=True)


def _pub(value: str) -> ec.EllipticCurvePublicKey:
    key = serialization.load_der_public_key(_b64(value))
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("Expected P-256")
    return key


def _cipher(secret: bytes) -> AESGCM:
    if len(secret) != 32:
        raise ValueError("Expected 256 bits")
    return AESGCM(secret)


class MobileDevice:
    """The CLI and server share a private directory outside the model's workspace."""

    def __init__(self, cfg: Settings):
        self.storage = OwnerDevice(cfg)
        self._changed = asyncio.Event()
        self._watchers = 0
        self.seen: set[str] = set()

    def changed(self):
        self._changed.set()
        self._changed = asyncio.Event()

    async def _poll(self, approvals: Approvals, req: dict, raw: bytes) -> list:
        rows = approvals.voice_requests()
        first = rows[0]["ticket"] if rows else ""
        if first and req.get("seen") == first:
            self.seen.add(first)
            self.seen.intersection_update(approvals.pending)
        # Older clients omit "seen" and receive an immediate snapshot as before.
        if req.get("seen") != first or req.get("watch") is not True:
            return rows
        if self._watchers >= 3:
            raise ValueError("Too many watchers")
        self._watchers += 1
        try:
            timeout = min(23, max(1, rows[0]["ttl"])) if rows else 23
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=timeout)
            except TimeoutError:
                pass
        finally:
            self._watchers -= 1
        if self._record() != raw:
            raise ValueError("Binding changed")
        return approvals.voice_requests()

    def invite(self) -> str:
        path = self.storage._file("mobile-invitation")
        if self.identity:
            raise ValueError("Ya hay un móvil vinculado. Revoque el anterior para sustituirlo.")
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        secret = secrets.token_bytes(32)
        _write(path, secret)
        return base64.urlsafe_b64encode(secret).decode()

    def revoke(self):
        for name in ("mobile-invitation", "mobile.json"):
            self.storage._file(name).unlink(missing_ok=True)

    def _record(self) -> bytes | None:
        if self.storage.root:
            try:
                return self.storage._file("mobile.json").read_bytes()
            except FileNotFoundError:
                pass
        return None

    @property
    def identity(self) -> str | None:
        raw = self._record()
        return "android:" + hashlib.sha256(raw).hexdigest() if raw is not None else None

    def _claim(self, req: dict, invitation: bytes):
        keys = {k: req[k] for k in ("transport", "biometric", "voice")}
        transport = _b64(keys["transport"])
        _cipher(transport)
        bio, voice = _pub(keys["biometric"]), _pub(keys["voice"])
        if bio.public_numbers() == voice.public_numbers() or transport == invitation:
            raise ValueError("Use independent keys")
        proof = "\n".join(("NEO-PAIR-V1", req["nonce"], *keys.values())).encode("ascii")
        bio.verify(_b64(req["proof"]), proof, ec.ECDSA(hashes.SHA256()))
        # Consume the invitation synchronously before writing the permanent binding.
        self.storage._file("mobile-invitation").unlink()
        _write(self.storage._file("mobile.json"), json.dumps(keys, sort_keys=True).encode())

    async def exchange(self, token: str, approvals: Approvals) -> str:
        raw = self._record()
        if raw is None:
            path = self.storage._file("mobile-invitation")
            if not 0 <= time.time() - path.stat().st_mtime < INVITATION_TTL:
                raise ValueError("Expired invitation")
            secret = path.read_bytes()
        else:
            keys = json.loads(raw)
            secret = _b64(keys["transport"])
        cipher = _cipher(secret)
        packet = _b64(token)
        req = json.loads(cipher.decrypt(packet[:12], packet[12:], REQUEST))
        if (
            not isinstance(req, dict)
            or not isinstance(req.get("nonce"), str)
            or len(req["nonce"]) != 32
        ):
            raise ValueError("Invalid request")
        action = req["action"]
        if raw is None:
            if action != "pair":
                raise ValueError("Pair first")
            self._claim(req, secret)
            out = {"paired": True}
        elif action == "poll":
            out = {"pending": await self._poll(approvals, req, raw)}
        elif action in {"approve", "decline"}:
            ticket, challenge = req["ticket"], req["challenge"]
            if action == "approve":
                method = req["method"]
                if method not in ("biometric", "voice"):
                    raise ValueError("Invalid method")
                row = next((r for r in approvals.voice_requests() if r["ticket"] == ticket), None)
                if not row or row["challenge"] != challenge:
                    raise ValueError("Stale proposal")
                proof = "\n".join(("NEO-MOBILE-V1", method, ticket, challenge, row["digest"]))
                _pub(keys[method]).verify(
                    _b64(req["proof"]), proof.encode("ascii"), ec.ECDSA(hashes.SHA256())
                )
            if self._record() != raw:
                raise ValueError("Binding changed")
            decision = await approvals.on_device(
                ticket,
                challenge,
                action == "approve",
                method={"biometric": "Android · biometría", "voice": "Android · voz"}.get(
                    req.get("method"), "Android"
                ),
            )
            out = {"message": decision.message}
        else:
            raise ValueError("Unexpected action")
        iv = secrets.token_bytes(12)
        response = json.dumps({"nonce": req["nonce"], **out}).encode()
        return base64.urlsafe_b64encode(iv + cipher.encrypt(iv, response, RESPONSE)).decode()


def main():
    parser = argparse.ArgumentParser(description="Vincular Android con NEO Mark II")
    parser.add_argument("--revoke", action="store_true")
    args = parser.parse_args()
    device = MobileDevice(Settings())
    if args.revoke:
        device.revoke()
        print("Vínculo del móvil revocado. Se conserva el vínculo del PC si existe.")
        return
    try:
        code = device.invite()
    except ValueError as exc:
        parser.error(str(exc))
    print("Introduzca el código únicamente en NEO para Android. Un uso, caduca en 10 minutos.")
    print(code)


if __name__ == "__main__":
    main()
