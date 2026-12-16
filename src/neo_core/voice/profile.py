"""Server voice references and independently replaceable HUD transport."""

import base64
import json

from cryptography.fernet import Fernet

from neo_core.voice.pair import OwnerDevice, _write
from neo_core.voice.verifier import HUD_MATCHER, TITANET_DIM, TITANET_MATCHER


def decode(text: str) -> bytes:
    if not isinstance(text, str):
        raise ValueError("Invalid encoding")
    return base64.b64decode(text.encode("ascii"), altchars=b"-_", validate=True)


def secret(text: str):
    key = decode(text)
    if len(key) != 32:
        raise ValueError("Invalid key")
    return key


class VoiceProfile:
    def __init__(self, store: OwnerDevice):
        self.store = store

    def read(self, name):
        if self.store.root:
            try:
                return self.store._file(name).read_bytes()
            except FileNotFoundError:
                pass
        return None

    def _cipher(self):
        return Fernet(self.read("hud-wrap"))

    def load(self):
        return json.loads(self._cipher().decrypt(self.read("hud-owner")))

    def bind(self, transport: bytes):
        # A fresh profile gets a fresh wrapping key. An orphaned device file
        # cannot authenticate against a subsequent enrollment.
        _write(self.store._file("hud-device"), self._cipher().encrypt(transport))

    def save(self, samples, transport: bytes):
        matcher = TITANET_MATCHER if samples and len(samples[0]) == TITANET_DIM else HUD_MATCHER
        _write(self.store._file("hud-wrap"), Fernet.generate_key())
        self.bind(transport)
        self._commit({"matcher": matcher, "samples": samples})

    def _commit(self, profile):
        data = self._cipher().encrypt(json.dumps(profile).encode())
        _write(self.store._file("hud-owner"), data)

    def separate(self):
        """Console migration. Commit the profile last, keeping old readers viable until then."""
        if self.read("hud-owner") is None:
            return
        profile = self.load()
        if "key" in profile:
            self.bind(secret(profile.pop("key")))
            self._commit(profile)

    def hud_key(self, profile):
        if "key" in profile:
            return secret(profile["key"])
        key = self.read("hud-device")
        return self._cipher().decrypt(key) if key else None
