"""Coordinate the spoken channel, opening and final answer for one user turn."""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from neo_core.core.conversation import Intent, daypart, words

ACK_DELAY_SECONDS = 3.2
SPOKEN_BLOCK_CHARS = 1100
_TECH_HEADING_RE = re.compile(r"\r?\n+#{2,3}\s+Detalles técnicos\b[^\r\n]*(?:\r?\n|$)")


def _should_emit_early_tool_ack(tool_name: str, args: dict[str, Any] | None = None) -> bool:
    """Only emit immediate voice ack when a tool genuinely incurs multi-second external latency."""
    payload = args or {}
    action = str(payload.get("action") or "").strip().lower()
    confirmed = bool(payload.get("confirmed"))

    if tool_name == "pve_lab_provision":
        return action in {
            "download_vztmpl",
            "download_cloud_image",
            "create_lxc",
            "create_vm",
            "clone",
            "stack",
            "export_inventory",
        }
    if tool_name == "pve_lab_lifecycle":
        if action in {"destroy", "destroy_pool", "convert_template"}:
            return confirmed
        return action in {"start", "shutdown", "stop", "reboot", "snapshot", "rollback"}
    if tool_name == "awx_manage":
        if action in {"sync_project", "wait_job"}:
            return True
        if action in {"launch_job", "create_project"}:
            return confirmed
        return False
    if tool_name == "workspace_git":
        if action in {"clone", "pull"}:
            return True
        return action == "push" and confirmed
    return tool_name in {
        "sandbox_run",
        "spawn_background_job",
        "web_search",
        "fetch_url",
    }


def _voice_ack_phrase(
    tool_name: str | None = None,
    *,
    action: str = "",
    user_text: str = "",
    exclude: str = "",
    title: str = "señor",
) -> str:
    """Describe the real operation, never infer an action from a keyword in a user question."""
    name = tool_name or ""
    if name == "awx_manage" and action == "wait_job":
        options = ("Espero el resultado de AWX.", "Veamos cómo va la ejecución.")
    elif name == "awx_manage" and action == "sync_project":
        options = (
            "Voy a sincronizar el proyecto en AWX.",
            "Vamos a actualizar el proyecto en AWX.",
        )
    elif name == "pve_lab_provision" and action == "export_inventory":
        options = ("Preparo el inventario del laboratorio.", "Voy a exportar el inventario.")
    elif name.startswith("awx_"):
        options = ("Consulto AWX.", "Un momento, voy a revisar AWX.")
    elif name.startswith("pve_lab_"):
        options = ("Voy a revisar el laboratorio.", "Consulto Proxmox.")
    elif name in {"web_search", "fetch_url"}:
        options = ("Voy a contrastar las fuentes.", "Déjeme consultar esa información.")
    elif name in {"get_lights_status", "get_ha_entity", "check_system_health"}:
        options = ("Voy a comprobar cómo está ahora.", "Déjeme comprobar el estado actual.")
    elif name == "workspace_git":
        options = ("Consulto el repositorio.", "Un momento, estoy con el repositorio.")
    elif name == "sandbox_run":
        options = ("Voy a comprobarlo en el entorno de pruebas.", "Veamos qué dicen las pruebas.")
    elif name == "spawn_background_job":
        options = ("Voy a preparar la tarea.", "Me ocupo de prepararlo.")
    elif name == "get_morning_digest":
        options = ("Le preparo el resumen.", "Voy a ponerle al día.")
    elif name == "get_weather":
        options = ("Consulto la previsión.", "Veamos qué tiempo nos espera.")
    elif not name and Intent.read(user_text).greeting == "hola":
        options = (f"Hola, {title}.", "Le escucho.")
    else:
        return ""
    return next(option for option in options if option != exclude)


