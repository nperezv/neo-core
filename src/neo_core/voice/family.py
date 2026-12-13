"""Opt-in local satellite. No access to personal sessions, model tools or approvals."""

import asyncio
import hmac
import json
import logging
import math
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field

from neo_core.config import Settings
from neo_core.core.conversation import words
from neo_core.tools.home_assistant import HomeAssistantClient

logger = logging.getLogger(__name__)
RATE = 16000
MIN_FRAMES = 400
ROOMS = {"cocina": "kitchen", "entrada": "entrance", "salon": "living_room"}
COMMANDS = [
    "qué hora es",
    "dime la hora por favor",
    "neo",
    "no",
    "cancela",
    "no enciendas",
    "no apagues",
    "enciende las luces de la cocina",
    "apaga la luz de la entrada",
    "apaga las luces del salón",
    "por favor",
    "[unk]",
]
LIGHTS = re.compile(
    r"(?:neo )?(?:por favor )?(enciende|apaga) (?:la luz|las luces) "
    r"(?:de la |del |de |en la |en el )(cocina|entrada|salon)(?: por favor)?"
)


class Member(BaseModel):
    model_config = ConfigDict(extra="forbid")
    greeting: str = Field(max_length=32, pattern=r"^[\wáéíóúñÁÉÍÓÚÑ ]+$")
    lights: list[str] = Field(default_factory=list)
    samples: list[list[float]] = Field(min_length=3, max_length=10)


