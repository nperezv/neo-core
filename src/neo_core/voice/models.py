"""Download pinned public models during the optional owner audio build."""

import hashlib
import sys
import urllib.request
from pathlib import Path
from zipfile import ZipFile

ES = "vosk-model-small-es-0.42"
FILES = {
    "es.zip": (
        f"https://alphacephei.com/vosk/models/{ES}.zip",
        "09b239888f633ef2f0b4e09736e3d9936acfd810bc65d53fad45261762c6511f",
    ),
    "speaker.onnx": (
        "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
        "speaker-recongition-models/wespeaker_en_voxceleb_resnet34_LM.onnx",
        "ce2c5db3fb2c438f1d58de35577c951bc27ea0d41ef74968de4a480a1a59e39b",
    ),
}


def install(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    for name, (url, digest) in FILES.items():
        path = root / name
        if not path.exists():
            with urllib.request.urlopen(url, timeout=180) as src:
                path.write_bytes(src.read(60_000_000))
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Unexpected digest for {name}")
    with ZipFile(root / "es.zip") as model:
        model.extractall(root)
    (root / "es.zip").unlink()
    import sherpa_onnx
    import vosk

    assert (
        (root / ES / "am" / "final.mdl").is_file()
        and vosk.Model
        and sherpa_onnx.SpeakerEmbeddingExtractor
    )


if __name__ == "__main__":
    install(Path(sys.argv[1]))
