"""Neural TTS synthesis via edge-tts, progressive MP3 streaming, LRU cache, and HA Cast."""

from __future__ import annotations

import asyncio
import hashlib
import re
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Protocol
from xml.sax.saxutils import escape

import aiohttp
import edge_tts
import httpx

from neo_core.config import Settings, normalize_tts_pitch, normalize_tts_rate

_CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
_INLINE_MD_RE = re.compile(r"[`*_#>~]+")
_SENTENCE_BREAK_RE = re.compile(r"(?:\.(?=\s)|[!?]+(?=\s)|\n+)")
_CLAUSE_OR_SENTENCE_BREAK_RE = re.compile(r"(?:\.(?=\s)|[,;:](?=\s)|[!?]+(?=\s)|\n+)")
_ABBREV_END_RE = re.compile(
    r"(?:^|\s)(?:Sr|Sra|Dr|Dra|Ing|Ud|Uds|ej|etc|p\.\s?ej)\.$", re.IGNORECASE
)


def strip_id3v2(mp3_bytes: bytes) -> bytes:
    """Strip a leading ID3v2 metadata tag so consecutive MP3 segments join seamlessly."""
    if mp3_bytes.startswith(b"ID3") and len(mp3_bytes) >= 10:
        size = (
            ((mp3_bytes[6] & 0x7F) << 21)
            | ((mp3_bytes[7] & 0x7F) << 14)
            | ((mp3_bytes[8] & 0x7F) << 7)
            | (mp3_bytes[9] & 0x7F)
        )
        offset = 10 + size
        if offset <= len(mp3_bytes):
            return mp3_bytes[offset:]
    return mp3_bytes


def clean_text_for_speech(text: str) -> str:
    """Strip Markdown code blocks and formatting symbols so speech sounds natural."""
    cleaned = _CODE_BLOCK_RE.sub(" He dejado el código en pantalla. ", text)
    cleaned = re.sub(r"([.:!?])\s*\n+\s*•\s*", r"\1 ", cleaned)
    cleaned = re.sub(r"\n+\s*•\s*", ", ", cleaned)
    cleaned = cleaned.replace("•", "")
    cleaned = _INLINE_MD_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:6000]


def split_ready_sentences(
    buffer: str,
    *,
    min_chars: int = 18,
    allow_clause_break: bool = False,
    clause_min_chars: int = 42,
) -> tuple[list[str], str]:
    """Extract complete, speakable segments from a streaming LLM text buffer.

    Avoids splitting inside IPs/decimals (e.g. 10.100.30.106 or 20.5) and tiny
    abbreviations like 'Sr.'. When allow_clause_break is True, a long opening sentence
    also breaks on commas/semicolons/colons once clause_min_chars is reached so speech
    starts much earlier.
    """
    pattern = _CLAUSE_OR_SENTENCE_BREAK_RE if allow_clause_break else _SENTENCE_BREAK_RE
    ready: list[str] = []
    cursor = 0
    for match in pattern.finditer(buffer):
        end_pos = match.end()
        segment = buffer[cursor:end_pos].strip()
        if _ABBREV_END_RE.search(segment):
            continue
        is_clause_punct = segment[-1:] in {",", ";", ":"}
        threshold = clause_min_chars if is_clause_punct else min_chars
        if len(segment) < threshold:
            continue
        ready.append(segment)
        cursor = end_pos
        while cursor < len(buffer) and buffer[cursor].isspace():
            cursor += 1
        if allow_clause_break:
            # Break only on the first clause boundary to keep subsequent prosody natural.
            break
    return ready, buffer[cursor:]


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


class AudioStreamBuffer:
    """Progressive MP3 byte buffer supporting concurrent HTTP streaming while synthesizing."""

    def __init__(self) -> None:
        self._chunks: list[bytes] = []
        self._done: bool = False
        self._error: BaseException | None = None
        self._cond: asyncio.Condition = asyncio.Condition()

    async def append(self, chunk: bytes) -> None:
        """Append one audio chunk and wake any streaming HTTP consumers."""
        if not chunk:
            return
        async with self._cond:
            self._chunks.append(chunk)
            self._cond.notify_all()

    async def finish(self) -> bytes:
        """Mark stream complete, wake consumers, and return the full concatenated MP3."""
        async with self._cond:
            self._done = True
            self._cond.notify_all()
            return b"".join(self._chunks)

    async def fail(self, exc: BaseException) -> None:
        """Record an error and wake all waiting consumers so streams close cleanly."""
        async with self._cond:
            self._error = exc
            self._done = True
            self._cond.notify_all()

    async def iter_chunks(self) -> AsyncIterator[bytes]:
        """Yield MP3 chunks in order from byte 0 until completion."""
        idx = 0
        while True:
            async with self._cond:
                while idx >= len(self._chunks) and not self._done:
                    await self._cond.wait()
                batch = self._chunks[idx:]
                idx = len(self._chunks)
                done = self._done
                err = self._error
            for chunk in batch:
                yield chunk
            if done:
                if err is not None:
                    raise err
                return


