"""NEO Mark II | owner station. Audio never crosses the network."""

import ctypes
import json
import math
import re
import secrets
import sys
import time
import unicodedata
from ctypes import wintypes
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
if (ROOT / "packages").is_dir():
    sys.path.insert(0, str(ROOT / "packages"))

from cryptography.fernet import Fernet  # noqa: E402

WORDS = (
    "montaña ventana moneda planeta madera paloma molino naranja guitarra camino "
    "tormenta camisa semilla castillo ballena pirata bandera domingo caballo manzana "
    "palacio corona verano invierno mariposa tomate pelota chocolate escuela diamante "
    "amigo elefante"
).split()
PREFIX = "confirmo esta operación con el código"
LIMIT = 0.78
SAMPLE_COUNT = 3
RATE = 16000
SECONDS = 10


def phrase(challenge):
    if not re.fullmatch(r"[0-9a-v]{4}", challenge) or len(set(challenge)) != 4:
        raise ValueError("Desafío incorrecto.")
    return PREFIX.capitalize() + " " + " ".join(WORDS[int(n, 32)] for n in challenge)


def clean(value):
    plain = unicodedata.normalize("NFKD", value.casefold())
    return " ".join(
        re.findall(r"[a-z0-9]+", "".join(c for c in plain if not unicodedata.combining(c)))
    )


def normalize(values):
    norm = math.hypot(*values)
    if not math.isfinite(norm) or norm <= 0 or len(values) != 128:
        raise ValueError("La voz es demasiado breve o la muestra no es válida.")
    return [v / norm for v in values]


def features(result, challenge):
    target = clean(phrase(challenge))
    heard = clean(result.get("text", ""))
    if heard != target:
        raise ValueError("No he entendido la frase exacta. Repita despacio cada palabra.")
    words = result.get("result") or []
    if len(words) != len(target.split()) or any(
        clean(row.get("word", "")) != word or not 0.75 <= row.get("conf", 0) <= 1
        for row, word in zip(words, target.split(), strict=True)
    ):
        raise ValueError("La frase es poco clara. Acerque el micrófono e inténtelo de nuevo.")
    if result.get("spk_frames", 0) < 400:
        raise ValueError("Necesito cuatro segundos de voz. Lea más despacio.")
    return normalize(result.get("spk", []))


def verify(sample, references):
    current = normalize(sample)
    scores = [sum(x * y for x, y in zip(current, normalize(v), strict=True)) for v in references]
    if not scores or min(scores) < 0.6 or sum(scores) / len(scores) < LIMIT:
        raise ValueError("La voz no coincide lo suficiente. No he autorizado nada.")


class Engine:
    def __init__(self):
        import vosk

        vosk.SetLogLevel(-1)
        self.model = vosk.Model(str(ROOT / "models" / "vosk-model-small-es-0.42"))
        self.speaker = vosk.SpkModel(str(ROOT / "models" / "vosk-model-spk-0.4"))

    def decode(self, pcm):
        from vosk import KaldiRecognizer

        rec = KaldiRecognizer(self.model, RATE)
        # Decode all words independently. Never fit the recognizer to the expected answer.
        grammar = [PREFIX, *WORDS, "no confirmo", "no autorizo", "cancelar", "rechazo", "[unk]"]
        rec.SetGrammar(json.dumps(grammar, ensure_ascii=False))
        rec.SetWords(True)
        rec.SetSpkModel(self.speaker)
        rec.AcceptWaveform(pcm)
        return json.loads(rec.FinalResult())

    def capture(self, challenge, report):
        import sounddevice as sd

        chunks = []
        with sd.RawInputStream(samplerate=RATE, channels=1, dtype="int16") as mic:
            for i in range(SECONDS):
                report(f"Grabando · {SECONDS - i} s restantes. Lea la frase una vez.")
                chunk, overflow = mic.read(RATE)
                if overflow:
                    raise ValueError("Se ha cortado el audio. Vuelva a intentarlo.")
                chunks.append(bytes(chunk))
        report("Micrófono cerrado. Comprobando la frase en este PC…")
        return features(self.decode(b"".join(chunks)), challenge)


class Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def protect(data, *, decrypt=False):
    """Use Windows DPAPI for this Windows account. No plaintext fallback."""
    buf = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.addressof(buf))
    dest = Blob()
    dll = ctypes.windll.crypt32
    method = dll.CryptUnprotectData if decrypt else dll.CryptProtectData
    if not method(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(dest)):
        raise OSError("Windows no pudo proteger o abrir el perfil.")
    try:
        return ctypes.string_at(dest.data, dest.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dest.data))


class Station:
    def __init__(self, root=ROOT):
        self.root = root
        self.path = root / "private" / "owner.dat"
        self.cfg = {}
        if self.path.is_file():
            self.cfg = json.loads(protect(self.path.read_bytes(), decrypt=True))
        self.base = (root / "server.txt").read_text(encoding="utf-8-sig").strip().rstrip("/")
        url = urlparse(self.base)
        if url.scheme not in ("http", "https") or not url.hostname or url.username or url.query:
            raise ValueError("Revise server.txt.")

    def save(self):
        blob = protect(json.dumps(self.cfg).encode())
        self.path.parent.mkdir(exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_bytes(blob)
        tmp.replace(self.path)

    def exchange(self, action, *, secret=None, **arguments):
        import requests

        cipher = Fernet((secret or self.cfg["device"]).encode())
        nonce = secrets.token_hex(16)
        body = dict(type="request", nonce=nonce, action=action, **arguments)
        token = cipher.encrypt(json.dumps(body).encode()).decode()
        with requests.Session() as s:
            s.trust_env = False
            r = s.post(
                self.base + "/v1/approvals/device",
                json={"envelope": token},
                timeout=(4, 130 if action == "approve" else 8),
                allow_redirects=False,
            )
        if r.status_code == 403:
            raise ValueError("Código caducado o PC sin vincular. Compruebe el servidor.")
        if r.status_code != 200:
            raise ValueError(
                "El servidor aún no admite esta operación. Compruebe la actualización."
            )
        reply = json.loads(cipher.decrypt(r.json()["envelope"].encode()))
        if reply.get("type") != "response" or reply.get("nonce") != nonce:
            raise ValueError("Respuesta no válida. Compruebe el estado en el panel.")
        return reply

    def link(self, code):
        if len(self.cfg.get("samples", [])) != SAMPLE_COUNT or not self.cfg.get("verified"):
            raise ValueError("Compruebe primero su perfil.")
        if self.cfg.get("device"):
            raise ValueError("Ya existe una clave. No se puede sobrescribir.")
        key = self.cfg.setdefault("candidate", Fernet.generate_key().decode())
        self.save()
        # If the server saved the previous pairing but the reply was lost, recover it.
        try:
            self.exchange("poll", secret=key)
        except Exception:
            if len(code) != 44:
                raise ValueError("Pegue solo la línea del código de vinculación.") from None
            reply = self.exchange("pair", secret=code, device=key)
            if reply.get("paired") is not True:
                raise ValueError("No se pudo confirmar la vinculación.") from None
        self.cfg["device"] = self.cfg.pop("candidate")
        self.save()

    def authorize(self, proposal, sample):
        references = self.cfg.get("samples", [])
        if len(references) != SAMPLE_COUNT or not self.cfg.get("verified"):
            raise ValueError("Perfil incompleto.")
        verify(sample, references)
        if time.monotonic() >= proposal["until"]:
            raise ValueError("La propuesta ha caducado.")
        return self.exchange("approve", ticket=proposal["ticket"], challenge=proposal["challenge"])
