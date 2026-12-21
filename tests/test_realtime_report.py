"""Tests for meeting-named report files and realtime HTML/Markdown export."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from gijiroku.asr.fast import FastASREvent
from gijiroku.gui import MeetingRecorderGUI, ROLE_OTHER, ROLE_SELF
from gijiroku.paths import find_report_file, report_filename
from gijiroku.postprocess.data import collect_meeting_data
from gijiroku.postprocess.pipeline import export_meeting_reports
from gijiroku.settings import override_app_settings


def _prepare_meeting_dir(folder: Path, meeting_name="週次定例: 開発/企画"):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "audio_main.mp3").write_bytes(b"ID3" + b"\x00" * 64)
    (folder / "metadata.txt").write_text(
        f"MEETING_NAME={meeting_name}\n"
        "START_TIME_STR=2026-12-20 10:00:00\n"
        "AUDIO_SOURCE=both_mixed\n"
        "LANGUAGE=auto\n",
        encoding="utf-8",
    )
    img_path = folder / "snapshot_100005_000.jpg"
    Image.new("RGB", (32, 24), color=(12, 34, 56)).save(img_path, "JPEG")
    (folder / "snapshots.jsonl").write_text(
        json.dumps({"file": img_path.name, "elapsed": 5.0, "type": "auto"}) + "\n",
        encoding="utf-8",
    )
    (folder / "markers.jsonl").write_text(
        json.dumps({"elapsed": 8.0, "label": "重要ポイント"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return folder


class ReportFilenameTests(unittest.TestCase):
    def test_report_filename_uses_sanitized_meeting_name_or_legacy_fallback(self):
        self.assertEqual(report_filename("開発定例", "html"), "meeting_report_開発定例.html")
        self.assertEqual(report_filename("定例: A/B | Teams", "md"), "meeting_report_定例_ A_B _ Teams.md")
        self.assertEqual(report_filename("", "html"), "meeting_report.html")
        self.assertEqual(report_filename("   ", "md"), "meeting_report.md")
        long_name = "あ" * 120
        built = report_filename(long_name, "html")
        self.assertTrue(built.startswith("meeting_report_"))
        self.assertTrue(built.endswith(".html"))
        self.assertLessEqual(len(built), len("meeting_report_.html") + 80)

    def test_find_report_file_prefers_named_and_falls_back_to_legacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            legacy = folder / "meeting_report.html"
            legacy.write_text("legacy", encoding="utf-8")
            self.assertEqual(find_report_file(str(folder), "html"), str(legacy))

            named = folder / "meeting_report_企画会議.html"
            named.write_text("named", encoding="utf-8")
            self.assertEqual(find_report_file(str(folder), "html", "企画会議"), str(named))
            self.assertEqual(find_report_file(str(folder), "html"), str(named))


class RealtimeReportExportTests(unittest.TestCase):
    def _make_gui(self):
        gui = MeetingRecorderGUI.__new__(MeetingRecorderGUI)
        gui.root = Mock()
        gui.root.after = lambda _delay, fn, *args: fn(*args)
        gui._log = Mock()
        gui.TRANSCRIBE_RATE = 16000
        gui.HAAS_REFINE = False
        gui.REALTIME_WHISPER_MODEL = "base"
        gui._fast_final_segments = []
        gui._fast_refined_segments = []
        gui._whisper_realtime_segments = []
        return gui

    def test_realtime_fast_asr_exports_meeting_named_html_with_slides_and_markers(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = _prepare_meeting_dir(Path(tmp) / "20261220_100000_Meeting")
            gui = self._make_gui()
            gui._fast_final_segments = [
                FastASREvent("final", "速報テキスト", "ja", 16000, 48000, speaker=ROLE_SELF),
            ]
            gui._fast_refined_segments = [
                FastASREvent("refine", "確定した日本語発言です。", "ja", 16000, 48000, speaker=ROLE_SELF),
                FastASREvent("refine", "Hello from speaker.", "en", 96000, 144000, speaker=ROLE_OTHER),
            ]

            with override_app_settings({"export_html": True, "html_embed_images": True, "html_embed_audio": False}):
                outputs = gui._export_realtime_report(str(folder), "haas_ja", 65.0)

            self.assertIsNotNone(outputs)
            expected_html = folder / "meeting_report_週次定例_ 開発_企画.html"
            expected_md = folder / "meeting_report_週次定例_ 開発_企画.md"
            self.assertEqual(Path(outputs["html"]), expected_html)
            self.assertEqual(Path(outputs["md"]), expected_md)
            self.assertTrue(expected_html.is_file())
            self.assertTrue(expected_md.is_file())

            html_text = expected_html.read_text(encoding="utf-8")
            self.assertIn("週次定例: 開発/企画", html_text)
            self.assertIn("確定した日本語発言です。", html_text)
            self.assertIn("Hello from speaker.", html_text)
            self.assertIn("重要ポイント", html_text)
            self.assertIn("data:image/jpeg;base64,", html_text)
            self.assertNotIn("速報テキスト", html_text)

    def test_realtime_whisper_exports_meeting_named_html_and_empty_skips(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = _prepare_meeting_dir(Path(tmp) / "20261220_100000_Whisper", meeting_name="定例レビュー")
            gui = self._make_gui()

            # Empty transcript -> returns None and creates no report files.
            self.assertIsNone(gui._export_realtime_report(str(folder), "whisper", 20.0))
            self.assertIsNone(find_report_file(str(folder), "html"))

            gui._whisper_realtime_segments = [
                {"start": 3.0, "text": "Whisperのリアルタイム発言。", "lang": "ja", "speaker": None},
            ]
            with override_app_settings({"export_html": True, "html_embed_images": False, "html_embed_audio": False}):
                outputs = gui._export_realtime_report(str(folder), "whisper", 20.0)

            self.assertEqual(os.path.basename(outputs["html"]), "meeting_report_定例レビュー.html")
            self.assertIn("Whisperのリアルタイム発言。", Path(outputs["html"]).read_text(encoding="utf-8"))

    def test_fixed_report_name_keeps_server_compatible_filenames(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = _prepare_meeting_dir(Path(tmp) / "20261220_100000_Server", meeting_name="サーバー会議")
            data = collect_meeting_data(str(folder))
            data["lines"] = [{"start": 1.0, "text": "テスト発言", "lang": "ja", "speaker": None}]
            data["duration"] = 10.0

            with override_app_settings({"export_html": True, "export_docx": False,
                                        "html_embed_images": False, "html_embed_audio": False}):
                outputs = export_meeting_reports(data, str(folder), fixed_report_name=True)

            self.assertEqual(os.path.basename(outputs["md"]), "meeting_report.md")
            self.assertEqual(os.path.basename(outputs["html"]), "meeting_report.html")

    def test_recordings_browser_detects_meeting_named_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = _prepare_meeting_dir(Path(tmp) / "20261220_100000_Browser", meeting_name="設計相談")
            (folder / "meeting_report_設計相談.md").write_text("# 設計相談\n", encoding="utf-8")
            (folder / "meeting_report_設計相談.html").write_text("<h1>設計相談</h1>", encoding="utf-8")
            gui = self._make_gui()
            with patch("gijiroku.gui.BASE_DIR", tmp):
                rows = gui._scan_recordings()
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]["report"])
            self.assertTrue(rows[0]["html"])

    def test_html_viewer_includes_translations_controls_and_speaker_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = _prepare_meeting_dir(Path(tmp) / "20261220_100000_Bilingual", meeting_name="Global Sync")
            (folder / "translation_en_ja.jsonl").write_text(
                json.dumps({
                    "seconds": 6.0,
                    "speaker": ROLE_OTHER,
                    "language": "en",
                    "target_language": "ja",
                    "source": "Let us ship next week.",
                    "translation": "来週リリースしましょう。",
                }, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            gui = self._make_gui()
            gui._fast_refined_segments = [
                FastASREvent("refine", "Let us ship next week.", "en", 96000, 128000, speaker=ROLE_OTHER),
                FastASREvent("refine", "承知しました。", "ja", 144000, 176000, speaker=ROLE_SELF),
            ]
            with override_app_settings({"export_html": True, "html_embed_images": False, "html_embed_audio": False}):
                outputs = gui._export_realtime_report(str(folder), "fast_ja_en", 30.0)

            html_text = Path(outputs["html"]).read_text(encoding="utf-8")
            md_text = Path(outputs["md"]).read_text(encoding="utf-8")
            self.assertIn("訳: 来週リリースしましょう。", html_text)
            self.assertIn("> 訳: 来週リリースしましょう。", md_text)
            self.assertIn('id="rate"', html_text)
            self.assertIn('data-skip="-5"', html_text)
            self.assertIn('id="follow"', html_text)
            self.assertIn('data-speaker="自分"', html_text)
            self.assertIn('id="btn-markers-only"', html_text)
            self.assertIn("目次（マーカー・スライドへ移動）", html_text)

    def test_reuse_transcript_postprocess_runs_without_audio_decode(self):
        from gijiroku.postprocess.pipeline import post_process_folder
        with tempfile.TemporaryDirectory() as tmp:
            folder = _prepare_meeting_dir(Path(tmp) / "20261220_100000_Reuse", meeting_name="再利用会議")
            (folder / "transcription_final.txt").write_text(
                "[00:02] [自分] [ja] まずは進捗を確認します。\n"
                "[00:07] [相手] [en] Everything is on track.\n",
                encoding="utf-8",
            )
            with override_app_settings({
                "ocr_enabled": False,
                "summary_provider": "none",
                "export_html": True,
                "export_docx": False,
                "html_embed_images": False,
                "html_embed_audio": False,
            }):
                md_path = post_process_folder(str(folder), backend="reuse_transcript")

            self.assertEqual(os.path.basename(md_path), "meeting_report_再利用会議.md")
            md_text = Path(md_path).read_text(encoding="utf-8")
            self.assertIn("まずは進捗を確認します。", md_text)
            self.assertIn("Everything is on track.", md_text)
            self.assertIn("既存文字起こし再利用 (transcription_final.txt)", md_text)
            self.assertTrue((folder / "meeting_report_再利用会議.html").is_file())


if __name__ == "__main__":
    unittest.main()
