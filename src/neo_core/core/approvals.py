"""Server-owned proposals. The assistant never sees or supplies an approval capability."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, replace
from time import monotonic
from typing import TYPE_CHECKING

from neo_core.config import Settings
from neo_core.core.conversation import words
from neo_core.core.projects import project_history_session
from neo_core.core.routine_receipts import describe_time
from neo_core.core.routines import PREFS_SCOPE, describe, local_dt, reference
from neo_core.core.voice_policy import simple_python
from neo_core.llm.router import ToolCall, ToolDefinition
from neo_core.voice.mobile import MobileDevice
from neo_core.voice.owner_audio import BiometricTurn, OwnerAudio
from neo_core.voice.pair import OwnerDevice
from neo_core.voice.verifier import SHORT_CONFIRMATIONS, has_destructive_intent, is_destructive_tool

if TYPE_CHECKING:
    from neo_core.tools.registry import ToolRegistry

# A new name defaults to owner approval until classified.
_DIRECT = {
    "get_lights_status",
    "get_ha_entity",
    "get_weather",
    "get_day_plan",
    "get_morning_digest",
    "list_agenda_items",
    "list_wake_schedules",
    "control_lights",
    "party_control",
    "log_night_event",
    "open_project",
    "resume_project",
    "close_project",
    "list_projects",
    "save_memory",
    "search_memories",
    "create_draft",
    "list_drafts",
    "speak_on_speaker",
    "web_search",
    "fetch_url",
    "check_system_health",
    "workspace_list",
    "workspace_read",
    "workspace_search",
    "awx_inspect",
    "awx_audit_playbook",
    "pve_lab_inspect",
    "spawn_background_job",
    "list_background_jobs",
}
_READ_ROUTINES = {"list", "preferences", "deliveries"}
_JARVIS_UNAUTHORIZED_REPLIES = (
    "Me temo que esa orden queda fuera de su nivel de acceso. Para {action} necesito "
    "autorización de {owner}.",
    "Buen intento, aunque los sensores no opinan lo mismo. Para {action} hace falta la "
    "autorización de {owner}.",
    "Con luces o música encantado, pero para {action} necesito que lo autorice {owner}.",
    "Reconozco la iniciativa, pero esa puerta sigue cerrada. Para {action} necesito el "
    "visto bueno de {owner}.",
    "Lo siento, esa petición supera sus permisos en la casa. Para {action} hace falta que "
    "{owner} dé el visto bueno.",
    "Acceso denegado, me temo. Para {action} necesito antes la autorización de {owner}.",
)
# Ring-0 household tools safe on unverified voice turns (home domotics, weather, web, speaker).
_RING0_HOUSEHOLD_TOOLS: frozenset[str] = frozenset(
    {
        "control_lights",
        "get_lights_status",
        "party_control",
        "get_weather",
        "web_search",
        "fetch_url",
        "speak_on_speaker",
    }
)
_VERBS = {
    "cancel": "cancelar",
    "pause": "pausar",
    "resume": "reanudar",
    "update": "modificar",
    "merge": "unificar",
    "copy": "copiar",
    "apply_suggestion": "aplicar la propuesta a",
    "save_defaults": "guardar los ajustes de",
    "clear_defaults": "borrar los valores predeterminados",
}
_YES = {
    "si",
    "si por favor",
    "si adelante",
    "vale",
    "de acuerdo",
    "adelante",
    "confirmo",
    "si confirmo",
    "confirmado",
    "hazlo",
    "si hazlo",
    "dale",
    "si dale",
    "autorizo",
}
_NO = {
    "no",
    "no gracias",
    "cancelar",
    "cancela",
    "olvidalo",
    "dejalo",
    "mejor no",
    "no lo hagas",
    "rechazar",
    "rechazo",
    "dejalo como esta",
}

# The HUD's speech recognizer sometimes merges "sí, te" into "sitio".
# These utterances may request guidance, never grant permission.
_ASK_FOR_PROOF = {
    "si te autorizo",
    "te autorizo",
    "sitio autorizo",
    "si autorizo",
    "te doy permiso",
    "si te doy permiso",
    "autorizo la operacion",
    "si adelante neo",
    "si neo adelante",
    "si adelante puede continuar con la operacion",
} | {words(s) for s in SHORT_CONFIRMATIONS}


def protection(name: str, args: dict) -> str:
    """Return direct, session or owner. Do not inspect a model's 'confirmed' field."""
    action = str(args.get("action") or "")
    if name in _DIRECT:
        return "direct"
    if name == "set_protocol":
        return "owner" if args.get("name") in {"clean_slate", "private_server"} else "direct"
    if name == "manage_routine":
        return "direct" if action in _READ_ROUTINES else "session"
    if name in {"close_agenda_item", "cancel_background_job"}:
        return "session"
    if name in {"create_agenda_item", "schedule_wake_up"}:
        if args.get("days_of_week") or any(
            args.get(k)
            for k in ("lights_enabled", "music_enabled", "media_source", "media_player", "route")
        ):
            return "session"
        return "direct"
    if name == "workspace_git" and action in {"status", "log", "diff", "remote_status"}:
        return "direct"
    if name == "workspace_write" and not args.get("overwrite"):
        return "direct"
    if name == "awx_manage" and action == "wait_job":
        return "direct"
    if name == "lab_docker_mission" and action == "status":
        return "direct"
    return "owner"


