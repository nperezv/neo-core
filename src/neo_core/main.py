"""FastAPI entrypoint for NEO Core (Mark I + Voice & HA Satellite readiness)."""

import asyncio
import base64
import hmac
import json
import logging
import re
import secrets
import time as time_mod
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from cryptography.exceptions import InvalidSignature, InvalidTag, UnsupportedAlgorithm
from cryptography.fernet import InvalidToken
from fastapi import FastAPI, Header, HTTPException, Request, WebSocket
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from neo_core import __version__
from neo_core.agent.loop import NeoAgent
from neo_core.channels.telegram import TelegramChannel
from neo_core.config import Settings, get_settings
from neo_core.core.approvals import Origin
from neo_core.core.delivery import retry_connect
from neo_core.core.jobs import BackgroundJobManager
from neo_core.core.protocols import ConfirmationRequiredError, ProtocolManager
from neo_core.core.scheduler import NeoScheduler, ProactiveNotification
from neo_core.db.store import InMemoryStore, NeoStore, PostgresStore
from neo_core.llm.router import ImageAttachment, LLMRouter
from neo_core.tools.awx import AWXClient
from neo_core.tools.home_assistant import HomeAssistantClient
from neo_core.tools.proxmox_lab import ProxmoxLabOrchestrator
from neo_core.tools.registry import ToolRegistry
from neo_core.tools.watchdog import InfraWatchdog, ProbeIssue
from neo_core.tools.workspace import WorkspaceWorkshop
from neo_core.voice.chime import alarm_chime
from neo_core.voice.dialogue import (
    ACK_DELAY_SECONDS,
    SPOKEN_BLOCK_CHARS,
    VoiceTurn,
    _should_emit_early_tool_ack,
)
from neo_core.voice.dialogue import _voice_ack_phrase as _voice_ack_phrase
from neo_core.voice.family import FamilyVoice
from neo_core.voice.owner_audio import MAX_PACKET, BiometricTurn
from neo_core.voice.tts import (
    AudioClipStore,
    Synthesizer,
    TurnAudioStream,
    VoiceBroadcaster,
    build_synthesizer,
    clean_text_for_speech,
    split_ready_sentences,
)

logger = logging.getLogger(__name__)
_PACKAGE_ROOT = Path(__file__).resolve().parent
_REPO_ROOT = _PACKAGE_ROOT.parent.parent
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _build_mp3_response(
    audio: bytes, range_header: str | None, media_type: str = "audio/mpeg"
) -> Response:
    """Serve cached audio with HTTP byte-range support for Chromecast and HTML5 audio."""
    base_headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "public, max-age=3600",
    }
    total = len(audio)
    if range_header and total > 0:
        match = _RANGE_RE.match(range_header.strip())
        if match:
            start_str, end_str = match.groups()
            if start_str == "" and end_str != "":
                start = max(0, total - int(end_str))
                end = total - 1
            elif start_str != "":
                start = int(start_str)
                end = int(end_str) if end_str else total - 1
            else:
                start, end = 0, total - 1
            end = min(end, total - 1)
            if start >= total or start > end:
                return Response(
                    status_code=416,
                    headers={**base_headers, "Content-Range": f"bytes */{total}"},
                )
            return Response(
                content=audio[start : end + 1],
                status_code=206,
                media_type=media_type,
                headers={**base_headers, "Content-Range": f"bytes {start}-{end}/{total}"},
            )
    return Response(content=audio, media_type=media_type, headers=base_headers)


def _resolve_schema_sql() -> Path | None:
    """Locate sql/001_init.sql in Docker WORKDIR (/app), repo root, or package dir."""
    candidates = (
        Path.cwd() / "sql" / "001_init.sql",
        _REPO_ROOT / "sql" / "001_init.sql",
        _PACKAGE_ROOT / "sql" / "001_init.sql",
    )
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


class ProtocolActivateRequest(BaseModel):
    """Request body for protocol activation."""

    confirmed: bool = False


class LightCommandRequest(BaseModel):
    """Direct Home Assistant light control payload for Web HUD buttons."""

    target: str
    turn_on: bool
    brightness_pct: int | None = None
    color: str | None = None


class ImagePayload(BaseModel):
    """Base64 image payload accepted by /v1/chat."""

    media_type: str = "image/png"
    base64_data: str


class ChatRequest(BaseModel):
    """User message request body."""

    message: str = Field(min_length=1, max_length=16000)
    session_id: str = "hud_main"
    tier: str = "auto"
    speak_mode: str = "none"  # none | browser | speaker | both
    images: list[ImagePayload] = Field(default_factory=list)
    owner_audio: str = Field(default="", max_length=1_000_000)


class DeviceMessage(BaseModel):
    envelope: str = Field(min_length=40, max_length=2500)


class ProjectSelectRequest(BaseModel):
    """Payload to activate or clear the current session's isolated project context."""

    session_id: str = "hud_main"
    slug: str | None = None


class SpeakRequest(BaseModel):
    """Direct text-to-speech playback request."""

    text: str = Field(min_length=1, max_length=2000)
    media_player: str = ""
    voice: str = ""
    rate: str = ""
    pitch: str = ""


class OpenAISpeechRequest(BaseModel):
    """OpenAI-compatible /v1/audio/speech payload for Home Assistant TTS."""

    input: str = Field(min_length=1, max_length=4000)
    model: str = "neo-tts"
    voice: str = "default"


class OpenAIChatMessage(BaseModel):
    """Single message item inside an OpenAI-compatible chat request."""

    role: str
    content: Any = ""


class OpenAIChatCompletionRequest(BaseModel):
    """OpenAI-compatible /v1/chat/completions payload for HA Assist / Voice PE."""

    model: str = "neo"
    messages: list[OpenAIChatMessage]
    user: str = "ha_assist"
    stream: bool = False


