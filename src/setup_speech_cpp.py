"""Install speech.cpp (speech.dll Vulkan/CPU) and Haas-ja v1.5 GGUF for in-process ASR.

Downloads the pinned Windows x64 Vulkan release of nyosegawa/speech.cpp
(includes speech.dll + ggml-vulkan.dll + ggml-cpu-*.dll) and the official
Haas-ja v1.5 GGUF model from sakasegawa/Haas-ja-v1.5-GGUF, both SHA-256
verified, and installs them atomically under models/speech_cpp/.
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

SPEECH_CPP_VERSION = "v0.20.0"
SPEECH_CPP_ASSET = "speech-0.20.0-windows-x64-vulkan.zip"
SPEECH_CPP_URL = (
    f"https://github.com/nyosegawa/speech.cpp/releases/download/"
    f"{SPEECH_CPP_VERSION}/{SPEECH_CPP_ASSET}"
)
SPEECH_CPP_SHA256 = "cf375bfb105aa46ec982c041cd03826d7ff8aff98e31d2cc5cb103bafa3f30c2"

HAAS_GGUF_REPO = "sakasegawa/Haas-ja-v1.5-GGUF"
HAAS_GGUF_REVISION = "ddee7137f2df76c246607664c136d2a29aba30a2"
HAAS_GGUF_FILES = {
    "q8_0": {
        "file": "Haas-629M-ja-v1.5-Q8_0.gguf",
        "size": 683840800,
        "sha256": "33e969d6609e7f511b2bdadbbe32630ce86ec68f179c9d8ee51639d07aea294b",
    },
    "q6_k": {
        "file": "Haas-629M-ja-v1.5-Q6_K.gguf",
        "size": 536358176,
        "sha256": "46d3563d5903d2fde20454fd3d61c630a9a45c5e682636fd55738da96c2dfca2",
    },
    "q5_k": {
        "file": "Haas-629M-ja-v1.5-Q5_K.gguf",
        "size": 455480608,
        "sha256": "dcf8e22a351ea156bb48109c22c36e8f1b8c35c5669c5a3841679286b47e457d",
    },
    "q4_k": {
        "file": "Haas-629M-ja-v1.5-Q4_K.gguf",
        "size": 379360544,
        "sha256": "7b3070e07c37450d1d66a9bf90d7edb7d753e653aa2f40038f57bb9fed594daf",
    },
    "f16": {
        "file": "Haas-629M-ja-v1.5-F16.gguf",
        "size": 1260588160,
        "sha256": "e3adf01d1a4619926c7c6c05f0dcee2d8eed9019a18b732becb9033784c33661",
    },
}


def _gguf_url(filename: str) -> str:
    return f"https://huggingface.co/{HAAS_GGUF_REPO}/resolve/{HAAS_GGUF_REVISION}/{filename}"


def download_file(url: str, dest: Path, label: str, *, size: int | None = None,
                  sha256: str | None = None) -> None:
    print(f"ダウンロード中: {label}")
    part = Path(str(dest) + ".part")
    digest = hashlib.sha256()
    req = urllib.request.Request(url, headers={"User-Agent": "GijirokuStudio"})
    done = 0
    next_report = 20 << 20
    with urllib.request.urlopen(req, timeout=120) as response, part.open("wb") as out:
        total = size or int(response.headers.get("Content-Length") or 0)
        while chunk := response.read(1 << 20):
            digest.update(chunk)
            out.write(chunk)
            done += len(chunk)
            if total and done >= next_report:
                pct = min(100, int(done * 100 / total))
                print(f"  {label}: {done / (1 << 20):.0f} / {total / (1 << 20):.0f} MB ({pct}%)")
                next_report += 50 << 20
    if size is not None and part.stat().st_size != size:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"{label} のサイズが一致しません ({part.stat().st_size} != {size})")
    if sha256 is not None and digest.hexdigest().lower() != sha256.lower():
        part.unlink(missing_ok=True)
        raise RuntimeError(f"{label} のSHA-256が一致しません")
    part.replace(dest)


def extract_speech_dll_bundle(zip_path: Path, bin_dir: Path) -> None:
    """Extract speech.dll + ggml backend DLLs safely into bin_dir."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = Path(info.filename).name
            if not name:
                continue
            ext = Path(name).suffix.lower()
            keep = (ext in (".dll", ".h", ".exe", ".txt", ".md")
                    or name.upper().startswith(("LICENSE", "NOTICE")))
            if not keep:
                continue
            target = bin_dir / name
            with zf.open(info, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
    if not (bin_dir / "speech.dll").is_file():
        raise RuntimeError("アーカイブ内に speech.dll が見つかりませんでした")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--quant", choices=tuple(HAAS_GGUF_FILES), default="q4_k",
        help="Haas-ja v1.5 GGUF の量子化形式（既定: q4_k / 約379MB）",
    )
    parser.add_argument("--device", default="auto",
                        help="検証に使うデバイス（auto / igpu / cpu / Vulkan0 等）")
    parser.add_argument("--force", action="store_true", help="導入済みでも再導入する")
    parser.add_argument("--_verify", nargs=3, help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args._verify is not None:
        model_path, bin_dir, dev = args._verify
        import numpy as np
        from gijiroku.asr.speech_cpp import SpeechCppHaasASR
        asr = SpeechCppHaasASR(model_path, bin_dir, threads=2, device=dev, mode="intended")
        try:
            out = asr.transcribe(np.zeros(16000, dtype=np.float32))
            if not isinstance(out, str):
                raise RuntimeError("speech.cpp Haas モデルの検証に失敗しました")
            print(f"検証OK: 使用デバイス = {asr.device_name} ({asr.device_description})")
        finally:
            asr.close()
        return

    if sys.platform != "win32":
        raise SystemExit("このセットアップスクリプトは現在 Windows x64 専用です。")

    from gijiroku.asr.speech_cpp import (
        SPEECH_CPP_BIN_SUBDIR, SpeechCppHaasASR, list_speech_cpp_devices,
        speech_cpp_dir,
    )
    from gijiroku.network import apply_saved_network_settings
    from gijiroku.paths import MODELS_DIR

    apply_saved_network_settings()

    spec = HAAS_GGUF_FILES[args.quant]
    destination = Path(speech_cpp_dir(MODELS_DIR))
    manifest = destination / "installation.json"
    if (not args.force and manifest.is_file()
            and (destination / SPEECH_CPP_BIN_SUBDIR / "speech.dll").is_file()
            and (destination / spec["file"]).is_file()):
        info = json.loads(manifest.read_text(encoding="utf-8"))
        if (info.get("speech_cpp_version"), info.get("model_sha256")) == (
                SPEECH_CPP_VERSION, spec["sha256"]):
            print(f"speech.cpp + Haas GGUF 導入済み: {destination}")
            return

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".speech-cpp-staging-") as stg:
        staging = Path(stg)
        staged = staging / "ready"
        staged.mkdir()
        bin_dir = staged / SPEECH_CPP_BIN_SUBDIR

        archive = staging / SPEECH_CPP_ASSET
        download_file(SPEECH_CPP_URL, archive, SPEECH_CPP_ASSET, sha256=SPEECH_CPP_SHA256)
        print("speech.dll / Vulkan バックエンドを展開中...")
        extract_speech_dll_bundle(archive, bin_dir)
        archive.unlink()

        model_dest = staged / spec["file"]
        download_file(
            _gguf_url(spec["file"]), model_dest, spec["file"],
            size=spec["size"], sha256=spec["sha256"],
        )

        (staged / "installation.json").write_text(json.dumps({
            "speech_cpp_version": SPEECH_CPP_VERSION,
            "speech_cpp_asset": SPEECH_CPP_ASSET,
            "speech_cpp_sha256": SPEECH_CPP_SHA256,
            "model_repository": HAAS_GGUF_REPO,
            "model_revision": HAAS_GGUF_REVISION,
            "model_quant": args.quant,
            "model_file": spec["file"],
            "model_sha256": spec["sha256"],
        }, indent=2, ensure_ascii=False), encoding="utf-8")

        print("speech.dll + Haas GGUF の動作を検証中...")
        # Verify in a short-lived child process so Windows releases speech.dll
        # before the staging directory is atomically moved into place.
        env = os.environ.copy()
        src_root = str(Path(__file__).resolve().parent)
        env["PYTHONPATH"] = src_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        subprocess.check_call(
            [sys.executable, str(Path(__file__).resolve()),
             "--_verify", str(model_dest), str(bin_dir), args.device],
            env=env,
        )

        backup = None
        if destination.exists():
            backup = staging / "previous"
            destination.replace(backup)
        try:
            staged.replace(destination)
        except OSError:
            if backup is not None and backup.exists() and not destination.exists():
                backup.replace(destination)
            raise

    devices = list_speech_cpp_devices(MODELS_DIR)
    if devices:
        print("検出デバイス一覧:")
        for d in devices:
            print(f"  - {d['name']} [{d['kind']}]: {d['description']}")
    print(f"完了: {destination}")


if __name__ == "__main__":
    main()
