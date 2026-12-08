"""Neural TTS synthesis via edge-tts, bounded LRU clip store, and parallel HA speaker cast."""

from __future__ import annotations

import asyncio
import hashlib
import re
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

import aiohttp
import edge_tts

from neo_core.config import Settings

_CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
_INLINE_MD_RE = re.compile(r"[`*_#>~]+")


def clean_text_for_speech(text: str) -> str:
    """Strip Markdown code blocks and formatting symbols so speech sounds natural."""
    cleaned = _CODE_BLOCK_RE.sub(" He dejado el código en pantalla. ", text)
    cleaned = _INLINE_MD_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:2000]


def _ignore_unretrieved_exception(task: asyncio.Task[Any]) -> None:
    """Mark task exceptions retrieved so cancelled callers don't trigger GC warnings."""
    if not task.cancelled():
        task.exception()


class Synthesizer(Protocol):
    """Protocol for async MP3 speech synthesis."""

    async def synthesize_mp3(self, text: str) -> bytes: ...


class SpeakerPlayer(Protocol):
    """Protocol for Home Assistant media_player playback."""

    async def play_audio_url(self, entity_id: str, url: str) -> None: ...


class EdgeTTSEngine:
    """Async Edge-TTS synthesizer reusing persistent TLS/DNS connections."""

    def __init__(self, voice: str = "es-ES-AlvaroNeural", rate: str = "+0%") -> None:
        self.voice = voice
        self.rate = rate
        self._connector: aiohttp.TCPConnector | None = None

    def _get_connector(self) -> aiohttp.TCPConnector:
        if self._connector is None or self._connector.closed:
            self._connector = aiohttp.TCPConnector(
                ttl_dns_cache=300,
                keepalive_timeout=60,
                limit=8,
            )
        return self._connector

    async def synthesize_mp3(self, text: str) -> bytes:
        """Synthesize spoken MP3 bytes from text after stripping Markdown clutter."""
        spoken = clean_text_for_speech(text)
        if not spoken:
            return b""
        communicate = edge_tts.Communicate(
            spoken,
            voice=self.voice,
            rate=self.rate,
            connector=self._get_connector(),
        )
        audio = bytearray()
        async for chunk in communicate.stream():
            if chunk.get("type") == "audio":
                audio.extend(chunk["data"])
        return bytes(audio)

    async def close(self) -> None:
        """Close the underlying aiohttp TCP/TLS connector pool."""
        if self._connector is not None and not self._connector.closed:
            await self._connector.close()
            self._connector = None


class AudioClipStore:
    """Bounded in-memory LRU MP3 cache with in-flight synthesis deduplication."""

    def __init__(self, max_clips: int = 128) -> None:
        self._max_clips = max_clips
        self._clips: OrderedDict[str, bytes] = OrderedDict()
        self._pending: dict[str, asyncio.Task[bytes]] = {}

    def put(self, mp3_bytes: bytes, *, clip_id: str | None = None) -> str:
        """Store an MP3 payload under a given or random clip ID using LRU eviction."""
        key = clip_id or uuid.uuid4().hex
        self._clips[key] = mp3_bytes
        self._clips.move_to_end(key)
        while len(self._clips) > self._max_clips:
            self._clips.popitem(last=False)
        return key

    def get(self, clip_id: str) -> bytes | None:
        """Return cached MP3 bytes by clip ID and refresh LRU recency, or None."""
        audio = self._clips.get(clip_id)
        if audio is not None:
            self._clips.move_to_end(clip_id)
        return audio

    def start_or_get(
        self,
        clip_id: str,
        synth_factory: Callable[[], Awaitable[bytes]],
    ) -> tuple[asyncio.Task[bytes] | None, bool]:
        """Return (None, True) on cache hit or (in_flight_task, False) otherwise."""
        if self.get(clip_id) is not None:
            return None, True
        existing = self._pending.get(clip_id)
        if existing is not None:
            return existing, False

        async def _run() -> bytes:
            try:
                mp3 = await synth_factory()
                if mp3:
                    self.put(mp3, clip_id=clip_id)
                return mp3
            finally:
                self._pending.pop(clip_id, None)

        task = asyncio.create_task(_run(), name=f"tts-{clip_id[:8]}")
        task.add_done_callback(_ignore_unretrieved_exception)
        self._pending[clip_id] = task
        return task, False

    async def get_or_wait(self, clip_id: str) -> bytes | None:
        """Return cached MP3 bytes, awaiting an active synthesis task if still running."""
        cached = self.get(clip_id)
        if cached is not None:
            return cached
        pending = self._pending.get(clip_id)
        if pending is None:
            return None
        mp3 = await asyncio.shield(pending)
        return mp3 or None

    def cancel_pending(self) -> None:
        """Cancel all active synthesis tasks during shutdown."""
        for task in list(self._pending.values()):
            task.cancel()
        self._pending.clear()