class BackgroundJobRequest(BaseModel):
    """Direct API payload to start an asynchronous background subagent job."""

    title: str = Field(min_length=1, max_length=120)
    objective: str = Field(min_length=1, max_length=8000)
    tier: str = "engineer"
    notify_on_complete: bool = True


def _extract_last_user_text(messages: list[OpenAIChatMessage]) -> str:
    for msg in reversed(messages):
        if msg.role != "user":
            continue
        if isinstance(msg.content, str):
            return msg.content.strip()
        if isinstance(msg.content, list):
            parts = [
                str(part.get("text", ""))
                for part in msg.content
                if isinstance(part, dict) and part.get("type") == "text"
            ]
            joined = "\n".join(p for p in parts if p).strip()
            if joined:
                return joined
    return ""


class AppContainer:
    """Holds shared runtime services for the FastAPI application."""

    def __init__(
        self,
        settings: Settings,
        store: NeoStore | None = None,
        synthesizer: Synthesizer | None = None,
    ) -> None:
        self.settings = settings
        self.protocols = ProtocolManager()
        self.router = LLMRouter(settings)
        self.ha = HomeAssistantClient(settings) if settings.ha_configured else None
        self._explicit_store = store
        self.store: NeoStore = store or InMemoryStore(timezone=settings.timezone)
        self.storage_backend = "memory" if store is None else type(store).__name__
        self.tts: Synthesizer = synthesizer or build_synthesizer(settings)
        self.clips = AudioClipStore()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._cast_lock = asyncio.Lock()
        self._cast_busy_until = 0.0
        self._previous_cast: tuple[str, str] | None = None
        self._last_voice_ack: dict[str, str] = {}
        self.broadcaster = VoiceBroadcaster(settings, self.tts, self.clips, self.ha)
        self._rebuild_runtime_services()

    @staticmethod
    def _estimate_cast_seconds(text: str) -> float:
        spoken = clean_text_for_speech(text)
        if not spoken:
            return 0.0
        return max(2.6, min(len(spoken) * 0.085 + 1.1, 12.0))

    async def _wait_for_previous_clip(self) -> bool:
        """Protect the end of our previous clip, even on a slow-starting Cast device."""
        loop = asyncio.get_running_loop()
        remaining = self._cast_busy_until - loop.time()
        if remaining > 0:
            await asyncio.sleep(remaining)
        if not self._previous_cast or not self.ha or remaining < -30:
            return True
        target, url = self._previous_cast
        still_playing = False
        try:
            async with asyncio.timeout(30):
                while True:
                    async with asyncio.timeout(2):
                        state = await self.ha.get_raw_entity(target)
                    if state.get("attributes", {}).get("media_content_id") != url:
                        return True
                    if state.get("state") not in {"playing", "buffering"}:
                        return True
                    still_playing = True
                    await asyncio.sleep(0.5)
        except Exception:
            # With no telemetry use the reservation. Never interrupt a known active clip.
            return not still_playing

    async def _cast_serialized(
        self,
        coro_fn: Callable[[], Awaitable[dict[str, object]]],
        *,
        reserve_seconds: float = 0.0,
    ) -> dict[str, object]:
        async with self._cast_lock:
            if not await self._wait_for_previous_clip():
                return {"ok": False, "reason": "speaker_busy"}
            res = await coro_fn()
            if res.get("ok"):
                self._previous_cast = None
                if reserve_seconds > 0:
                    if res.get("chime"):
                        reserve_seconds = 5
                    self._cast_busy_until = asyncio.get_running_loop().time() + reserve_seconds
                    if res.get("audio_url") and res.get("entity_id"):
                        self._previous_cast = str(res["entity_id"]), str(res["audio_url"])
            return res

    def _track_bg(self, coro: Awaitable[Any], *, name: str) -> None:
        async def _runner() -> None:
            try:
                await coro
            except Exception as exc:
                logger.warning("Background task %s failed: %s", name, exc)

        task = asyncio.create_task(_runner(), name=name)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _check_speaker_ready(self) -> tuple[str | None, str | None]:
        target = self.settings.ha_media_player.strip()
        if self.ha is None or not target:
            return None, "Missing Home Assistant client or NEO_HA_MEDIA_PLAYER entity."
        if not self.settings.tts_enabled:
            return None, "TTS is disabled."
        return target, None

    def dispatch_clip_cast(self, clip_id: str, *, delay_seconds: float = 0.0) -> dict[str, object]:
        """Queue non-blocking Cast playback for an already-started clip/stream ID."""
        target, err = self._check_speaker_ready()
        if err is not None or target is None:
            return {"ok": False, "reason": err}

        async def _cast() -> dict[str, object]:
            if delay_seconds > 0:
                await asyncio.sleep(min(delay_seconds, 2.5))
            return await self.broadcaster.cast_clip_id(clip_id)

        self._track_bg(self._cast_serialized(_cast), name=f"cast-{clip_id[:8]}")
        return {
            "ok": True,
            "queued": True,
            "entity_id": target,
            "audio_url": self.broadcaster.public_clip_url(clip_id),
        }

    def dispatch_house_speaker(
        self, text: str, *, reserve_seconds: float | None = None
    ) -> dict[str, object]:
        """Queue non-blocking speaker playback so HTTP chat replies return immediately."""
        target, err = self._check_speaker_ready()
        if err is not None or target is None:
            return {"ok": False, "reason": err}
        clip_id = self.broadcaster.clip_id_for(text)
        if clip_id is None:
            return {"ok": False, "reason": "TTS produced empty text."}

        # Ensure synthesis begins immediately and shares any in-flight browser task.
        self.broadcaster.prepare_clip(text)
        hold = (
            self._estimate_cast_seconds(text)
            if reserve_seconds is None
            else max(0.0, float(reserve_seconds))
        )
        self._track_bg(
            self._cast_serialized(
                lambda: self.broadcaster.speak_on_house_speaker(text),
                reserve_seconds=hold,
            ),
            name=f"cast-{clip_id[:8]}",
        )
        return {
            "ok": True,
            "queued": True,
            "entity_id": target,
            "audio_url": self.broadcaster.public_clip_url(clip_id),
        }

    async def _forward_watchdog_alert(self, issue: ProbeIssue, when: datetime) -> None:
        await self.scheduler.emit_watchdog_alert(issue, when)

    def _rebuild_runtime_services(self) -> None:
        self.broadcaster = VoiceBroadcaster(self.settings, self.tts, self.clips, self.ha)
        self.workshop = WorkspaceWorkshop(self.settings)
        self.awx = AWXClient(self.settings)
        self.pve_lab = ProxmoxLabOrchestrator(self.settings, self.protocols, workshop=self.workshop)
        self.watchdog = InfraWatchdog(
            self.settings,
            self.store,
            self.protocols,
            self.ha,
            on_immediate_alert=self._forward_watchdog_alert,
        )
        self.tools = ToolRegistry(
            self.settings,
            self.store,
            self.protocols,
            self.ha,
            self.broadcaster,
            watchdog=self.watchdog,
            workshop=self.workshop,
            awx=self.awx,
            pve_lab=self.pve_lab,
            speak=self.speak_serialized,
        )
        self.agent = NeoAgent(
            self.settings, self.store, self.router, self.protocols, self.tools, self.ha
        )
        self.telegram = TelegramChannel(self.settings, self.agent)
        self.agent.approvals.notify = self.telegram.send_approval
        self.scheduler = NeoScheduler(
            self.settings,
            self.store,
            self.router,
            self.ha,
            on_notify=self._fanout_notification,
            watchdog=self.watchdog,
        )
        self.tools.telegram_connection = self.telegram.connection_history
        self.tools.recent_deliveries = lambda: [
            {"id": n.id, "title": n.title, "created_at": n.created_at, "delivery": n.delivery}
            for n in self.scheduler.recent_notifications
            if n.kind in {"reminder", "wake", "morning_briefing", "travel"}
        ][:15]
        self.jobs = BackgroundJobManager(
            self.settings,
            self.agent,
            on_notify=self.scheduler.emit_custom_notification,
        )
        self.tools.set_job_manager(self.jobs)

    async def speak_serialized(self, text: str, **kwargs: Any) -> dict[str, object]:
        return await self._cast_serialized(
            lambda: self.broadcaster.speak_on_house_speaker(text, **kwargs),
            reserve_seconds=max(
                self._estimate_cast_seconds(text),
                min(len(clean_text_for_speech(text)) * 0.075, 150),
                6 if kwargs.get("scheduled") else 0,
            ),
        )

    async def _fanout_notification(self, notif: ProactiveNotification) -> None:
        async def telegram() -> None:
            if not notif.telegram:
                notif.delivery["telegram"] = "disabled"
                return
            try:
                notif.delivery["telegram"] = "pending"
                notif.delivery["telegram"] = await self.telegram.broadcast_notification(notif)
            except Exception as exc:
                logger.warning("Telegram notification failed: %s", type(exc).__name__)
                notif.delivery["telegram"] = "failed"

        async def speaker() -> None:
            target, reason = self._check_speaker_ready()
            if not notif.speaker or reason or not target or not self.ha:
                notif.delivery["speaker"] = "disabled" if not notif.speaker else "unavailable"
                return
            now = datetime.now(ZoneInfo(self.settings.timezone))
            if notif.kind != "morning_briefing" and self.protocols.effective_quiet_hours(
                now.time(), self.settings.quiet_hours_start, self.settings.quiet_hours_end
            ):
                notif.delivery["speaker"] = "quiet"
                return
            scheduled = notif.kind in {"reminder", "wake", "morning_briefing", "travel"}
            notif.delivery["speaker"] = "pending"

            async def cast() -> dict[str, object]:
                return await self.speak_serialized(
                    notif.body,
                    scheduled=scheduled,
                    allow_chime=scheduled and not notif.id.endswith("_briefing"),
                )

            try:
                result = await retry_connect(cast) if scheduled else await cast()
                if not result.get("ok"):
                    notif.delivery["speaker"] = "failed"
                    return
                if result.get("chime"):
                    notif.delivery["audio"] = "chime"
                notif.delivery["speaker"] = "accepted"
            except httpx.HTTPStatusError as exc:
                notif.delivery["speaker"] = "failed"
                notif.delivery["speaker_error"] = f"http_{exc.response.status_code}"
                return
            except (httpx.ConnectError, httpx.ConnectTimeout):
                notif.delivery["speaker"] = "unreachable"
                return
            except httpx.TransportError:
                notif.delivery["speaker"] = "unknown"
                return
            except Exception as exc:
                notif.delivery["speaker"] = "failed"
                logger.warning("Speaker notification failed: %s", type(exc).__name__)
                return

            try:
                for delay in (0.25, 0.75, 1.5):
                    await asyncio.sleep(delay)
                    state = await self.ha.get_raw_entity(target)
                    media = state.get("attributes", {}).get("media_content_id")
                    if (
                        state.get("state") == "playing"
                        and media
                        and media == result.get("audio_url")
                    ):
                        notif.delivery["speaker"] = "playing"
                        break
            except Exception as exc:
                logger.warning("Cannot verify playback: %s", type(exc).__name__)

        # Telegram is independent of Cast availability, errors and quiet hours.
        await asyncio.gather(telegram(), speaker())

    async def startup(self, *, enable_background: bool = True) -> None:
        """Connect persistence backend and start scheduler/channels."""
        if self._explicit_store is None and self.settings.pg_configured:
            schema_file = _resolve_schema_sql()
            pg = PostgresStore(self.settings.pg_dsn, schema_sql_path=schema_file)
            try:
                await pg.initialize()
                self.store = pg
                self.storage_backend = "postgres"
            except Exception as exc:
                if self.settings.pg_required:
                    raise
                logger.warning("Postgres unavailable (%s); falling back to InMemoryStore.", exc)
                self.store = InMemoryStore(timezone=self.settings.timezone)
                self.storage_backend = "memory"
        else:
            await self.store.initialize()

        self._rebuild_runtime_services()
        if enable_background:
            self.scheduler.start()
            self.telegram.start()
            if self.settings.tts_enabled and self.settings.tts_prewarm:
                task = asyncio.create_task(self._prewarm_voice(), name="voice-warmup")
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)

    async def _prewarm_voice(self) -> None:
        """Only fixed phrases. Never dispatch audio or charge a provider by default."""
        for tool in ("get_weather", "get_morning_digest", "get_lights_status", "web_search"):
            try:
                await self.broadcaster.synthesize_cached(_voice_ack_phrase(tool))
            except Exception as exc:
                logger.warning("Voice warmup stopped (%s)", type(exc).__name__)
                break

    async def close(self) -> None:
        """Release async resources cleanly on shutdown."""
        if hasattr(self, "jobs"):
            await self.jobs.shutdown()
        for bg in list(self._bg_tasks):
            bg.cancel()
        self._bg_tasks.clear()
        self.clips.cancel_pending()
        self.scheduler.stop()
        await self.telegram.stop()
        await self.router.close()
        close_tts = getattr(self.tts, "close", None)
        if close_tts is not None:
            await close_tts()
        if self.ha is not None:
            await self.ha.close()
        await self.store.close()


