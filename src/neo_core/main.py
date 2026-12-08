"""FastAPI entrypoint for NEO Core (Step 1 / Mark I)."""

import logging
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from neo_core import __version__
from neo_core.agent.loop import NeoAgent
from neo_core.channels.telegram import TelegramChannel
from neo_core.config import Settings, get_settings
from neo_core.core.protocols import ConfirmationRequiredError, ProtocolManager
from neo_core.core.scheduler import NeoScheduler
from neo_core.db.store import InMemoryStore, NeoStore, PostgresStore
from neo_core.llm.router import ImageAttachment, LLMRouter
from neo_core.tools.home_assistant import HomeAssistantClient
from neo_core.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)
_PACKAGE_ROOT = Path(__file__).resolve().parent
_REPO_ROOT = _PACKAGE_ROOT.parent.parent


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
    images: list[ImagePayload] = Field(default_factory=list)


class AppContainer:
    """Holds shared runtime services for the FastAPI application."""

    def __init__(self, settings: Settings, store: NeoStore | None = None) -> None:
        self.settings = settings
        self.protocols = ProtocolManager()
        self.router = LLMRouter(settings)
        self.ha = HomeAssistantClient(settings) if settings.ha_configured else None
        self._explicit_store = store
        self.store: NeoStore = store or InMemoryStore(timezone=settings.timezone)
        self.storage_backend = "memory" if store is None else type(store).__name__
        self.tools = ToolRegistry(settings, self.store, self.protocols, self.ha)
        self.agent = NeoAgent(
            settings, self.store, self.router, self.protocols, self.tools, self.ha
        )
        self.telegram = TelegramChannel(settings, self.agent)
        self.scheduler = NeoScheduler(
            settings,
            self.store,
            self.router,
            self.ha,
            on_notify=self.telegram.broadcast_notification,
        )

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

        self.tools = ToolRegistry(self.settings, self.store, self.protocols, self.ha)
        self.agent = NeoAgent(
            self.settings, self.store, self.router, self.protocols, self.tools, self.ha
        )
        self.telegram = TelegramChannel(self.settings, self.agent)
        self.scheduler = NeoScheduler(
            self.settings,
            self.store,
            self.router,
            self.ha,
            on_notify=self.telegram.broadcast_notification,
        )
        if enable_background:
            self.scheduler.start()
            self.telegram.start()

    async def close(self) -> None:
        """Release async resources cleanly on shutdown."""
        self.scheduler.stop()
        await self.telegram.stop()
        await self.router.close()
        if self.ha is not None:
            await self.ha.close()
        await self.store.close()


def create_app(
    settings: Settings | None = None,
    *,
    store: NeoStore | None = None,
    enable_background: bool = True,
) -> FastAPI:
    """Create and configure the NEO Core FastAPI application."""
    cfg = settings or get_settings()
    container = AppContainer(cfg, store=store)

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

    @app.get("/", response_class=HTMLResponse)
    async def hud() -> HTMLResponse:
        html_path = _PACKAGE_ROOT / "ui" / "index.html"
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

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
                "storage_backend": container.storage_backend,
            },
        }

    @app.post("/v1/chat")
    async def chat(req: ChatRequest) -> dict[str, object]:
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
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return {
            "reply": reply.text,
            "model_used": reply.model_used,
            "provider": reply.provider,
            "tier": reply.tier,
            "tools_used": reply.tools_used,
            "usage": asdict(reply.usage),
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
        confirmed = body.confirmed if body else False
        try:
            spec = container.protocols.activate(name, confirmed=confirmed)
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

    @app.get("/v1/wake-schedules")
    async def get_wake_schedules() -> dict[str, object]:
        return {"schedules": await container.store.list_wake_schedules(enabled_only=False)}

    @app.get("/v1/events/digest")
    async def get_events_digest() -> dict[str, object]:
        return {"events": await container.store.get_queued_events(limit=30)}

    @app.get("/v1/notifications")
    async def get_notifications() -> dict[str, object]:
        return {
            "notifications": [asdict(n) for n in container.scheduler.recent_notifications]
        }

    @app.post("/v1/briefing/trigger")
    async def trigger_briefing() -> dict[str, object]:
        text = await container.scheduler.build_morning_briefing()
        return {
            "title": f"NEO | Buenos días, {cfg.user_title}",
            "body": text,
            "created_at": datetime.now(ZoneInfo(cfg.timezone)).isoformat(),
        }

    return app


app = create_app()
