"""Desktop recording interface."""
import os
import sys
import base64
import pickle
import wave
import re
import json
import time
import queue
import datetime
import threading
import traceback
import subprocess
import html
import webbrowser
import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext, filedialog

import numpy as np
import mss
from PIL import Image, ImageTk
import imagehash
import sounddevice as sd
import pyaudiowpatch as pyaudio

from .paths import (BASE_DIR, SRC_DIR, FFMPEG_PATH, SETTINGS_PATH, GLOSSARY_PATH,
                    MODELS_DIR, ROLE_SELF, ROLE_OTHER, ROLE_TRACK_SELF, ROLE_TRACK_OTHER,
                    sanitize_name, clean_window_meeting_name, find_report_file,
                    check_output_dir, recording_dir_name)
from .audio.clock import CaptureClock, CapturePacket
from .audio.microphone import MicrophoneGate
from .audio.pipeline import (TimelineSource, RecordingProcessor,
                        RATE as AUDIO_RATE, FRAMES as AUDIO_FRAMES)
from .asr.backlog import AudioBacklogQueue
from .asr.haas import describe_haas_runtime
from .asr.realtime import PartialLeakageGuard, remove_cross_role_duplicates
from .asr.speech_cpp import HAAS_DEVICES, format_haas_keywords
from .asr.whisper import load_whisper_model
from .settings import load_glossary, override_app_settings, save_glossary
from .network import (
    NETWORK_AUTH_MODES, NETWORK_MODES, NetworkConfigError, apply_network_settings,
    default_network_settings, normalize_network_settings,
    serialize_network_settings, test_network_connectivity,
    validate_network_settings,
)
from .server_client import (ServerClientError, get_status, normalize_server_url,
                            submit_recording, validate_upload_token)
from .share_follow import active_foreground_target, detect_share_source
from .ui_theme import UI_THEMES, apply_ttk_theme, get_palette, style_flat_button
from .window_preview import WindowPreview, pick_window
from .translation import (TRANSLATION_MODELS, DEFAULT_TRANSLATION_MODEL,
                          create_translation_model, EnglishTranslationWorker, TranslationRequest)
from .postprocess.data import _read_jsonl, _read_metadata, collect_meeting_data
from .postprocess.transcribe import detect_ja_en
from .postprocess.render import fmt_timestamp
from .postprocess.video import import_video_file
from .postprocess.pipeline import post_process_folder, export_meeting_reports
from .postprocess.common import PostProcessCancelled
from .postprocess.batch import (STATE_REALTIME, process_batch, scan_recordings,
                                select_unprocessed)

# Extra entry in the display picker: capture a dragged rectangle instead of a
# whole monitor.
REGION_CHOICE = "範囲を指定（ドラッグ）"
MIN_REGION = 40          # physical px; smaller selections are almost certainly slips

SUMMARY_PROVIDERS = [
    ("なし（要約しない）", "none"),
    ("Ollama（ローカル完結）", "ollama"),
    ("Claude API（外部送信）", "claude"),
]

REALTIME_BACKENDS = [
    ("高速 日本語/英語（ReazonSpeech）", "fast_ja_en"),
    ("従来（faster-whisper）", "whisper"),
    ("高精度 日本語（Haas・確定のみ）/英語（Parakeet）", "haas_ja"),
]

FAST_REALTIME_BACKENDS = ("fast_ja_en", "haas_ja")
POSTPROCESS_BACKENDS = [
    ("高速 日本語/英語（ReazonSpeech）", "fast_ja_en"),
    ("従来（faster-whisper）", "whisper"),
    ("高精度 日本語（Haas）/英語（Parakeet）", "haas_ja"),
    ("既存の文字起こしを再利用（OCR・要約のみ）", "reuse_transcript"),
]

HAAS_MODES = (
    ("整文（フィラー除去・読みやすい）", "intended"),
    ("逐語（話した通り）", "verbatim"),
)

CAPTION_MODES = (
    ("途中＋確定", "both"),
    ("確定のみ", "final_only"),
    ("途中のみ（確定は非表示）", "partial_only"),
)

LANG_OPTIONS = [
    ("自動（日本語/英語）", "auto"),
    ("日本語", "ja"), ("English", "en"), ("中文", "zh"), ("한국어", "ko"),
]

# Sentinel placed on a capture queue to signal end-of-stream to the mixer.
_EOF = object()

class _GlobalHotkey:
    """A system-wide hotkey, registered with Win32 on its own thread.

    tkinter's `bind` only fires while the app has focus, but during a meeting
    the foreground window is Teams or Zoom — so marking an important moment
    needs a hotkey the OS delivers no matter what is on top. RegisterHotKey
    binds to the calling thread's message queue, so registration and the
    message pump have to live on the same thread.
    """

    MODIFIERS = {"alt": 0x0001, "ctrl": 0x0002, "control": 0x0002,
                 "shift": 0x0004, "win": 0x0008}
    MOD_NOREPEAT = 0x4000
    WM_HOTKEY = 0x0312
    WM_QUIT = 0x0012

    def __init__(self, spec, callback, log=print):
        self.spec = spec
        self.callback = callback
        self.log = log
        self.mods, self.vk = self._parse(spec)
        self._thread = None
        self._thread_id = None
        self._ready = threading.Event()
        self.registered = False

    @classmethod
    def _parse(cls, spec):
        """'ctrl+shift+m' -> (modifier mask, virtual key code)."""
        mods = cls.MOD_NOREPEAT
        vk = None
        for part in str(spec).lower().split("+"):
            part = part.strip()
            if not part:
                continue
            if part in cls.MODIFIERS:
                mods |= cls.MODIFIERS[part]
            elif len(part) == 1:
                vk = ord(part.upper())
            elif part.startswith("f") and part[1:].isdigit():
                vk = 0x70 + int(part[1:]) - 1      # VK_F1 == 0x70
        return mods, vk

    def start(self):
        if os.name != "nt" or self.vk is None:
            self.log(f"[ホットキー] 使用できません: {self.spec}")
            return False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2)
        return self.registered

    def _run(self):
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        self._thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
        hotkey_id = 1
        try:
            ok = user32.RegisterHotKey(None, hotkey_id, self.mods, self.vk)
        except Exception as e:
            self.log(f"[ホットキー] 登録失敗: {e}")
            self._ready.set()
            return
        if not ok:
            # Almost always means another application already owns the combo.
            self.log(f"[ホットキー] {self.spec} は他のアプリが使用中のため登録できません")
            self._ready.set()
            return
        self.registered = True
        self._ready.set()
        try:
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == self.WM_HOTKEY and msg.wParam == hotkey_id:
                    try:
                        self.callback()
                    except Exception as e:
                        print(f"[ホットキー処理警告] {e}")
        finally:
            user32.UnregisterHotKey(None, hotkey_id)
            self.registered = False

    def stop(self):
        if self._thread is None or self._thread_id is None:
            return
        try:
            import ctypes
            ctypes.windll.user32.PostThreadMessageW(
                self._thread_id, self.WM_QUIT, 0, 0)
        except Exception as e:
            print(f"[ホットキー終了警告] {e}")
        self._thread = None


class _PcmWriter:
    """An ffmpeg encoder fed stereo s16le PCM on stdin (the Captura pattern).

    Role tracks are 48 kHz mono at 128 kbps for both listening and ASR. Use an
    explicit average when downmixing: ffmpeg's default stereo-to-mono matrix
    raises identical channels by 3 dB and can clip a loud voice. All tracks
    receive the same timeline of PCM blocks.
    """

    def __init__(self, path, rate, transcription_only=False):
        self.path = path
        self.written = 0
        args = [FFMPEG_PATH, "-f", "s16le", "-acodec", "pcm_s16le",
                "-ar", str(rate), "-ac", "2", "-i", "-", "-c:a", "libmp3lame"]
        if transcription_only:
            args += ["-af", "pan=mono|c0=0.5*c0+0.5*c1",
                     "-ar", str(rate), "-ac", "1", "-b:a", "128k"]
        else:
            args += ["-b:a", "192k"]
        args += ["-y", path]
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self.proc = subprocess.Popen(
            args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=flags)

    def write(self, pcm_bytes):
        if self.proc is None or self.proc.poll() is not None:
            return
        try:
            self.proc.stdin.write(pcm_bytes)
            self.written += len(pcm_bytes)
        except (BrokenPipeError, OSError, ValueError):
            pass   # one dead encoder must not stop the others

    def close(self):
        if self.proc is None:
            return
        try:
            self.proc.stdin.close()
        except Exception as e:
            print(f"[ffmpeg終了警告] stdin ({os.path.basename(self.path)}): {e}")
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            try:
                self.proc.wait(timeout=5)
            except Exception as e:
                print(f"[ffmpeg終了警告] kill: {e}")
        except Exception as e:
            print(f"[ffmpeg終了警告] wait: {e}")
        self.proc = None