def create_app(
    settings: Settings | None = None,
    *,
    store: NeoStore | None = None,
    synthesizer: Synthesizer | None = None,
    enable_background: bool = True,
) -> FastAPI:
    """Create and configure the NEO Core FastAPI application."""
    cfg = settings or get_settings()
    container = AppContainer(cfg, store=store, synthesizer=synthesizer)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await container.startup(enable_background=enable_background)
        try:
            yield
        finally:
            await container.close()

    app = FastAPI(
        title="NEO Core",
        version=__version__,
        description="Neural Executive Orchestrator — Python JARVIS-style core",
        lifespan=lifespan,
    )
    app.state.container = container
    family = FamilyVoice(cfg)
    app.state.family_voice = family

    @app.websocket("/v1/voice/family")
    async def family_voice(socket: WebSocket) -> None:
        await family.listen(socket, container.ha)

    cookie_key = secrets.token_bytes(32)

    def _conversation_device(request: Request, session_id: str) -> str:
        # A shared HUD session name cannot be used as evidence of browser continuity.
        if session_id.startswith(("tg_", "bg_", "ha_assist")):
            raise HTTPException(status_code=400, detail="Reserved channel session")
        raw = request.cookies.get(_conversation_cookie(request), "")
        handle, _, signature = raw.partition(".")

        def sign(value: str) -> str:
            scope = _conversation_cookie(request) + "|" + value
            return hmac.new(cookie_key, scope.encode(), "sha256").hexdigest()

        if not (
            re.fullmatch(r"[a-f0-9]{48}", handle)
            and re.fullmatch(r"[a-f0-9]{64}", signature)
            and hmac.compare_digest(signature, sign(handle))
        ):
            handle = secrets.token_hex(24)
        return handle + "." + sign(handle)

    def _conversation_cookie(request: Request) -> str:
        # Ports share a cookie jar. A LAN cookie must not supersede the secure HUD binding.
        return "__Host-neo_conversation" if request.url.scheme == "https" else "neo_conversation"

    def _set_device(response: Response, request: Request, device: str) -> None:
        response.set_cookie(
            _conversation_cookie(request),
            device,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
        )

    def _verify_assist_auth(authorization: str | None) -> None:
        expected = cfg.assist_api_token.strip()
        if not expected:
            return
        if not authorization or authorization.strip() != f"Bearer {expected}":
            raise HTTPException(status_code=401, detail="Invalid Assist Bearer token.")

    def _secure_hud(request: Request) -> str:
        if not cfg.hud_https_ip or request.url.scheme == "https":
            return ""
        from neo_core.hud_tls import origin

        return origin(cfg)

    @app.get("/hud/neo.cer", include_in_schema=False)
    async def hud_certificate() -> Response:
        if not cfg.hud_https_ip:
            raise HTTPException(404)
        from neo_core.hud_tls import public_certificate

        return Response(
            public_certificate(cfg),
            media_type="application/pkix-cert",
            headers={
                "Cache-Control": "no-store",
                "Content-Disposition": 'attachment; filename="NEO-HUD.cer"',
            },
        )

    @app.get("/", response_class=HTMLResponse)
    async def hud() -> HTMLResponse:
        html_path = _PACKAGE_ROOT / "ui" / "index.html"
        return HTMLResponse(
            html_path.read_text(encoding="utf-8"),
            headers={
                "Cache-Control": "no-store",
                "Permissions-Policy": "microphone=(self), camera=()",
                "X-Frame-Options": "DENY",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            },
        )

    @app.get("/owner-mic.js")
    async def owner_mic_script() -> Response:
        path = _PACKAGE_ROOT / "ui" / "owner-mic.js"
        return Response(
            path.read_bytes(),
            media_type="application/javascript",
            headers={"Cache-Control": "no-store"},
        )

    async def _sandbox_feedback(
        speech: str, *, browser: bool = True, speaker: bool = False
    ) -> str | None:
        if speaker:
            container.dispatch_house_speaker(speech)
        if browser:
            try:
                return await container.broadcaster.render_clip_url(speech, wait=True)
            except Exception:
                logger.warning("Voice receipt unavailable. The written receipt remains available.")
        return None

    async def _voice_exchange(request: Request, origin: Origin, pairing: bool = False) -> Response:
        if request.headers.get("content-type") != "application/octet-stream":
            raise HTTPException(415, "Se necesita audio cifrado.")
        data = bytearray()
        async for part in request.stream():
            if len(data) + len(part) > MAX_PACKET:
                raise HTTPException(413, "Lectura demasiado larga.")
            data.extend(part)
        gate = container.agent.approvals
        try:
            packet = await gate.audio.exchange(
                bytes(data), gate, origin, pairing=pairing, feedback=_sandbox_feedback
            )
        except (ValueError, TypeError, KeyError, OSError, InvalidTag, InvalidToken):
            raise HTTPException(403, "Vínculo o lectura no válidos.") from None
        return Response(
            packet, media_type="application/octet-stream", headers={"Cache-Control": "no-store"}
        )

    @app.post("/v1/approvals/voice")
    async def hud_voice(request: Request, session_id: str, pairing: bool = False) -> Response:
        if _secure_hud(request):
            raise HTTPException(403, "Abra el HUD HTTPS para verificar su voz.")
        device = _conversation_device(request, session_id)
        response = await _voice_exchange(request, Origin("web", session_id, device), pairing)
        _set_device(response, request, device)
        return response

    @app.post("/v1/approvals/assist-audio")
    async def assist_audio(
        request: Request, user: str = "", authorization: str | None = Header(default=None)
    ) -> Response:
        if not cfg.assist_api_token.strip():
            raise HTTPException(403, "Adaptador de audio desactivado.")
        _verify_assist_auth(authorization)
        session = f"ha_assist:{user}" if user else "ha_assist"
        return await _voice_exchange(request, Origin("ha_assist", session, "assist"))

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.post("/v1/approvals/device")
    async def device_approval(req: DeviceMessage, response: Response) -> dict:
        gate = container.agent.approvals
        response.headers["Cache-Control"] = "no-store"
        try:
            return {"envelope": await gate.device.exchange(req.envelope, gate)}
        except (ValueError, TypeError, KeyError, OSError, InvalidToken):
            raise HTTPException(403, "Vínculo o solicitud no válidos.") from None

    @app.post("/v1/approvals/mobile")
    async def mobile_approval(req: DeviceMessage, response: Response) -> dict:
        gate = container.agent.approvals
        response.headers["Cache-Control"] = "no-store"
        try:
            return {"envelope": await gate.mobile.exchange(req.envelope, gate)}
        except (
            ValueError,
            TypeError,
            KeyError,
            OSError,
            InvalidSignature,
            InvalidTag,
            UnsupportedAlgorithm,
        ):
            raise HTTPException(403, "Vínculo o solicitud no válidos.") from None

    @app.get("/v1/approvals/status")
    async def approval_status(session_id: str, request: Request, response: Response) -> dict:
        response.headers["Cache-Control"] = "no-store"
        origin = Origin("web", session_id, _conversation_device(request, session_id))
        return {**container.agent.approvals.status(origin), "secure_hud": _secure_hud(request)}

    @app.get("/v1/status")
    async def status() -> dict[str, object]:
        tz = ZoneInfo(cfg.timezone)
        now = datetime.now(tz)
        quiet_active = container.protocols.effective_quiet_hours(
            now.time(), cfg.quiet_hours_start, cfg.quiet_hours_end
        )
        return {
            "version": __version__,
            "timezone": cfg.timezone,
            "local_time": now.isoformat(),
            "active_protocol": container.protocols.active_protocol,
            "private_mode": container.protocols.current_spec.private_mode,
            "quiet_hours_active": quiet_active,
            "models": {
                "fast": cfg.model_fast,
                "engineer": cfg.model_engineer,
                "local_fallback": cfg.local_model,
            },
            "integrations": {
                "llm_provider": cfg.resolved_provider,
                "llm_configured": cfg.llm_configured,
                "home_assistant_configured": cfg.ha_configured,
                "telegram_configured": cfg.telegram_configured,
                "owner_voice_paired": bool(container.agent.approvals.device.identity),
                "owner_mobile_paired": bool(container.agent.approvals.mobile.identity),
                "voice_profile_registered": bool(container.agent.approvals.audio.identity),
                "hud_voice_linked": container.agent.approvals.audio.hud_linked,
                "telegram_connection": container.telegram.connection_history(),
                "tts_enabled": cfg.tts_enabled,
                "tts_provider": cfg.tts_provider,
                "tts_voice": cfg.tts_voice,
                "tts_rate": cfg.tts_rate,
                "tts_pitch": cfg.tts_pitch,
                "ha_media_player": cfg.ha_media_player or None,
                "searxng_configured": bool(cfg.searxng_url.strip()),
                "watchdog_enabled": cfg.watchdog_enabled,
                "pve_configured": cfg.pve_configured,
                "pve_lab_configured": cfg.pve_lab_configured,
                "opnsense_configured": cfg.opnsense_configured,
                "awx_configured": cfg.awx_configured,
                "awx_write_enabled": cfg.awx_allow_write,
                "git_playbooks_configured": cfg.git_playbooks_configured,
                "background_jobs_active": container.jobs.active_count(),
                "docker_socket_available": Path(cfg.docker_socket_path).exists(),
                "sandbox_socket_available": Path(cfg.sandbox_socket_path).exists(),
                "workspace_root": str(container.workshop.root),
                "storage_backend": container.storage_backend,
            },
        }

    async def _verify_turn_audio(origin: Origin, req: ChatRequest) -> BiometricTurn | None:
        if not req.owner_audio.strip():
            if req.speak_mode in {"browser", "both"}:
                logger.warning(
                    "Voice chat without Turn-1 PCM packet (session=%s speak_mode=%s)",
                    req.session_id,
                    req.speak_mode,
                )
            return None
        try:
            packet = base64.b64decode(req.owner_audio, validate=True)
        except (ValueError, TypeError):
            logger.warning("Invalid base64 owner_audio packet (session=%s)", req.session_id)
            return BiometricTurn(verified=False, attempted=True, reason="invalid_packet")
        result = await container.agent.approvals.audio.authorize_turn(origin, packet, req.message)
        logger.warning(
            "Turn-1 biometric check (session=%s bytes=%d): verified=%s reason=%s",
            req.session_id,
            len(packet),
            result.verified,
            result.reason or "ok",
        )
        return result

    @app.post("/v1/chat")
    async def chat(req: ChatRequest, request: Request, response: Response) -> dict[str, object]:
        voice = container.agent.voice_turn(req.message, req.speak_mode)
        device = _conversation_device(request, req.session_id)
        _set_device(response, request, device)
        biometric = await _verify_turn_audio(Origin("web", req.session_id, device), req)
        try:
            imgs = [
                ImageAttachment(media_type=i.media_type, base64_data=i.base64_data)
                for i in req.images
            ]
            reply = await container.agent.chat(
                req.message,
                session_id=req.session_id,
                channel="web",
                images=imgs,
                requested_tier=req.tier,
                voice=voice,
                device=device,
                biometric=biometric,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

        audio_url: str | None = None
        speaker_cast: dict[str, object] | None = None
        if voice.browser and not voice.announced:
            try:
                audio_url = await container.broadcaster.render_clip_url(
                    voice.spoken(reply.text), wait=False
                )
            except Exception as exc:
                logger.warning("Browser TTS scheduling failed: %s", exc)
        if voice.speaker and not voice.announced:
            speaker_cast = container.dispatch_house_speaker(voice.spoken(reply.text))

        return {
            "reply": reply.text,
            "project_slug": reply.project_slug,
            "project_name": reply.project_name,
            "model_used": reply.model_used,
            "provider": reply.provider,
            "tier": reply.tier,
            "tools_used": reply.tools_used,
            "usage": asdict(reply.usage),
            "audio_url": audio_url,
            "speaker_cast": speaker_cast,
            "biometric_verified": reply.biometric_authorized,
        }

    @app.post("/v1/chat/stream")
    async def chat_stream(req: ChatRequest, request: Request) -> StreamingResponse:
        """Stream LLM tokens via SSE while starting TTS on each completed sentence."""
        device = _conversation_device(request, req.session_id)
        imgs = [
            ImageAttachment(media_type=i.media_type, base64_data=i.base64_data) for i in req.images
        ]
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

        async def _producer() -> None:
            voice = container.agent.voice_turn(req.message, req.speak_mode)
            wants_browser = voice.browser
            wants_speaker = voice.speaker
            wants_voice = wants_browser or wants_speaker
            sentence_buf = ""
            turn_audio = TurnAudioStream(container.broadcaster)
            speaker_cast: dict[str, object] | None = None
            ack_sent = False
            turn_done = False
            has_delta_text = False
            active_tool: str | None = None
            active_tool_action = ""
            ack_task: asyncio.Task[None] | None = None

            async def _emit_voice_ack(*, delayed: bool) -> None:
                nonlocal ack_sent
                if not wants_voice or ack_sent or turn_done or turn_audio.started or has_delta_text:
                    return
                phrase = voice.acknowledgement(
                    active_tool,
                    active_tool_action,
                    container._last_voice_ack.get(req.session_id, ""),
                    delayed=delayed,
                )
                if not phrase:
                    return
                ack_sent = True
                if len(container._last_voice_ack) > 200:
                    container._last_voice_ack.clear()
                container._last_voice_ack[req.session_id] = phrase
                await queue.put({"type": "ack", "text": phrase})
                # The opening and the reply share the same playback on either device.
                await _push_voice_segment(phrase)

            async def _ack_watchdog() -> None:
                try:
                    await asyncio.sleep(ACK_DELAY_SECONDS)
                    await _emit_voice_ack(delayed=True)
                except asyncio.CancelledError:
                    return

            async def _push_voice_segment(piece: str) -> None:
                nonlocal speaker_cast
                if not wants_voice or voice.announced:
                    return
                was_started = turn_audio.started
                url = turn_audio.enqueue(piece)
                if url and not was_started:
                    if wants_browser:
                        await queue.put({"type": "audio", "index": 0, "url": url})
                    if wants_speaker:
                        speaker_cast = container.dispatch_clip_cast(turn_audio.turn_id)

            async def _on_tool(tool_name: str, tool_args: dict[str, Any] | None = None) -> None:
                nonlocal sentence_buf, active_tool, active_tool_action
                active_tool = tool_name
                active_tool_action = str((tool_args or {}).get("action") or "")
                if sentence_buf.strip() and wants_voice:
                    await _push_voice_segment(sentence_buf.strip())
                sentence_buf = ""
                await queue.put({"type": "tool", "name": tool_name})
                if _should_emit_early_tool_ack(tool_name, tool_args):
                    await _emit_voice_ack(delayed=False)

            async def _on_delta(delta: str) -> None:
                nonlocal sentence_buf, has_delta_text
                has_delta_text = True
                await queue.put({"type": "delta", "text": delta})
                if wants_voice and not voice.announced:
                    sentence_buf += voice.unspoken(delta)
                    # A complete short reply lets the synthesizer shape the whole utterance.
                    # During incremental generation, never separate a vocative at a comma.
                    if voice.finalized and len(sentence_buf) <= SPOKEN_BLOCK_CHARS:
                        await _push_voice_segment(sentence_buf)
                        sentence_buf = ""
                        return
                    ready, sentence_buf = split_ready_sentences(
                        sentence_buf,
                        min_chars=90,
                    )
                    for segment in ready:
                        await _push_voice_segment(segment)

            try:
                biometric = await _verify_turn_audio(Origin("web", req.session_id, device), req)
                if biometric and biometric.attempted and not biometric.verified:
                    voice.speaker_unverified = True
                if wants_voice:
                    ack_task = asyncio.create_task(_ack_watchdog(), name="voice-ack-watchdog")
                reply = await container.agent.chat(
                    req.message,
                    session_id=req.session_id,
                    channel="web",
                    images=imgs,
                    requested_tier=req.tier,
                    on_text_delta=_on_delta,
                    on_tool_start=_on_tool,
                    voice=voice,
                    device=device,
                    biometric=biometric,
                )
                turn_done = True
                if ack_task is not None and not ack_task.done():
                    ack_task.cancel()
                if wants_voice:
                    tail = (
                        voice.unspoken(reply.text) if not has_delta_text else sentence_buf.strip()
                    )
                    if tail:
                        await _push_voice_segment(tail)
                    await turn_audio.finish()

                waiting_owner = any(
                    p.origin.session == req.session_id and p.owner
                    for p in container.agent.approvals.pending.values()
                )
                await queue.put(
                    {
                        "type": "done",
                        "followup_id": reply.followup_id,
                        "project_slug": reply.project_slug,
                        "project_name": reply.project_name,
                        "reply": reply.text,
                        "model_used": reply.model_used,
                        "provider": reply.provider,
                        "tier": reply.tier,
                        "tools_used": reply.tools_used,
                        "usage": asdict(reply.usage),
                        "speaker_cast": speaker_cast,
                        "biometric_verified": reply.biometric_authorized,
                        "biometric_fallback": (
                            biometric.reason
                            if biometric
                            and biometric.attempted
                            and not biometric.verified
                            and waiting_owner
                            else ""
                        ),
                    }
                )
            except asyncio.CancelledError:
                turn_done = True
                if ack_task is not None and not ack_task.done():
                    ack_task.cancel()
                turn_audio.cancel()
                raise
            except Exception as exc:
                turn_done = True
                if ack_task is not None and not ack_task.done():
                    ack_task.cancel()
                turn_audio.cancel()
                await queue.put({"type": "error", "detail": str(exc)})
            finally:
                if ack_task is not None and not ack_task.done():
                    ack_task.cancel()
                await queue.put(None)

        async def _sse_events():
            worker = asyncio.create_task(_producer(), name="chat-sse")
            try:
                while True:
                    event = await queue.get()
                    if event is None:
                        break
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            finally:
                if not worker.done():
                    worker.cancel()

        stream = StreamingResponse(
            _sse_events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
        _set_device(stream, request, device)
        return stream

    @app.get("/v1/voice/alarm.wav")
    async def get_alarm_chime(range_header: str | None = Header(None, alias="Range")) -> Response:
        return _build_mp3_response(alarm_chime(), range_header, media_type="audio/wav")

    @app.get("/v1/voice/clips/{clip_id}.mp3")
    async def get_voice_clip(
        clip_id: str,
        range_header: str | None = Header(default=None, alias="Range"),
    ) -> Response:
        cached = container.clips.get(clip_id)
        if cached is not None:
            return _build_mp3_response(cached, range_header)

        stream_buf = container.clips.get_stream(clip_id)
        if stream_buf is not None and (range_header is None or range_header.strip() == "bytes=0-"):
            return StreamingResponse(
                stream_buf.iter_chunks(),
                media_type="audio/mpeg",
                headers={"Cache-Control": "no-store"},
            )

        try:
            audio = await container.clips.get_or_wait(clip_id)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Speech synthesis failed: {exc}") from exc
        if audio is None:
            raise HTTPException(status_code=404, detail="Audio clip not found or expired.")
        return _build_mp3_response(audio, range_header)

    @app.post("/v1/voice/speak")
    async def speak_aloud(req: SpeakRequest) -> dict[str, object]:
        try:
            result = await container.speak_serialized(
                req.text,
                media_player=req.media_player,
                voice=req.voice,
                rate=req.rate,
                pitch=req.pitch,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if not result.get("ok"):
            raise HTTPException(status_code=400, detail=str(result))
        return result

    @app.post("/v1/audio/speech")
    async def openai_audio_speech(
        req: OpenAISpeechRequest,
        authorization: str | None = Header(default=None),
    ) -> Response:
        _verify_assist_auth(authorization)
        audio = await container.broadcaster.synthesize_cached(req.input)
        return _build_mp3_response(audio, None)

    @app.post("/v1/chat/completions")
    async def openai_chat_completions(
        req: OpenAIChatCompletionRequest,
        authorization: str | None = Header(default=None),
    ) -> Any:
        _verify_assist_auth(authorization)
        user_text = _extract_last_user_text(req.messages)
        if not user_text:
            raise HTTPException(status_code=400, detail="No user message found in payload.")

        reply = await container.agent.chat(
            user_text,
            session_id=f"ha_assist:{req.user}" if req.user else "ha_assist",
            channel="ha_assist",
            device="assist" if cfg.assist_api_token.strip() else "",
        )
        completion_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        created = int(time_mod.time())

        if req.stream:

            async def event_stream():
                chunk_payload = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": reply.model_used or req.model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": VoiceTurn.spoken(reply.text)},
                            "finish_reason": "stop",
                        }
                    ],
                }
                yield f"data: {json.dumps(chunk_payload, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"

            return StreamingResponse(event_stream(), media_type="text/event-stream")

        return {
            "id": completion_id,
            "object": "chat.completion",
            "created": created,
            "model": reply.model_used or req.model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": VoiceTurn.spoken(reply.text)},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": reply.usage.input_tokens,
                "completion_tokens": reply.usage.output_tokens,
                "total_tokens": reply.usage.input_tokens + reply.usage.output_tokens,
            },
        }

    @app.get("/v1/protocols")
    async def list_protocols() -> dict[str, object]:
        return {
            "active": container.protocols.active_protocol,
            "protocols": [asdict(spec) for spec in container.protocols.list_protocols()],
        }

    @app.post("/v1/protocols/{name}/activate")
    async def activate_protocol(
        name: str,
        body: ProtocolActivateRequest | None = None,
    ) -> dict[str, object]:
        try:
            # A request body is not an authenticated approval. Use the chat proposal path.
            spec = container.protocols.activate(name, confirmed=False)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ConfirmationRequiredError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"active_protocol": spec.name, "spec": asdict(spec)}

    @app.get("/v1/home/lights")
    async def get_lights() -> dict[str, object]:
        if container.ha is None:
            raise HTTPException(
                status_code=503,
                detail="Home Assistant token is not configured in NEO_HA_TOKEN.",
            )
        states = await container.ha.get_lights_snapshot()
        return {"lights": [asdict(item) for item in states]}

    @app.post("/v1/home/lights")
    async def set_lights(req: LightCommandRequest) -> dict[str, object]:
        if container.ha is None:
            raise HTTPException(status_code=503, detail="Home Assistant token is not configured.")
        report = await container.ha.set_lights(
            req.target,
            turn_on=req.turn_on,
            brightness_pct=req.brightness_pct,
            color=req.color,
        )
        return asdict(report)

    @app.get("/v1/agenda")
    async def get_agenda() -> dict[str, object]:
        return {"items": await container.store.list_agenda_items(status="pending", limit=30)}

    @app.get("/v1/projects")
    async def get_projects(
        session_id: str = "hud_main", include_archived: bool = False
    ) -> dict[str, object]:
        status_filter = None if include_archived else "active"
        projects = await container.store.list_projects(status=status_filter)
        active = (await container.store.project_session(session_id)).get("project")
        return {
            "active_project": active,
            "projects": projects,
        }

    @app.post("/v1/projects/select")
    async def select_project(req: ProjectSelectRequest) -> dict[str, object]:
        clean_slug = (req.slug or "").strip()
        if not clean_slug:
            await container.store.set_project_session(req.session_id, None)
            return {"ok": True, "active_project": None}
        project = await container.store.find_project(clean_slug)
        if project is None:
            raise HTTPException(status_code=404, detail=f"Project not found: {clean_slug}")
        if project.get("status") != "active":
            project = await container.store.upsert_project(
                slug=project["slug"],
                name=project["name"],
                description=project.get("description", ""),
                repo_path=project.get("repo_path", ""),
                status="active",
            )
        await container.store.set_project_session(req.session_id, project["slug"])
        return {"ok": True, "active_project": project}

    @app.get("/v1/wake-schedules")
    async def get_wake_schedules() -> dict[str, object]:
        return {"schedules": await container.store.list_wake_schedules(enabled_only=False)}

    @app.get("/v1/events/digest")
    async def get_events_digest() -> dict[str, object]:
        return {"events": await container.store.get_queued_events(limit=30)}

    @app.get("/v1/infra/health")
    async def get_infra_health() -> dict[str, object]:
        report, _ = await container.watchdog.collect_report()
        return report

    @app.post("/v1/infra/watchdog/run")
    async def run_infra_watchdog() -> dict[str, object]:
        return await container.watchdog.run_once()

    @app.get("/v1/workshop/status")
    async def get_workshop_status() -> dict[str, object]:
        health = await container.workshop.sandbox_health()
        try:
            listing = container.workshop.list_files(".", max_depth=1, max_entries=50)
            projects = listing.get("entries", [])
        except Exception as exc:
            projects = [{"error": str(exc)}]
        return {**health, "entries": projects}

    @app.get("/v1/awx/status")
    async def get_awx_status() -> dict[str, object]:
        if not cfg.awx_configured:
            return {
                "ok": False,
                "configured": False,
                "error": "AWX is not configured (set NEO_AWX_URL and token/credentials in .env).",
            }
        try:
            ping = await container.awx.ping()
            return {"configured": True, "write_enabled": cfg.awx_allow_write, **ping}
        except Exception as exc:
            return {"ok": False, "configured": True, "error": str(exc)}

    @app.get("/v1/lab/status")
    async def get_lab_status() -> dict[str, object]:
        if not cfg.pve_lab_configured:
            return {
                "ok": False,
                "configured": False,
                "pool": cfg.pve_lab_pool,
                "vmid_range": f"{cfg.pve_lab_vmid_min}..{cfg.pve_lab_vmid_max}",
                "error": (
                    "Proxmox Lab API token not configured "
                    "(set NEO_PVE_LAB_TOKEN_ID and NEO_PVE_LAB_TOKEN_SECRET)."
                ),
            }
        try:
            overview = await container.pve_lab.inspect_overview()
            return {"configured": True, **overview}
        except Exception as exc:
            return {"ok": False, "configured": True, "error": str(exc)}

    @app.get("/v1/lab/ssh-key")
    async def get_lab_ssh_key() -> dict[str, object]:
        """Return the public key and fingerprint of neo_lab_ed25519 (never private key)."""
        try:
            return {"ok": True, **container.workshop.get_lab_ssh_public_key_info()}
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/v1/notifications")
    async def get_notifications() -> dict[str, object]:
        return {"notifications": [asdict(n) for n in container.scheduler.recent_notifications]}

    @app.get("/v1/jobs")
    async def list_jobs(status: str = "all", limit: int = 20) -> dict[str, object]:
        jobs = container.jobs.list_jobs(status=status, limit=limit)
        return {
            "active_count": container.jobs.active_count(),
            "jobs": [j.to_summary() for j in jobs],
        }

    @app.post("/v1/jobs")
    async def create_job(req: BackgroundJobRequest) -> dict[str, object]:
        try:
            job = container.jobs.spawn(
                title=req.title,
                objective=req.objective,
                tier=req.tier,
                notify_on_complete=req.notify_on_complete,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "job": job.to_summary(include_result=True)}

    @app.get("/v1/jobs/{job_id}")
    async def get_job(job_id: str) -> dict[str, object]:
        job = container.jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")
        return {"ok": True, "job": job.to_summary(include_result=True)}

    @app.post("/v1/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str) -> dict[str, object]:
        job = await container.jobs.cancel(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")
        return {"ok": True, "job": job.to_summary(include_result=True)}

    @app.post("/v1/briefing/trigger")
    async def trigger_briefing() -> dict[str, object]:
        text = await container.scheduler.build_morning_briefing(preview=True)
        return {
            "title": f"NEO | Buenos días, {cfg.user_title}",
            "body": text,
            "created_at": datetime.now(ZoneInfo(cfg.timezone)).isoformat(),
        }

    return app


app = create_app()
