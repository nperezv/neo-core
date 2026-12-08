"""FastAPI entrypoint for NEO Core (Step 0 baseline)."""

from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from neo_core import __version__
from neo_core.config import Settings, get_settings
from neo_core.core.protocols import ConfirmationRequiredError, ProtocolManager
from neo_core.llm.router import LLMRouter
from neo_core.tools.home_assistant import HomeAssistantClient


class ProtocolActivateRequest(BaseModel):
    """Request body for protocol activation."""

    confirmed: bool = False


class AppContainer:
    """Holds shared runtime services for the FastAPI application."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.protocols = ProtocolManager()
        self.llm = LLMRouter(settings)
        self.ha = HomeAssistantClient(settings) if settings.ha_configured else None

    async def close(self) -> None:
        """Release async resources cleanly on shutdown."""
        await self.llm.close()
        if self.ha is not None:
            await self.ha.close()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the NEO Core FastAPI application."""
    cfg = settings or get_settings()
    container = AppContainer(cfg)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            yield
        finally:
            await container.close()

    app = FastAPI(
        title="NEO Core",
        version=__version__,
        description="Neural Executive Orchestrator — Núcleo JARVIS en Python",
        lifespan=lifespan,
    )
    app.state.container = container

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
                "llm_configured": cfg.llm_configured,
                "home_assistant_configured": cfg.ha_configured,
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

    return app


app = create_app()
