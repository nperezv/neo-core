"""Unified async persistence layer with PostgresStore (neo_v3) and InMemoryStore fallback."""

import json
import logging
from collections.abc import Callable
from copy import deepcopy
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

logger = logging.getLogger(__name__)

Routine = dict[str, Any]
# A mutation evaluates against locked, editable records. The primary result comes first.
RoutineEdit = Callable[[list[Routine]], list[Routine]]


def _wake_row(row: Routine) -> Routine:
    record = _normalize_row(row)
    if record.get("one_shot_date"):
        record["days_of_week"] = []
    return record


def _iso(val: Any) -> Any:
    if isinstance(val, datetime | date | time):
        return val.isoformat()
    return val


def _normalize_row(row: dict[str, Any]) -> dict[str, Any]:
    return {k: _iso(v) for k, v in row.items()}


def default_wake_actions() -> dict[str, Any]:
    """Return default Home Assistant wake-up actions payload."""
    return {
        "lights": {
            "enabled": True,
            "mode": "gradual",
            "target": "living_room",
            "brightness_pct": 40,
        },
        "music": {"enabled": False, "media_player": "", "source": ""},
        "morning_briefing": True,
        "include_night_events": True,
        "include_weather_advice": True,
    }


class NeoStore(Protocol):
    """Persistence interface shared by PostgresStore and InMemoryStore."""

    async def initialize(self) -> None: ...
    async def close(self) -> None: ...

    # Chat history
    async def append_message(
        self, session_id: str, role: str, content: str, channel: str = "web"
    ) -> None: ...
    async def get_recent_messages(
        self, session_id: str, limit: int = 16
    ) -> list[dict[str, Any]]: ...
    async def conversation_activity(self, channel: str, session_id: str) -> dict: ...
    async def save_conversation_activity(
        self, channel: str, session_id: str, activity: dict
    ) -> None: ...

    # Projects
    async def upsert_project(
        self,
        slug: str,
        name: str,
        description: str = "",
        repo_path: str = "",
        status: str = "active",
    ) -> dict[str, Any]: ...
    async def list_projects(
        self, status: str | None = "active", *, include_legacy: bool = False
    ) -> list[dict[str, Any]]: ...

    async def find_project(self, identifier: str) -> dict[str, Any] | None: ...
    async def delete_project(self, slug: str) -> dict[str, Any]: ...
    async def project_session(self, session_id: str) -> dict[str, Any]: ...
    async def set_project_session(self, session_id: str, slug: str | None) -> None: ...

    # Memories
    async def save_memory(
        self,
        kind: str,
        title: str,
        body: str,
        project_slug: str | None = None,
        source: str = "conversation",
    ) -> dict[str, Any]: ...
    async def search_memories(
        self,
        query: str = "",
        limit: int = 8,
        *,
        project_slug: str | None = None,
        general_only: bool = False,
    ) -> list[dict[str, Any]]: ...
    async def delete_memories(
        self,
        *,
        memory_id: int | None = None,
        query: str = "",
        project_slug: str | None = None,
        delete_all: bool = False,
    ) -> dict[str, Any]: ...
    async def purge_chat_history(
        self,
        session_id: str,
        *,
        query: str = "",
        clear_all: bool = False,
    ) -> int: ...

    # Agenda & reminders
    async def create_agenda_item(
        self,
        kind: str,
        title: str,
        due_at: datetime | None = None,
        details: str = "",
        project_slug: str | None = None,
    ) -> dict[str, Any]: ...
    async def list_agenda_items(
        self, status: str = "pending", limit: int = 20
    ) -> list[dict[str, Any]]: ...
    async def agenda_item(self, item_id: int) -> Routine | None: ...
    async def close_agenda_item(
        self, item_id: int, status: str, *, expected: Routine | None = None
    ) -> Routine | None: ...
    async def claim_due_reminders(self, now: datetime) -> list[dict[str, Any]]: ...
    async def edit_routines(self, edit: RoutineEdit) -> list[Routine]: ...
    async def alarm_preferences(self, scope: tuple[str, str]) -> dict[str, dict]: ...
    async def set_alarm_preferences(
        self, scope: tuple[str, str], period: str, options: dict | None
    ) -> None: ...
    async def claim_wake(self, row: Routine, now: datetime) -> bool: ...
    async def travel_reminders(self, start: datetime, end: datetime) -> list[Routine]: ...

    # Wake schedules
    async def create_wake_schedule(
        self,
        wake_time: time,
        *,
        label: str = "Primary Wake-up",
        days_of_week: list[int] | None = None,
        one_shot_date: date | None = None,
        actions: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...
    async def list_wake_schedules(self, enabled_only: bool = True) -> list[dict[str, Any]]: ...
    async def mark_wake_triggered(self, schedule_id: int, triggered_at: datetime) -> None: ...

    # Night events & morning digest
    async def enqueue_event(
        self,
        source: str,
        severity: str,
        title: str,
        delivery_status: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...
    async def get_queued_events(self, limit: int = 30) -> list[dict[str, Any]]: ...
    async def mark_events_delivered(self, event_ids: list[int], delivered_at: datetime) -> int: ...

    # Drafts (HITL)
    async def create_draft(
        self, channel: str, recipient: str, subject: str, body: str
    ) -> dict[str, Any]: ...
    async def list_drafts(
        self, status: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]: ...

    # Audit
    async def record_tool_audit(
        self,
        session_id: str,
        model_used: str,
        tool_name: str,
        ok: bool,
        duration_ms: int,
        summary: dict[str, Any] | None = None,
    ) -> None: ...


class InMemoryStore:
    """Zero-dependency async store for local dev and unit tests without PostgreSQL."""

    def __init__(self, timezone: str = "Europe/Madrid") -> None:
        self._tz = ZoneInfo(timezone)
        self._seq: dict[str, int] = {}
        self.chat_history: list[dict[str, Any]] = []
        self._activity: dict[tuple[str, str], dict] = {}
        self.projects: dict[str, dict[str, Any]] = {}
        self.project_sessions: dict[str, dict[str, Any]] = {}
        self.memories: list[dict[str, Any]] = []
        self.agenda: list[dict[str, Any]] = []
        self.wake_schedules: list[dict[str, Any]] = []
        self._alarm_preferences: dict[tuple[str, str], dict[str, dict]] = {}
        self.events_queue: list[dict[str, Any]] = []
        self.drafts: list[dict[str, Any]] = []
        self.tool_audit: list[dict[str, Any]] = []

    def _next_id(self, table: str) -> int:
        val = self._seq.get(table, 0) + 1
        self._seq[table] = val
        return val

    def _now(self) -> datetime:
        return datetime.now(self._tz)

    async def initialize(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def append_message(
        self, session_id: str, role: str, content: str, channel: str = "web"
    ) -> None:
        self.chat_history.append(
            {
                "id": self._next_id("chat"),
                "session_id": session_id,
                "role": role,
                "content": content,
                "channel": channel,
                "created_at": self._now().isoformat(),
            }
        )

    async def get_recent_messages(self, session_id: str, limit: int = 16) -> list[dict[str, Any]]:
        filtered = [m for m in self.chat_history if m["session_id"] == session_id]
        return filtered[-limit:]

    async def conversation_activity(self, channel: str, session_id: str) -> dict:
        return dict(self._activity.get((channel, session_id), {}))

    async def save_conversation_activity(
        self, channel: str, session_id: str, activity: dict
    ) -> None:
        self._activity[channel, session_id] = dict(activity)

    async def upsert_project(
        self,
        slug: str,
        name: str,
        description: str = "",
        repo_path: str = "",
        status: str = "active",
    ) -> dict[str, Any]:
        now_iso = self._now().isoformat()
        existing = self.projects.get(slug)
        if existing:
            existing.update(
                {
                    "name": name,
                    "description": description or existing["description"],
                    "repo_path": repo_path or existing["repo_path"],
                    "status": status,
                    "updated_at": now_iso,
                }
            )
            return dict(existing)

        record = {
            "id": self._next_id("projects"),
            "slug": slug,
            "name": name,
            "description": description,
            "repo_path": repo_path,
            "status": status,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        self.projects[slug] = record
        return dict(record)

    async def list_projects(
        self, status: str | None = "active", *, include_legacy: bool = False
    ) -> list[dict[str, Any]]:
        items = [
            p
            for p in self.projects.values()
            if include_legacy or not str(p.get("slug", "")).startswith("private:")
        ]
        if status:
            items = [p for p in items if p["status"] == status]
        return items

    async def save_memory(
        self,
        kind: str,
        title: str,
        body: str,
        project_slug: str | None = None,
        source: str = "conversation",
    ) -> dict[str, Any]:
        now_iso = self._now().isoformat()
        record = {
            "id": self._next_id("memories"),
            "project_slug": project_slug,
            "kind": kind,
            "title": title,
            "body": body,
            "source": source,
            "created_at": now_iso,
        }
        self.memories.append(record)
        return dict(record)

    async def find_project(self, identifier: str) -> dict[str, Any] | None:
        cleaned = identifier.strip().lower()
        if not cleaned:
            return None
        if cleaned in self.projects and not cleaned.startswith("private:"):
            return dict(self.projects[cleaned])
        for proj in self.projects.values():
            if (
                not str(proj.get("slug", "")).startswith("private:")
                and proj["name"].strip().lower() == cleaned
            ):
                return dict(proj)
        return None

    async def delete_project(self, slug: str) -> dict[str, Any]:
        proj = self.projects.pop(slug, None)
        if proj is None:
            return {"deleted": False, "slug": slug}
        for state in self.project_sessions.values():
            if state.get("slug") == slug:
                state["slug"] = None
        before_mems = len(self.memories)
        self.memories = [m for m in self.memories if m.get("project_slug") != slug]
        hist_prefix = f"project:{slug}"
        legacy_prefix = f"project/{proj['id']}/"
        before_msgs = len(self.chat_history)
        self.chat_history = [
            m
            for m in self.chat_history
            if m.get("session_id") != hist_prefix
            and not str(m.get("session_id", "")).startswith(legacy_prefix)
        ]
        return {
            "deleted": True,
            "slug": slug,
            "name": proj["name"],
            "memories_deleted": before_mems - len(self.memories),
            "messages_deleted": before_msgs - len(self.chat_history),
        }

    async def project_session(self, session_id: str) -> dict[str, Any]:
        slug = self.project_sessions.get(session_id, {}).get("slug")
        proj = self.projects.get(slug) if slug else None
        return {"project": dict(proj) if proj else None}

    async def set_project_session(self, session_id: str, slug: str | None) -> None:
        self.project_sessions[session_id] = {"slug": slug}

    async def search_memories(
        self,
        query: str = "",
        limit: int = 8,
        *,
        project_slug: str | None = None,
        general_only: bool = False,
    ) -> list[dict[str, Any]]:
        terms = [t.lower() for t in query.split() if t.strip()]
        matches = []
        for m in reversed(self.memories):
            slug = m.get("project_slug")
            if project_slug is not None and slug != project_slug:
                continue
            if project_slug is None and general_only and slug is not None:
                continue
            hay = f"{m['title']} {m['body']} {slug or ''}".lower()
            if not terms or any(term in hay for term in terms):
                matches.append(m)
            if len(matches) >= limit:
                break
        return matches

    async def delete_memories(
        self,
        *,
        memory_id: int | None = None,
        query: str = "",
        project_slug: str | None = None,
        delete_all: bool = False,
    ) -> dict[str, Any]:
        cleaned = query.strip()
        terms = [t.lower() for t in cleaned.split() if t.strip()]
        kept: list[dict[str, Any]] = []
        removed: list[dict[str, Any]] = []
        for item in self.memories:
            if project_slug is not None and item.get("project_slug") != project_slug:
                kept.append(item)
                continue
            matched = False
            if memory_id is not None:
                matched = int(item["id"]) == int(memory_id)
            elif delete_all:
                matched = True
            elif terms:
                hay = f"{item['title']} {item['body']} {item.get('project_slug') or ''}".lower()
                matched = all(t in hay for t in terms)
            if matched:
                removed.append(item)
            else:
                kept.append(item)
        self.memories = kept
        return {
            "deleted": len(removed),
            "titles": [str(m["title"]) for m in removed[:20]],
        }

    async def purge_chat_history(
        self,
        session_id: str,
        *,
        query: str = "",
        clear_all: bool = False,
    ) -> int:
        cleaned = query.strip().lower()
        before = len(self.chat_history)
        if clear_all:
            self.chat_history = [m for m in self.chat_history if m.get("session_id") != session_id]
        elif cleaned:
            self.chat_history = [
                m
                for m in self.chat_history
                if not (
                    m.get("session_id") == session_id
                    and cleaned in str(m.get("content", "")).lower()
                )
            ]
        return before - len(self.chat_history)

    async def create_agenda_item(
        self,
        kind: str,
        title: str,
        due_at: datetime | None = None,
        details: str = "",
        project_slug: str | None = None,
    ) -> dict[str, Any]:
        record = {
            "id": self._next_id("agenda"),
            "kind": kind,
            "title": title,
            "details": details,
            "project_slug": project_slug,
            "due_at": due_at.isoformat() if due_at else None,
            "status": "pending",
            "created_at": self._now().isoformat(),
            "closed_at": None,
        }
        self.agenda.append(record)
        return dict(record)

    async def list_agenda_items(
        self, status: str = "pending", limit: int = 20
    ) -> list[dict[str, Any]]:
        items = (
            self.agenda if status == "all" else [a for a in self.agenda if a["status"] == status]
        )
        return items[:limit]

    async def agenda_item(self, item_id: int) -> Routine | None:
        return deepcopy(next((r for r in self.agenda if r["id"] == item_id), None))

    async def close_agenda_item(
        self, item_id: int, status: str, *, expected: Routine | None = None
    ) -> Routine | None:
        for item in self.agenda:
            if item["id"] == item_id and item["status"] == "pending":
                if expected is not None and item != expected:
                    return None
                item["status"] = status
                item["closed_at"] = self._now().isoformat()
                return dict(item)
        return None

    async def claim_due_reminders(self, now: datetime) -> list[dict[str, Any]]:
        claimed: list[dict[str, Any]] = []
        for item in self.agenda:
            if item.get("actions", {}).get("paused"):
                continue
            if item["kind"] != "reminder" or item["status"] != "pending":
                continue
            due_raw = item.get("due_at")
            if not due_raw:
                continue
            due_dt = datetime.fromisoformat(due_raw)
            if due_dt <= now:
                item["status"] = "notified"
                item["closed_at"] = now.isoformat()
                claimed.append(dict(item))
        return claimed

    async def travel_reminders(self, start: datetime, end: datetime) -> list[Routine]:
        return [
            deepcopy(r)
            for r in self.agenda
            if r["kind"] == "reminder"
            and r["status"] == "pending"
            and r.get("actions", {}).get("route")
            and not r["actions"].get("paused")
            and start < datetime.fromisoformat(r["due_at"]) <= end
        ]

    async def alarm_preferences(self, scope: tuple[str, str]) -> dict[str, dict]:
        return deepcopy(self._alarm_preferences.get(scope, {}))

    async def set_alarm_preferences(
        self, scope: tuple[str, str], period: str, options: dict | None
    ) -> None:
        prefs = self._alarm_preferences.setdefault(scope, {})
        if options is None:
            prefs.pop(period, None)
        else:
            prefs[period] = deepcopy(options)

    async def edit_routines(self, edit: RoutineEdit) -> list[Routine]:
        # No await points between snapshot and commit, matching the SQL transaction.
        reminders = [r for r in self.agenda if r["kind"] == "reminder" and r["status"] == "pending"]
        alarms = [
            _wake_row(r) for r in self.wake_schedules if r["enabled"] or r["actions"].get("paused")
        ]
        changed = edit(deepcopy(reminders + alarms))
        for r in changed:
            agenda = "kind" in r
            records = self.agenda if agenda else self.wake_schedules
            if "id" not in r:
                r["id"] = self._next_id("agenda" if agenda else "wake")
                r["created_at"] = self._now().isoformat()
                records.append(deepcopy(r))
            else:
                next(x for x in records if x["id"] == r["id"]).update(deepcopy(r))
        return deepcopy(changed)

    async def claim_wake(self, row: Routine, now: datetime) -> bool:
        for current in self.wake_schedules:
            if current["enabled"] and _wake_row(current) == row:
                await self.mark_wake_triggered(current["id"], now)
                return True
        return False

    async def create_wake_schedule(
        self,
        wake_time: time,
        *,
        label: str = "Primary Wake-up",
        days_of_week: list[int] | None = None,
        one_shot_date: date | None = None,
        actions: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        record = {
            "id": self._next_id("wake"),
            "label": label,
            "wake_time": wake_time.strftime("%H:%M:%S"),
            "days_of_week": []
            if one_shot_date
            else (days_of_week if days_of_week is not None else [1, 2, 3, 4, 5]),
            "one_shot_date": one_shot_date.isoformat() if one_shot_date else None,
            "enabled": True,
            "actions": actions or default_wake_actions(),
            "last_triggered_at": None,
            "created_at": self._now().isoformat(),
        }
        self.wake_schedules.append(record)
        return dict(record)

    async def list_wake_schedules(self, enabled_only: bool = True) -> list[dict[str, Any]]:
        if enabled_only:
            return [_wake_row(w) for w in self.wake_schedules if w["enabled"]]
        return [_wake_row(w) for w in self.wake_schedules]

    async def mark_wake_triggered(self, schedule_id: int, triggered_at: datetime) -> None:
        for w in self.wake_schedules:
            if w["id"] == schedule_id:
                w["last_triggered_at"] = triggered_at.isoformat()
                if w.get("one_shot_date"):
                    w["enabled"] = False

    async def enqueue_event(
        self,
        source: str,
        severity: str,
        title: str,
        delivery_status: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        record = {
            "id": self._next_id("events"),
            "source": source,
            "severity": severity,
            "title": title,
            "payload": payload or {},
            "delivery_status": delivery_status,
            "occurred_at": self._now().isoformat(),
            "delivered_at": None,
        }
        self.events_queue.append(record)
        return dict(record)

    async def get_queued_events(self, limit: int = 30) -> list[dict[str, Any]]:
        queued = [
            e
            for e in self.events_queue
            if e["delivery_status"] in {"queued_for_morning", "pending"}
        ]
        return queued[:limit]

    async def mark_events_delivered(self, event_ids: list[int], delivered_at: datetime) -> int:
        id_set = set(event_ids)
        count = 0
        for e in self.events_queue:
            if e["id"] in id_set:
                e["delivery_status"] = "delivered"
                e["delivered_at"] = delivered_at.isoformat()
                count += 1
        return count

    async def create_draft(
        self, channel: str, recipient: str, subject: str, body: str
    ) -> dict[str, Any]:
        record = {
            "id": self._next_id("drafts"),
            "channel": channel,
            "recipient": recipient,
            "subject": subject,
            "body": body,
            "status": "pending_review",
            "created_at": self._now().isoformat(),
        }
        self.drafts.append(record)
        return dict(record)

    async def list_drafts(self, status: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        items = [d for d in reversed(self.drafts) if not status or d["status"] == status]
        return items[:limit]

    async def record_tool_audit(
        self,
        session_id: str,
        model_used: str,
        tool_name: str,
        ok: bool,
        duration_ms: int,
        summary: dict[str, Any] | None = None,
    ) -> None:
        self.tool_audit.append(
            {
                "id": self._next_id("audit"),
                "session_id": session_id,
                "model_used": model_used,
                "tool_name": tool_name,
                "ok": ok,
                "duration_ms": duration_ms,
                "summary": summary or {},
                "created_at": self._now().isoformat(),
            }
        )


class PostgresStore:
    """Async PostgreSQL repository backed by schema neo_v3."""

    def __init__(self, dsn: str, schema_sql_path: Path | None = None) -> None:
        self._dsn = dsn
        self._schema_sql_path = schema_sql_path
        self._pool: AsyncConnectionPool | None = None

    async def initialize(self) -> None:
        self._pool = AsyncConnectionPool(
            conninfo=self._dsn,
            min_size=1,
            max_size=6,
            open=False,
            kwargs={"row_factory": dict_row},
        )
        await self._pool.open()
        if self._schema_sql_path and self._schema_sql_path.exists():
            sql = self._schema_sql_path.read_text(encoding="utf-8")
            async with self._pool.connection() as conn:
                await conn.execute(sql)
            logger.info("Initialized PostgreSQL schema from %s", self._schema_sql_path)
        else:
            logger.warning("PostgreSQL schema file not found: %s", self._schema_sql_path)

    async def close(self) -> None:
        if self._pool:
            await self._pool.close()
            self._pool = None

    def _require_pool(self) -> AsyncConnectionPool:
        if self._pool is None:
            raise RuntimeError("PostgresStore has not been initialized.")
        return self._pool

    async def append_message(
        self, session_id: str, role: str, content: str, channel: str = "web"
    ) -> None:
        pool = self._require_pool()
        async with pool.connection() as conn:
            await conn.execute(
                "INSERT INTO neo_v3.chat_history (session_id, role, content, channel) "
                "VALUES (%s, %s, %s, %s)",
                (session_id, role, content, channel),
            )

    async def get_recent_messages(self, session_id: str, limit: int = 16) -> list[dict[str, Any]]:
        pool = self._require_pool()
        async with pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id, session_id, role, content, channel, created_at "
                "FROM neo_v3.chat_history WHERE session_id = %s "
                "ORDER BY id DESC LIMIT %s",
                (session_id, limit),
            )
            rows = await cur.fetchall()
        return [_normalize_row(r) for r in reversed(rows)]

    async def conversation_activity(self, channel: str, session_id: str) -> dict:
        async with self._require_pool().connection() as conn:
            cur = await conn.execute(
                "SELECT activity FROM neo_v3.conversation_activity "
                "WHERE channel=%s AND session_id=%s AND updated_at > now() - interval '2 days'",
                (channel, session_id),
            )
            row = await cur.fetchone()
        return row["activity"] if row else {}

    async def save_conversation_activity(
        self, channel: str, session_id: str, activity: dict
    ) -> None:
        async with self._require_pool().connection() as conn:
            await conn.execute(
                "INSERT INTO neo_v3.conversation_activity (channel, session_id, activity) "
                "VALUES (%s,%s,%s::jsonb) ON CONFLICT (channel, session_id) DO UPDATE "
                "SET activity=EXCLUDED.activity, updated_at=now()",
                (channel, session_id, json.dumps(activity)),
            )

    async def upsert_project(
        self,
        slug: str,
        name: str,
        description: str = "",
        repo_path: str = "",
        status: str = "active",
    ) -> dict[str, Any]:
        pool = self._require_pool()
        async with pool.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO neo_v3.projects (slug, name, description, repo_path, status)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (slug) DO UPDATE SET
                    name = EXCLUDED.name,
                    description = CASE WHEN EXCLUDED.description <> '' THEN EXCLUDED.description
                                       ELSE neo_v3.projects.description END,
                    repo_path = CASE WHEN EXCLUDED.repo_path <> '' THEN EXCLUDED.repo_path
                                     ELSE neo_v3.projects.repo_path END,
                    status = EXCLUDED.status,
                    updated_at = now()
                RETURNING id, slug, name, description, repo_path, status, created_at, updated_at
                """,
                (slug, name, description, repo_path, status),
            )
            row = await cur.fetchone()
        return _normalize_row(row) if row else {}

    async def list_projects(
        self, status: str | None = "active", *, include_legacy: bool = False
    ) -> list[dict[str, Any]]:
        pool = self._require_pool()
        legacy_filter = "" if include_legacy else "slug NOT LIKE 'private:%%'"
        async with pool.connection() as conn:
            if status and legacy_filter:
                cur = await conn.execute(
                    "SELECT id, slug, name, description, repo_path, status, created_at, updated_at "
                    "FROM neo_v3.projects WHERE status = %s AND slug NOT LIKE 'private:%%' "
                    "ORDER BY updated_at DESC",
                    (status,),
                )
            elif status:
                cur = await conn.execute(
                    "SELECT id, slug, name, description, repo_path, status, created_at, updated_at "
                    "FROM neo_v3.projects WHERE status = %s ORDER BY updated_at DESC",
                    (status,),
                )
            elif legacy_filter:
                cur = await conn.execute(
                    "SELECT id, slug, name, description, repo_path, status, created_at, updated_at "
                    "FROM neo_v3.projects WHERE slug NOT LIKE 'private:%%' "
                    "ORDER BY updated_at DESC"
                )
            else:
                cur = await conn.execute(
                    "SELECT id, slug, name, description, repo_path, status, created_at, updated_at "
                    "FROM neo_v3.projects ORDER BY updated_at DESC"
                )
            rows = await cur.fetchall()
        return [_normalize_row(r) for r in rows]

    async def save_memory(
        self,
        kind: str,
        title: str,
        body: str,
        project_slug: str | None = None,
        source: str = "conversation",
    ) -> dict[str, Any]:
        pool = self._require_pool()
        async with pool.connection() as conn:
            project_id = None
            if project_slug:
                pcur = await conn.execute(
                    "SELECT id FROM neo_v3.projects WHERE slug = %s", (project_slug,)
                )
                prow = await pcur.fetchone()
                if prow:
                    project_id = prow["id"]
            cur = await conn.execute(
                """
                INSERT INTO neo_v3.memories (project_id, kind, title, body, source)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING id, project_id, kind, title, body, source, created_at
                """,
                (project_id, kind, title, body, source),
            )
            row = await cur.fetchone()
        return _normalize_row(row) if row else {}

    async def find_project(self, identifier: str) -> dict[str, Any] | None:
        cleaned = identifier.strip().lower()
        if not cleaned:
            return None
        pool = self._require_pool()
        async with pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id, slug, name, description, repo_path, status, created_at, updated_at "
                "FROM neo_v3.projects "
                "WHERE (slug = %s OR lower(name) = %s) AND slug NOT LIKE 'private:%%' "
                "ORDER BY updated_at DESC LIMIT 1",
                (cleaned, cleaned),
            )
            row = await cur.fetchone()
        return _normalize_row(row) if row else None

    async def delete_project(self, slug: str) -> dict[str, Any]:
        pool = self._require_pool()
        async with pool.connection() as conn:
            pcur = await conn.execute(
                "SELECT id, slug, name FROM neo_v3.projects WHERE slug = %s",
                (slug,),
            )
            prow = await pcur.fetchone()
            if not prow:
                return {"deleted": False, "slug": slug}
            pid = int(prow["id"])
            await conn.execute(
                "UPDATE neo_v3.project_sessions SET project_slug = NULL WHERE project_slug = %s",
                (slug,),
            )
            mcur = await conn.execute(
                "DELETE FROM neo_v3.memories WHERE project_id = %s",
                (pid,),
            )
            ccur = await conn.execute(
                "DELETE FROM neo_v3.chat_history WHERE session_id = %s OR session_id LIKE %s",
                (f"project:{slug}", f"project/{pid}/%"),
            )
            await conn.execute("DELETE FROM neo_v3.projects WHERE id = %s", (pid,))
        return {
            "deleted": True,
            "slug": slug,
            "name": str(prow["name"]),
            "memories_deleted": mcur.rowcount or 0,
            "messages_deleted": ccur.rowcount or 0,
        }

    async def project_session(self, session_id: str) -> dict[str, Any]:
        async with self._require_pool().connection() as conn:
            cur = await conn.execute(
                """SELECT p.id, p.slug, p.name, p.description, p.repo_path, p.status,
                          p.created_at, p.updated_at
                   FROM neo_v3.project_sessions s
                   LEFT JOIN neo_v3.projects p ON p.slug = s.project_slug
                   WHERE s.session_id = %s""",
                (session_id,),
            )
            row = await cur.fetchone()
        if not row or not row.get("slug"):
            return {"project": None}
        return {"project": _normalize_row(row)}

    async def set_project_session(self, session_id: str, slug: str | None) -> None:
        async with self._require_pool().connection() as conn:
            await conn.execute(
                """INSERT INTO neo_v3.project_sessions (session_id, project_slug)
                   VALUES (%s, %s)
                   ON CONFLICT (session_id) DO UPDATE SET
                     project_slug = EXCLUDED.project_slug""",
                (session_id, slug),
            )

    async def search_memories(
        self,
        query: str = "",
        limit: int = 8,
        *,
        project_slug: str | None = None,
        general_only: bool = False,
    ) -> list[dict[str, Any]]:
        pool = self._require_pool()
        cleaned = query.strip()
        if project_slug is not None:
            scope = "p.slug = %s"
            params: tuple[Any, ...] = (project_slug,)
        elif general_only:
            scope = "m.project_id IS NULL"
            params = ()
        else:
            scope = "TRUE"
            params = ()
        async with pool.connection() as conn:
            if not cleaned:
                cur = await conn.execute(
                    f"""
                    SELECT m.id, m.project_id, p.slug AS project_slug, m.kind,
                           m.title, m.body, m.source, m.created_at
                    FROM neo_v3.memories m
                    LEFT JOIN neo_v3.projects p ON p.id = m.project_id
                    WHERE {scope}
                    ORDER BY m.id DESC
                    LIMIT %s
                    """,
                    (*params, limit),
                )
            else:
                cur = await conn.execute(
                    f"""
                    SELECT m.id, m.project_id, p.slug AS project_slug, m.kind,
                           m.title, m.body, m.source, m.created_at
                    FROM neo_v3.memories m
                    LEFT JOIN neo_v3.projects p ON p.id = m.project_id
                    WHERE {scope}
                      AND (m.search_tsv @@ websearch_to_tsquery('spanish', %s)
                           OR m.title ILIKE %s OR m.body ILIKE %s)
                    ORDER BY ts_rank(m.search_tsv, websearch_to_tsquery('spanish', %s)) DESC,
                             m.created_at DESC
                    LIMIT %s
                    """,
                    (*params, cleaned, f"%{cleaned}%", f"%{cleaned}%", cleaned, limit),
                )
            rows = await cur.fetchall()
        return [_normalize_row(r) for r in rows]

    async def delete_memories(
        self,
        *,
        memory_id: int | None = None,
        query: str = "",
        project_slug: str | None = None,
        delete_all: bool = False,
    ) -> dict[str, Any]:
        pool = self._require_pool()
        cleaned = query.strip()
        async with pool.connection() as conn:
            scope_sql = ""
            scope_params: list[Any] = []
            if project_slug is not None:
                scope_sql = "project_id IN (SELECT id FROM neo_v3.projects WHERE slug = %s)"
                scope_params.append(project_slug)

            if memory_id is not None:
                clauses = ["id = %s"]
                params: list[Any] = [int(memory_id)]
                if scope_sql:
                    clauses.append(scope_sql)
                    params.extend(scope_params)
            elif delete_all:
                clauses = [scope_sql] if scope_sql else ["TRUE"]
                params = scope_params
            elif cleaned:
                clauses = [
                    "(title ILIKE %s OR body ILIKE %s "
                    "OR search_tsv @@ websearch_to_tsquery('spanish', %s))"
                ]
                params = [f"%{cleaned}%", f"%{cleaned}%", cleaned]
                if scope_sql:
                    clauses.append(scope_sql)
                    params.extend(scope_params)
            else:
                return {"deleted": 0, "titles": []}

            where_clause = " AND ".join(clauses)
            cur = await conn.execute(
                f"DELETE FROM neo_v3.memories WHERE {where_clause} RETURNING title",
                tuple(params),
            )
            rows = await cur.fetchall()
        titles = [str(r["title"]) for r in rows[:20]]
        return {"deleted": len(rows), "titles": titles}

    async def purge_chat_history(
        self,
        session_id: str,
        *,
        query: str = "",
        clear_all: bool = False,
    ) -> int:
        pool = self._require_pool()
        cleaned = query.strip()
        async with pool.connection() as conn:
            if clear_all:
                cur = await conn.execute(
                    "DELETE FROM neo_v3.chat_history WHERE session_id = %s",
                    (session_id,),
                )
                return cur.rowcount or 0
            if cleaned:
                cur = await conn.execute(
                    "DELETE FROM neo_v3.chat_history WHERE session_id = %s AND content ILIKE %s",
                    (session_id, f"%{cleaned}%"),
                )
                return cur.rowcount or 0
        return 0

    async def create_agenda_item(
        self,
        kind: str,
        title: str,
        due_at: datetime | None = None,
        details: str = "",
        project_slug: str | None = None,
    ) -> dict[str, Any]:
        pool = self._require_pool()
        async with pool.connection() as conn:
            project_id = None
            if project_slug:
                pcur = await conn.execute(
                    "SELECT id FROM neo_v3.projects WHERE slug = %s", (project_slug,)
                )
                prow = await pcur.fetchone()
                if prow:
                    project_id = prow["id"]
            cur = await conn.execute(
                """
                INSERT INTO neo_v3.agenda (project_id, kind, title, due_at, details)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING id, project_id, kind, title, due_at, details, status, created_at
                """,
                (project_id, kind, title, due_at, details),
            )
            row = await cur.fetchone()
        return _normalize_row(row) if row else {}

    async def list_agenda_items(
        self, status: str = "pending", limit: int = 20
    ) -> list[dict[str, Any]]:
        pool = self._require_pool()
        async with pool.connection() as conn:
            if status == "all":
                cur = await conn.execute(
                    "SELECT id, kind, title, due_at, details, status, created_at, actions "
                    "FROM neo_v3.agenda ORDER BY due_at ASC NULLS LAST, id DESC LIMIT %s",
                    (limit,),
                )
            else:
                cur = await conn.execute(
                    "SELECT id, kind, title, due_at, details, status, created_at, actions "
                    "FROM neo_v3.agenda WHERE status = %s "
                    "ORDER BY due_at ASC NULLS LAST, id DESC LIMIT %s",
                    (status, limit),
                )
            rows = await cur.fetchall()
        return [_normalize_row(r) for r in rows]

    async def agenda_item(self, item_id: int) -> Routine | None:
        async with self._require_pool().connection() as conn:
            cur = await conn.execute("SELECT * FROM neo_v3.agenda WHERE id=%s", (item_id,))
            row = await cur.fetchone()
        return _normalize_row(row) if row else None

    async def close_agenda_item(
        self, item_id: int, status: str, *, expected: Routine | None = None
    ) -> Routine | None:
        pool = self._require_pool()
        async with pool.connection() as conn:
            if expected is not None:
                cur = await conn.execute(
                    "SELECT * FROM neo_v3.agenda WHERE id=%s FOR UPDATE", (item_id,)
                )
                current = await cur.fetchone()
                if not current or _normalize_row(current) != expected:
                    return None
            cur = await conn.execute(
                """
                UPDATE neo_v3.agenda SET status = %s, closed_at = now()
                WHERE id = %s AND status = 'pending' AND %s IN ('completed', 'cancelled')
                RETURNING id, kind, title, status, closed_at
                """,
                (status, item_id, status),
            )
            row = await cur.fetchone()
        return _normalize_row(row) if row else None

    async def claim_due_reminders(self, now: datetime) -> list[dict[str, Any]]:
        pool = self._require_pool()
        async with pool.connection() as conn:
            cur = await conn.execute(
                """
                WITH due AS (
                    SELECT id FROM neo_v3.agenda
                    WHERE kind = 'reminder' AND status = 'pending' AND due_at <= %s
                      AND NOT actions @> '{"paused": true}'
                    ORDER BY due_at, id FOR UPDATE SKIP LOCKED
                )
                UPDATE neo_v3.agenda a
                SET status = 'notified', closed_at = %s
                FROM due WHERE a.id = due.id
                RETURNING a.id, a.title, a.details, a.due_at, a.status, a.actions
                """,
                (now, now),
            )
            rows = await cur.fetchall()
        return [_normalize_row(r) for r in rows]

    async def create_wake_schedule(
        self,
        wake_time: time,
        *,
        label: str = "Primary Wake-up",
        days_of_week: list[int] | None = None,
        one_shot_date: date | None = None,
        actions: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        pool = self._require_pool()
        days = (
            [] if one_shot_date else (days_of_week if days_of_week is not None else [1, 2, 3, 4, 5])
        )
        action_json = json.dumps(actions or default_wake_actions())
        async with pool.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO neo_v3.wake_schedules
                    (label, wake_time, days_of_week, one_shot_date, actions)
                VALUES (%s, %s, %s, %s, %s::jsonb)
                RETURNING id, label, wake_time, days_of_week, one_shot_date, enabled,
                          actions, last_triggered_at, created_at
                """,
                (label, wake_time, days, one_shot_date, action_json),
            )
            row = await cur.fetchone()
        return _normalize_row(row) if row else {}

    async def list_wake_schedules(self, enabled_only: bool = True) -> list[dict[str, Any]]:
        pool = self._require_pool()
        async with pool.connection() as conn:
            if enabled_only:
                cur = await conn.execute(
                    "SELECT id, label, wake_time, days_of_week, one_shot_date, enabled, "
                    "actions, last_triggered_at FROM neo_v3.wake_schedules "
                    "WHERE enabled = true ORDER BY wake_time"
                )
            else:
                cur = await conn.execute(
                    "SELECT id, label, wake_time, days_of_week, one_shot_date, enabled, "
                    "actions, last_triggered_at FROM neo_v3.wake_schedules ORDER BY wake_time"
                )
            rows = await cur.fetchall()
        return [_wake_row(r) for r in rows]

    async def claim_wake(self, row: Routine, now: datetime) -> bool:
        # Compare the selected revision before touching any device. Concurrent ticks,
        # a pause or an edit in between the SELECT and UPDATE must not fire it.
        async with self._require_pool().connection() as conn:
            cur = await conn.execute(
                """
                UPDATE neo_v3.wake_schedules
                SET last_triggered_at = %s, enabled = one_shot_date IS NULL
                WHERE id = %s AND enabled AND wake_time = %s AND label = %s
                  AND last_triggered_at IS NOT DISTINCT FROM %s
                  AND one_shot_date IS NOT DISTINCT FROM %s
                  AND (one_shot_date IS NOT NULL OR days_of_week = %s::smallint[])
                  AND actions = %s::jsonb
                """,
                (
                    now,
                    row["id"],
                    time.fromisoformat(row["wake_time"]),
                    row["label"],
                    datetime.fromisoformat(row["last_triggered_at"])
                    if row["last_triggered_at"]
                    else None,
                    date.fromisoformat(row["one_shot_date"]) if row["one_shot_date"] else None,
                    row["days_of_week"],
                    json.dumps(row["actions"]),
                ),
            )
            return cur.rowcount == 1

    async def travel_reminders(self, start: datetime, end: datetime) -> list[Routine]:
        async with self._require_pool().connection() as conn:
            cur = await conn.execute(
                """
                SELECT id, title, due_at, actions FROM neo_v3.agenda
                WHERE kind='reminder' AND status='pending' AND actions ? 'route'
                  AND NOT actions @> '{"paused":true}' AND due_at > %s AND due_at <= %s
                """,
                (start, end),
            )
            return [_normalize_row(r) for r in await cur.fetchall()]

    async def alarm_preferences(self, scope: tuple[str, str]) -> dict[str, dict]:
        async with self._require_pool().connection() as conn:
            cur = await conn.execute(
                "SELECT period, options FROM neo_v3.alarm_preferences "
                "WHERE session_id=%s AND project_slug=%s",
                scope,
            )
            return {r["period"]: r["options"] for r in await cur.fetchall()}

    async def set_alarm_preferences(
        self, scope: tuple[str, str], period: str, options: dict | None
    ) -> None:
        async with self._require_pool().connection() as conn:
            if options is None:
                await conn.execute(
                    "DELETE FROM neo_v3.alarm_preferences "
                    "WHERE session_id=%s AND project_slug=%s AND period=%s",
                    (*scope, period),
                )
            else:
                await conn.execute(
                    """INSERT INTO neo_v3.alarm_preferences
                       (session_id, project_slug, period, options) VALUES (%s, %s, %s, %s::jsonb)
                       ON CONFLICT (session_id, project_slug, period)
                       DO UPDATE SET options = EXCLUDED.options""",
                    (*scope, period, json.dumps(options)),
                )

    async def edit_routines(self, edit: RoutineEdit) -> list[Routine]:
        async with self._require_pool().connection() as conn:
            # Serialize even two simultaneous creates when no matching row exists yet.
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('neo_v3.routines'))")
            cur = await conn.execute(
                "SELECT id, kind, title, details, due_at, status, actions, project_id, "
                "(SELECT slug FROM neo_v3.projects p WHERE p.id=project_id) AS project_slug "
                "FROM neo_v3.agenda WHERE kind='reminder' AND status='pending' FOR UPDATE"
            )
            rows = [_normalize_row(r) for r in await cur.fetchall()]
            cur = await conn.execute(
                "SELECT * FROM neo_v3.wake_schedules WHERE enabled OR "
                "actions @> '{\"paused\":true}' FOR UPDATE"
            )
            rows.extend(_wake_row(r) for r in await cur.fetchall())
            output = []
            for r in edit(rows):
                actions = json.dumps(r["actions"])
                if "kind" in r:
                    values = (
                        r["title"],
                        r["details"],
                        datetime.fromisoformat(r["due_at"]),
                        r["status"],
                        actions,
                    )
                    if "id" in r:
                        cur = await conn.execute(
                            """UPDATE neo_v3.agenda SET title=%s, details=%s, due_at=%s,
                               status=%s, actions=%s::jsonb,
                               closed_at=CASE WHEN %s THEN now() ELSE NULL END
                               WHERE id=%s RETURNING *""",
                            (*values, r["status"] == "cancelled", r["id"]),
                        )
                    else:
                        cur = await conn.execute(
                            """INSERT INTO neo_v3.agenda
                               (kind,title,details,due_at,status,actions,project_id)
                               VALUES ('reminder',%s,%s,%s,%s,%s::jsonb,
                                 COALESCE(%s::bigint,
                                   (SELECT id FROM neo_v3.projects WHERE slug=%s)))
                               RETURNING *""",
                            (*values, r.get("project_id"), r.get("project_slug")),
                        )
                    output.append(_normalize_row(await cur.fetchone()))
                else:
                    values = (
                        r["label"],
                        time.fromisoformat(r["wake_time"]),
                        r["days_of_week"],
                        date.fromisoformat(r["one_shot_date"]) if r["one_shot_date"] else None,
                        r["enabled"],
                        actions,
                    )
                    if "id" in r:
                        cur = await conn.execute(
                            """UPDATE neo_v3.wake_schedules SET label=%s,wake_time=%s,
                               days_of_week=%s,one_shot_date=%s,enabled=%s,actions=%s::jsonb
                               WHERE id=%s RETURNING *""",
                            (*values, r["id"]),
                        )
                    else:
                        cur = await conn.execute(
                            """INSERT INTO neo_v3.wake_schedules
                               (label,wake_time,days_of_week,one_shot_date,enabled,actions)
                               VALUES (%s,%s,%s,%s,%s,%s::jsonb) RETURNING *""",
                            values,
                        )
                    output.append(_wake_row(await cur.fetchone()))
            return output

    async def mark_wake_triggered(self, schedule_id: int, triggered_at: datetime) -> None:
        pool = self._require_pool()
        async with pool.connection() as conn:
            await conn.execute(
                """
                UPDATE neo_v3.wake_schedules
                SET last_triggered_at = %s,
                    enabled = CASE WHEN one_shot_date IS NOT NULL THEN false ELSE enabled END
                WHERE id = %s
                """,
                (triggered_at, schedule_id),
            )

    async def enqueue_event(
        self,
        source: str,
        severity: str,
        title: str,
        delivery_status: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        normalized_status = {
            "pending": "pending",
            "queued_for_morning": "queued_for_morning",
            "delivered": "delivered",
            "dismissed": "dismissed",
            "immediate": "pending",
            "digest": "queued_for_morning",
            "silent_log": "dismissed",
        }.get(str(delivery_status).strip().lower(), "pending")
        pool = self._require_pool()
        async with pool.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO neo_v3.events_queue (source, severity, title, payload, delivery_status)
                VALUES (%s, %s, %s, %s::jsonb, %s)
                RETURNING id, source, severity, title, payload, delivery_status, occurred_at
                """,
                (source, severity, title, json.dumps(payload or {}), normalized_status),
            )
            row = await cur.fetchone()
        return _normalize_row(row) if row else {}

    async def get_queued_events(self, limit: int = 30) -> list[dict[str, Any]]:
        pool = self._require_pool()
        async with pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT id, source, severity, title, payload, delivery_status, occurred_at
                FROM neo_v3.events_queue
                WHERE delivery_status IN ('queued_for_morning', 'pending')
                ORDER BY occurred_at ASC LIMIT %s
                """,
                (limit,),
            )
            rows = await cur.fetchall()
        return [_normalize_row(r) for r in rows]

    async def mark_events_delivered(self, event_ids: list[int], delivered_at: datetime) -> int:
        if not event_ids:
            return 0
        pool = self._require_pool()
        async with pool.connection() as conn:
            cur = await conn.execute(
                """
                UPDATE neo_v3.events_queue
                SET delivery_status = 'delivered', delivered_at = %s
                WHERE id = ANY(%s)
                """,
                (delivered_at, event_ids),
            )
            return cur.rowcount or 0

    async def create_draft(
        self, channel: str, recipient: str, subject: str, body: str
    ) -> dict[str, Any]:
        pool = self._require_pool()
        async with pool.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO neo_v3.drafts (channel, recipient, subject, body, status)
                VALUES (%s, %s, %s, %s, 'pending_review')
                RETURNING id, channel, recipient, subject, body, status, created_at
                """,
                (channel, recipient, subject, body),
            )
            row = await cur.fetchone()
        return _normalize_row(row) if row else {}

    async def list_drafts(self, status: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        pool = self._require_pool()
        async with pool.connection() as conn:
            if status:
                cur = await conn.execute(
                    "SELECT id, channel, recipient, subject, body, status, created_at "
                    "FROM neo_v3.drafts WHERE status = %s ORDER BY id DESC LIMIT %s",
                    (status, limit),
                )
            else:
                cur = await conn.execute(
                    "SELECT id, channel, recipient, subject, body, status, created_at "
                    "FROM neo_v3.drafts ORDER BY id DESC LIMIT %s",
                    (limit,),
                )
            rows = await cur.fetchall()
        return [_normalize_row(r) for r in rows]

    async def record_tool_audit(
        self,
        session_id: str,
        model_used: str,
        tool_name: str,
        ok: bool,
        duration_ms: int,
        summary: dict[str, Any] | None = None,
    ) -> None:
        pool = self._require_pool()
        async with pool.connection() as conn:
            await conn.execute(
                """
                INSERT INTO neo_v3.tool_audit
                    (session_id, model_used, tool_name, ok, duration_ms, summary)
                VALUES (%s, %s, %s, %s, %s, %s::jsonb)
                """,
                (session_id, model_used, tool_name, ok, duration_ms, json.dumps(summary or {})),
            )
