"""Local verification shared by the PC HUD and the future trusted Assist audio adapter."""

import json
import math
import secrets
from pathlib import Path

from neo_core.core.conversation import words
from neo_core.voice.models import ES

PREFIX = "confirmo esta operación con el código"
LEXICON = (
    "montaña ventana moneda planeta madera paloma molino naranja guitarra camino "
    "tormenta camisa semilla castillo ballena pirata bandera domingo caballo manzana "
    "palacio corona verano invierno mariposa tomate pelota chocolate escuela diamante "
    "amigo elefante"
).split()
RATE = 16_000
MAX_BYTES = 12 * RATE * 2
# Do not reinterpret existing profiles when changing the HUD enrollment method.
LEGACY_MATCHER = "pairwise-v1"
HUD_MATCHER = "centroid-v2"
MIN_SIMILARITY = 0.75
MEAN_SIMILARITY = 0.85
CENTROID_MIN = 0.80
SUPPORT_MIN = 0.70
REFERENCE_FLOOR = 0.60
SHORT_CONFIRMATIONS = (
    "sí adelante puede continuar con la prueba en el entorno aislado",
    "sí adelante puede continuar con esta operación",
    "sí adelante puede realizar esta operación",
    "sí adelante puede hacer la prueba en el entorno aislado",
    "sí adelante quiero que haga la prueba en el entorno aislado",
    "sí adelante con la prueba cuando quiera",
    "sí adelante puede continuar con la operación",
    "sí confirmo esta operación adelante con la prueba",
    "sí confirmo esta operación en el entorno aislado",
    "sí adelante puede continuar con la prueba",
    "sí adelante puede ejecutar la prueba en el entorno aislado",
    "sí adelante neo",
    "sí neo adelante",
    "sí adelante con la prueba",
    "sí neo adelante con la prueba",
    "sí adelante con la prueba en el entorno aislado",
    "sí neo adelante con la prueba en el entorno aislado",
    "sí adelante con el cálculo",
    "sí neo adelante con el cálculo",
)
SHORT_REFUSALS = ("no", "cancela", "cancelar", "no cancela", "no cancela la prueba", "no lo hagas")


class Retry(ValueError):
    pass


def challenge():
    return "".join(secrets.SystemRandom().sample("0123456789abcdefghijklmnopqrstuv", 4))


def phrase(code: str) -> str:
    if len(code) != 4 or len(set(code)) != 4:
        raise ValueError("Invalid challenge")
    return PREFIX.capitalize() + " " + " ".join(LEXICON[int(n, 32)] for n in code)


def unit(vector):
    if len(vector) != 256 or not math.isfinite(norm := math.hypot(*vector)) or norm <= 0:
        raise Retry("No he podido medir la voz. Repita la lectura.")
    return [float(v / norm) for v in vector]


def matches(sample, references):
    """Original rule for unversioned profiles and Assist."""
    if len(references) != 3:
        return False
    sample = unit(sample)
    scores = [math.sumprod(sample, unit(row)) for row in references]
    return min(scores) >= MIN_SIMILARITY and sum(scores) / len(scores) >= MEAN_SIMILARITY


def consistent_trio(vectors):
    """Reject mixed reference sets before computing their center."""
    if len(vectors) != 3:
        return False
    vectors = [unit(row) for row in vectors]
    for i, vector in enumerate(vectors):
        scores = [math.sumprod(vector, other) for j, other in enumerate(vectors) if j != i]
        if min(scores) < REFERENCE_FLOOR or sum(scores) / len(scores) < SUPPORT_MIN:
            return False
    return True


def matches_centroid(sample, references):
    """Compare a separate reading to the normalized sum and check individual support."""
    if not consistent_trio(references):
        return False
    rows = [unit(row) for row in references]
    center = unit([math.fsum(column) for column in zip(*rows, strict=True)])
    sample = unit(sample)
    scores = sorted(math.sumprod(sample, row) for row in rows)
    return (
        math.sumprod(sample, center) >= CENTROID_MIN
        and scores[1] >= SUPPORT_MIN
        and scores[0] >= REFERENCE_FLOOR
    )


def isolated_reference(sample, references):
    """Suggest a repair only when exactly one exclusion restores consistency."""
    if len(references) != 3 or consistent_trio(references):
        return None
    candidates = [
        i
        for i in range(3)
        if consistent_trio([sample, *(row for j, row in enumerate(references) if j != i)])
    ]
    return candidates[0] if len(candidates) == 1 else None


