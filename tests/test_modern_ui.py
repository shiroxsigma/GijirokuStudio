"""Tests for modern Fluent Light/Dark UI, live transcript search, log drawer, and silence alert."""
import json
from pathlib import Path
import tempfile
import time
import tkinter as tk
import unittest
from unittest.mock import patch

import numpy as np

from gijiroku.gui import MeetingRecorderGUI, ROLE_OTHER, ROLE_SELF


class ModernUiTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.addCleanup(self.root.destroy)
        self.root.withdraw()

    def _build_gui(self, settings_path):
        with (patch("gijiroku.gui.SETTINGS_PATH", str(settings_path)),
              patch.object(MeetingRecorderGUI, "_enumerate_audio_devices"),
              patch.object(MeetingRecorderGUI, "_populate_audio_listbox"),
              patch.object(MeetingRecorderGUI, "_detect_monitors"),
              patch.object(MeetingRecorderGUI, "_tick_level_meter")):
            return MeetingRecorderGUI(self.root)

    def test_theme_toggle_and_font_size_persist_across_restarts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            gui = self._build_gui(path)
            self.assertEqual(gui.UI_THEME, "light")
            with patch("gijiroku.gui.SETTINGS_PATH", str(path)):
                gui._toggle_ui_theme()
                gui._adjust_transcript_font(2)
            self.assertEqual(gui.UI_THEME, "dark")
            self.assertEqual(gui.TRANSCRIPT_FONT_SIZE, 12)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["ui_theme"], "dark")
            self.assertEqual(saved["transcript_font_size"], 12)

            top = tk.Toplevel(self.root)
            with (patch("gijiroku.gui.SETTINGS_PATH", str(path)),
                  patch.object(MeetingRecorderGUI, "_enumerate_audio_devices"),
                  patch.object(MeetingRecorderGUI, "_populate_audio_listbox"),
                  patch.object(MeetingRecorderGUI, "_detect_monitors"),
                  patch.object(MeetingRecorderGUI, "_tick_level_meter")):
                reopened = MeetingRecorderGUI(top)
            self.assertEqual(reopened.UI_THEME, "dark")
            self.assertEqual(reopened.TRANSCRIPT_FONT_SIZE, 12)

    def test_transcript_timeline_tags_search_and_log_drawer(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = self._build_gui(Path(tmp) / "settings.json")
            gui.REALTIME_CAPTION_MODE = "final_only"
            gui._log_transcript("予算とスケジュールを確認します。", speaker=ROLE_SELF, timestamp="14:00:01")
            gui._log_transcript("スケジュールは来週金曜で合意しました。", speaker=ROLE_OTHER, timestamp="14:00:10")

            content = gui.transcript_area.get("1.0", "end")
            self.assertIn("[14:00:01] [自分] 予算とスケジュールを確認します。", content)
            self.assertIn("[14:00:10] [相手] スケジュールは来週金曜で合意しました。", content)
            self.assertTrue(gui.transcript_area.tag_ranges("speaker_self"))
            self.assertTrue(gui.transcript_area.tag_ranges("speaker_other"))

            # Live search highlights both hits and reports count.
            gui._tr_search_var.set("スケジュール")
            self.root.update()
            self.assertEqual(gui.label_tr_search_count.cget("text"), "2件")
            self.assertEqual(len(gui.transcript_area.tag_ranges("search_hit")), 4)

            gui._tr_search_var.set("")
            self.root.update()
            self.assertEqual(gui.label_tr_search_count.cget("text"), "")
            self.assertEqual(len(gui.transcript_area.tag_ranges("search_hit")), 0)

            # Log drawer starts collapsed, updates count, and toggles cleanly.
            self.assertFalse(gui._log_expanded)
            gui._log("テストログ")
            self.assertIn("1件", gui.btn_log_toggle.cget("text"))
            gui._toggle_log_drawer()
            self.assertTrue(gui._log_expanded)
            self.assertTrue(gui._log_body.winfo_manager())

    def test_silence_warning_shows_after_10s_and_clears_on_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = self._build_gui(Path(tmp) / "settings.json")
            gui.is_recording = True
            gui._record_start = time.time() - 12.0
            gui._last_nonzero_audio_ts = gui._record_start

            with patch.object(gui.root, "after"):
                gui._tick_elapsed_timer()
            self.assertTrue(gui._silence_warned)
            self.assertTrue(gui.label_silence_warn.winfo_manager())

            # Non-zero PCM clears the silence alert on the next timer tick.
            loud = (np.ones(480, dtype=np.int16) * 4000).tobytes()
            gui._update_level(loud)
            with patch.object(gui.root, "after"):
                gui._tick_elapsed_timer()
            self.assertFalse(gui._silence_warned)
            self.assertFalse(gui.label_silence_warn.winfo_manager())

    def test_mode_and_language_persist_across_restarts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            gui = self._build_gui(path)
            with (patch("gijiroku.gui.SETTINGS_PATH", str(path)),
                  patch.object(gui, "_preload_model")):
                gui.combo_mode.current(1)
                gui._on_mode_changed()
                gui.combo_lang.current(1)  # 日本語 ("ja")
                gui._on_lang_changed()

            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["default_mode"], "full")
            self.assertEqual(saved["default_language"], "ja")

            top = tk.Toplevel(self.root)
            with (patch("gijiroku.gui.SETTINGS_PATH", str(path)),
                  patch.object(MeetingRecorderGUI, "_enumerate_audio_devices"),
                  patch.object(MeetingRecorderGUI, "_populate_audio_listbox"),
                  patch.object(MeetingRecorderGUI, "_detect_monitors"),
                  patch.object(MeetingRecorderGUI, "_tick_level_meter"),
                  patch.object(MeetingRecorderGUI, "_maybe_preload_startup")):
                reopened = MeetingRecorderGUI(top)
                self.assertEqual(reopened.combo_mode.current(), 1)
                self.assertEqual(reopened.combo_lang.current(), 1)
                self.assertTrue(reopened._transcript_active)
                top.destroy()

    def test_close_prompts_during_recording_and_cancels_when_declined(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = self._build_gui(Path(tmp) / "settings.json")
            gui.is_recording = True
            with (patch("gijiroku.gui.messagebox.askyesno", return_value=False) as ask,
                  patch.object(gui, "_toggle_recording") as toggle):
                gui.close()
            ask.assert_called_once()
            toggle.assert_not_called()
            self.assertFalse(gui._close_after_save)

            with (patch("gijiroku.gui.messagebox.askyesno", return_value=True) as ask2,
                  patch.object(gui, "_toggle_recording") as toggle2):
                gui.close()
            ask2.assert_called_once()
            toggle2.assert_called_once()
            self.assertTrue(gui._close_after_save)

    def test_smart_auto_scroll_pauses_when_scrolled_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = self._build_gui(Path(tmp) / "settings.json")
            gui.REALTIME_CAPTION_MODE = "final_only"
            with patch.object(gui.transcript_area, "yview", return_value=(0.1, 0.5)), \
                 patch.object(gui.transcript_area, "see") as see_mock:
                gui._log_transcript("新しい発言", speaker=ROLE_OTHER, timestamp="15:00:00")
            see_mock.assert_not_called()
            self.assertTrue(gui.btn_scroll_latest.winfo_manager())

            with patch.object(gui.transcript_area, "yview", return_value=(0.5, 1.0)), \
                 patch.object(gui.transcript_area, "see") as see_mock2:
                gui._scroll_transcript_to_latest()
            see_mock2.assert_called_once_with(tk.END)
            self.assertFalse(gui.btn_scroll_latest.winfo_manager())

    def test_startup_restores_latest_recording_html_and_summary_shortcuts(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_dir = Path(tmp) / "20261220_100000_Old"
            old_dir.mkdir()
            (old_dir / "metadata.txt").write_text("MEETING_NAME=Old\n", encoding="utf-8")
            (old_dir / "meeting_report_Old.html").write_text("<h1>Old</h1>", encoding="utf-8")

            new_dir = Path(tmp) / "20261222_120000_New"
            new_dir.mkdir()
            (new_dir / "metadata.txt").write_text("MEETING_NAME=New\n", encoding="utf-8")
            new_html = new_dir / "meeting_report_New.html"
            new_html.write_text("<h1>New</h1>", encoding="utf-8")

            gui = self._build_gui(Path(tmp) / "settings.json")
            gui._load_latest_recording_shortcut(base_dir=tmp)
            self.assertEqual(gui._last_record_dir, str(new_dir))
            self.assertEqual(gui._last_report_html, str(new_html))
            self.assertEqual(str(gui.btn_open_last_html.cget("state")), "normal")
            self.assertEqual(str(gui.btn_quick_summary.cget("state")), "normal")


if __name__ == "__main__":
    unittest.main()
