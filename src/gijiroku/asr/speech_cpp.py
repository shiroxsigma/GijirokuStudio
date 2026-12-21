"""In-process Japanese ASR using speech.cpp's shared library (speech.dll) via ctypes.

Loads `speech.dll` (libspeech C API v4.8+) directly into the GijirokuStudio
process with Vulkan (GPU / iGPU) or CPU acceleration via ggml, without running
an external HTTP server or subprocess.
"""
from __future__ import annotations

import ctypes
import glob
import os
import sys
import threading

import numpy as np

from .haas import SAMPLE_RATE, split_long

SPEECH_CPP_DIR = "speech_cpp"
SPEECH_CPP_BIN_SUBDIR = "bin"
SPEECH_CPP_LIB_NAME = "speech.dll" if sys.platform == "win32" else (
    "libspeech.dylib" if sys.platform == "darwin" else "libspeech.so"
)
SPEECH_CPP_DEFAULT_MODEL = "Haas-629M-ja-v1.5-Q8_0.gguf"

SPEECH_OK = 0
SPEECH_DEVICE_CPU = 0
SPEECH_DEVICE_GPU = 1
SPEECH_DEVICE_IGPU = 2

_DEVICE_KIND_NAMES = {
    SPEECH_DEVICE_CPU: "cpu",
    SPEECH_DEVICE_GPU: "gpu",
    SPEECH_DEVICE_IGPU: "igpu",
}

HAAS_DEVICES = (
    ("自動（Vulkan GPU優先）", "auto"),
    ("内蔵GPU優先（Vulkan iGPU）", "igpu"),
    ("CPUのみ", "cpu"),
)


def speech_cpp_dir(models_dir: str) -> str:
    return os.path.join(models_dir, SPEECH_CPP_DIR)


def speech_cpp_bin_dir(models_dir: str) -> str:
    return os.path.join(speech_cpp_dir(models_dir), SPEECH_CPP_BIN_SUBDIR)


def speech_cpp_lib_path(models_dir: str) -> str:
    return os.path.join(speech_cpp_bin_dir(models_dir), SPEECH_CPP_LIB_NAME)


def speech_cpp_model_path(models_dir: str) -> str:
    folder = speech_cpp_dir(models_dir)
    default_path = os.path.join(folder, SPEECH_CPP_DEFAULT_MODEL)
    if os.path.isfile(default_path):
        return default_path
    matches = sorted(glob.glob(os.path.join(folder, "Haas-*.gguf")))
    return matches[0] if matches else default_path


def speech_cpp_installed(models_dir: str) -> bool:
    return (os.path.isfile(speech_cpp_lib_path(models_dir))
            and os.path.isfile(speech_cpp_model_path(models_dir)))


def format_haas_keywords(terms) -> str:
    """Convert GijirokuStudio glossary rows to speech.cpp Haas `keywords` text.

    Each line is `form=reading,alias1,alias2` when readings/aliases are present,
    or just `form` otherwise.
    """
    lines = []
    seen = set()
    for term in terms or ():
        form = str(term.get("form", "")).strip()
        if not form or form in seen:
            continue
        seen.add(form)
        readings = []
        reading = str(term.get("reading", "")).strip()
        if reading and reading != form:
            readings.append(reading)
        for alias in term.get("aliases", ()) or ():
            a = str(alias).strip()
            if a and a != form and a not in readings:
                readings.append(a)
        # speech.cpp uses newline as entry delimiter and '=' / ',' inside an entry.
        safe_form = form.replace("\n", " ").replace("=", " ")
        safe_readings = [r.replace("\n", " ").replace("=", " ").replace(",", " ")
                         for r in readings]
        if safe_readings:
            lines.append(f"{safe_form}={','.join(safe_readings)}")
        else:
            lines.append(safe_form)
    return "\n".join(lines)


