"""JARVIS-inspired Protocol catalog and Quiet Hours delivery policy."""

from dataclasses import dataclass
from datetime import time
from enum import StrEnum


class EventSeverity(StrEnum):
    """Severity levels for incoming system or home events."""

    INFO = "info"
    WARNING = "warning"
    HIGH = "high"
    CRITICAL = "critical"


class DeliveryAction(StrEnum):
    """How an incoming event should be handled given current state."""

    IMMEDIATE = "immediate"
    QUEUED_FOR_MORNING = "queued_for_morning"
    SILENT_LOG = "silent_log"


class ConfirmationRequiredError(RuntimeError):
    """Raised when a destructive or sensitive protocol lacks explicit user confirmation."""


@dataclass(frozen=True, slots=True)
class ProtocolSpec:
    """Definition of a named operational mode for NEO."""

    name: str
    description: str
    preferred_model_tier: str = "fast"
    forces_quiet_hours: bool | None = None
    private_mode: bool = False
    requires_confirmation: bool = False


DEFAULT_PROTOCOLS: dict[str, ProtocolSpec] = {
    "standard": ProtocolSpec(
        name="standard",
        description="Modo operativo normal equilibrado con respeto a Quiet Hours.",
        preferred_model_tier="fast",
    ),
    "deep_work": ProtocolSpec(
        name="deep_work",
        description=(
            "Modo taller/concentración: silencia avisos menores y prioriza el proyecto activo."
        ),
        preferred_model_tier="engineer",
        forces_quiet_hours=True,
    ),
    "away_guard": ProtocolSpec(
        name="away_guard",
        description="Modo fuera de casa: vigilancia doméstica activa y alertas directas al móvil.",
        preferred_model_tier="fast",
        forces_quiet_hours=False,
    ),
    "sleep_mode": ProtocolSpec(
        name="sleep_mode",
        description="Modo descanso: acumula eventos nocturnos para el parte matinal.",
        preferred_model_tier="fast",
        forces_quiet_hours=True,
    ),
    "incident_room": ProtocolSpec(
        name="incident_room",
        description=(
            "Sala de crisis: activa modelo ingeniero para diagnóstico rápido de infraestructura."
        ),
        preferred_model_tier="engineer",
        forces_quiet_hours=False,
    ),
    "private_server": ProtocolSpec(
        name="private_server",
        description="Servidor privado: enruta inferencia únicamente hacia el nodo local de Ollama.",
        preferred_model_tier="local",
        private_mode=True,
    ),
    "clean_slate": ProtocolSpec(
        name="clean_slate",
        description="Limpieza de contenedores experimentales y reinicio controlado de entorno.",
        preferred_model_tier="engineer",
        requires_confirmation=True,
    ),
}


def is_quiet_time(now_time: time, start: time, end: time) -> bool:
    """Return True if now_time falls within [start, end), supporting midnight wraparound."""
    if start == end:
        return False
    if start < end:
        return start <= now_time < end
    return now_time >= start or now_time < end


def decide_event_delivery(
    severity: EventSeverity,
    *,
    is_quiet: bool,
    user_away: bool = False,
    emergency_override: bool = False,
) -> DeliveryAction:
    """Decide whether an event interrupts immediately or waits for the morning briefing."""
    if is_quiet:
        if severity == EventSeverity.CRITICAL and (emergency_override or user_away):
            return DeliveryAction.IMMEDIATE
        return DeliveryAction.QUEUED_FOR_MORNING

    if severity == EventSeverity.INFO:
        return DeliveryAction.SILENT_LOG

    return DeliveryAction.IMMEDIATE


class ProtocolManager:
    """Tracks the active protocol, quiet-hours override, and active project."""

    def __init__(self, catalog: dict[str, ProtocolSpec] | None = None) -> None:
        self._catalog = catalog or DEFAULT_PROTOCOLS
        self.active_protocol: str = "standard"
        self.active_project: str | None = None

    @property
    def current_spec(self) -> ProtocolSpec:
        """Return the active ProtocolSpec."""
        return self._catalog[self.active_protocol]

    def list_protocols(self) -> list[ProtocolSpec]:
        """Return all registered protocols."""
        return list(self._catalog.values())

    def activate(self, name: str, *, confirmed: bool = False) -> ProtocolSpec:
        """Switch to the requested protocol, enforcing confirmation gates when required."""
        if name not in self._catalog:
            raise KeyError(f"Unknown protocol: {name!r}")
        spec = self._catalog[name]
        if spec.requires_confirmation and not confirmed:
            raise ConfirmationRequiredError(
                f"Protocol {name!r} requires explicit confirmation before execution."
            )
        self.active_protocol = name
        return spec

    def effective_quiet_hours(self, now_time: time, start: time, end: time) -> bool:
        """Evaluate whether quiet hours apply given schedule and active protocol override."""
        override = self.current_spec.forces_quiet_hours
        if override is not None:
            return override
        return is_quiet_time(now_time, start, end)
