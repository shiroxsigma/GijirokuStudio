"""Unit and loopback integration tests for server, job store, and client."""
from contextlib import closing
import http.client
import json
import secrets
import shutil
import threading
import time
import unittest
import uuid
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from gijiroku import server as server_mod
from gijiroku.server_client import (
    ServerClientError,
    normalize_server_url,
    submit_recording,
    validate_upload_token,
)
from gijiroku.server_jobs import (
    InvalidRecording,
    JobStore,
    RecordingConflict,
)
from gijiroku.settings import load_app_settings, override_app_settings


_WAV_BYTES = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32
_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def _make_recording_folder(folder: Path, *, audio_bytes=_WAV_BYTES, extra_files=None):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "audio_main.wav").write_bytes(audio_bytes)
    (folder / "metadata.txt").write_text(
        "MEETING_NAME=テスト会議\nSTART_TIME_STR=2026-12-19 10:00\nLANGUAGE=ja\n",
        encoding="utf-8",
    )
    (folder / "snapshot_001.png").write_bytes(_PNG_BYTES)
    (folder / "snapshots.jsonl").write_text(
        json.dumps({"file": "snapshot_001.png", "elapsed": 1.5, "type": "manual"}) + "\n",
        encoding="utf-8",
    )
    (folder / "markers.jsonl").write_text(
        json.dumps({"elapsed": 2.0, "label": "決定事項"}) + "\n",
        encoding="utf-8",
    )
    if extra_files:
        for name, content in extra_files.items():
            path = folder / name
            if isinstance(content, bytes):
                path.write_bytes(content)
            else:
                path.write_text(content, encoding="utf-8")
    return folder


def _zip_files(dest: Path, entries: dict[str, bytes]):
    with zipfile.ZipFile(dest, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return dest


class ServerClientValidationTests(unittest.TestCase):
    def test_normalize_server_url_rules(self):
        self.assertEqual(normalize_server_url("http://localhost:8443/"), "http://127.0.0.1:8443")
        self.assertEqual(normalize_server_url("http://127.0.0.1:8443"), "http://127.0.0.1:8443")
        self.assertEqual(normalize_server_url("https://example.com:8443/"), "https://example.com:8443")
        for bad in (
            "http://example.com:8443",
            "ftp://127.0.0.1:8443",
            "https://user:pass@example.com",
            "https://example.com/path",
            "http://127.0.0.1:8443#token",
            "http://127.0.0.1:8443?a=1",
        ):
            with self.subTest(bad=bad), self.assertRaises(ServerClientError):
                normalize_server_url(bad)

    def test_validate_upload_token(self):
        self.assertEqual(validate_upload_token("  abc_DEF-123  "), "abc_DEF-123")
        for bad in ("", "   ", "has space", "bad/token"):
            with self.subTest(bad=bad), self.assertRaises(ServerClientError):
                validate_upload_token(bad)

    def test_override_app_settings_restores_previous_value(self):
        before = load_app_settings()
        with override_app_settings({"postprocess_backend": "haas_ja", "export_docx": False}):
            self.assertEqual(load_app_settings(), {"postprocess_backend": "haas_ja", "export_docx": False})
        self.assertEqual(load_app_settings(), before)


class JobStoreTests(unittest.TestCase):
    def make_store(self, root: Path, reports_dir: Path | None = None):
        with patch.object(JobStore, "_run", lambda self: None):
            store = JobStore(root, backend="haas_ja", reports_dir=reports_dir)
        self.addCleanup(store.close)
        return store

    def make_tempdir(self) -> Path:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)

    def test_submit_is_idempotent_and_detects_conflict(self):
        tmp = self.make_tempdir()
        root = tmp / "data"
        store = self.make_store(root)
        rec_id = str(uuid.uuid4())
        zip1 = _zip_files(tmp / "rec1.zip", {
            "audio_main.wav": _WAV_BYTES,
            "metadata.txt": b"MEETING_NAME=Weekly\nLANGUAGE=ja\n",
        })
        first = store.submit(rec_id, zip1)
        self.assertEqual(first["state"], "queued")
        self.assertEqual(first["meeting_name"], "Weekly")

        # Re-submitting identical content returns the existing job.
        again = store.submit(rec_id, zip1)
        self.assertEqual(again, first)

        # Different audio under the same recording ID raises conflict.
        zip2 = _zip_files(tmp / "rec2.zip", {
            "audio_main.wav": _WAV_BYTES + b"\x01\x02",
        })
        with self.assertRaises(RecordingConflict):
            store.submit(rec_id, zip2)

    def test_rejects_disallowed_entries_and_bad_media_headers(self):
        tmp = self.make_tempdir()
        store = self.make_store(tmp / "data")
        bad_cases = {
            "unknown_file": {"audio_main.wav": _WAV_BYTES, "evil.exe": b"MZ"},
            "path_traversal": {"audio_main.wav": _WAV_BYTES, "../escape.png": _PNG_BYTES},
            "fake_wav": {"audio_main.wav": b"NOT_A_WAV_FILE_AT_ALL"},
            "fake_png": {"audio_main.wav": _WAV_BYTES, "snap.png": b"not a png"},
            "missing_main_audio": {"metadata.txt": b"MEETING_NAME=Empty\n"},
        }
        for label, entries in bad_cases.items():
            with self.subTest(label=label):
                archive = _zip_files(tmp / f"{label}.zip", entries)
                with self.assertRaises(InvalidRecording):
                    store.submit(str(uuid.uuid4()), archive)

    def test_single_role_track_is_dropped_to_prevent_losing_speaker(self):
        tmp = self.make_tempdir()
        root = tmp / "data"
        store = self.make_store(root)
        rec_id = str(uuid.uuid4())
        archive = _zip_files(tmp / "rec.zip", {
            "audio_main.wav": _WAV_BYTES,
            "audio_self.mp3": b"ID3" + b"\x00" * 32,
        })
        store.submit(rec_id, archive)
        saved = root / "inputs" / rec_id
        self.assertTrue((saved / "audio_main.wav").is_file())
        self.assertFalse((saved / "audio_self.mp3").exists())

    def test_rejects_second_store_on_same_data_dir(self):
        tmp = self.make_tempdir()
        root = tmp / "data"
        self.make_store(root)
        with self.assertRaises(RuntimeError):
            self.make_store(root)


class LoopbackServerIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "server_data"
        self.upload_token = "u" * 32
        self.view_token = "v" * 32

        def _fake_process_job(store_self, recording_id):
            target = store_self.results / recording_id
            shutil.copytree(store_self.inputs / recording_id, target)
            (target / "meeting_report.html").write_text("<h1>議事録</h1>", encoding="utf-8")
            (target / "meeting_report.md").write_text("# 議事録\n", encoding="utf-8")
            with closing(store_self._connect()) as db, db:
                db.execute(
                    "UPDATE jobs SET state = 'completed', result_dir = ? WHERE id = ?",
                    (str(store_self.results), recording_id),
                )

        patcher = patch.object(JobStore, "_process_job", _fake_process_job)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.httpd = ThreadingHTTPServer((server_mod.HOST, 0), server_mod._Handler)
        self.httpd.daemon_threads = True
        self.httpd.data_dir = self.root.resolve()
        self.httpd.upload_token = self.upload_token
        self.httpd.view_token = self.view_token
        self.httpd.view_session = secrets.token_urlsafe(32)
        self.httpd.jobs = JobStore(self.root.resolve())
        self.port = self.httpd.server_port
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.httpd.jobs.close()
        self.thread.join(timeout=5)

    def _wait_completed(self, rec_folder: Path):
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            state = submit_recording(rec_folder, self.base_url, self.upload_token)
            if state["state"] == "completed":
                return state
            time.sleep(0.05)
        self.fail("ジョブが完了状態になりませんでした")

    def test_upload_status_share_cookie_and_range_streaming(self):
        rec_folder = _make_recording_folder(Path(self.tmp.name) / "meeting")
        uploaded = []
        first = submit_recording(
            rec_folder, self.base_url, self.upload_token,
            on_upload=lambda: uploaded.append(True),
        )
        self.assertEqual(len(uploaded), 1)
        self.assertIn(first["state"], ("queued", "running", "completed"))

        completed = self._wait_completed(rec_folder)
        self.assertEqual(completed["id"], first["id"])

        # Re-submitting after completion only queries status (no second upload).
        uploaded.clear()
        again = submit_recording(
            rec_folder, self.base_url, self.upload_token,
            on_upload=lambda: uploaded.append(True),
        )
        self.assertEqual(again["state"], "completed")
        self.assertEqual(uploaded, [])

        # Wrong token is rejected with 401 -> ServerClientError.
        with self.assertRaises(ServerClientError):
            submit_recording(rec_folder, self.base_url, "x" * 32)

        # Unauthenticated /meetings/ redirects to /share.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/meetings/")
        resp = conn.getresponse()
        resp.read()
        self.assertEqual(resp.status, 303)
        self.assertEqual(resp.getheader("Location"), "/share")

        # Foreign Host header is rejected (DNS rebinding guard).
        conn.request("GET", "/share", headers={"Host": "evil.example:8443"})
        resp = conn.getresponse()
        resp.read()
        self.assertEqual(resp.status, 403)

        # Cross-origin POST /share is rejected.
        body = json.dumps({"token": self.view_token}).encode("utf-8")
        conn.request("POST", "/share", body=body, headers={
            "Content-Type": "application/json",
            "Origin": "http://evil.example",
        })
        resp = conn.getresponse()
        resp.read()
        self.assertEqual(resp.status, 403)

        # Valid POST /share issues HttpOnly cookie.
        conn.request("POST", "/share", body=body, headers={
            "Content-Type": "application/json",
            "Origin": self.base_url,
        })
        resp = conn.getresponse()
        resp.read()
        self.assertEqual(resp.status, 204)
        set_cookie = resp.getheader("Set-Cookie") or ""
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Lax", set_cookie)
        cookie_pair = set_cookie.split(";", 1)[0]

        # Authenticated listing and report HTML with security headers.
        conn.request("GET", "/meetings/", headers={"Cookie": cookie_pair})
        resp = conn.getresponse()
        listing = resp.read().decode("utf-8")
        self.assertEqual(resp.status, 200)
        self.assertIn(first["id"], listing)
        self.assertIn("テスト会議", listing)
        self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff")
        self.assertTrue(resp.getheader("Content-Security-Policy"))

        # Audio byte-range request returns 206 Partial Content.
        audio_path = f"/meetings/{first['id']}/audio_main.wav"
        conn.request("GET", audio_path, headers={"Cookie": cookie_pair, "Range": "bytes=0-11"})
        resp = conn.getresponse()
        chunk = resp.read()
        self.assertEqual(resp.status, 206)
        self.assertEqual(chunk, _WAV_BYTES[:12])
        self.assertEqual(resp.getheader("Content-Range"), f"bytes 0-11/{len(_WAV_BYTES)}")

        # Out-of-bounds range returns 416.
        conn.request("GET", audio_path, headers={"Cookie": cookie_pair, "Range": "bytes=9999-10000"})
        resp = conn.getresponse()
        resp.read()
        self.assertEqual(resp.status, 416)

        # Image asset is served with image/png.
        conn.request("GET", f"/meetings/{first['id']}/snapshot_001.png", headers={"Cookie": cookie_pair})
        resp = conn.getresponse()
        img = resp.read()
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.getheader("Content-Type"), "image/png")
        self.assertEqual(img, _PNG_BYTES)

    def test_public_host_and_secure_cookie_work_for_reverse_proxy(self):
        self.httpd.public_hosts = ("notes.example.com",)
        self.httpd.secure_cookies = True
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)

        body = json.dumps({"token": self.view_token}).encode("utf-8")
        conn.request("POST", "/share", body=body, headers={
            "Host": "notes.example.com",
            "Content-Type": "application/json",
            "Origin": "https://notes.example.com",
        })
        resp = conn.getresponse()
        resp.read()
        self.assertEqual(resp.status, 204)
        set_cookie = resp.getheader("Set-Cookie") or ""
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("Secure", set_cookie)

        # Unlisted public host is still rejected.
        conn.request("GET", "/share", headers={"Host": "other.example.com"})
        resp = conn.getresponse()
        resp.read()
        self.assertEqual(resp.status, 403)

    def test_worker_settings_opt_in_ocr_and_summary(self):
        from gijiroku.server_jobs import _build_worker_settings

        original = {
            "postprocess_backend": "haas_ja",
            "ocr_enabled": True,
            "ocr_backend": "windows",
            "ocr_lang": "ja",
            "summary_provider": "ollama",
            "summary_model": "qwen3",
            "ollama_url": "http://localhost:11434",
        }
        default_cfg = _build_worker_settings(original)
        self.assertFalse(default_cfg["ocr_enabled"])
        self.assertEqual(default_cfg["summary_provider"], "none")

        full_cfg = _build_worker_settings(original, allow_ocr=True, allow_summary=True)
        self.assertTrue(full_cfg["ocr_enabled"])
        self.assertEqual(full_cfg["ocr_backend"], "windows")
        self.assertEqual(full_cfg["summary_provider"], "ollama")
        self.assertEqual(full_cfg["summary_model"], "qwen3")


if __name__ == "__main__":
    unittest.main()
