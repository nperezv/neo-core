"""Assemble the pilot APK with official Android SDK command line tools. No signing secrets here."""

import argparse
import hashlib
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src/main"
CACHE = ROOT / "private"
MAVEN = "https://repo.maven.apache.org/maven2/"
RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
FILES = {
    "sherpa.aar": (
        RELEASES + "v1.12.29/sherpa-onnx-1.12.29.aar",
        "2beeb891a6f07043a7993d9957fdd4d6a67ec9b8ccdb573cb9fe57c4834f3376",
    ),
    "speaker.onnx": (
        RELEASES + "speaker-recongition-models/wespeaker_en_voxceleb_resnet34_LM.onnx",
        "ce2c5db3fb2c438f1d58de35577c951bc27ea0d41ef74968de4a480a1a59e39b",
    ),
    "es.zip": (
        "https://alphacephei.com/vosk/models/vosk-model-small-es-0.42.zip",
        "09b239888f633ef2f0b4e09736e3d9936acfd810bc65d53fad45261762c6511f",
    ),
    "vosk.aar": (
        MAVEN + "com/alphacephei/vosk-android/0.3.75/vosk-android-0.3.75.aar",
        "ab2f8b91ac8051561aa325546b35fed9a68b36b8121bac5c6fb927525c4adfad",
    ),
    "jna.aar": (
        MAVEN + "net/java/dev/jna/jna/5.18.1/jna-5.18.1.aar",
        "7f053e3ec99e14dd71259c82c1c8a02738d64a13c31226b2acc170f3060951e0",
    ),
    "kotlin.jar": (
        MAVEN + "org/jetbrains/kotlin/kotlin-stdlib/2.1.21/kotlin-stdlib-2.1.21.jar",
        "263bdc679e1f62012db7b091796279b6d71cf36f4797a98ff1ace05835f201c8",
    ),
    "apache.txt": (
        "https://www.apache.org/licenses/LICENSE-2.0.txt",
        "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30",
    ),
    "ort.txt": (
        "https://raw.githubusercontent.com/microsoft/onnxruntime/main/LICENSE",
        "2f07c72751aed99790b8a4869cf2311df85a860b22ded05fa22803587a48922c",
    ),
    "ort-third-party.txt": (
        "https://raw.githubusercontent.com/microsoft/onnxruntime/main/ThirdPartyNotices.txt",
        "d8696258afcf9df7827a5e01d6b6d55ee9b461b4e82020f5f48242deb9cc2270",
    ),
}


def get_inputs(cache: Path):
    cache.mkdir(parents=True, exist_ok=True)
    for name, (url, digest) in FILES.items():
        dest = cache / name
        if not dest.is_file():
            with urllib.request.urlopen(url, timeout=120) as response, dest.open("xb") as file:
                shutil.copyfileobj(response, file)
        if hashlib.sha256(dest.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Unexpected checksum for {name}. Verify its origin.")


def assemble(args, build):
    import os

    def run(*cmd):
        subprocess.run([str(s) for s in cmd], check=True, cwd=build)

    get_inputs(args.cache)
    sdk = args.android_jar.resolve()
    jars = [args.cache / "kotlin.jar"]
    for lib in ("jna", "vosk", "sherpa"):
        with ZipFile(args.cache / (lib + ".aar")) as aar:
            jars.append(Path(aar.extract("classes.jar", build / lib)))
    classes = build / "classes"
    dex = build / "dex"
    dex.mkdir()
    run(
        "javac",
        "--release",
        "8",
        "-encoding",
        "UTF-8",
        "-cp",
        os.pathsep.join(map(str, [sdk, *jars])),
        "-d",
        classes,
        *sorted(SRC.glob("java/**/*.java")),
    )
    run("jar", "cf", "neo.jar", "-C", classes, ".")
    d8 = ["java", "-cp", args.r8.resolve(), "com.android.tools.r8.D8"] if args.r8 else ["d8"]
    run(*d8, "--release", "--min-api", "30", "--lib", sdk, "--output", dex, "neo.jar", *jars)
    run("aapt2", "compile", "--dir", SRC / "res", "-o", "res.zip")
    apk = build / "unsigned.apk"
    run(
        "aapt2",
        "link",
        "-I",
        sdk,
        "--manifest",
        SRC / "AndroidManifest.xml",
        "--min-sdk-version",
        "30",
        "--target-sdk-version",
        "35",
        "-o",
        apk,
        "res.zip",
    )
    with ZipFile(apk, "a", compression=ZIP_DEFLATED, compresslevel=5) as out:
        for path in dex.glob("*.dex"):
            out.write(path, path.name)
        for lib in ("jna", "vosk", "sherpa"):
            with ZipFile(args.cache / (lib + ".aar")) as aar:
                for name in aar.namelist():
                    if name.endswith(".so") and name.startswith(
                        ("jni/arm64-v8a/", "jni/armeabi-v7a/", "jni/x86_64/")
                    ):
                        out.writestr("lib/" + name[4:], aar.read(name))
        for name in ("speaker.onnx", "es.zip", "apache.txt", "ort.txt", "ort-third-party.txt"):
            out.write(args.cache / name, "assets/" + name)
        out.write(ROOT / "NOTICE", "assets/NOTICE")
        if args.server:
            out.writestr("assets/server.txt", args.server)
    (ROOT / "build").mkdir(exist_ok=True)
    shutil.copyfile(apk, ROOT / "build/unsigned.apk")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--android-jar", type=Path, required=True)
    parser.add_argument("--r8", type=Path, help="Use a standalone R8 jar instead of d8 on PATH")
    parser.add_argument("--cache", type=Path, default=CACHE)
    parser.add_argument("--server", help="Optional default LAN address, never include credentials")
    opts = parser.parse_args()
    opts.cache = opts.cache.resolve()
    with tempfile.TemporaryDirectory() as tmp:
        assemble(opts, Path(tmp))
