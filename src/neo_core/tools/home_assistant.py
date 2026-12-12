"""Home Assistant REST client with atomic action + physical-state verification."""

import asyncio
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

from neo_core.config import Settings
from neo_core.core.delivery import retry_connect

COLOR_NAME_MAP: frozenset[str] = frozenset(
    {"blue", "red", "green", "white", "purple", "pink", "yellow", "orange"}
)
COLOR_TEMP_PRESETS: dict[str, int] = {
    "warm": 2700,
    "neutral": 4000,
    "cool": 6000,
}
COLOR_ALIASES: dict[str, str] = {
    "calida": "warm",
    "cálida": "warm",
    "neutra": "neutral",
    "fria": "cool",
    "fría": "cool",
}
LIGHT_TARGET_ALIASES: dict[str, str] = {
    "primera": "kitchen_1",
    "segunda": "kitchen_2",
    "dicroico1": "spot_1",
    "dicroico2": "spot_2",
    "dicroico3": "spot_3",
    "entrada": "entrance",
    "cocina": "kitchen",
    "ambas": "kitchen",
    "salon": "living_room",
    "todas": "all",
    "todas_menos_salon": "all_except_living_room",
    "todas_menos_cocina": "all_except_kitchen",
    "todas_menos_entrada": "all_except_entrance",
    "salon_cocina": "living_room_kitchen",
    "salon_entrada": "living_room_entrance",
    "cocina_entrada": "kitchen_entrance",
}


@dataclass(frozen=True, slots=True)
class EntityState:
    """Normalized state of a single Home Assistant light entity."""

    entity_id: str
    state: str
    brightness_pct: int | None = None
    color_temp_kelvin: int | None = None


@dataclass(slots=True)
class LightActionReport:
    """Atomic execution and post-write verification report."""

    ok: bool
    target: str
    requested_state: str
    verified: list[EntityState] = field(default_factory=list)
    mismatches: list[EntityState] = field(default_factory=list)
    unavailable: list[EntityState] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _normalize_entity(payload: dict[str, Any], fallback_id: str = "") -> EntityState:
    attrs = payload.get("attributes") or {}
    raw_brightness = attrs.get("brightness")
    brightness_pct = (
        round(raw_brightness * 100 / 255)
        if isinstance(raw_brightness, int | float) and 0 <= raw_brightness <= 255
        else None
    )
    raw_kelvin = attrs.get("color_temp_kelvin")
    kelvin = int(raw_kelvin) if isinstance(raw_kelvin, int | float) else None
    return EntityState(
        entity_id=str(payload.get("entity_id") or fallback_id),
        state=str(payload.get("state") or "unknown"),
        brightness_pct=brightness_pct,
        color_temp_kelvin=kelvin,
    )


def _matches_request(
    current: EntityState,
    requested_state: str,
    brightness_pct: int | None,
) -> bool:
    if current.state != requested_state:
        return False
    if (
        requested_state == "on"
        and brightness_pct is not None
        and current.brightness_pct is not None
    ):
        return abs(current.brightness_pct - brightness_pct) <= 2
    return True


