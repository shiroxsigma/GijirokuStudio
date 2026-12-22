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


if __name__ == "__main__":
    unittest.main()
