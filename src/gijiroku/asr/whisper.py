"""Load faster-whisper with optional Windows CUDA runtime wheels."""
import os
from pathlib import Path
import sysconfig


def _cuda_usable():
    """True when a CUDA device is visible and the cuBLAS runtime can be found."""
    try:
        import ctranslate2
        if ctranslate2.get_cuda_device_count() <= 0:
            return False
    except Exception:
        return False
    if os.name != "nt":
        return True
    return any((Path(d) / "cublas64_12.dll").is_file()
               for d in os.environ.get("PATH", "").split(os.pathsep) if d)


def load_whisper_model(model_name, device, compute_type):
    if os.name == "nt" and device in ("cuda", "auto"):
        root = Path(sysconfig.get_path("platlib")) / "nvidia"
        paths = os.environ.get("PATH", "").split(os.pathsep)
        # CTranslate2 loads CUDA DLLs on demand, including during decoding.
        for component in ("cublas", "cudnn", "cuda_nvrtc"):
            directory = root / component / "bin"
            if directory.is_dir() and str(directory) not in paths:
                paths.insert(0, str(directory))
        os.environ["PATH"] = os.pathsep.join(paths)

    if device in ("cuda", "auto") and not _cuda_usable():
        print("CUDA を使えないため CPU で実行します。", flush=True)
        device = "cpu"
        if compute_type in ("float16", "int8_float16"):
            compute_type = "int8"

    from faster_whisper import WhisperModel
    return WhisperModel(model_name, device=device, compute_type=compute_type)