class EdgeTTSEngine:
    """Async Edge-TTS synthesizer reusing persistent TLS/DNS connections and live chunking."""

    def __init__(
        self,
        voice: str = "es-ES-AlvaroNeural",
        rate: str = "+0%",
        pitch: str = "+0Hz",
    ) -> None:
        self.voice = voice
        self.rate = normalize_tts_rate(rate)
        self.pitch = normalize_tts_pitch(pitch)
        self._connector: aiohttp.TCPConnector | None = None

    def _get_connector(self) -> aiohttp.TCPConnector:
        if self._connector is None or self._connector.closed:
            self._connector = aiohttp.TCPConnector(
                ttl_dns_cache=300,
                keepalive_timeout=60,
                limit=8,
            )
        return self._connector

    async def stream_mp3_with_options(
        self,
        text: str,
        *,
        voice: str = "",
        rate: str = "",
        pitch: str = "",
    ) -> AsyncIterator[bytes]:
        """Yield MP3 audio chunks progressively as Edge-TTS sends them."""
        spoken = clean_text_for_speech(text)
        if not spoken:
            return
        chosen_voice = voice.strip() or self.voice
        chosen_rate = normalize_tts_rate(rate) if rate.strip() else self.rate
        chosen_pitch = normalize_tts_pitch(pitch) if pitch.strip() else self.pitch
        communicate = edge_tts.Communicate(
            spoken,
            voice=chosen_voice,
            rate=chosen_rate,
            pitch=chosen_pitch,
            connector=self._get_connector(),
        )
        async for chunk in communicate.stream():
            if chunk.get("type") == "audio":
                data = chunk.get("data") or b""
                if data:
                    yield data

    async def synthesize_mp3_with_options(
        self,
        text: str,
        *,
        voice: str = "",
        rate: str = "",
        pitch: str = "",
    ) -> bytes:
        """Synthesize full MP3 bytes using optional per-call voice, rate, and pitch."""
        chunks = [
            chunk
            async for chunk in self.stream_mp3_with_options(
                text, voice=voice, rate=rate, pitch=pitch
            )
        ]
        return b"".join(chunks)

    async def synthesize_mp3(self, text: str) -> bytes:
        """Synthesize spoken MP3 bytes from text after stripping Markdown clutter."""
        return await self.synthesize_mp3_with_options(text)

    async def close(self) -> None:
        """Close the underlying aiohttp TCP/TLS connector pool."""
        if self._connector is not None and not self._connector.closed:
            await self._connector.close()
            self._connector = None