class _LibSpeech:
    """Thin ctypes binding over libspeech (speech.dll) v4.x C API."""

    _cache: dict[str, "_LibSpeech"] = {}
    _cache_lock = threading.Lock()
    _dll_dir_handles: list = []

    @classmethod
    def open(cls, bin_dir: str) -> "_LibSpeech":
        key = os.path.abspath(bin_dir)
        with cls._cache_lock:
            inst = cls._cache.get(key)
            if inst is None:
                inst = cls(key)
                cls._cache[key] = inst
            return inst

    def __init__(self, bin_dir: str):
        lib_path = os.path.join(bin_dir, SPEECH_CPP_LIB_NAME)
        if not os.path.isfile(lib_path):
            raise RuntimeError(
                f"speech.cpp ライブラリが見つかりません: {lib_path}\n"
                "python src/setup_speech_cpp.py を実行してください"
            )
        if sys.platform == "win32" and hasattr(os, "add_dll_directory"):
            self._dll_dir_handles.append(os.add_dll_directory(bin_dir))
        self.lib = ctypes.CDLL(lib_path)
        self._bind()
        major = self.lib.speech_api_version_major()
        if major != 4:
            raise RuntimeError(
                f"未対応の libspeech API バージョンです: v{major} (v4系が必要)"
            )
        self.version = (self.lib.speech_version() or b"").decode("utf-8", errors="replace")

    def _bind(self):
        lib = self.lib
        c_vp = ctypes.c_void_p
        c_vpp = ctypes.POINTER(ctypes.c_void_p)
        c_cp = ctypes.c_char_p
        c_int = ctypes.c_int
        c_sz = ctypes.c_size_t
        c_fp = ctypes.POINTER(ctypes.c_float)

        lib.speech_api_version_major.argtypes = []
        lib.speech_api_version_major.restype = c_int
        lib.speech_api_version_minor.argtypes = []
        lib.speech_api_version_minor.restype = c_int
        lib.speech_version.argtypes = []
        lib.speech_version.restype = c_cp
        lib.speech_last_error.argtypes = []
        lib.speech_last_error.restype = c_cp

        lib.speech_device_count.argtypes = []
        lib.speech_device_count.restype = c_sz
        lib.speech_device_name.argtypes = [c_sz]
        lib.speech_device_name.restype = c_cp
        lib.speech_device_description.argtypes = [c_sz]
        lib.speech_device_description.restype = c_cp
        lib.speech_device_get_kind.argtypes = [c_sz, ctypes.POINTER(c_int)]
        lib.speech_device_get_kind.restype = c_int

        lib.speech_option_from_name.argtypes = [c_cp, ctypes.POINTER(c_int)]
        lib.speech_option_from_name.restype = c_int

        lib.speech_load_params_new.argtypes = [c_vpp]
        lib.speech_load_params_new.restype = c_int
        lib.speech_load_params_free.argtypes = [c_vp]
        lib.speech_load_params_free.restype = None
        lib.speech_load_params_set_device.argtypes = [c_vp, c_cp]
        lib.speech_load_params_set_device.restype = c_int
        lib.speech_load_params_set_threads.argtypes = [c_vp, c_int]
        lib.speech_load_params_set_threads.restype = c_int
        lib.speech_load_params_set_warmup.argtypes = [c_vp, c_int]
        lib.speech_load_params_set_warmup.restype = c_int

        lib.speech_model_load.argtypes = [c_cp, c_vp, c_vpp]
        lib.speech_model_load.restype = c_int
        lib.speech_model_free.argtypes = [c_vp]
        lib.speech_model_free.restype = None
        lib.speech_model_get_info.argtypes = [c_vp, c_vpp]
        lib.speech_model_get_info.restype = c_int
        lib.speech_model_info_free.argtypes = [c_vp]
        lib.speech_model_info_free.restype = None
        lib.speech_model_info_device.argtypes = [c_vp]
        lib.speech_model_info_device.restype = c_cp
        lib.speech_model_info_takes.argtypes = [c_vp, c_int]
        lib.speech_model_info_takes.restype = c_int

        lib.speech_request_new.argtypes = [c_vp, c_vpp]
        lib.speech_request_new.restype = c_int
        lib.speech_request_free.argtypes = [c_vp]
        lib.speech_request_free.restype = None
        lib.speech_request_set_audio.argtypes = [c_vp, c_fp, c_sz, c_int]
        lib.speech_request_set_audio.restype = c_int
        lib.speech_request_set_string.argtypes = [c_vp, c_int, c_cp]
        lib.speech_request_set_string.restype = c_int
        lib.speech_request_set_bool.argtypes = [c_vp, c_int, c_int]
        lib.speech_request_set_bool.restype = c_int
        lib.speech_transcribe.argtypes = [c_vp]
        lib.speech_transcribe.restype = c_int
        lib.speech_request_result.argtypes = [c_vp]
        lib.speech_request_result.restype = c_vp
        lib.speech_result_text.argtypes = [c_vp]
        lib.speech_result_text.restype = c_cp

    def last_error(self) -> str:
        raw = self.lib.speech_last_error()
        return raw.decode("utf-8", errors="replace") if raw else ""

    def check(self, status: int, action: str) -> None:
        if status != SPEECH_OK:
            detail = self.last_error()
            raise RuntimeError(f"speech.cpp {action} 失敗 (status={status}): {detail}")

    def option_id(self, name: str) -> int | None:
        opt = ctypes.c_int()
        status = self.lib.speech_option_from_name(name.encode("utf-8"), ctypes.byref(opt))
        return opt.value if status == SPEECH_OK else None

    def list_devices(self) -> list[dict]:
        devices = []
        count = self.lib.speech_device_count()
        for idx in range(count):
            name_raw = self.lib.speech_device_name(idx)
            desc_raw = self.lib.speech_device_description(idx)
            kind_val = ctypes.c_int(SPEECH_DEVICE_CPU)
            self.lib.speech_device_get_kind(idx, ctypes.byref(kind_val))
            devices.append({
                "index": idx,
                "name": name_raw.decode("utf-8", errors="replace") if name_raw else "",
                "description": desc_raw.decode("utf-8", errors="replace") if desc_raw else "",
                "kind": _DEVICE_KIND_NAMES.get(kind_val.value, "cpu"),
            })
        return devices


