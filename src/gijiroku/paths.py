"""Paths and names shared by the GUI, setup tools, and report pipeline."""

import os
import re
import tempfile

SRC_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE_DIR = os.path.dirname(SRC_DIR)
FFMPEG_PATH = os.path.join(BASE_DIR, "ffmpeg.exe")
SETTINGS_PATH = os.path.join(BASE_DIR, "settings.json")
GLOSSARY_PATH = os.path.join(BASE_DIR, "glossary.csv")
MODELS_DIR = os.path.join(BASE_DIR, "models", "fast_ja_en")

ROLE_SELF = "自分"
ROLE_OTHER = "相手"
ROLE_TRACK_SELF = "audio_self.mp3"
ROLE_TRACK_OTHER = "audio_other.mp3"


_WINDOW_SUFFIX_RE = re.compile(
    r"""
    (?:\s*(?:\||-|—|–)\s*
        (?:
            (?:他\s*\d+\s*ページ\s*(?:-|—|–)\s*)?
            (?:(?:個人|職場|仕事|プロファイル\s*\d*|Profile\s*\d*|Guest|ゲスト)\s*(?:-|—|–)\s*)?
            Microsoft\s*Edge
            | Microsoft\s*Teams(?:\s*[\(（][^\)）]*[\)）])?
            | Google\s*Chrome
            | Mozilla\s*Firefox
            | Brave
            | Vivaldi
            | Opera
            | Zoom(?:\s+Workplace)?
            | Slack
            | Discord
            | Webex
        )
    )+$
    """,
    re.IGNORECASE | re.VERBOSE,
)


def clean_window_meeting_name(title):
    """Normalize a window title and strip trailing app/browser suffixes."""
    text = re.sub(r"[\u200b-\u200d\ufeff]", "", title or "")
    text = " ".join(text.split())
    if not text:
        return ""
    stripped = _WINDOW_SUFFIX_RE.sub("", text).strip(" -|—–")
    return stripped or text


def sanitize_name(name):
    """Make a string safe to embed in a Windows folder or file name."""
    cleaned = re.sub(r'[\\/:*?"<>|]', "_", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned.rstrip(". ")


def report_filename(meeting_name, ext):
    """Build meeting_report_<name>.<ext> (or meeting_report.<ext> if unnamed)."""
    safe = sanitize_name(meeting_name or "")[:80].rstrip(". ")
    if safe:
        return f"meeting_report_{safe}.{ext}"
    return f"meeting_report.{ext}"


def recording_dir_name(root, stamp, name):
    """Build <stamp>_<name>, shortened only when files inside would pass MAX_PATH."""
    # "\\meeting_report_" + the name (80 at most) + ".html"
    longest_file = len("\\meeting_report_.html") + min(len(name), 80)
    room = 255 - len(os.path.abspath(root)) - len(f"\\{stamp}_") - longest_file
    return f"{stamp}_{name[:max(10, room)].rstrip('. ')}"


def check_output_dir(path):
    """Create the output folder if needed and prove it is writable (raises OSError)."""
    os.makedirs(path, exist_ok=True)
    with tempfile.TemporaryFile(dir=path):
        pass


def find_report_file(folder, ext, meeting_name=""):
    """Locate a meeting report file, supporting both named and legacy filenames."""
    if not folder or not os.path.isdir(folder):
        return None
    if meeting_name:
        expected = os.path.join(folder, report_filename(meeting_name, ext))
        if os.path.isfile(expected):
            return expected
    prefix = "meeting_report_"
    suffix = f".{ext}"
    named = []
    try:
        for fname in os.listdir(folder):
            if fname.startswith(prefix) and fname.endswith(suffix):
                full = os.path.join(folder, fname)
                if os.path.isfile(full):
                    named.append(full)
    except OSError:
        pass
    if named:
        named.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        return named[0]
    legacy = os.path.join(folder, f"meeting_report.{ext}")
    return legacy if os.path.isfile(legacy) else None
