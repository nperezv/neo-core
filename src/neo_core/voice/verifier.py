"""Local verification shared by the PC HUD and the future trusted Assist audio adapter."""

import array
import json
import logging
import math
import re
import secrets
from difflib import SequenceMatcher
from pathlib import Path

from neo_core.core.conversation import words
from neo_core.voice.models import ES, SPEAKER_MODEL

logger = logging.getLogger(__name__)

PREFIX = "confirmo esta operación con el código"
LEXICON = (
    "montaña ventana moneda planeta madera paloma molino naranja guitarra camino "
    "tormenta camisa semilla castillo ballena pirata bandera domingo caballo manzana "
    "palacio corona verano invierno mariposa tomate pelota chocolate escuela diamante "
    "amigo elefante"
).split()
RATE = 16_000
MAX_BYTES = 12 * RATE * 2
MAX_COMMAND_BYTES = 18 * RATE * 2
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
# Calibrated across 21 Spanish speakers (SLR61) for TitaNet-Large on 1.2s-6s utterances:
# 100% pass on 2.5s-6s, 98.4% on 1.5s-1.8s, 95.2% on 1.2s (0/600 same-gender false accepts).
TITANET_CENTROID_MIN = 0.60
TITANET_SUPPORT_MIN = 0.52
TITANET_FLOOR = 0.44
SHORT_CONFIRMATIONS = (
    "sí adelante puede continuar con la prueba en el entorno aislado",
    "sí adelante puedes continuar con la prueba en el entorno aislado",
    "sí adelante puede continuar con esta operación",
    "sí adelante puedes continuar con esta operación",
    "sí adelante puede realizar esta operación",
    "sí adelante puede hacer la prueba en el entorno aislado",
    "sí adelante quiero que haga la prueba en el entorno aislado",
    "sí adelante con la prueba cuando quiera",
    "sí adelante puede continuar con la operación",
    "sí adelante puedes continuar con la operación",
    "sí puede continuar con la operación",
    "sí puedes continuar con la operación",
    "sí adelante puede continuar con la prueba",
    "sí adelante puedes continuar con la prueba",
    "sí adelante puede continuar con esta prueba",
    "sí adelante puede continuar",
    "sí adelante puedes continuar",
    "sí adelante puede hacerlo",
    "sí adelante puedes hacerlo",
    "sí confirmo esta operación adelante con la prueba",
    "sí confirmo esta operación en el entorno aislado",
    "sí adelante puede ejecutar la prueba en el entorno aislado",
    "sí adelante",
    "sí adelante neo",
    "sí neo adelante",
    "adelante neo",
    "adelante señor",
    "sí adelante señor",
    "sí adelante por favor",
    "sí neo adelante por favor",
    "sí adelante con la prueba",
    "sí neo adelante con la prueba",
    "sí adelante con la prueba en el entorno aislado",
    "sí neo adelante con la prueba en el entorno aislado",
    "sí adelante con el cálculo",
    "sí neo adelante con el cálculo",
    "sí dale caña",
    "sí neo dale caña",
    "dale caña",
    "dale caña neo",
    "venga dale caña",
    "venga neo dale caña",
    "dale adelante",
    "venga adelante",
    "venga adelante neo",
    "venga hazlo",
    "sí adelante hazlo",
    "sí neo adelante hazlo",
    "adelante neo hazlo",
    "venga adelante hazlo",
    "sí hazlo",
    "sí hazlo neo",
    "sí hazlo ya",
    "sí hazlo por favor",
    "sí neo hazlo ahora",
    "hazlo por favor",
    "hazlo ahora mismo",
    "sí ejecuta la prueba",
    "adelante ejecuta la prueba",
    "sí neo ejecuta la prueba",
    "ejecuta la prueba",
    "venga lanza la prueba",
    "sí lanza la prueba",
    "sí haz la prueba",
    "adelante haz la prueba",
    "sí neo haz la prueba",
    "haz la prueba",
    "sí ejecuta el cálculo",
    "adelante ejecuta el cálculo",
    "sí haz el cálculo",
    "adelante haz el cálculo",
    "claro adelante",
    "claro adelante hazlo",
    "claro neo adelante",
    "claro que sí",
    "claro que sí adelante",
    "claro que sí hazlo",
    "vale adelante",
    "vale adelante hazlo",
    "vale neo adelante",
    "vale hazlo",
    "de acuerdo adelante",
    "de acuerdo neo adelante",
    "de acuerdo hazlo",
    "por supuesto adelante",
    "por supuesto neo adelante",
    "por supuesto hazlo",
    "por supuesto adelante hazlo",
    "confirmo ejecuta la prueba",
    "confirmo la operación",
    "confirmo la prueba",
    "sí confirmo",
    "sí confirmo la operación",
    "autorizo ejecuta la prueba",
    "autorizo la operación",
    "autorizo la prueba",
    "sí autorizo",
    "sí autorizo la operación",
    "sí adelante procede",
    "procede adelante",
    "procede neo",
    "perfecto adelante",
    "perfecto hazlo",
    "perfecto adelante hazlo",
    "perfecto ejecuta la prueba",
    "sí perfecto adelante",
)
SHORT_REFUSALS = ("no", "cancela", "cancelar", "no cancela", "no cancela la prueba", "no lo hagas")
_FUNCTION_WORDS = frozenset(
    {
        "con",
        "el",
        "la",
        "en",
        "un",
        "una",
        "de",
        "por",
        "si",
        "a",
        "lo",
        "los",
        "las",
        "se",
        "que",
        "ya",
        "neo",
    }
)
_CONFIRMATION_WORDS = frozenset(words(s) for s in SHORT_CONFIRMATIONS)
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


