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
MIN_SIMILARITY = 0.75
MEAN_SIMILARITY = 0.85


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
    if len(references) != 3:
        return False
    sample = unit(sample)
    scores = [math.sumprod(sample, unit(row)) for row in references]
    return min(scores) >= MIN_SIMILARITY and sum(scores) / len(scores) >= MEAN_SIMILARITY


def consistent_trio(vectors):
    """Every reference must agree with the other two before a repair can advance."""
    if len(vectors) != 3:
        return False
    vectors = [unit(row) for row in vectors]
    for i, vector in enumerate(vectors):
        scores = [math.sumprod(vector, other) for j, other in enumerate(vectors) if j != i]
        if min(scores) < MIN_SIMILARITY or sum(scores) / len(scores) < MEAN_SIMILARITY:
            return False
    return True


def isolated_reference(sample, references):
    """Only during enrollment, locate a single clearly inconsistent reference."""
    if len(references) != 3:
        return None
    rows = [unit(row) for row in references] + [unit(sample)]
    isolation_limit = (MIN_SIMILARITY + MEAN_SIMILARITY) / 2
    for i, row in enumerate(rows[:3]):
        others = rows[:i] + rows[i + 1 :]
        scores = [math.sumprod(row, x) for x in others]
        if (
            sum(scores) / len(scores) < isolation_limit
            and max(scores) < MEAN_SIMILARITY
            and consistent_trio(others)
        ):
            return i
    return None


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

    def extract(self, pcm: bytes, code: str):
        import numpy as np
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
        grammar = [PREFIX, *LEXICON, "no confirmo", "no autorizo", "cancelar", "rechazo", "[unk]"]
        rec = vosk.KaldiRecognizer(self.language, RATE, json.dumps(grammar, ensure_ascii=False))
        rec.SetWords(True)
        rec.AcceptWaveform(pcm)
        check_words(json.loads(rec.FinalResult()), code)
        stream = self.speaker.create_stream()
        stream.accept_waveform(RATE, np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0)
        stream.input_finished()
        if not self.speaker.is_ready(stream):
            raise Retry("La muestra es demasiado breve.")
        return unit(self.speaker.compute(stream))
