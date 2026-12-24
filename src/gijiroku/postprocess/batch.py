"""Find recordings that were never post-processed and process them in one run."""
import os
import time
import traceback
from .common import PostProcessCancelled
from .data import _read_metadata
from .pipeline import post_process_folder
from ..paths import find_report_file

STATE_NONE = "none"          # no report yet
STATE_REALTIME = "realtime"  # only the report written from live captions
STATE_DONE = "done"          # post-processed

SCAN_DEPTH = 3               # parent/<year>/<month>/<recording>
ACTIVE_SECONDS = 120         # audio written this recently may still be recording


def find_audio(folder):
    for name in ("audio_main.mp3", "audio_main.wav"):
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            return path
    return None


def report_state(folder, meeting_name=""):
    """Tell whether a recording was post-processed.

    Live recordings also produce a meeting report, so the file existing is not
    enough. Its fact table names the engine, and post-processing overwrites it.
    """
    md_path = find_report_file(folder, "md", meeting_name)
    if md_path is None:
        return STATE_DONE if find_report_file(folder, "html", meeting_name) else STATE_NONE
    with open(md_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.startswith("| 文字起こし | "):
                live = line.startswith("| 文字起こし | リアルタイム ")
                return STATE_REALTIME if live else STATE_DONE
            if line.startswith("## "):
                break   # past the fact table
    return STATE_DONE


def _is_active(folder, audio):
    """metadata.txt is written when recording ends; without it, trust the clock."""
    return (not os.path.exists(os.path.join(folder, "metadata.txt"))
            and time.time() - os.stat(audio).st_mtime < ACTIVE_SECONDS)


def scan_recordings(parent, exclude=None):
    """List the recordings under parent (or parent itself), oldest first."""
    if not os.path.isdir(parent):
        raise FileNotFoundError(f"フォルダが見つかりません: {parent}")
    skip = os.path.normcase(os.path.realpath(exclude)) if exclude else None
    rows = []

    def visit(folder, depth):
        try:
            audio = find_audio(folder)
            if audio:
                if (os.path.getsize(audio) == 0 or _is_active(folder, audio)
                        or os.path.normcase(os.path.realpath(folder)) == skip):
                    return
                meta = _read_metadata(folder)
                meeting_name = meta.get("MEETING_NAME", "")
                rows.append({
                    "path": folder,
                    "name": meeting_name or os.path.basename(folder),
                    "start": meta.get("START_TIME_STR", ""),
                    "state": report_state(folder, meeting_name),
                })
                return
            if depth == 0:
                return
            with os.scandir(folder) as entries:
                children = [e.path for e in entries
                            if not e.name.startswith(".") and e.is_dir(follow_symlinks=False)]
        except (OSError, UnicodeError) as e:
            print(f"[一括処理警告] 読み取れないフォルダを飛ばします: {folder} ({e})")
            return
        for child in children:
            visit(child, depth - 1)

    visit(os.path.abspath(parent), SCAN_DEPTH)
    rows.sort(key=lambda r: (r["start"], r["path"]))
    return rows


def select_unprocessed(rows, include_realtime=True):
    states = (STATE_NONE, STATE_REALTIME) if include_realtime else (STATE_NONE,)
    return [row for row in rows if row["state"] in states]


def process_batch(folders, progress=None, cancel=None, backend=None):
    """Post-process folders in order; one failure does not stop the rest.

    Returns {"done": [folder], "failed": [(folder, message)], "cancelled": bool}.
    """
    result = {"done": [], "failed": [], "cancelled": False}
    total = len(folders)
    for index, folder in enumerate(folders):
        if cancel is not None and cancel():
            result["cancelled"] = True
            break

        def item_progress(frac, message, index=index):
            if progress is not None:
                overall = None if frac is None else (index + frac) / total
                progress(overall, f"[{index + 1}/{total}] {message}")

        try:
            post_process_folder(folder, progress=item_progress, cancel=cancel, backend=backend)
            result["done"].append(folder)
        except PostProcessCancelled:
            result["cancelled"] = True
            break
        except Exception as e:
            traceback.print_exc()
            result["failed"].append((folder, str(e)))
            item_progress(1.0, f"[エラー] {os.path.basename(folder)}: {e}")
    return result