def _normalize_free_variants(text: str) -> set[str]:
    """Build safe phonetic equivalents for tiny-model open Spanish ASR without muting vetoes."""
    base = words(text)
    if not base:
        return set()
    candidates = {
        base,
        re.sub(r"\bsiga adelante\b", "si adelante", base),
        re.sub(r"\b(?:has|haz|as) lo\b", "hazlo", base),
        re.sub(r"\bda le\b", "dale", base),
        re.sub(r"\bpueda\b", "puede", base),
    }
    expanded: set[str] = set()
    for item in candidates:
        expanded.add(item)
        without_filler = " ".join(w for w in item.split() if w not in {"neo", "senor"})
        if without_filler and len(without_filler.split()) >= 2:
            expanded.add(without_filler)
    return expanded


def check_reply(result, free):
    """Constrained speech recognition can silently drop a condition. Veto it with free STT."""
    raw_answer = words(result.get("text", ""))
    heard = words(free.get("text", ""))
    if raw_answer in SHORT_REFUSALS and heard in SHORT_REFUSALS:
        return False
    tokens = list(result.get("result") or [])
    while tokens and tokens[0].get("word") == "[unk]":
        tokens.pop(0)
    while tokens and tokens[-1].get("word") == "[unk]":
        tokens.pop()
    answer = (
        " ".join(words(t.get("word", "")) for t in tokens).strip()
        if tokens and "[unk]" in str(result.get("text", ""))
        else raw_answer
    )
    answer_words = answer.split()
    heard_words = heard.split()
    # Free dictation may elide the wake name or split/inflect a short word on the 39 MB model.
    # It never grants approval alone, and vetoes always run on the raw unconstrained words.
    variants = {answer, " ".join(w for w in answer_words if w not in {"neo", "senor"})}
    variants.update(s.replace("si adelante", "siga adelante") for s in tuple(variants))
    variants = {v for v in variants if v}
    free_variants = _normalize_free_variants(heard)
    min_ratio = 0.85 if len(answer_words) <= 2 else 0.78
    min_free_words = 2 if len(answer_words) <= 3 else min(len(answer_words), 3)
    free_ok = (
        bool(heard)
        and not (_CONDITIONAL_VETO & set(heard_words))
        and (
            bool(variants & free_variants)
            or (
                len(answer_words) >= 2
                and len(heard_words) >= min_free_words
                and len(heard_words) <= len(answer_words) + 2
                and any(
                    SequenceMatcher(None, ref, fv).ratio() >= min_ratio
                    for ref in variants
                    for fv in free_variants
                )
            )
        )
    )
    token_ok = (
        len(tokens) == len(answer_words)
        and len(tokens) >= 2
        and all(
            words(t["word"]) == word
            and (0.38 if word in _FUNCTION_WORDS else 0.50) <= t.get("conf", 0) <= 1
            for t, word in zip(tokens, answer_words, strict=True)
        )
        and (sum(t.get("conf", 0) for t in tokens) / len(tokens)) >= 0.58
    )
    span = (tokens[-1]["end"] - tokens[0]["start"]) if tokens else 0.0
    span_ok = 0.65 <= span <= 7.8
    if answer not in _CONFIRMATION_WORDS or not free_ok or not token_ok or not span_ok:
        confs = [round(float(t.get("conf", 0)), 2) for t in tokens]
        logger.warning(
            "Brief reply rejected: answer=%r heard=%r in_grammar=%s free_ok=%s token_ok=%s "
            "span=%.2fs confs=%s",
            answer,
            heard,
            answer in _CONFIRMATION_WORDS,
            free_ok,
            token_ok,
            span,
            confs,
        )
        raise Retry("No entendí una confirmación completa.")
    return True