@dataclass(slots=True)
class VoiceTurn:
    """A channel has exactly one owner. A model tool cannot double-cast the HUD reply."""

    mode: str
    intent: Intent
    now: datetime
    title: str
    first_name: str = ""
    opening: str = ""
    announced: bool = False
    attempted: bool = False
    finalized: bool = False
    speaker_unverified: bool = False

    @property
    def speaker(self) -> bool:
        return self.mode in {"speaker", "both"}

    @property
    def browser(self) -> bool:
        return self.mode in {"browser", "both"}

    @property
    def automatic(self) -> bool:
        return self.speaker or self.mode == "assist"

    @property
    def allow_announcement(self) -> bool:
        return not self.automatic and (not self.browser or self.intent.speaker_request)

    def guidance(self) -> str:
        if self.automatic:
            return (
                "The voice channel delivers your answer itself. Reply with the actual spoken "
                "words. Never call speak_on_speaker or narrate dispatch, receipt or playback. "
                "Aim for at most two short, connected sentences for routine status updates or "
                "simple questions, keeping all decisions, risks and dates in those sentences. "
                "Whenever the user explicitly asks for details, recipes, ingredients, lists, "
                "step-by-step instructions or full explanations, deliver the complete requested "
                "content right in the main answer so it is read aloud in full—never hide "
                "requested user content under '### Detalles técnicos'. Reserve "
                "'### Detalles técnicos' strictly for optional unrequested diagnostics (entity "
                "IDs, commands, logs, raw metrics) on technical queries, and omit it otherwise."
            )
        if self.intent.speaker_request:
            return (
                "Use speak_on_speaker only for an explicit request to speak aloud now. "
                "Collect all the facts first. Send the actual answer once, in one announcement. "
                "Report any failure honestly and never claim the user heard it."
            )
        if self.browser:
            return (
                "Write for the ear. For routine status updates or simple questions prefer at most "
                "two short, connected sentences, keeping dates, risks and permission requests "
                "audible. Whenever the user explicitly asks for details, recipes, ingredients, "
                "lists, step-by-step instructions or full explanations, deliver the complete "
                "requested content right in the main answer so it is read aloud in full—never "
                "hide requested user content under '### Detalles técnicos'. Reserve "
                "'### Detalles técnicos' strictly for optional unrequested diagnostics (entity "
                "IDs, commands, logs, raw metrics) on technical queries, and omit it otherwise."
            )
        return ""

    def acknowledgement(
        self, tool: str | None, action: str, previous: str, *, delayed: bool
    ) -> str:
        intent = self.intent
        if (
            intent.social_only
            or self.attempted
            or intent.speaker_request
            or intent.dismiss
            or intent.urgent
        ):
            return ""
        if intent.greeting:
            if not delayed or intent.greeting not in {
                "buenos dias",
                "buenas tardes",
                "buenas noches",
                "hola",
            }:
                return ""
            salutation = {
                "morning": "Buenos días",
                "afternoon": "Buenas tardes",
                "night": "Buenas noches",
            }[daypart(self.now)]
            # Leave incongruous greetings and playful replies to the conversational model.
            if intent.greeting not in {"hola", words(salutation)}:
                return ""
            if self.speaker_unverified:
                self.opening = f"{salutation}."
            else:
                self.opening = f"{salutation}, {self.title}." if self.title else f"{salutation}."
            if self.opening == previous:
                self.opening = ""
            return self.opening
        if not tool:
            return ""
        return _voice_ack_phrase(tool, action=action, exclude=previous, title=self.title)

    def reconcile(self, text: str, *, personal: bool = True) -> str:
        body = self._join_opening(text)
        if (
            not personal
            or self.speaker_unverified
            or not self.title
            or not body.strip()
            or body.startswith(("~~~", "    "))
        ):
            return body
        # Keep a single vocative, including a greeting already sent to the synthesizer.
        title = re.escape(self.title)
        seen = False

        def once(m: re.Match) -> str:
            nonlocal seen
            if not seen:
                seen = True
                return m.group()
            return ""

        if "`" not in body:
            body = re.sub(rf"(?m)^{title},\s+|,\s*{title}(?=[,.!?])", once, body, flags=re.I)
        personal_answer = (
            self.intent.asks_advice or self.intent.night_review or self.intent.briefing
        )
        if (
            personal_answer
            and not seen
            and len(body) > 15
            and not self.intent.urgent
            and not re.search(rf"\b{title}\b", body, re.I)
            and not body.startswith(("`", "#", "{", "["))
        ):
            first = re.search(r"(?<!\d)[.!](?=\s|$)|(?<=\d)\.(?=\s|$)", body)
            if first and first.start() < 140 and "?" not in body[: first.start()]:
                body = body[: first.start()] + ", " + self.title + body[first.start() :]
            else:
                body = self.title.capitalize() + ", " + body
        return body

    def _join_opening(self, text: str) -> str:
        if not self.opening:
            return text
        names = "|".join(
            re.escape(s) for s in (self.first_name, self.title, "señor", "señora") if s
        )
        body = re.sub(
            r"^\s*[¡!¿?]*\s*(?:hola|buenos días|buenas (?:tardes|noches))"
            rf"(?:,?\s+(?:{names}))?(?:[,.!¡:]+\s*|\s*$)",
            "",
            text,
            count=1,
            flags=re.I,
        ).strip()
        return f"{self.opening} {body}".strip()

    @staticmethod
    def spoken(text: str) -> str:
        parts = _TECH_HEADING_RE.split(text, maxsplit=1)
        if len(parts) > 1 and parts[0].strip():
            return parts[0].rstrip()
        return text

    def unspoken(self, text: str) -> str:
        text = self.spoken(text)
        return text.removeprefix(self.opening).lstrip() if self.opening else text