def check_words(result, code):
    expected = words(phrase(code))
    tokens = result.get("result") or []
    if (
        words(result.get("text", "")) != expected
        or len(tokens) != len(expected.split())
        or any(
            words(row["word"]) != word or not 0.75 <= row.get("conf", 0) <= 1
            for row, word in zip(tokens, expected.split(), strict=True)
        )
    ):
        raise Retry("No entendí la frase exacta. Lea también las cuatro palabras finales.")
    if not 4 <= tokens[-1]["end"] - tokens[0]["start"] <= 12:
        raise Retry("Lea la frase más despacio, durante al menos cuatro segundos.")


def check_reply(result, free):
    """Constrained speech recognition can silently drop a condition. Veto it with free STT."""
    answer = words(result.get("text", ""))
    heard = words(free.get("text", ""))
    if answer in SHORT_REFUSALS and heard in SHORT_REFUSALS:
        return False
    tokens = result.get("result") or []
    # Free dictation may elide the wake name or hear "sí, adelante" as "siga adelante".
    # It never grants approval. The constrained decoder must independently hear all words.
    variants = {answer, " ".join(w for w in answer.split() if w != "neo")}
    variants.update(s.replace("si adelante", "siga adelante") for s in tuple(variants))
    if (
        answer not in {words(s) for s in SHORT_CONFIRMATIONS}
        or heard not in variants
        or len(tokens) != len(answer.split())
        or any(
            words(t["word"]) != word or not 0.8 <= t.get("conf", 0) <= 1
            for t, word in zip(tokens, answer.split(), strict=True)
        )
        or not 0.9 <= tokens[-1]["end"] - tokens[0]["start"] <= 6
    ):
        raise Retry("No entendí una confirmación completa.")
    return True


class Verifier:
    def __init__(self, models: str):
        self.root = Path(models) if models else None
        self.language = None
        self.speaker = None

    @property
    def ready(self):
        return bool(
            self.root
            and (self.root / ES / "am" / "final.mdl").is_file()
            and (self.root / "speaker.onnx").is_file()
        )

    def _load(self):
        import sherpa_onnx
        import vosk

        if not self.ready:
            raise RuntimeError("Missing models")
        if self.language is None:
            vosk.SetLogLevel(-1)
            self.language = vosk.Model(str(self.root / ES))
        if self.speaker is None:
            self.speaker = sherpa_onnx.SpeakerEmbeddingExtractor(
                sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                    model=str(self.root / "speaker.onnx"), num_threads=2
                )
            )

    def _recognize(self, pcm, grammar=None):
        import vosk

        args = [json.dumps(grammar, ensure_ascii=False)] if grammar else []
        rec = vosk.KaldiRecognizer(self.language, RATE, *args)
        rec.SetWords(True)
        rec.AcceptWaveform(pcm)
        return json.loads(rec.FinalResult())

    def extract(self, pcm: bytes, code: str):
        self._load()
        grammar = [PREFIX, *LEXICON, "no confirmo", "no autorizo", "cancelar", "rechazo", "[unk]"]
        check_words(self._recognize(pcm, grammar), code)
        return self._embed(pcm)

    def reply(self, pcm: bytes):
        self._load()
        grammar = [
            *SHORT_CONFIRMATIONS,
            *SHORT_REFUSALS,
            "no quiero",
            "no autorizo",
            "rechazo",
            "espera",
            "ahora no",
            "todavía no",
            "mañana",
            "pero",
            "después",
            "mejor no",
            "no adelante",
            "no confirmo",
            "[unk]",
        ]
        result = self._recognize(pcm, grammar)
        if not check_reply(result, self._recognize(pcm)):
            return None
        # Bound pauses before and after the utterance. Do not feed a long room recording
        # to the speaker model just because the user waited to answer.
        tokens = result["result"]
        lo = max(0, int((tokens[0]["start"] - 0.35) * RATE))
        hi = int((tokens[-1]["end"] + 0.85) * RATE)
        return self._embed(pcm[2 * lo : 2 * hi])

    def _embed(self, pcm):
        import numpy as np

        stream = self.speaker.create_stream()
        stream.accept_waveform(RATE, np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0)
        stream.input_finished()
        if not self.speaker.is_ready(stream):
            raise Retry("La muestra es demasiado breve.")
        return unit(self.speaker.compute(stream))