class HomeAssistantClient:
    """Async Home Assistant client that verifies hardware state within each tool call."""

    def __init__(
        self,
        settings: Settings,
        *,
        client: httpx.AsyncClient | None = None,
        verify_delay_s: float = 0.6,
        verify_attempts: int = 2,
    ) -> None:
        self._settings = settings
        self._verify_delay_s = verify_delay_s
        self._verify_attempts = max(1, verify_attempts)
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=settings.ha_url.rstrip("/"),
            timeout=settings.ha_timeout_seconds,
            headers={
                "Authorization": f"Bearer {settings.ha_token}",
                "Content-Type": "application/json",
            },
        )

    async def __aenter__(self) -> "HomeAssistantClient":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def close(self) -> None:
        """Close the HTTP client if owned by this instance."""
        if self._owns_client:
            await self._client.aclose()

    def resolve_entities(self, target: str) -> list[str]:
        """Resolve a target key (or alias) into Home Assistant entity IDs."""
        key = target.strip().lower()
        canonical = LIGHT_TARGET_ALIASES.get(key, key)
        if canonical not in self._settings.light_targets:
            valid = ", ".join(sorted(self._settings.light_targets))
            raise ValueError(f"Unknown light target {target!r}. Valid options: {valid}")
        return list(self._settings.light_targets[canonical])

    async def get_entity_state(self, entity_id: str) -> EntityState:
        """Fetch and normalize the current state of one Home Assistant entity."""
        resp = await self._client.get(f"/api/states/{quote(entity_id, safe='')}")
        resp.raise_for_status()
        return _normalize_entity(resp.json(), fallback_id=entity_id)

    async def get_lights_snapshot(self) -> list[EntityState]:
        """Fetch states for all configured Home Assistant lights in a single call."""
        resp = await self._client.get("/api/states")
        resp.raise_for_status()
        configured_ids = {
            eid for ids in self._settings.light_targets.values() for eid in ids
        }
        by_id = {
            item.get("entity_id"): _normalize_entity(item)
            for item in resp.json()
            if item.get("entity_id") in configured_ids
        }
        return [
            by_id.get(eid, EntityState(entity_id=eid, state="unknown"))
            for eid in sorted(configured_ids)
        ]

    async def set_lights(
        self,
        target: str,
        *,
        turn_on: bool,
        brightness_pct: int | None = None,
        color: str | None = None,
        color_temp_kelvin: int | None = None,
        transition_seconds: int = 0,
        retry_delays: tuple[int, ...] = (),
    ) -> LightActionReport:
        """Execute a light command and verify every affected entity atomically."""
        entity_ids = self.resolve_entities(target)
        if brightness_pct == 0:
            turn_on = False
            brightness_pct = None

        payload: dict[str, Any] = {"entity_id": entity_ids}
        if turn_on:
            if transition_seconds:
                payload["transition"] = transition_seconds
            if brightness_pct is not None:
                if not 1 <= brightness_pct <= 100:
                    raise ValueError("brightness_pct must be between 1 and 100.")
                payload["brightness_pct"] = brightness_pct
            if color:
                normalized_color = COLOR_ALIASES.get(color.strip().lower(), color.strip().lower())
                if normalized_color in COLOR_NAME_MAP:
                    payload["color_name"] = normalized_color
                elif normalized_color in COLOR_TEMP_PRESETS:
                    payload["color_temp_kelvin"] = COLOR_TEMP_PRESETS[normalized_color]
                else:
                    raise ValueError(f"Unsupported color option: {color!r}")
            elif color_temp_kelvin is not None:
                if not 2000 <= color_temp_kelvin <= 6500:
                    raise ValueError("color_temp_kelvin must be between 2000 and 6500.")
                payload["color_temp_kelvin"] = color_temp_kelvin

        service = "turn_on" if turn_on else "turn_off"
        requested_state = "on" if turn_on else "off"
        report = LightActionReport(ok=False, target=target, requested_state=requested_state)

        try:
            resp = await retry_connect(
                lambda: self._client.post(f"/api/services/light/{service}", json=payload),
                delays=retry_delays,
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            report.errors.append(f"Home Assistant write failed: {exc}")
            return report

        pending_ids = list(entity_ids)
        if transition_seconds and self._verify_delay_s:
            await asyncio.sleep(transition_seconds)
        observed_by_id: dict[str, EntityState] = {}

        for attempt in range(self._verify_attempts):
            if self._verify_delay_s > 0:
                await asyncio.sleep(self._verify_delay_s)

            next_pending: list[str] = []
            for eid in pending_ids:
                try:
                    current = await self.get_entity_state(eid)
                except httpx.HTTPError as exc:
                    if attempt == self._verify_attempts - 1:
                        report.errors.append(f"Verification failed for {eid}: {exc}")
                    else:
                        next_pending.append(eid)
                    continue

                observed_by_id[eid] = current
                if current.state in {"unavailable", "unknown"}:
                    continue
                if not _matches_request(current, requested_state, brightness_pct):
                    next_pending.append(eid)

            pending_ids = next_pending
            if not pending_ids:
                break

        for eid in entity_ids:
            current = observed_by_id.get(eid)
            if current is None:
                continue
            if current.state in {"unavailable", "unknown"}:
                report.unavailable.append(current)
            elif not _matches_request(current, requested_state, brightness_pct):
                report.mismatches.append(current)
            else:
                report.verified.append(current)

        report.ok = not (report.errors or report.unavailable or report.mismatches)
        return report

    async def trigger_wake_routine(
        self,
        *,
        light_target: str = "living_room",
        brightness_pct: int = 35,
        media_player_entity: str = "",
        media_source_id: str = "",
        lights_enabled: bool = True,
        transition_seconds: int = 0,
        color: str = "warm",
    ) -> dict[str, Any]:
        """Execute configured Home Assistant wake-up lights and optional media playback."""
        light_report = LightActionReport(ok=True, target=light_target, requested_state="skip")
        if lights_enabled:
            light_report = await self.set_lights(
                light_target,
                turn_on=True,
                brightness_pct=brightness_pct,
                color=color,
                transition_seconds=transition_seconds,
                retry_delays=(1, 3, 6),
            )
        media_triggered = False
        media_error: str | None = None

        if media_player_entity and media_source_id:
            try:
                resp = await self._client.post(
                    "/api/services/media_player/play_media",
                    json={
                        "entity_id": media_player_entity,
                        "media_content_id": media_source_id,
                        "media_content_type": "music",
                    },
                )
                resp.raise_for_status()
                media_triggered = True
            except httpx.HTTPError as exc:
                media_error = str(exc)

        return {
            "lights": {
                "ok": light_report.ok,
                "target": light_report.target,
                "verified_count": len(light_report.verified),
                "unavailable": [e.entity_id for e in light_report.unavailable],
                "mismatches": [e.entity_id for e in light_report.mismatches],
                "errors": light_report.errors,
            },
            "media": {
                "requested": bool(media_player_entity and media_source_id),
                "triggered": media_triggered,
                "error": media_error,
            },
        }

    async def calendar_events(self, entity_id: str, start: str, end: str) -> list[dict]:
        if entity_id not in self._settings.ha_calendars or not entity_id.startswith("calendar."):
            raise ValueError("Calendar not configured")
        resp = await self._client.get(
            f"/api/calendars/{quote(entity_id, safe='')}", params={"start": start, "end": end}
        )
        resp.raise_for_status()
        return resp.json()

    async def get_raw_entity(self, entity_id: str) -> dict[str, Any]:
        """Return raw state JSON for any Home Assistant entity (sensors, presence, etc.)."""
        resp = await self._client.get(f"/api/states/{quote(entity_id.strip(), safe='')}")
        resp.raise_for_status()
        return resp.json()

    async def get_party_status(self) -> dict[str, Any]:
        """Read current Party Controller mode, speed, brightness, and timer states."""
        controls = {
            "mode": "input_select.party_mode",
            "speed": "input_number.party_speed",
            "brightness": "input_number.party_brightness",
            "timer": "timer.party_timer",
        }
        out: dict[str, Any] = {}
        for label, eid in controls.items():
            try:
                data = await self.get_raw_entity(eid)
                out[label] = data.get("state")
            except httpx.HTTPError as exc:
                out[label] = f"error: {exc}"
        return out

    async def set_party_mode(
        self,
        *,
        mode: str | None = None,
        speed: float | None = None,
        brightness: int | None = None,
        timer_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Atomically configure Party Controller options and return observed status."""
        allowed_modes = {
            "Off", "Disco Sync", "Rainbow Wave", "Breath", "Neon Party",
            "Color Chase", "Chill Sunset", "Tapo Party", "Tapo Relax", "Navidad",
        }
        if brightness is not None:
            if not 10 <= brightness <= 100 or brightness % 5 != 0:
                raise ValueError("brightness must be 10..100 in steps of 5.")
            resp = await self._client.post(
                "/api/services/input_number/set_value",
                json={"entity_id": "input_number.party_brightness", "value": brightness},
            )
            resp.raise_for_status()

        if speed is not None:
            if not 0.5 <= speed <= 10 or (speed * 2) % 1 != 0:
                raise ValueError("speed interval must be 0.5..10 in steps of 0.5.")
            resp = await self._client.post(
                "/api/services/input_number/set_value",
                json={"entity_id": "input_number.party_speed", "value": speed},
            )
            resp.raise_for_status()

        if mode is not None:
            if mode not in allowed_modes:
                raise ValueError(f"Unsupported Party mode: {mode!r}")
            resp = await self._client.post(
                "/api/services/input_select/select_option",
                json={"entity_id": "input_select.party_mode", "option": mode},
            )
            resp.raise_for_status()
            if mode == "Off" and timer_seconds is None:
                timer_seconds = 0

        if timer_seconds is not None:
            if timer_seconds == 0:
                resp = await self._client.post(
                    "/api/services/timer/cancel",
                    json={"entity_id": "timer.party_timer"},
                )
            elif 1 <= timer_seconds <= 86400:
                resp = await self._client.post(
                    "/api/services/timer/start",
                    json={"entity_id": "timer.party_timer", "duration": timer_seconds},
                )
            else:
                raise ValueError("timer_seconds must be 0 (cancel) or 1..86400.")
            resp.raise_for_status()

        if self._verify_delay_s > 0:
            await asyncio.sleep(self._verify_delay_s)
        return {"ok": True, "observed": await self.get_party_status()}

    async def create_persistent_notification(
        self, title: str, message: str, notification_id: str = "neo_notice"
    ) -> None:
        """Send a persistent notification inside Home Assistant."""
        resp = await self._client.post(
            "/api/services/persistent_notification/create",
            json={"notification_id": notification_id, "title": title, "message": message},
        )
        resp.raise_for_status()

    async def play_audio_url(self, entity_id: str, url: str) -> None:
        """Cast an audio stream URL to a Home Assistant media_player (e.g. Google Cast)."""
        resp = await self._client.post(
            "/api/services/media_player/play_media",
            json={
                "entity_id": entity_id,
                "media_content_id": url,
                "media_content_type": "music",
            },
        )
        resp.raise_for_status()