class Household(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # These are deployment-specific calibration parameters, not identity guarantees.
    min_similarity: float = Field(ge=0.5, le=1)
    min_margin: float = Field(ge=0.05, le=1)
    members: list[Member] = Field(min_length=1, max_length=16)


def unit(vector: list[float]) -> list[float]:
    norm = math.hypot(*vector)
    if not norm or not math.isfinite(norm):
        raise ValueError("Invalid voice vector")
    return [v / norm for v in vector]


def identify(result: dict, household: Household) -> Member | None:
    if result.get("spk_frames", 0) < MIN_FRAMES or not result.get("spk"):
        return None
    try:
        heard = unit(result["spk"])
        scores = []
        for member in household.members:
            matches = [
                sum(a * b for a, b in zip(heard, unit(sample), strict=True))
                for sample in member.samples
            ]
            scores.append(sum(matches) / len(matches))
        order = sorted(range(len(scores)), key=scores.__getitem__, reverse=True)
        best = scores[order[0]]
        if best < household.min_similarity:
            return None
        if len(order) > 1 and best - scores[order[1]] < household.min_margin:
            return None
        return household.members[order[0]]
    except (ValueError, TypeError, OverflowError):
        return None


class FamilyVoice:
    """One bounded push-to-talk stream per process. Only explicit end commits a turn."""

    def __init__(self, cfg: Settings):
        self.cfg = cfg
        self._lock = asyncio.Lock()
        self._model = None
        self._speaker = None

    def _recognizer(self, *, enrollment: bool = False):
        from vosk import KaldiRecognizer, Model, SpkModel

        if self._model is None:
            self._model = Model(self.cfg.family_stt_model)
        recognizer = KaldiRecognizer(self._model, RATE)
        if not enrollment:
            if (Path(self.cfg.family_stt_model) / "graph" / "Gr.fst").is_file():
                recognizer.SetGrammar(json.dumps(COMMANDS, ensure_ascii=False))
            recognizer.SetWords(True)
        if self.cfg.family_profiles:
            if not self.cfg.family_speaker_model:
                raise ValueError("Missing local speaker model")
            if self._speaker is None:
                self._speaker = SpkModel(self.cfg.family_speaker_model)
            recognizer.SetSpkModel(self._speaker)
        return recognizer

    def _match(self, result: dict) -> Member | None:
        if not self.cfg.family_profiles:
            return None
        directory = Path(self.cfg.family_profiles)
        home = Household.model_validate_json((directory / "household.json").read_bytes())
        return identify(result, home)

    async def respond(self, result: dict, ha: HomeAssistantClient | None) -> str:
        # Only Vosk's own final result is passed here. No speaker claim from the client.
        text = words(result.get("text", ""))
        person = await asyncio.to_thread(self._match, result)
        question = text.removeprefix("neo ").removeprefix("por favor ").removesuffix(" por favor")
        if question in {"que hora es", "dime la hora", "la hora", "hora"}:
            title = f", {person.greeting}" if person else ""
            now = datetime.now(ZoneInfo(self.cfg.timezone))
            return f"Son las {now:%H:%M}{title}."
        match = LIGHTS.fullmatch(text)
        if not person or not match:
            return "Desde aquí puedo decir la hora y atender peticiones de luces autorizadas."
        heard = result.get("result") or []
        if len(heard) != len(text.split()) or any(
            words(w.get("word", "")) != expected or not 0.75 <= w.get("conf", 0) <= 1
            for w, expected in zip(heard, text.split(), strict=True)
        ):
            return "No he entendido la orden con claridad. No he tocado las luces."
        target = ROOMS[match[2]]
        if target not in self.cfg.family_light_targets or target not in person.lights:
            return "Esa zona no está autorizada en este perfil."
        if ha is None:
            return "No puedo acceder a las luces en este momento."
        report = await ha.set_lights(target, turn_on=match[1] == "enciende")
        if not report.ok or not report.verified:
            return "No he podido verificar todas las luces solicitadas."
        return f"He comprobado el cambio de luces, {person.greeting}."

    async def _read(self, socket: WebSocket) -> dict:
        rec = await asyncio.to_thread(self._recognizer)
        total = 0
        phrases = []
        last = ""
        for _ in range(800):
            msg = await socket.receive()
            if msg["type"] == "websocket.disconnect":
                raise WebSocketDisconnect
            if msg.get("text") == "end":
                final = json.loads(await asyncio.to_thread(rec.FinalResult))
                if final.get("text", "").strip():
                    phrases.append(final)
                # "Neo" may be a separate segment. Do not inherit its speaker vector.
                if len(phrases) == 2 and words(phrases[0]["text"]) == "neo":
                    return phrases[1]
                # A second command could be a correction, another voice, or a TV.
                return phrases[0] if len(phrases) == 1 else {}
            data = msg.get("bytes")
            if not data or len(data) % 2 or len(data) > RATE:
                raise ValueError("Expected PCM16")
            total += len(data)
            if total > RATE * 2 * 12:
                raise ValueError("Voice turn too long")
            if await asyncio.to_thread(rec.AcceptWaveform, data):
                result = json.loads(await asyncio.to_thread(rec.Result))
                if result.get("text", "").strip():
                    phrases.append(result)
                await socket.send_json({"type": "pause", "text": result.get("text", "")})
                last = ""
            else:
                partial = json.loads(await asyncio.to_thread(rec.PartialResult)).get("partial", "")
                if partial and partial != last:
                    await socket.send_json({"type": "partial", "text": partial})
                    last = partial
        raise ValueError("Too many packets")

    async def listen(self, socket: WebSocket, ha: HomeAssistantClient | None) -> None:
        token = self.cfg.family_device_token.strip()
        if (
            len(token) < 32
            or not self.cfg.family_stt_model
            or token in {self.cfg.assist_api_token.strip(), self.cfg.telegram_bot_token.strip()}
            or not hmac.compare_digest(
                socket.headers.get("authorization", "").encode(), f"Bearer {token}".encode()
            )
        ):
            await socket.close(code=1008)
            return
        if self._lock.locked():
            await socket.close(code=1013)
            return
        async with self._lock:
            await socket.accept()
            try:
                async with asyncio.timeout(25):
                    result = await self._read(socket)
                reply = await self.respond(result, ha)
                await socket.send_json({"type": "final", "reply": reply})
                await socket.close()
            except WebSocketDisconnect:
                return
            except Exception as exc:
                logger.warning("Family satellite unavailable (%s)", type(exc).__name__)
                await socket.close(code=1011)
