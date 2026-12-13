"""Local console provisioning. No HTTP method can create a pairing invitation."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import time
from pathlib import Path
from typing import TYPE_CHECKING

from cryptography.fernet import Fernet

from neo_core.config import Settings

if TYPE_CHECKING:
    from neo_core.core.approvals import Approvals

INVITATION_TTL = 600


def _write(path: Path, data: bytes) -> None:
    tmp = path.with_name(secrets.token_hex(16) + ".tmp")
    with os.fdopen(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as file:
        file.write(data)
    tmp.replace(path)


class OwnerDevice:
    """One trusted PC. Keep the key and pending invitation outside the agent workspace."""

    def __init__(self, cfg: Settings):
        base = cfg.owner_voice_dir or cfg.lab_secrets_dir
        self.root = Path(base).resolve() / "voice-owner" if base else None
        if self.root and self.root.is_relative_to(Path(cfg.workspace_root).resolve()):
            raise ValueError("Owner keys must reside outside the shared workspace.")

    def _file(self, name: str) -> Path:
        if not self.root:
            raise ValueError("Configure NEO_OWNER_VOICE_DIR outside the workspace.")
        return self.root / name

    def invite(self) -> str:
        path = self._file("pairing")
        if self._file("device").exists():
            raise ValueError("Ya hay un PC vinculado. Para sustituirlo, revoque el anterior.")
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        secret = Fernet.generate_key()
        _write(path, secret)
        return secret.decode()

    def revoke(self) -> None:
        self._file("pairing").unlink(missing_ok=True)
        self._file("device").unlink(missing_ok=True)

    @property
    def identity(self) -> str | None:
        if not self.root:
            return None
        try:
            secret = self._file("device").read_bytes()
        except FileNotFoundError:
            return None
        Fernet(secret)
        return "pc:" + hashlib.sha256(secret).hexdigest()

    def _decode(self, token: str):
        claim = self.identity is None
        path = self._file("pairing" if claim else "device")
        if claim and not 0 <= time.time() - path.stat().st_mtime < INVITATION_TTL:
            raise ValueError("Expired pairing")
        cipher = Fernet(path.read_bytes())
        payload = json.loads(cipher.decrypt(token.encode()))
        if (
            not isinstance(payload, dict)
            or payload.get("type") != "request"
            or not isinstance(payload.get("nonce"), str)
            or len(payload["nonce"]) != 32
        ):
            raise ValueError("Malformed envelope")
        return cipher, payload, claim

    async def exchange(self, token: str, approvals: Approvals) -> str:
        # Authentication and claim are synchronous, prior to the first yield.
        cipher, req, claim = self._decode(token)
        action = req.get("action")
        if claim:
            if action != "pair":
                raise ValueError("Pair first")
            new = req["device"].encode()
            Fernet(new)
            if len(new) != 44:
                raise ValueError("Invalid key")
            _write(self._file("device"), new)
            self._file("pairing").unlink(missing_ok=True)
            out = {"paired": True}
        elif action == "poll":
            out = {"pending": approvals.voice_requests()}
        elif action in {"approve", "decline"}:
            decision = await approvals.on_device(
                req["ticket"], req["challenge"], action == "approve"
            )
            out = {"message": decision.message}
        else:
            raise ValueError("Unexpected action")
        packet = {"type": "response", "nonce": req["nonce"], **out}
        return cipher.encrypt(json.dumps(packet).encode()).decode()


def main() -> None:
    parser = argparse.ArgumentParser(description="Vincular el PC personal de NEO")
    parser.add_argument("--revoke", action="store_true")
    args = parser.parse_args()
    device = OwnerDevice(Settings())
    if args.revoke:
        device.revoke()
        print("Vínculo revocado. Se vuelve a la política anterior para nuevas peticiones.")
        return
    try:
        code = device.invite()
    except ValueError as exc:
        parser.error(str(exc))
    print("Código de un solo uso, válido 10 minutos. Péguelo solo en NEO Voz de su PC.")
    print(code)


if __name__ == "__main__":
    main()
