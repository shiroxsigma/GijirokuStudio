"""Accept recordings and run the shared postprocessor in a background worker."""

from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import uuid
import zipfile
import zlib

from .paths import ROLE_TRACK_OTHER, ROLE_TRACK_SELF, SRC_DIR


MAX_ARCHIVE_BYTES = 1024 ** 3
MAX_FILES = 4096
MAX_IMAGE_BYTES = 16 * 1024 ** 2
MAX_LOG_BYTES = 4 * 1024 ** 2
MAX_METADATA_BYTES = 64 * 1024
MAX_JOB_SECONDS = 4 * 3600
_MAIN_TRACKS = ("audio_main.mp3", "audio_main.wav")
_ROLE_TRACKS = {ROLE_TRACK_SELF, ROLE_TRACK_OTHER}
_LOGS = {"snapshots.jsonl", "markers.jsonl", "language_segments.jsonl"}
RECORDING_IMAGE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}\.(?:jpe?g|png)", re.ASCII | re.IGNORECASE)
_LANGUAGE = re.compile(r"auto|[a-z]{2,3}", re.ASCII)
_WORK_DIRECTORY = re.compile(r"(?:receive|process)-[a-z0-9_]{8}", re.ASCII)


class InvalidRecording(ValueError):
    """The upload is outside the accepted recording format or size."""


class RecordingConflict(ValueError):
    """The recording ID already identifies different source files."""