def _com_initialize():
    """Initialise COM on the calling thread; True if we own the initialisation.

    WASAPI is COM based and COM apartments are per thread. PortAudio only sets
    COM up on the thread that first calls Pa_Initialize — later calls are
    reference-counted no-ops — so a second capture thread inherits no apartment
    and Pa_StartStream fails there with "Unanticipated host error" (-9999) even
    though the device opened fine. Every capture thread initialises COM itself.
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        hr = ctypes.windll.ole32.CoInitializeEx(None, 0x2)  # APARTMENTTHREADED
    except Exception as e:
        print(f"[COM初期化警告] {e}")
        return False
    # S_OK / S_FALSE: this thread owns an initialisation and must balance it.
    # RPC_E_CHANGED_MODE and other failures: leave the existing apartment alone.
    return hr in (0, 1)


def _com_uninitialize():
    try:
        import ctypes
        ctypes.windll.ole32.CoUninitialize()
    except Exception as e:
        print(f"[COM終了警告] {e}")


class MeetingRecorderGUI:
    REALTIME_CAPTION_MODE = "both"

    def __init__(self, root):
        self.root = root
        self.root.title("GijirokuStudio v2 - リモート会議記録システム")
        width = min(1600, max(1100, self.root.winfo_screenwidth() - 60))
        height = min(900, max(650, self.root.winfo_screenheight() - 100))
        self.root.geometry(f"{width}x{height}")
        self.root.minsize(1100, 650)
        self.root.resizable(True, True)

        self.is_recording = False
        self._close_after_save = False
        self.stop_event = threading.Event()
        self.ffmpeg_proc = None       # _PcmWriter for the mixed audio
        self._role_writers = {}       # role -> _PcmWriter (speaker separation)
        self.transcriber = None
        self.transcription_file = None
        self.refined_transcription_file = None
        self._transcribe_start = 0
        self._record_start = 0
        self._audio_level = 0.0
        self._preloaded_transcriber = None
        self._transcribe_thread = None
        self._rt_detected_lang = None
        self._fast_final_segments = []
        self._fast_refined_segments = []
        self._translation_worker = None
        self._translation_model = None
        self._translation_model_key = None
        self._transcript_row_counter = 0
        self._recording_dir = None
        self._recording_mon_idx = 0
        self._recording_window = None
        self._recording_rect = None   # frozen at record start, like the dHash threshold
        self._pipeline_ctx = None
        self._pipeline_thread = None
        self._last_record_dir = None
        self._last_report_html = None
        self._queue_overflow_count = 0
        self._meeting_name = ""
        self._rt_lang = None  # None = auto (ja/en detect), else fixed lang code
        self._post_cancel = threading.Event()
        self._post_running = False
        self._marker_lock = threading.Lock()
        self._marker_count = 0
        self._hotkey = None
        self._browser_win = None

        self._audio_devices = []        # list of enumerated device dicts
        self._audio_queues = []         # per-device capture queues (during recording)
        self._recording_selected_audio = None
        self.transcribe_queue = None
        self.transcribe_role_queues = {}
        self._transcribe_stop_event = threading.Event()
        self._transcribe_lock = threading.Lock()
        self._transcribe_offset_samples = 0
        self._recording_used_realtime = False
        self._recording_separate = False
        self._whisper_realtime_segments = []
        self._audio_reconfig_queue = None
        self._audio_finished = threading.Event()
        self._leakage_guard = PartialLeakageGuard()
        self._asr_backlog_check = None
        self._asr_load_level = 0
        # PortAudio init/open/terminate are not thread-safe: with several devices
        # starting at once, unrelated opens fail with bogus "invalid sample rate".
        self._open_lock = threading.Lock()
        self._pcm_written = 0           # bytes handed to ffmpeg this recording

        self.INTERVAL = 5.0
        self.DHASH_THRESHOLD = 10
        self.JPEG_QUALITY = 85
        self.AUDIO_GAIN = 1.0
        self.AUDIO_DIAGNOSTIC_SECONDS = 0
        self.TARGET_RATE = AUDIO_RATE
        self.TRANSCRIBE_RATE = 16000
        self.TRANSCRIBE_CHUNK_SECONDS = 5.0   # real-time chunk length fed to faster-whisper
        self.TRANSCRIBE_OVERLAP_SECONDS = 1.0  # trailing overlap kept across chunks

        # faster-whisper (post-processing) settings — editable via settings.json
        self.WHISPER_MODEL = "large-v3-turbo"
        self.WHISPER_DEVICE = "cpu"
        self.WHISPER_COMPUTE = "int8"

        # faster-whisper (real-time) settings — smaller model for low latency
        self.REALTIME_WHISPER_MODEL = "base"
        self.REALTIME_BACKEND = "fast_ja_en"
        self.POSTPROCESS_BACKEND = "whisper"
        self.FAST_ASR_THREADS = 4
        self.HAAS_REFINE = False
        self.HAAS_MODE = "intended"
        self.HAAS_DEVICE = "auto"
        self.RECORD_MICROPHONE = True
        self.TRANSLATION_ENABLED = False
        self.TRANSLATION_MODEL = DEFAULT_TRANSLATION_MODEL
        self.TRANSLATION_THREADS = 1
        self.ECHO_DELAY_MS = 0

        # System-wide keys for marking moments and toggling capture target mid-meeting
        self.MARKER_HOTKEY = "ctrl+shift+m"
        self.SHARE_SWITCH_HOTKEY = "ctrl+shift+s"
        self.SHARE_FOLLOW_ENABLED = True
        self.UI_THEME = "light"
        self.TRANSCRIPT_FONT_SIZE = 10
        self.DEFAULT_MODE = "light"
        self.DEFAULT_LANGUAGE = "auto"
        self._palette = get_palette(self.UI_THEME)
        self._transcript_active = False
        self._log_count = 0
        self._log_expanded = False
        self._last_nonzero_audio_ts = 0.0
        self._silence_warned = False
        self._share_hotkey = None
        self._share_follow_timer = None
        self._capture_base_source = None
        self._capture_active_source = None
        self._share_manual_override = False
        self._server_poll_stop = threading.Event()
        self._server_poll_timer = None

        # Screen capture area: None = whole display, else an mss rect
        self.CAPTURE_REGION = None
        self.CAPTURE_MAX_EDGE = 1600   # 0 disables the downscale

        # Where new recordings go. "" = the project folder. OUTPUT_DIR applies to
        # this session; DEFAULT_OUTPUT_DIR is what settings.json remembers.
        self.OUTPUT_DIR = ""
        self.DEFAULT_OUTPUT_DIR = ""
        self._batch_parent = None

        # Slide OCR during post-processing. Off by default: it needs the
        # Windows Japanese OCR language pack and adds time to every run.
        self.OCR_ENABLED = False

        # AI summary of the transcript, generated during post-processing
        self.SUMMARY_PROVIDER = "none"   # none | ollama | claude
        self.SUMMARY_MODEL = ""          # empty = provider default
        self.SERVER_LINK_ENABLED = False
        self.SERVER_URL = "http://127.0.0.1:8443"
        self.SERVER_UPLOAD_TOKEN = ""
        self.NETWORK_SETTINGS = default_network_settings()

        self._enumerate_audio_devices()
        self._load_settings()
        self._microphone_gate = MicrophoneGate(self.RECORD_MICROPHONE)
        self.create_widgets()
        self._populate_audio_listbox()
        self._update_region_label()
        self._load_latest_recording_shortcut()
        if self.DEFAULT_MODE == "full":
            self.root.after(250, self._maybe_preload_startup)
        self._tick_level_meter()

    # --------------------------------------------------------- Settings persistence

    def _load_settings(self):
        try:
            if os.path.exists(SETTINGS_PATH):
                with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
                    s = json.load(f)
                self.DHASH_THRESHOLD = int(s.get("dhash_threshold", self.DHASH_THRESHOLD))
                self.AUDIO_GAIN = float(s.get("audio_gain", self.AUDIO_GAIN))
                self.RECORD_MICROPHONE = bool(s.get("record_microphone", self.RECORD_MICROPHONE))
                self.AUDIO_DIAGNOSTIC_SECONDS = max(0, int(s.get(
                    "audio_diagnostic_seconds", self.AUDIO_DIAGNOSTIC_SECONDS)))
                self.JPEG_QUALITY = int(s.get("jpeg_quality", self.JPEG_QUALITY))
                self.WHISPER_MODEL = str(s.get("whisper_model", self.WHISPER_MODEL))
                self.WHISPER_DEVICE = str(s.get("whisper_device", self.WHISPER_DEVICE))
                self.WHISPER_COMPUTE = str(s.get("whisper_compute", self.WHISPER_COMPUTE))
                self.REALTIME_WHISPER_MODEL = str(s.get(
                    "realtime_whisper_model", self.REALTIME_WHISPER_MODEL))
                self.REALTIME_BACKEND = str(s.get(
                    "realtime_backend", self.REALTIME_BACKEND))
                caption_mode = s.get("realtime_caption_mode")
                if any(caption_mode == value for _, value in CAPTION_MODES):
                    self.REALTIME_CAPTION_MODE = caption_mode
                self.POSTPROCESS_BACKEND = str(s.get(
                    "postprocess_backend", self.POSTPROCESS_BACKEND))
                self.FAST_ASR_THREADS = int(s.get(
                    "fast_asr_threads", self.FAST_ASR_THREADS))
                self.HAAS_REFINE = bool(s.get("haas_refine", self.HAAS_REFINE))
                haas_mode = str(s.get("haas_mode", self.HAAS_MODE))
                if haas_mode in ("intended", "verbatim"):
                    self.HAAS_MODE = haas_mode
                haas_device = str(s.get("haas_device", self.HAAS_DEVICE)).strip()
                if haas_device:
                    self.HAAS_DEVICE = haas_device
                self.TRANSLATION_MODEL = str(s.get(
                    "translation_model", self.TRANSLATION_MODEL))
                self.TRANSLATION_THREADS = max(1, int(s.get(
                    "translation_threads", self.TRANSLATION_THREADS)))
                self.ECHO_DELAY_MS = int(s.get(
                    "echo_delay_ms", self.ECHO_DELAY_MS))
                self.MARKER_HOTKEY = str(s.get("marker_hotkey", self.MARKER_HOTKEY))
                self.SHARE_SWITCH_HOTKEY = str(s.get("share_switch_hotkey", self.SHARE_SWITCH_HOTKEY))
                self.SHARE_FOLLOW_ENABLED = bool(s.get("share_follow_enabled", self.SHARE_FOLLOW_ENABLED))
                theme = str(s.get("ui_theme", self.UI_THEME)).lower()
                if theme in UI_THEMES:
                    self.UI_THEME = theme
                default_mode = str(s.get("default_mode", self.DEFAULT_MODE)).lower()
                if default_mode in ("light", "full"):
                    self.DEFAULT_MODE = default_mode
                default_lang = str(s.get("default_language", self.DEFAULT_LANGUAGE))
                if any(default_lang == code for _, code in LANG_OPTIONS):
                    self.DEFAULT_LANGUAGE = default_lang
                try:
                    self.TRANSCRIPT_FONT_SIZE = max(8, min(18, int(s.get(
                        "transcript_font_size", self.TRANSCRIPT_FONT_SIZE))))
                except (TypeError, ValueError):
                    pass
                self.CAPTURE_MAX_EDGE = int(s.get("capture_max_edge", self.CAPTURE_MAX_EDGE))
                region = s.get("capture_region")
                if isinstance(region, dict) and all(
                        k in region for k in ("left", "top", "width", "height")):
                    self.CAPTURE_REGION = {k: int(region[k])
                                           for k in ("left", "top", "width", "height")}
                self.DEFAULT_OUTPUT_DIR = str(s.get("output_dir") or "").strip()
                self.OUTPUT_DIR = self.DEFAULT_OUTPUT_DIR
                self.OCR_ENABLED = bool(s.get("ocr_enabled", self.OCR_ENABLED))
                self.SUMMARY_PROVIDER = str(s.get("summary_provider", self.SUMMARY_PROVIDER))
                self.SUMMARY_MODEL = str(s.get("summary_model", self.SUMMARY_MODEL))
                self.SERVER_LINK_ENABLED = bool(s.get("server_link_enabled", self.SERVER_LINK_ENABLED))
                self.SERVER_URL = str(s.get("server_url", self.SERVER_URL))
                if isinstance(s.get("network"), dict):
                    self.NETWORK_SETTINGS = normalize_network_settings(s.get("network"))
        except Exception as e:
            print(f"[設定読み込み警告] {e}")
        try:
            self.NETWORK_SETTINGS = apply_network_settings(self.NETWORK_SETTINGS)
        except NetworkConfigError as e:
            print(f"[通信設定読み込み警告] {e}")
            self.NETWORK_SETTINGS = apply_network_settings(default_network_settings())

    def _save_settings(self):
        try:
            # read-modify-write so manually-added keys (incl. whisper_*) are preserved
            existing = {}
            if os.path.exists(SETTINGS_PATH):
                try:
                    with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
                        existing = json.load(f)
                except Exception:
                    existing = {}
            existing.update({
                "dhash_threshold": self.DHASH_THRESHOLD,
                "audio_gain": self.AUDIO_GAIN,
                "record_microphone": self.RECORD_MICROPHONE,
                "jpeg_quality": self.JPEG_QUALITY,
                "whisper_model": self.WHISPER_MODEL,
                "whisper_device": self.WHISPER_DEVICE,
                "whisper_compute": self.WHISPER_COMPUTE,
                "realtime_whisper_model": self.REALTIME_WHISPER_MODEL,
                "realtime_backend": self.REALTIME_BACKEND,
                "realtime_caption_mode": self.REALTIME_CAPTION_MODE,
                "postprocess_backend": self.POSTPROCESS_BACKEND,
                "fast_asr_threads": self.FAST_ASR_THREADS,
                "haas_refine": self.HAAS_REFINE,
                "haas_mode": self.HAAS_MODE,
                "haas_device": self.HAAS_DEVICE,
                "translation_model": self.TRANSLATION_MODEL,
                "translation_threads": self.TRANSLATION_THREADS,
                "echo_delay_ms": self.ECHO_DELAY_MS,
                "marker_hotkey": self.MARKER_HOTKEY,
                "share_switch_hotkey": self.SHARE_SWITCH_HOTKEY,
                "share_follow_enabled": self.SHARE_FOLLOW_ENABLED,
                "ui_theme": self.UI_THEME,
                "transcript_font_size": self.TRANSCRIPT_FONT_SIZE,
                "default_mode": self.DEFAULT_MODE,
                "default_language": self.DEFAULT_LANGUAGE,
                "capture_region": self.CAPTURE_REGION,
                "capture_max_edge": self.CAPTURE_MAX_EDGE,
                "output_dir": self.DEFAULT_OUTPUT_DIR,
                "ocr_enabled": self.OCR_ENABLED,
                "summary_provider": self.SUMMARY_PROVIDER,
                "summary_model": self.SUMMARY_MODEL,
                "server_link_enabled": self.SERVER_LINK_ENABLED,
                "server_url": self.SERVER_URL,
            })
            if getattr(self, "NETWORK_SETTINGS", None) is not None:
                existing["network"] = serialize_network_settings(self.NETWORK_SETTINGS)
            with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
                json.dump(existing, f, indent=2, ensure_ascii=False)
            return True
        except Exception as e:
            print(f"[設定保存警告] {e}")
            return False

    # ------------------------------------------------------------------ UI

    def create_widgets(self):
        self._palette = apply_ttk_theme(self.root, self.UI_THEME)

        # ---- Menu bar ----
        menubar = tk.Menu(self.root)
        menu_settings = tk.Menu(menubar, tearoff=0)
        menu_settings.add_command(label="設定を開く...", command=self._open_settings_dialog)
        menu_settings.add_command(label="用語辞書（固有名詞・読み）を編集...",
                                  command=self._open_glossary_dialog)
        menu_settings.add_command(label="動作モード・サーバー接続...", command=self._open_server_settings)
        menu_settings.add_command(label="通信・プロキシ設定...", command=self._open_network_settings)
        menu_settings.add_command(label="テーマ切替（ライト / ダーク）", command=self._toggle_ui_theme)
        menu_settings.add_separator()
        menu_settings.add_command(label="設定をリセット", command=self._reset_settings)
        menubar.add_cascade(label="設定", menu=menu_settings)
        menu_rec = tk.Menu(menubar, tearoff=0)
        menu_rec.add_command(label="記録一覧を開く...",
                             command=self._open_recordings_browser)
        menu_rec.add_command(label="未処理の記録を一括処理...", command=self._run_batch)
        menubar.add_cascade(label="記録", menu=menu_rec)
        self.root.config(menu=menubar)

        # ---- Modern Top Header Bar ----
        self._header_bar = ttk.Frame(self.root, style="Header.TFrame", padding=(14, 8))
        self._header_bar.pack(fill="x")
        ttk.Label(self._header_bar, text="🎙 GijirokuStudio", style="Header.TLabel").pack(side="left")
        self.label_status = tk.Label(
            self._header_bar, text="● 待機中", font=("BIZ UDゴシック", 9, "bold"),
            padx=10, pady=3, relief="flat", bd=0,
        )
        self.label_status.pack(side="left", padx=(12, 0))
        self.label_silence_warn = tk.Label(
            self._header_bar, text="", font=("BIZ UDゴシック", 8, "bold"),
            padx=8, pady=3, relief="flat", bd=0,
        )

        header_actions = ttk.Frame(self._header_bar, style="Header.TFrame")
        header_actions.pack(side="right")
        self.btn_theme = ttk.Button(
            header_actions, text="🌙 ダーク" if self.UI_THEME == "light" else "☀ ライト",
            style="Header.TButton", command=self._toggle_ui_theme,
        )
        self.btn_theme.pack(side="left", padx=(0, 6))
        ttk.Button(
            header_actions, text="📖 用語辞書", style="Header.TButton",
            command=self._open_glossary_dialog,
        ).pack(side="left", padx=(0, 6))
        ttk.Button(
            header_actions, text="📁 記録一覧", style="Header.TButton",
            command=self._open_recordings_browser,
        ).pack(side="left", padx=(0, 6))
        ttk.Button(
            header_actions, text="⚙ 設定", style="Header.TButton",
            command=self._open_settings_dialog,
        ).pack(side="left")

        self._header_sep = tk.Frame(self.root, height=1, bd=0, highlightthickness=0)
        self._header_sep.pack(fill="x")

        body = ttk.Frame(self.root)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=3)
        body.columnconfigure(1, weight=2)
        body.rowconfigure(0, weight=1)
        sidebar = ttk.Frame(body)
        sidebar.grid(row=0, column=0, sticky="nsew")
        transcripts = ttk.Panedwindow(body, orient="horizontal")
        transcripts.grid(row=0, column=1, sticky="nsew", padx=(4, 12), pady=10)
        self._transcript_panes = transcripts
        self._translation_layout_pending = False
        transcripts.bind("<Map>", self._on_transcript_layout, add="+")
        transcripts.bind("<Configure>", self._on_transcript_layout, add="+")

        tabs = ttk.Notebook(sidebar)
        self.preview = WindowPreview(tabs, self._pick_record_window)
        tabs.add(self.preview, text=" 会議プレビュー ")
        settings_tab = ttk.Frame(tabs)
        tabs.add(settings_tab, text=" 録画設定・ログ ")
        frame_set = ttk.Frame(settings_tab, padding=(10, 8))
        frame_set.pack(fill="x")

        ttk.Label(frame_set, text="会議名:").grid(row=0, column=0, sticky="w", pady=3)
        self.entry_meeting = ttk.Entry(frame_set, width=34)
        self.entry_meeting.grid(row=0, column=1, padx=10, pady=3, sticky="ew")

        ttk.Label(frame_set, text="保存先:").grid(row=1, column=0, sticky="w", pady=3)
        out_frame = ttk.Frame(frame_set)
        out_frame.grid(row=1, column=1, padx=10, pady=3, sticky="ew")
        self.btn_reset_output = ttk.Button(
            out_frame, text="標準に戻す", command=self._reset_output_dir)
        self.btn_reset_output.pack(side="right", padx=(4, 0))
        self.btn_default_output = ttk.Button(
            out_frame, text="既定にする", command=self._save_output_dir_as_default)
        self.btn_default_output.pack(side="right", padx=(4, 0))
        self.btn_choose_output = ttk.Button(
            out_frame, text="📂 選択...", command=self._choose_output_dir)
        self.btn_choose_output.pack(side="right", padx=(4, 0))
        self.entry_output = ttk.Entry(out_frame, state="readonly", width=20)
        self.entry_output.pack(side="left", fill="x", expand=True)
        self._refresh_output_dir()

        ttk.Label(frame_set, text="対象画面:").grid(row=2, column=0, sticky="nw", pady=3)
        mon_frame = ttk.Frame(frame_set)
        mon_frame.grid(row=2, column=1, padx=10, pady=3, sticky="ew")
        self.combo_monitor = ttk.Combobox(mon_frame, width=34, state="readonly")
        self.combo_monitor.pack(anchor="w", fill="x")
        self.combo_monitor.bind("<<ComboboxSelected>>", self._on_monitor_changed)

        region_row = ttk.Frame(mon_frame)
        region_row.pack(anchor="w", pady=(4, 0))
        self.pick_record_button = ttk.Button(region_row, text="ウィンドウを選ぶ",
                                            command=self._pick_record_window)
        self.pick_record_button.pack(side="left", padx=(0, 4))
        self.btn_region = ttk.Button(region_row, text="🖱 範囲を選択...",
            command=self._select_capture_region)
        self.btn_region.pack(side="left")
        self.btn_region_clear = ttk.Button(region_row, text="🗑 解除",
            width=7, command=self._clear_capture_region)
        self.btn_region_clear.pack(side="left", padx=(4, 0))
        self.btn_switch_target = ttk.Button(
            region_row, text="🔀 前面へ切替", command=self._toggle_share_source,
            state="disabled")
        self.btn_switch_target.pack(side="left", padx=(4, 0))
        self.label_region = ttk.Label(region_row, text="", style="Muted.TLabel")
        self.label_region.pack(side="left", padx=(8, 0))

        ttk.Label(frame_set, text="音声デバイス:").grid(row=3, column=0, sticky="nw", pady=3)
        audio_frame = ttk.Frame(frame_set)
        audio_frame.grid(row=3, column=1, padx=10, pady=3, sticky="ew")

        lb_row = ttk.Frame(audio_frame)
        lb_row.pack(fill="x")
        self._audio_scroll = ttk.Scrollbar(lb_row, orient="vertical")
        self.listbox_audio = tk.Listbox(
            lb_row, selectmode="extended", height=5, width=42,
            font=("BIZ UDゴシック", 9), exportselection=False,
            relief="flat", bd=1, highlightthickness=1,
            yscrollcommand=self._audio_scroll.set)
        self._audio_scroll.config(command=self.listbox_audio.yview)
        self.listbox_audio.pack(side="left", fill="x", expand=True)
        self._audio_scroll.pack(side="right", fill="y")

        ttk.Label(audio_frame,
            text="※ Ctrl/Shift+クリックで複数選択（スピーカー・マイク混在可）",
            style="Muted.TLabel").pack(anchor="w", pady=(2, 0))
        audio_btn_row = ttk.Frame(audio_frame)
        audio_btn_row.pack(anchor="w", pady=(4, 0))
        self.btn_refresh_audio = ttk.Button(audio_btn_row, text="🔄 デバイス再検出",
            command=self._refresh_audio_devices)
        self.btn_refresh_audio.pack(side="left")
        self.btn_select_meeting_audio = ttk.Button(audio_btn_row, text="🔊 全スピーカー＋ヘッドセットマイク",
            command=self._select_meeting_audio)
        self.btn_select_meeting_audio.pack(side="left", padx=(6, 0))
        audio_apply_row = ttk.Frame(audio_frame)
        audio_apply_row.pack(anchor="w", pady=(3, 0))
        self.btn_apply_audio = ttk.Button(audio_apply_row, text="✔ 選択中のデバイスを録音に反映",
            command=self._apply_live_audio_devices, state="disabled")
        self.btn_apply_audio.pack(side="left")

        ttk.Label(frame_set, text="動作モード:").grid(row=4, column=0, sticky="w", pady=3)
        self.combo_mode = ttk.Combobox(frame_set, width=34, state="readonly",
            values=["軽量（録音のみ）", "高負荷（リアルタイム文字起こし）"])
        self.combo_mode.grid(row=4, column=1, padx=10, pady=3, sticky="ew")
        self.combo_mode.current(1 if self.DEFAULT_MODE == "full" else 0)
        self.combo_mode.bind("<<ComboboxSelected>>", self._on_mode_changed)

        ttk.Label(frame_set, text="文字起こし言語:").grid(row=5, column=0, sticky="w", pady=3)
        self.combo_lang = ttk.Combobox(frame_set, width=34, state="readonly",
            values=[label for label, _ in LANG_OPTIONS])
        self.combo_lang.grid(row=5, column=1, padx=10, pady=3, sticky="ew")
        lang_idx = next((i for i, (_, code) in enumerate(LANG_OPTIONS)
                         if code == self.DEFAULT_LANGUAGE), 0)
        self.combo_lang.current(lang_idx)
        self.combo_lang.bind("<<ComboboxSelected>>", self._on_lang_changed)
        self._translation_enabled_var = tk.BooleanVar(value=False)
        check_row = ttk.Frame(frame_set)
        check_row.grid(row=6, column=1, padx=10, pady=(6, 2), sticky="w")
        self.chk_translation = ttk.Checkbutton(
            check_row, text="英語 → 日本語の翻訳を使う",
            variable=self._translation_enabled_var, command=self._on_translation_toggle)
        self.chk_translation.pack(side="left")
        self._record_microphone_var = tk.BooleanVar(value=self.RECORD_MICROPHONE)
        self.chk_microphone = ttk.Checkbutton(
            check_row, text="マイクを録音",
            variable=self._record_microphone_var, command=self._on_microphone_toggle)
        self.chk_microphone.pack(side="left", padx=(16, 0))
        self._share_follow_var = tk.BooleanVar(value=self.SHARE_FOLLOW_ENABLED)
        self.chk_share_follow = ttk.Checkbutton(
            frame_set, text="画面共有を自動追従（Teams / Zoom / ブラウザ）",
            variable=self._share_follow_var, command=self._on_share_follow_toggle)
        self.chk_share_follow.grid(row=7, column=1, padx=10, pady=2, sticky="w")
        frame_set.columnconfigure(1, weight=1)

        frame_level = ttk.Frame(sidebar, padding=(14, 4))
        # Same variable as the settings tab, so both checkboxes always agree.
        self.chk_microphone_main = ttk.Checkbutton(
            frame_level, text="🎤 マイクを録音",
            variable=self._record_microphone_var, command=self._on_microphone_toggle)
        self.chk_microphone_main.pack(side="left", padx=(0, 16))
        self._show_level_var = tk.BooleanVar(value=True)
        self.chk_level = ttk.Checkbutton(
            frame_level, text="入力レベル", variable=self._show_level_var,
            command=self._toggle_level_meter)
        self.chk_level.pack(side="left")
        self.level_canvas = tk.Canvas(frame_level, height=12, highlightthickness=1)
        self.level_canvas.pack(side="left", fill="x", expand=True, padx=(8, 0))

        self._detect_monitors()

        frame_ctrl = ttk.Frame(sidebar, padding=(6, 4))
        frame_ctrl.pack(side="bottom", fill="x", padx=10, pady=(2, 8))
        frame_level.pack(side="bottom", fill="x")
        tabs.pack(fill="both", expand=True, padx=10, pady=(8, 4))

        row_buttons = ttk.Frame(frame_ctrl)
        row_buttons.pack(fill="x", pady=3)
        self.btn_toggle = tk.Button(
            row_buttons, text="▶ 会議記録を開始",
            font=("BIZ UDゴシック", 11, "bold"), padx=12, pady=9,
            command=self._toggle_recording)
        self.btn_toggle.pack(side="left", fill="x", expand=True)

        self.btn_manual_snap = tk.Button(
            row_buttons, text="📷 スナップ",
            font=("BIZ UDゴシック", 9, "bold"), padx=10, pady=9,
            command=self._manual_snapshot, state="disabled")
        self.btn_manual_snap.pack(side="right", padx=(6, 0))

        self.btn_marker = tk.Button(
            row_buttons, text="⭐ マーカー",
            font=("BIZ UDゴシック", 9, "bold"), padx=10, pady=9,
            command=self._add_marker, state="disabled")
        self.btn_marker.pack(side="right", padx=(6, 0))

        row_post = ttk.Frame(frame_ctrl)
        row_post.pack(fill="x", pady=(4, 0))
        self.btn_postprocess = tk.Button(
            row_post, text=self._recording_action_text(),
            font=("BIZ UDゴシック", 9, "bold"), padx=10, pady=7,
            command=self._run_recording_action)
        self.btn_postprocess.pack(side="left", fill="x", expand=True)
        self.btn_import_video = tk.Button(
            row_post, text=self._local_video_action_text(),
            font=("BIZ UDゴシック", 9, "bold"), padx=10, pady=7,
            command=self._run_video_import)
        self.btn_import_video.pack(side="left", padx=(6, 0))
        self.btn_cancel_post = tk.Button(
            row_post, text="✖ 中断",
            font=("BIZ UDゴシック", 9, "bold"), padx=10, pady=7,
            command=self._cancel_postprocess, state="disabled")
        self.btn_cancel_post.pack(side="right", padx=(6, 0))

        row_quick = ttk.Frame(frame_ctrl)
        row_quick.pack(fill="x", pady=(5, 0))
        self.btn_open_last_html = ttk.Button(
            row_quick, text="🌐 直前の議事録HTMLを開く",
            command=self._open_last_report_html, state="disabled")
        self.btn_open_last_html.pack(side="left", fill="x", expand=True)
        self.btn_quick_summary = ttk.Button(
            row_quick, text="✨ 直前の議事録をAI要約",
            command=self._run_quick_ai_summary, state="disabled")
        # Ahead of the report button: its long file name must not push these out.
        self.btn_quick_summary.pack(side="right", padx=(6, 0), before=self.btn_open_last_html)
        self.btn_batch = ttk.Button(
            row_quick, text="📚 未処理を一括処理", command=self._run_batch)
        self.btn_batch.pack(side="right", padx=(6, 0), before=self.btn_quick_summary)

        self.var_video_snapshots = tk.BooleanVar(value=True)
        self.chk_video_snapshots = ttk.Checkbutton(
            frame_ctrl, text="動画入力時、画面変化を画像として保存・議事録に表示",
            variable=self.var_video_snapshots)
        self.chk_video_snapshots.pack(anchor="w", pady=(4, 0))

        row_prog = ttk.Frame(frame_ctrl)
        row_prog.pack(fill="x", pady=(4, 0))
        self.progress_post = ttk.Progressbar(row_prog, maximum=1000, value=0)
        self.progress_post.pack(side="left", fill="x", expand=True)
        self.label_progress = ttk.Label(row_prog, text="", width=30, anchor="w",
            style="Muted.TLabel")
        self.label_progress.pack(side="right", padx=(8, 0))

        # ---- Collapsible Log Drawer ----
        self._log_drawer = ttk.Frame(settings_tab, padding=(10, 2))
        self._log_drawer.pack(fill="both", expand=True, pady=(2, 6))
        log_hdr = ttk.Frame(self._log_drawer)
        log_hdr.pack(fill="x")
        self.btn_log_toggle = ttk.Button(
            log_hdr, text="▸ 動作ログ（0件）", style="Header.TButton",
            command=self._toggle_log_drawer)
        self.btn_log_toggle.pack(side="left")
        self._log_body = ttk.Frame(self._log_drawer)
        self.log_area = scrolledtext.ScrolledText(
            self._log_body, height=6, width=44, font=("Consolas", 9),
            state="disabled", wrap="word", relief="flat", bd=0, padx=8, pady=6)
        self.log_area.pack(fill="both", expand=True, pady=(4, 0))
        # Collapsed by default to keep settings uncluttered; expands on click.

        # ---- Modernized Transcript Pane ----
        frame_tr = ttk.LabelFrame(transcripts, text=" 原文・文字起こし ", padding=(8, 6))
        transcripts.add(frame_tr, weight=1)
        caption_controls = ttk.Frame(frame_tr, style="Card.TFrame")
        caption_controls.pack(fill="x", pady=(0, 4))
        ttk.Label(caption_controls, text="字幕", style="Card.TLabel").pack(side="left")
        self.combo_caption = ttk.Combobox(
            caption_controls, state="readonly", width=18,
            values=[label for label, _ in CAPTION_MODES])
        self.combo_caption.current(next(i for i, (_, mode) in enumerate(CAPTION_MODES)
                                        if mode == self.REALTIME_CAPTION_MODE))
        self.combo_caption.pack(side="left", padx=(5, 6))
        self.combo_caption.bind("<<ComboboxSelected>>", self._on_caption_mode_change)
        self.btn_copy_transcript = ttk.Button(
            caption_controls, text="📋 コピー", style="Header.TButton",
            command=self._copy_transcript)
        self.btn_copy_transcript.pack(side="right")
        self.btn_scroll_latest = ttk.Button(
            caption_controls, text="↓ 最新へ", style="Header.TButton",
            command=self._scroll_transcript_to_latest)
        ttk.Button(
            caption_controls, text="A+", width=3, style="Header.TButton",
            command=lambda: self._adjust_transcript_font(1),
        ).pack(side="right", padx=(0, 4))
        ttk.Button(
            caption_controls, text="A-", width=3, style="Header.TButton",
            command=lambda: self._adjust_transcript_font(-1),
        ).pack(side="right", padx=(0, 2))

        search_row = ttk.Frame(frame_tr, style="Card.TFrame")
        search_row.pack(fill="x", pady=(0, 6))
        ttk.Label(search_row, text="🔍", style="CardMuted.TLabel").pack(side="left", padx=(0, 4))
        self._tr_search_var = tk.StringVar()
        self.entry_tr_search = ttk.Entry(search_row, textvariable=self._tr_search_var)
        self.entry_tr_search.pack(side="left", fill="x", expand=True)
        self._tr_search_var.trace_add("write", lambda *_: self._apply_transcript_search())
        self.label_tr_search_count = ttk.Label(search_row, text="", style="CardMuted.TLabel")
        self.label_tr_search_count.pack(side="left", padx=(6, 2))
        ttk.Button(
            search_row, text="×", width=3, style="Header.TButton",
            command=lambda: self._tr_search_var.set(""),
        ).pack(side="right")

        self.transcript_area = scrolledtext.ScrolledText(
            frame_tr, height=20, width=32, wrap="word",
            font=("BIZ UDゴシック", self.TRANSCRIPT_FONT_SIZE),
            state="disabled", relief="flat", bd=0, padx=10, pady=8,
            spacing1=3, spacing2=2, spacing3=5)
        self.transcript_area.pack(fill="both", expand=True)
        for ev in ("<MouseWheel>", "<ButtonRelease-1>", "<KeyRelease>"):
            self.transcript_area.bind(ev, lambda _e: self.root.after_idle(
                self._update_scroll_latest_button), add="+")

        frame_translation = ttk.LabelFrame(transcripts, text=" 日本語訳・日本語の発言 ", padding=(8, 6))
        transcripts.add(frame_translation, weight=1)
        self._translation_frame = frame_translation
        self.translation_area = scrolledtext.ScrolledText(
            frame_translation, height=20, width=32, wrap="word",
            font=("BIZ UDゴシック", self.TRANSCRIPT_FONT_SIZE),
            state="disabled", relief="flat", bd=0, padx=10, pady=8,
            spacing1=3, spacing2=2, spacing3=5)
        self.translation_area.pack(fill="both", expand=True)
        self._set_translation_visible(False)
        self._set_transcript_enabled(self.DEFAULT_MODE == "full")
        self._apply_ui_theme(self.UI_THEME, save=False)

    # --------------------------------------------------------- Audio device enumeration

    # Host APIs that expose the same physical mic. Earlier = preferred.
    _HOSTAPI_PRIORITY = ("Windows WASAPI", "Windows DirectSound", "MME", "Windows WDM-KS")
    _HOSTAPI_SHORT = {
        "Windows WASAPI": "WASAPI", "Windows WDM-KS": "WDM-KS",
        "Windows DirectSound": "DSound", "MME": "MME",
    }

    # Virtual endpoints that just alias whatever the default input is. Listing
    # them means "select all" captures the default mic two or three times over.
    _VIRTUAL_INPUTS = (
        "サウンド マッパー", "サウンドマッパー", "sound mapper",
        "プライマリ サウンド キャプチャ", "primary sound capture",
    )

    @classmethod
    def _is_virtual_input(cls, name):
        low = name.lower()
        return any(v in low for v in cls._VIRTUAL_INPUTS)

    @staticmethod
    def _dedupe_key(name):
        """Normalized key matching one physical device across host APIs.
        MME truncates names to 31 chars, so compare a short normalized prefix."""
        return re.sub(r"[^0-9a-z぀-ヿ一-鿿]+", "", name.lower())[:30]

    @classmethod
    def _same_audio_endpoint(cls, a, b):
        """Compare a default endpoint with its loopback or truncated MME name."""
        a = cls._dedupe_key(a.removesuffix(" [Loopback]"))
        b = cls._dedupe_key(b.removesuffix(" [Loopback]"))
        return bool(a and b and (a.startswith(b) or b.startswith(a)))

    @classmethod
    def _headset_identity(cls, name):
        """Pair Bluetooth headphone and hands-free microphone endpoint names."""
        match = re.search(r"\(\s*\d+\s*-\s*([^()]+)\)", name)
        return cls._dedupe_key(match.group(1)) if match else ""

    def _enumerate_audio_devices(self):
        """Enumerate all capturable audio devices into a unified list.
        Each entry: {key, kind, native_idx, name, channels, rate, api}
          key: 'S<native_idx>' (speaker/loopback) / 'M<native_idx>' (mic)

        Mics are deduplicated across host APIs (a single jack is otherwise listed
        under MME / DirectSound / WASAPI / WDM-KS): selecting every entry would
        open the same hardware several times — some opens fail, and the ones that
        succeed get mixed into each other.
        """
        devices = []
        speaker_names = set()

        # --- Speaker/loopback via pyaudiowpatch ---
        p = pyaudio.PyAudio()
        try:
            try:
                default_output = p.get_default_output_device_info()["name"]
            except Exception:
                default_output = ""
            for lb in p.get_loopback_device_info_generator():
                if lb.get("maxInputChannels", 0) > 0:
                    name = lb["name"]
                    speaker_names.add(name)
                    devices.append({
                        "key": f"S{lb['index']}",
                        "kind": "speaker",
                        "native_idx": lb["index"],
                        "name": name,
                        "channels": int(lb["maxInputChannels"]),
                        "rate": int(lb["defaultSampleRate"]),
                        "api": "WASAPI",
                        "is_default": self._same_audio_endpoint(name, default_output),
                    })
        except Exception as e:
            print(f"[デバイス列挙警告: speaker] {e}")
        finally:
            p.terminate()

        # --- Mic/input via sounddevice ---
        try:
            try:
                hostapis = list(sd.query_hostapis())
            except Exception:
                hostapis = []
            inputs = list(sd.query_devices())
            try:
                default_input = inputs[int(sd.default.device[0])]["name"]
            except (IndexError, KeyError, TypeError, ValueError):
                default_input = ""
            # WASAPI reports active Windows endpoints. WDM-KS also exposes raw
            # array elements and old Bluetooth hands-free profiles as inputs.
            wasapi_names = [d["name"] for d in inputs if
                d.get("max_input_channels", 0) > 0
                and 0 <= d.get("hostapi", -1) < len(hostapis)
                and hostapis[d["hostapi"]]["name"] == "Windows WASAPI"
                and "Loopback" not in d["name"]]
            best = {}      # dedupe key -> (priority, entries from that API)
            order = []     # dedupe keys in first-seen order
            skipped = 0
            for info in inputs:
                if info.get("max_input_channels", 0) <= 0:
                    continue
                name = info["name"]
                # Skip WASAPI loopbacks sounddevice also surfaces as inputs, and
                # any input already listed on the speaker side (dedupe by name).
                if "Loopback" in name or name in speaker_names:
                    continue
                if self._is_virtual_input(name):
                    continue
                api_idx = info.get("hostapi", -1)
                api_name = hostapis[api_idx]["name"] if 0 <= api_idx < len(hostapis) else ""
                if wasapi_names and api_name == "Windows WDM-KS":
                    continue
                if api_name != "Windows WASAPI" and any(
                        self._same_audio_endpoint(name, other)
                        for other in wasapi_names):
                    continue
                try:
                    prio = self._HOSTAPI_PRIORITY.index(api_name)
                except ValueError:
                    prio = len(self._HOSTAPI_PRIORITY)
                entry = {
                    "key": f"M{info['index']}",
                    "kind": "mic",
                    "native_idx": info["index"],
                    "name": name,
                    "channels": int(info["max_input_channels"]),
                    "rate": int(info["default_samplerate"]),
                    "api": self._HOSTAPI_SHORT.get(api_name, api_name),
                    "is_default": self._same_audio_endpoint(name, default_input),
                }
                k = self._dedupe_key(name)
                if k not in best:
                    best[k] = (prio, [entry])
                    order.append(k)
                else:
                    old_prio, entries = best[k]
                    if prio == old_prio:
                        # Two identical USB microphones can have identical
                        # names. Distinct indices within one API are real
                        # endpoints, not aliases of the same capture stream.
                        entries.append(entry)
                    elif prio < old_prio:
                        skipped += len(entries)
                        best[k] = (prio, [entry])
                    else:
                        skipped += 1
            devices.extend(entry for k in order for entry in best[k][1])
            if skipped:
                print(f"[デバイス列挙] 別ホストAPIの重複マイク {skipped}件を非表示")
        except Exception as e:
            print(f"[デバイス列挙警告: mic] {e}")

        self._audio_devices = devices

    def _populate_audio_listbox(self):
        """Reflect self._audio_devices into the Listbox, then apply default selection."""
        if not getattr(self, "listbox_audio", None):
            return
        self.listbox_audio.delete(0, tk.END)
        for dev in self._audio_devices:
            prefix = "🔊 " if dev["kind"] == "speaker" else "🎤 "
            api = dev.get("api", "")
            suffix = f"  [{api}]" if api and api != "WASAPI" else ""
            self.listbox_audio.insert(tk.END, f"{prefix}{dev['name']}{suffix}")
        # Capture every playback endpoint. Prefer the microphone belonging to
        # a selected headset; Windows' default may still be the laptop array.
        headset_ids = {self._headset_identity(d["name"])
                       for d in self._audio_devices if d["kind"] == "speaker"}
        headset_ids.discard("")
        first_mic = headset_mic = None
        for i, dev in enumerate(self._audio_devices):
            if dev["kind"] == "speaker":
                self.listbox_audio.selection_set(i)
            elif dev["kind"] == "mic" and (first_mic is None or dev.get("is_default")):
                first_mic = i
            if (dev["kind"] == "mic" and
                    self._headset_identity(dev["name"]) in headset_ids):
                headset_mic = i
        chosen_mic = headset_mic if headset_mic is not None else first_mic
        if chosen_mic is not None:
            self.listbox_audio.selection_set(chosen_mic)

    @staticmethod
    def _audio_device_slot_key(dev):
        stable_name = re.sub(r"\(\s*\d+\s*-\s*", "(", dev["name"]).casefold().strip()
        return dev["kind"], stable_name, dev.get("api", "")

    def _restore_listbox_selection(self, target_devices):
        """Select entries matching target_devices in the refreshed listbox."""
        self.listbox_audio.selection_clear(0, tk.END)
        remaining = list(enumerate(self._audio_devices))
        for old in target_devices:
            old_key = self._audio_device_slot_key(old)
            match = next(((i, dev) for i, dev in remaining
                          if self._audio_device_slot_key(dev) == old_key), None)
            if match is not None:
                self.listbox_audio.selection_set(match[0])
                remaining.remove(match)

    def _refresh_audio_devices(self):
        previous = (list(self._recording_selected_audio or [])
                    if self.is_recording else None)
        self._enumerate_audio_devices()
        self._populate_audio_listbox()
        if previous:
            self._restore_listbox_selection(previous)
        n_spk = sum(1 for d in self._audio_devices if d["kind"] == "speaker")
        n_mic = sum(1 for d in self._audio_devices if d["kind"] == "mic")
        self._log(f"オーディオデバイス再検出: スピーカー{n_spk} / マイク{n_mic}")

    def _select_meeting_audio(self, *, apply_live=True):
        """Select all speaker loopbacks and one default microphone."""
        self._populate_audio_listbox()
        self._log("全スピーカーと対応するヘッドセット（なければ既定）のマイク1台を選択しました")
        if apply_live and self.is_recording:
            self._apply_live_audio_devices()

    def _normalize_all_audio_selection(self):
        """Treat selecting every endpoint as a request for meeting audio.

        Opening spare Bluetooth microphones at the same time as the normal mic
        mixes independently processed versions of the same speech. Preserve
        all speakers; an explicit subset remains available for several mics.
        """
        if (len(self._audio_devices) > 2 and
                len(self.listbox_audio.curselection()) == len(self._audio_devices)):
            self._select_meeting_audio(apply_live=False)
            self._log("全候補の選択からマイクだけヘッドセットまたは既定の1台に整理しました")

    def _apply_live_audio_devices(self):
        """Apply updated speaker/microphone selections without stopping recording."""
        if not self.is_recording or self._audio_reconfig_queue is None:
            return
        self._normalize_all_audio_selection()
        selected = self._selected_audio_devices()
        if not selected:
            messagebox.showwarning("音声デバイス未選択",
                "録音するオーディオデバイスを1つ以上選択してください。")
            return
        self._audio_reconfig_queue.put([dict(d) for d in selected])
        self._log("録音デバイスの切替を反映中: " + " / ".join(
            f"{'スピーカー' if d['kind'] == 'speaker' else 'マイク'}={d['name']}"
            for d in selected))

    def _selected_audio_devices(self):
        """Return list of device dicts currently selected in the Listbox."""
        sel = self.listbox_audio.curselection()
        return [self._audio_devices[i] for i in sel]

    def _revalidate_audio_selection(self):
        """Resolve selected endpoints against fresh indices before opening them."""
        selected = self._selected_audio_devices()
        self._enumerate_audio_devices()
        self._populate_audio_listbox()
        self.listbox_audio.selection_clear(0, tk.END)
        remaining = list(enumerate(self._audio_devices))
        missing = []
        def identity(dev):
            stable_name = re.sub(r"\(\s*\d+\s*-\s*", "(", dev['name']).casefold()
            return dev['kind'], stable_name, dev.get('api')
        for old in selected:
            match = next(((i, dev) for i, dev in remaining
                          if identity(dev) == identity(old)), None)
            if match is None:
                missing.append(old)
            else:
                self.listbox_audio.selection_set(match[0])
                remaining.remove(match)
        return missing

    @staticmethod
    def _audio_source_label_n(selected):
        """Backward-compatible AUDIO_SOURCE string for metadata.txt.
        1 speaker / 1 mic / 1+1 map to legacy values; otherwise a readable summary.
        """
        n_speaker = sum(1 for d in selected if d["kind"] == "speaker")
        n_mic = sum(1 for d in selected if d["kind"] == "mic")
        if n_speaker == 1 and n_mic == 0:
            return "speaker_loopback"
        if n_speaker == 0 and n_mic == 1:
            return "microphone"
        if n_speaker == 1 and n_mic == 1:
            return "both_mixed"
        parts = []
        if n_speaker:
            parts.append(f"speaker_loopback x{n_speaker}")
        if n_mic:
            parts.append(f"microphone x{n_mic}")
        return " + ".join(parts) if parts else "none"

    # ---------------------------------------------------- Level meter & timer

    def _toggle_level_meter(self):
        if self._show_level_var.get():
            self.level_canvas.pack(side="left", fill="x", expand=True, padx=(8, 0))
        else:
            self.level_canvas.pack_forget()

    def _tick_level_meter(self):
        if self._show_level_var.get():
            self.level_canvas.delete("all")
            w = self.level_canvas.winfo_width()
            if w > 1:
                level = self._audio_level
                bar_w = max(1, int(level * w))
                color = "#10b981" if level < 0.6 else "#f59e0b" if level < 0.85 else "#ef4444"
                self.level_canvas.create_rectangle(0, 0, bar_w, 14, fill=color, outline="")
        self.root.after(80, self._tick_level_meter)

    def _update_level(self, pcm_bytes):
        samples = np.frombuffer(pcm_bytes, dtype=np.int16)
        if len(samples) > 0:
            rms = np.sqrt(np.mean(samples.astype(np.float32) ** 2)) / 32768.0
            self._audio_level = min(1.0, rms * 3.0)
            if rms > 0.002:
                self._last_nonzero_audio_ts = time.time()

    def _set_status_badge(self, text, kind="idle"):
        p = getattr(self, "_palette", get_palette("light"))
        if kind == "recording":
            bg, fg = p["badge_rec_bg"], p["badge_rec_fg"]
        elif kind == "busy":
            bg, fg = p["badge_warn_bg"], p["badge_warn_fg"]
        else:
            bg, fg = p["badge_idle_bg"], p["badge_idle_fg"]
        if getattr(self, "label_status", None) is not None:
            self.label_status.config(text=text, bg=bg, fg=fg)

    def _set_silence_warning(self, visible):
        lbl = getattr(self, "label_silence_warn", None)
        if lbl is None:
            return
        p = getattr(self, "_palette", get_palette("light"))
        if visible:
            lbl.config(
                text="⚠ 音声入力なし（デバイス確認）",
                bg=p["badge_warn_bg"], fg=p["badge_warn_fg"],
            )
            if not lbl.winfo_manager():
                lbl.pack(side="left", padx=(8, 0))
        elif lbl.winfo_manager():
            lbl.pack_forget()

    def _tick_elapsed_timer(self):
        if self.is_recording:
            now = time.time()
            elapsed = now - self._record_start
            m, s = divmod(int(elapsed), 60)
            h, m = divmod(m, 60)
            self._set_status_badge(f"● 記録中  {h:02d}:{m:02d}:{s:02d}", "recording")
            silent_for = now - (self._last_nonzero_audio_ts or self._record_start)
            if elapsed >= 10.0 and silent_for >= 10.0:
                self._set_silence_warning(True)
                if not self._silence_warned:
                    self._silence_warned = True
                    self._log("[注意] 10秒以上音声入力がありません。音声デバイスの選択やミュートを確認してください。")
            else:
                self._set_silence_warning(False)
                self._silence_warned = False
            self.root.after(500, self._tick_elapsed_timer)

    # ------------------------------------------------ Mode change & pre-load

    def _maybe_preload_startup(self):
        if (self.DEFAULT_MODE == "full" and not self.is_recording
                and self._preloaded_transcriber is None):
            self._preload_model()

    def _on_mode_changed(self, _=None):
        is_full = self.combo_mode.current() == 1
        self.DEFAULT_MODE = "full" if is_full else "light"
        self._save_settings()
        self._set_transcript_enabled(is_full)
        if self.is_recording:
            threading.Thread(
                target=self._switch_live_transcription, args=(is_full,),
                daemon=True).start()
        elif is_full and self._preloaded_transcriber is None:
            self._preload_model()

    def _setup_transcribe_queues(self, separate):
        if self.REALTIME_BACKEND in FAST_REALTIME_BACKENDS:
            if separate:
                self.transcribe_queue = None
                self.transcribe_role_queues = {
                    role: AudioBacklogQueue(400, self.TARGET_RATE, self.TRANSCRIBE_RATE)
                    for role in (ROLE_SELF, ROLE_OTHER)
                }
            else:
                self.transcribe_role_queues = {}
                self.transcribe_queue = AudioBacklogQueue(
                    400, self.TARGET_RATE, self.TRANSCRIBE_RATE)
        else:
            self.transcribe_role_queues = {}
            self.transcribe_queue = queue.Queue(maxsize=400)

    def _switch_live_transcription(self, enable):
        with self._transcribe_lock:
            if enable:
                if not self.is_recording or not self._recording_dir:
                    return
                if self._transcribe_thread is not None:
                    return
                offset_sec = max(0.0, time.time() - self._record_start)
                self._transcribe_offset_samples = round(offset_sec * self.TRANSCRIBE_RATE)
                self._setup_transcribe_queues(self._recording_separate)
                append = self._recording_used_realtime
                self._transcription_start(self._recording_dir, append=append)
                if self._transcribe_thread is not None:
                    self._recording_used_realtime = True
                    self.root.after(0, self._log, "録音中にリアルタイム文字起こしを開始しました")
                else:
                    self.transcribe_queue = None
                    self.transcribe_role_queues = {}
            else:
                if self._transcribe_thread is None:
                    return
                self.transcribe_queue = None
                self.transcribe_role_queues = {}
                self._transcribe_stop_event.set()
                self._transcription_stop(write_final=False)
                self.root.after(0, self._log, "録音中にリアルタイム文字起こしを停止しました")

    def _preload_model(self):
        backend = self.REALTIME_BACKEND
        device, compute = self.WHISPER_DEVICE, self.WHISPER_COMPUTE
        haas = self.HAAS_REFINE
        haas_mode = self.HAAS_MODE
        haas_device = self.HAAS_DEVICE

        def _ready(model, message):
            if (backend, device, compute, haas, haas_mode, haas_device) == (
                    self.REALTIME_BACKEND, self.WHISPER_DEVICE, self.WHISPER_COMPUTE,
                    self.HAAS_REFINE, self.HAAS_MODE, self.HAAS_DEVICE):
                self._preloaded_transcriber = model
                self._log(message)

        def _load():
            try:
                if backend in FAST_REALTIME_BACKENDS:
                    label = ("高精度 日本語（Haas）/英語モデル"
                             if backend == "haas_ja" else "高速日本語/英語モデル")
                    self.root.after(0, self._log, f"{label}を事前読み込み中...")
                    model = self._build_fast_asr(backend)
                    self.root.after(0, _ready, model, f"{label}読み込み完了")
                else:
                    self.root.after(0, self._log,
                        f"文字起こしモデルを事前読み込み中... ({self.REALTIME_WHISPER_MODEL})")
                    model = load_whisper_model(self.REALTIME_WHISPER_MODEL, device, compute)
                    self.root.after(0, _ready, model,
                        f"文字起こしモデル読み込み完了 ({self.REALTIME_WHISPER_MODEL}, {device})")
            except Exception as e:
                self.root.after(0, self._log, f"[事前読み込みエラー] {e}")
        threading.Thread(target=_load, daemon=True).start()

    def _build_fast_asr(self, backend):
        from .asr.fast import FastJapaneseEnglishASR
        model_dir = MODELS_DIR
        hotwords, replacements = self._prepare_fast_glossary(model_dir)
        haas_mode = getattr(self, "HAAS_MODE", "intended")
        haas_device = getattr(self, "HAAS_DEVICE", "auto")
        haas_keywords = format_haas_keywords(load_glossary())
        if backend == "haas_ja":
            from .asr.haas import any_haas_installed, haas_model_dir
            if not any_haas_installed(MODELS_DIR):
                raise RuntimeError(
                    "Haas日本語モデルが未導入です。"
                    "python src/setup_speech_cpp.py（または setup_haas_asr.py）を実行してください")
            # Balanced VAD silence/speech bounds keep sentence context without
            # stalling live finalized captions for 30+ seconds on fast speech.
            return FastJapaneseEnglishASR(
                model_dir, threads=self.FAST_ASR_THREADS,
                min_silence=0.5, max_speech=15.0,
                hotwords_file=hotwords, replacements=replacements,
                haas_dir=haas_model_dir(MODELS_DIR), haas_live=True,
                haas_mode=haas_mode, haas_device=haas_device,
                haas_keywords=haas_keywords)
        return FastJapaneseEnglishASR(
            model_dir, threads=self.FAST_ASR_THREADS,
            hotwords_file=hotwords, replacements=replacements,
            haas_dir=self._haas_refine_dir(), haas_mode=haas_mode,
            haas_device=haas_device, haas_keywords=haas_keywords)

    def _haas_refine_dir(self):
        """Haas model folder for the Japanese refine pass, or "" to use ReazonSpeech."""
        if not self.HAAS_REFINE:
            return ""
        from .asr.haas import any_haas_installed, haas_model_dir
        if not any_haas_installed(MODELS_DIR):
            self.root.after(0, self._log,
                "[Haas] モデル未導入のため清書はReazonSpeechで行います"
                "（python src/setup_speech_cpp.py で導入）")
            return ""
        self.root.after(0, self._log, "日本語の清書にHaasを使用")
        return haas_model_dir(MODELS_DIR)

    @staticmethod
    def _prepare_fast_glossary(model_dir):
        terms = load_glossary()
        replacements = {}
        forms = []
        for term in terms:
            form = term.get("form", "").strip()
            if not form:
                continue
            forms.append(form)
            for alias in term.get("aliases", []):
                if alias and alias != form:
                    replacements[alias] = form
        path = os.path.join(model_dir, "gijiroku_hotwords.txt")
        os.makedirs(model_dir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(forms))
        # This ReazonSpeech export uses byte-BPE tokens, so sherpa-onnx cannot
        # encode ordinary Japanese CJK hotword lines for modified beam search.
        # Keep the generated list for inspection/future model upgrades, while
        # applying the glossary aliases deterministically after every draft,
        # final, and refine decode (which works for both ja and en).
        return "", replacements

    def _on_lang_changed(self, _=None):
        label = LANG_OPTIONS[self.combo_lang.current()][0]
        lang = LANG_OPTIONS[self.combo_lang.current()][1]
        self.DEFAULT_LANGUAGE = lang
        self._save_settings()
        # A single faster-whisper model handles ja/en/etc., so no model
        # reload is needed on language change — just update the target lang.
        self._rt_lang = None if lang == "auto" else lang
        self._log(f"文字起こし言語設定: {label}")

        if self.is_recording:
            self._write_language_event(lang, label)
        else:
            # Pre-load for next recording (no-op if already preloaded)
            if self.combo_mode.current() == 1 and self._preloaded_transcriber is None:
                self._preload_model()

    def _recording_action_text(self, in_list=False):
        if self.SERVER_LINK_ENABLED:
            return "サーバーへ送信・状況を確認"
        return "📄 議事録を生成/再生成" if in_list else "📄 議事録を生成（後処理）"

    def _local_video_action_text(self):
        return "🎬 動画からローカル生成" if self.SERVER_LINK_ENABLED else "🎬 動画から生成"

    def _run_recording_action(self, folder=None):
        if self.SERVER_LINK_ENABLED:
            self._send_recording_to_server(folder)
        else:
            self._run_postprocess(folder)

    def _send_recording_to_server(self, folder=None):
        if self._post_running:
            messagebox.showinfo("実行中", "現在の処理が終わってから送信してください。")
            return
        if folder is None:
            folder = filedialog.askdirectory(
                title="サーバーへ送る記録フォルダを選択", initialdir=self._last_record_dir or self._output_root())
        if not folder:
            return
        recording_dir = self._recording_dir
        if (recording_dir and os.path.normcase(os.path.realpath(folder))
                == os.path.normcase(os.path.realpath(recording_dir))):
            messagebox.showinfo("保存処理中", "記録の保存が完了してから送信してください。")
            return
        try:
            url = normalize_server_url(self.SERVER_URL)
            token = validate_upload_token(self.SERVER_UPLOAD_TOKEN)
        except ServerClientError as exc:
            messagebox.showerror("サーバー接続設定", str(exc), parent=self.root)
            return
        if not messagebox.askokcancel(
                "サーバーへ送信",
                f"送信先  {url}\n記録フォルダ  {os.path.basename(os.path.normpath(folder))}\n\n"
                "録音・画面キャプチャなどを送信します。生成した議事録と関連素材は共有リンクの閲覧者に表示されます。\n"
                "登録済みの場合は処理状況を表示します。", parent=self.root):
            return
        self._post_running = True
        self.btn_postprocess.config(state="disabled", text="接続中...")
        self.btn_import_video.config(state="disabled")
        self.progress_post.config(value=0)
        self.label_progress.config(text="サーバーに接続中...")
        result_queue = queue.SimpleQueue()
        threading.Thread(target=self._server_request_worker, args=(folder, url, token, result_queue),
                         daemon=True).start()
        self.root.after(100, self._check_server_request, result_queue, url, token)

    @staticmethod
    def _server_request_worker(folder, url, token, result_queue):
        try:
            result = submit_recording(folder, url, token,
                                      on_upload=lambda: result_queue.put(("uploading", None)))
            result_queue.put(("done", result))
        except ServerClientError as exc:
            result_queue.put(("error", str(exc)))
        except Exception:
            result_queue.put(("error", "録音の送信処理でエラーが発生しました。"))

    def _check_server_request(self, result_queue, server_url="", upload_token=""):
        try:
            phase, result = result_queue.get_nowait()
        except queue.Empty:
            self.root.after(100, self._check_server_request, result_queue, server_url, upload_token)
            return
        if phase == "uploading":
            self.btn_postprocess.config(text="送信中...")
            self.label_progress.config(text="録音を準備・送信中...")
            self.root.after(100, self._check_server_request, result_queue, server_url, upload_token)
            return
        self._post_running = False
        self._finish_postprocess_ui("成功" if phase == "done" else "失敗")
        if phase == "error":
            self.label_progress.config(text="サーバー送信を確認できませんでした")
            messagebox.showerror("サーバー送信", result, parent=self.root)
            return
        status = {
            "queued": "送信済み・処理待ち",
            "running": "サーバーで議事録を生成中",
            "completed": "サーバーで議事録の生成が完了",
            "failed": "サーバーで議事録の生成に失敗",
        }[result["state"]]
        self.label_progress.config(text=status)
        self._log(f"[サーバー] {status}")
        if result["state"] == "completed" and server_url:
            self._open_shared_report(server_url, result["id"], status)
        elif result["state"] in ("queued", "running") and server_url and upload_token:
            self._start_server_poll(server_url, upload_token, result["id"])
        elif result["state"] == "failed":
            detail = str(result.get("error") or "")[:300]
            messagebox.showwarning("サーバー後処理", f"{status}\n\n{detail}" if detail else status,
                                   parent=self.root)

    def _open_shared_report(self, server_url, recording_id, status_text):
        report_url = f"{server_url}/meetings/{recording_id}/meeting_report.html"
        if messagebox.askyesno(
            "サーバー後処理完了",
            f"{status_text}\n\nブラウザで議事録を開きますか？\n（未ログイン時は共有リンク画面へ移動します）",
            parent=self.root,
        ):
            webbrowser.open(report_url)

    def _stop_server_poll(self):
        self._server_poll_stop.set()
        if self._server_poll_timer is not None:
            try:
                self.root.after_cancel(self._server_poll_timer)
            except Exception:
                pass
            self._server_poll_timer = None

    def _start_server_poll(self, server_url, upload_token, recording_id):
        self._stop_server_poll()
        self._server_poll_stop = threading.Event()
        stop_evt = self._server_poll_stop
        poll_queue = queue.SimpleQueue()
        threading.Thread(
            target=self._server_poll_worker,
            args=(server_url, upload_token, recording_id, stop_evt, poll_queue),
            daemon=True,
        ).start()
        self._server_poll_timer = self.root.after(
            300, self._check_server_poll, poll_queue, server_url, recording_id, stop_evt)

    @staticmethod
    def _server_poll_worker(server_url, upload_token, recording_id, stop_evt, poll_queue,
                            interval=3.0):
        failures = 0
        last_state = None
        while not stop_evt.is_set():
            if stop_evt.wait(interval):
                return
            try:
                result = get_status(server_url, upload_token, recording_id)
                failures = 0
            except ServerClientError as exc:
                failures += 1
                if failures >= 3:
                    poll_queue.put(("error", str(exc)))
                    return
                continue
            except Exception:
                failures += 1
                if failures >= 3:
                    poll_queue.put(("error", "サーバーの処理状況を確認できませんでした。"))
                    return
                continue
            if result is None:
                poll_queue.put(("error", "サーバー上のジョブが見つかりませんでした。"))
                return
            state = result.get("state")
            if state != last_state:
                last_state = state
                poll_queue.put(("state", result))
            if state in ("completed", "failed"):
                return

    def _check_server_poll(self, poll_queue, server_url, recording_id, stop_evt):
        self._server_poll_timer = None
        if stop_evt.is_set():
            return
        try:
            kind, payload = poll_queue.get_nowait()
        except queue.Empty:
            self._server_poll_timer = self.root.after(
                500, self._check_server_poll, poll_queue, server_url, recording_id, stop_evt)
            return
        if kind == "error":
            self._log(f"[サーバー監視終了] {payload}")
            return
        state = payload.get("state")
        labels = {
            "queued": "サーバー待機中...",
            "running": "サーバーで議事録を生成中...",
            "completed": "サーバーで議事録の生成が完了",
            "failed": "サーバーで議事録の生成に失敗",
        }
        text = labels.get(state, str(state))
        self.label_progress.config(text=text)
        self._log(f"[サーバー] {text}")
        if state == "completed":
            self._open_shared_report(server_url, recording_id, text)
            return
        if state == "failed":
            detail = str(payload.get("error") or "")[:300]
            messagebox.showwarning("サーバー後処理", f"{text}\n\n{detail}" if detail else text,
                                   parent=self.root)
            return
        self._server_poll_timer = self.root.after(
            500, self._check_server_poll, poll_queue, server_url, recording_id, stop_evt)

    def _run_postprocess(self, folder=None):
        if self._post_running:
            messagebox.showinfo("実行中", "後処理がすでに実行中です。")
            return
        if folder is None:
            initial_dir = self._last_record_dir or self._output_root()
            folder = filedialog.askdirectory(
                title="議事録生成対象フォルダを選択", initialdir=initial_dir)
        if not folder:
            return
        self._post_running = True
        self._post_cancel.clear()
        self.btn_postprocess.config(state="disabled", text="⏳ 処理中...")
        self.btn_import_video.config(state="disabled")
        self.btn_cancel_post.config(state="normal", text="✖ 中断")
        self._refresh_action_button_styles()
        self.progress_post.config(value=0)
        self._set_status_badge("● 議事録生成中...", "busy")
        threading.Thread(target=self._postprocess_worker, args=(folder,), daemon=True).start()

    def _run_video_import(self):
        """Select a video, extract its audio, then run the normal post-process."""
        if self._post_running:
            messagebox.showinfo("実行中", "後処理がすでに実行中です。")
            return
        video_path = filedialog.askopenfilename(
            title="議事録を生成する動画を選択",
            filetypes=[
                ("動画ファイル", "*.mp4 *.mov *.mkv *.webm *.avi *.m4v *.mts *.m2ts"),
                ("すべてのファイル", "*.*"),
            ])
        if not video_path:
            return
        if not os.path.exists(FFMPEG_PATH):
            messagebox.showerror("ffmpegが見つかりません",
                f"動画の音声抽出にffmpeg.exeが必要です。\n\n期待パス:\n{FFMPEG_PATH}")
            return

        output_dir = self._output_root()
        if not self._output_dir_ready(output_dir):
            return
        lang = LANG_OPTIONS[self.combo_lang.current()][1]
        capture_scenes = self.var_video_snapshots.get()
        self._post_running = True
        self._post_cancel.clear()
        self.btn_postprocess.config(state="disabled")
        self.btn_import_video.config(state="disabled", text="⏳ 取込中...")
        self.btn_cancel_post.config(state="normal", text="✖ 中断")
        self._refresh_action_button_styles()
        self.progress_post.config(value=0)
        self._set_status_badge("● 動画を取込中...", "busy")
        threading.Thread(target=self._video_import_worker,
                         args=(video_path, lang, capture_scenes, output_dir), daemon=True).start()

    def _video_import_worker(self, video_path, lang, capture_scenes, output_dir=None):
        result = "失敗"
        try:
            folder = import_video_file(
                video_path, language=lang, progress=self._post_progress,
                cancel=self._post_cancel.is_set, capture_scenes=capture_scenes,
                scene_interval=self.INTERVAL,
                scene_threshold=self.DHASH_THRESHOLD,
                max_edge=self.CAPTURE_MAX_EDGE,
                jpeg_quality=self.JPEG_QUALITY, output_dir=output_dir)
            self._last_record_dir = folder
            post_process_folder(folder, progress=self._post_progress,
                                cancel=self._post_cancel.is_set)
            result = "成功"
        except PostProcessCancelled:
            result = "中断"
        except Exception as e:
            self.root.after(0, self._log, f"[動画取込エラー] {e}")
            traceback.print_exc()
        finally:
            self._post_running = False
            self.root.after(0, self._log, f"動画からの議事録生成完了 ({result})")
            self.root.after(0, self._finish_postprocess_ui, result)

    # ------------------------------------------------------- Output folder

    def _output_root(self):
        return getattr(self, "OUTPUT_DIR", "") or BASE_DIR

    def _refresh_output_dir(self):
        self.entry_output.config(state="normal")
        self.entry_output.delete(0, tk.END)
        self.entry_output.insert(0, self._output_root())
        self.entry_output.config(state="readonly")
        is_default = self.OUTPUT_DIR == self.DEFAULT_OUTPUT_DIR
        self.btn_default_output.config(
            text="✔ 既定の保存先" if is_default else "既定にする",
            state="disabled" if is_default else "normal")
        self.btn_reset_output.config(state="normal" if self.OUTPUT_DIR else "disabled")

    def _output_dir_ready(self, path):
        """Check before work starts: a removed drive must not cost a recording."""
        try:
            check_output_dir(path)
            return True
        except OSError as e:
            messagebox.showerror(
                "保存先を使用できません",
                f"保存先フォルダに書き込めません。別のフォルダを選んでください。\n\n{path}\n\n{e}",
                parent=self.root)
            return False

    def _choose_output_dir(self):
        """Use another folder from the next recording on, for this session."""
        current = self._output_root()
        folder = filedialog.askdirectory(
            title="記録と議事録の保存先を選択", parent=self.root,
            initialdir=current if os.path.isdir(current) else BASE_DIR)
        if not folder:
            return
        folder = os.path.normpath(folder)
        if not self._output_dir_ready(folder):
            return
        same_as_app = os.path.normcase(folder) == os.path.normcase(BASE_DIR)
        self.OUTPUT_DIR = "" if same_as_app else folder
        self._refresh_output_dir()
        self._log(f"保存先を変更しました（次の記録から）: {folder}")

    def _save_output_dir_as_default(self):
        previous = self.DEFAULT_OUTPUT_DIR
        self.DEFAULT_OUTPUT_DIR = self.OUTPUT_DIR
        if not self._save_settings():
            self.DEFAULT_OUTPUT_DIR = previous
            messagebox.showerror("保存先", "設定を保存できませんでした。", parent=self.root)
            return
        self._refresh_output_dir()
        self._log(f"既定の保存先に設定しました: {self._output_root()}")

    def _reset_output_dir(self):
        """Point back at the project folder; saving it as default stays explicit."""
        self.OUTPUT_DIR = ""
        self._refresh_output_dir()
        self._log(f"保存先を標準に戻しました（次の記録から）: {BASE_DIR}")

    # ------------------------------------------------- Batch post-processing

    def _run_batch(self):
        """Pick a parent folder, detect unprocessed recordings, and process them."""
        if self._post_running:
            messagebox.showinfo("実行中", "現在の処理が終わってから実行してください。", parent=self.root)
            return
        parent = filedialog.askdirectory(
            title="記録フォルダが入っている親フォルダを選択", parent=self.root,
            initialdir=self._batch_parent or self._output_root())
        if not parent:
            return
        self._batch_parent = parent
        try:
            rows = scan_recordings(parent, exclude=self._recording_dir)
        except OSError as e:
            messagebox.showerror("一括処理", f"フォルダを読み取れません。\n{e}", parent=self.root)
            return
        if not rows:
            messagebox.showinfo("一括処理", "このフォルダには記録が見つかりませんでした。", parent=self.root)
            return
        if not select_unprocessed(rows):
            messagebox.showinfo(
                "一括処理", f"{len(rows)}件の記録はすべて後処理済みです。", parent=self.root)
            return
        self._open_batch_dialog(rows)

    def _open_batch_dialog(self, rows):
        dlg = tk.Toplevel(self.root)
        dlg.title("GijirokuStudio - 未処理の記録を一括処理")
        dlg.configure(bg=self._palette["bg"])
        dlg.geometry("760x440")
        dlg.minsize(620, 340)
        dlg.transient(self.root)

        label = ttk.Label(dlg, text="")
        label.pack(anchor="w", padx=12, pady=(12, 4))

        # Packed before the list so a small window never squeezes them out.
        buttons = ttk.Frame(dlg, padding=(12, 8))
        buttons.pack(side="bottom", fill="x")
        backend = next((text for text, value in POSTPROCESS_BACKENDS
                        if value == self.POSTPROCESS_BACKEND), self.POSTPROCESS_BACKEND)
        ttk.Label(
            dlg, foreground="#6b7280", justify="left",
            text=f"後処理ASR: {backend}（このPCで1件ずつ処理します）\n"
                 "リアルタイム議事録は、後処理した議事録で上書きされます。").pack(
            side="bottom", anchor="w", padx=12)
        var_realtime = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            dlg, text="リアルタイム議事録だけの記録も後処理する", variable=var_realtime,
            command=lambda: refill()).pack(side="bottom", anchor="w", padx=12, pady=4)

        body = ttk.Frame(dlg)
        body.pack(fill="both", expand=True, padx=12)
        tree = ttk.Treeview(body, columns=("start", "name", "state"),
                            show="headings", selectmode="extended")
        for col, text, width in (("start", "開始時刻", 150), ("name", "会議名", 390),
                                 ("state", "状態", 170)):
            tree.heading(col, text=text)
            tree.column(col, width=width, anchor="w")
        scroll = ttk.Scrollbar(body, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)

        def update_start(_event=None):
            count = len(tree.selection())
            btn_start.config(text=f"▶ {count}件を処理", state="normal" if count else "disabled")

        def refill():
            tree.delete(*tree.get_children())
            targets = select_unprocessed(rows, var_realtime.get())
            for row in targets:
                state = "リアルタイムのみ" if row["state"] == STATE_REALTIME else "議事録なし"
                tree.insert("", "end", iid=row["path"],
                            values=(row["start"] or "-", row["name"], state))
            tree.selection_set(tree.get_children())
            label.config(text=f"記録 {len(rows)}件のうち、未処理は {len(targets)}件です。"
                              "Ctrl+クリックで対象から外せます。")
            update_start()

        def start():
            chosen = set(tree.selection())
            folders = [iid for iid in tree.get_children() if iid in chosen]
            if self._post_running:
                messagebox.showinfo("実行中", "現在の処理が終わってから実行してください。", parent=dlg)
                return
            dlg.destroy()
            self._start_batch(folders)

        btn_start = ttk.Button(buttons, command=start)
        btn_start.pack(side="left")
        ttk.Button(buttons, text="キャンセル", command=dlg.destroy).pack(side="left", padx=(6, 0))
        tree.bind("<<TreeviewSelect>>", update_start)
        refill()
        dlg.grab_set()

    def _start_batch(self, folders):
        self._post_running = True
        self._post_cancel.clear()
        self.btn_postprocess.config(state="disabled", text="⏳ 一括処理中...")
        self.btn_import_video.config(state="disabled")
        self.btn_cancel_post.config(state="normal", text="✖ 中断")
        self._refresh_action_button_styles()
        self.progress_post.config(value=0)
        self._set_status_badge("● 一括処理中...", "busy")
        self._log(f"一括処理を開始します（{len(folders)}件）")
        threading.Thread(target=self._batch_worker, args=(folders,), daemon=True).start()

    def _batch_worker(self, folders):
        result = process_batch(folders, progress=self._post_progress,
                               cancel=self._post_cancel.is_set)
        self._post_running = False
        self.root.after(0, self._finish_batch, len(folders), result)

    def _finish_batch(self, total, result):
        done, failed = len(result["done"]), result["failed"]
        status = "中断" if result["cancelled"] else "一部失敗" if failed else "成功"
        self._finish_postprocess_ui(status)
        text = f"{total}件中 {done}件の議事録を生成しました。"
        if result["cancelled"]:
            text += "\n途中で中断しました。残りは次回の一括処理で検知されます。"
        if failed:
            text += f"\n\n失敗 {len(failed)}件:\n" + "\n".join(
                f"・{os.path.basename(folder)}\n  {message[:120]}" for folder, message in failed[:5])
            if len(failed) > 5:
                text += f"\n他 {len(failed) - 5}件（動作ログを確認してください）"
        self._log(f"一括処理完了（{status}）: 成功 {done}件 / 失敗 {len(failed)}件 / 対象 {total}件")
        show = messagebox.showwarning if failed else messagebox.showinfo
        show("一括処理", text, parent=self.root)

    def _cancel_postprocess(self):
        """Ask the worker to stop; it checks the flag at each phase boundary."""
        self._post_cancel.set()
        self.btn_cancel_post.config(state="disabled", text="中断中...")
        self._log("後処理の中断を要求しました（現在の処理が終わり次第停止します）")

    def _post_progress(self, frac, msg):
        """Progress callback — called from the worker thread."""
        self.root.after(0, self._apply_post_progress, frac, msg)

    def _apply_post_progress(self, frac, msg):
        if frac is not None:
            self.progress_post.config(value=max(0, min(1000, int(frac * 1000))))
        short = msg if len(msg) <= 30 else msg[:29] + "…"
        self.label_progress.config(text=short)
        self._log(f"[後処理] {msg}")

    def _postprocess_worker(self, folder, backend_override=None):
        result = "失敗"
        try:
            if backend_override:
                with override_app_settings({"postprocess_backend": backend_override}):
                    post_process_folder(folder, progress=self._post_progress,
                                        cancel=self._post_cancel.is_set)
            else:
                post_process_folder(folder, progress=self._post_progress,
                                    cancel=self._post_cancel.is_set)
            result = "成功"
        except PostProcessCancelled:
            result = "中断"
        except Exception as e:
            self.root.after(0, self._log, f"[後処理エラー] {e}")
            traceback.print_exc()
        finally:
            self._post_running = False
            self.root.after(0, self._log, f"後処理完了 ({result})")
            self.root.after(0, self._finish_postprocess_ui, result)

    def _run_quick_ai_summary(self):
        """Summarize the last recording reusing its existing transcript (no re-ASR)."""
        if self._post_running:
            messagebox.showinfo("実行中", "現在の処理が終わってから実行してください。", parent=self.root)
            return
        folder = self._last_record_dir
        if not folder or not os.path.isdir(folder):
            messagebox.showinfo("AI要約", "対象の記録フォルダがありません。", parent=self.root)
            return
        if self.SUMMARY_PROVIDER == "none":
            messagebox.showinfo(
                "AI要約の設定",
                "AI要約プロバイダが「なし」になっています。\n"
                "⚙ 設定 → AI要約（Ollama または Claude API）を選んでから実行してください。",
                parent=self.root,
            )
            return
        self._post_running = True
        self._post_cancel.clear()
        self.btn_postprocess.config(state="disabled", text="⏳ 要約中...")
        self.btn_import_video.config(state="disabled")
        self.btn_cancel_post.config(state="normal", text="✖ 中断")
        self._refresh_action_button_styles()
        self.progress_post.config(value=0)
        self._set_status_badge("● AI要約を生成中...", "busy")
        threading.Thread(
            target=self._postprocess_worker, args=(folder, "reuse_transcript"), daemon=True
        ).start()

    def _load_latest_recording_shortcut(self, base_dir=None):
        """Restore the newest recording folder's HTML/AI-summary shortcuts on startup."""
        entries = []
        for root_dir in ([base_dir] if base_dir else self._recording_roots()):
            try:
                names = os.listdir(root_dir)
            except OSError:
                continue   # e.g. the output drive is not connected
            for name in names:
                if not re.match(r"^\d{8}_\d{6}_", name):
                    continue
                full = os.path.join(root_dir, name)
                if not os.path.isdir(full):
                    continue
                if not (os.path.isfile(os.path.join(full, "metadata.txt"))
                        or os.path.isfile(os.path.join(full, "audio_main.mp3"))
                        or os.path.isfile(os.path.join(full, "audio_main.wav"))):
                    continue
                entries.append((name, full))
        try:
            if not entries:
                return
            entries.sort(reverse=True)
            newest_dir = entries[0][1]
            self._last_record_dir = newest_dir
            html_path = find_report_file(newest_dir, "html")
            if not html_path:
                cand = os.path.join(newest_dir, "transcription_final.html")
                if os.path.isfile(cand):
                    html_path = cand
            if html_path:
                self._set_last_report_html(html_path)
            elif getattr(self, "btn_quick_summary", None) is not None:
                self.btn_quick_summary.config(state="normal")
        except OSError:
            pass

    def _set_last_report_html(self, path):
        if path and os.path.isfile(path):
            self._last_report_html = path
            if getattr(self, "btn_open_last_html", None) is not None:
                self.btn_open_last_html.config(
                    state="normal",
                    text=f"🌐 議事録を開く: {os.path.basename(path)}")
            if getattr(self, "btn_quick_summary", None) is not None and self._last_record_dir:
                self.btn_quick_summary.config(state="normal")
        else:
            self._last_report_html = None
            if getattr(self, "btn_open_last_html", None) is not None:
                self.btn_open_last_html.config(
                    state="disabled", text="🌐 直前の議事録HTMLを開く")
            if getattr(self, "btn_quick_summary", None) is not None:
                self.btn_quick_summary.config(state="disabled")

    def _open_last_report_html(self):
        path = self._last_report_html
        if path and os.path.isfile(path):
            os.startfile(path)
        else:
            messagebox.showinfo("議事録HTML", "まだ開ける議事録HTMLがありません。",
                                parent=self.root)

    def _show_recording_done_dialog(self, audio_sec, dir_name, html_path):
        if html_path and os.path.isfile(html_path):
            self._set_last_report_html(html_path)
            name = os.path.basename(html_path)
            if messagebox.askyesno(
                "完了",
                f"すべての記録が正常に保存されました。\n\n"
                f"音声: 約{audio_sec:.0f}秒\n"
                f"議事録HTML: {name}\n\n"
                f"フォルダー:\n{dir_name}\n\n"
                "今すぐ議事録HTMLを開きますか？",
                parent=self.root,
            ):
                os.startfile(html_path)
        else:
            messagebox.showinfo(
                "完了",
                f"すべての記録が正常に保存されました。\n\n"
                f"音声: 約{audio_sec:.0f}秒\n\nフォルダー:\n{dir_name}",
                parent=self.root,
            )

    def _finish_postprocess_ui(self, result):
        self.btn_postprocess.config(state="normal", text=self._recording_action_text())
        self.btn_import_video.config(state="normal", text=self._local_video_action_text())
        self.btn_cancel_post.config(state="disabled", text="✖ 中断")
        self.label_progress.config(text="" if result == "成功" else result)
        if result == "成功" and self._last_record_dir:
            html_path = find_report_file(self._last_record_dir, "html")
            if html_path:
                self._set_last_report_html(html_path)
        if result != "成功":
            self.progress_post.config(value=0)
        if not self.is_recording and not self.stop_event.is_set():
            self._set_status_badge("● 待機中", "idle")
        self._refresh_action_button_styles()

    # ------------------------------------------------------- Capture region

    @staticmethod
    def _display_scale(root, sct):
        """Physical pixels per tkinter unit.

        1.0 for a DPI-unaware process (Windows virtualizes both tkinter and the
        screen grab identically), but a DPI-aware host would make tkinter report
        logical units while mss keeps reporting physical ones.
        """
        try:
            logical = root.winfo_screenwidth()
            physical = sct.monitors[1]["width"] if len(sct.monitors) > 1 else logical
            if logical > 0 and physical > 0:
                return physical / logical
        except Exception as e:
            print(f"[DPI取得警告] {e}")
        return 1.0

    def _is_region_mode(self):
        return self.combo_monitor.get() == REGION_CHOICE

    def _update_region_label(self):
        region = self.CAPTURE_REGION
        if region:
            self.label_region.config(
                text=f"{region['width']}×{region['height']} "
                     f"(x={region['left']}, y={region['top']})",
                foreground="#0ea5e9")
        else:
            self.label_region.config(text="未選択", foreground="#6b7280")
        on = self._is_region_mode() and not self.is_recording
        self.btn_region.config(state="normal" if on else "disabled")
        self.btn_region_clear.config(
            state="normal" if on and region else "disabled")

    def _on_monitor_changed(self, _=None):
        self._update_region_label()
        if self._is_region_mode() and not self.CAPTURE_REGION:
            self._select_capture_region()
        self._refresh_target_preview()

    def _refresh_target_preview(self):
        """Show a live monitor/region preview when a non-window target is chosen."""
        if self.is_recording or not hasattr(self, "preview"):
            return
        choice = self.combo_monitor.get()
        if choice in self._window_choices:
            return
        try:
            with mss.MSS() as sct:
                if self._is_region_mode() and self.CAPTURE_REGION:
                    rect = dict(self.CAPTURE_REGION)
                else:
                    idx = self.combo_monitor.current()
                    if idx < 0 or idx >= len(sct.monitors):
                        return
                    rect = dict(sct.monitors[idx])
            self.preview.show_monitor(rect, label=choice)
        except Exception:
            pass

    def _clear_capture_region(self):
        self.CAPTURE_REGION = None
        self._save_settings()
        self._update_region_label()
        self._log("キャプチャ範囲を解除しました")

    def _select_capture_region(self):
        """Freeze the screen, dim it, and let the user drag out a rectangle.

        The overlay shows a still screenshot rather than being see-through: a
        genuinely transparent window would be click-through on Windows, which
        would swallow the drag we are trying to capture.
        """
        if self.is_recording:
            return
        try:
            with mss.MSS() as sct:
                virt = dict(sct.monitors[0])
                scale = self._display_scale(self.root, sct)
                shot = sct.grab(virt)
            base = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        except Exception as e:
            messagebox.showerror("エラー", f"画面を取得できません:\n{e}")
            return

        win_w = max(1, int(round(virt["width"] / scale)))
        win_h = max(1, int(round(virt["height"] / scale)))
        win_x = int(round(virt["left"] / scale))
        win_y = int(round(virt["top"] / scale))
        if (win_w, win_h) != base.size:
            base = base.resize((win_w, win_h), Image.LANCZOS)

        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.geometry(f"{win_w}x{win_h}+{win_x}+{win_y}")
        canvas = tk.Canvas(win, width=win_w, height=win_h, highlightthickness=0,
                           cursor="crosshair", bg="black")
        canvas.pack()
        photo = ImageTk.PhotoImage(base)
        canvas.create_image(0, 0, image=photo, anchor="nw")
        canvas.image = photo   # keep a reference or Tk drops the image

        # Four dimmed panels around the selection give a real "hole" without
        # any window transparency, and updating them is four coordinate sets.
        shades = [canvas.create_rectangle(0, 0, 0, 0, fill="black",
                                          stipple="gray75", outline="")
                  for _ in range(4)]
        box = canvas.create_rectangle(0, 0, 0, 0, outline="#38bdf8", width=2)
        size_text = canvas.create_text(0, 0, text="", anchor="nw", fill="#ffffff",
                                       font=("BIZ UDゴシック", 12, "bold"))
        canvas.create_text(win_w // 2, 20, anchor="n", fill="#ffffff",
                           font=("BIZ UDゴシック", 13, "bold"),
                           text="ドラッグして範囲を選択    /    Esc でキャンセル")

        def _shade(x0, y0, x1, y1):
            canvas.coords(shades[0], 0, 0, win_w, y0)          # above
            canvas.coords(shades[1], 0, y1, win_w, win_h)      # below
            canvas.coords(shades[2], 0, y0, x0, y1)            # left
            canvas.coords(shades[3], x1, y0, win_w, y1)        # right

        # Before the first drag there is no hole to leave, and the four-panel
        # split cannot cover the screen on its own — stretch one panel over it.
        canvas.coords(shades[0], 0, 0, win_w, win_h)
        state = {"x0": 0, "y0": 0, "dragging": False, "rect": None}

        def _corners(event):
            return (min(state["x0"], event.x), min(state["y0"], event.y),
                    max(state["x0"], event.x), max(state["y0"], event.y))

        def _on_press(event):
            state.update(x0=event.x, y0=event.y, dragging=True)

        def _on_move(event):
            if not state["dragging"]:
                return
            x0, y0, x1, y1 = _corners(event)
            canvas.coords(box, x0, y0, x1, y1)
            _shade(x0, y0, x1, y1)
            canvas.itemconfig(size_text, text=f"{int((x1 - x0) * scale)} × "
                                              f"{int((y1 - y0) * scale)}")
            canvas.coords(size_text, x0 + 6, y0 + 6 if y0 + 30 < win_h else y0 - 26)

        def _on_release(event):
            if not state["dragging"]:
                return
            state["dragging"] = False
            x0, y0, x1, y1 = _corners(event)
            state["rect"] = {
                "left": int(round(virt["left"] + x0 * scale)),
                "top": int(round(virt["top"] + y0 * scale)),
                "width": int(round((x1 - x0) * scale)),
                "height": int(round((y1 - y0) * scale)),
            }
            win.destroy()

        canvas.bind("<ButtonPress-1>", _on_press)
        canvas.bind("<B1-Motion>", _on_move)
        canvas.bind("<ButtonRelease-1>", _on_release)
        # A borderless topmost window has no close button, so cancelling must
        # not hinge on one binding landing: Escape from anywhere in the app,
        # and right-click on the overlay itself.
        cancel = lambda _e=None: win.destroy()
        for widget in (win, canvas):
            widget.bind("<Escape>", cancel)
            widget.bind("<Button-3>", cancel)
        win.bind_all("<Escape>", cancel)

        def _poll_escape():
            """Watch the physical Escape key, not just Tk's focused widget.

            A borderless topmost window can end up without keyboard focus — if
            that happens the key bindings never fire and the overlay would be
            unclosable, so ask Windows directly instead.
            """
            if not win.winfo_exists():
                return
            try:
                import ctypes
                if ctypes.windll.user32.GetAsyncKeyState(0x1B) & 0x8000:  # VK_ESCAPE
                    win.destroy()
                    return
            except Exception as e:
                print(f"[範囲選択警告] Escape 監視を停止: {e}")
                return
            win.after(60, _poll_escape)

        if os.name == "nt":
            win.after(60, _poll_escape)
        win.focus_force()
        canvas.focus_set()
        win.grab_set()
        try:
            self.root.wait_window(win)
        finally:
            try:
                win.unbind_all("<Escape>")
            except tk.TclError:
                pass

        rect = state["rect"]
        if not rect:
            self._log("範囲選択をキャンセルしました")
            self._update_region_label()
            return
        if rect["width"] < MIN_REGION or rect["height"] < MIN_REGION:
            messagebox.showwarning("範囲が小さすぎます",
                f"{MIN_REGION}×{MIN_REGION} ピクセル以上を選択してください。\n"
                f"（選択: {rect['width']}×{rect['height']}）")
            self._update_region_label()
            return

        self.CAPTURE_REGION = rect
        if not self._is_region_mode():
            values = list(self.combo_monitor["values"])
            if REGION_CHOICE in values:
                self.combo_monitor.current(values.index(REGION_CHOICE))
        self._save_settings()
        self._update_region_label()
        self._refresh_target_preview()
        self._log(f"キャプチャ範囲: {rect['width']}×{rect['height']} "
                  f"(x={rect['left']}, y={rect['top']})")

    def _capture_rect(self, sct):
        """The rectangle to grab — a chosen region, or the selected display."""
        if self._is_region_mode() and self.CAPTURE_REGION:
            return dict(self.CAPTURE_REGION)
        idx = min(max(self._recording_mon_idx, 0), len(sct.monitors) - 1)
        return dict(sct.monitors[idx])

    def _grab_image(self, sct, rect):
        """Grab a frame and shrink it if its long edge exceeds the limit."""
        if self._recording_window is not None:
            source = self.preview.latest_image
            if source is None:
                raise RuntimeError("会議ウィンドウの映像を取得できません")
            img = source.copy()
        else:
            shot = sct.grab(rect)
            img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        limit = self.CAPTURE_MAX_EDGE
        if limit and max(img.size) > limit:
            img.thumbnail((limit, limit), Image.LANCZOS)
        return img

    def _validate_region(self):
        """Reject a stale region — displays get unplugged and resolutions change."""
        if not (self._is_region_mode() and self.CAPTURE_REGION):
            return True
        region = self.CAPTURE_REGION
        with mss.MSS() as sct:
            virt = sct.monitors[0]
        inside = (region["left"] >= virt["left"]
                  and region["top"] >= virt["top"]
                  and region["left"] + region["width"] <= virt["left"] + virt["width"]
                  and region["top"] + region["height"] <= virt["top"] + virt["height"])
        if inside:
            return True
        return messagebox.askyesno(
            "範囲が画面外です",
            f"保存されている範囲 ({region['left']},{region['top']} "
            f"{region['width']}×{region['height']}) が現在の画面に収まりません。\n"
            "ディスプレイ構成が変わった可能性があります。\n\n"
            "このまま録画を開始しますか？（画面外は黒く記録されます）")

    # ------------------------------------------------------ Recordings browser

    def _recording_roots(self):
        """Folders that may hold recordings: project, default, and current output."""
        roots = {}
        for path in (BASE_DIR, getattr(self, "DEFAULT_OUTPUT_DIR", ""), self._output_root()):
            if path:
                roots.setdefault(os.path.normcase(os.path.abspath(path)), path)
        return list(roots.values())

    def _scan_recordings(self):
        """List recording folders under the output folders and their year folders.

        Scanned lazily when the window opens, not at startup — a few hundred
        meetings would otherwise slow every launch.
        """
        roots = self._recording_roots()
        for base in list(roots):
            try:
                for name in os.listdir(base):
                    path = os.path.join(base, name)
                    if os.path.isdir(path) and re.fullmatch(r"\d{6,8}", name):
                        roots.append(path)   # e.g. an IC-recorder import folder
            except OSError as e:
                print(f"[記録一覧警告] {e}")

        seen = set()
        rows = []
        for root in roots:
            try:
                names = sorted(os.listdir(root), reverse=True)
            except OSError:
                continue
            for name in names:
                path = os.path.join(root, name)
                if path in seen or not os.path.isdir(path):
                    continue
                if not any(os.path.exists(os.path.join(path, a))
                           for a in ("audio_main.mp3", "audio_main.wav")):
                    continue
                seen.add(path)
                meta = _read_metadata(path)
                images = sum(1 for f in os.listdir(path)
                             if f.lower().endswith((".jpg", ".jpeg", ".png")))
                meeting_name = meta.get("MEETING_NAME") or ""
                rows.append({
                    "path": path,
                    "name": meeting_name or name,
                    "meeting_name": meeting_name,
                    "start": meta.get("START_TIME_STR", ""),
                    "images": images,
                    "markers": len(_read_jsonl(os.path.join(path, "markers.jsonl"))),
                    "roles": bool(meta.get("ROLE_TRACKS")),
                    "report": bool(find_report_file(path, "md", meeting_name)),
                    "html": bool(find_report_file(path, "html", meeting_name)),
                    "final_html": os.path.exists(os.path.join(path, "transcription_final.html")),
                })
        rows.sort(key=lambda r: (r["start"] or "", r["path"]), reverse=True)
        return rows

    def _open_recordings_browser(self):
        if getattr(self, "_browser_win", None) is not None:
            try:
                self._browser_win.lift()
                return
            except tk.TclError:
                pass

        win = tk.Toplevel(self.root)
        self._browser_win = win
        win.title("GijirokuStudio - 記録一覧")
        win.geometry("900x520")
        win.transient(self.root)

        top = ttk.Frame(win, padding=(10, 8))
        top.pack(fill="x")
        ttk.Label(top, text="検索:").pack(side="left")
        var_q = tk.StringVar()
        entry_q = ttk.Entry(top, width=30, textvariable=var_q)
        entry_q.pack(side="left", padx=(6, 10))
        var_full = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="議事録の本文も検索", variable=var_full).pack(side="left")
        lbl_count = ttk.Label(top, text="", foreground="#6b7280")
        lbl_count.pack(side="right")

        cols = ("start", "name", "images", "markers", "roles", "report")
        tree = ttk.Treeview(win, columns=cols, show="headings", selectmode="browse")
        for col, text, width in (
                ("start", "開始時刻", 150), ("name", "会議名", 300),
                ("images", "画像", 60), ("markers", "⭐", 50),
                ("roles", "話者分離", 80), ("report", "議事録", 150)):
            tree.heading(col, text=text)
            tree.column(col, width=width, anchor="w")
        scroll = ttk.Scrollbar(win, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side="left", fill="both", expand=True, padx=(10, 0), pady=4)
        scroll.pack(side="left", fill="y", padx=(0, 10), pady=4)

        rows = []
        by_item = {}

        def _matches(row, query, full_text):
            if not query:
                return True
            low = query.lower()
            if low in row["name"].lower() or low in row["start"].lower():
                return True
            if not full_text:
                return False
            candidates = []
            md_report = find_report_file(row["path"], "md", row.get("meeting_name", ""))
            if md_report:
                candidates.append(md_report)
            for fname in ("transcription_final.txt", "transcription.txt"):
                path = os.path.join(row["path"], fname)
                if os.path.exists(path):
                    candidates.append(path)
            for path in candidates:
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        if low in f.read().lower():
                            return True
                except OSError:
                    pass
            return False

        def _refill(*_):
            query = var_q.get().strip()
            tree.delete(*tree.get_children())
            by_item.clear()
            shown = 0
            for row in rows:
                if not _matches(row, query, var_full.get()):
                    continue
                if row["report"]:
                    report = "議事録 md + html" if row["html"] else "議事録 md"
                elif row["final_html"]:
                    report = "補正済みHTML"
                else:
                    report = "未生成"
                item = tree.insert("", "end", values=(
                    row["start"] or "-", row["name"], row["images"],
                    row["markers"] or "", "✓" if row["roles"] else "",
                    report))
                by_item[item] = row
                shown += 1
            lbl_count.config(text=f"{shown} / {len(rows)} 件")

        def _reload():
            rows.clear()
            rows.extend(self._scan_recordings())
            _refill()

        def _selected():
            sel = tree.selection()
            return by_item.get(sel[0]) if sel else None

        def _open_folder():
            row = _selected()
            if row:
                os.startfile(row["path"])

        def _open_report(kind):
            row = _selected()
            if not row:
                return
            path = find_report_file(row["path"], kind, row.get("meeting_name", ""))
            if path:
                os.startfile(path)
            else:
                messagebox.showinfo("未生成",
                    f"議事録ファイル（.{kind}）がありません。先に後処理を実行してください。")

        def _open_final_html():
            row = _selected()
            if not row:
                return
            path = os.path.join(row["path"], "transcription_final.html")
            if os.path.exists(path):
                os.startfile(path)
            else:
                messagebox.showinfo("未生成",
                    "transcription_final.html がありません。\n"
                    "高速日本語/英語ASRで録音した記録に生成されます。")

        def _run_post():
            row = _selected()
            if not row:
                return
            win.destroy()
            self._browser_win = None
            self._run_recording_action(row["path"])

        bar = ttk.Frame(win, padding=(10, 8))
        bar.pack(side="bottom", fill="x")
        self._browser_recording_action = ttk.Button(bar, text=self._recording_action_text(in_list=True),
                                                    command=_run_post)
        self._browser_recording_action.pack(side="left", padx=(0, 6))
        for text, cmd in (("⚡ 補正済みHTML", _open_final_html),
                          ("📝 Markdown", lambda: _open_report("md")),
                          ("🌐 HTML", lambda: _open_report("html")),
                          ("📁 フォルダを開く", _open_folder),
                          ("🔄 再スキャン", _reload)):
            ttk.Button(bar, text=text, command=cmd).pack(side="left", padx=(0, 6))

        # Trace the variable rather than <KeyRelease> so paste, clear, and
        # programmatic edits all refresh the list.
        var_q.trace_add("write", _refill)
        var_full.trace_add("write", _refill)
        tree.bind("<Double-1>", lambda _e: _run_post())

        def _on_close():
            self._browser_win = None
            win.destroy()

        win.protocol("WM_DELETE_WINDOW", _on_close)
        _reload()

    def _open_server_settings(self):
        if self._post_running:
            messagebox.showinfo("実行中", "現在の処理が終わってから設定を変更してください。", parent=self.root)
            return
        dlg = tk.Toplevel(self.root)
        dlg.title("GijirokuStudio - 動作モード・サーバー接続")
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.grab_set()

        frame = ttk.Frame(dlg, padding=16)
        frame.pack(fill="both", expand=True)
        server_enabled = tk.BooleanVar(value=self.SERVER_LINK_ENABLED)
        server_url = tk.StringVar(value=self.SERVER_URL)
        upload_token = tk.StringVar(value=self.SERVER_UPLOAD_TOKEN)
        ttk.Radiobutton(frame, text="スタンドアローン（このPCで議事録を生成）", variable=server_enabled,
                        value=False).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 5))
        ttk.Radiobutton(frame, text="サーバー連携（録音を送って議事録を生成）", variable=server_enabled,
                        value=True).grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 10))
        ttk.Label(frame, text="サーバーのアドレス").grid(row=2, column=0, sticky="w", padx=(0, 10), pady=4)
        ttk.Entry(frame, textvariable=server_url, width=40).grid(row=2, column=1, sticky="ew", pady=4)
        ttk.Label(frame, text="送信用トークン").grid(row=3, column=0, sticky="w", padx=(0, 10), pady=4)
        ttk.Entry(frame, textvariable=upload_token, show="*", width=40).grid(row=3, column=1, sticky="ew", pady=4)
        ttk.Label(frame, text="送信用トークンはアプリを開いている間だけ保持します。").grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(0, 8))

        def _apply():
            enabled = server_enabled.get()
            url = server_url.get().strip()
            token = upload_token.get().strip()
            try:
                if enabled:
                    url = normalize_server_url(url)
                    token = validate_upload_token(token)
            except ServerClientError as exc:
                messagebox.showerror("サーバー接続設定", str(exc), parent=dlg)
                return
            previous = self.SERVER_LINK_ENABLED, self.SERVER_URL, self.SERVER_UPLOAD_TOKEN
            self.SERVER_LINK_ENABLED, self.SERVER_URL, self.SERVER_UPLOAD_TOKEN = enabled, url, token
            if not self._save_settings():
                self.SERVER_LINK_ENABLED, self.SERVER_URL, self.SERVER_UPLOAD_TOKEN = previous
                messagebox.showerror("設定の保存", "設定を保存できませんでした。", parent=dlg)
                return
            self.btn_postprocess.config(text=self._recording_action_text())
            self.btn_import_video.config(text=self._local_video_action_text())
            if self._browser_win is not None and self._browser_win.winfo_exists():
                self._browser_recording_action.config(text=self._recording_action_text(in_list=True))
            dlg.destroy()

        def _open_server_meetings():
            try:
                url = normalize_server_url(server_url.get().strip())
            except ServerClientError as exc:
                messagebox.showerror("サーバー接続設定", str(exc), parent=dlg)
                return
            webbrowser.open(f"{url}/meetings/")

        actions = ttk.Frame(frame)
        actions.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        ttk.Button(actions, text="🌐 議事録一覧を開く", command=_open_server_meetings).pack(side="left")
        ttk.Button(actions, text="保存", command=_apply).pack(side="right")
        ttk.Button(actions, text="キャンセル", command=dlg.destroy).pack(side="right", padx=(0, 6))

    def _open_network_settings(self):
        dlg = tk.Toplevel(self.root)
        dlg.title("GijirokuStudio - 通信・プロキシ設定")
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.grab_set()

        frame = ttk.Frame(dlg, padding=16)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)

        current = normalize_network_settings(getattr(self, "NETWORK_SETTINGS", None))
        ttk.Label(
            frame,
            text="このアプリおよび導入スクリプト内の通信に適用します。PC全体の設定は変更しません。",
            foreground="#6b7280",
            wraplength=460,
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))

        ttk.Label(frame, text="通信方式:").grid(row=1, column=0, sticky="w", padx=(0, 10), pady=4)
        mode_labels = [label for label, _ in NETWORK_MODES]
        mode_idx = next((i for i, (_, v) in enumerate(NETWORK_MODES) if v == current["mode"]), 0)
        combo_mode = ttk.Combobox(frame, width=36, state="readonly", values=mode_labels)
        combo_mode.grid(row=1, column=1, sticky="ew", pady=4)
        combo_mode.current(mode_idx)

        ttk.Label(frame, text="プロキシURL:").grid(row=2, column=0, sticky="w", padx=(0, 10), pady=4)
        var_url = tk.StringVar(value=current["url"])
        entry_url = ttk.Entry(frame, textvariable=var_url, width=42)
        entry_url.grid(row=2, column=1, sticky="ew", pady=4)
        ttk.Label(
            frame,
            text="※ 例: http://proxy.example:8080（認証情報は下の欄に分けて入力）",
            font=("BIZ UDゴシック", 8),
            foreground="#6b7280",
        ).grid(row=3, column=1, sticky="w", pady=(0, 4))

        ttk.Label(frame, text="プロキシ認証方式:").grid(row=4, column=0, sticky="w", padx=(0, 10), pady=4)
        auth_labels = [label for label, _ in NETWORK_AUTH_MODES]
        auth_idx = next(
            (i for i, (_, v) in enumerate(NETWORK_AUTH_MODES) if v == current.get("auth_type", "auto")),
            0,
        )
        combo_auth = ttk.Combobox(frame, width=36, state="readonly", values=auth_labels)
        combo_auth.grid(row=4, column=1, sticky="ew", pady=4)
        combo_auth.current(auth_idx)

        ttk.Label(frame, text="ユーザー名（任意）:").grid(row=5, column=0, sticky="w", padx=(0, 10), pady=4)
        var_user = tk.StringVar(value=current["username"])
        entry_user = ttk.Entry(frame, textvariable=var_user, width=42)
        entry_user.grid(row=5, column=1, sticky="ew", pady=4)

        ttk.Label(frame, text="パスワード（任意）:").grid(row=6, column=0, sticky="w", padx=(0, 10), pady=4)
        var_pass = tk.StringVar(value=current["password"])
        entry_pass = ttk.Entry(frame, textvariable=var_pass, show="*", width=42)
        entry_pass.grid(row=6, column=1, sticky="ew", pady=4)
        ttk.Label(
            frame,
            text="※ NTLM / 自動では空欄で現在のWindowsサインイン資格情報を使用（指定時は DOMAIN\\user 可）",
            font=("BIZ UDゴシック", 8),
            foreground="#6b7280",
        ).grid(row=7, column=1, sticky="w", pady=(0, 2))

        var_remember = tk.BooleanVar(value=bool(current["remember_credentials"]))
        chk_remember = ttk.Checkbutton(
            frame,
            text="認証情報をこのWindowsユーザー用に暗号化して保存",
            variable=var_remember,
        )
        chk_remember.grid(row=8, column=1, sticky="w", pady=(2, 8))

        ttk.Label(frame, text="プロキシを使わない宛先:").grid(row=9, column=0, sticky="w", padx=(0, 10), pady=4)
        var_noproxy = tk.StringVar(value=current["no_proxy"])
        entry_noproxy = ttk.Entry(frame, textvariable=var_noproxy, width=42)
        entry_noproxy.grid(row=9, column=1, sticky="ew", pady=4)
        ttk.Label(
            frame,
            text="※ カンマ区切り（localhost / 127.0.0.1 / ::1 は常に直結）",
            font=("BIZ UDゴシック", 8),
            foreground="#6b7280",
        ).grid(row=10, column=1, sticky="w", pady=(0, 6))

        ttk.Label(frame, text="カスタムCA証明書 (PEM・任意):").grid(row=11, column=0, sticky="w", padx=(0, 10), pady=4)
        ca_row = ttk.Frame(frame)
        ca_row.grid(row=11, column=1, sticky="ew", pady=4)
        ca_row.columnconfigure(0, weight=1)
        var_ca = tk.StringVar(value=current["ca_file"])
        entry_ca = ttk.Entry(ca_row, textvariable=var_ca)
        entry_ca.grid(row=0, column=0, sticky="ew")

        def _browse_ca():
            path = filedialog.askopenfilename(
                title="カスタムCA証明書（PEM）を選択",
                filetypes=[("CA証明書", "*.pem *.crt"), ("すべてのファイル", "*.*")],
                parent=dlg,
            )
            if path:
                var_ca.set(path)

        btn_ca = ttk.Button(ca_row, text="参照...", command=_browse_ca, width=8)
        btn_ca.grid(row=0, column=1, padx=(6, 0))
        ttk.Label(
            frame,
            text="※ TLS証明書検証を有効にしたまま、API・サーバー連携・モデル取得に使用します。",
            font=("BIZ UDゴシック", 8),
            foreground="#6b7280",
        ).grid(row=12, column=1, sticky="w", pady=(0, 8))

        lbl_test = ttk.Label(frame, text="", foreground="#374151", wraplength=460, justify="left")
        lbl_test.grid(row=13, column=0, columnspan=2, sticky="w", pady=(0, 8))

        manual_widgets = (entry_url, entry_user, entry_pass, chk_remember)
        testing = {"busy": False}

        def _update_fields(*_):
            mode_val = NETWORK_MODES[combo_mode.current()][1]
            is_manual = mode_val == "manual"
            is_direct = mode_val == "direct"
            state = "normal" if (is_manual and not testing["busy"]) else "disabled"
            for widget in manual_widgets:
                widget.config(state=state)
            combo_auth.config(state="disabled" if (is_direct or testing["busy"]) else "readonly")

        combo_mode.bind("<<ComboboxSelected>>", _update_fields)

        def _read_form():
            return validate_network_settings({
                "mode": NETWORK_MODES[combo_mode.current()][1],
                "auth_type": NETWORK_AUTH_MODES[combo_auth.current()][1],
                "url": var_url.get().strip(),
                "username": var_user.get(),
                "password": var_pass.get(),
                "remember_credentials": var_remember.get(),
                "no_proxy": var_noproxy.get().strip(),
                "ca_file": var_ca.get().strip(),
            })

        def _set_busy(busy):
            testing["busy"] = busy
            st = "disabled" if busy else "normal"
            combo_mode.config(state="disabled" if busy else "readonly")
            for w in (entry_noproxy, entry_ca, btn_ca, btn_test, btn_save):
                w.config(state=st)
            _update_fields()

        def _run_test():
            try:
                cfg = _read_form()
            except NetworkConfigError as exc:
                messagebox.showerror("通信・プロキシ設定", str(exc), parent=dlg)
                return
            _set_busy(True)
            lbl_test.config(text="接続テストを実行中...", foreground="#2563eb")
            result_q = queue.SimpleQueue()

            def _worker():
                try:
                    results = test_network_connectivity(cfg)
                    result_q.put(("ok", results))
                except Exception as exc:
                    result_q.put(("err", str(exc)))

            def _poll():
                if not dlg.winfo_exists():
                    return
                try:
                    kind, payload = result_q.get_nowait()
                except queue.Empty:
                    dlg.after(100, _poll)
                    return
                _set_busy(False)
                if kind == "err":
                    lbl_test.config(text=f"テストエラー: {payload}", foreground="#dc2626")
                    return
                all_ok = all(ok for _, _, ok, _ in payload)
                lines = [f"{'✓' if ok else '✖'} {name}: {detail}" for name, _, ok, detail in payload]
                lbl_test.config(
                    text="\n".join(lines),
                    foreground="#059669" if all_ok else "#dc2626",
                )

            threading.Thread(target=_worker, daemon=True).start()
            dlg.after(100, _poll)

        def _apply():
            try:
                cfg = _read_form()
            except NetworkConfigError as exc:
                messagebox.showerror("通信・プロキシ設定", str(exc), parent=dlg)
                return
            previous = self.NETWORK_SETTINGS
            try:
                applied = apply_network_settings(cfg)
            except NetworkConfigError as exc:
                messagebox.showerror("通信・プロキシ設定", str(exc), parent=dlg)
                return
            self.NETWORK_SETTINGS = applied
            if not self._save_settings():
                self.NETWORK_SETTINGS = previous
                apply_network_settings(previous)
                messagebox.showerror("設定の保存", "通信設定を保存できませんでした。", parent=dlg)
                return
            mode_label = dict((v, k) for k, v in NETWORK_MODES).get(applied["mode"], applied["mode"])
            self._log(f"通信設定を更新しました: {mode_label}")
            dlg.destroy()

        actions = ttk.Frame(frame)
        actions.grid(row=14, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        btn_test = ttk.Button(actions, text="接続テスト", command=_run_test)
        btn_test.pack(side="left")
        btn_save = ttk.Button(actions, text="保存", command=_apply)
        btn_save.pack(side="right")
        ttk.Button(actions, text="キャンセル", command=dlg.destroy).pack(side="right", padx=(0, 6))

        _update_fields()

    def _open_settings_dialog(self):
        dlg = tk.Toplevel(self.root)
        dlg.title("GijirokuStudio - 設定")
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.grab_set()

        frame = ttk.LabelFrame(dlg, text=" 詳細設定 ", padding=15)
        frame.pack(padx=15, pady=15)

        # dHash threshold
        ttk.Label(frame, text="差分感度（dHash閾値）:").grid(row=0, column=0, sticky="w", pady=4)
        var_dhash = tk.IntVar(value=self.DHASH_THRESHOLD)
        scale_dhash = tk.Scale(frame, from_=1, to=30, orient="horizontal",
            variable=var_dhash, length=220, showvalue=False)
        scale_dhash.grid(row=0, column=1, padx=(10, 4), pady=4)
        lbl_dhash = ttk.Label(frame, text=str(self.DHASH_THRESHOLD), width=4)
        lbl_dhash.grid(row=0, column=2, pady=4)
        var_dhash.trace_add("write", lambda *_: lbl_dhash.config(text=str(var_dhash.get())))

        # Audio gain
        ttk.Label(frame, text="音声ゲイン:").grid(row=1, column=0, sticky="w", pady=4)
        var_gain = tk.DoubleVar(value=self.AUDIO_GAIN)
        scale_gain = tk.Scale(frame, from_=1.0, to=5.0, resolution=0.1,
            orient="horizontal", variable=var_gain, length=220, showvalue=False)
        scale_gain.grid(row=1, column=1, padx=(10, 4), pady=4)
        lbl_gain = ttk.Label(frame, text=f"{self.AUDIO_GAIN:.1f}", width=4)
        lbl_gain.grid(row=1, column=2, pady=4)
        var_gain.trace_add("write", lambda *_: lbl_gain.config(text=f"{var_gain.get():.1f}"))

        # JPEG quality
        ttk.Label(frame, text="JPEG画質:").grid(row=2, column=0, sticky="w", pady=4)
        var_jpeg = tk.IntVar(value=self.JPEG_QUALITY)
        scale_jpeg = tk.Scale(frame, from_=50, to=100, orient="horizontal",
            variable=var_jpeg, length=220, showvalue=False)
        scale_jpeg.grid(row=2, column=1, padx=(10, 4), pady=4)
        lbl_jpeg = ttk.Label(frame, text=str(self.JPEG_QUALITY), width=4)
        lbl_jpeg.grid(row=2, column=2, pady=4)
        var_jpeg.trace_add("write", lambda *_: lbl_jpeg.config(text=str(var_jpeg.get())))

        # Capture long-edge limit
        ttk.Label(frame, text="画像の長辺上限:").grid(row=3, column=0, sticky="w", pady=4)
        var_edge = tk.IntVar(value=self.CAPTURE_MAX_EDGE)
        scale_edge = tk.Scale(frame, from_=0, to=3840, resolution=160,
            orient="horizontal", variable=var_edge, length=220, showvalue=False)
        scale_edge.grid(row=3, column=1, padx=(10, 4), pady=4)
        lbl_edge = ttk.Label(frame, text=str(self.CAPTURE_MAX_EDGE), width=5)
        lbl_edge.grid(row=3, column=2, pady=4)
        var_edge.trace_add("write", lambda *_: lbl_edge.config(
            text=(str(var_edge.get()) if var_edge.get() else "無制限")))
        ttk.Label(frame, text="※ 0 で無効。超えた場合だけ縮小します",
            font=("BIZ UDゴシック", 8), foreground="#6b7280").grid(
            row=4, column=0, columnspan=3, sticky="w")

        # Slide OCR
        var_ocr = tk.BooleanVar(value=self.OCR_ENABLED)
        ttk.Checkbutton(frame, text="スライドOCR（後処理で画像から文字を抽出）",
            variable=var_ocr).grid(row=5, column=0, columnspan=3, sticky="w",
                                   pady=(8, 0))
        ttk.Label(frame, text="※ Windows の日本語OCR言語パックが必要です",
            font=("BIZ UDゴシック", 8), foreground="#6b7280").grid(
            row=6, column=0, columnspan=3, sticky="w")

        ttk.Label(frame, text="リアルタイムASR:").grid(
            row=7, column=0, sticky="w", pady=(10, 4))
        current_rt = next((i for i, (_, v) in enumerate(REALTIME_BACKENDS)
                           if v == self.REALTIME_BACKEND), 0)
        combo_rt = ttk.Combobox(frame, width=32, state="readonly",
            values=[label for label, _ in REALTIME_BACKENDS])
        combo_rt.grid(row=7, column=1, columnspan=2, padx=(10, 0), pady=(10, 4))
        combo_rt.current(current_rt)
        rt_notes = ttk.Frame(frame)
        rt_notes.grid(row=8, column=0, columnspan=3, sticky="w")
        ttk.Label(rt_notes, text="※ 高速版の初回導入: python src/setup_fast_asr.py",
            font=("BIZ UDゴシック", 8), foreground="#6b7280").pack(anchor="w")
        var_haas = tk.BooleanVar(value=self.HAAS_REFINE)
        ttk.Checkbutton(rt_notes, text="日本語の清書（確定後の補正）に高精度なHaasを使う",
            variable=var_haas).pack(anchor="w")
        ttk.Label(rt_notes,
            text="※ ReazonSpeech選択時のみ。Haas選択時は確定字幕のみ高精度に認識（導入: setup_speech_cpp.py / setup_haas_asr.py）",
            font=("BIZ UDゴシック", 8), foreground="#6b7280").pack(anchor="w")

        ttk.Label(frame, text="後処理ASR:").grid(
            row=9, column=0, sticky="w", pady=(10, 4))
        current_post = next((i for i, (_, v) in enumerate(POSTPROCESS_BACKENDS)
                             if v == self.POSTPROCESS_BACKEND), 1)
        combo_post = ttk.Combobox(frame, width=32, state="readonly",
            values=[label for label, _ in POSTPROCESS_BACKENDS])
        combo_post.grid(row=9, column=1, columnspan=2, padx=(10, 0), pady=(10, 4))
        combo_post.current(current_post)

        ttk.Label(frame, text="Haas認識スタイル:").grid(
            row=10, column=0, sticky="w", pady=4)
        current_haas_mode = next((i for i, (_, v) in enumerate(HAAS_MODES)
                                  if v == self.HAAS_MODE), 0)
        combo_haas_mode = ttk.Combobox(frame, width=32, state="readonly",
            values=[label for label, _ in HAAS_MODES])
        combo_haas_mode.grid(row=10, column=1, columnspan=2, padx=(10, 0), pady=4)
        combo_haas_mode.current(current_haas_mode)

        ttk.Label(frame, text="Haas実行デバイス:").grid(
            row=11, column=0, sticky="w", pady=4)
        current_haas_dev = next((i for i, (_, v) in enumerate(HAAS_DEVICES)
                                 if v == self.HAAS_DEVICE), 0)
        combo_haas_dev = ttk.Combobox(frame, width=32, state="readonly",
            values=[label for label, _ in HAAS_DEVICES])
        combo_haas_dev.grid(row=11, column=1, columnspan=2, padx=(10, 0), pady=4)
        combo_haas_dev.current(current_haas_dev)

        lbl_haas_status = ttk.Label(
            frame, text=describe_haas_runtime(MODELS_DIR, self.HAAS_DEVICE),
            font=("BIZ UDゴシック", 8), foreground="#0f766e", wraplength=440)
        lbl_haas_status.grid(row=12, column=0, columnspan=3, sticky="w", pady=(0, 4))

        def _refresh_haas_status(_event=None):
            dev = HAAS_DEVICES[combo_haas_dev.current()][1]
            lbl_haas_status.config(text=describe_haas_runtime(MODELS_DIR, dev))

        combo_haas_dev.bind("<<ComboboxSelected>>", _refresh_haas_status)

        ttk.Label(frame, text="Whisper 実行デバイス:").grid(
            row=13, column=0, sticky="w", pady=4)
        device_var = tk.StringVar(value=self.WHISPER_DEVICE)
        ttk.Combobox(frame, width=32, state="readonly", textvariable=device_var,
                     values=("cpu", "cuda")).grid(
                         row=13, column=1, columnspan=2, padx=(10, 0), pady=4)

        translation_frame = ttk.LabelFrame(dlg, text=" 英語 → 日本語の字幕翻訳 ", padding=10)
        translation_frame.pack(padx=15, pady=(0, 10), fill="x")
        ttk.Label(translation_frame, text="翻訳モデル:").grid(row=1, column=0, sticky="w", pady=4)
        combo_translation = ttk.Combobox(translation_frame, width=32, state="readonly",
                                        values=[x[0] for x in TRANSLATION_MODELS])
        combo_translation.grid(row=1, column=1, padx=(10, 0), pady=4)
        combo_translation.current(next((i for i, x in enumerate(TRANSLATION_MODELS)
                                        if x[1] == self.TRANSLATION_MODEL), 0))
        ttk.Label(translation_frame, text="翻訳はメイン画面のチェックでON/OFF。モデル変更は次の録音から。",
                  font=("BIZ UDゴシック", 8), foreground="#6b7280").grid(
                      row=2, column=0, columnspan=2, sticky="w")

        # AI summary
        sum_frame = ttk.LabelFrame(dlg, text=" AI要約（後処理） ", padding=15)
        sum_frame.pack(padx=15, pady=(0, 10), fill="x")

        ttk.Label(sum_frame, text="プロバイダ:").grid(row=0, column=0, sticky="w", pady=4)
        current = next((i for i, (_, v) in enumerate(SUMMARY_PROVIDERS)
                        if v == self.SUMMARY_PROVIDER), 0)
        combo_prov = ttk.Combobox(sum_frame, width=34, state="readonly",
            values=[label for label, _ in SUMMARY_PROVIDERS])
        combo_prov.grid(row=0, column=1, padx=(10, 0), pady=4)
        combo_prov.current(current)

        ttk.Label(sum_frame, text="モデル:").grid(row=1, column=0, sticky="w", pady=4)
        entry_model = ttk.Entry(sum_frame, width=36)
        entry_model.grid(row=1, column=1, padx=(10, 0), pady=4)
        entry_model.insert(0, self.SUMMARY_MODEL)

        ttk.Label(sum_frame,
            text="※ 空欄で既定（Claude: claude-opus-5 / Ollama: qwen3）\n"
                 "※ Claude API を選ぶと文字起こしが外部に送信されます",
            font=("BIZ UDゴシック", 8), foreground="#b45309",
            justify="left").grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))

        # Buttons
        btn_frame = ttk.Frame(dlg)
        btn_frame.pack(padx=15, pady=(0, 15))

        def _ok():
            old_backend = self.REALTIME_BACKEND
            old_haas = self.HAAS_REFINE
            old_haas_mode = self.HAAS_MODE
            old_haas_device = self.HAAS_DEVICE
            self.DHASH_THRESHOLD = var_dhash.get()
            self.AUDIO_GAIN = var_gain.get()
            self.JPEG_QUALITY = var_jpeg.get()
            self.CAPTURE_MAX_EDGE = var_edge.get()
            self.OCR_ENABLED = var_ocr.get()
            self.REALTIME_BACKEND = REALTIME_BACKENDS[combo_rt.current()][1]
            self.POSTPROCESS_BACKEND = POSTPROCESS_BACKENDS[combo_post.current()][1]
            self.HAAS_REFINE = var_haas.get()
            self.HAAS_MODE = HAAS_MODES[combo_haas_mode.current()][1]
            self.HAAS_DEVICE = HAAS_DEVICES[combo_haas_dev.current()][1]
            self.TRANSLATION_MODEL = TRANSLATION_MODELS[combo_translation.current()][1]
            device_changed = self.WHISPER_DEVICE != device_var.get()
            if device_changed:
                self.WHISPER_DEVICE = device_var.get()
                self.WHISPER_COMPUTE = "float16" if self.WHISPER_DEVICE == "cuda" else "int8"
            if (self.REALTIME_BACKEND == "haas_ja"
                    and (old_backend != "haas_ja"
                         or self.REALTIME_CAPTION_MODE == "partial_only")):
                self.REALTIME_CAPTION_MODE = "final_only"
                if hasattr(self, "combo_caption"):
                    idx = next(i for i, (_, m) in enumerate(CAPTION_MODES)
                               if m == "final_only")
                    self.combo_caption.current(idx)
            if (old_backend != self.REALTIME_BACKEND or device_changed
                    or old_haas != self.HAAS_REFINE
                    or old_haas_mode != self.HAAS_MODE
                    or old_haas_device != self.HAAS_DEVICE):
                self._preloaded_transcriber = None
            self.SUMMARY_PROVIDER = SUMMARY_PROVIDERS[combo_prov.current()][1]
            self.SUMMARY_MODEL = entry_model.get().strip()
            self._save_settings()
            self._log(f"設定更新: dHash={self.DHASH_THRESHOLD}, ゲイン={self.AUDIO_GAIN:.1f}, "
                      f"JPEG={self.JPEG_QUALITY}, OCR={'有効' if self.OCR_ENABLED else '無効'}, "
                      f"リアルタイムASR={self.REALTIME_BACKEND}, "
                      f"後処理ASR={self.POSTPROCESS_BACKEND}, 要約={self.SUMMARY_PROVIDER}")
            dlg.destroy()

        def _cancel():
            dlg.destroy()

        tk.Button(btn_frame, text="  OK  ", command=_ok,
            font=("BIZ UDゴシック", 10)).pack(side="left", padx=8)
        tk.Button(btn_frame, text="キャンセル", command=_cancel,
            font=("BIZ UDゴシック", 10)).pack(side="left", padx=8)

        dlg.protocol("WM_DELETE_WINDOW", _cancel)

        # Center dialog on parent
        dlg.update_idletasks()
        x = self.root.winfo_x() + (self.root.winfo_width() - dlg.winfo_width()) // 2
        y = self.root.winfo_y() + (self.root.winfo_height() - dlg.winfo_height()) // 2
        dlg.geometry(f"+{x}+{y}")

    def _open_glossary_dialog(self):
        """Modal editor for glossary.csv (proper nouns, readings, aliases)."""
        dlg = tk.Toplevel(self.root)
        dlg.title("用語辞書（固有名詞・読み）の編集")
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.minsize(640, 440)

        note = ttk.Label(
            dlg,
            text="※ 表記と読みを登録すると Haas (speech.cpp) の推論時カスタム語彙と認識後置換の両方に反映されます（次の録音・後処理から有効）。",
            font=("BIZ UDゴシック", 8), foreground="#4b5563", wraplength=600,
        )
        note.pack(anchor="w", padx=14, pady=(10, 6))

        table_frame = ttk.Frame(dlg)
        table_frame.pack(fill="both", expand=True, padx=14, pady=(0, 8))
        cols = ("form", "reading", "aliases")
        tree = ttk.Treeview(table_frame, columns=cols, show="headings", selectmode="browse")
        tree.heading("form", text="表記（正規形）")
        tree.heading("reading", text="読み（カタカナ等）")
        tree.heading("aliases", text="別表記・誤認識パターン（カンマ区切り）")
        tree.column("form", width=180)
        tree.column("reading", width=160)
        tree.column("aliases", width=260)
        scroll = ttk.Scrollbar(table_frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        for term in load_glossary():
            tree.insert("", tk.END, values=(
                term.get("form", ""),
                term.get("reading", ""),
                ", ".join(term.get("aliases", [])),
            ))

        form_frame = ttk.LabelFrame(dlg, text=" 項目の追加・編集 ", padding=8)
        form_frame.pack(fill="x", padx=14, pady=(0, 8))
        var_form = tk.StringVar()
        var_reading = tk.StringVar()
        var_aliases = tk.StringVar()

        ttk.Label(form_frame, text="表記:").grid(row=0, column=0, sticky="w", pady=2)
        entry_form = ttk.Entry(form_frame, textvariable=var_form, width=22)
        entry_form.grid(row=0, column=1, sticky="ew", padx=(4, 10), pady=2)
        ttk.Label(form_frame, text="読み:").grid(row=0, column=2, sticky="w", pady=2)
        ttk.Entry(form_frame, textvariable=var_reading, width=22).grid(
            row=0, column=3, sticky="ew", padx=(4, 0), pady=2)
        ttk.Label(form_frame, text="別表記:").grid(row=1, column=0, sticky="w", pady=2)
        ttk.Entry(form_frame, textvariable=var_aliases).grid(
            row=1, column=1, columnspan=3, sticky="ew", padx=(4, 0), pady=2)
        form_frame.columnconfigure(1, weight=1)
        form_frame.columnconfigure(3, weight=1)

        def _on_select(_event=None):
            sel = tree.selection()
            if not sel:
                return
            vals = tree.item(sel[0], "values")
            var_form.set(vals[0] if len(vals) > 0 else "")
            var_reading.set(vals[1] if len(vals) > 1 else "")
            var_aliases.set(vals[2] if len(vals) > 2 else "")

        tree.bind("<<TreeviewSelect>>", _on_select)

        def _parse_aliases(raw):
            return [a.strip() for a in re.split(r"[,、]", raw or "") if a.strip()]

        def _upsert():
            form = var_form.get().strip()
            if not form:
                messagebox.showwarning("用語辞書", "表記（正規形）を入力してください。", parent=dlg)
                entry_form.focus_set()
                return
            reading = var_reading.get().strip()
            aliases_str = ", ".join(_parse_aliases(var_aliases.get()))
            existing = next(
                (iid for iid in tree.get_children()
                 if tree.item(iid, "values")[0] == form),
                None,
            )
            sel = tree.selection()
            target = existing or (sel[0] if sel and tree.item(sel[0], "values")[0] == form else None)
            if target is not None:
                tree.item(target, values=(form, reading, aliases_str))
                tree.selection_set(target)
            else:
                iid = tree.insert("", tk.END, values=(form, reading, aliases_str))
                tree.selection_set(iid)
                tree.see(iid)
            var_form.set("")
            var_reading.set("")
            var_aliases.set("")

        def _delete():
            for iid in tree.selection():
                tree.delete(iid)

        def _open_csv():
            if not os.path.exists(GLOSSARY_PATH):
                save_glossary(load_glossary())
            try:
                os.startfile(GLOSSARY_PATH)
            except Exception as exc:
                messagebox.showerror("用語辞書", f"CSVを開けませんでした: {exc}", parent=dlg)

        edit_btns = ttk.Frame(form_frame)
        edit_btns.grid(row=2, column=0, columnspan=4, sticky="w", pady=(6, 0))
        ttk.Button(edit_btns, text="追加 / 更新", command=_upsert).pack(side="left")
        ttk.Button(edit_btns, text="選択行を削除", command=_delete).pack(side="left", padx=(6, 0))
        ttk.Button(edit_btns, text="glossary.csv を直接開く", command=_open_csv).pack(
            side="left", padx=(12, 0))

        def _save():
            items = []
            for iid in tree.get_children():
                vals = tree.item(iid, "values")
                form = (vals[0] if len(vals) > 0 else "").strip()
                if not form:
                    continue
                items.append({
                    "form": form,
                    "reading": (vals[1] if len(vals) > 1 else "").strip(),
                    "aliases": _parse_aliases(vals[2] if len(vals) > 2 else ""),
                })
            try:
                saved = save_glossary(items)
            except Exception as exc:
                messagebox.showerror("用語辞書", f"保存に失敗しました: {exc}", parent=dlg)
                return
            self._preloaded_transcriber = None
            self._log(f"用語辞書を保存しました（{len(saved)}件）")
            dlg.destroy()

        btn_row = ttk.Frame(dlg)
        btn_row.pack(padx=14, pady=(0, 12))
        tk.Button(btn_row, text="  保存  ", command=_save,
                  font=("BIZ UDゴシック", 10)).pack(side="left", padx=8)
        tk.Button(btn_row, text="キャンセル", command=dlg.destroy,
                  font=("BIZ UDゴシック", 10)).pack(side="left", padx=8)

        dlg.update_idletasks()
        x = self.root.winfo_x() + max(0, (self.root.winfo_width() - dlg.winfo_width()) // 2)
        y = self.root.winfo_y() + max(0, (self.root.winfo_height() - dlg.winfo_height()) // 2)
        dlg.geometry(f"+{x}+{y}")

    def _reset_settings(self):
        self.DHASH_THRESHOLD = 10
        self.AUDIO_GAIN = 1.0
        self.JPEG_QUALITY = 85
        self._save_settings()
        self._log("設定をデフォルトにリセットしました")

    def _set_transcript_enabled(self, on):
        self._transcript_active = bool(on)
        p = getattr(self, "_palette", get_palette("light"))
        bg = p["transcript_on"] if on else p["transcript_off"]
        for area in (self.transcript_area, self.translation_area):
            area.config(state="disabled", background=bg, foreground=p["fg"])

    def _apply_ui_theme(self, theme, *, save=True):
        theme = "dark" if str(theme).lower() == "dark" else "light"
        self.UI_THEME = theme
        p = apply_ttk_theme(self.root, theme)
        self._palette = p
        if getattr(self, "btn_theme", None) is not None:
            self.btn_theme.config(text="🌙 ダーク" if theme == "light" else "☀ ライト")
        if getattr(self, "_header_sep", None) is not None:
            self._header_sep.config(bg=p["border"])
        if getattr(self, "listbox_audio", None) is not None:
            self.listbox_audio.config(
                bg=p["input_bg"], fg=p["fg"],
                selectbackground=p["select_bg"], selectforeground=p["select_fg"],
                highlightbackground=p["border"], highlightcolor=p["accent"],
            )
        if getattr(self, "level_canvas", None) is not None:
            self.level_canvas.config(bg=p["meter_bg"], highlightbackground=p["meter_border"])
        if getattr(self, "log_area", None) is not None:
            self.log_area.config(bg=p["log_bg"], fg=p["log_fg"], insertbackground=p["log_fg"])
        if getattr(self, "transcript_area", None) is not None:
            self._set_transcript_enabled(getattr(self, "_transcript_active", False))
            self._configure_transcript_tags()
        if getattr(self, "is_recording", False):
            self._set_status_badge(self.label_status.cget("text"), "recording")
        elif getattr(self, "_post_running", False):
            self._set_status_badge(self.label_status.cget("text"), "busy")
        else:
            self._set_status_badge("● 待機中", "idle")
        self._refresh_action_button_styles()
        if save:
            self._save_settings()

    def _toggle_ui_theme(self):
        next_theme = "dark" if self.UI_THEME == "light" else "light"
        self._apply_ui_theme(next_theme, save=True)
        self._log("テーマを切り替えました: " + ("ダーク" if next_theme == "dark" else "ライト"))

    def _refresh_action_button_styles(self):
        p = getattr(self, "_palette", get_palette("light"))
        rec_bg, rec_hv = (p["danger"], p["danger_hover"]) if getattr(self, "is_recording", False) else (p["success"], p["success_hover"])
        pairs = (
            ("btn_toggle", rec_bg, rec_hv),
            ("btn_manual_snap", p["indigo"], p["indigo_hover"]),
            ("btn_marker", p["warning"], p["warning_hover"]),
            ("btn_postprocess", p["sky"], p["sky_hover"]),
            ("btn_import_video", p["violet"], p["violet_hover"]),
            ("btn_cancel_post", p["danger"], p["danger_hover"]),
        )
        for attr, bg, hv in pairs:
            btn = getattr(self, attr, None)
            if btn is not None:
                style_flat_button(btn, bg, hv, "#ffffff", p["btn_disabled_bg"], p["btn_disabled_fg"])

    def _configure_transcript_tags(self):
        p = getattr(self, "_palette", get_palette("light"))
        sz = getattr(self, "TRANSCRIPT_FONT_SIZE", 10)
        ta = self.transcript_area
        ta.config(font=("BIZ UDゴシック", sz), foreground=p["fg"], insertbackground=p["fg"])
        ta.tag_config("ts", foreground=p["ts_fg"], font=("Consolas", max(8, sz - 1)))
        ta.tag_config("speaker_self", foreground=p["self_fg"], background=p["self_bg"],
                      font=("BIZ UDゴシック", max(8, sz - 1), "bold"))
        ta.tag_config("speaker_other", foreground=p["other_fg"], background=p["other_bg"],
                      font=("BIZ UDゴシック", max(8, sz - 1), "bold"))
        ta.tag_config("body", foreground=p["fg"], font=("BIZ UDゴシック", sz))
        ta.tag_config("partial_stable", foreground=p["partial_stable"],
                      font=("BIZ UDゴシック", sz, "bold"))
        ta.tag_config("partial_variable", foreground=p["partial_var"],
                      font=("BIZ UDゴシック", sz))
        ta.tag_config("refine", foreground=p["refine_fg"], font=("BIZ UDゴシック", sz))
        ta.tag_config("search_hit", background=p["search_bg"], foreground=p["search_fg"])
        tr = self.translation_area
        tr.config(font=("BIZ UDゴシック", sz), foreground=p["fg"], insertbackground=p["fg"])
        tr.tag_config("pending", foreground=p["fg_muted"])
        tr.tag_config("translated", foreground=p["other_fg"])
        tr.tag_config("unavailable", foreground=p["warning"])

    def _toggle_log_drawer(self):
        self._log_expanded = not self._log_expanded
        if self._log_expanded:
            self._log_body.pack(fill="both", expand=True)
        else:
            self._log_body.pack_forget()
        self._update_log_drawer_label()

    def _update_log_drawer_label(self):
        btn = getattr(self, "btn_log_toggle", None)
        if btn is not None:
            arrow = "▾" if self._log_expanded else "▸"
            btn.config(text=f"{arrow} 動作ログ（{self._log_count}件）")

    def _adjust_transcript_font(self, delta):
        self.TRANSCRIPT_FONT_SIZE = max(8, min(18, self.TRANSCRIPT_FONT_SIZE + delta))
        self._configure_transcript_tags()
        self._save_settings()

    def _copy_transcript(self):
        text = self.transcript_area.get("1.0", tk.END).strip()
        if not text:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        btn = getattr(self, "btn_copy_transcript", None)
        if btn is not None:
            btn.config(text="✓ コピー済")
            self.root.after(1500, lambda: btn.winfo_exists() and btn.config(text="📋 コピー"))

    def _apply_transcript_search(self):
        ta = getattr(self, "transcript_area", None)
        if ta is None:
            return
        ta.tag_remove("search_hit", "1.0", tk.END)
        query = (self._tr_search_var.get() if hasattr(self, "_tr_search_var") else "").strip()
        lbl = getattr(self, "label_tr_search_count", None)
        if not query:
            if lbl is not None:
                lbl.config(text="")
            return
        count = 0
        start = "1.0"
        first_pos = None
        while True:
            pos = ta.search(query, start, stopindex=tk.END, nocase=True)
            if not pos:
                break
            end = f"{pos}+{len(query)}c"
            ta.tag_add("search_hit", pos, end)
            if first_pos is None:
                first_pos = pos
            count += 1
            start = end
        if first_pos is not None:
            ta.see(first_pos)
        if lbl is not None:
            lbl.config(text=f"{count}件")

    def _reset_transcript_panes(self):
        """Clear previous meeting captions before starting a new recording."""
        self._transcript_row_counter = 0
        for area in (self.transcript_area, self.translation_area):
            area.config(state="normal")
            area.delete("1.0", tk.END)
            area.config(state="disabled")
        if hasattr(self, "label_tr_search_count"):
            self.label_tr_search_count.config(text="")

    # -------------------------------------------------------- Language segment log

    def _write_language_event(self, lang, label):
        if not self._recording_dir:
            return
        elapsed = time.time() - self._record_start
        path = os.path.join(self._recording_dir, "language_segments.jsonl")
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps({
                    "elapsed": round(elapsed, 3),
                    "lang": lang,
                    "label": label
                }, ensure_ascii=False) + "\n")
        except Exception as e:
            print(f"[言語セグメント書き込み警告] {e}")

    def _start_hotkey(self):
        """Register marker and capture-switch hotkeys for the duration of recording."""
        self._stop_hotkey()
        if self.MARKER_HOTKEY:
            self._hotkey = _GlobalHotkey(self.MARKER_HOTKEY, self._add_marker,
                                         log=lambda m: self.root.after(0, self._log, m))
            if self._hotkey.start():
                self._log(f"マーカーのホットキー: {self.MARKER_HOTKEY}（他アプリ使用中でも有効）")
        if self.SHARE_SWITCH_HOTKEY:
            self._share_hotkey = _GlobalHotkey(
                self.SHARE_SWITCH_HOTKEY,
                lambda: self.root.after(0, self._toggle_share_source),
                log=lambda m: self.root.after(0, self._log, m),
            )
            if self._share_hotkey.start():
                self._log(f"前面ウィンドウ切替ホットキー: {self.SHARE_SWITCH_HOTKEY}（どのアプリでも有効）")

    def _stop_hotkey(self):
        if self._hotkey is not None:
            self._hotkey.stop()
            self._hotkey = None
        if getattr(self, "_share_hotkey", None) is not None:
            self._share_hotkey.stop()
            self._share_hotkey = None

    def _on_share_follow_toggle(self):
        self.SHARE_FOLLOW_ENABLED = self._share_follow_var.get()
        self._save_settings()
        self._log("画面共有の自動追従: " + ("ON" if self.SHARE_FOLLOW_ENABLED else "OFF"))
        if (not self.SHARE_FOLLOW_ENABLED and self.is_recording
                and not self._share_manual_override
                and self._capture_base_source is not None):
            self._set_capture_source(self._capture_base_source, reason="自動追従OFFで元の対象に復帰")

    @staticmethod
    def _share_source_name(source):
        if not source:
            return ""
        kind, value = source
        if kind == "window":
            return f"ウィンドウ「{value[0]}」"
        return f"画面 {value['width']}×{value['height']} (x={value['left']}, y={value['top']})"

    def _set_capture_source(self, source, *, reason=""):
        if source is None or source == self._capture_active_source:
            return
        self._capture_active_source = source
        kind, value = source
        if kind == "window":
            self._recording_window = value
            self._recording_rect = None
            if hasattr(self, "preview"):
                self.preview.start_window(*value)
                self.preview.stop_button.configure(state="disabled")
        else:
            self._recording_window = None
            self._recording_rect = dict(value)
            if hasattr(self, "preview"):
                label = f"{reason}: {self._share_source_name(source)}" if reason else self._share_source_name(source)
                self.preview.show_monitor(value, label=label)
        prefix = f"{reason} → " if reason else "キャプチャ切替 → "
        self._log(f"{prefix}{self._share_source_name(source)}")

    def _start_share_follow(self):
        self._stop_share_follow()
        self._share_manual_override = False
        if self._recording_window is not None:
            self._capture_base_source = ("window", self._recording_window)
        elif self._recording_rect is not None:
            self._capture_base_source = ("monitor", dict(self._recording_rect))
        else:
            self._capture_base_source = None
        self._capture_active_source = self._capture_base_source
        self._share_follow_timer = self.root.after(1000, self._tick_share_follow)

    def _stop_share_follow(self):
        if getattr(self, "_share_follow_timer", None) is not None:
            try:
                self.root.after_cancel(self._share_follow_timer)
            except Exception:
                pass
            self._share_follow_timer = None
        self._share_manual_override = False
        self._capture_base_source = None
        self._capture_active_source = None

    def _tick_share_follow(self):
        self._share_follow_timer = None
        if not self.is_recording:
            return
        try:
            if self.SHARE_FOLLOW_ENABLED and not self._share_manual_override:
                detected = detect_share_source()
                if detected is not None:
                    self._set_capture_source(detected, reason="画面共有を検知")
                elif self._capture_base_source is not None and self._capture_active_source != self._capture_base_source:
                    self._set_capture_source(self._capture_base_source, reason="画面共有終了・元の対象に復帰")
        except Exception as exc:
            print(f"[共有追従警告] {exc}")
        if self.is_recording:
            self._share_follow_timer = self.root.after(1000, self._tick_share_follow)

    def _toggle_share_source(self):
        """Toggle capture between the active foreground window and the original target."""
        if not self.is_recording:
            return
        if self._share_manual_override:
            self._share_manual_override = False
            if hasattr(self, "btn_switch_target"):
                self.btn_switch_target.config(text="🔀 前面へ切替")
            if self._capture_base_source is not None:
                self._set_capture_source(self._capture_base_source, reason="元のキャプチャ対象に復帰")
            return
        fg = active_foreground_target()
        if fg is not None and fg != self._capture_active_source:
            self._share_manual_override = True
            if hasattr(self, "btn_switch_target"):
                self.btn_switch_target.config(text="↩ 元の対象へ戻す")
            self._set_capture_source(fg, reason="前面ウィンドウへ手動切替")
        elif self._capture_base_source is not None and self._capture_active_source != self._capture_base_source:
            self._set_capture_source(self._capture_base_source, reason="元のキャプチャ対象に復帰")
        else:
            self._log("切替先の前面ウィンドウが見つかりません（資料ウィンドウをアクティブにして再実行してください）")

    def _add_marker(self, label=None):
        """Bookmark the current moment. Callable from the UI or the hotkey thread."""
        if not self.is_recording or not self._recording_dir:
            return
        elapsed = time.time() - self._record_start
        entry = {
            "elapsed": round(elapsed, 3),
            "epoch": round(time.time(), 3),
            "label": label or "重要",
        }
        try:
            with self._marker_lock:
                path = os.path.join(self._recording_dir, "markers.jsonl")
                with open(path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
                self._marker_count += 1
            count = self._marker_count
        except Exception as e:
            self.root.after(0, self._log, f"[マーカー書き込み警告] {e}")
            return
        m, s = divmod(int(elapsed), 60)
        # May arrive from the hotkey thread, so touch the UI via after().
        self.root.after(0, self._log,
                        f"⭐ マーカー {count}: [{m:02d}:{s:02d}] {entry['label']}")

    def _write_snapshot_log(self, fname, snap_type, diff):
        if not self._recording_dir:
            return
        elapsed = time.time() - self._record_start
        epoch = time.time()
        path = os.path.join(self._recording_dir, "snapshots.jsonl")
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps({
                    "file": fname,
                    "epoch": round(epoch, 3),
                    "elapsed": round(elapsed, 3),
                    "type": snap_type,
                    "diff": int(diff) if diff is not None else None,
                }, ensure_ascii=False) + "\n")
        except Exception as e:
            # A dropped line means the image never reaches the report, so this
            # has to be visible in the app — a console print is not.
            self.root.after(0, self._log, f"[スナップショット記録エラー] {fname}: {e}")

    # ------------------------------------------------------------ Logging

    def _manual_snapshot(self):
        if not self.is_recording or self._recording_dir is None:
            return
        try:
            with mss.MSS() as sct:
                img = self._grab_image(sct, self._recording_rect or
                                       self._capture_rect(sct))
            now = datetime.datetime.now()
            ts = now.strftime('%H%M%S')
            ms = f"{now.microsecond // 1000:03d}"
            fname = f"manual_{ts}_{ms}.jpg"
            img.save(os.path.join(self._recording_dir, fname), "JPEG", quality=self.JPEG_QUALITY)
            self.root.after(0, self.preview.flash_snapshot)
            self._log(f"手動キャプチャ -> {fname}")
            self._write_snapshot_log(fname, "manual", None)
        except Exception as e:
            self._log(f"[手動キャプチャエラー] {e}")

    def _log(self, text):
        self.log_area.config(state="normal")
        self.log_area.insert(tk.END,
            f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {text}\n")
        self.log_area.see(tk.END)
        self.log_area.config(state="disabled")
        self._log_count = getattr(self, "_log_count", 0) + 1
        self._update_log_drawer_label()

    def _on_caption_mode_change(self, event):
        self.REALTIME_CAPTION_MODE = CAPTION_MODES[self.combo_caption.current()][1]
        if self.REALTIME_CAPTION_MODE == "final_only":
            self.transcript_area.config(state="normal")
            for speaker in ("", ROLE_SELF, ROLE_OTHER):
                self._clear_partial_transcript(speaker)
            self.transcript_area.config(state="disabled")
        self._save_settings()

    def _clear_partial_transcript(self, speaker=""):
        tag = "partial_" + (speaker or "mixed")
        ranges = self.transcript_area.tag_ranges(tag)
        for start, end in reversed(list(zip(ranges[0::2], ranges[1::2]))):
            self.transcript_area.delete(start, end)

    @staticmethod
    def _transcript_is_at_bottom(area):
        try:
            return area.yview()[1] >= 0.98
        except Exception:
            return True

    def _update_scroll_latest_button(self):
        btn = getattr(self, "btn_scroll_latest", None)
        ta = getattr(self, "transcript_area", None)
        if btn is None or ta is None:
            return
        if self._transcript_is_at_bottom(ta):
            if btn.winfo_manager():
                btn.pack_forget()
        elif not btn.winfo_manager():
            btn.pack(side="right", padx=(0, 4))

    def _scroll_transcript_to_latest(self):
        if getattr(self, "transcript_area", None) is not None:
            self.transcript_area.see(tk.END)
        if getattr(self, "translation_area", None) is not None:
            self.translation_area.see(tk.END)
        self._update_scroll_latest_button()

    def _log_transcript(self, text, speaker="", seconds=None, language="", row_id="",
                        timestamp="", translation_pending=False, show_translation=True):
        ts = timestamp or datetime.datetime.now().strftime('%H:%M:%S')
        who = f" [{speaker}]" if speaker else ""
        prefix = f"[{ts}]{who} "
        if self.REALTIME_CAPTION_MODE != "partial_only":
            follow = self._transcript_is_at_bottom(self.transcript_area)
            self.transcript_area.config(state="normal")
            self._clear_partial_transcript(speaker)
            self.transcript_area.insert(tk.END, f"[{ts}]", "ts")
            if speaker:
                spk_tag = "speaker_self" if speaker == ROLE_SELF else "speaker_other"
                self.transcript_area.insert(tk.END, " ", "body")
                self.transcript_area.insert(tk.END, f"[{speaker}]", spk_tag)
            self.transcript_area.insert(tk.END, f" {text}\n", "body")
            if follow:
                self.transcript_area.see(tk.END)
            self.transcript_area.config(state="disabled")
            self._update_scroll_latest_button()
            if hasattr(self, "_tr_search_var") and self._tr_search_var.get().strip():
                self._apply_transcript_search()
        if row_id and show_translation:
            follow_tr = self._transcript_is_at_bottom(self.translation_area)
            if language == "en":
                right_text = "翻訳中…" if translation_pending else "英語の翻訳はOFFです"
                style = "pending" if translation_pending else "unavailable"
            else:
                right_text, style = text, "original"
            self.translation_area.config(state="normal")
            self.translation_area.insert(tk.END, prefix + right_text + "\n", (row_id, style))
            if follow_tr:
                self.translation_area.see(tk.END)
            self.translation_area.config(state="disabled")

    def _show_partial_transcript(self, text, stable="", speaker=""):
        if self.REALTIME_CAPTION_MODE == "final_only":
            return
        follow = self._transcript_is_at_bottom(self.transcript_area)
        p = getattr(self, "_palette", get_palette("light"))
        sz = getattr(self, "TRANSCRIPT_FONT_SIZE", 10)
        self.transcript_area.config(state="normal")
        self._clear_partial_transcript(speaker)
        tag = "partial_" + (speaker or "mixed")
        who = f"[{speaker}] " if speaker else ""
        self.transcript_area.insert(tk.END, f"~ {who}", tag)
        if stable and text.startswith(stable):
            self.transcript_area.insert(tk.END, stable, (tag, "partial_stable"))
            self.transcript_area.insert(tk.END, text[len(stable):], (tag, "partial_variable"))
        else:
            self.transcript_area.insert(tk.END, text, (tag, "partial_variable"))
        self.transcript_area.insert(tk.END, "\n", tag)
        self.transcript_area.tag_config(tag)
        self.transcript_area.tag_config("partial_stable", foreground=p["partial_stable"],
                                        font=("BIZ UDゴシック", sz, "bold"))
        self.transcript_area.tag_config("partial_variable", foreground=p["partial_var"])
        if follow:
            self.transcript_area.see(tk.END)
        self.transcript_area.config(state="disabled")
        self._update_scroll_latest_button()

    def _log_refined_transcript(self, text, speaker=""):
        if self.REALTIME_CAPTION_MODE != "both":
            return
        follow = self._transcript_is_at_bottom(self.transcript_area)
        p = getattr(self, "_palette", get_palette("light"))
        self.transcript_area.config(state="normal")
        who = f" [{speaker}]" if speaker else ""
        self.transcript_area.insert(tk.END, f"  ↳ 補正{who}: {text}\n", "refine")
        self.transcript_area.tag_config("refine", foreground=p["refine_fg"])
        if follow:
            self.transcript_area.see(tk.END)
        self.transcript_area.config(state="disabled")
        self._update_scroll_latest_button()

    def _detect_monitors(self):
        with mss.MSS() as sct:
            vals = []
            for i, m in enumerate(sct.monitors):
                if i == 0:
                    vals.append(f"画面 [0]: 全画面 (Virtual Screen)")
                else:
                    vals.append(f"画面 [{i}]: ディスプレイ {i} ({m['width']}x{m['height']})")
            vals.append(REGION_CHOICE)
            self._monitor_choices = vals
            self._window_choices = {}
            self.combo_monitor["values"] = vals
            self.combo_monitor.current(0)

    def _pick_record_window(self):
        target = pick_window(self.root)
        if target is None:
            return
        title, hwnd = target
        self.preview.start_window(title, hwnd)
        if self.preview.control is None:
            messagebox.showerror("画面取得エラー", self.preview.status["text"])
            return
        label = f"ウィンドウ: {title}"
        self._window_choices = {label: target}
        self.combo_monitor.configure(values=self._monitor_choices + [label])
        self.combo_monitor.set(label)
        clean_title = clean_window_meeting_name(title)
        if clean_title:
            self.entry_meeting.delete(0, tk.END)
            self.entry_meeting.insert(0, clean_title)
            self._log(f"会議名をウィンドウ名に設定: {clean_title}")
        self._update_region_label()

    # -------------------------------------------------------------- Control

    @staticmethod
    def _sanitize_name(name):
        """Make a string safe to embed in a folder/file name (Windows)."""
        return sanitize_name(name)

    def _toggle_recording(self):
        if not self.is_recording:
            if not os.path.exists(FFMPEG_PATH):
                self._log("[エラー] ffmpeg.exe が見つかりません")
                messagebox.showerror("エラー",
                    f"ffmpeg.exe が見つかりません。\n\n期待パス:\n{FFMPEG_PATH}")
                return
            self._normalize_all_audio_selection()
            missing = self._revalidate_audio_selection()
            selected = self._selected_audio_devices() + missing
            if missing:
                self._log('[音声機器待機] 接続が切れた機器は代替機器を使い、復帰を待ちます: '
                          + ', '.join(d['name'] for d in missing))
            if not selected:
                messagebox.showwarning("音声デバイス未選択",
                    "録音するオーディオデバイスを1つ以上選択してください。")
                return
            self._recording_selected_audio = selected
            if not self._validate_region():
                return
            if not self._output_dir_ready(self._output_root()):
                return
            self._recording_output_dir = self._output_root()
            choice = self.combo_monitor.get()
            self._recording_window = self._window_choices.get(choice)
            if self._recording_window:
                if self.preview.control is None:
                    self.preview.start_window(*self._recording_window)
                if self.preview.control is None:
                    messagebox.showerror("画面取得エラー", self.preview.status["text"])
                    self._recording_window = None
                    return
                self.preview.stop_button.configure(state="disabled")
            elif choice not in self._monitor_choices:
                messagebox.showwarning("対象画面", "対象のウィンドウを選び直してください。")
                return
            self.preview.pick_button.configure(state="disabled")
            self.pick_record_button.configure(state="disabled")
            self._meeting_name = self.entry_meeting.get().strip()
            self._reset_transcript_panes()
            self.is_recording = True
            self.stop_event.clear()
            self._pcm_written = 0
            self._queue_overflow_count = 0
            self._audio_stop_time = None
            self._record_start = time.time()
            self._last_nonzero_audio_ts = self._record_start
            self._silence_warned = False
            self._set_silence_warning(False)
            self._recording_mon_idx = self.combo_monitor.current()
            with mss.MSS() as sct:
                self._recording_rect = self._capture_rect(sct)
            self._marker_count = 0
            self.btn_toggle.config(text="■ 記録を停止して保存")
            self.btn_manual_snap.config(state="normal")
            self.btn_marker.config(state="normal")
            self.btn_apply_audio.config(state="normal")
            self.btn_switch_target.config(state="normal", text="🔀 前面へ切替")
            self._refresh_action_button_styles()
            self._start_hotkey()
            self._start_share_follow()
            self.combo_monitor.config(state="disabled")
            self.btn_region.config(state="disabled")
            self.btn_region_clear.config(state="disabled")
            self.entry_meeting.config(state="disabled")
            # combo_mode, combo_lang, and audio device controls stay enabled for mid-recording adjustments
            self._tick_elapsed_timer()
            self._pipeline_thread = threading.Thread(target=self._pipeline, daemon=True)
            self._pipeline_thread.start()
        else:
            # UI resets instantly; cleanup runs in background
            self._audio_stop_time = time.monotonic()
            self.is_recording = False
            self.stop_event.set()
            self._stop_hotkey()
            self._stop_share_follow()
            self.btn_toggle.config(state="disabled")
            self.btn_manual_snap.config(state="disabled")
            self.btn_marker.config(state="disabled")
            self.btn_apply_audio.config(state="disabled")
            self.btn_switch_target.config(state="disabled", text="🔀 前面へ切替")
            self._set_silence_warning(False)
            self._set_status_badge("● 保存処理中...", "busy")
            self._refresh_action_button_styles()
            threading.Thread(target=self._async_cleanup, daemon=True).start()

    def close(self, *, force=False):
        if self.is_recording and not force:
            if not messagebox.askyesno(
                "録音中です",
                "現在会議を記録中です。\n記録を停止して保存してから終了しますか？",
                parent=self.root,
            ):
                return
        self._stop_server_poll()
        self._stop_share_follow()
        if self.is_recording:
            self._close_after_save = True
            self._toggle_recording()
        elif self.stop_event.is_set():
            self._close_after_save = True
        else:
            self.root.destroy()

    def _reset_ui(self):
        if self._close_after_save:
            self.root.destroy()
            return
        self._stop_share_follow()
        self._recording_window = None
        self.preview.pick_button.configure(state="normal")
        self.pick_record_button.configure(state="normal")
        if self.preview.control is not None:
            self.preview.stop_button.configure(state="normal")
        self.is_recording = False
        self.stop_event.clear()
        self._audio_level = 0.0
        self._queue_overflow_count = 0
        self._recording_dir = None
        self._stop_hotkey()
        self.btn_toggle.config(text="▶ 会議記録を開始", state="normal")
        self.btn_manual_snap.config(state="disabled")
        self.btn_marker.config(state="disabled")
        self.btn_apply_audio.config(state="disabled")
        self.btn_switch_target.config(state="disabled", text="🔀 前面へ切替")
        self._audio_reconfig_queue = None
        self._set_silence_warning(False)
        self._set_status_badge("● 待機中", "idle")
        self._refresh_action_button_styles()
        for w in (self.combo_monitor, self.combo_mode):
            w.config(state="readonly")
        self.listbox_audio.config(state="normal")
        self.btn_refresh_audio.config(state="normal")
        self.btn_select_meeting_audio.config(state="normal")
        self._recording_rect = None
        self._update_region_label()
        self.entry_meeting.config(state="normal")

    # ----------------------------------------------------------- Main pipeline

    def _pipeline(self):
        now = datetime.datetime.now()
        stamp = now.strftime("%Y%m%d_%H%M%S")
        safe = self._sanitize_name(self._meeting_name)
        suffix = safe if safe else "Meeting"
        root_dir = self._recording_output_dir
        dir_name = os.path.join(root_dir, recording_dir_name(root_dir, stamp, suffix))
        os.makedirs(dir_name, exist_ok=True)
        self._recording_dir = dir_name
        self.root.after(0, self._log, f"フォルダー作成: {dir_name}")

        lang = LANG_OPTIONS[self.combo_lang.current()][1]
        label = LANG_OPTIONS[self.combo_lang.current()][0]
        self._write_language_event(lang, label)

        start_epoch = time.time()
        self._audio_origin = time.monotonic()
        self._audio_error = None
        self._audio_packets = 0
        selected = self._recording_selected_audio or self._selected_audio_devices()
        n = len(selected)
        self.root.after(0, self._log, "録音デバイス: " + " / ".join(
            f"{'スピーカー' if d['kind'] == 'speaker' else 'マイク'}={d['name']}"
            for d in selected))
        mode_full = self.combo_mode.current() == 1
        out_mp3 = os.path.join(dir_name, "audio_main.mp3")

        # One dedicated queue per selected device
        self._audio_queues = [queue.Queue(maxsize=200) for _ in range(n)]
        self.transcribe_queue = None
        self.transcribe_role_queues = {}
        self._audio_finished.clear()

        # Speaker separation needs both sides captured; with one side there is
        # nothing to separate and the role tracks would just duplicate the mix.
        n_mic = sum(1 for d in selected if d["kind"] == "mic")
        n_spk = sum(1 for d in selected if d["kind"] == "speaker")
        separate = n > 1 and n_mic >= 1 and n_spk >= 1
        self._recording_separate = separate
        self._recording_used_realtime = bool(mode_full)
        self._transcribe_offset_samples = 0
        if mode_full:
            self._setup_transcribe_queues(separate)

        try:
            self._recording_processor = RecordingProcessor(
                [d["kind"] for d in selected], self.AUDIO_GAIN, self.ECHO_DELAY_MS)
        except Exception as e:
            self.root.after(0, self._log, f"[録音開始失敗] 音声処理を初期化できません: {e}")
            self.root.after(0, messagebox.showerror, "録音開始失敗",
                            f"エコー除去を初期化できません。依存パッケージを確認してください。\n{e}")
            self.root.after(0, self._reset_ui)
            return
        self.root.after(0, self._log,
            "重複音声抑制: 有効 / " + ("マイク別AEC: 有効（録音・文字起こし共通）"
                                       if separate else "時刻同期: 有効"))

        if not self._start_writers(dir_name, out_mp3, separate):
            self.root.after(0, self._log, "[エラー] ffmpeg 起動失敗")
            self.root.after(0, self._reset_ui)
            return

        if mode_full:
            with self._transcribe_lock:
                self._transcription_start(dir_name)

        active = threading.Event(); active.set()
        selected_speakers = [d for d in selected if d['kind'] == 'speaker']
        slots = [self._start_audio_slot(dev, selected_speakers) for dev in selected]
        self._audio_queues = [slot['queue'] for slot in slots]
        reconfig_queue = queue.Queue()
        self._audio_reconfig_queue = reconfig_queue
        slot_state = {'slots': slots, 'retired': [], 'devices': [dict(d) for d in selected]}

        mixer_t = threading.Thread(
            target=self._mixer_loop_n,
            args=(active, self._audio_queues, list(selected)),
            kwargs={'reconfig_queue': reconfig_queue, 'slot_state': slot_state},
            daemon=True)
        mixer_t.start()
        writer_t = None

        # Screen capture
        next_target = time.time() + self.INTERVAL
        last_hash = None
        snap_count = 0
        with mss.MSS() as sct:
            monitor = self._recording_rect or self._capture_rect(sct)
            if self._recording_window:
                self.root.after(0, self._log, f"キャプチャ対象: {self._recording_window[0]}")
            else:
                self.root.after(0, self._log,
                f"キャプチャ対象: {monitor['width']}×{monitor['height']} "
                f"(x={monitor['left']}, y={monitor['top']})")
            while self.is_recording and not self.stop_event.is_set():
                dt = next_target - time.time()
                if dt > 0:
                    time.sleep(dt)
                try:
                    current_rect = self._recording_rect or monitor
                    img = self._grab_image(sct, current_rect)
                    h = imagehash.dhash(img)
                except Exception as e:
                    self.root.after(0, self._log, f"[画面エラー] {e}")
                    next_target += self.INTERVAL
                    continue

                diff = 0
                changed = last_hash is None or (h - last_hash) > self.DHASH_THRESHOLD
                if changed:
                    if last_hash is not None:
                        # int(): imagehash returns numpy.int64, which json
                        # cannot serialize — that silently dropped every
                        # snapshot after the first one from the log.
                        diff = int(h - last_hash)
                    snap_count += 1
                    ts = datetime.datetime.now().strftime('%H%M%S')
                    ms = f"{datetime.datetime.now().microsecond // 1000:03d}"
                    fname = f"snapshot_{ts}_{ms}.jpg"
                    img.save(os.path.join(dir_name, fname), "JPEG", quality=self.JPEG_QUALITY)
                    self.root.after(0, self.preview.flash_snapshot)
                    self.root.after(0, self._log, f"画面変化検知 -> {fname} (diff={diff})")
                    self._write_snapshot_log(fname, "auto", diff)
                    last_hash = h
                next_target += self.INTERVAL

        # Save context for async cleanup
        self._pipeline_ctx = {
            'active': active, 'slot_state': slot_state,
            'mixer_t': mixer_t, 'writer_t': writer_t,
            'mode_full': mode_full, 'start_epoch': start_epoch,
            'now': now, 'dir_name': dir_name,
            'audio_gain': self.AUDIO_GAIN,
            'audio_diagnostic_seconds': self.AUDIO_DIAGNOSTIC_SECONDS,
            'snap_count': snap_count, 'lang': lang,
            'realtime_backend': self.REALTIME_BACKEND,
            'realtime_roles': bool(self.transcribe_role_queues),
            'meeting_name': self._meeting_name,
            'role_tracks': sorted(self._role_writers),
        }

    def _build_capture_spec(self, dev, selected_speakers):
        fallback = ''
        if dev['kind'] == 'mic':
            alternatives = [d for d in self._audio_devices
                            if d['kind'] == 'mic' and d['name'] != dev['name']]
            fallback_dev = next((d for d in alternatives if d.get('is_default')),
                                alternatives[0] if alternatives else None)
            fallback = fallback_dev['name'] if fallback_dev else ''
        elif len(selected_speakers) == 1:
            alternatives = [d for d in self._audio_devices
                            if d['kind'] == 'speaker' and d['name'] != dev['name']]
            fallback_dev = next((d for d in alternatives if d.get('is_default')),
                                alternatives[0] if alternatives else None)
            fallback = fallback_dev['name'] if fallback_dev else ''
        return dict(kind=dev['kind'], preferred_name=dev['name'],
                    preferred_api=dev.get('api', ''), fallback_name=fallback,
                    allow_default_fallback=(dev['kind'] == 'mic' or
                                            len(selected_speakers) == 1))

    def _start_audio_slot(self, dev, selected_speakers):
        slot_active = threading.Event()
        slot_active.set()
        out_queue = queue.Queue(maxsize=200)
        spec = self._build_capture_spec(dev, selected_speakers)
        thread = threading.Thread(
            target=self._capture_audio_worker,
            args=(slot_active, spec, out_queue), daemon=True)
        thread.start()
        return {
            'key': self._audio_device_slot_key(dev),
            'dev': dict(dev),
            'active': slot_active,
            'queue': out_queue,
            'thread': thread,
        }

    def _reconfigure_mixer_slots(self, new_selected, queues, sources, ended,
                                 devices, debug_buffers, slot_state):
        """Swap active capture slots on the live recording timeline."""
        try:
            new_processor = RecordingProcessor(
                [d['kind'] for d in new_selected], self.AUDIO_GAIN, self.ECHO_DELAY_MS)
        except Exception as e:
            self.root.after(0, self._log, f"[録音デバイス切替失敗] {e}")
            return None

        old_slots = list(slot_state['slots'])
        old_items = []
        for idx, slot in enumerate(old_slots):
            old_items.append((
                slot, queues[idx], sources[idx], ended[idx],
                debug_buffers[idx] if debug_buffers else None,
            ))

        new_speakers = [d for d in new_selected if d['kind'] == 'speaker']
        next_slots, next_queues, next_sources, next_ended = [], [], [], []
        next_debug = [] if debug_buffers else []

        for dev in new_selected:
            key = self._audio_device_slot_key(dev)
            match_idx = next((i for i, item in enumerate(old_items)
                              if item[0]['key'] == key and not item[3]), None)
            if match_idx is not None:
                slot, q, src, is_end, dbg = old_items.pop(match_idx)
                next_slots.append(slot)
                next_queues.append(q)
                next_sources.append(src)
                next_ended.append(is_end)
                if debug_buffers:
                    next_debug.append(dbg)
            else:
                slot = self._start_audio_slot(dev, new_speakers)
                next_slots.append(slot)
                next_queues.append(slot['queue'])
                next_sources.append(TimelineSource())
                next_ended.append(False)
                if debug_buffers:
                    next_debug.append(bytearray())

        for slot, _q, src, _end, _dbg in old_items:
            slot['active'].clear()
            self._queue_overflow_count += src.dropped
            slot_state['retired'].append(slot['thread'])

        slot_state['slots'] = next_slots
        slot_state['devices'] = [dict(d) for d in new_selected]
        self._audio_queues = next_queues
        self._recording_selected_audio = [dict(d) for d in new_selected]
        self._recording_processor = new_processor
        self.root.after(0, self._log, "[録音デバイス切替完了] " + " / ".join(
            f"{'スピーカー' if d['kind'] == 'speaker' else 'マイク'}={d['name']}"
            for d in new_selected))
        return (next_queues, next_sources, next_ended,
                [dict(d) for d in new_selected], next_debug, new_processor.kinds)

    def _async_cleanup(self):
        """Run teardown in background so UI stays responsive."""
        # Wait for pipeline thread to finish setting _pipeline_ctx
        if self._pipeline_thread:
            self._pipeline_thread.join()
            self._pipeline_thread = None
        ctx = self._pipeline_ctx
        if ctx is None:
            self._stop_writers()
            self.root.after(0, self._reset_ui)
            return

        active = ctx['active']
        active.clear()
        slot_state = ctx['slot_state']
        for slot in list(slot_state['slots']):
            slot['active'].clear()
        for slot in list(slot_state['slots']):
            slot['thread'].join(timeout=3)
        for t in list(slot_state['retired']):
            t.join(timeout=3)
        if ctx['mixer_t']:
            ctx['mixer_t'].join(timeout=5)
        if ctx['writer_t']:
            ctx['writer_t'].join(timeout=3)

        final_devices = slot_state['devices']
        audio_src_str = self._audio_source_label_n(final_devices)
        audio_devices = [(d['kind'], d['name']) for d in final_devices]

        self._stop_writers()
        with self._transcribe_lock:
            self._transcription_stop(write_final=True)
            if (self._recording_used_realtime
                    and self.REALTIME_BACKEND in FAST_REALTIME_BACKENDS
                    and (self._fast_final_segments or self._fast_refined_segments)
                    and not os.path.exists(os.path.join(ctx['dir_name'], "transcription_final.txt"))):
                try:
                    self._write_fast_final_outputs()
                except Exception as e:
                    self.root.after(0, self._log, f"[補正済み最終稿の出力エラー] {e}")
        used_realtime = ctx['mode_full'] or self._recording_used_realtime
        realtime_roles = ctx['realtime_roles'] or (
            used_realtime and self._recording_separate
            and ctx['realtime_backend'] in FAST_REALTIME_BACKENDS)

        dir_name = ctx['dir_name']
        with open(os.path.join(dir_name, "metadata.txt"), "w", encoding="utf-8") as f:
            f.write(f"MEETING_NAME={ctx['meeting_name']}\n")
            f.write(f"START_TIME_EPOCH={ctx['start_epoch']}\n")
            f.write(f"START_TIME_STR={ctx['now'].strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write(f"AUDIO_SOURCE={audio_src_str}\n")
            f.write(f"AUDIO_GAIN={ctx['audio_gain']}\n")
            f.write(f"AUDIO_DIAGNOSTIC_SECONDS={ctx['audio_diagnostic_seconds']}\n")
            f.write("AUDIO_DEVICES_JSON=" + json.dumps(
                audio_devices, ensure_ascii=False) + "\n")
            f.write(f"MODE={'full' if used_realtime else 'light'}\n")
            f.write(f"SNAPSHOT_COUNT={ctx['snap_count']}\n")
            f.write(f"MARKER_COUNT={self._marker_count}\n")
            f.write("AUDIO_FILE=audio_main.mp3\n")
            f.write("AUDIO_PROCESSING=timestamped_per_mic_aec_dedup\n")
            if self._audio_error:
                f.write(f"AUDIO_PROCESSING_ERROR={self._audio_error}\n")
            f.write(f"LANGUAGE={ctx['lang']}\n")
            if ctx['role_tracks']:
                f.write(f"ROLE_TRACKS={','.join(ctx['role_tracks'])}\n")
                f.write(f"AUDIO_SELF_FILE={ROLE_TRACK_SELF}\n")
                f.write(f"AUDIO_OTHER_FILE={ROLE_TRACK_OTHER}\n")
            if used_realtime:
                f.write("TRANSCRIPTION_FILE=transcription.txt\n")
                f.write(f"REALTIME_BACKEND={ctx['realtime_backend']}\n")
                f.write(f"REALTIME_ROLE_SEPARATION={'true' if realtime_roles else 'false'}\n")
                if ctx['realtime_backend'] in FAST_REALTIME_BACKENDS:
                    f.write("REFINED_TRANSCRIPTION_FILE=transcription_refined.txt\n")
                    f.write("FINAL_TRANSCRIPTION_FILE=transcription_final.txt\n")
                    f.write("FINAL_TRANSCRIPTION_HTML=transcription_final.html\n")

        elapsed = time.time() - ctx['start_epoch']
        report_outputs = None
        if used_realtime:
            report_outputs = self._export_realtime_report(
                dir_name, ctx['realtime_backend'], elapsed)
        m, s = divmod(int(elapsed), 60)
        audio_sec = self._pcm_written / (self.TARGET_RATE * 4)   # stereo int16
        msg = (f"記録完了 ({m:02d}:{s:02d})。画像: {ctx['snap_count']}枚 "
               f"/ 音声: {audio_sec:.0f}秒 / 保存先: {dir_name}")
        if self._queue_overflow_count > 0:
            msg += f" / ⚠ キュー溢れ: {self._queue_overflow_count}回"
        self._pipeline_ctx = None
        self._last_record_dir = dir_name
        self.root.after(0, self._log, msg)
        if self._audio_error:
            self.root.after(0, messagebox.showwarning, "音声処理エラーで停止",
                f"処理済みの音声を保存しました。\n{self._audio_error}\n\n{dir_name}")
        elif self._pcm_written == 0 or self._audio_packets == 0:
            self.root.after(0, messagebox.showwarning, "音声なし",
                "音声デバイスから録音データを取得できませんでした。\n\n"
                "選択したデバイスがすべて無音／使用不可の可能性があります。\n"
                "動作ログの「[スキップ]」「[キャプチャエラー]」を確認してください。\n\n"
                f"フォルダー:\n{dir_name}")
        elif not self._close_after_save:
            report_html = report_outputs.get("html") if report_outputs else None
            final_html = os.path.join(dir_name, "transcription_final.html")
            target_html = (report_html if report_html and os.path.exists(report_html)
                           else final_html if os.path.exists(final_html) else None)
            self.root.after(0, self._show_recording_done_dialog,
                            audio_sec, dir_name, target_html)
        self.root.after(0, self._reset_ui)

    # --------------------------------------------------- FFmpeg (Captura pattern)

    def _start_writers(self, dir_name, out_mp3, separate):
        """Open the mixed-audio encoder and, when separating speakers, the role
        tracks. Returns False if the main encoder could not start."""
        self.ffmpeg_proc = None
        self._role_writers = {}
        try:
            self.ffmpeg_proc = _PcmWriter(out_mp3, self.TARGET_RATE)
        except Exception as e:
            self.root.after(0, self._log, f"[ffmpegエラー] {e}")
            return False
        if not separate:
            return True
        for role, fname in ((ROLE_SELF, ROLE_TRACK_SELF),
                            (ROLE_OTHER, ROLE_TRACK_OTHER)):
            path = os.path.join(dir_name, fname)
            try:
                self._role_writers[role] = _PcmWriter(
                    path, self.TARGET_RATE, transcription_only=True)
            except Exception as e:
                self.root.after(0, self._log, f"[話者トラック警告] {role}: {e}")
        if self._role_writers:
            self.root.after(0, self._log,
                "話者分離を有効化（自分=マイク / 相手=スピーカー）")
        return True

    def _write_audio(self, main_pcm, role_chunks=None):
        """Write one output chunk to the mix and to every role track.

        Each role track advances by exactly as many bytes as the main mix —
        silence where that role contributed nothing — so the three files stay
        on one timeline and transcript timestamps remain comparable.
        """
        self._pcm_written += len(main_pcm)
        if self.ffmpeg_proc is not None:
            self.ffmpeg_proc.write(main_pcm)
        if not self._role_writers:
            return
        silence = None
        for role, writer in self._role_writers.items():
            chunk = role_chunks.get(role) if role_chunks else None
            if chunk is None:
                if silence is None:
                    silence = bytes(len(main_pcm))
                chunk = silence
            writer.write(chunk)

    def _stop_writers(self):
        for writer in list(self._role_writers.values()):
            writer.close()
        self._role_writers = {}
        if self.ffmpeg_proc is not None:
            self.ffmpeg_proc.close()
            self.ffmpeg_proc = None
            self.root.after(0, self._log, "ffmpeg エンコード完了 -> MP3 保存済み")

    # ------------------------------------------------- Transcribe forwarding

    def _push_transcribe(self, pcm, role_chunks=None):
        """Forward a PCM chunk to the transcription queue (no-op in light mode)."""
        role_queues = self.transcribe_role_queues
        if role_queues:
            # The mixer is the only producer. Reserve both roles together;
            # dropping only one side would shift the ASR sample timelines.
            if any(q.full() for q in role_queues.values()):
                self._queue_overflow_count += 1
                return
            silence = None
            for role, q in role_queues.items():
                chunk = role_chunks.get(role) if role_chunks else None
                if chunk is None:
                    if silence is None:
                        silence = bytes(len(pcm))
                    chunk = silence
                try:
                    q.put_nowait(chunk)
                except queue.Full:
                    self._queue_overflow_count += 1
            return
        q_single = self.transcribe_queue
        if q_single is not None:
            try:
                q_single.put_nowait(pcm)
            except queue.Full:
                self._queue_overflow_count += 1

    def _audio_processing_failed(self, detail):
        self._log(f"[音声処理エラー] {detail}")
        if self.is_recording:
            self._toggle_recording()
        messagebox.showerror("録音を停止しました",
            "音声処理に失敗したため録音を停止しました。\n"
            "処理済みの音声は保存します。\n" + detail)

    def _mixer_loop_n(self, active, queues, devices=None, *,
                      reconfig_queue=None, slot_state=None):
        """Render one shared clock; never append device tails sequentially."""
        queues = list(queues)
        devices = list(devices) if devices is not None else None
        sources = [TimelineSource() for _ in queues]
        microphone_gate = getattr(self, '_microphone_gate', None)
        kinds = self._recording_processor.kinds
        debug_limit = getattr(self, 'AUDIO_DIAGNOSTIC_SECONDS', 0) * self.TARGET_RATE
        debug_buffers = [bytearray() for _ in queues] if debug_limit else []
        native_mic_buffers = {}
        native_mic_rates = {}
        ended = [False] * len(queues)
        origin = self._audio_origin
        emitted = 0
        stop_deadline = None
        pending = bytearray()
        pending_roles = {ROLE_SELF: bytearray(), ROLE_OTHER: bytearray()}
        last_duplicates = None
        last_report = 0

        def forward():
            if pending:
                self._push_transcribe(bytes(pending),
                    {role: bytes(data) for role, data in pending_roles.items()})
                pending.clear()
                for data in pending_roles.values():
                    data.clear()

        try:
            while True:
                stopping = self.stop_event.is_set() or not active.is_set()
                if not stopping and reconfig_queue is not None and slot_state is not None:
                    new_selected = None
                    while True:
                        try:
                            new_selected = reconfig_queue.get_nowait()
                        except queue.Empty:
                            break
                    if new_selected:
                        reconfigured = self._reconfigure_mixer_slots(
                            new_selected, queues, sources, ended, devices,
                            debug_buffers, slot_state)
                        if reconfigured is not None:
                            (queues, sources, ended, devices,
                             debug_buffers, kinds) = reconfigured
                for i, q in enumerate(queues):
                    for _ in range(200):
                        item = self._qget(q, timeout=0)
                        if item is None:
                            break
                        if item is _EOF:
                            ended[i] = True
                            break
                        if microphone_gate is not None and kinds[i] == 'mic':
                            item = CapturePacket(item.start, item.rate,
                                microphone_gate.filter(item.samples, item.start, item.rate))
                        if (debug_buffers and devices and
                                devices[i]['kind'] == 'mic'):
                            buf = native_mic_buffers.setdefault(i, bytearray())
                            native_mic_rates[i] = item.rate
                            remaining = (self.AUDIO_DIAGNOSTIC_SECONDS * item.rate
                                         - len(buf) // 4)
                            if remaining > 0:
                                buf.extend(np.clip(item.samples[:remaining] * 32768,
                                    -32768, 32767).astype(np.int16).tobytes())
                        sources[i].add(item)
                        self._audio_packets += 1
                now = time.monotonic()
                stopping = self.stop_event.is_set() or not active.is_set()
                if stopping:
                    if slot_state is not None:
                        for slot in list(slot_state['slots']):
                            slot['active'].clear()
                    if stop_deadline is None:
                        stop_deadline = now + 0.75
                    # Capture callbacks have already stopped on is_recording.
                    # Give their final packets time to arrive before the flush.
                    if not all(ended) and now < stop_deadline:
                        time.sleep(0.01)
                        continue
                    stop_at = self._audio_stop_time or now
                    limit = max(0, round((stop_at - origin) * self.TARGET_RATE))
                else:
                    # Fixed jitter budget; idle endpoints never block others.
                    limit = max(0, int((now - origin - 0.20) * self.TARGET_RATE))
                    limit -= limit % AUDIO_FRAMES
                while emitted < limit:
                    blocks = [source.read(origin + emitted / self.TARGET_RATE)
                              for source in sources]
                    microphone_mask = None
                    if microphone_gate is not None:
                        microphone_mask = microphone_gate.mask(
                            origin + emitted / self.TARGET_RATE, self.TARGET_RATE, AUDIO_FRAMES)
                        for i in self._recording_processor.mics:
                            blocks[i] = blocks[i] * microphone_mask[:, None]
                    count = min(AUDIO_FRAMES, limit - emitted)
                    if debug_buffers and emitted < debug_limit:
                        debug_count = min(count, debug_limit - emitted)
                        for buf, block in zip(debug_buffers, blocks):
                            buf.extend(np.clip(block[:debug_count] * 32768,
                                -32768, 32767).astype(np.int16).tobytes())
                    raw, own, other = self._recording_processor.process(
                        blocks, microphone_mask=microphone_mask)
                    raw, own, other = (x[:count * 4] for x in (raw, own, other))
                    roles = {ROLE_SELF: own, ROLE_OTHER: other}
                    self._update_level(raw)
                    self._write_audio(raw, roles)
                    pending.extend(raw)
                    for role, data in roles.items():
                        pending_roles[role].extend(data)
                    if len(pending) >= self.TARGET_RATE * 4 // 10:
                        forward()
                    emitted += count
                duplicates = (self._recording_processor.mic_mixer.duplicates,
                              self._recording_processor.speaker_mixer.duplicates)
                if duplicates != last_duplicates and now - last_report >= 5:
                    if any(duplicates) or last_duplicates is not None:
                        self.root.after(0, self._log,
                            f"[重複音声抑制] マイク {duplicates[0]} / スピーカー {duplicates[1]}")
                    last_duplicates, last_report = duplicates, now
                if stopping:
                    forward()
                    break
                time.sleep(0.005)
        except Exception as e:
            self._audio_error = str(e)
            forward()
            self.root.after(0, self._audio_processing_failed, str(e))
        finally:
            for i, buf in enumerate(debug_buffers):
                if not buf:
                    continue
                kind = devices[i]['kind'] if devices else 'source'
                path = os.path.join(self._recording_dir,
                    f'audio_input_{i:02d}_{kind}.wav')
                try:
                    with wave.open(path, 'wb') as writer:
                        writer.setnchannels(2)
                        writer.setsampwidth(2)
                        writer.setframerate(self.TARGET_RATE)
                        writer.writeframes(buf)
                except Exception as e:
                    self.root.after(0, self._log, f'[入力診断音声の保存失敗] {e}')
            for i, buf in native_mic_buffers.items():
                if not buf:
                    continue
                path = os.path.join(self._recording_dir,
                    f'audio_capture_{i:02d}_mic.wav')
                try:
                    with wave.open(path, 'wb') as writer:
                        writer.setnchannels(2)
                        writer.setsampwidth(2)
                        writer.setframerate(native_mic_rates[i])
                        writer.writeframes(buf)
                except Exception as e:
                    self.root.after(0, self._log, f'[マイク生データの保存失敗] {e}')
            self._queue_overflow_count += sum(source.dropped for source in sources)
            self._audio_finished.set()

    @staticmethod
    def _qget(q, timeout=0.05):
        if q is None:
            return None
        try:
            return q.get(timeout=timeout)
        except queue.Empty:
            return None

    # --------------------------------------------------- Audio capture (generic)

    def _capture_audio_worker(self, active, spec, out_queue):
        """Restart an isolated capture process after device loss or native crash."""
        label = 'マイク' if spec['kind'] == 'mic' else 'スピーカー'
        encoded = base64.b64encode(json.dumps(spec, ensure_ascii=False).encode()).decode()
        command = [sys.executable, '-m', 'gijiroku.audio.capture_worker', encoded]
        try:
            while active.is_set() and self.is_recording:
                proc = None
                try:
                    proc = subprocess.Popen(command, cwd=SRC_DIR, stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                    while active.is_set() and self.is_recording:
                        try:
                            message = pickle.load(proc.stdout)
                        except (EOFError, OSError, pickle.UnpicklingError):
                            break
                        if isinstance(message, CapturePacket):
                            try:
                                out_queue.put_nowait(message)
                            except queue.Full:
                                self._queue_overflow_count += 1
                        elif isinstance(message, dict):
                            state = message.get('state')
                            if state in ('preferred', 'fallback'):
                                status = '復帰' if state == 'preferred' else '代替機器へ切替'
                                self.root.after(0, self._log,
                                    f"[{label}{status}] {message['name']}")
                            elif state in ('unavailable', 'stalled', 'open_error', 'scan_error'):
                                detail = message.get('detail', '')
                                self.root.after(0, self._log,
                                    f"[{label}待機] {spec['preferred_name']} {detail}")
                except Exception as e:
                    self.root.after(0, self._log, f'[{label}監視エラー] {e}')
                finally:
                    if proc is not None:
                        try:
                            proc.stdin.close()
                        except Exception:
                            pass
                        try:
                            proc.wait(timeout=1)
                        except subprocess.TimeoutExpired:
                            proc.terminate()
                            try:
                                proc.wait(timeout=1)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                proc.wait()
                        if proc.stdout:
                            proc.stdout.close()
                if active.is_set() and self.is_recording:
                    self.root.after(0, self._log,
                        f"[{label}再接続待ち] 録音処理を再起動します: {spec['preferred_name']}")
                    time.sleep(1)
        finally:
            for _ in range(3):
                try:
                    out_queue.put_nowait(_EOF)
                    break
                except queue.Full:
                    try:
                        out_queue.get_nowait()
                    except queue.Empty:
                        break

    def _capture_device(self, active, dev, out_queue):
        """Capture one microphone. Emits _EOF on exit."""
        own_com = _com_initialize()
        try:
            self._capture_mic_dev(active, dev, out_queue)
        except Exception as e:
            self.root.after(0, self._log, f"[キャプチャエラー] {dev['name']}: {e}")
        finally:
            if own_com:
                _com_uninitialize()   # after the stream is closed, never before
            # Guarantee the EOF sentinel lands so the mixer can drain & terminate.
            for _ in range(3):
                try:
                    out_queue.put_nowait(_EOF)
                    break
                except queue.Full:
                    try:
                        out_queue.get_nowait()  # drop one stale PCM to make room
                    except queue.Empty:
                        break

    # ----------------------------------------- Speaker capture (pyaudiowpatch)

    @staticmethod
    def _format_candidates(channels, rate):
        """(channels, rate) combos to try, best first. A device's advertised
        default is not always openable — multi-channel endpoints in particular."""
        combos = []
        for c in (min(channels, 2), 1, channels):
            c = int(c)
            if c < 1:
                continue
            for r in (rate, 48000, 44100):
                r = int(r)
                if (c, r) not in combos:
                    combos.append((c, r))
        return combos

    def _capture_speakers(self, active, speaker_tasks):
        """Own all WASAPI loopback streams on one COM/PortAudio thread."""
        def _make_callback(out_queue, ch, sr):
            clock = CaptureClock(sr, ch)
            def _callback(in_data, frame_count, time_info, status):
                # An exception raised here propagates into PortAudio's C callback
                # and can take the process down — never let one escape.
                try:
                    packet = clock.packet(in_data, time_info)
                    if status:
                        self._queue_overflow_count += 1
                    if len(packet.samples):
                        out_queue.put_nowait(packet)
                except queue.Full:
                    self._queue_overflow_count += 1
                except Exception:
                    self._queue_overflow_count += 1
                return (None, pyaudio.paContinue)
            return _callback

        own_com = _com_initialize()
        p = None
        streams = []
        try:
            # Opening/starting/closing several independent PyAudio instances
            # concurrently can crash _portaudiowpatch. A single instance and
            # one thread own every loopback for the entire recording.
            with self._open_lock:
                p = pyaudio.PyAudio()
                for dev, out_queue in speaker_tasks:
                    open_err = None
                    for ch, sr in self._format_candidates(dev["channels"], dev["rate"]):
                        try:
                            callback = _make_callback(out_queue, ch, sr)
                            stream = p.open(
                                format=pyaudio.paInt16, channels=ch, rate=sr,
                                input=True, input_device_index=dev["native_idx"],
                                frames_per_buffer=1024, start=False,
                                stream_callback=callback)
                            streams.append((dev, stream, sr, ch, callback))
                            break
                        except Exception as e:
                            if open_err is None:
                                open_err = e
                    else:
                        self.root.after(0, self._log,
                            f"[スキップ] スピーカー {dev['name']}: 開けません ({open_err})")
                for dev, stream, sr, ch, _ in streams:
                    stream.start_stream()
                    self.root.after(0, self._log,
                        f"スピーカーキャプチャ開始: {dev['name']} "
                        f"({sr}Hz, {ch}ch, idx={dev['native_idx']})")
            while active.is_set() and self.is_recording:
                time.sleep(0.5)
        except Exception as e:
            self.root.after(0, self._log, f"[スピーカーキャプチャエラー] {e}")
        finally:
            with self._open_lock:
                for dev, stream, _, _, _ in reversed(streams):
                    try:
                        stream.stop_stream()
                    except Exception as e:
                        print(f"[停止警告] {dev['name']}: {e}")
                    try:
                        stream.close()
                    except Exception as e:
                        print(f"[クローズ警告] {dev['name']}: {e}")
                if p is not None:
                    try:
                        p.terminate()
                    except Exception as e:
                        print(f"[PyAudio終了警告] {e}")
            if own_com:
                _com_uninitialize()
            for _, out_queue in speaker_tasks:
                for _ in range(3):
                    try:
                        out_queue.put_nowait(_EOF)
                        break
                    except queue.Full:
                        try:
                            out_queue.get_nowait()
                        except queue.Empty:
                            break

    # ------------------------------------------- Mic capture (sounddevice)

    def _capture_mic_dev(self, active, dev, out_queue):
        def _make_callback(ch, sr):
            clock = CaptureClock(sr, ch)
            def _callback(in_data, frames, time_info, status):
                try:
                    packet = clock.packet(in_data.tobytes(), time_info)
                    if status:
                        self._queue_overflow_count += 1
                    if len(packet.samples):
                        out_queue.put_nowait(packet)
                except queue.Full:
                    self._queue_overflow_count += 1
                except Exception:
                    self._queue_overflow_count += 1
            return _callback

        stream = None
        open_err = None   # first failure = the device's own advertised format
        with self._open_lock:
            for ch, sr in self._format_candidates(min(dev["channels"], 2), dev["rate"]):
                try:
                    stream = sd.InputStream(
                        device=dev["native_idx"], channels=ch, samplerate=sr,
                        dtype='int16', blocksize=1024, callback=_make_callback(ch, sr))
                    stream.start()
                    self.root.after(0, self._log,
                        f"マイクキャプチャ開始: {dev['name']} ({sr}Hz, {ch}ch)")
                    break
                except Exception as e:
                    if open_err is None:
                        open_err = e
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass
                        stream = None

        if stream is None:
            self.root.after(0, self._log,
                f"[スキップ] マイク {dev['name']}: 開けません ({open_err})")
            return

        try:
            while active.is_set() and self.is_recording:
                time.sleep(0.5)
        finally:
            try:
                stream.stop()
            except Exception as e:
                print(f"[停止警告] {dev['name']}: {e}")
            try:
                stream.close()
            except Exception as e:
                print(f"[クローズ警告] {dev['name']}: {e}")

    # ------------------------------------------ Transcription (fast ja/en or whisper)

    def _transcription_start(self, dir_name, *, append=False):
        try:
            self._transcribe_stop_event.clear()
            if self._preloaded_transcriber is not None:
                self.transcriber = self._preloaded_transcriber
                self._preloaded_transcriber = None
                self.root.after(0, self._log, "事前読み込み済みモデルを使用")
            else:
                if self.REALTIME_BACKEND in FAST_REALTIME_BACKENDS:
                    label = ("高精度 日本語（Haas）/英語モデル"
                             if self.REALTIME_BACKEND == "haas_ja"
                             else "高速日本語/英語モデル")
                    self.root.after(0, self._log, f"{label}を読み込み中...")
                    self.transcriber = self._build_fast_asr(self.REALTIME_BACKEND)
                else:
                    self.root.after(0, self._log,
                        f"文字起こしモデルを読み込み中... ({self.REALTIME_WHISPER_MODEL})")
                    self.transcriber = load_whisper_model(
                        self.REALTIME_WHISPER_MODEL,
                        device=self.WHISPER_DEVICE, compute_type=self.WHISPER_COMPUTE)

            lang = LANG_OPTIONS[self.combo_lang.current()][1]
            self._rt_lang = None if lang == "auto" else lang
            self._rt_detected_lang = None
            if not append:
                self._fast_final_segments = []
                self._fast_refined_segments = []
                self._whisper_realtime_segments = []
            self._leakage_guard = PartialLeakageGuard()
            self._asr_backlog_check = None
            self._asr_load_level = 0
            if self.REALTIME_BACKEND in FAST_REALTIME_BACKENDS and self.transcribe_role_queues:
                base = self.transcriber
                self.transcriber = {
                    ROLE_SELF: base,
                    ROLE_OTHER: base.clone_session(),
                }
                self.root.after(0, self._log,
                    "リアルタイム話者分離: 自分 / 相手を別々に認識")
            if self.REALTIME_BACKEND == "haas_ja":
                sessions = (self.transcriber.values()
                            if isinstance(self.transcriber, dict)
                            else (self.transcriber,))
                allow_partials = self.REALTIME_CAPTION_MODE == "partial_only"
                for session in sessions:
                    session.partials_enabled = allow_partials
                if not allow_partials:
                    mode_label = dict((v, k) for k, v in HAAS_MODES).get(
                        self.HAAS_MODE, self.HAAS_MODE)
                    first = next(iter(sessions), None)
                    engine_label = getattr(getattr(first, "haas", None), "backend_label", "")
                    self._last_haas_backend_label = engine_label
                    suffix = f" / {engine_label}" if engine_label else ""
                    self.root.after(0, self._log,
                        f"Haasリアルタイム: 確定字幕のみ高精度モード（{mode_label}{suffix}）")
            if self.REALTIME_CAPTION_MODE == "partial_only":
                self.root.after(0, self._log,
                    "[注意] 字幕表示が「途中のみ（確定は非表示）」のため、確定字幕は右側欄に表示されません（議事録HTMLには保存されます）")

            file_mode = "a" if append else "w"
            self.transcription_file = open(
                os.path.join(dir_name, "transcription.txt"), file_mode, encoding="utf-8")
            if self.REALTIME_BACKEND in FAST_REALTIME_BACKENDS:
                self.refined_transcription_file = open(
                    os.path.join(dir_name, "transcription_refined.txt"),
                    file_mode, encoding="utf-8")
            self._transcribe_start = time.time()
            self._start_translation(dir_name)
            self.root.after(0, self._log, "文字起こしスレッド起動")
            loop = (self._transcribe_fast_loop
                    if self.REALTIME_BACKEND in FAST_REALTIME_BACKENDS
                    else self._transcribe_loop)
            self._transcribe_thread = threading.Thread(target=loop, daemon=True)
            self._transcribe_thread.start()

        except Exception as e:
            self.root.after(0, self._log, f"[文字起こしエラー] {e}")
            self._stop_translation()
            self.transcriber = None

    def _start_translation(self, dir_name):
        self._stop_translation()
        name = self.TRANSLATION_MODEL
        threads = self.TRANSLATION_THREADS

        def load_model():
            key = (name, threads)
            if self._translation_model_key != key or self._translation_model is None:
                self._translation_model = None
                self._translation_model_key = None
                self._translation_model = create_translation_model(name, threads)
                self._translation_model_key = key
            return self._translation_model

        self._translation_worker = EnglishTranslationWorker(
            load_model, dir_name,
            on_result=lambda request, translated: self.root.after(
                0, self._log_translation, request, translated),
            on_error=lambda error: self.root.after(0, self._log, f"[翻訳警告] {error}"),
            model_name=name,
            on_skipped=lambda request, error: self.root.after(
                0, self._replace_translation_row, request, error, "unavailable"))
        self._translation_worker.set_enabled(self.TRANSLATION_ENABLED)
        if self.TRANSLATION_ENABLED:
            self.root.after(0, self._log, "英語の確定字幕だけを日本語に翻訳（ローカル）")

    def _on_microphone_toggle(self):
        self.RECORD_MICROPHONE = self._record_microphone_var.get()
        self._microphone_gate.set_enabled(self.RECORD_MICROPHONE)
        self._save_settings()
        self._log("マイクを録音: " + ("ON" if self.RECORD_MICROPHONE else "OFF（相手の音声は継続）"))

    def _on_translation_toggle(self):
        self.TRANSLATION_ENABLED = self._translation_enabled_var.get()
        self._set_translation_visible(self.TRANSLATION_ENABLED)
        if self._translation_worker is not None:
            self._translation_worker.set_enabled(self.TRANSLATION_ENABLED)
        self._log("英語→日本語の翻訳: " + ("ON" if self.TRANSLATION_ENABLED else "OFF"))

    def _set_translation_visible(self, visible):
        panes = self._transcript_panes
        frame = self._translation_frame
        shown = str(frame) in [str(pane) for pane in panes.panes()]
        self._translation_layout_pending = visible
        if visible:
            if not shown:
                panes.add(frame, weight=1)
            panes.after_idle(self._balance_translation_columns)
        elif shown:
            panes.forget(frame)

    def _on_transcript_layout(self, event):
        if self._translation_layout_pending:
            self._transcript_panes.after_idle(self._balance_translation_columns)

    def _balance_translation_columns(self):
        panes = self._transcript_panes
        if not self._translation_layout_pending or not panes.winfo_ismapped():
            return
        # Adding a pane schedules further geometry work. Finish it before setting
        # the sash, or Tk can overwrite the position and leave the new pane at 1px.
        # Clear the flag first so Configure events cannot re-enter this adjustment.
        self._translation_layout_pending = False
        panes.update_idletasks()
        if len(panes.panes()) == 2 and panes.winfo_width() > 1:
            panes.sashpos(0, panes.winfo_width() // 2)

    def _publish_transcript(self, text, language, seconds, speaker="", kind="final"):
        self._transcript_row_counter += 1
        row_id = f"translation_row_{self._transcript_row_counter}"
        timestamp = datetime.datetime.fromtimestamp(
            self._record_start + seconds).strftime("%H:%M:%S")
        enabled = self.TRANSLATION_ENABLED
        pending = (enabled and language == "en"
                   and self._translation_worker is not None)
        self.root.after(0, self._log_transcript, text, speaker, seconds,
                        language, row_id, timestamp, pending, enabled)
        if enabled:
            self._submit_translation(text, language, seconds, speaker, kind, row_id, timestamp)

    def _submit_translation(self, text, language, seconds, speaker="", kind="final",
                            row_id="", timestamp=""):
        # The checkbox can change while a background ASR result is being published.
        if not self.TRANSLATION_ENABLED and language == "en" and row_id:
            request = TranslationRequest(text, seconds, speaker, row_id, timestamp)
            self.root.after(0, self._replace_translation_row, request,
                            "英語の翻訳はOFFです", "unavailable")
            return
        if self.TRANSLATION_ENABLED and self._translation_worker is not None:
            self._translation_worker.submit(text, language, kind=kind,
                                            seconds=seconds, speaker=speaker,
                                            row_id=row_id, timestamp=timestamp)

    def _log_translation(self, request, translated):
        self._replace_translation_row(request, translated, "translated")

    def _replace_translation_row(self, request, text, style):
        # Late translations replace their placeholder, preserving conversation order.
        area = self.translation_area
        ranges = area.tag_ranges(request.row_id)
        if len(ranges) != 2:
            return
        start, end = str(ranges[0]), str(ranges[1])
        area.config(state="normal")
        area.delete(start, end)
        who = f" [{request.speaker}]" if request.speaker else ""
        area.insert(start, f"[{request.timestamp}]{who} {text}\n", (request.row_id, style))
        area.config(state="disabled")

    def _stop_translation(self):
        if self._translation_worker is not None:
            self._translation_worker.close()
            self._translation_worker = None

    def _record_fast_results(self, events, speaker=""):
        offset = getattr(self, "_transcribe_offset_samples", 0)
        for result in events:
            result.speaker = speaker
            text = result.text.strip()
            if not text:
                continue
            if speaker == ROLE_OTHER:
                self._leakage_guard.remember_other(text)
            elif (speaker == ROLE_SELF
                  and self._leakage_guard.is_leakage(text)):
                continue
            if result.kind == "partial":
                self.root.after(0, self._show_partial_transcript,
                                text, result.stable_text, speaker)
                continue
            if offset:
                result.start_sample += offset
                result.end_sample += offset
            if result.kind == "refine":
                self._save_fast_refinement(result, speaker)
                self.root.after(0, self._log_refined_transcript, text, speaker)
                continue
            self._fast_final_segments.append(result)
            self._publish_transcript(text, result.language,
                                     result.start_sample / self.TRANSCRIBE_RATE,
                                     speaker, result.kind)
            if self.transcription_file:
                origin = getattr(self, "_record_start", self._transcribe_start)
                elapsed = time.time() - origin
                who = f"[{speaker}] " if speaker else ""
                self.transcription_file.write(f"[{elapsed:.1f}s] {who}{text}\n")
                self.transcription_file.flush()
            if (self._rt_lang is None and result.language
                    and result.language != self._rt_detected_lang):
                self._rt_detected_lang = result.language
                label = "日本語" if result.language == "ja" else "English"
                self._write_language_event(result.language, label)

    def _save_fast_refinement(self, result, speaker):
        result.speaker = speaker
        self._fast_refined_segments.append(result)
        if self.refined_transcription_file:
            elapsed = result.start_sample / self.TRANSCRIBE_RATE
            who = f"[{speaker}] " if speaker else ""
            self.refined_transcription_file.write(f"[{elapsed:.1f}s] {who}{result.text.strip()}\n")
            self.refined_transcription_file.flush()

    def _update_asr_load(self, queues, sessions):
        """Shed refinement first, then drafts if the audio backlog isn't clearing."""
        # Microphone and loopback advance on the same recording timeline.
        backlog = max((q.pending_seconds for q in queues.values() if q is not None), default=0)
        old = self._asr_load_level
        now = time.monotonic()
        if backlog <= 0.5:
            self._asr_load_level = 0
        elif old == 0 and backlog >= 1.0:
            self._asr_load_level = 1
            self._asr_backlog_check = (now, backlog)
        elif old == 1:
            checked, previous = self._asr_backlog_check
            if now - checked >= 1.0:
                if backlog >= 3.0 and backlog >= previous:
                    self._asr_load_level = 2
                self._asr_backlog_check = (now, backlog)
        elif old == 2 and backlog <= 1.5:
            self._asr_load_level = 1
            self._asr_backlog_check = (now, backlog)
        mode = self.REALTIME_CAPTION_MODE
        if getattr(self, "REALTIME_BACKEND", "fast_ja_en") == "haas_ja":
            # Keep CPU focused on high-accuracy finalized Haas utterances unless
            # the user explicitly selects partial-only display.
            partials = mode == "partial_only"
        else:
            partials = mode == "partial_only" or (mode == "both" and self._asr_load_level < 2)
        for session in sessions.values():
            session.defer_refinement = self._asr_load_level >= 1
            session.partials_enabled = partials
        if old == self._asr_load_level:
            return
        refinement = "補正は録音後" if self._asr_load_level else "通常補正"
        drafts = "途中字幕あり" if partials else "途中字幕なし"
        self.root.after(0, self._log,
            f"ASR負荷調整: {refinement}・{drafts}（未処理音声 {backlog:.1f}秒）")

    def _transcribe_fast_loop(self):
        """Feed mixed or role-separated PCM with adaptive partial decoding."""
        from scipy.signal import resample_poly

        if isinstance(self.transcriber, dict):
            sessions = self.transcriber
            queues = dict(self.transcribe_role_queues)
        else:
            sessions = {"": self.transcriber}
            queues = {"": self.transcribe_queue}
        stop_evt = getattr(self, "_transcribe_stop_event", None)

        while not (stop_evt and stop_evt.is_set()) and (
                not self._audio_finished.is_set()
                or any(q is not None and not q.empty() for q in queues.values())):
            self._update_asr_load(queues, sessions)
            got = False
            # Decode the clean far-end reference first. Its text can then guard
            # the mic result from being displayed as a leaked "self" partial.
            order = sorted(queues, key=lambda role: role != ROLE_OTHER)
            for speaker in order:
                q = queues[speaker]
                if q is None:
                    continue
                try:
                    pcm = q.get_nowait()
                except queue.Empty:
                    continue
                got = True
                try:
                    if isinstance(pcm, np.ndarray):
                        mono_16k = pcm.astype(np.float32, copy=False)
                    else:
                        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
                        mono = samples.reshape(-1, 2).mean(axis=1) if len(samples) >= 2 else samples
                        mono_16k = resample_poly(
                            mono, self.TRANSCRIBE_RATE, self.TARGET_RATE).astype(np.float32)
                    self._record_fast_results(
                        sessions[speaker].accept(mono_16k, self._rt_lang), speaker)
                except Exception as e:
                    self.root.after(0, self._log, f"[高速文字起こし処理エラー] {e}")
            if not got:
                time.sleep(0.02)

        for speaker, session in sessions.items():
            try:
                self._record_fast_results(session.flush(self._rt_lang), speaker)
            except Exception as e:
                self.root.after(0, self._log, f"[高速文字起こし終了警告] {e}")

    def _transcribe_loop(self):
        """Chunk-driven real-time transcription loop.

        Incoming PCM (48kHz stereo int16, from self.transcribe_queue) is
        down-mixed to mono and resampled to 16000Hz. Once ~5 seconds of audio
        has accumulated, faster-whisper transcribes the chunk (auto-detecting
        ja/en when self._rt_lang is None). ~1 second of trailing audio is kept
        as overlap so words aren't cut at chunk boundaries.
        """
        from scipy.signal import resample as _resample

        chunk_samples = int(self.TRANSCRIBE_RATE * self.TRANSCRIBE_CHUNK_SECONDS)
        overlap_samples = int(self.TRANSCRIBE_RATE * self.TRANSCRIBE_OVERLAP_SECONDS)
        min_flush_samples = int(self.TRANSCRIBE_RATE * 0.5)
        draft_interval = 2 * self.TRANSCRIBE_RATE
        next_draft = draft_interval

        buf = np.zeros(0, dtype=np.float32)
        last_lang = None

        src_queue = self.transcribe_queue
        stop_evt = getattr(self, "_transcribe_stop_event", None)

        def _drop_backlog():
            # Backpressure: if the queue is backing up, drop the oldest
            # chunks so transcription keeps pace with real time.
            if src_queue is None:
                return
            qsize = src_queue.qsize()
            if qsize > 200:
                for _ in range(qsize - 50):
                    try:
                        src_queue.get_nowait()
                        self._queue_overflow_count += 1
                    except queue.Empty:
                        break

        while not (stop_evt and stop_evt.is_set()) and (
                not self._audio_finished.is_set()
                or (src_queue is not None and not src_queue.empty())):
            if src_queue is None or self.transcriber is None:
                time.sleep(0.1)
                continue

            if self.is_recording:
                _drop_backlog()

            try:
                pcm = src_queue.get(timeout=0.2)
            except queue.Empty:
                continue

            try:
                samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
                mono_44k = samples.reshape(-1, 2).mean(axis=1) if len(samples) >= 2 else samples
                n_out = int(len(mono_44k) * self.TRANSCRIBE_RATE / self.TARGET_RATE)
                if n_out > 0:
                    mono_16k = _resample(mono_44k, n_out).astype(np.float32)
                    buf = np.concatenate([buf, mono_16k])

                while len(buf) >= chunk_samples:
                    clip = buf[:chunk_samples]
                    last_lang = self._transcribe_chunk(clip, last_lang)
                    buf = buf[max(0, chunk_samples - overlap_samples):]
                    next_draft = overlap_samples + draft_interval

                # Each queued packet normally holds 100 ms. Give complete
                # chunks priority when inference falls behind live capture.
                if (self.REALTIME_CAPTION_MODE == "partial_only" and self.is_recording
                        and len(buf) >= next_draft and src_queue.qsize() < 10):
                    next_draft = len(buf) + draft_interval
                    self._transcribe_chunk(buf, last_lang, draft=True)
            except Exception as e:
                self.root.after(0, self._log, f"[文字起こし処理エラー] {e}")

        if len(buf) >= min_flush_samples and self.transcriber is not None:
            try:
                self._transcribe_chunk(buf, last_lang)
            except Exception as e:
                self.root.after(0, self._log, f"[バッファフラッシュ警告] {e}")

    def _transcribe_chunk(self, clip, prev_lang, *, draft=False):
        """Decode a 16 kHz clip for a live preview or a saved transcript."""
        try:
            lang = detect_ja_en(self.transcriber, clip) if self._rt_lang is None else self._rt_lang
            segments, info = self.transcriber.transcribe(
                clip, language=lang, vad_filter=True, beam_size=1)
            if draft:
                # Whisper keeps leading spaces between words across segments.
                text = "".join(seg.text for seg in segments).strip()
                if text:
                    self.root.after(0, self._show_partial_transcript, text)
                return lang
            for seg in segments:
                text = seg.text.strip()
                if not text:
                    continue
                origin = getattr(self, "_record_start", self._transcribe_start)
                start_sec = max(
                    0.0, time.time() - origin - len(clip) / self.TRANSCRIBE_RATE
                    + seg.start)
                if hasattr(self, "_whisper_realtime_segments"):
                    self._whisper_realtime_segments.append({
                        "start": start_sec,
                        "text": text,
                        "lang": lang,
                        "speaker": None,
                    })
                self._publish_transcript(text, lang, start_sec)
                if self.transcription_file:
                    elapsed = time.time() - origin
                    self.transcription_file.write(f"[{elapsed:.1f}s] {text}\n")
                    self.transcription_file.flush()
            if self._rt_lang is None and lang != prev_lang:
                label = "日本語" if lang == "ja" else "English"
                self._write_language_event(lang, label)
            return lang
        except Exception as e:
            self.root.after(0, self._log, f"[文字起こし処理エラー] {e}")
            return prev_lang

    def _merge_fast_rows(self):
        refinements = sorted(self._fast_refined_segments,
                             key=lambda e: (e.start_sample, e.end_sample))
        rows = []
        for event in self._fast_final_segments:
            covered = any(
                event.speaker == refined.speaker
                and event.start_sample < refined.end_sample
                and event.end_sample > refined.start_sample
                for refined in refinements)
            if not covered:
                rows.append(event)
        rows.extend(refinements)
        rows.sort(key=lambda e: e.start_sample)
        return remove_cross_role_duplicates(rows, ROLE_SELF, ROLE_OTHER)

    def _collect_realtime_report_lines(self, realtime_backend):
        if realtime_backend in FAST_REALTIME_BACKENDS:
            rows = self._merge_fast_rows()
            return [{
                "start": event.start_sample / self.TRANSCRIBE_RATE,
                "text": event.text.strip(),
                "lang": event.language or "",
                "speaker": event.speaker or None,
            } for event in rows if event.text.strip()]
        return [dict(item) for item in getattr(self, "_whisper_realtime_segments", [])
                if item.get("text", "").strip()]

    def _realtime_engine_label(self, realtime_backend):
        if realtime_backend == "haas_ja":
            backend_tag = getattr(self, "_last_haas_backend_label", "")
            if backend_tag:
                return f"リアルタイム Haas-ja v1.5 [{backend_tag}] (日本語) / Parakeet (英語)"
            return "リアルタイム Haas-ja v1.5 (日本語) / Parakeet (英語)"
        if realtime_backend == "fast_ja_en":
            if getattr(self, "HAAS_REFINE", False):
                return "リアルタイム ReazonSpeech + Haas清書 / Parakeet"
            return "リアルタイム ReazonSpeech / Parakeet"
        model_name = getattr(self, "REALTIME_WHISPER_MODEL", "whisper")
        return f"リアルタイム faster-whisper ({model_name})"

    def _export_realtime_report(self, dir_name, realtime_backend, duration_sec):
        """Export full meeting report (Markdown/HTML) from live transcript lines."""
        lines = self._collect_realtime_report_lines(realtime_backend)
        if not lines:
            return None
        try:
            data = collect_meeting_data(dir_name)
            data["lines"] = lines
            data["duration"] = max(0.0, float(duration_sec))
            data["detected_langs"] = sorted({line["lang"] for line in lines if line.get("lang")})
            data["engine"] = self._realtime_engine_label(realtime_backend)
            outputs = export_meeting_reports(data, dir_name, include_docx=False)
            created = [os.path.basename(p) for p in (outputs["md"], outputs["html"]) if p]
            if created:
                self.root.after(0, self._log,
                    "リアルタイム文字起こしから議事録を出力 -> " + " / ".join(created))
            return outputs
        except Exception as e:
            self.root.after(0, self._log, f"[リアルタイム議事録の出力エラー] {e}")
            return None

    def _write_fast_final_outputs(self):
        """Merge fast finals with range-based refinements and export TXT/HTML."""
        if not self._recording_dir:
            return
        rows = self._merge_fast_rows()
        if not rows:
            return

        txt_path = os.path.join(self._recording_dir, "transcription_final.txt")
        with open(txt_path, "w", encoding="utf-8") as f:
            for event in rows:
                seconds = event.start_sample / self.TRANSCRIBE_RATE
                who = f" [{event.speaker}]" if event.speaker else ""
                f.write(f"[{fmt_timestamp(seconds)}]{who} [{event.language}] "
                        f"{event.text.strip()}\n")

        audio_name = "audio_main.mp3"
        items = []
        for event in rows:
            seconds = event.start_sample / self.TRANSCRIBE_RATE
            items.append(
                '<div class="line" data-time="{time:.3f}" tabindex="0">'
                '<span class="time">{stamp}</span>'
                '<span class="lang">{lang}</span>'
                '<span class="text">{text}</span></div>'.format(
                    time=seconds, stamp=fmt_timestamp(seconds),
                    lang=html.escape(
                        f"{event.speaker}/{event.language}" if event.speaker
                        else event.language), text=html.escape(event.text.strip())))
        title = html.escape(self._meeting_name or "文字起こし（補正済み）")
        html_path = os.path.join(self._recording_dir, "transcription_final.html")
        document = f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{title}</title><style>
body{{font-family:"BIZ UDPGothic","Yu Gothic",sans-serif;max-width:960px;margin:32px auto;padding:0 18px;color:#1f2937}}
h1{{font-size:1.5rem}} audio{{position:sticky;top:0;width:100%;background:white;padding:8px 0}}
.line{{display:grid;grid-template-columns:76px 44px 1fr;gap:8px;padding:9px 6px;border-bottom:1px solid #e5e7eb;cursor:pointer}}
.line:hover{{background:#eff6ff}} .time{{color:#2563eb;font-family:monospace}} .lang{{color:#6b7280}}
</style></head><body><h1>{title}</h1>
<p>補正済みリアルタイム文字起こし。行をクリックすると音声が移動します。</p>
<audio id="audio" controls preload="metadata" src="{html.escape(audio_name)}"></audio>
<main>{''.join(items)}</main><script>
const audio=document.getElementById('audio');
document.querySelectorAll('.line').forEach(x=>x.addEventListener('click',()=>{{audio.currentTime=Number(x.dataset.time);audio.play();}}));
</script></body></html>"""
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(document)
        self.root.after(0, self._log,
            "補正済み最終稿 -> transcription_final.txt / transcription_final.html")

    def _transcription_stop(self, *, write_final=True):
        # Let the worker flush its VAD/tail before dropping the recognizer.
        if self._transcribe_thread is not None:
            self._transcribe_thread.join()
            self._transcribe_thread = None
        self._stop_translation()
        offset = getattr(self, "_transcribe_offset_samples", 0)
        if self.refined_transcription_file is not None and self.transcriber is not None:
            sessions = (self.transcriber if isinstance(self.transcriber, dict)
                        else {"": self.transcriber})
            pending = sum(session.pending_refinement_count for session in sessions.values())
            if pending:
                self.root.after(0, self.label_status.config,
                                {"text": f"ステータス: 保留した字幕を補正中（{pending}件）"})
            for speaker, session in sessions.items():
                try:
                    for event in session.drain_deferred_refinements():
                        if offset:
                            event.start_sample += offset
                            event.end_sample += offset
                        self._save_fast_refinement(event, speaker)
                except Exception as e:
                    self.root.after(0, self._log, f"[録音後の字幕補正エラー] {e}")
                finally:
                    session.close_deferred_refinements()
            if write_final:
                try:
                    self._write_fast_final_outputs()
                except Exception as e:
                    self.root.after(0, self._log, f"[補正済み最終稿の出力エラー] {e}")
        self.transcriber = None
        if self.transcription_file:
            self.transcription_file.close()
            self.transcription_file = None
            if write_final:
                self.root.after(0, self._log, "文字起こし完了 -> transcription.txt")
        if self.refined_transcription_file:
            self.refined_transcription_file.close()
            self.refined_transcription_file = None
        self.transcribe_queue = None
        self.transcribe_role_queues = {}
