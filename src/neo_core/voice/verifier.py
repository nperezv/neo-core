"""Local verification shared by the PC HUD and the future trusted Assist audio adapter."""

import json
import math
import secrets
from difflib import SequenceMatcher
from pathlib import Path

from neo_core.core.conversation import words
from neo_core.voice.models import ES, SPEAKER_MODEL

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
TITANET_MATCHER = "titanet-v3"
TITANET_DIM = 192
LEGACY_DIM = 256
MIN_SIMILARITY = 0.75
MEAN_SIMILARITY = 0.85
CENTROID_MIN = 0.80
SUPPORT_MIN = 0.70
REFERENCE_FLOOR = 0.60
# Calibrated across 21 Spanish speakers (SLR61) for TitaNet-Large on 1.8s-6s utterances:
# 100% pass on 2.5s-6s, 98.4% on 1.8s, and 0/600 same-gender impostor false accepts.
TITANET_CENTROID_MIN = 0.64
TITANET_SUPPORT_MIN = 0.56
TITANET_FLOOR = 0.48
SHORT_CONFIRMATIONS = (
    "sí adelante puede continuar con la prueba en el entorno aislado",
    "sí adelante puede continuar con esta operación",
    "sí adelante puede realizar esta operación",
    "sí adelante puede hacer la prueba en el entorno aislado",
    "sí adelante quiero que haga la prueba en el entorno aislado",
    "sí adelante con la prueba cuando quiera",
    "sí adelante puede continuar con la operación",
    "sí puede continuar con la operación",
    "sí adelante puede continuar",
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
    "sí dale caña",
    "sí neo dale caña",
    "dale caña neo",
    "venga dale caña",
    "venga neo dale caña",
    "sí adelante hazlo",
    "sí neo adelante hazlo",
    "adelante neo hazlo",
    "venga adelante hazlo",
    "sí hazlo por favor",
    "sí neo hazlo ahora",
    "hazlo ahora mismo",
    "sí ejecuta la prueba",
    "adelante ejecuta la prueba",
    "sí neo ejecuta la prueba",
    "venga lanza la prueba",
    "sí lanza la prueba",
    "claro adelante hazlo",
    "claro neo adelante",
    "vale adelante hazlo",
    "vale neo adelante",
    "de acuerdo adelante",
    "de acuerdo neo adelante",
    "por supuesto adelante",
    "por supuesto neo adelante",
    "confirmo ejecuta la prueba",
    "autorizo ejecuta la prueba",
    "perfecto adelante hazlo",
    "sí perfecto adelante",
)
SHORT_REFUSALS = ("no", "cancela", "cancelar", "no cancela", "no cancela la prueba", "no lo hagas")
_FUNCTION_WORDS = frozenset({"con", "el", "la", "en", "un", "una", "de", "por"})
_CONDITIONAL_VETO = frozenset(
    {
        "no",
        "nunca",
        "jamas",
        "pero",
        "aunque",
        "espera",
        "espere",
        "despues",
        "todavia",
        "aun",
        "manana",
        "luego",
        "mejor",
        "cancela",
        "cancelar",
        "cancelo",
        "rechazo",
        "quizas",
        "cuando",
    }
)


class Retry(ValueError):
    pass


def challenge():
    return "".join(secrets.SystemRandom().sample("0123456789abcdefghijklmnopqrstuv", 4))


def phrase(code: str) -> str:
    if len(code) != 4 or len(set(code)) != 4:
        raise ValueError("Invalid challenge")
    return PREFIX.capitalize() + " " + " ".join(LEXICON[int(n, 32)] for n in code)


def _thresholds(dim: int) -> tuple[float, float, float]:
    if dim == TITANET_DIM:
        return TITANET_CENTROID_MIN, TITANET_SUPPORT_MIN, TITANET_FLOOR
    return CENTROID_MIN, SUPPORT_MIN, REFERENCE_FLOOR


def unit(vector, *, expected_dim: int | None = None):
    valid_dims = (expected_dim,) if expected_dim else (TITANET_DIM, LEGACY_DIM)
    if len(vector) not in valid_dims or not math.isfinite(norm := math.hypot(*vector)) or norm <= 0:
        raise Retry("No he podido medir la voz. Repita la lectura.")
    return [float(v / norm) for v in vector]


def matches(sample, references):
    """Original rule for unversioned profiles and Assist."""
    if len(references) != 3:
        return False
    dim = len(references[0])
    sample = unit(sample, expected_dim=dim)
    scores = [math.sumprod(sample, unit(row, expected_dim=dim)) for row in references]
    if dim == TITANET_DIM:
        return min(scores) >= TITANET_FLOOR and sum(scores) / len(scores) >= TITANET_CENTROID_MIN
    return min(scores) >= MIN_SIMILARITY and sum(scores) / len(scores) >= MEAN_SIMILARITY