class VoiceBroadcaster:
    """Synthesizes speech clips (with LRU caching) and casts them concurrently via HA."""

    def __init__(
        self,
        settings: Settings,
        synthesizer: Synthesizer,
        clip_store: AudioClipStore,
        ha: SpeakerPlayer | None = None,
    ) -> None:
        self._settings = settings
        self._synthesizer = synthesizer
        self._clips = clip_store
        self._ha = ha

    def clip_id_for(self, text: str) -> str | None:
        """Compute deterministic cache key for voice, rate, and speech-cleaned text."""
        if not self._settings.tts_enabled:
            return None
        spoken = clean_text_for_speech(text)
        if not spoken:
            return None
        signature = f"{self._settings.tts_voice}|{self._settings.tts_rate}|{spoken}"
        return hashlib.sha256(signature.encode("utf-8")).hexdigest()[:24]

    def public_clip_url(self, clip_id: str) -> str:
        """Build full LAN-accessible MP3 URL for a clip identifier."""
        return f"{self._settings.public_base_url.rstrip('/')}/v1/voice/clips/{clip_id}.mp3"

    def prepare_clip(self, text: str) -> tuple[str | None, asyncio.Task[bytes] | None, bool]:
        """Start background synthesis if not cached and return (clip_id, task, cached)."""
        clip_id = self.clip_id_for(text)
        if clip_id is None:
            return None, None, False
        task, cached = self._clips.start_or_get(
            clip_id, lambda: self._synthesizer.synthesize_mp3(text)
        )
        return clip_id, task, cached

    async def synthesize_cached(self, text: str) -> bytes:
        """Synthesize or retrieve cached MP3 bytes for direct streaming endpoints."""
        clip_id, task, _ = self.prepare_clip(text)
        if clip_id is None:
            return b""
        if task is not None:
            return await asyncio.shield(task)
        return self._clips.get(clip_id) or b""

    async def render_clip_url(self, text: str, *, wait: bool = True) -> str | None:
        """Prepare an MP3 clip (optionally awaiting completion) and return its path URL."""
        clip_id, task, _ = self.prepare_clip(text)
        if clip_id is None:
            return None
        if wait and task is not None:
            mp3 = await asyncio.shield(task)
            if not mp3:
                return None
        return f"/v1/voice/clips/{clip_id}.mp3"

    async def speak_on_house_speaker(
        self, text: str, *, media_player: str = ""
    ) -> dict[str, object]:
        """Synthesize audio in parallel with waking up HA Cast so playback starts faster."""
        target = (media_player or self._settings.ha_media_player).strip()
        if self._ha is None or not target:
            return {
                "ok": False,
                "reason": "Missing Home Assistant client or NEO_HA_MEDIA_PLAYER entity.",
            }

        clip_id, task, cached = self.prepare_clip(text)
        if clip_id is None:
            return {"ok": False, "reason": "TTS is disabled or produced empty text."}

        full_url = self.public_clip_url(clip_id)
        if task is not None:
            mp3_bytes, _ = await asyncio.gather(
                asyncio.shield(task),
                self._ha.play_audio_url(target, full_url),
            )
            if not mp3_bytes:
                return {"ok": False, "reason": "TTS produced empty audio."}
        else:
            await self._ha.play_audio_url(target, full_url)

        return {
            "ok": True,
            "entity_id": target,
            "audio_url": full_url,
            "cached": cached,
        }