_FILLER_WORDS = frozenset(
    {
        "el",
        "la",
        "los",
        "las",
        "un",
        "una",
        "unos",
        "unas",
        "de",
        "del",
        "al",
        "en",
        "con",
        "por",
        "para",
        "que",
        "me",
        "mi",
        "mis",
        "tu",
        "su",
        "te",
        "se",
        "es",
        "y",
        "o",
        "a",
    }
)
_DESTRUCTIVE_VERBS = frozenset(
    {
        "elimina",
        "eliminar",
        "elimines",
        "borra",
        "borrar",
        "borres",
        "destruye",
        "destruir",
        "destruyas",
        "quita",
        "quitar",
        "limpia",
        "limpiar",
        "apaga",
        "apagar",
        "deten",
        "detener",
        "para",
        "parar",
        "deshaz",
        "deshacer",
        "reset",
        "restablece",
        "clean",
        "reinicia",
        "reiniciar",
        "reinicies",
        "revierte",
        "revertir",
        "reviertas",
        "rollback",
        "restaura",
        "restaurar",
        "cancela",
        "cancelar",
        "vacia",
        "vaciar",
    }
)
_COMMAND_VETO_WORDS = frozenset({"cancela", "cancelar", "cancelo", "rechazo", "espera", "espere"})
_COMMAND_VETO_PHRASES = ("no lo hagas", "mejor no", "ahora no", "todavia no", "deja eso")


def _token_matches(a: str, b: str) -> bool:
    if a == b:
        return True
    if min(len(a), len(b)) >= 4 and a[:4] == b[:4]:
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.78


def command_matches_prompt(heard: str, prompt: str, *, min_words: int = 3) -> bool:
    """Verify unconstrained command ASR aligns with the submitted turn without hesitations."""
    heard_norm = words(heard)
    prompt_norm = words(prompt)
    heard_words = heard_norm.split()
    prompt_words = prompt_norm.split()
    if len(heard_words) < min_words or not prompt_words:
        return False
    for phrase_veto in _COMMAND_VETO_PHRASES:
        if phrase_veto in heard_norm and phrase_veto not in prompt_norm:
            return False
    prompt_set = set(prompt_words)
    if any(w in heard_words and w not in prompt_set for w in _COMMAND_VETO_WORDS):
        return False
    content = [
        w for w in prompt_words if not w.isdigit() and len(w) >= 3 and w not in _FILLER_WORDS
    ]
    if not content:
        return SequenceMatcher(None, prompt_norm, heard_norm).ratio() >= 0.55
    hits = sum(1 for target in content if any(_token_matches(target, hw) for hw in heard_words))
    needed = 1 if len(content) == 1 else max(2, math.ceil(len(content) * 0.40))
    return hits >= needed


