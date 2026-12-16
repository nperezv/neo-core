"""Download pinned public models during the optional owner audio build."""

import hashlib
import sys
import urllib.request
from pathlib import Path
from zipfile import ZipFile

ES = "vosk-model-small-es-0.42"
SPEAKER_MODEL = "titanet.onnx"
MAX_DOWNLOAD_BYTES = 150_000_000
FILES = {
    "es.zip": (
        f"https://alphacephei.com/vosk/models/{ES}.zip",
        "09b239888f633ef2f0b4e09736e3d9936acfd810bc65d53fad45261762c6511f",
    ),
    SPEAKER_MODEL: (
        "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
        "speaker-recongition-models/nemo_en_titanet_large.onnx",
        "d51abcf31717ef28162f26acb9d44dd4127c3d44c9b8624f699f3425daca8e77",
    ),
}


def _download_checked(url: str, max_bytes: int = MAX_DOWNLOAD_BYTES) -> bytes:
    chunks: list[bytes] = []
    total = 0
    with urllib.request.urlopen(url, timeout=180) as src:
        while chunk := src.read(1_048_576):
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"Download exceeded {max_bytes} bytes")
            chunks.append(chunk)
    return b"".join(chunks)


def install(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    for name, (url, digest) in FILES.items():
        path = root / name
        if not path.exists():
            path.write_bytes(_download_checked(url))
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Unexpected digest for {name}")
    with ZipFile(root / "es.zip") as model:
        model.extractall(root)
    (root / "es.zip").unlink()
    import sherpa_onnx
    import vosk

    extractor = sherpa_onnx.SpeakerEmbeddingExtractor(
        sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(root / SPEAKER_MODEL), num_threads=1)
    )
    assert (root / ES / "am" / "final.mdl").is_file() and vosk.Model and extractor.dim == 192


if __name__ == "__main__":
    install(Path(sys.argv[1]))