def is_ring0_tool(name: str) -> bool:
    """Return True when a tool is permitted on unverified household voice turns."""
    return name in _RING0_HOUSEHOLD_TOOLS


def model_tools(tools: list[ToolDefinition]) -> list[ToolDefinition]:
    """The privileged backend also serves trusted Python callers. Expose a narrower schema."""
    public = []
    for tool in tools:
        schema = deepcopy(tool.input_schema)
        schema.get("properties", {}).pop("confirmed", None)
        if "required" in schema:
            schema["required"] = [p for p in schema["required"] if p != "confirmed"]
        description = re.sub(r"confirmed=true", "server approval", tool.description, flags=re.I)
        public.append(ToolDefinition(tool.name, description, schema))
    return public


@dataclass(frozen=True, slots=True)
class Origin:
    channel: str
    session: str
    device: str


@dataclass(frozen=True, slots=True)
class Proposal:
    key: str
    origin: Origin
    expires: float
    owner: int | str | None
    tool: str
    arguments: str
    snapshot: dict
    label: str
    kind: str
    challenge: str = ""
    short_prompt: str = ""

    @property
    def request_id(self) -> str:
        return hashlib.sha256(self.key.encode()).hexdigest()[:16]

    def digest(self) -> str:
        target = [
            self.key,
            self.short_prompt,
            self.origin.channel,
            self.origin.session,
            self.origin.device,
            self.tool,
            self.arguments,
            self.snapshot,
            self.label,
            self.owner,
            self.expires,
        ]
        return hashlib.sha256(json.dumps(target, sort_keys=True, default=str).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Decision:
    message: str
    executed: str = ""
    method: str = ""
    followup_id: str = ""
    spoken: str = ""


def _safe(value: object) -> str:
    text = " ".join(str(value).split())
    if (
        not text
        or len(text) > 230
        or any(c in text for c in "\u202e\u202d\u2066\u2067\u2068\u2069")
    ):
        raise ValueError("Ambiguous label")
    return text


def _brief_args(args: dict) -> str:
    text = json.dumps(args, ensure_ascii=False, sort_keys=True, allow_nan=False)
    if len(text) > 1700 or re.search(
        r"password|contrase[ñn]a|api[_-]?key|bearer |token[\"=: ]|private.key|://[^/\s]+@",
        text,
        re.I,
    ):
        raise ValueError("Cannot safely display these arguments")
    return text


def _options(args: dict) -> str:
    """Keep the entire proposed change audible, including negative options."""
    _brief_args(args)
    names = {
        "label": "nombre",
        "title": "título",
        "kind": "tipo",
        "details": "detalle",
        "date": "fecha",
        "time": "hora",
        "due_at": "para",
        "period": "periodo",
        "lights_enabled": "luces",
        "light_target": "zona",
        "brightness_pct": "brillo",
        "adaptive_lights": "luces adaptativas",
        "transition_seconds": "transición",
        "music_enabled": "música",
        "media_player": "reproductor",
        "media_source": "pista",
        "speaker": "altavoz",
        "telegram": "Telegram",
        "morning_briefing": "resumen matinal",
        "include_weather_advice": "tiempo",
        "include_calendar": "agenda",
        "include_night_events": "avisos nocturnos",
        "route": "ruta",
        "arrival_at": "llegada",
        "buffer_minutes": "margen",
        "days_of_week": "repetición",
        "one_shot_date": "fecha única",
        "wake_time": "hora",
        "wake_time_hhmm": "hora",
        "due_at_iso": "para",
    }
    parts = []
    for key, value in sorted(args.items()):
        name = names.get(key, _safe(key).replace("_", " "))
        if isinstance(value, bool):
            parts.append(("con " if value else "sin ") + name)
        elif key == "days_of_week":
            days = "lunes martes miércoles jueves viernes sábado domingo".split()
            if not isinstance(value, list) or any(
                type(d) is not int or not 1 <= d <= 7 for d in value
            ):
                raise ValueError("Invalid weekdays")
            parts.append(
                "cada " + ", ".join(days[d - 1] for d in value) if value else "sin repetición"
            )
        else:
            unit = {
                "transition_seconds": " segundos",
                "buffer_minutes": " minutos",
                "brightness_pct": " %",
            }.get(key, "")
            display = {"weekday": "laborables", "weekend": "fin de semana", "all": "toda la casa"}
            parts.append(
                f"{name} "
                + display.get(str(value), _safe(value or "ninguno") if value != 0 else "0")
                + unit
            )
    return ", ".join(parts)


def _action_phrase(p: Proposal, *, personal: bool = True, short_desc: str = "") -> str:
    """Return a concise Spanish infinitive describing a proposal without leaking secrets."""
    if short_desc:
        return short_desc
    if p.short_prompt:
        return p.short_prompt
    if p.tool == "pve_lab_lifecycle":
        try:
            action = json.loads(p.arguments).get("action")
        except Exception:
            action = ""
        lifecycle_desc = {
            "resize_disk": "ampliar el disco de la máquina",
            "update_resources": "ajustar los recursos de la máquina",
            "delete_snapshot": "eliminar una instantánea",
            "destroy": "eliminar la máquina del laboratorio",
            "destroy_pool": "eliminar todas las máquinas del laboratorio",
            "convert_template": "convertir la máquina en plantilla",
        }
        if action in lifecycle_desc:
            return lifecycle_desc[action]
    if p.tool == "lab_docker_mission":
        try:
            action = json.loads(p.arguments).get("action")
        except Exception:
            action = ""
        mission_desc = {
            "bootstrap_worker": "preparar la máquina worker de contenedores del laboratorio",
            "start_mission": "iniciar un contenedor efímero de trabajo en el laboratorio",
            "exec_mission": "ejecutar comandos dentro del contenedor efímero",
            "fetch_and_import_image": "descargar e importar la imagen a Proxmox",
            "close_mission": "cerrar y destruir el contenedor efímero del laboratorio",
        }
        if action in mission_desc:
            return mission_desc[action]
    desc = {
        "sandbox_run": "ejecutar la prueba en el entorno aislado",
        "workspace_delete": "eliminar el archivo indicado",
        "workspace_write": "modificar el archivo indicado",
        "workspace_git": "realizar cambios en el repositorio",
        "manage_routine": "modificar su rutina" if personal else "modificar la rutina",
        "schedule_wake_up": "crear la alarma",
        "create_agenda_item": (
            "añadir el compromiso a su agenda" if personal else "añadir el compromiso a la agenda"
        ),
        "close_agenda_item": "cerrar ese elemento de la agenda",
        "pve_lab_provision": "aprovisionar recursos en el laboratorio",
        "pve_lab_lifecycle": "modificar máquinas del laboratorio",
        "lab_ssh_exec": "ejecutar comandos por SSH en el laboratorio",
        "lab_docker_mission": "operar contenedores efímeros en el laboratorio",
        "awx_manage": "ejecutar cambios en AWX",
        "set_protocol": "cambiar el protocolo del sistema",
    }
    return desc.get(p.tool, "realizar esta operación")


class Approvals:
    """In-memory tickets: single worker, bounded lifetime and fail closed on restart."""

    def __init__(self, cfg: Settings, tools: ToolRegistry):
        self.cfg = cfg
        self.tools = tools
        self.store = tools._store
        self.clock = monotonic
        self.pending: dict[str, Proposal] = {}
        self.notify: Callable[[int, str, str], Awaitable[None]] | None = None
        self._commit = asyncio.Lock()
        self.device = OwnerDevice(cfg)
        self.mobile = MobileDevice(cfg)
        self.audio = OwnerAudio(cfg)
        self.receipts: dict[Origin, tuple[float, str, Decision]] = {}
        self.running: set[Origin] = set()
        self._last_unauthorized: str = ""

    @property
    def linked_identity(self) -> str | None:
        return (
            "|".join(
                filter(None, (self.device.identity, self.mobile.identity, self.audio.identity))
            )
            or None
        )

    @property
    def owner(self) -> int | None:
        allowed = {i for i in self.cfg.allowed_telegram_ids if i > 0}
        chosen = self.cfg.approval_telegram_user_id
        if chosen is None and len(allowed) == 1:
            return next(iter(allowed))
        return chosen if chosen in allowed else None

    def _expire(self):
        for origin, (until, _, _) in list(self.receipts.items()):
            if self.clock() >= until:
                self.receipts.pop(origin, None)
        identity = self.linked_identity if self.pending else None
        for key, p in list(self.pending.items()):
            changed = (p.owner if p.challenge else None) != identity
            if changed or self.clock() >= p.expires:
                self.pending.pop(key, None)
                self.mobile.changed()
                if p.owner:
                    self._remember(
                        p.origin,
                        Decision(
                            "Cambió la vinculación. Solicite la operación de nuevo."
                            if changed
                            else "La solicitud caducó sin ejecutarse."
                        ),
                    )

    def _remember(self, origin: Origin, decision: Decision):
        if len(self.receipts) >= 128:
            self.receipts.pop(next(iter(self.receipts)))
        self.receipts[origin] = (self.clock() + 300, secrets.token_hex(12), decision)

    def status(self, origin: Origin) -> dict:
        self._expire()
        receipt = self.receipts.get(origin)
        pending = next((p for p in self.pending.values() if p.origin == origin and p.owner), None)
        waiting = pending is not None
        return {
            "waiting": waiting or origin in self.running,
            "receipt": receipt[1] if receipt else None,
            "message": receipt[2].message if receipt else None,
            "method": receipt[2].method if receipt else "",
            "mobile": bool(waiting and self.mobile.identity),
            "mobile_received": bool(pending and pending.key in self.mobile.seen),
            "challenge_required": bool(pending and pending.challenge),
            "request_id": pending.request_id if pending else "",
            "audio_ready": self.audio.verifier.ready,
            "audio_registered": bool(self.audio.identity),
            "hud_linked": self.audio.hud_linked,
        }

    def voice_requests(self) -> list[dict]:
        self._expire()
        identity = self.linked_identity
        if not identity:
            return []
        return [
            {
                "ticket": p.key,
                "challenge": p.challenge,
                "digest": p.digest(),
                "label": p.label,
                "channel": p.origin.channel,
                "project": p.snapshot.get("project_slug") or "general",
                "ttl": max(0, int(p.expires - self.clock())),
            }
            for p in self.pending.values()
            if p.owner == identity and p.challenge
        ]

    async def on_device(
        self, ticket: str, challenge: str, accept: bool, *, method: str = "PC · voz"
    ) -> Decision:
        self._expire()
        p = self.pending.get(ticket)
        if (
            not p
            or not p.challenge
            or p.owner != self.linked_identity
            or not secrets.compare_digest(p.challenge, challenge)
        ):
            return Decision("La solicitud ya no está disponible en este equipo.")
        return await self._settle(p, accept, method=method)

    async def _resolve(self, origin: Origin, tool: str, args: dict) -> tuple[dict, str, str]:
        project = (await self.store.project_session(origin.session)).get("project") or {}
        snapshot = {"project_id": project.get("id"), "project_slug": project.get("slug")}
        kind = ""
        if tool == "close_agenda_item":
            row = await self.store.agenda_item(int(args["item_id"]))
            if not row or row.get("status") != "pending":
                raise ValueError("Missing or closed item")
            snapshot["item"] = row
            kind = row["kind"]
            noun = {"event": "la cita", "reminder": "el aviso", "task": "la tarea"}.get(
                kind, "la entrada"
            )
            verb = {"completed": "marcar como completada", "cancelled": "cancelar"}[args["status"]]
            if kind == "reminder" and args["status"] == "completed":
                verb = "marcar como completado"
            due = local_dt(row["due_at"], self.tools._tz) if row.get("due_at") else None
            label = f"{verb} {noun} «{_safe(row['title'])}»"
            if due:
                label += f" del {due:%d/%m/%Y} a las {due:%H:%M}"
        elif tool == "manage_routine":
            action = args["action"]
            label = _VERBS[action]
            if action != "clear_defaults":
                args["ref"] = args.get("ref") or self.tools.routines.recent(origin.session, project)
                refs = [args["ref"], *args.get("absorb", [])]
                if not refs[0] or len(refs) > 8:
                    raise ValueError("Ambiguous routine")

                def select(rows):
                    index = {reference(r): r for r in rows}
                    snapshot["routines"] = {ref: deepcopy(index[ref]) for ref in refs}
                    return []

                await self.store.edit_routines(select)
                labels = []
                for row in snapshot["routines"].values():
                    info = describe(row, self.tools._tz)
                    kind = "reminder" if "kind" in row else "alarm"
                    noun = "el aviso" if kind == "reminder" else "la alarma"
                    labels.append(f"{noun} «{_safe(info['label'] or noun)}» {describe_time(info)}")
                label += " " + " y ".join(labels)
                if action == "apply_suggestion":
                    key = (origin.session, project.get("slug", ""))
                    offer = deepcopy(self.tools.routines.offers[key])
                    snapshot["offer"] = offer
                    label += ", " + _options(offer["options"])
            if action in {"save_defaults", "clear_defaults"}:
                snapshot["defaults"] = await self.store.alarm_preferences(PREFS_SCOPE)
            changes = {k: v for k, v in args.items() if k not in {"action", "ref", "absorb"}}
            if changes:
                label += ", " + _options(changes)
        elif tool == "delete_project":
            items = await self.store.list_projects(status=None, include_legacy=True)
            query = str(args.get("name_or_slug") or "").strip().casefold()
            targets = [
                r
                for r in items
                if args.get("delete_all") or query in {r["name"].casefold(), r["slug"].casefold()}
            ]
            if not targets or (len(targets) > 1 and not args.get("delete_all")):
                raise ValueError("Ambiguous project")
            snapshot["targets"] = sorted((p["id"], p["slug"], p["name"]) for p in targets)
            label = "eliminar proyectos, archivos, historial y memorias de " + ", ".join(
                f"«{_safe(p['name'])}» ({_safe(p['slug'])})" for p in targets
            )
        else:
            if tool == "schedule_wake_up":
                snapshot["defaults"] = await self.store.alarm_preferences(PREFS_SCOPE)
            if tool in {"workspace_delete", "workspace_edit", "workspace_write"}:
                path = self.tools.project_workshop(project or None)._resolve_path(
                    args["path"], allow_root=False
                )
                if path.exists():
                    st = path.stat()
                    snapshot["file"] = (str(path), st.st_ino, st.st_size, st.st_mtime_ns)
            verb = {
                "schedule_wake_up": "crear una alarma",
                "create_agenda_item": "añadir a la agenda",
                "cancel_background_job": "cancelar la tarea en segundo plano",
            }.get(tool)
            label = f"{verb}, {_options(args)}" if verb else f"{tool} · {_brief_args(args)}"
        if len(label) > 2400:
            raise ValueError("Cannot summarize safely")
        return snapshot, label, kind

    async def prepare_biometric_calls(
        self,
        origin: Origin,
        calls: list[ToolCall],
        biometric: BiometricTurn | None,
        *,
        untrusted_tainted: bool = False,
    ) -> list[tuple[ToolCall, dict, dict, str]] | None:
        """Authorize and resolve protected tool calls in one turn using pre-verified biometrics."""
        self._expire()
        if (
            not biometric
            or not biometric.verified
            or origin.channel != "web"
            or not origin.device
            or origin.device != biometric.device
            or untrusted_tainted
            or origin in self.running
            or not calls
            or len(calls) > 5
        ):
            if biometric and biometric.verified:
                logging.getLogger(__name__).warning(
                    "Biometric turn skipped: channel=%s tainted=%s running=%s calls=%d",
                    origin.channel,
                    untrusted_tainted,
                    origin in self.running,
                    len(calls),
                )
            return None
        audio_id = self.audio.identity
        if not audio_id or audio_id != biometric.identity or not self.audio.hud_linked:
            logging.getLogger(__name__).warning(
                "Biometric turn identity mismatch: linked=%s audio=%s",
                bool(audio_id),
                self.audio.hud_linked,
            )
            return None
        if any(p.origin == origin and p.owner for p in self.pending.values()):
            logging.getLogger(__name__).warning(
                "Biometric turn skipped due to pending proposal on session=%s", origin.session
            )
            return None
        prepared: list[tuple[ToolCall, dict, dict, str]] = []
        try:
            for call in calls:
                args = deepcopy(call.arguments)
                args.pop("confirmed", None)
                if is_destructive_tool(call.name, args) and not has_destructive_intent(
                    biometric.heard, biometric.prompt
                ):
                    logging.getLogger(__name__).warning(
                        "Biometric turn refused destructive auto-exec without spoken verb: tool=%s",
                        call.name,
                    )
                    return None
                snap, label, _ = await self._resolve(origin, call.name, args)
                if call.name == "manage_routine" and args.get("action") in {
                    "merge",
                    "apply_suggestion",
                    "save_defaults",
                    "clear_defaults",
                }:
                    args["confirmed"] = True
                elif protection(call.name, args) == "owner":
                    args["confirmed"] = True
                prepared.append((call, args, snap, label))
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Biometric turn target resolution failed (%s): %s", origin.session, exc
            )
            return None
        return prepared

    async def execute_biometric_call(
        self,
        origin: Origin,
        call_name: str,
        args: dict,
        snap: dict,
        label: str,
    ) -> tuple[str, bool]:
        """Execute one biometric-authorized call through the server's commit lock."""
        async with self._commit:
            self.running.add(origin)
            try:
                payload, err = await self.tools.execute(
                    call_name,
                    args,
                    session_id=origin.session,
                    model_used="biometric-voice",
                    expected=snap,
                )
            finally:
                self.running.discard(origin)
            logging.getLogger(__name__).warning(
                "Biometric call executed (%s): tool=%s label=%s err=%s",
                origin.session,
                call_name,
                label,
                err,
            )
            return payload, err

    def _owner_name(self) -> str:
        parts = (self.cfg.user_name or "").strip().split()
        return parts[0] if parts else "el propietario"

    def unauthorized_turn_message(self, action: str = "esa operación") -> str:
        """Return a varied dry-humour JARVIS refusal naming only the owner's first name."""
        owner = self._owner_name()
        choices = [tpl for tpl in _JARVIS_UNAUTHORIZED_REPLIES if tpl != self._last_unauthorized]
        picked = secrets.choice(choices or _JARVIS_UNAUTHORIZED_REPLIES)
        self._last_unauthorized = picked
        return picked.format(owner=owner, action=action)

    def _biometric_fallback_decision(
        self,
        proposals: list[Proposal],
        biometric: BiometricTurn,
        *,
        untrusted_tainted: bool = False,
        include_followup: bool = True,
        short_desc: str = "",
    ) -> Decision:
        p = proposals[0]
        if not biometric.verified:
            action = (
                "ejecutar estas operaciones"
                if len(proposals) > 1
                else _action_phrase(p, personal=False, short_desc=short_desc)
            )
            return Decision(self.unauthorized_turn_message(action))
        action = (
            "ejecutar estas operaciones"
            if len(proposals) > 1
            else _action_phrase(p, personal=True, short_desc=short_desc)
        )
        followup = (
            p.request_id if (include_followup and len(proposals) == 1 and p.short_prompt) else ""
        )
        requirement = (
            "tras consultar contenido externo necesito su autorización expresa"
            if untrusted_tainted
            else "necesito su confirmación expresa"
        )
        return Decision(
            f"Señor, {requirement} para {action}. Puede autorizarlo con su voz o desde el "
            "dispositivo de autorización configurado.",
            followup_id=followup,
        )

    async def propose(
        self,
        origin: Origin,
        calls: list[ToolCall],
        *,
        biometric: BiometricTurn | None = None,
        untrusted_tainted: bool = False,
    ) -> Decision:
        self._expire()
        if origin.channel == "background":
            return Decision("La tarea requiere aprobación. Pídame el cambio directamente.")
        if origin in self.running:
            return Decision("Ya estoy ejecutando la operación autorizada. No la repetiré.")
        existing = [p for p in self.pending.values() if p.origin == origin and p.owner]
        if existing:
            if existing[0].challenge and biometric and biometric.attempted:
                return self._biometric_fallback_decision(
                    [existing[0]],
                    biometric,
                    untrusted_tainted=untrusted_tainted,
                    include_followup=False,
                )
            return self._waiting(existing[0])
        if len(calls) > 5 or len(self.pending) + len(calls) > 100:
            return Decision("Hay demasiados cambios pendientes. Pídame uno cada vez.")
        prepared = []
        first_short_desc = ""
        voice_unverified = bool(biometric and biometric.attempted and not biometric.verified)
        try:
            linked = self.linked_identity
            if (
                linked
                and origin.channel == "telegram"
                and (not self.owner or origin.device != f"tg:{self.owner}")
            ):
                return Decision("Solo el propietario puede proponer este cambio por Telegram.")
            for call in calls:
                args = deepcopy(call.arguments)
                args.pop("confirmed", None)
                owner_only = protection(call.name, args) == "owner" or not origin.device
                if owner_only and not linked and self.tools._protocols.current_spec.private_mode:
                    return Decision(
                        "El modo privado bloquea el envío de aprobaciones a Telegram. "
                        "No he ejecutado el cambio."
                    )
                owner = linked or (self.owner if owner_only else None)
                if (
                    owner_only
                    and not linked
                    and (
                        not owner
                        or not self.notify
                        or not self.cfg.telegram_configured
                        or (origin.channel == "telegram" and origin.device != f"tg:{owner}")
                    )
                ):
                    return Decision(
                        "No puedo solicitar la autorización del propietario por Telegram. "
                        "No he ejecutado el cambio."
                    )
                short_prompt = ""
                if (
                    len(calls) == 1
                    and origin.channel == "web"
                    and origin.device
                    and call.name == "sandbox_run"
                    and not self.cfg.sandbox_allow_local_fallback
                    and self.audio.hud_linked
                    and (safe := simple_python(args))
                ):
                    args["command"], parsed_short = safe
                    if not first_short_desc:
                        first_short_desc = parsed_short
                    # Do not invite a casual short reply after speaker biometrics failed.
                    if not voice_unverified:
                        short_prompt = parsed_short
                snap, label, kind = await self._resolve(origin, call.name, args)
                prepared.append(
                    Proposal(
                        secrets.token_urlsafe(18),
                        origin,
                        self.clock() + self.cfg.approval_ttl_seconds,
                        owner,
                        call.name,
                        json.dumps(args, ensure_ascii=False, sort_keys=True, allow_nan=False),
                        snap,
                        label,
                        kind,
                        "".join(
                            secrets.SystemRandom().sample("0123456789abcdefghijklmnopqrstuv", 4)
                        )
                        if linked
                        else "",
                        short_prompt=short_prompt,
                    )
                )
        except Exception:
            return Decision(
                "No he podido identificar el cambio con precisión. "
                "Revise el destino antes de continuar."
            )
        lines = []
        self.receipts.pop(origin, None)
        for p in prepared:
            self.pending[p.key] = p
            self.mobile.changed()
            if p.owner and not p.challenge:
                scope = p.snapshot["project_slug"] or "general"
                try:
                    await self.notify(
                        p.owner,
                        p.key,
                        f"NEO · {origin.channel} · Proyecto {scope}\n\n"
                        f"¿Autoriza esta operación?\n\n{p.label}\n\n"
                        f"Válida una vez durante {self.cfg.approval_ttl_seconds} segundos.",
                    )
                except Exception:
                    self.pending.pop(p.key, None)
                    lines.append("No se pudo entregar la solicitud. Ese cambio sigue bloqueado.")
        if linked:
            if biometric and biometric.attempted:
                return self._biometric_fallback_decision(
                    prepared,
                    biometric,
                    untrusted_tainted=untrusted_tainted,
                    short_desc=first_short_desc,
                )
            if prepared[0].short_prompt:
                p = prepared[0]
                return Decision(
                    f"Señor, ¿me autoriza a {p.short_prompt}?", followup_id=p.request_id
                )
            return self._waiting(prepared[0])
        if any(p.owner and p.key in self.pending for p in prepared):
            lines.append("Revise en su Telegram privado la operación pendiente de aprobación.")
        local = [p for p in prepared if not p.owner]
        if len(local) == 1:
            lines.insert(0, f"¿Confirma que quiere {local[0].label}?")
        elif local:
            lines.insert(0, self._choices(local))
        return Decision(" ".join(lines))

    @staticmethod
    def _waiting(p: Proposal) -> Decision:
        if p.challenge:
            return Decision(f"Señor, ¿me autoriza a {_action_phrase(p, personal=True)}?")
        return Decision("Esa operación requiere el botón de aprobación de su Telegram privado.")

    @staticmethod
    def _choices(items: list[Proposal]) -> str:
        choices = " ".join(f"{i}. {p.label}." for i, p in enumerate(items, 1))
        return f"Hay varios cambios. {choices} Indique cuál confirma por su número."

    async def reply(self, origin: Origin, text: str) -> Decision | None:
        """Only raw user turns can reach this method. Never pass tool output or model text."""
        self._expire()
        tickets = [p for p in self.pending.values() if p.origin == origin]
        phrase = words(text)
        status_query = phrase in (
            _YES
            | {
                "ya",
                "aprobado",
                "aprobada",
                "autorizado",
                "ya aprobe",
                "ya esta",
                "ya esta aprobado",
                "y el resultado",
                "que resultado dio",
                "cual fue el resultado",
            }
        ) or bool(re.search(r"\b(?:aprob\w*|autoriz\w*)\b.*\btelegram\b", phrase))
        if not tickets:
            if status_query and origin in self.running:
                return Decision("La operación autorizada sigue en curso.")
            if status_query and phrase not in _YES and (last := self.receipts.get(origin)):
                return Decision(last[2].message)
            return None
        if phrase in _NO:
            for p in tickets:
                self.pending.pop(p.key, None)
            self.mobile.changed()
            return Decision(
                "De acuerdo. He retirado las solicitudes pendientes de esta conversación."
            )
        items = [p for p in tickets if not p.owner]
        if not items:
            if tickets[0].challenge and (
                status_query or phrase in _ASK_FOR_PROOF or phrase.startswith("soy ")
            ):
                if origin.channel == "web" and self.audio.hud_linked and self.audio.verifier.ready:
                    return Decision(
                        "Señor, el dictado solo me da texto. Pulse el micrófono "
                        "y lea la frase que aparece en el panel."
                    )
                if origin.channel == "web" and self.mobile.identity:
                    return Decision(
                        "Señor, he recibido texto. Este panel aún no verifica su voz. "
                        "La solicitud sigue disponible en la aplicación de NEO."
                    )
                return Decision(
                    "Señor, he recibido texto. Para verificar su voz necesito la frase "
                    "de la solicitud "
                    "en un micrófono vinculado. La operación sigue pendiente."
                )
            if status_query or phrase.startswith("soy "):
                return self._waiting(tickets[0])
            return None
        pick = re.fullmatch(
            r"(?:si |confirmo )?(?:la |el |opcion |la opcion )?"
            r"(1|2|3|4|5|uno|dos|tres|cuatro|cinco|primera|segunda|tercera|cuarta|quinta)",
            phrase,
        )
        selected = items
        if pick and (len(items) > 1 or phrase.startswith("confirmo ")):
            value = pick[1]
            index = (
                int(value) - 1
                if value.isdigit()
                else (
                    "uno dos tres cuatro cinco primera segunda tercera cuarta quinta".split().index(
                        value
                    )
                    % 5
                )
            )
            selected = items[index : index + 1]
        elif phrase in {
            "si solo el aviso",
            "si solo el recordatorio",
            "si solo la cita",
            "si solo la alarma",
        }:
            kind = "event" if "cita" in phrase else "alarm" if "alarma" in phrase else "reminder"
            selected = [p for p in items if p.kind == kind]
        elif phrase not in _YES:
            for p in items:
                self.pending.pop(p.key, None)
            return None
        if len(selected) != 1:
            return Decision(self._choices(items))
        for p in items:
            self.pending.pop(p.key, None)
        return await self._execute(selected[0])

    async def telegram(self, actor: int, key: str, accept: bool) -> Decision:
        self._expire()
        p = self.pending.get(key)
        if not p or not p.owner or actor != p.owner or actor != self.owner or self.linked_identity:
            return Decision("La solicitud ya no está disponible para esta cuenta.")
        return await self._settle(p, accept)

    async def _settle(self, p: Proposal, accept: bool, *, method: str = "") -> Decision:
        if self.pending.get(p.key) is not p:
            return Decision("La solicitud ya no está disponible.")
        if p.origin in self.running:
            return Decision("Espere a que finalice la operación anterior.")
        self.pending.pop(p.key)
        self.mobile.changed()
        self.running.add(p.origin)
        try:
            result = (
                await self._execute(p)
                if accept
                else Decision("Solicitud rechazada. No he ejecutado la operación.")
            )
            if method:
                result = replace(result, method=method)
            self._remember(p.origin, result)
            try:
                session = (await self.store.project_session(p.origin.session)).get("project")
                if (session or {}).get("id") == p.snapshot["project_id"]:
                    key = project_history_session(session) if session else p.origin.session
                    await self.store.append_message(
                        key, "assistant", result.message, channel=p.origin.channel
                    )
            except Exception:
                # The device and the original panel still have their receipt.
                pass
            return result
        finally:
            self.running.discard(p.origin)

    async def _execute(self, p: Proposal) -> Decision:
        async with self._commit:
            if p.owner and (self.linked_identity or self.owner) != p.owner:
                return Decision("Ha cambiado el dispositivo de autorización. Solicítelo de nuevo.")
            if not p.owner and self.linked_identity:
                return Decision("El equipo acaba de vincularse. Solicite el cambio de nuevo.")
            args = json.loads(p.arguments)
            try:
                current, label, _ = await self._resolve(p.origin, p.tool, args)
                if current != p.snapshot or label != p.label or self.clock() >= p.expires:
                    return Decision(
                        "El destino cambió o la solicitud caducó. Pídame el cambio de nuevo."
                    )
            except Exception:
                return Decision("No he podido revalidar el destino. No he aplicado el cambio.")
            if (p.owner if p.challenge else None) != self.linked_identity:
                return Decision("Ha cambiado el dispositivo de autorización. Solicítelo de nuevo.")
            if p.tool == "manage_routine":
                if args["action"] in {
                    "merge",
                    "apply_suggestion",
                    "save_defaults",
                    "clear_defaults",
                }:
                    args["confirmed"] = True
            elif p.owner and protection(p.tool, args) == "owner":
                args["confirmed"] = True
            payload, err = await self.tools.execute(
                p.tool,
                args,
                session_id=p.origin.session,
                model_used="authorized",
                expected=p.snapshot,
            )
            result = json.loads(payload)
            if p.tool == "sandbox_run":
                if result.get("timed_out"):
                    return Decision(
                        "La prueba del entorno aislado agotó el tiempo disponible.", p.tool
                    )
                if err or "exit_code" not in result:
                    return Decision(
                        "No pude ejecutar la prueba. Revise el servicio neo-sandbox.", p.tool
                    )
                code = int(result["exit_code"])
                output = str(result.get("stdout") or "").strip()
                # Untrusted output may contain instructions, secrets or markup. Only relay
                # a scalar result to the conversation and the external approval channel.
                message = f"La prueba del entorno aislado terminó con código {code}."
                spoken = "Prueba completada, señor."
                if re.fullmatch(r"[-+]?\d{1,40}(?:[.,]\d{1,16})?", output):
                    message += f" El resultado es {output}."
                    spoken = f"El resultado es {output}, señor."
                elif output:
                    message += " Hay salida de texto. La he omitido en el aviso por privacidad."
                return Decision(message, p.tool, spoken=spoken if code == 0 else "")
            if err or result.get("ok") is False:
                return Decision(
                    "La operación autorizada no se pudo completar. "
                    "Revise el estado antes de reintentar.",
                    p.tool,
                )
            try:
                if p.tool == "close_agenda_item":
                    updated = await self.store.agenda_item(int(args["item_id"]))
                    if not updated or updated["status"] != args["status"]:
                        raise ValueError
                    if args["status"] == "cancelled":
                        return await self._cancel_receipt(updated, p.tool)
                    return Decision("He comprobado que la entrada figura como completada.", p.tool)
                if p.tool == "manage_routine" and args["action"] == "cancel":
                    ref = args["ref"]
                    if ref.startswith("reminder:"):
                        row = await self.store.agenda_item(int(ref.split(":")[1]))
                        if not row or row["status"] != "cancelled":
                            raise ValueError
                        return await self._cancel_receipt(row, p.tool)
                    elif any(reference(r) == ref for r in await self.store.list_wake_schedules()):
                        raise ValueError
            except Exception:
                return Decision(
                    "He enviado el cambio, pero no he podido comprobar el estado final.", p.tool
                )
            if result.get("confirmation"):
                return Decision(result["confirmation"], p.tool)
            if p.tool == "delete_project" and result.get("ok"):
                return Decision("El servicio ha confirmado el borrado solicitado.", p.tool)
            return Decision(
                f"Operación autorizada tramitada por {p.tool}. Revise el resultado en el servicio.",
                p.tool,
            )

    async def _cancel_receipt(self, row: dict, tool: str) -> Decision:
        if row["kind"] == "reminder":
            try:
                pending = await self.store.list_agenda_items(status="pending", limit=100)
                if row.get("due_at") and any(
                    r["kind"] == "event"
                    and r["due_at"] == row["due_at"]
                    and words(r["title"]) == words(row["title"])
                    for r in pending
                ):
                    return Decision(
                        "He cancelado el aviso y comprobado que la cita sigue en la agenda.", tool
                    )
            except Exception:
                return Decision(
                    "El aviso está cancelado. No he podido comprobar el resto de la agenda.", tool
                )
            return Decision("He comprobado que el aviso está cancelado.", tool)
        return Decision("He comprobado que la entrada está cancelada.", tool)