class AzureSpeechEngine:
    """Regional Azure Speech REST endpoint. Never forward a key through redirects."""

    def __init__(self, cfg: Settings, *, transport: httpx.AsyncBaseTransport | None = None):
        region = cfg.azure_speech_region.strip().lower()
        if not re.fullmatch(r"[a-z][a-z0-9]{1,39}", region) or not cfg.azure_speech_key.strip():
            raise ValueError("Azure Speech requiere una región válida y una clave.")
        self.cfg = cfg
        self.client = httpx.AsyncClient(
            base_url=f"https://{region}.tts.speech.microsoft.com",
            headers={
                "Ocp-Apim-Subscription-Key": cfg.azure_speech_key.strip(),
                "Content-Type": "application/ssml+xml",
                "X-Microsoft-OutputFormat": "audio-24khz-48kbitrate-mono-mp3",
                "User-Agent": "NEO-Mark-II",
            },
            timeout=httpx.Timeout(25, connect=5),
            transport=transport,
            follow_redirects=False,
        )

    async def stream_mp3_with_options(
        self, text: str, *, voice: str = "", rate: str = "", pitch: str = ""
    ) -> AsyncIterator[bytes]:
        spoken = clean_text_for_speech(text)
        if not spoken:
            return
        name = voice.strip() or self.cfg.tts_voice
        match = re.fullmatch(r"([a-z]{2,3}-[A-Z]{2})-[a-zA-Z0-9-]+", name)
        if not match:
            raise ValueError("Voz de Azure no válida.")
        speed = normalize_tts_rate(rate or self.cfg.tts_rate)
        tone = normalize_tts_pitch(pitch or self.cfg.tts_pitch)
        ssml = (
            '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" '
            f'xml:lang="{match[1]}"><voice name="{name}">'
            f'<prosody rate="{speed}" pitch="{tone}">{escape(spoken)}</prosody>'
            "</voice></speak>"
        )
        async with self.client.stream("POST", "/cognitiveservices/v1", content=ssml.encode()) as r:
            r.raise_for_status()
            if not r.headers.get("content-type", "").lower().startswith("audio/"):
                raise ValueError("Azure no devolvió audio.")
            async for chunk in r.aiter_bytes():
                if chunk:
                    yield chunk

    async def synthesize_mp3(self, text: str) -> bytes:
        return b"".join([part async for part in self.stream_mp3_with_options(text)])

    async def close(self) -> None:
        await self.client.aclose()


def build_synthesizer(cfg: Settings) -> Synthesizer:
    if cfg.tts_provider == "azure":
        return AzureSpeechEngine(cfg)
    return EdgeTTSEngine(cfg.tts_voice, cfg.tts_rate, cfg.tts_pitch)


class AudioClipStore:
    """Bounded in-memory LRU MP3 cache with progressive in-flight streaming and deduplication."""

    def __init__(self, max_clips: int = 128) -> None:
        self._max_clips = max_clips
        self._clips: OrderedDict[str, bytes] = OrderedDict()
        self._pending: dict[str, asyncio.Task[bytes]] = {}
        self._streams: dict[str, AudioStreamBuffer] = {}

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

    def get_stream(self, clip_id: str) -> AudioStreamBuffer | None:
        """Return active progressive stream buffer while a clip is still synthesizing."""
        return self._streams.get(clip_id)

    def register_stream(
        self,
        clip_id: str,
        stream_buf: AudioStreamBuffer,
        task: asyncio.Task[bytes],
    ) -> None:
        """Register an external composite stream (e.g. multi-sentence turn audio)."""
        task.add_done_callback(_ignore_unretrieved_exception)
        self._streams[clip_id] = stream_buf
        self._pending[clip_id] = task

    def unregister_stream(self, clip_id: str) -> None:
        """Clean up active tracking once a composite stream finishes."""
        self._pending.pop(clip_id, None)
        self._streams.pop(clip_id, None)

    def _launch_synthesis_task(
        self,
        clip_id: str,
        *,
        synth_factory: Callable[[], Awaitable[bytes]] | None = None,
        stream_factory: Callable[[], AsyncIterator[bytes]] | None = None,
    ) -> tuple[asyncio.Task[bytes] | None, bool]:
        if self.get(clip_id) is not None:
            return None, True
        existing = self._pending.get(clip_id)
        if existing is not None:
            return existing, False

        stream_buf = AudioStreamBuffer()
        self._streams[clip_id] = stream_buf

        async def _run() -> bytes:
            try:
                if stream_factory is not None:
                    async for chunk in stream_factory():
                        await stream_buf.append(chunk)
                    mp3 = await stream_buf.finish()
                elif synth_factory is not None:
                    mp3 = await synth_factory()
                    if mp3:
                        await stream_buf.append(mp3)
                    await stream_buf.finish()
                else:
                    mp3 = await stream_buf.finish()

                if mp3:
                    self.put(mp3, clip_id=clip_id)
                return mp3
            except BaseException as exc:
                await stream_buf.fail(exc)
                raise
            finally:
                self._pending.pop(clip_id, None)
                self._streams.pop(clip_id, None)

        task = asyncio.create_task(_run(), name=f"tts-{clip_id[:8]}")
        task.add_done_callback(_ignore_unretrieved_exception)
        self._pending[clip_id] = task
        return task, False

    def start_or_get(
        self,
        clip_id: str,
        synth_factory: Callable[[], Awaitable[bytes]],
    ) -> tuple[asyncio.Task[bytes] | None, bool]:
        """Return (None, True) on cache hit or start buffered synthesis task."""
        return self._launch_synthesis_task(clip_id, synth_factory=synth_factory)

    def start_or_get_stream(
        self,
        clip_id: str,
        stream_factory: Callable[[], AsyncIterator[bytes]],
    ) -> tuple[asyncio.Task[bytes] | None, bool]:
        """Return (None, True) on cache hit or start progressive streaming synthesis."""
        return self._launch_synthesis_task(clip_id, stream_factory=stream_factory)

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
        self._streams.clear()


