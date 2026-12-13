"""Offline, voluntary enrolment from existing WAVs. This module never opens a microphone."""

import argparse
import json
import os
import wave
from pathlib import Path

from neo_core.config import Settings
from neo_core.voice.family import MIN_FRAMES, RATE, FamilyVoice, Household, Member, unit


def sample(engine: FamilyVoice, path: Path) -> list[float]:
    with wave.open(str(path), "rb") as wav:
        if (wav.getframerate(), wav.getsampwidth(), wav.getnchannels()) != (RATE, 2, 1):
            raise ValueError("Se necesita un WAV PCM mono de 16 bits a 16 kHz.")
        if not RATE * 4 <= wav.getnframes() <= RATE * 12:
            raise ValueError("Cada muestra debe durar entre 4 y 12 segundos.")
        pcm = wav.readframes(wav.getnframes())
    rec = engine._recognizer(enrollment=True)
    rec.AcceptWaveform(pcm)
    result = json.loads(rec.FinalResult())
    if not result.get("spk") or result.get("spk_frames", 0) < MIN_FRAMES:
        raise ValueError("Falta voz clara. Use una frase más larga.")
    return unit(result["spk"])


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Perfiles locales de adultos que participan voluntariamente"
    )
    parser.add_argument("--stt", required=True)
    parser.add_argument("--speaker", required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    cfg = Settings(
        _env_file=None,
        family_stt_model=args.stt,
        family_speaker_model=args.speaker,
        family_profiles=str(args.output),
    )
    engine = FamilyVoice(cfg)
    spec = json.loads(args.manifest.read_text(encoding="utf-8"))
    profiles = []
    for person in spec["members"]:
        clips = person["clips"]
        paths = [(args.manifest.parent / wav).resolve() for wav in clips]
        if (
            person.get("adult_opt_in") is not True
            or not 3 <= len(paths) <= 10
            or len(paths) != len(set(paths))
        ):
            parser.error("Se necesitan consentimiento y al menos tres grabaciones distintas.")
        profiles.append(
            Member(
                greeting=person["greeting"],
                lights=person.get("lights", []),
                samples=[sample(engine, path) for path in paths],
            )
        )
    home = Household(
        members=profiles, min_similarity=spec["min_similarity"], min_margin=spec["min_margin"]
    )
    args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = args.output / "household.json"
    with os.fdopen(
        os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8"
    ) as file:
        file.write(home.model_dump_json())
    print(f"Se han generado {len(profiles)} perfiles. Proteja el directorio de salida.")


if __name__ == "__main__":
    main()