def _recording_id(value):
    try:
        return str(uuid.UUID(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise InvalidRecording("記録IDの形式が正しくありません") from exc


def _entry_limit(name):
    if name in _MAIN_TRACKS or name in _ROLE_TRACKS:
        return MAX_ARCHIVE_BYTES
    if name == "metadata.txt":
        return MAX_METADATA_BYTES
    if name in _LOGS:
        return MAX_LOG_BYTES
    if RECORDING_IMAGE_NAME.fullmatch(name):
        return MAX_IMAGE_BYTES
    raise InvalidRecording("送信対象外のファイルが含まれています")


def _extract_recording(archive_path, destination):
    """Copy only expected regular files and hash their original contents."""
    if archive_path.stat().st_size > MAX_ARCHIVE_BYTES:
        raise InvalidRecording("記録ファイルの合計サイズが上限を超えています")
    archive_digest = hashlib.sha256()
    seen = set()
    try:
        with zipfile.ZipFile(archive_path) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_FILES:
                raise InvalidRecording("記録ファイルの点数が上限を超えています")
            if sum(entry.file_size for entry in entries) > MAX_ARCHIVE_BYTES:
                raise InvalidRecording("記録ファイルの合計サイズが上限を超えています")
            for entry in sorted(entries, key=lambda item: item.filename):
                name = entry.filename
                size_limit = _entry_limit(name)
                unix_type = stat.S_IFMT(entry.external_attr >> 16)
                if (entry.orig_filename != name or entry.is_dir()
                        or unix_type not in (0, stat.S_IFREG)
                        or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        or name.casefold() in seen or entry.file_size > size_limit):
                    raise InvalidRecording("記録ファイルの形式またはサイズが正しくありません")
                seen.add(name.casefold())
                file_digest = hashlib.sha256()
                read_bytes = 0
                with archive.open(entry) as source, (destination / name).open("xb") as target:
                    while chunk := source.read(1024 ** 2):
                        read_bytes += len(chunk)
                        if read_bytes > entry.file_size:
                            raise InvalidRecording("記録ファイルのサイズが正しくありません")
                        file_digest.update(chunk)
                        target.write(chunk)
                archive_digest.update(name.encode("ascii") + b"\0" + file_digest.digest())
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError, zlib.error) as exc:
        raise InvalidRecording("記録のZIPを読み取れませんでした") from exc
    if not any((destination / track).is_file() and (destination / track).stat().st_size
               for track in _MAIN_TRACKS):
        raise InvalidRecording("メイン音声がありません")
    return archive_digest.hexdigest()


def _text(value, limit=256):
    if not isinstance(value, str):
        return ""
    return "".join(char for char in value if char.isprintable())[:limit].strip()


def _language(value):
    return value if isinstance(value, str) and _LANGUAGE.fullmatch(value) else None


def _read_text(path):
    return path.read_text(encoding="utf-8-sig", errors="replace")


def _normalize_metadata(folder):
    path = folder / "metadata.txt"
    metadata = {}
    keys = {"MEETING_NAME", "START_TIME_STR", "START_TIME_EPOCH", "LANGUAGE", "AUDIO_SOURCE"}
    if path.is_file():
        for line in _read_text(path).splitlines():
            key, separator, value = line.partition("=")
            if separator and key in keys:
                metadata[key] = _text(value)
    metadata["LANGUAGE"] = _language(metadata.get("LANGUAGE")) or "auto"
    path.write_text("".join(f"{key}={value}\n" for key, value in metadata.items()), encoding="utf-8")
    return metadata.get("MEETING_NAME") or "会議記録", metadata.get("START_TIME_STR", "")


def _normalize_log_row(name, row, images):
    if not isinstance(row, dict):
        return None
    elapsed = row.get("elapsed", 0)
    if (isinstance(elapsed, bool) or not isinstance(elapsed, (int, float))
            or not 0 <= elapsed < 10 ** 7 or not math.isfinite(elapsed)):
        return None
    if name == "markers.jsonl":
        return {"elapsed": elapsed, "label": _text(row.get("label")) or "重要"}
    if name == "language_segments.jsonl":
        language = _language(row.get("lang"))
        if language is not None:
            return {"elapsed": elapsed, "lang": language, "label": _text(row.get("label")) or language}
        return None
    image = row.get("file")
    if not isinstance(image, str):
        return None
    if image not in images:
        if not RECORDING_IMAGE_NAME.fullmatch(image):
            raise InvalidRecording("画像ログに使用できないファイル名があります")
        return None
    kind = "manual" if row.get("type") == "manual" else "auto"
    return {"file": image, "elapsed": elapsed, "type": kind}


def _looks_like_media(path):
    with path.open("rb") as source:
        header = source.read(12)
    extension = path.suffix.lower()
    if extension == ".wav":
        return header[:4] in (b"RIFF", b"RIFX", b"RF64") and header[8:12] == b"WAVE"
    if extension == ".mp3":
        return header.startswith(b"ID3") or (len(header) >= 2 and header[0] == 255 and header[1] & 0xe0 == 0xe0)
    if extension == ".png":
        return header.startswith(b"\x89PNG\r\n\x1a\n")
    return header.startswith(b"\xff\xd8\xff")


def _normalize_recording(folder):
    images = {path.name for path in folder.iterdir() if RECORDING_IMAGE_NAME.fullmatch(path.name)}
    if any(not _looks_like_media(folder / image) for image in images):
        raise InvalidRecording("記録の画像形式が正しくありません")
    for name in _LOGS:
        path = folder / name
        if not path.is_file():
            continue
        rows = []
        for line in _read_text(path).splitlines():
            try:
                source_row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if row := _normalize_log_row(name, source_row, images):
                rows.append(json.dumps(row, ensure_ascii=False, allow_nan=False))
        path.write_text("".join(f"{row}\n" for row in rows), encoding="utf-8")

    # The current ASR treats any role track as a replacement for the mix.
    # Preserve both when usable, so a missing track cannot drop a speaker.
    role_paths = [folder / name for name in _ROLE_TRACKS]
    if not all(path.is_file() and _looks_like_media(path) for path in role_paths):
        for path in role_paths:
            path.unlink(missing_ok=True)
    for track in _MAIN_TRACKS:
        path = folder / track
        if path.is_file() and not _looks_like_media(path):
            path.unlink()
    if not any((folder / track).is_file() for track in _MAIN_TRACKS):
        raise InvalidRecording("メイン音声の形式が正しくありません")
    return _normalize_metadata(folder)


def _remove_owned_tree(parent, path):
    if path.is_symlink() or path.is_junction() or path.resolve().parent != parent.resolve():
        raise RuntimeError("作業フォルダの場所が正しくありません")
    if path.exists():
        shutil.rmtree(path)


def _same_recording_id(name):
    try:
        return _recording_id(name) == name
    except InvalidRecording:
        return False


def _stop_worker(worker):
    if worker.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(worker.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=subprocess.CREATE_NO_WINDOW, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if worker.poll() is None:
            worker.kill()
    else:
        try:
            os.killpg(worker.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


class JobStore:
    def __init__(self, root, backend=None, reports_dir=None, *,
                 allow_ocr=False, allow_summary=False):
        if backend not in (None, "whisper", "fast_ja_en", "haas_ja"):
            raise ValueError("サーバーの文字起こし方式が正しくありません")
        self.root = Path(root).resolve()
        self.inputs = self.root / "inputs"
        self.default_results = self.root / "results"
        self.results = Path(reports_dir).absolute() if reports_dir else self.default_results
        self.work = self.root / "work"
        self.backend = backend
        self.allow_ocr = bool(allow_ocr)
        self.allow_summary = bool(allow_summary)
        self._stop = threading.Event()
        self._activity = threading.Event()
        self._commit_lock = threading.Lock()
        self.root.mkdir(parents=True, exist_ok=True)
        self._owner = (self.root / "owner.lock").open("a+b")
        try:
            self._lock_owner()
            for folder in (self.inputs, self.default_results, self.work):
                if (folder.is_symlink() or folder.is_junction() or folder.resolve().parent != self.root
                        or (not (self.root / "jobs.sqlite3").exists()
                            and folder.is_dir() and any(folder.iterdir()))):
                    raise RuntimeError("サーバー専用の保存先を指定してください")
                folder.mkdir(exist_ok=True)
            if self.results != self.default_results:
                self._prepare_reports_dir()
            self._initialize()
            self._worker = threading.Thread(target=self._run, name="議事録生成ワーカー", daemon=True)
            self._worker.start()
        except BaseException:
            self._owner.close()
            raise

    def _prepare_reports_dir(self):
        folder = self.results
        if folder.is_symlink() or folder.is_junction():
            raise RuntimeError("議事録の保存先には実体のあるフォルダを指定してください")
        folder = folder.resolve()
        if folder == self.default_results:
            self.results = folder
            return
        if folder.is_relative_to(self.root) or self.root.is_relative_to(folder):
            raise RuntimeError("議事録の保存先はサーバーデータとは別のフォルダを指定してください")
        folder.mkdir(parents=True, exist_ok=True)
        owner = folder / ".gijiroku-owner"
        if owner.is_symlink() or owner.is_junction():
            raise RuntimeError("議事録の保存先の所有者を確認できません")
        if not owner.exists():
            if any(folder.iterdir()):
                raise RuntimeError("議事録の保存先には空の専用フォルダを指定してください")
            with owner.open("x", encoding="utf-8") as marker:
                marker.write(str(self.root))
        if owner.read_text(encoding="utf-8") != str(self.root):
            raise RuntimeError("議事録の保存先は別のサーバーデータで使用されています")
        self.results = folder

    def _lock_owner(self):
        self._owner.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self._owner.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("同じ保存先でサーバーが実行中です") from exc

    def _connect(self):
        db = sqlite3.connect(self.root / "jobs.sqlite3", timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def _initialize(self):
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                digest TEXT NOT NULL,
                state TEXT NOT NULL,
                meeting_name TEXT NOT NULL,
                started_at TEXT NOT NULL,
                error TEXT
            )""")
            if "result_dir" not in {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN result_dir TEXT")
            db.execute("UPDATE jobs SET state = 'queued' WHERE state = 'running'")
            states = {row["id"]: row["state"] for row in db.execute("SELECT id, state FROM jobs")}
        for folder in self.work.iterdir():
            if folder.is_dir() and _WORK_DIRECTORY.fullmatch(folder.name):
                _remove_owned_tree(self.work, folder)
        for folder in self.inputs.iterdir():
            if folder.is_dir() and _same_recording_id(folder.name) and folder.name not in states:
                _remove_owned_tree(self.inputs, folder)
        for folder in self.results.iterdir():
            if folder.is_dir() and _WORK_DIRECTORY.fullmatch(folder.name):
                _remove_owned_tree(self.results, folder)
                continue
            if folder.is_dir() and _same_recording_id(folder.name) and states.get(folder.name) != "completed":
                _remove_owned_tree(self.results, folder)

    @staticmethod
    def _record(row):
        if row is None:
            return None
        result = {key: row[key] for key in ("id", "state", "meeting_name", "started_at")}
        if row["error"]:
            result["error"] = row["error"]
        return result

    def submit(self, recording_id, archive_path):
        if self._stop.is_set():
            raise RuntimeError("サーバーを停止しています")
        recording_id = _recording_id(recording_id)
        with tempfile.TemporaryDirectory(dir=self.work, prefix="receive-") as temp:
            staging = Path(temp) / "recording"
            staging.mkdir()
            digest = _extract_recording(Path(archive_path), staging)
            title, started_at = _normalize_recording(staging)
            with self._commit_lock, closing(self._connect()) as db, db:
                if self._stop.is_set():
                    raise RuntimeError("サーバーを停止しています")
                db.execute("BEGIN IMMEDIATE")
                existing = db.execute("SELECT * FROM jobs WHERE id = ?", (recording_id,)).fetchone()
                if existing is not None:
                    if existing["digest"] != digest:
                        raise RecordingConflict("同じ記録IDで異なるファイルが送信されました")
                    return self._record(existing)
                target = self.inputs / recording_id
                _remove_owned_tree(self.inputs, target)
                staging.rename(target)
                db.execute("""INSERT INTO jobs (id, digest, state, meeting_name, started_at)
                    VALUES (?, ?, 'queued', ?, ?)""", (recording_id, digest, title, started_at))
                row = db.execute("SELECT * FROM jobs WHERE id = ?", (recording_id,)).fetchone()
        self._activity.set()
        return self._record(row)

    def get(self, recording_id):
        try:
            recording_id = _recording_id(recording_id)
        except InvalidRecording:
            return None
        with closing(self._connect()) as db:
            return self._record(db.execute("SELECT * FROM jobs WHERE id = ?", (recording_id,)).fetchone())

    def list_completed(self):
        with closing(self._connect()) as db:
            rows = db.execute("SELECT * FROM jobs WHERE state = 'completed' ORDER BY rowid DESC")
            return [self._record(row) for row in rows]

    def folder(self, recording_id):
        try:
            recording_id = _recording_id(recording_id)
        except InvalidRecording:
            return None
        with closing(self._connect()) as db:
            record = db.execute("SELECT result_dir FROM jobs WHERE id = ? AND state = 'completed'",
                                (recording_id,)).fetchone()
        if record is None:
            return None
        folder = Path(record["result_dir"] or self.default_results) / recording_id
        return folder if folder.is_dir() else None

    def _claim(self):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id FROM jobs WHERE state = 'queued' ORDER BY rowid LIMIT 1").fetchone()
            if row is None:
                return None
            recording_id = row["id"]
            db.execute("UPDATE jobs SET state = 'running', error = NULL WHERE id = ?", (recording_id,))
            return recording_id

    def _set_state(self, recording_id, state, error=None):
        with closing(self._connect()) as db, db:
            db.execute("UPDATE jobs SET state = ?, error = ? WHERE id = ?", (state, error, recording_id))

    def _process_job(self, recording_id):
        with tempfile.TemporaryDirectory(dir=self.results, prefix="process-") as temp:
            source = self.inputs / recording_id
            staging = Path(temp) / "recording"
            shutil.copytree(source, staging)
            args = [sys.executable, "-u", "-m", "gijiroku.server_jobs", str(staging)]
            if self.backend:
                args.extend(["--backend", self.backend])
            if self.allow_ocr:
                args.append("--allow-ocr")
            if self.allow_summary:
                args.append("--allow-summary")
            on_windows = os.name == "nt"
            with subprocess.Popen(args, cwd=SRC_DIR, stdin=subprocess.DEVNULL,
                                  start_new_session=not on_windows,
                                  creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if on_windows else 0) as worker:
                for _ in range(MAX_JOB_SECONDS):
                    if self._stop.wait(1):
                        _stop_worker(worker)
                        self._set_state(recording_id, "queued")
                        return
                    if worker.poll() is not None:
                        break
                else:
                    _stop_worker(worker)
                    raise TimeoutError("議事録生成が制限時間を超えました")
                if worker.returncode != 0:
                    raise RuntimeError("後処理プロセスが失敗しました")

            required = (staging / "meeting_report.html", staging / "meeting_report.md")
            if not all(path.is_file() and path.stat().st_size for path in required):
                raise RuntimeError("議事録HTMLまたはMarkdownが作成されませんでした")
            target = self.results / recording_id
            _remove_owned_tree(self.results, target)
            staging.rename(target)
        with closing(self._connect()) as db, db:
            db.execute("UPDATE jobs SET state = 'completed', result_dir = ? WHERE id = ?",
                       (str(self.results), recording_id))

    def _run(self):
        while not self._stop.is_set():
            self._activity.clear()
            try:
                recording_id = self._claim()
                if recording_id is None:
                    self._activity.wait(1)
                    continue
                try:
                    self._process_job(recording_id)
                except Exception as exc:
                    print(f"議事録生成に失敗しました ({recording_id}) {exc}", file=sys.stderr)
                    self._set_state(recording_id, "failed", "議事録の生成に失敗しました。サーバーのログを確認してください。")
            except Exception as exc:
                print(f"ジョブの状態更新に失敗しました: {exc}", file=sys.stderr)
                self._stop.wait(1)

    def close(self):
        with self._commit_lock:
            if not self._owner.closed:
                self._stop.set()
                self._activity.set()
                self._worker.join()
                self._owner.close()


def _build_worker_settings(original, *, allow_ocr=False, allow_summary=False):
    server_keys = ("postprocess_backend", "whisper_model", "whisper_device",
                   "whisper_compute", "fast_asr_threads")
    config = {key: original[key] for key in server_keys if key in original}
    config.update(ocr_enabled=False, summary_provider="none", export_html=True,
                  export_docx=False, html_embed_audio=False, html_embed_images=False)
    if allow_ocr:
        config["ocr_enabled"] = True
        for key in ("ocr_backend", "ocr_lang"):
            if key in original:
                config[key] = original[key]
    if allow_summary:
        for key in ("summary_provider", "summary_model", "ollama_url",
                    "summary_chunk_chars", "anthropic_api_key"):
            if key in original:
                config[key] = original[key]
    return config


def _process_folder(folder, backend=None, *, allow_ocr=False, allow_summary=False):
    from .postprocess.pipeline import post_process_folder
    from .settings import load_app_settings, override_app_settings

    config = _build_worker_settings(
        load_app_settings(), allow_ocr=allow_ocr, allow_summary=allow_summary)
    with override_app_settings(config):
        post_process_folder(folder, backend=backend, fixed_report_name=True)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("folder")
    parser.add_argument("--backend", default=None)
    parser.add_argument("--allow-ocr", action="store_true")
    parser.add_argument("--allow-summary", action="store_true")
    ns = parser.parse_args()
    _process_folder(ns.folder, backend=ns.backend,
                    allow_ocr=ns.allow_ocr, allow_summary=ns.allow_summary)