class VoiceBroadcaster:
    """Synthesizes speech clips (progressive + LRU cache) and casts concurrently via HA."""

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

    def _resolve_options(
        self, voice: str = "", rate: str = "", pitch: str = ""
    ) -> tuple[str, str, str]:
        return (
            voice.strip() or self._settings.tts_voice,
            normalize_tts_rate(rate) if rate.strip() else self._settings.tts_rate,
            normalize_tts_pitch(pitch) if pitch.strip() else self._settings.tts_pitch,
        )

    def clip_id_for(
        self,
        text: str,
        *,
        voice: str = "",
        rate: str = "",
        pitch: str = "",
    ) -> str | None:
        """Compute deterministic cache key for voice, rate, pitch, and speech-cleaned text."""
        if not self._settings.tts_enabled:
            return None
        chosen_voice, chosen_rate, chosen_pitch = self._resolve_options(voice, rate, pitch)
        spoken = clean_text_for_speech(text)
        if not spoken:
            return None
        signature = f"{chosen_voice}|{chosen_rate}|{chosen_pitch}|{spoken}"
        return hashlib.sha256(signature.encode("utf-8")).hexdigest()[:24]

    def public_clip_url(self, clip_id: str) -> str:
        """Build full LAN-accessible MP3 URL for a clip identifier."""
        return f"{self._settings.public_base_url.rstrip('/')}/v1/voice/clips/{clip_id}.mp3"

    def prepare_clip(
        self,
        text: str,
        *,
        voice: str = "",
        rate: str = "",
        pitch: str = "",
    ) -> tuple[str | None, asyncio.Task[bytes] | None, bool]:
        """Start background progressive synthesis if uncached and return (clip_id, task, cached)."""
        clip_id = self.clip_id_for(text, voice=voice, rate=rate, pitch=pitch)
        if clip_id is None:
            return None, None, False
        chosen_voice, chosen_rate, chosen_pitch = self._resolve_options(voice, rate, pitch)

        stream_fn = getattr(self._synthesizer, "stream_mp3_with_options", None)
        if callable(stream_fn):
            task, cached = self._clips.start_or_get_stream(
                clip_id,
                lambda: stream_fn(
                    text,
                    voice=chosen_voice,
                    rate=chosen_rate,
                    pitch=chosen_pitch,
                ),
            )
            return clip_id, task, cached

        has_overrides = bool(voice.strip() or rate.strip() or pitch.strip())
        custom_synth = getattr(self._synthesizer, "synthesize_mp3_with_options", None)

        def _make_coro() -> Awaitable[bytes]:
            if has_overrides and callable(custom_synth):
                return custom_synth(
                    text,
                    voice=chosen_voice,
                    rate=chosen_rate,
                    pitch=chosen_pitch,
                )
            return self._synthesizer.synthesize_mp3(text)

        task, cached = self._clips.start_or_get(clip_id, _make_coro)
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
        self,
        text: str,
        *,
        media_player: str = "",
        voice: str = "",
        rate: str = "",
        pitch: str = "",
        scheduled: bool = False,
        allow_chime: bool = False,
    ) -> dict[str, object]:
        """Start live dialogue immediately. For alarms, verify the audio before casting."""
        target = (media_player or self._settings.ha_media_player).strip()
        if self._ha is None or not target:
            return {
                "ok": False,
                "reason": "Missing Home Assistant client or NEO_HA_MEDIA_PLAYER entity.",
            }

        chosen_voice, chosen_rate, chosen_pitch = self._resolve_options(voice, rate, pitch)
        clip_id, task, cached = self.prepare_clip(text, voice=voice, rate=rate, pitch=pitch)
        if clip_id is None:
            return {"ok": False, "reason": "TTS is disabled or produced empty text."}

        full_url = self.public_clip_url(clip_id)
        chime = False
        if scheduled:
            # A failed progressive stream after play_media cannot safely be retried.
            # Finish the file first so an outage never sends Cast an empty URL.
            if task is not None:
                try:
                    async with asyncio.timeout(5):
                        if not await asyncio.shield(task):
                            raise ValueError("Empty TTS result")
                except Exception:
                    if not allow_chime:
                        return {"ok": False, "reason": "speech_unavailable"}
                    chime = True
                    full_url = self._settings.public_base_url.rstrip("/") + "/v1/voice/alarm.wav"
            await self._ha.play_audio_url(target, full_url)
        elif task is not None:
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
            "chime": chime,
            "voice": chosen_voice,
            "rate": chosen_rate,
            "pitch": chosen_pitch,
        }

    @property
    def clips(self) -> AudioClipStore:
        """Expose underlying clip store for composite streaming."""
        return self._clips

    async def cast_clip_id(self, clip_id: str, *, media_player: str = "") -> dict[str, object]:
        """Immediately cast a live or cached clip ID to the configured HA speaker."""
        target = (media_player or self._settings.ha_media_player).strip()
        if self._ha is None or not target:
            return {
                "ok": False,
                "reason": "Missing Home Assistant client or NEO_HA_MEDIA_PLAYER entity.",
            }
        full_url = self.public_clip_url(clip_id)
        await self._ha.play_audio_url(target, full_url)
        return {"ok": True, "entity_id": target, "audio_url": full_url}


