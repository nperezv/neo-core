"""Tool registry wiring schemas and deterministic executors for NEO."""

from __future__ import annotations

import json
import re
import time as time_mod
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from neo_core.config import Settings
from neo_core.core.approvals import protection
from neo_core.core.conversation import words
from neo_core.core.day_plan import day_plan
from neo_core.core.incident_digest import spoken_incidents, summarize_events
from neo_core.core.local_schedule import local_datetime
from neo_core.core.projects import normalize_project_slug, project_history_session
from neo_core.core.protocols import (
    ConfirmationRequiredError,
    EventSeverity,
    ProtocolManager,
    decide_event_delivery,
)
from neo_core.core.routines import Routines, routine_fields, routine_tool
from neo_core.db.store import NeoStore
from neo_core.llm.router import ToolDefinition
from neo_core.tools.awx import AWXClient, audit_ansible_playbook, scaffold_awx_bundle
from neo_core.tools.home_assistant import HomeAssistantClient
from neo_core.tools.lab_missions import LabMissionManager
from neo_core.tools.proxmox_lab import ProxmoxLabOrchestrator
from neo_core.tools.watchdog import InfraWatchdog
from neo_core.tools.weather import WMO_CODES, fetch_weather
from neo_core.tools.web import fetch_url, web_search
from neo_core.tools.workspace import WorkspaceWorkshop
from neo_core.voice.tts import VoiceBroadcaster

if TYPE_CHECKING:
    from neo_core.core.jobs import BackgroundJobManager


def _parse_iso_dt(raw: str, tz: ZoneInfo) -> datetime:
    dt = datetime.fromisoformat(raw.strip())
    return dt if dt.tzinfo else dt.replace(tzinfo=tz)


@dataclass(slots=True)
class TurnReadings:
    """One local clock and weather snapshot per request, including multi-tool turns."""

    now: datetime
    question: str
    weather: dict | None = None

    async def forecast(self, cfg: Settings) -> dict:
        if self.weather is None:
            try:
                self.weather = await fetch_weather(cfg)
            except Exception:
                self.weather = {"error": "unavailable"}
        return self.weather

    def briefing_weather(self, weather: dict) -> dict:
        if weather.get("error"):
            return weather
        question = words(self.question)
        without_daypart = re.sub(r"\b(?:esta|la|cada|de) manana\b", "", question)
        tomorrow = bool(re.search(r"\bmanana\b", without_daypart))
        late_preview = self.now.hour >= 20 and not re.search(
            r"\b(hoy|esta noche|ahora)\b", question
        )
        target = self.now.date() + timedelta(days=int(tomorrow or late_preview))
        daily = weather.get("forecast_days") or {}
        dates = daily.get("time") or []
        forecast = {}
        if target.isoformat() in dates:
            index = dates.index(target.isoformat())
            for key, label in [
                ("temperature_2m_min", "minimum_c"),
                ("temperature_2m_max", "maximum_c"),
                ("precipitation_probability_max", "rain_probability_pct"),
                ("weather_code", "condition"),
            ]:
                values = daily.get(key) or []
                if index < len(values):
                    value = values[index]
                    forecast[label] = WMO_CODES.get(value) if key == "weather_code" else value
        elif target == self.now.date():
            forecast = weather.get("today", {})
        return {
            "city": weather.get("city"),
            "observed_date": self.now.date().isoformat(),
            "current": weather.get("current", {}),
            "forecast_date": target.isoformat(),
            "forecast": forecast or {"error": "unavailable"},
        }

    def upcoming(self, rows: list[dict]) -> list[dict]:
        items = []
        for row in rows:
            if (row.get("actions") or {}).get("paused"):
                continue
            due = None
            if row.get("due_at"):
                try:
                    due = local_datetime(row["due_at"], self.now)
                except ValueError:
                    continue
                if due < self.now:
                    continue
            items.append(
                {
                    "kind": row["kind"],
                    "title": row["title"],
                    "due_at": due.isoformat(timespec="minutes") if due else None,
                }
            )
        return sorted(items, key=lambda a: a["due_at"] or "z")[:15]


