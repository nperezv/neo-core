"""Proactive scheduler for reminders, conversational wake-ups, and morning briefings."""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from neo_core.config import Settings
from neo_core.db.store import NeoStore
from neo_core.llm.router import ChatMessage, LLMRouter, ModelTier
from neo_core.prompts.jarvis_persona import build_static_system_prompt
from neo_core.tools.home_assistant import HomeAssistantClient
from neo_core.tools.watchdog import InfraWatchdog, ProbeIssue
from neo_core.tools.weather import fetch_weather


@dataclass(frozen=True, slots=True)
class ProactiveNotification:
    """Message emitted proactively by NEO toward HUD, Telegram, or Home Assistant."""

    id: str
    kind: str
    title: str
    body: str
    created_at: str


def _parse_schedule_time(raw: str | time) -> time:
    if isinstance(raw, time):
        return raw
    parts = raw.strip().split(":")
    return time(hour=int(parts[0]), minute=int(parts[1]))


class NeoScheduler:
    """Runs background ticks for reminders and wake-up routines with morning digests."""

    def __init__(
        self,
        settings: Settings,
        store: NeoStore,
        router: LLMRouter,
        ha: HomeAssistantClient | None = None,
        on_notify: Callable[[ProactiveNotification], Awaitable[None]] | None = None,
        watchdog: InfraWatchdog | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._router = router
        self._ha = ha
        self._on_notify = on_notify
        self._watchdog = watchdog
        self._tz = ZoneInfo(settings.timezone)
        self._scheduler = AsyncIOScheduler(timezone=self._tz)
        self.recent_notifications: list[ProactiveNotification] = []

    def start(self) -> None:
        """Start periodic reminder, wake-schedule, and infrastructure watchdog jobs."""
        self._scheduler.add_job(
            self.check_due_reminders,
            "interval",
            seconds=20,
            id="neo_reminders",
            replace_existing=True,
        )
        self._scheduler.add_job(
            self.check_wake_schedules,
            "interval",
            seconds=30,
            id="neo_wakeups",
            replace_existing=True,
        )
        if self._watchdog is not None and self._settings.watchdog_enabled:
            self._scheduler.add_job(
                self.check_watchdog,
                "interval",
                seconds=self._settings.watchdog_interval_seconds,
                id="neo_watchdog",
                replace_existing=True,
            )
        self._scheduler.start()

    def stop(self) -> None:
        """Shut down the background scheduler cleanly."""
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

    async def _emit(self, notif: ProactiveNotification) -> None:
        self.recent_notifications.insert(0, notif)
        del self.recent_notifications[50:]
        if self._ha is not None:
            try:
                await self._ha.create_persistent_notification(
                    notif.title, notif.body, notification_id=notif.id
                )
            except Exception:
                pass
        if self._on_notify is not None:
            await self._on_notify(notif)

    async def emit_custom_notification(self, notif: ProactiveNotification) -> None:
        """Dispatch an explicit proactive notification through scheduler fan-out."""
        await self._emit(notif)

    async def emit_watchdog_alert(self, issue: ProbeIssue, when: datetime) -> None:
        """Dispatch an immediate Watchdog anomaly to HA persistent notifications and channels."""
        clean_id = issue.key.replace(":", "_")[:48]
        await self._emit(
            ProactiveNotification(
                id=f"neo_watchdog_{clean_id}",
                kind="infra_alert",
                title=f"NEO | Alerta ({issue.severity.value})",
                body=f"[{issue.source}] {issue.title}",
                created_at=when.astimezone(self._tz).isoformat(),
            )
        )

    async def check_watchdog(self) -> dict[str, Any] | None:
        """Execute one Watchdog sweep when enabled."""
        if self._watchdog is None:
            return None
        return await self._watchdog.run_once()

    async def check_due_reminders(self, *, now: datetime | None = None) -> int:
        """Claim and dispatch due reminders."""
        current = (now or datetime.now(self._tz)).astimezone(self._tz)
        due_items = await self._store.claim_due_reminders(current)
        for item in due_items:
            details = f"\n{item['details']}" if item.get("details") else ""
            await self._emit(
                ProactiveNotification(
                    id=f"neo_reminder_{item['id']}",
                    kind="reminder",
                    title="NEO | Recordatorio",
                    body=f"Señor, le recuerdo: {item['title']}{details}",
                    created_at=current.isoformat(),
                )
            )
        return len(due_items)

    async def check_wake_schedules(self, *, now: datetime | None = None) -> int:
        """Execute matching wake schedules and emit their morning briefing."""
        current = (now or datetime.now(self._tz)).astimezone(self._tz)
        iso_weekday = current.isoweekday()
        today_str = current.date().isoformat()
        schedules = await self._store.list_wake_schedules(enabled_only=True)
        triggered = 0

        for sched in schedules:
            if sched.get("one_shot_date") and sched["one_shot_date"] != today_str:
                continue
            if not sched.get("one_shot_date") and iso_weekday not in (
                sched.get("days_of_week") or []
            ):
                continue

            last_raw = sched.get("last_triggered_at")
            if last_raw:
                last_dt = datetime.fromisoformat(last_raw).astimezone(self._tz)
                if last_dt.date() == current.date():
                    continue

            target_time = _parse_schedule_time(sched["wake_time"])
            if current.hour == target_time.hour and current.minute == target_time.minute:
                await self.execute_wake_schedule(sched, now=current)
                triggered += 1

        return triggered

    async def execute_wake_schedule(
        self, sched: dict[str, Any], *, now: datetime | None = None
    ) -> ProactiveNotification:
        """Run Home Assistant wake actions and deliver the Morning Briefing."""
        current = (now or datetime.now(self._tz)).astimezone(self._tz)
        actions = sched.get("actions") or {}
        if isinstance(actions, str):
            actions = json.loads(actions)

        lights_cfg = actions.get("lights") or {}
        music_cfg = actions.get("music") or {}

        if self._ha is not None and lights_cfg.get("enabled", True):
            try:
                await self._ha.trigger_wake_routine(
                    light_target=lights_cfg.get("target", "living_room"),
                    brightness_pct=int(lights_cfg.get("brightness_pct", 40)),
                    media_player_entity=(
                        music_cfg.get("media_player", "") if music_cfg.get("enabled") else ""
                    ),
                    media_source_id=(
                        music_cfg.get("source", "") if music_cfg.get("enabled") else ""
                    ),
                )
            except Exception:
                pass

        briefing = await self.build_morning_briefing(now=current)
        await self._store.mark_wake_triggered(int(sched["id"]), current)
        notif = ProactiveNotification(
            id=f"neo_wake_{sched['id']}_{current.date().isoformat()}",
            kind="morning_briefing",
            title=f"NEO | Buenos días, {self._settings.user_title}",
            body=briefing,
            created_at=current.isoformat(),
        )
        await self._emit(notif)
        return notif

    async def build_morning_briefing(self, *, now: datetime | None = None) -> str:
        """Compile night events, weather advice, and today's agenda into a natural briefing."""
        current = (now or datetime.now(self._tz)).astimezone(self._tz)
        events = await self._store.get_queued_events(limit=30)
        agenda = await self._store.list_agenda_items(status="pending", limit=15)
        try:
            weather: dict[str, Any] = await fetch_weather(self._settings)
        except Exception as exc:
            weather = {"error": str(exc)}

        if events:
            await self._store.mark_events_delivered([int(e["id"]) for e in events], current)

        raw_payload = {
            "date": current.strftime("%Y-%m-%d %H:%M (%A)"),
            "night_events": events,
            "weather": weather,
            "pending_agenda": agenda,
        }

        if self._settings.llm_configured:
            try:
                resp = await self._router.complete(
                    [
                        ChatMessage(
                            role="user",
                            text=(
                                f"Compose the wake-up morning briefing in natural, calm "
                                f"{self._settings.user_language} with JARVIS tone. Summarize "
                                "any overnight events, current weather with practical clothing or "
                                "umbrella advice, and pending agenda items.\n\n"
                                f"VERIFIED DATA:\n{json.dumps(raw_payload, ensure_ascii=False)}"
                            ),
                        )
                    ],
                    system_prompt=build_static_system_prompt(self._settings),
                    tier=ModelTier.FAST,
                    max_tokens=900,
                )
                if resp.text:
                    return resp.text
            except Exception:
                pass

        return _format_fallback_briefing(self._settings.user_title, raw_payload)


def _format_fallback_briefing(user_title: str, data: dict[str, Any]) -> str:
    events = data["night_events"]
    weather = data["weather"]
    agenda = data["pending_agenda"]

    lines = [f"Buenos días, {user_title}. Resumen de {data['date']}:"]
    if events:
        lines.append("\nEventos de madrugada:")
        lines.extend(f"- [{e['severity']}] {e['source']}: {e['title']}" for e in events)
    else:
        lines.append("\nMadrugada tranquila, sin incidencias registradas.")

    if "current" in weather:
        cur = weather["current"]
        today = weather["today"]
        lines.append(
            f"\nClima en {weather['city']}: {cur['temperature_c']} °C ({cur['condition']}), "
            f"mín {today['temp_min_c']} °C / máx {today['temp_max_c']} °C."
        )
        lines.extend(f"- {tip}" for tip in weather.get("advice", []))

    if agenda:
        lines.append("\nAgenda pendiente:")
        lines.extend(f"- ({a['kind']}) {a['title']}" for a in agenda[:8])
    else:
        lines.append("\nAgenda despejada por ahora.")
    return "\n".join(lines)