def list_speech_cpp_devices(models_dir: str) -> list[dict]:
    """Return available ggml devices exposed by the installed speech.dll."""
    if not os.path.isfile(speech_cpp_lib_path(models_dir)):
        return []
    return _LibSpeech.open(speech_cpp_bin_dir(models_dir)).list_devices()


def select_speech_cpp_device(devices: list[dict], preference: str = "auto") -> str:
    """Choose a ggml device name (e.g. 'Vulkan0' or 'CPU') for the preference."""
    pref = (preference or "auto").strip()
    low = pref.lower()
    if low == "cpu":
        cpu = next((d["name"] for d in devices if d["kind"] == "cpu"), None)
        return cpu or "CPU"
    if low == "igpu":
        for kind in ("igpu", "gpu", "cpu"):
            hit = next((d["name"] for d in devices if d["kind"] == kind), None)
            if hit:
                return hit
        return "CPU"
    if low == "auto":
        for kind in ("gpu", "igpu", "cpu"):
            hit = next((d["name"] for d in devices if d["kind"] == kind), None)
            if hit:
                return hit
        return "CPU"
    # Explicit device name such as "Vulkan0" / "Vulkan1"
    for d in devices:
        if d["name"].lower() == low:
            return d["name"]
    return pref


class SpeechCppHaasASR:
    """In-process Haas-ja v1.5 recognizer backed by speech.dll (Vulkan / CPU)."""

    def __init__(self, model_path: str, bin_dir: str, *, threads: int = 4,
                 device: str = "auto", mode: str = "intended",
                 keywords: str = "", decode_on_cpu: bool = False):
        if mode not in ("verbatim", "intended"):
            raise ValueError(f"Haasの認識モードが不正です: {mode}")
        if not os.path.isfile(model_path):
            raise RuntimeError(
                f"Haas GGUFモデルが見つかりません: {model_path}\n"
                "python src/setup_speech_cpp.py を実行してください"
            )
        self._api = _LibSpeech.open(bin_dir)
        self._model = ctypes.c_void_p()
        self._lock = threading.Lock()
        self.mode = mode
        self.keywords = (keywords or "").strip()
        self.decode_on_cpu = bool(decode_on_cpu)
        self.threads = max(1, int(threads))

        devices = self._api.list_devices()
        chosen = select_speech_cpp_device(devices, device)
        candidates = [chosen]
        if chosen.upper() != "CPU" and (device or "auto").lower() in ("auto", "igpu"):
            # Fall back cleanly to CPU if Vulkan initialization fails on this host.
            cpu_name = select_speech_cpp_device(devices, "cpu")
            if cpu_name not in candidates:
                candidates.append(cpu_name)

        last_err = None
        for dev_name in candidates:
            try:
                self._model = self._load_model(model_path, dev_name, self.threads)
                break
            except RuntimeError as exc:
                last_err = exc
                if dev_name == candidates[-1]:
                    raise
                print(f"[speech.cpp] デバイス {dev_name} の初期化に失敗したため CPU へ切替えます: {exc}")

        info = ctypes.c_void_p()
        self._api.check(self._api.lib.speech_model_get_info(self._model, ctypes.byref(info)),
                        "model_get_info")
        try:
            dev_raw = self._api.lib.speech_model_info_device(info)
            self.device_name = dev_raw.decode("utf-8", errors="replace") if dev_raw else chosen
            self._opt_language = self._resolve_supported_option(info, "language")
            self._opt_transcript_mode = self._resolve_supported_option(info, "transcript_mode")
            self._opt_keywords = self._resolve_supported_option(info, "keywords")
            self._opt_decode_on_cpu = self._resolve_supported_option(info, "decode_on_cpu")
        finally:
            self._api.lib.speech_model_info_free(info)

        self.device_description = next(
            (d["description"] for d in devices if d["name"] == self.device_name),
            self.device_name,
        )
        self.backend_label = f"speech.cpp ({self.device_name})"

    def _resolve_supported_option(self, info, name: str) -> int | None:
        opt = self._api.option_id(name)
        if opt is None:
            return None
        if self._api.lib.speech_model_info_takes(info, opt):
            return opt
        return None

    def _load_model(self, model_path: str, device_name: str, threads: int) -> ctypes.c_void_p:
        params = ctypes.c_void_p()
        self._api.check(self._api.lib.speech_load_params_new(ctypes.byref(params)),
                        "load_params_new")
        try:
            if device_name:
                self._api.check(
                    self._api.lib.speech_load_params_set_device(
                        params, device_name.encode("utf-8")),
                    "set_device",
                )
            self._api.check(
                self._api.lib.speech_load_params_set_threads(params, threads),
                "set_threads",
            )
            self._api.check(
                self._api.lib.speech_load_params_set_warmup(params, 1),
                "set_warmup",
            )
            model = ctypes.c_void_p()
            self._api.check(
                self._api.lib.speech_model_load(
                    model_path.encode("utf-8"), params, ctypes.byref(model)),
                f"model_load({device_name})",
            )
            return model
        finally:
            self._api.lib.speech_load_params_free(params)

    def _transcribe_segment(self, segment: np.ndarray) -> str:
        wav = np.ascontiguousarray(segment, dtype=np.float32).reshape(-1)
        if not len(wav):
            return ""
        req = ctypes.c_void_p()
        self._api.check(
            self._api.lib.speech_request_new(self._model, ctypes.byref(req)),
            "request_new",
        )
        try:
            ptr = wav.ctypes.data_as(ctypes.POINTER(ctypes.c_float))
            self._api.check(
                self._api.lib.speech_request_set_audio(req, ptr, len(wav), SAMPLE_RATE),
                "set_audio",
            )
            if self._opt_language is not None:
                self._api.check(
                    self._api.lib.speech_request_set_string(
                        req, self._opt_language, b"ja"),
                    "set_language",
                )
            if self._opt_transcript_mode is not None:
                self._api.check(
                    self._api.lib.speech_request_set_string(
                        req, self._opt_transcript_mode, self.mode.encode("utf-8")),
                    "set_transcript_mode",
                )
            if self._opt_keywords is not None and self.keywords:
                self._api.check(
                    self._api.lib.speech_request_set_string(
                        req, self._opt_keywords, self.keywords.encode("utf-8")),
                    "set_keywords",
                )
            if self._opt_decode_on_cpu is not None and self.decode_on_cpu:
                self._api.check(
                    self._api.lib.speech_request_set_bool(req, self._opt_decode_on_cpu, 1),
                    "set_decode_on_cpu",
                )
            self._api.check(self._api.lib.speech_transcribe(req), "transcribe")
            res = self._api.lib.speech_request_result(req)
            if not res:
                return ""
            raw = self._api.lib.speech_result_text(res)
            return raw.decode("utf-8", errors="replace").strip() if raw else ""
        finally:
            self._api.lib.speech_request_free(req)

    def transcribe(self, samples) -> str:
        """Transcribe 16 kHz mono audio of any length (split at 30 s)."""
        wave = np.asarray(samples, dtype=np.float32).reshape(-1)
        if not len(wave) or not np.isfinite(wave).all():
            return ""
        with self._lock:
            if not self._model:
                return ""
            parts = [self._transcribe_segment(seg) for seg in split_long(wave)]
        return "".join(parts).strip()

    def close(self) -> None:
        with self._lock:
            if self._model:
                self._api.lib.speech_model_free(self._model)
                self._model = ctypes.c_void_p()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
