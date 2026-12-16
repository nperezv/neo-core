"""Client for a trusted, opt-in Assist audio component, before STT. No ambient capture."""

import asyncio
import base64
import json
import secrets
from collections.abc import AsyncIterable

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from neo_core.voice.owner_audio import REQUEST, RESPONSE
from neo_core.voice.profile import secret
from neo_core.voice.verifier import MAX_BYTES, RATE


class AssistAudioBridge:
    """Supply the same user ID as /v1/chat/completions, never a browser session."""

    def __init__(self, client: httpx.AsyncClient, token: str, audio_key: str, user: str = ""):
        if not token.strip():
            raise ValueError("Dedicated Assist authentication required")
        self.client = client
        self.token = token.strip()
        self.user = user
        self.box = AESGCM(secret(audio_key))

    async def _post(self, action, **kw):
        iv = secrets.token_bytes(12)
        nonce = secrets.token_hex(16)
        body = json.dumps(
            {
                "action": action,
                "nonce": nonce,
                "session": f"ha_assist:{self.user}" if self.user else "ha_assist",
                **kw,
            }
        )
        response = await self.client.post(
            "/v1/approvals/assist-audio",
            params={"user": self.user},
            headers={
                "Authorization": "Bearer " + self.token,
                "Content-Type": "application/octet-stream",
            },
            content=iv + self.box.encrypt(iv, body.encode(), REQUEST),
            follow_redirects=False,
            timeout=120 if action == "verify" else 8,
        )
        response.raise_for_status()
        data = response.content
        result = json.loads(self.box.decrypt(data[:12], data[12:], RESPONSE))
        if result.pop("nonce", None) != nonce:
            raise ValueError("Response belongs to another request")
        return result

    async def inspect(self):
        return await self._post("inspect")

    async def verify(
        self, proposal: dict, chunks: AsyncIterable[bytes], *, rate: int, width: int, channels: int
    ):
        """Pass only the explicit second turn, after presenting the exact proposed operation."""
        if (
            (rate, width, channels) != (RATE, 2, 1)
            or not proposal.get("pending")
            or not proposal.get("attempts")
        ):
            raise ValueError("Need pending challenge and mono PCM16LE at 16 kHz")
        # A phone may have resolved the request while the satellite read the prompt.
        # Do not consume any microphone frames for a stale or unrelated request.
        live = await self.inspect()
        if (
            not live.get("pending")
            or not live.get("attempts")
            or live.get("digest") != proposal.get("digest")
            or not live.get("seconds")
        ):
            raise ValueError("This voice request is no longer available")
        audio = bytearray()
        try:
            async with asyncio.timeout(min(live["seconds"], 13)):
                async for chunk in chunks:
                    if len(audio) + len(chunk) > MAX_BYTES:
                        raise ValueError("Audio too long")
                    audio.extend(chunk)
            return await self._post(
                "verify", digest=live["digest"], pcm=base64.b64encode(audio).decode()
            )
        finally:
            audio.clear()