class ToolRegistry:
    """Exposes deterministic tools to the cognitive loop and audits every invocation."""

    def __init__(
        self,
        settings: Settings,
        store: NeoStore,
        protocols: ProtocolManager,
        ha: HomeAssistantClient | None = None,
        broadcaster: VoiceBroadcaster | None = None,
        watchdog: InfraWatchdog | None = None,
        workshop: WorkspaceWorkshop | None = None,
        awx: AWXClient | None = None,
        jobs: BackgroundJobManager | None = None,
        pve_lab: ProxmoxLabOrchestrator | None = None,
        lab_missions: LabMissionManager | None = None,
        speak: Callable[..., Awaitable[dict]] | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._protocols = protocols
        self._ha = ha
        self._broadcaster = broadcaster
        self._speak = speak
        self._watchdog = watchdog
        self._workshop = workshop or WorkspaceWorkshop(settings)
        self._awx = awx or AWXClient(settings)
        self._jobs = jobs
        self._pve_lab = pve_lab or ProxmoxLabOrchestrator(
            settings, protocols, workshop=self._workshop
        )
        self._lab_missions = lab_missions or LabMissionManager(settings, self._pve_lab)
        self._tz = ZoneInfo(settings.timezone)
        self.routines = Routines(settings, store)
        self.recent_deliveries: Callable[[], list[dict]] = lambda: []
        self.telegram_connection: Callable[[], dict] = lambda: {}

    def set_job_manager(self, jobs: BackgroundJobManager) -> None:
        """Bind the background job manager after NeoAgent initialization."""
        self._jobs = jobs

    def definitions(self) -> list[ToolDefinition]:
        """Return JSON Schema tool definitions for the LLM."""
        target_keys = sorted(self._settings.light_targets)
        return [
            ToolDefinition(
                name="control_lights",
                description=(
                    "Turn on, turn off, or adjust brightness/color of Home Assistant lights "
                    "and atomically verify physical state in the same call. Valid targets: "
                    + ", ".join(target_keys)
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "target": {"type": "string", "enum": target_keys},
                        "turn_on": {"type": "boolean"},
                        "brightness_pct": {"type": "integer", "minimum": 0, "maximum": 100},
                        "color": {
                            "type": "string",
                            "description": (
                                "warm (2700K), neutral (4000K), cool (6000K), or blue, red, "
                                "green, white, purple, pink, yellow, orange"
                            ),
                        },
                    },
                    "required": ["target", "turn_on"],
                },
            ),
            ToolDefinition(
                name="get_lights_status",
                description="Fetch the live state of all six configured smart lights.",
                input_schema={"type": "object", "properties": {}},
            ),
            ToolDefinition(
                name="party_control",
                description=(
                    "Control or inspect the global Party Controller mode (Off, Disco Sync, "
                    "Rainbow Wave, Breath, Neon Party, Color Chase, Chill Sunset, Tapo Party, "
                    "Tapo Relax, Navidad), speed (0.5-10s), brightness (10-100 step 5), or timer."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["status", "set"]},
                        "mode": {"type": "string"},
                        "speed": {"type": "number"},
                        "brightness": {"type": "integer"},
                        "timer_seconds": {"type": "integer"},
                    },
                    "required": ["action"],
                },
            ),
            ToolDefinition(
                name="get_ha_entity",
                description="Inspect the raw state JSON of any Home Assistant entity.",
                input_schema={
                    "type": "object",
                    "properties": {"entity_id": {"type": "string"}},
                    "required": ["entity_id"],
                },
            ),
            ToolDefinition(
                name="get_weather",
                description=(
                    "Fetch current weather and 3-day forecast for the configured city "
                    "(Open-Meteo) with practical clothing/rain advice."
                ),
                input_schema={"type": "object", "properties": {}},
            ),
            ToolDefinition(
                name="create_agenda_item",
                description=(
                    "Create a new task, event, or one-time reminder with optional "
                    "actions. For an existing reminder use manage_routine update."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string", "enum": ["task", "event", "reminder"]},
                        **routine_fields(self._settings),
                        "title": {"type": "string"},
                        "due_at_iso": {
                            "type": "string",
                            "description": "ISO 8601 timestamp (required for event/reminder).",
                        },
                        "details": {"type": "string"},
                        "project_slug": {"type": "string"},
                    },
                    "required": ["kind", "title"],
                },
            ),
            ToolDefinition(
                name="list_agenda_items",
                description="List agenda items filtered by status.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "status": {
                            "type": "string",
                            "enum": ["pending", "completed", "cancelled", "notified", "all"],
                        },
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    },
                },
            ),
            ToolDefinition(
                name="close_agenda_item",
                description="Mark a pending task, event, or reminder as completed or cancelled.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "item_id": {"type": "integer"},
                        "status": {"type": "string", "enum": ["completed", "cancelled"]},
                    },
                    "required": ["item_id", "status"],
                },
            ),
            ToolDefinition(
                name="schedule_wake_up",
                description=(
                    "Schedule a conversational wake-up alarm (recurring by weekday "
                    "1=Monday..7=Sunday or one-shot date) with lights, music, and briefing flags."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "wake_time_hhmm": {"type": "string", "description": "Time in HH:MM"},
                        "label": {"type": "string"},
                        "days_of_week": {
                            "type": "array",
                            "items": {"type": "integer", "minimum": 1, "maximum": 7},
                        },
                        "one_shot_date": {"type": "string", "description": "Optional YYYY-MM-DD"},
                        **routine_fields(self._settings),
                    },
                    "required": ["wake_time_hhmm"],
                },
            ),
            ToolDefinition(
                name="get_day_plan",
                description="Read configured HA calendars and optionally estimate departure "
                "from a configured live travel time route and ISO arrival time.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "date": {"type": "string", "description": "Optional YYYY-MM-DD"},
                        "route": {"type": "string"},
                        "arrival_at": {"type": "string"},
                        "buffer_minutes": {"type": "integer", "minimum": 0, "maximum": 180},
                    },
                },
            ),
            routine_tool(self._settings),
            ToolDefinition(
                name="list_wake_schedules",
                description="List all configured wake-up alarm schedules.",
                input_schema={"type": "object", "properties": {}},
            ),
            ToolDefinition(
                name="log_night_event",
                description=(
                    "Enqueue an operational or home event respecting Quiet Hours so it appears "
                    "in the next morning briefing."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "source": {"type": "string"},
                        "severity": {
                            "type": "string",
                            "enum": ["info", "warning", "high", "critical"],
                        },
                        "title": {"type": "string"},
                        "details": {"type": "object"},
                    },
                    "required": ["source", "severity", "title"],
                },
            ),
            ToolDefinition(
                name="get_morning_digest",
                description=(
                    "Get queued overnight reports, current weather, a dated daily forecast "
                    "and upcoming internal agenda items together. No need to fetch weather again "
                    "unless the user wants more detail. This is a read-only summary."
                ),
                input_schema={"type": "object", "properties": {}},
            ),
            ToolDefinition(
                name="open_project",
                description=(
                    "Create or open an isolated personal NEO mission/workspace project (with its "
                    "own conversation history, memories, and /workspace/projects/<slug>/ folder — "
                    "distinct from AWX SCM Git projects)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "slug": {"type": "string"},
                        "description": {"type": "string"},
                        "repo_path": {"type": "string"},
                        "set_active": {"type": "boolean"},
                    },
                    "required": ["name"],
                },
            ),
            ToolDefinition(
                name="resume_project",
                description=(
                    "Resume an active or archived NEO project by name or slug, binding this "
                    "session to its isolated context and returning its notes, recent turns, and "
                    "workspace files."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "name_or_slug": {"type": "string"},
                    },
                    "required": ["name_or_slug"],
                },
            ),
            ToolDefinition(
                name="close_project",
                description=(
                    "Close (or optionally archive) the active NEO project on this session and "
                    "return cleanly to General context without deleting files or memories."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "archive": {"type": "boolean"},
                    },
                },
            ),
            ToolDefinition(
                name="delete_project",
                description=(
                    "Permanently delete one NEO project (or all non-General projects with "
                    "delete_all=true), cleaning its database record, memories, chat history, and "
                    "/workspace/projects/<slug>/ directory. Requires explicit confirmation "
                    "(confirmed=true)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "name_or_slug": {"type": "string"},
                        "delete_all": {"type": "boolean"},
                        "confirmed": {"type": "boolean"},
                    },
                },
            ),
            ToolDefinition(
                name="list_projects",
                description=(
                    "List NEO personal mission/workspace projects (distinct from AWX SCM projects)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "include_archived": {"type": "boolean"},
                    },
                },
            ),
            ToolDefinition(
                name="save_memory",
                description="Store a durable fact, user preference, technical decision, or note.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "kind": {
                            "type": "string",
                            "enum": ["fact", "preference", "note", "decision", "incident"],
                        },
                        "title": {"type": "string"},
                        "body": {"type": "string"},
                        "project_slug": {"type": "string"},
                    },
                    "required": ["kind", "title", "body"],
                },
            ),
            ToolDefinition(
                name="search_memories",
                description=(
                    "Search stored memories and decisions using full-text search (automatically "
                    "scoped to the active project unless all_projects=true)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                        "project_slug": {"type": "string"},
                        "all_projects": {"type": "boolean"},
                    },
                },
            ),
            ToolDefinition(
                name="delete_memory",
                description=(
                    "Erase stored memories and/or stale session chat history mentions by memory_id "
                    "or topic query (e.g., when the user says «no lo recuerdes más» or «olvida lo "
                    "de Atlas»). Requires explicit confirmation (confirmed=true)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "memory_id": {"type": "integer", "minimum": 1},
                        "query": {"type": "string"},
                        "project_slug": {"type": "string"},
                        "all_projects": {"type": "boolean"},
                        "also_clear_session_topic": {"type": "boolean"},
                        "delete_all": {"type": "boolean"},
                        "confirmed": {"type": "boolean"},
                    },
                },
            ),
            ToolDefinition(
                name="create_draft",
                description=(
                    "Save an email, message, or AWX playbook draft in pending_review status "
                    "for mandatory user inspection before sending or running."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "channel": {
                            "type": "string",
                            "enum": ["email", "telegram", "message", "playbook"],
                        },
                        "recipient": {"type": "string"},
                        "subject": {"type": "string"},
                        "body": {"type": "string"},
                    },
                    "required": ["channel", "body"],
                },
            ),
            ToolDefinition(
                name="list_drafts",
                description="List drafts filtered by review status.",
                input_schema={
                    "type": "object",
                    "properties": {"status": {"type": "string"}},
                },
            ),
            ToolDefinition(
                name="set_protocol",
                description=(
                    "Switch the active operational protocol (standard, deep_work, away_guard, "
                    "sleep_mode, incident_room, private_server, clean_slate)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "confirmed": {"type": "boolean"},
                    },
                    "required": ["name"],
                },
            ),
            ToolDefinition(
                name="speak_on_speaker",
                description=(
                    "Speak a short announcement aloud on the configured Home Assistant speaker "
                    "(e.g., Xiaomi Google Cast media_player)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "media_player": {"type": "string"},
                    },
                    "required": ["text"],
                },
            ),
            ToolDefinition(
                name="web_search",
                description=(
                    "Search the public web for up-to-date facts, documentation, CVE details, "
                    "software releases, or troubleshooting answers."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 10},
                    },
                    "required": ["query"],
                },
            ),
            ToolDefinition(
                name="fetch_url",
                description=(
                    "Fetch and extract readable text/Markdown from a public HTTP(S) web page "
                    "or documentation URL (blocks localhost/LAN SSRF targets). Supports 'offset' "
                    "using returned 'next_offset' when long documents are truncated."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "url": {"type": "string"},
                        "max_chars": {"type": "integer", "minimum": 500, "maximum": 16000},
                        "offset": {"type": "integer", "minimum": 0},
                    },
                    "required": ["url"],
                },
            ),
            ToolDefinition(
                name="check_system_health",
                description=(
                    "Inspect live infrastructure health across CT host resources (disk/RAM/load), "
                    "Docker containers, Proxmox VE cluster (if configured), and Home Assistant "
                    "devices."
                ),
                input_schema={"type": "object", "properties": {}},
            ),
            ToolDefinition(
                name="workspace_list",
                description="List directories and files inside the confined /workspace directory.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "max_depth": {"type": "integer", "minimum": 1, "maximum": 6},
                        "max_entries": {"type": "integer", "minimum": 1, "maximum": 500},
                    },
                },
            ),
            ToolDefinition(
                name="workspace_read",
                description="Read 1-based line ranges from a UTF-8 file in the workspace.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "start_line": {"type": "integer", "minimum": 1},
                        "end_line": {"type": "integer", "minimum": 1},
                    },
                    "required": ["path"],
                },
            ),
            ToolDefinition(
                name="workspace_write",
                description="Create or overwrite a UTF-8 file inside the workspace.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                        "overwrite": {"type": "boolean"},
                    },
                    "required": ["path", "content"],
                },
            ),
            ToolDefinition(
                name="workspace_edit",
                description=(
                    "Make an exact snippet replacement inside an existing workspace text file."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "old_text": {"type": "string"},
                        "new_text": {"type": "string"},
                        "replace_all": {"type": "boolean"},
                    },
                    "required": ["path", "old_text", "new_text"],
                },
            ),
            ToolDefinition(
                name="workspace_delete",
                description=(
                    "Safely delete an obsolete file or directory inside the current workspace or "
                    "active project folder (e.g., old inventories, scripts, or playbooks). "
                    "Blocks root '.', '.git', symlinks, and managed secrets; requires explicit "
                    "confirmation (confirmed=true)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "recursive": {"type": "boolean"},
                        "confirmed": {"type": "boolean"},
                    },
                    "required": ["path"],
                },
            ),
            ToolDefinition(
                name="workspace_search",
                description="Search text or regular expressions across workspace files.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "pattern": {"type": "string"},
                        "path": {"type": "string"},
                        "glob": {"type": "string"},
                        "regex": {"type": "boolean"},
                        "max_results": {"type": "integer", "minimum": 1, "maximum": 100},
                    },
                    "required": ["pattern"],
                },
            ),
            ToolDefinition(
                name="workspace_git",
                description=(
                    "Run safe git actions inside a workspace repo: status, diff, log, init, "
                    "add, commit, branch, checkout, shallow https/http clone, remote_status, "
                    "set_remote, pull, or push (push requires confirmed=true)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": [
                                "status",
                                "diff",
                                "log",
                                "init",
                                "add",
                                "commit",
                                "branch",
                                "checkout",
                                "clone",
                                "remote_status",
                                "set_remote",
                                "pull",
                                "push",
                            ],
                        },
                        "path": {"type": "string"},
                        "message": {"type": "string"},
                        "paths": {"type": "array", "items": {"type": "string"}},
                        "target": {"type": "string"},
                        "remote": {"type": "string"},
                        "create_branch": {"type": "boolean"},
                        "url": {"type": "string"},
                        "confirmed": {"type": "boolean"},
                    },
                    "required": ["action"],
                },
            ),
            ToolDefinition(
                name="sandbox_run",
                description=(
                    "Execute tests, linters, compilers, or scripts (Python, pytest, ruff, Go, "
                    "Node, Bash, ansible-lint) inside the network-isolated neo-sandbox container. "
                    "For a single Python print, use python3 -c 'print(...)' without a wrapper."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "cwd": {"type": "string"},
                        "timeout_seconds": {"type": "integer", "minimum": 5, "maximum": 120},
                    },
                    "required": ["command"],
                },
            ),
            ToolDefinition(
                name="awx_inspect",
                description=(
                    "Read-only query against the configured AWX / Ansible Automation Controller "
                    "API (ping, organizations, credentials, templates, template_detail, "
                    "inventories, hosts, projects, project_playbooks, jobs, job_log)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": [
                                "ping",
                                "organizations",
                                "credentials",
                                "templates",
                                "template_detail",
                                "inventories",
                                "hosts",
                                "projects",
                                "project_playbooks",
                                "jobs",
                                "job_log",
                            ],
                        },
                        "template_id": {"type": "integer", "minimum": 1},
                        "inventory_id": {"type": "integer", "minimum": 1},
                        "project_id": {"type": "integer", "minimum": 1},
                        "job_id": {"type": "integer", "minimum": 1},
                        "search": {"type": "string"},
                        "status": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                        "tail_lines": {"type": "integer", "minimum": 10, "maximum": 300},
                    },
                    "required": ["action"],
                },
            ),
            ToolDefinition(
                name="awx_manage",
                description=(
                    "Manage AWX resources: create/delete inventories (`create_inventory`, "
                    "`delete_inventory`), add or remove hosts (`add_host`, `delete_host`), "
                    "create/sync/delete SCM projects, create Machine credentials (including "
                    "securely from neo_lab_ed25519), create/delete Job Templates "
                    "(`create_template`, `delete_template`), and launch, wait, or cancel Jobs "
                    "(`launch_job`, `wait_job`, `cancel_job`). Creating credentials/projects/"
                    "templates, launching/canceling jobs, and deleting any AWX resource require "
                    "explicit user confirmation (confirmed=true) and NEO_AWX_ALLOW_WRITE=true."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": [
                                "create_inventory",
                                "add_host",
                                "delete_host",
                                "create_project",
                                "sync_project",
                                "create_credential",
                                "create_template",
                                "launch_job",
                                "wait_job",
                                "cancel_job",
                                "delete_inventory",
                                "delete_template",
                                "delete_project",
                            ],
                        },
                        "name": {"type": "string"},
                        "description": {"type": "string"},
                        "organization_id": {"type": "integer", "minimum": 1},
                        "inventory_id": {"type": "integer", "minimum": 1},
                        "host_id": {"type": "integer", "minimum": 1},
                        "hostname": {"type": "string"},
                        "variables": {"type": "string"},
                        "project_id": {"type": "integer", "minimum": 1},
                        "scm_type": {"type": "string", "enum": ["git", ""]},
                        "scm_url": {"type": "string"},
                        "scm_branch": {"type": "string"},
                        "local_path": {"type": "string"},
                        "scm_update_on_launch": {"type": "boolean"},
                        "credential_type": {"type": "string"},
                        "username": {"type": "string"},
                        "use_lab_ssh_key": {"type": "boolean"},
                        "ssh_private_key": {"type": "string"},
                        "password": {"type": "string"},
                        "become_method": {"type": "string"},
                        "playbook": {"type": "string"},
                        "template_id": {"type": "integer", "minimum": 1},
                        "job_id": {"type": "integer", "minimum": 1},
                        "job_type": {"type": "string", "enum": ["run", "check"]},
                        "limit": {"type": "string"},
                        "extra_vars": {},
                        "become_enabled": {"type": "boolean"},
                        "credential_ids": {
                            "type": "array",
                            "items": {"type": "integer", "minimum": 1},
                        },
                        "survey_spec": {"type": "object"},
                        "wait": {"type": "boolean"},
                        "timeout_seconds": {"type": "integer", "minimum": 5, "maximum": 1800},
                        "tail_lines": {"type": "integer", "minimum": 10, "maximum": 300},
                        "confirmed": {"type": "boolean"},
                    },
                    "required": ["action"],
                },
            ),
            ToolDefinition(
                name="awx_audit_playbook",
                description=(
                    "Audit Ansible playbook/vars YAML for syntax errors, plaintext Vault secret "
                    "leaks, missing FQCN modules, and non-idempotent shell/command tasks."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "content": {"type": "string"},
                        "workspace_path": {"type": "string"},
                    },
                },
            ),
            ToolDefinition(
                name="awx_scaffold_bundle",
                description=(
                    "Generate an idempotent AWX playbook, survey_spec.json, and Ansible Vault "
                    "example under ansible/<slug>/ in /workspace."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "slug": {"type": "string"},
                        "name": {"type": "string"},
                        "hosts": {"type": "string"},
                        "description": {"type": "string"},
                        "become": {"type": "boolean"},
                        "overwrite": {"type": "boolean"},
                        "survey_vars": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "variable": {"type": "string"},
                                    "question_name": {"type": "string"},
                                    "question_description": {"type": "string"},
                                    "type": {"type": "string"},
                                    "required": {"type": "boolean"},
                                    "default": {},
                                    "choices": {"type": "string"},
                                },
                                "required": ["variable"],
                            },
                        },
                    },
                    "required": ["slug", "name"],
                },
            ),
            ToolDefinition(
                name="spawn_background_job",
                description=(
                    "Launch an asynchronous background subagent for deep research, sandbox tests, "
                    "or multi-step audits without blocking chat; notifies on completion."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "objective": {"type": "string"},
                        "tier": {
                            "type": "string",
                            "enum": ["auto", "fast", "engineer", "local"],
                        },
                        "notify_on_complete": {"type": "boolean"},
                    },
                    "required": ["title", "objective"],
                },
            ),
            ToolDefinition(
                name="list_background_jobs",
                description="List queued, running, or recently completed background jobs.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "status": {
                            "type": "string",
                            "enum": [
                                "all",
                                "queued",
                                "running",
                                "completed",
                                "failed",
                                "cancelled",
                            ],
                        },
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    },
                },
            ),
            ToolDefinition(
                name="cancel_background_job",
                description="Cancel a queued or running background job by job_id.",
                input_schema={
                    "type": "object",
                    "properties": {"job_id": {"type": "string"}},
                    "required": ["job_id"],
                },
            ),
            ToolDefinition(
                name="pve_lab_inspect",
                description=(
                    "Read-only Proxmox VE cluster & lab inspection: nodes, storages, ISOs, "
                    "templates, ALL cluster guests (`overview` / `cluster_guests` / "
                    "`guest_detail` across VMIDs 100..9999), LXC appliances (`appliances`), "
                    "Cloud-Init catalog (`cloud_images`), guest interfaces/IPs (`interfaces`), "
                    "or snapshots."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": [
                                "overview",
                                "cluster_guests",
                                "guest_detail",
                                "appliances",
                                "cloud_images",
                                "interfaces",
                                "snapshots",
                                "lab_ssh_key",
                            ],
                        },
                        "vmid": {"type": "integer", "minimum": 100},
                        "node": {"type": "string"},
                        "search": {"type": "string"},
                        "status": {"type": "string"},
                        "scope": {
                            "type": "string",
                            "enum": ["all", "lab", "managed", "production"],
                        },
                        "limit": {"type": "integer", "minimum": 1, "maximum": 60},
                    },
                    "required": ["action"],
                },
            ),
            ToolDefinition(
                name="pve_lab_provision",
                description=(
                    "Provision Proxmox lab guests: LXC without templates (download_vztmpl, "
                    "create_lxc), multi-distro QEMU Cloud-Init VMs (download_cloud_image, "
                    "create_vm with optional as_template=true), clone existing templates (clone, "
                    "stack), plus export or delete workspace Ansible lab inventories "
                    "(`export_inventory`, `delete_inventory` with confirmed=true)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": [
                                "download_vztmpl",
                                "download_cloud_image",
                                "create_lxc",
                                "create_vm",
                                "clone",
                                "stack",
                                "export_inventory",
                                "delete_inventory",
                            ],
                        },
                        "template": {"type": "string"},
                        "ostemplate": {"type": "string"},
                        "distro": {"type": "string"},
                        "url": {"type": "string"},
                        "filename": {"type": "string"},
                        "import_from": {"type": "string"},
                        "import_storage": {"type": "string"},
                        "as_template": {"type": "boolean"},
                        "vmids": {
                            "type": "array",
                            "minItems": 1,
                            "items": {"type": "integer"},
                            "description": "Exact guests for export_inventory.",
                        },
                        "whole_pool": {
                            "type": "boolean",
                            "description": "Explicit pool-wide inventory snapshot.",
                        },
                        "source_vmid": {"type": "integer", "minimum": 100},
                        "newid": {"type": "integer", "minimum": 100},
                        "name": {"type": "string"},
                        "lab_name": {"type": "string"},
                        "node": {"type": "string"},
                        "target_node": {"type": "string"},
                        "storage": {"type": "string"},
                        "rootfs_storage": {"type": "string"},
                        "disk_gb": {"type": "integer", "minimum": 1, "maximum": 200},
                        "full_clone": {"type": "boolean"},
                        "cores": {"type": "integer", "minimum": 1, "maximum": 16},
                        "memory_mb": {"type": "integer", "minimum": 128, "maximum": 65536},
                        "bridge": {"type": "string"},
                        "ip": {"type": "string"},
                        "gateway": {"type": "string"},
                        "vlan_tag": {"type": "integer", "minimum": 1, "maximum": 4094},
                        "ssh_public_keys": {"type": "string"},
                        "password": {"type": "string"},
                        "auto_ssh_key": {"type": "boolean"},
                        "ipconfig0": {"type": "string"},
                        "ciuser": {"type": "string"},
                        "start": {"type": "boolean"},
                        "confirmed": {"type": "boolean"},
                        "nodes": {
                            "type": "array",
                            "items": {"type": "object"},
                        },
                    },
                    "required": ["action"],
                },
            ),
            ToolDefinition(
                name="pve_lab_lifecycle",
                description=(
                    "Manage Proxmox guest power (start/shutdown/stop/reboot), snapshots/rollback/"
                    "delete_snapshot, disk expansion (`resize_disk`), CPU/RAM updates "
                    "(`update_resources`), confirmed template conversion (`convert_template`), or "
                    "confirmed destruction confined inside the neo-lab pool."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": [
                                "start",
                                "shutdown",
                                "stop",
                                "reboot",
                                "snapshot",
                                "rollback",
                                "delete_snapshot",
                                "resize_disk",
                                "update_resources",
                                "convert_template",
                                "destroy",
                                "destroy_pool",
                            ],
                        },
                        "vmid": {"type": "integer", "minimum": 100},
                        "disk": {"type": "string"},
                        "add_gb": {"type": "integer", "minimum": 1, "maximum": 100},
                        "cores": {"type": "integer", "minimum": 1, "maximum": 32},
                        "memory_mb": {"type": "integer", "minimum": 128, "maximum": 131072},
                        "onboot": {"type": "boolean"},
                        "snap_name": {"type": "string"},
                        "description": {"type": "string"},
                        "vmstate": {"type": "boolean"},
                        "confirmed": {"type": "boolean"},
                    },
                    "required": ["action"],
                },
            ),
            ToolDefinition(
                name="lab_ssh_exec",
                description=(
                    "Execute a non-interactive shell command over SSH inside a running guest "
                    "strictly confined to the neo-lab pool (VMIDs 9000..9999) using the managed "
                    "neo_lab_ed25519 key (never runs on production VMIDs 100..8999)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "vmid": {"type": "integer", "minimum": 100},
                        "command": {"type": "string"},
                        "username": {"type": "string"},
                        "timeout_seconds": {"type": "integer", "minimum": 5, "maximum": 600},
                    },
                    "required": ["vmid", "command"],
                },
            ),
            ToolDefinition(
                name="lab_docker_mission",
                description=(
                    "Manage an isolated Docker worker VM in neo-lab and ephemeral per-session "
                    "Docker containers inside it (`status`, `bootstrap_worker`, `start_mission`, "
                    "`exec_mission`, `fetch_and_import_image`, `close_mission`). Handles JS web "
                    "tasks, non-CAPTCHA form downloads, and unpacking `.7z`/`.xz`/`.zip` images "
                    "(e.g. Kali) directly into Proxmox storage; aborts cleanly on CAPTCHAs."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": [
                                "status",
                                "bootstrap_worker",
                                "start_mission",
                                "exec_mission",
                                "fetch_and_import_image",
                                "close_mission",
                            ],
                        },
                        "name": {"type": "string"},
                        "profile": {
                            "type": "string",
                            "enum": ["research", "download", "browser"],
                        },
                        "mission_id": {"type": "string"},
                        "command": {"type": "string"},
                        "url": {"type": "string"},
                        "filename": {"type": "string"},
                        "storage": {"type": "string"},
                        "browser_form": {
                            "type": "object",
                            "properties": {
                                "fields": {"type": "object"},
                                "submit_selector": {"type": "string"},
                                "download_selector": {"type": "string"},
                            },
                        },
                        "install_browser": {"type": "boolean"},
                        "keep_mission": {"type": "boolean"},
                        "all_missions": {"type": "boolean"},
                        "shutdown_worker": {"type": "boolean"},
                        "timeout_seconds": {"type": "integer", "minimum": 5, "maximum": 600},
                    },
                    "required": ["action"],
                },
            ),
        ]

    async def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        session_id: str,
        model_used: str,
        readings: TurnReadings | None = None,
        expected: dict | None = None,
    ) -> tuple[str, bool]:
        """Run the named tool and return (json_output, is_error)."""
        started = time_mod.perf_counter()
        ok = True
        try:
            if readings is not None and protection(name, arguments) != "direct":
                raise ValueError("La petición del modelo requiere autorización independiente.")
            project = (await self._store.project_session(session_id)).get("project")
            if expected and (project or {}).get("id") != expected.get("project_id"):
                raise ValueError("El proyecto activo ha cambiado.")
            result = await self._dispatch(
                name, arguments, session_id, project, readings=readings, expected=expected
            )
            await self._track_project_resource(project, name, arguments, result)
            payload = json.dumps(result, ensure_ascii=False)
        except Exception as exc:
            ok = False
            payload = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

        elapsed_ms = round((time_mod.perf_counter() - started) * 1000)
        try:
            await self._store.record_tool_audit(
                session_id=session_id,
                model_used=model_used,
                tool_name=name,
                ok=ok,
                duration_ms=elapsed_ms,
                summary={"args_keys": sorted(arguments.keys())},
            )
        except Exception:
            pass
        return payload, not ok

    def project_workshop(self, project: dict[str, Any] | None) -> WorkspaceWorkshop:
        if project is None:
            return self._workshop
        return self._workshop.for_project(project["slug"])

    async def _track_project_resource(
        self,
        project: dict[str, Any] | None,
        tool_name: str,
        args: dict[str, Any],
        result: dict[str, Any],
    ) -> None:
        if project is None or not isinstance(result, dict) or not result.get("ok"):
            return
        slug = project["slug"]
        act = str(args.get("action") or "").strip()
        records: list[tuple[str, str, str]] = []

        def _guest_rec(item: dict[str, Any]) -> tuple[str, str, str]:
            vid = item["vmid"]
            gname = item.get("name", "")
            gtype = item.get("type", "")
            return (
                f"PVE Guest VMID {vid}",
                f"vmid={vid}, name={gname}, type={gtype}",
                f"pve_vmid:{vid}",
            )

        if tool_name == "pve_lab_provision":
            if act in {"create_lxc", "clone"} and result.get("vmid"):
                records.append(_guest_rec(result))
            elif act == "stack":
                for guest in result.get("created") or []:
                    if guest.get("vmid"):
                        records.append(_guest_rec(guest))
                inv = result.get("inventory") or {}
                if inv.get("inventory_written"):
                    lab = str(args.get("lab_name") or "current")
                    records.append(
                        (
                            f"Lab Inventory {lab}",
                            f"lab_name={lab}, path={inv.get('inventory_path', '')}",
                            f"lab_inventory:{lab}",
                        )
                    )
            elif act == "export_inventory" and result.get("inventory_written"):
                lab = str(args.get("lab_name") or "current")
                records.append(
                    (
                        f"Lab Inventory {lab}",
                        f"lab_name={lab}, path={result.get('inventory_path', '')}",
                        f"lab_inventory:{lab}",
                    )
                )
        elif tool_name == "awx_manage":
            if act == "create_inventory" and (result.get("inventory") or {}).get("id"):
                inv = result["inventory"]
                records.append(
                    (
                        f"AWX Inventory {inv.get('name', inv['id'])}",
                        f"inventory_id={inv['id']}, name={inv.get('name', '')}",
                        f"awx_inventory:{inv['id']}",
                    )
                )
            elif act == "create_template" and (result.get("template") or {}).get("id"):
                tpl = result["template"]
                records.append(
                    (
                        f"AWX Template {tpl.get('name', tpl['id'])}",
                        (
                            f"template_id={tpl['id']}, name={tpl.get('name', '')}, "
                            f"inventory_id={tpl.get('inventory_id')}"
                        ),
                        f"awx_template:{tpl['id']}",
                    )
                )
            elif act == "create_project" and (result.get("project") or {}).get("id"):
                pr = result["project"]
                records.append(
                    (
                        f"AWX Project {pr.get('name', pr['id'])}",
                        f"project_id={pr['id']}, name={pr.get('name', '')}",
                        f"awx_project:{pr['id']}",
                    )
                )

        for title, body, source in records:
            try:
                await self._store.save_memory(
                    kind="fact",
                    title=title,
                    body=body,
                    project_slug=slug,
                    source=source,
                )
            except Exception:
                pass

    def _require_ha(self) -> HomeAssistantClient:
        if self._ha is None:
            raise RuntimeError("Home Assistant is not configured (missing NEO_HA_TOKEN in .env).")
        return self._ha

    async def _dispatch(
        self,
        name: str,
        args: dict[str, Any],
        session_id: str,
        project: dict[str, Any] | None,
        *,
        readings: TurnReadings | None = None,
        expected: dict | None = None,
    ) -> dict[str, Any]:
        if name == "control_lights":
            ha = self._require_ha()
            report = await ha.set_lights(
                args["target"],
                turn_on=bool(args["turn_on"]),
                brightness_pct=args.get("brightness_pct"),
                color=args.get("color"),
            )
            return asdict(report)

        if name == "get_lights_status":
            ha = self._require_ha()
            snapshot = await ha.get_lights_snapshot()
            return {"ok": True, "lights": [asdict(item) for item in snapshot]}

        if name == "party_control":
            ha = self._require_ha()
            if args["action"] == "status":
                return {"ok": True, "status": await ha.get_party_status()}
            return await ha.set_party_mode(
                mode=args.get("mode"),
                speed=args.get("speed"),
                brightness=args.get("brightness"),
                timer_seconds=args.get("timer_seconds"),
            )

        if name == "get_ha_entity":
            ha = self._require_ha()
            return {"ok": True, "entity": await ha.get_raw_entity(args["entity_id"])}

        if name == "get_weather":
            readings = readings or TurnReadings(datetime.now(self._tz), "")
            weather = await readings.forecast(self._settings)
            return {"ok": "error" not in weather, "weather": weather}

        if name == "get_day_plan":
            return await day_plan(self._settings, self._ha, args)

        if name == "manage_routine" and args.get("action") == "deliveries":
            return {
                "ok": True,
                "recent": self.recent_deliveries(),
                "telegram_polling": self.telegram_connection(),
                "note": (
                    "Since startup only. Report individual channels. A persistent HA card "
                    "is separate from speaker playback. 'playing' means playback started. "
                    "'accepted' does not prove playback or reading. 'unknown' is inconclusive. "
                    "'chime' is a local sound only. Correlate timestamps before inferring "
                    "a connection problem. The poller does not diagnose a NIC."
                ),
            }

        if name in {"manage_routine", "schedule_wake_up"} or (
            name == "create_agenda_item" and args.get("kind") == "reminder"
        ):
            return await self.routines.dispatch(
                name, args, session_id, project, expected=(expected or {}).get("routines")
            )

        if name == "create_agenda_item":
            kind = args["kind"]
            if args.keys() & routine_fields(self._settings).keys():
                raise ValueError("Las acciones requieren un recordatorio.")
            due_raw = args.get("due_at_iso")
            if kind in {"event", "reminder"} and not due_raw:
                raise ValueError(f"An item of kind {kind!r} requires a due_at_iso timestamp.")
            due_dt = _parse_iso_dt(due_raw, self._tz) if due_raw else None
            row = await self._store.create_agenda_item(
                kind=kind,
                title=args["title"],
                due_at=due_dt,
                details=args.get("details", ""),
                project_slug=args.get("project_slug"),
            )
            return {"ok": True, "item": row}

        if name == "list_agenda_items":
            items = await self._store.list_agenda_items(
                status=args.get("status", "pending"),
                limit=int(args.get("limit", 20)),
            )
            return {"ok": True, "items": items}

        if name == "close_agenda_item":
            row = await self._store.close_agenda_item(
                int(args["item_id"]), args["status"], expected=(expected or {}).get("item")
            )
            if not row:
                return {"ok": False, "error": "Agenda item not found or already closed."}
            return {"ok": True, "item": row}

        if name == "list_wake_schedules":
            return {"ok": True, "schedules": await self._store.list_wake_schedules(False)}

        if name == "log_night_event":
            now = datetime.now(self._tz)
            quiet = self._protocols.effective_quiet_hours(
                now.time(),
                self._settings.quiet_hours_start,
                self._settings.quiet_hours_end,
            )
            severity = EventSeverity(args["severity"])
            delivery = decide_event_delivery(
                severity,
                is_quiet=quiet,
                user_away=(self._protocols.active_protocol == "away_guard"),
            )
            row = await self._store.enqueue_event(
                source=args["source"],
                severity=severity.value,
                title=args["title"],
                delivery_status=delivery.value,
                payload=args.get("details") or {},
            )
            return {"ok": True, "event": row, "quiet_hours_active": quiet}

        if name == "get_morning_digest":
            events = await self._store.get_queued_events(limit=200)
            readings = readings or TurnReadings(datetime.now(self._tz), "")
            agenda = await self._store.list_agenda_items(status="pending", limit=50)
            digest = summarize_events(events)
            weather = await readings.forecast(self._settings)
            return {
                "ok": True,
                "night_events": digest,
                "spoken_incidents": spoken_incidents(digest, self._settings.light_targets),
                "pending_agenda": readings.upcoming(agenda),
                "weather": readings.briefing_weather(weather),
            }

        if name == "open_project":
            clean_slug = normalize_project_slug(args.get("slug") or args["name"])
            proj = await self._store.upsert_project(
                slug=clean_slug,
                name=args["name"].strip(),
                description=args.get("description", ""),
                repo_path=args.get("repo_path", ""),
                status="active",
            )
            if args.get("set_active", True):
                await self._store.set_project_session(session_id, proj["slug"])
            existing_memories = await self._store.search_memories(
                project_slug=proj["slug"], limit=8
            )
            return {
                "ok": True,
                "project": proj,
                "workspace_subdir": f"projects/{proj['slug']}",
                "existing_memories": existing_memories,
            }

        if name == "resume_project":
            target = str(args["name_or_slug"]).strip()
            proj = await self._store.find_project(target)
            if proj is None:
                try:
                    proj = await self._store.find_project(normalize_project_slug(target))
                except ValueError:
                    proj = None
            if proj is None:
                return {"ok": False, "error": f"Project not found: {target}"}
            if proj.get("status") != "active":
                proj = await self._store.upsert_project(
                    slug=proj["slug"],
                    name=proj["name"],
                    description=proj.get("description", ""),
                    repo_path=proj.get("repo_path", ""),
                    status="active",
                )
            await self._store.set_project_session(session_id, proj["slug"])
            proj_ws = self.project_workshop(proj)
            files: list[dict[str, Any]] = []
            if proj_ws.root.exists():
                listing = proj_ws.list_files(".", max_depth=2, max_entries=40)
                files = listing.get("entries", [])
            memories = await self._store.search_memories(project_slug=proj["slug"], limit=15)
            recent = await self._store.get_recent_messages(project_history_session(proj), limit=6)
            return {
                "ok": True,
                "project": proj,
                "workspace_subdir": f"projects/{proj['slug']}",
                "memories": memories,
                "recent_messages": [
                    {"role": r["role"], "content": str(r.get("content", ""))[:400]} for r in recent
                ],
                "files": files,
            }

        if name == "close_project":
            if project is None:
                return {"ok": True, "closed": None, "note": "No active project on this session."}
            archive = bool(args.get("archive", False))
            if archive:
                await self._store.upsert_project(
                    slug=project["slug"],
                    name=project["name"],
                    description=project.get("description", ""),
                    repo_path=project.get("repo_path", ""),
                    status="archived",
                )
            await self._store.set_project_session(session_id, None)
            return {
                "ok": True,
                "closed": project["slug"],
                "archived": archive,
                "active_project": None,
            }

        if name == "delete_project":
            confirmed = bool(args.get("confirmed", False))
            delete_all = bool(args.get("delete_all", False))
            target_input = str(args.get("name_or_slug") or "").strip()
            all_rows = await self._store.list_projects(status=None, include_legacy=True)
            if delete_all:
                targets = list(all_rows)
            elif target_input:
                matches = [
                    p
                    for p in all_rows
                    if p["slug"].lower() == target_input.lower()
                    or p["name"].strip().lower() == target_input.lower()
                ]
                if not matches:
                    try:
                        norm = normalize_project_slug(target_input)
                        matches = [p for p in all_rows if p["slug"] == norm]
                    except ValueError:
                        matches = []
                targets = matches
            else:
                raise ValueError("Provide name_or_slug or set delete_all=true.")

            if not targets:
                return {"ok": False, "error": "No matching project(s) found to delete."}
            if expected is not None and expected.get("targets") != sorted(
                (r["id"], r["slug"], r["name"]) for r in targets
            ):
                raise ValueError("La selección de proyectos ha cambiado.")

            if not confirmed:
                return {
                    "ok": False,
                    "requires_confirmation": True,
                    "action": "delete_project",
                    "targets": [
                        {"slug": p["slug"], "name": p["name"], "status": p.get("status")}
                        for p in targets
                    ],
                    "message": (
                        "Deleting project(s) permanently removes database records, memories, "
                        "chat history, and workspace project folders. Confirm with confirmed=true."
                    ),
                }

            deleted: list[dict[str, Any]] = []
            for item in targets:
                res = await self._store.delete_project(item["slug"])
                if not str(item["slug"]).startswith("private:"):
                    try:
                        res["files_removed"] = self._workshop.delete_project_dir(item["slug"])
                    except ValueError:
                        res["files_removed"] = False
                else:
                    res["files_removed"] = False
                deleted.append(res)
            return {"ok": True, "deleted": deleted}

        if name == "list_projects":
            status_filter = None if bool(args.get("include_archived", False)) else "active"
            return {"ok": True, "projects": await self._store.list_projects(status=status_filter)}

        if name == "save_memory":
            slug = project["slug"] if project else args.get("project_slug")
            mem = await self._store.save_memory(
                kind=args["kind"],
                title=args["title"],
                body=args["body"],
                project_slug=slug,
            )
            return {"ok": True, "memory": mem}

        if name == "search_memories":
            all_projects = bool(args.get("all_projects", False))
            explicit_slug = str(args.get("project_slug") or "").strip() or None
            if explicit_slug is not None:
                rows = await self._store.search_memories(
                    query=args.get("query", ""),
                    limit=int(args.get("limit", 8)),
                    project_slug=explicit_slug,
                )
            elif all_projects:
                rows = await self._store.search_memories(
                    query=args.get("query", ""),
                    limit=int(args.get("limit", 8)),
                )
            elif project is not None:
                rows = await self._store.search_memories(
                    query=args.get("query", ""),
                    limit=int(args.get("limit", 8)),
                    project_slug=project["slug"],
                )
            else:
                rows = await self._store.search_memories(
                    query=args.get("query", ""),
                    limit=int(args.get("limit", 8)),
                    general_only=True,
                )
            return {"ok": True, "memories": rows}

        if name == "delete_memory":
            mem_id = args.get("memory_id")
            clean_query = str(args.get("query") or "").strip()
            delete_all = bool(args.get("delete_all", False))
            also_clear_chat = bool(args.get("also_clear_session_topic", True))
            confirmed = bool(args.get("confirmed", False))
            all_projects = bool(args.get("all_projects", True))
            explicit_slug = str(args.get("project_slug") or "").strip() or None
            default_slug = project["slug"] if project else None
            scope_slug = explicit_slug or (None if all_projects else default_slug)

            if mem_id is None and not clean_query and not delete_all:
                raise ValueError("Provide memory_id, a non-empty topic query, or delete_all=true.")

            if not confirmed:
                preview: list[dict[str, Any]] = []
                if clean_query:
                    matched = await self._store.search_memories(
                        query=clean_query,
                        limit=20,
                        project_slug=scope_slug,
                    )
                    preview = [
                        {"id": m["id"], "title": m["title"], "project_slug": m.get("project_slug")}
                        for m in matched
                    ]
                elif delete_all:
                    matched = await self._store.search_memories(
                        query="",
                        limit=20,
                        project_slug=scope_slug,
                    )
                    preview = [
                        {"id": m["id"], "title": m["title"], "project_slug": m.get("project_slug")}
                        for m in matched
                    ]
                return {
                    "ok": False,
                    "requires_confirmation": True,
                    "action": "delete_memory",
                    "target": {
                        "memory_id": mem_id,
                        "query": clean_query,
                        "project_slug": scope_slug,
                        "delete_all": delete_all,
                        "also_clear_session_topic": also_clear_chat,
                        "matched_memories": preview,
                    },
                    "message": (
                        "Deleting stored memories (and matching session history mentions) "
                        "requires explicit confirmation (confirmed=true)."
                    ),
                }

            mem_res = await self._store.delete_memories(
                memory_id=int(mem_id) if mem_id is not None else None,
                query=clean_query,
                project_slug=scope_slug,
                delete_all=delete_all,
            )
            cleared_msgs = 0
            if also_clear_chat and (clean_query or delete_all):
                keys = [session_id]
                if project is not None:
                    pkey = project_history_session(project)
                    if pkey not in keys:
                        keys.append(pkey)
                for key in keys:
                    cleared_msgs += await self._store.purge_chat_history(
                        key, query=clean_query, clear_all=delete_all
                    )
            return {
                "ok": True,
                "memories_deleted": mem_res["deleted"],
                "deleted_titles": mem_res["titles"],
                "chat_messages_cleared": cleared_msgs,
            }

        if name == "create_draft":
            draft = await self._store.create_draft(
                channel=args["channel"],
                recipient=args.get("recipient", ""),
                subject=args.get("subject", ""),
                body=args["body"],
            )
            return {
                "ok": True,
                "draft": draft,
                "note": "Draft saved in pending_review. Present it to the user before sending.",
            }

        if name == "list_drafts":
            rows = await self._store.list_drafts(status=args.get("status"))
            return {"ok": True, "drafts": rows}

        if name == "set_protocol":
            try:
                spec = self._protocols.activate(
                    args["name"], confirmed=bool(args.get("confirmed", False))
                )
            except ConfirmationRequiredError as exc:
                return {"ok": False, "requires_confirmation": True, "message": str(exc)}
            return {"ok": True, "protocol": asdict(spec)}

        if name == "speak_on_speaker":
            if self._broadcaster is None:
                return {"ok": False, "error": "Voice broadcaster is not configured."}
            return await (self._speak or self._broadcaster.speak_on_house_speaker)(
                args["text"], media_player=args.get("media_player", "")
            )

        if name == "web_search":
            return await web_search(
                args["query"],
                self._settings,
                limit=int(args.get("limit", 5)),
            )

        if name == "fetch_url":
            return await fetch_url(
                args["url"],
                self._settings,
                max_chars=int(args.get("max_chars", 8000)),
                offset=int(args.get("offset", 0)),
            )

        if name == "check_system_health":
            watchdog = self._watchdog or InfraWatchdog(
                self._settings, self._store, self._protocols, self._ha
            )
            report, _ = await watchdog.collect_report()
            return report

        workshop = self.project_workshop(project)
        if name == "workspace_list":
            return workshop.list_files(
                path=args.get("path", "."),
                max_depth=int(args.get("max_depth", 3)),
                max_entries=int(args.get("max_entries", 200)),
            )

        if name == "workspace_read":
            return workshop.read_file(
                path=args["path"],
                start_line=int(args.get("start_line", 1)),
                end_line=int(args.get("end_line", 200)),
            )

        if name == "workspace_write":
            return workshop.write_file(
                path=args["path"],
                content=args["content"],
                overwrite=bool(args.get("overwrite", False)),
            )

        if name == "workspace_edit":
            return workshop.edit_file(
                path=args["path"],
                old_text=args["old_text"],
                new_text=args["new_text"],
                replace_all=bool(args.get("replace_all", False)),
            )

        if name == "workspace_delete":
            return workshop.delete_path(
                path=args["path"],
                recursive=bool(args.get("recursive", False)),
                confirmed=bool(args.get("confirmed", False)),
            )

        if name == "workspace_search":
            return workshop.search(
                pattern=args["pattern"],
                path=args.get("path", "."),
                glob=args.get("glob", ""),
                regex=bool(args.get("regex", False)),
                max_results=int(args.get("max_results", 50)),
            )

        if name == "workspace_git":
            return await workshop.git(
                action=args["action"],
                path=args.get("path", "."),
                message=args.get("message", ""),
                paths=args.get("paths"),
                target=args.get("target", ""),
                remote=args.get("remote", "origin"),
                create_branch=bool(args.get("create_branch", False)),
                url=args.get("url", ""),
                confirmed=bool(args.get("confirmed", False)),
            )

        if name == "sandbox_run":
            return await workshop.run_sandbox(
                command=args["command"],
                cwd=args.get("cwd", "."),
                timeout_seconds=args.get("timeout_seconds"),
            )

        if name == "awx_inspect":
            act = args["action"]
            if act == "ping":
                return await self._awx.ping()
            if act == "organizations":
                return await self._awx.list_organizations(limit=int(args.get("limit", 25)))
            if act == "credentials":
                return await self._awx.list_credentials(
                    search=args.get("search", ""), limit=int(args.get("limit", 25))
                )
            if act == "templates":
                return await self._awx.list_job_templates(
                    search=args.get("search", ""), limit=int(args.get("limit", 25))
                )
            if act == "template_detail":
                return await self._awx.get_job_template_detail(int(args["template_id"]))
            if act == "inventories":
                return await self._awx.list_inventories(
                    search=args.get("search", ""), limit=int(args.get("limit", 25))
                )
            if act == "hosts":
                return await self._awx.list_inventory_hosts(
                    int(args["inventory_id"]),
                    search=args.get("search", ""),
                    limit=int(args.get("limit", 50)),
                )
            if act == "projects":
                return await self._awx.list_projects(
                    search=args.get("search", ""), limit=int(args.get("limit", 25))
                )
            if act == "project_playbooks":
                return await self._awx.list_project_playbooks(int(args["project_id"]))
            if act == "jobs":
                return await self._awx.list_jobs(
                    status=args.get("status", ""), limit=int(args.get("limit", 20))
                )
            if act == "job_log":
                return await self._awx.get_job_log(
                    int(args["job_id"]), tail_lines=int(args.get("tail_lines", 120))
                )
            raise ValueError(f"Unsupported AWX action: {act!r}")

        if name == "awx_manage":
            act = args["action"]
            if act == "create_inventory":
                return await self._awx.create_inventory(
                    name=args["name"],
                    organization_id=args.get("organization_id"),
                    description=args.get("description", ""),
                    variables=args.get("variables", ""),
                )
            if act == "add_host":
                return await self._awx.add_inventory_host(
                    inventory_id=int(args["inventory_id"]),
                    hostname=args["hostname"],
                    description=args.get("description", ""),
                    variables=args.get("variables", ""),
                )
            if act == "create_project":
                return await self._awx.create_project(
                    name=args["name"],
                    scm_type=args.get("scm_type", "git"),
                    scm_url=args.get("scm_url", ""),
                    scm_branch=args.get("scm_branch", ""),
                    local_path=args.get("local_path", ""),
                    organization_id=args.get("organization_id"),
                    description=args.get("description", ""),
                    scm_update_on_launch=bool(args.get("scm_update_on_launch", True)),
                    wait=bool(args.get("wait", True)),
                    confirmed=bool(args.get("confirmed", False)),
                )
            if act == "create_credential":
                raw_priv = str(args.get("ssh_private_key", ""))
                raw_pw = str(args.get("password", ""))
                auth_source = "provided"
                use_lab = args.get("use_lab_ssh_key")
                if not raw_priv.strip() and not raw_pw.strip() and use_lab is not False:
                    raw_priv = self._workshop.get_lab_ssh_private_key()
                    auth_source = "neo_lab_ed25519"
                return await self._awx.create_credential(
                    name=args["name"],
                    credential_type=args.get("credential_type", "Machine"),
                    organization_id=args.get("organization_id"),
                    description=args.get("description", ""),
                    username=args.get("username", "root"),
                    ssh_key_data=raw_priv,
                    password=raw_pw,
                    become_method=args.get("become_method", ""),
                    auth_source_label=auth_source,
                    confirmed=bool(args.get("confirmed", False)),
                )
            if act == "sync_project":
                return await self._awx.sync_project(
                    project_id=int(args["project_id"]),
                    wait=bool(args.get("wait", True)),
                    timeout_seconds=int(args.get("timeout_seconds", 90)),
                )
            if act == "create_template":
                return await self._awx.create_job_template(
                    name=args["name"],
                    inventory_id=int(args["inventory_id"]),
                    project_id=int(args["project_id"]),
                    playbook=args["playbook"],
                    job_type=args.get("job_type", "run"),
                    description=args.get("description", ""),
                    limit=args.get("limit", ""),
                    extra_vars=args.get("extra_vars", ""),
                    become_enabled=bool(args.get("become_enabled", True)),
                    credential_ids=args.get("credential_ids"),
                    survey_spec=args.get("survey_spec"),
                    confirmed=bool(args.get("confirmed", False)),
                )
            if act == "launch_job":
                return await self._awx.launch_job_template(
                    template_id=int(args["template_id"]),
                    extra_vars=args.get("extra_vars", ""),
                    limit=args.get("limit", ""),
                    job_type=args.get("job_type", ""),
                    wait=bool(args.get("wait", False)),
                    wait_timeout_seconds=int(args.get("timeout_seconds", 180)),
                    confirmed=bool(args.get("confirmed", False)),
                )
            if act == "wait_job":
                return await self._awx.wait_for_job(
                    job_id=int(args["job_id"]),
                    timeout_seconds=int(args.get("timeout_seconds", 300)),
                    tail_lines=int(args.get("tail_lines", 80)),
                )
            if act == "delete_inventory":
                return await self._awx.delete_inventory(
                    inventory_id=int(args["inventory_id"]),
                    confirmed=bool(args.get("confirmed", False)),
                )
            if act == "delete_host":
                return await self._awx.delete_host(
                    host_id=int(args["host_id"]),
                    confirmed=bool(args.get("confirmed", False)),
                )
            if act == "cancel_job":
                return await self._awx.cancel_job(
                    job_id=int(args["job_id"]),
                    confirmed=bool(args.get("confirmed", False)),
                )
            if act == "delete_template":
                return await self._awx.delete_job_template(
                    template_id=int(args["template_id"]),
                    confirmed=bool(args.get("confirmed", False)),
                )
            if act == "delete_project":
                return await self._awx.delete_project(
                    project_id=int(args["project_id"]),
                    confirmed=bool(args.get("confirmed", False)),
                )
            raise ValueError(f"Unsupported AWX manage action: {act!r}")

        if name == "awx_audit_playbook":
            ws_path = str(args.get("workspace_path", "")).strip()
            raw_content = str(args.get("content", "")).strip()
            if ws_path:
                _, file_text = workshop.read_raw_text(ws_path)
                return audit_ansible_playbook(file_text, source_name=ws_path)
            return audit_ansible_playbook(raw_content, source_name="inline_playbook.yml")

        if name == "awx_scaffold_bundle":
            return scaffold_awx_bundle(
                workshop,
                slug=args["slug"],
                name=args["name"],
                hosts=args.get("hosts", "all"),
                description=args.get("description", ""),
                survey_vars=args.get("survey_vars"),
                become=bool(args.get("become", True)),
                overwrite=bool(args.get("overwrite", False)),
            )

        if name == "spawn_background_job":
            if self._jobs is None:
                raise RuntimeError("Background job manager is not configured.")
            job = self._jobs.spawn(
                title=args["title"],
                objective=args["objective"],
                tier=args.get("tier", "engineer"),
                notify_on_complete=bool(args.get("notify_on_complete", True)),
                project_slug=project["slug"] if project else None,
            )
            return {"ok": True, "job": job.to_summary(include_result=True)}

        if name == "list_background_jobs":
            if self._jobs is None:
                return {"ok": True, "jobs": []}
            jobs = self._jobs.list_jobs(
                status=args.get("status", "all"),
                limit=int(args.get("limit", 20)),
            )
            return {
                "ok": True,
                "active_count": self._jobs.active_count(),
                "jobs": [j.to_summary() for j in jobs],
            }

        if name == "cancel_background_job":
            if self._jobs is None:
                raise RuntimeError("Background job manager is not configured.")
            cancelled = await self._jobs.cancel(args["job_id"])
            if cancelled is None:
                return {"ok": False, "error": f"Job not found: {args['job_id']}"}
            return {"ok": True, "job": cancelled.to_summary()}

        if name == "pve_lab_inspect":
            act = args["action"]
            if act == "overview":
                return await self._pve_lab.inspect_overview()
            if act == "cluster_guests":
                return await self._pve_lab.list_cluster_guests(
                    search=args.get("search", ""),
                    status=args.get("status", ""),
                    scope=args.get("scope", ""),
                )
            if act == "guest_detail":
                return await self._pve_lab.get_guest_detail(int(args["vmid"]))
            if act == "appliances":
                return await self._pve_lab.list_appliances(
                    node=args.get("node", ""),
                    search=args.get("search", ""),
                    limit=int(args.get("limit", 25)),
                )
            if act == "cloud_images":
                return await self._pve_lab.list_cloud_images(
                    search=args.get("search", ""),
                )
            if act == "interfaces":
                return await self._pve_lab.get_guest_interfaces(int(args["vmid"]))
            if act == "snapshots":
                return await self._pve_lab.list_snapshots(int(args["vmid"]))
            if act == "lab_ssh_key":
                return self._pve_lab.get_lab_ssh_key_info()
            raise ValueError(f"Unsupported pve_lab_inspect action: {act!r}")

        if name == "pve_lab_provision":
            lab = self._pve_lab
            if project:
                lab = self._pve_lab.with_workshop(workshop)
            act = args["action"]
            if act == "download_vztmpl":
                return await lab.download_vztmpl(
                    template=args["template"],
                    node=args.get("node", ""),
                    storage=args.get("storage", "local"),
                )
            if act == "download_cloud_image":
                return await lab.download_cloud_image(
                    distro=args.get("distro", ""),
                    url=args.get("url", ""),
                    filename=args.get("filename", ""),
                    storage=args.get("storage", "local"),
                    node=args.get("node", ""),
                )
            if act == "create_vm":
                return await lab.create_cloud_vm(
                    name=args["name"],
                    distro=args.get("distro", ""),
                    import_from=args.get("import_from", ""),
                    import_storage=args.get("import_storage", "local"),
                    newid=args.get("newid"),
                    node=args.get("node", args.get("target_node", "")),
                    storage=args.get("storage", "local-lvm"),
                    disk_gb=int(args.get("disk_gb", 12)),
                    cores=int(args.get("cores", 2)),
                    memory_mb=int(args.get("memory_mb", 2048)),
                    bridge=args.get("bridge", "vmbr0"),
                    vlan_tag=args.get("vlan_tag"),
                    ipconfig0=args.get("ipconfig0", "ip=dhcp"),
                    ciuser=args.get("ciuser", ""),
                    ssh_public_keys=args.get("ssh_public_keys", ""),
                    password=args.get("password", ""),
                    auto_ssh_key=bool(args.get("auto_ssh_key", True)),
                    as_template=bool(args.get("as_template", False)),
                    start=bool(args.get("start", True)),
                )
            if act == "create_lxc":
                return await lab.create_lxc(
                    name=args["name"],
                    ostemplate=args["ostemplate"],
                    newid=args.get("newid"),
                    node=args.get("node", args.get("target_node", "")),
                    rootfs_storage=args.get("rootfs_storage", args.get("storage", "local-lvm")),
                    disk_gb=int(args.get("disk_gb", 8)),
                    cores=int(args.get("cores", 2)),
                    memory_mb=int(args.get("memory_mb", 1024)),
                    bridge=args.get("bridge", "vmbr0"),
                    ip=args.get("ip", "dhcp"),
                    gateway=args.get("gateway", ""),
                    vlan_tag=args.get("vlan_tag"),
                    ssh_public_keys=args.get("ssh_public_keys", ""),
                    password=args.get("password", ""),
                    auto_ssh_key=bool(args.get("auto_ssh_key", True)),
                    start=bool(args.get("start", True)),
                )
            if act == "clone":
                return await lab.clone_template(
                    source_vmid=int(args["source_vmid"]),
                    name=args["name"],
                    newid=args.get("newid"),
                    target_node=args.get("target_node", ""),
                    storage=args.get("storage", ""),
                    full_clone=bool(args.get("full_clone", False)),
                    cores=args.get("cores"),
                    memory_mb=args.get("memory_mb"),
                    ipconfig0=args.get("ipconfig0", ""),
                    ciuser=args.get("ciuser", ""),
                    ssh_public_keys=args.get("ssh_public_keys", ""),
                    auto_ssh_key=bool(args.get("auto_ssh_key", True)),
                    bridge=args.get("bridge", ""),
                    ip=args.get("ip", ""),
                    gateway=args.get("gateway", ""),
                    vlan_tag=args.get("vlan_tag"),
                    start=bool(args.get("start", True)),
                )
            if act == "stack":
                return await lab.provision_stack(
                    lab_name=args["lab_name"],
                    nodes=args.get("nodes") or [],
                    start=bool(args.get("start", True)),
                )
            if act == "export_inventory":
                vmids = args.get("vmids")
                if (vmids is not None) == (args.get("whole_pool") is True):
                    raise ValueError("Specify vmids for this lab, or whole_pool=true.")
                return await lab.export_ansible_inventory(
                    lab_name=args.get("lab_name", "current"),
                    vmids=vmids,
                )
            if act == "delete_inventory":
                return lab.delete_ansible_inventory(
                    lab_name=args["lab_name"],
                    confirmed=bool(args.get("confirmed", False)),
                )
            raise ValueError(f"Unsupported pve_lab_provision action: {act!r}")

        if name == "pve_lab_lifecycle":
            act = args["action"]
            if act in {"start", "shutdown", "stop", "reboot"}:
                return await self._pve_lab.power_action(int(args["vmid"]), act)
            if act == "snapshot":
                return await self._pve_lab.create_snapshot(
                    int(args["vmid"]),
                    args["snap_name"],
                    description=args.get("description", ""),
                    vmstate=bool(args.get("vmstate", False)),
                )
            if act == "rollback":
                return await self._pve_lab.rollback_snapshot(int(args["vmid"]), args["snap_name"])
            if act == "delete_snapshot":
                return await self._pve_lab.delete_snapshot(
                    int(args["vmid"]),
                    args["snap_name"],
                    confirmed=bool(args.get("confirmed", False)),
                )
            if act == "resize_disk":
                return await self._pve_lab.resize_disk(
                    int(args["vmid"]),
                    int(args["add_gb"]),
                    disk=args.get("disk", ""),
                    confirmed=bool(args.get("confirmed", False)),
                )
            if act == "update_resources":
                return await self._pve_lab.update_resources(
                    int(args["vmid"]),
                    cores=args.get("cores"),
                    memory_mb=args.get("memory_mb"),
                    onboot=args.get("onboot"),
                    description=args.get("description"),
                    confirmed=bool(args.get("confirmed", False)),
                )
            if act == "convert_template":
                return await self._pve_lab.convert_to_template(
                    int(args["vmid"]), confirmed=bool(args.get("confirmed", False))
                )
            if act == "destroy":
                return await self._pve_lab.destroy_guest(
                    int(args["vmid"]), confirmed=bool(args.get("confirmed", False))
                )
            if act == "destroy_pool":
                return await self._pve_lab.destroy_pool(
                    confirmed=bool(args.get("confirmed", False))
                )
            raise ValueError(f"Unsupported pve_lab_lifecycle action: {act!r}")

        if name == "lab_ssh_exec":
            return await self._pve_lab.ssh_exec(
                int(args["vmid"]),
                str(args["command"]),
                username=str(args.get("username", "")),
                timeout_seconds=args.get("timeout_seconds"),
            )

        if name == "lab_docker_mission":
            act = args["action"]
            if act == "status":
                return await self._lab_missions.status()
            if act == "bootstrap_worker":
                return await self._lab_missions.bootstrap_worker(
                    install_browser=bool(args.get("install_browser", False))
                )
            if act == "start_mission":
                return await self._lab_missions.start_mission(
                    name=str(args.get("name") or "session"),
                    profile=str(args.get("profile") or "research"),
                    command=str(args.get("command") or ""),
                    timeout_seconds=int(args.get("timeout_seconds", 180)),
                )
            if act == "exec_mission":
                return await self._lab_missions.exec_mission(
                    mission_id=str(args["mission_id"]),
                    command=str(args["command"]),
                    timeout_seconds=int(args.get("timeout_seconds", 180)),
                )
            if act == "fetch_and_import_image":
                return await self._lab_missions.fetch_and_import_image(
                    url=str(args["url"]),
                    filename=str(args.get("filename", "")),
                    storage=str(args.get("storage") or "local"),
                    browser_form=args.get("browser_form"),
                    keep_mission=bool(args.get("keep_mission", False)),
                )
            if act == "close_mission":
                return await self._lab_missions.close_mission(
                    mission_id=str(args.get("mission_id", "")),
                    all_missions=bool(args.get("all_missions", False)),
                    shutdown_worker=bool(args.get("shutdown_worker", False)),
                )
            raise ValueError(f"Unsupported lab_docker_mission action: {act!r}")

        raise ValueError(f"Unknown tool: {name!r}")
