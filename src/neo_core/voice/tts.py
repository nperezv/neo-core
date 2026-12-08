"""Neural TTS synthesis via edge-tts, bounded clip storage, and HA speaker casting."""

import re
import uuid
from collections import OrderedDict
from typing import Protocol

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


class Synthesizer(Protocol):
    """Protocol for async MP3 speech synthesis."""

    async def synthesize_mp3(self, text: str) -> bytes: ...


class SpeakerPlayer(Protocol):
    """Protocol for Home Assistant media_player playback."""

    async def play_audio_url(self, entity_id: str, url: str) -> None: ...


class EdgeTTSEngine:
    """Async Edge-TTS synthesizer producing MP3 audio without requiring a GPU."""

    def __init__(self, voice: str = "es-ES-AlvaroNeural", rate: str = "+0%") -> None:
        self.voice = voice
        self.rate = rate

    async def synthesize_mp3(self, text: str) -> bytes:
        """Synthesize spoken MP3 bytes from text after stripping Markdown clutter."""
        spoken = clean_text_for_speech(text)
        if not spoken:
            return b""
        communicate = edge_tts.Communicate(spoken, voice=self.voice, rate=self.rate)
        audio = bytearray()
        async for chunk in communicate.stream():
            if chunk.get("type") == "audio":
                audio.extend(chunk["data"])
        return bytes(audio)


class AudioClipStore:
    """Bounded in-memory MP3 cache so browsers and Google Cast devices can stream clips."""

    def __init__(self, max_clips: int = 64) -> None:
        self._max_clips = max_clips
        self._clips: OrderedDict[str, bytes] = OrderedDict()

    def put(self, mp3_bytes: bytes) -> str:
        """Store an MP3 payload and return its unique clip identifier."""
        clip_id = uuid.uuid4().hex
        self._clips[clip_id] = mp3_bytes
        while len(self._clips) > self._max_clips:
            self._clips.popitem(last=False)
        return clip_id

    def get(self, clip_id: str) -> bytes | None:
        """Return stored MP3 bytes by clip ID, or None if evicted/missing."""
        return self._clips.get(clip_id)


class VoiceBroadcaster:
    """Synthesizes speech clips and optionally casts them to a Home Assistant media_player."""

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

    async def render_clip_url(self, text: str) -> str | None:
        """Generate an MP3 clip and return its relative stream URL, or None if disabled/empty."""
        if not self._settings.tts_enabled:
            return None
        audio = await self._synthesizer.synthesize_mp3(text)
        if not audio:
            return None
        clip_id = self._clips.put(audio)
        return f"/v1/voice/clips/{clip_id}.mp3"

    async def speak_on_house_speaker(
        self, text: str, *, media_player: str = ""
    ) -> dict[str, object]:
        """Render speech clip and cast it via Home Assistant to the target media_player."""
        target = (media_player or self._settings.ha_media_player).strip()
        if self._ha is None or not target:
            return {
                "ok": False,
                "reason": "Missing Home Assistant client or NEO_HA_MEDIA_PLAYER entity.",
            }

        rel_url = await self.render_clip_url(text)
        if not rel_url:
            return {"ok": False, "reason": "TTS is disabled or produced empty audio."}

        full_url = f"{self._settings.public_base_url.rstrip('/')}{rel_url}"
        await self._ha.play_audio_url(target, full_url)
        return {"ok": True, "entity_id": target, "audio_url": full_url}