def consistent_trio(vectors):
    """Reject mixed reference sets before computing their center."""
    if len(vectors) != 3:
        return False
    dim = len(vectors[0])
    if dim not in (TITANET_DIM, LEGACY_DIM):
        return False
    vectors = [unit(row, expected_dim=dim) for row in vectors]
    _, support, floor = _thresholds(dim)
    for i, vector in enumerate(vectors):
        scores = [math.sumprod(vector, other) for j, other in enumerate(vectors) if j != i]
        if min(scores) < floor or sum(scores) / len(scores) < support:
            return False
    return True


def matches_centroid(sample, references):
    """Compare a separate reading to the normalized sum and check individual support."""
    if not consistent_trio(references):
        return False
    dim = len(references[0])
    if len(sample) != dim:
        return False
    rows = [unit(row, expected_dim=dim) for row in references]
    center = unit([math.fsum(column) for column in zip(*rows, strict=True)], expected_dim=dim)
    sample = unit(sample, expected_dim=dim)
    scores = sorted(math.sumprod(sample, row) for row in rows)
    centroid_min, support_min, floor = _thresholds(dim)
    return (
        math.sumprod(sample, center) >= centroid_min
        and scores[1] >= support_min
        and scores[0] >= floor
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
    if not 3 <= tokens[-1]["end"] - tokens[0]["start"] <= 12:
        raise Retry("Lea la frase más despacio, durante al menos tres segundos.")


def check_reply(result, free):
    """Constrained speech recognition can silently drop a condition. Veto it with free STT."""
    answer = words(result.get("text", ""))
    heard = words(free.get("text", ""))
    if answer in SHORT_REFUSALS and heard in SHORT_REFUSALS:
        return False
    tokens = result.get("result") or []
    # Free dictation may elide the wake name or hear "sí, adelante" as "siga adelante",
    # or slip an article/inflection on the tiny 39 MB model. It never grants approval alone.
    variants = {answer, " ".join(w for w in answer.split() if w != "neo")}
    variants.update(s.replace("si adelante", "siga adelante") for s in tuple(variants))
    heard_words = heard.split()
    answer_words = answer.split()
    min_ratio = 0.80 if len(answer_words) == 3 else 0.78
    free_ok = (
        bool(heard)
        and not (_CONDITIONAL_VETO & set(heard_words))
        and (
            heard in variants
            or (
                len(answer_words) >= 3
                and len(heard_words) >= 2
                and len(heard_words) <= len(answer_words) + 1
                and SequenceMatcher(None, answer, heard).ratio() >= min_ratio
            )
        )
    )
    if (
        answer not in {words(s) for s in SHORT_CONFIRMATIONS}
        or not free_ok
        or len(tokens) != len(answer_words)
        or any(
            words(t["word"]) != word
            or not (0.55 if word in _FUNCTION_WORDS else 0.72) <= t.get("conf", 0) <= 1
            for t, word in zip(tokens, answer_words, strict=True)
        )
        or not 0.8 <= tokens[-1]["end"] - tokens[0]["start"] <= 6.5
    ):
        raise Retry("No entendí una confirmación completa.")
    return True


def _speech_window(
    pcm: bytes, tokens: list[dict], *, pad_before: float = 0.25, pad_after: float = 0.25
) -> bytes:
    """Keep matching acoustic margins across enrollment and confirmation utterances."""
    if not tokens:
        return pcm
    lo = max(0, int((tokens[0]["start"] - pad_before) * RATE))
    hi = min(len(pcm) // 2, int((tokens[-1]["end"] + pad_after) * RATE))
    if hi - lo < RATE // 2:
        return pcm
    return pcm[2 * lo : 2 * hi]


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
            and (self.root / SPEAKER_MODEL).is_file()
        )

    @property
    def uses_titanet(self) -> bool:
        model = self.root / SPEAKER_MODEL if self.root else None
        return bool(model and model.is_file() and model.stat().st_size > 1000)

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
                    model=str(self.root / SPEAKER_MODEL), num_threads=2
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
        result = self._recognize(pcm, grammar)
        check_words(result, code)
        return self._embed(_speech_window(pcm, result.get("result") or []))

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
        return self._embed(_speech_window(pcm, result.get("result") or []))

    def _embed(self, pcm):
        import numpy as np

        stream = self.speaker.create_stream()
        stream.accept_waveform(RATE, np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0)
        stream.input_finished()
        if not self.speaker.is_ready(stream):
            raise Retry("La muestra es demasiado breve.")
        return unit(self.speaker.compute(stream))