class TurnAudioStream:
    """Single continuous progressive MP3 stream covering all sentences in one turn."""

    def __init__(self, broadcaster: VoiceBroadcaster) -> None:
        self._broadcaster = broadcaster
        self.turn_id: str = f"turn_{uuid.uuid4().hex[:16]}"
        self.stream_buf = AudioStreamBuffer()
        self._queue: asyncio.Queue[tuple[str, asyncio.Task[bytes] | None] | None] = asyncio.Queue()
        self._pump_task: asyncio.Task[bytes] | None = None
        self.started: bool = False
        self.count: int = 0

    def enqueue(self, text: str) -> str | None:
        """Start background TTS for a sentence/clause and begin streaming on first segment."""
        clip_id, task, _ = self._broadcaster.prepare_clip(text)
        if clip_id is None:
            return None
        if not self.started:
            self.started = True
            self._pump_task = asyncio.create_task(self._pump(), name=f"pump-{self.turn_id[:10]}")
            self._broadcaster.clips.register_stream(self.turn_id, self.stream_buf, self._pump_task)
        self.count += 1
        self._queue.put_nowait((clip_id, task))
        return f"/v1/voice/clips/{self.turn_id}.mp3"

    async def _pump(self) -> bytes:
        idx = 0
        try:
            while True:
                item = await self._queue.get()
                if item is None:
                    break
                clip_id, task = item
                first_chunk_of_segment = True
                stream_buf = self._broadcaster.clips.get_stream(clip_id)
                if stream_buf is not None:
                    async for raw_chunk in stream_buf.iter_chunks():
                        chunk = (
                            strip_id3v2(raw_chunk)
                            if idx > 0 and first_chunk_of_segment
                            else raw_chunk
                        )
                        first_chunk_of_segment = False
                        if chunk:
                            await self.stream_buf.append(chunk)
                else:
                    raw_mp3 = (
                        await asyncio.shield(task)
                        if task is not None
                        else (self._broadcaster.clips.get(clip_id) or b"")
                    )
                    if raw_mp3:
                        chunk = strip_id3v2(raw_mp3) if idx > 0 else raw_mp3
                        if chunk:
                            await self.stream_buf.append(chunk)
                idx += 1
            full_bytes = await self.stream_buf.finish()
            if full_bytes:
                self._broadcaster.clips.put(full_bytes, clip_id=self.turn_id)
            return full_bytes
        except BaseException as exc:
            await self.stream_buf.fail(exc)
            raise
        finally:
            self._broadcaster.clips.unregister_stream(self.turn_id)

    async def finish(self) -> None:
        """Close the segment queue so the HTTP stream completes cleanly after the last clip."""
        if self._pump_task is not None:
            await self._queue.put(None)

    def cancel(self) -> None:
        """Abort background pump if the SSE client disconnects prematurely."""
        if self._pump_task is not None and not self._pump_task.done():
            self._pump_task.cancel()