def is_destructive_tool(name: str, args: dict) -> bool:
    """Return True when executing a tool destroys state or triggers irreversible side effects."""
    action = str(args.get("action") or "")
    if name in {"workspace_delete", "delete_project", "delete_memory"}:
        return True
    if name == "set_protocol" and args.get("name") == "clean_slate":
        return True
    if name == "pve_lab_lifecycle" and action in {
        "destroy",
        "destroy_pool",
        "stop",
        "shutdown",
        "reboot",
        "rollback",
        "delete_snapshot",
    }:
        return True
    if name == "pve_lab_provision" and action in {"delete_inventory"}:
        return True
    if name == "lab_docker_mission" and action == "close_mission" and args.get("shutdown_worker"):
        return True
    if name == "awx_manage" and action in {
        "delete_inventory",
        "delete_host",
        "delete_template",
        "delete_project",
        "cancel_job",
    }:
        return True
    if name == "workspace_git" and action == "push":
        return True
    return False


def has_destructive_intent(heard: str, prompt: str) -> bool:
    """Require matching non-negated destructive wording in both transcript and spoken audio."""
    heard_words = words(heard).split()
    prompt_words = words(prompt).split()
    prompt_verbs = [w for w in prompt_words if w in _DESTRUCTIVE_VERBS]
    if not prompt_verbs:
        return False
    for idx, hw in enumerate(heard_words):
        if any(_token_matches(pv, hw) for pv in prompt_verbs):
            prev = heard_words[max(0, idx - 2) : idx]
            if not ({"no", "tampoco", "nunca", "jamas"} & set(prev)):
                return True
    return False


def _active_speech_pcm(pcm: bytes) -> tuple[bytes, float]:
    """Keep active speech bursts in 20 ms frames while stripping pre/post room noise."""
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    step = 320  # 20 ms at 16 kHz
    n = len(samples) // step
    if n < 5:
        return pcm, len(samples) / RATE
    rms = [
        math.sqrt(sum(x * x for x in samples[i * step : (i + 1) * step]) / step) / 32768.0
        for i in range(n)
    ]
    sorted_rms = sorted(rms)
    bg = sorted_rms[int(len(sorted_rms) * 0.20)]
    pk = sorted_rms[-1]
    if pk < 0.005:
        return pcm, len(samples) / RATE
    thr = max(bg * 1.6, pk * 0.07, 0.005)
    keep = [False] * n
    for i, val in enumerate(rms):
        if val >= thr:
            for j in range(max(0, i - 6), min(n, i + 12)):
                keep[j] = True
    out = bytearray()
    for i, flag in enumerate(keep):
        if flag:
            out.extend(pcm[2 * i * step : 2 * (i + 1) * step])
    if len(out) < RATE:  # < 0.5 s active speech: fall back conservatively
        return pcm, len(samples) / RATE
    return bytes(out), (len(out) // 2) / RATE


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

    def command(self, pcm: bytes, prompt_text: str) -> tuple[list[float], str]:
        """Verify unconstrained spoken command coherence and return its TitaNet embedding."""
        self._load()
        free = self._recognize(pcm)
        heard = words(free.get("text", ""))
        tokens = free.get("result") or []
        token_span = (tokens[-1]["end"] - tokens[0]["start"]) if tokens else 0.0
        active_pcm, active_span = _active_speech_pcm(pcm)
        effective_span = max(token_span, active_span)
        if effective_span < 1.1 or (len(tokens) < 3 and (len(tokens) < 2 or active_span < 1.1)):
            logger.warning(
                "Command voice too short for pre-auth: tokens=%d token_span=%.2fs active=%.2fs",
                len(tokens),
                token_span,
                active_span,
            )
            raise Retry("Muestra de voz insuficiente en la orden.")
        min_words = 2 if active_span >= 1.25 and len(tokens) >= 2 else 3
        if not command_matches_prompt(heard, prompt_text, min_words=min_words):
            logger.warning("Command audio mismatch: heard=%r prompt=%r", heard, words(prompt_text))
            raise Retry("La grabación no coincide con la orden recibida.")
        return self._embed(active_pcm), heard

    def _embed(self, pcm):
        import numpy as np

        stream = self.speaker.create_stream()
        stream.accept_waveform(RATE, np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0)
        stream.input_finished()
        if not self.speaker.is_ready(stream):
            raise Retry("La muestra es demasiado breve.")
        return unit(self.speaker.compute(stream))
