"""Tests for the selectable output folder and batch post-processing."""
import json
import os
from pathlib import Path
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

from gijiroku.gui import MeetingRecorderGUI
from gijiroku.paths import recording_dir_name, report_filename
from gijiroku.postprocess.batch import process_batch, scan_recordings, select_unprocessed
from gijiroku.postprocess.common import PostProcessCancelled
from gijiroku.settings import default_output_dir, override_app_settings


def _recording(parent, name, engine=None, metadata=True):
    """engine: None = no report, "" = report without an engine row."""
    folder = Path(parent) / name
    folder.mkdir(parents=True)
    (folder / "audio_main.mp3").write_bytes(b"audio")
    if metadata:
        (folder / "metadata.txt").write_text(
            f"MEETING_NAME={name}\nSTART_TIME_STR=2026-12-20 10:00:00\n", encoding="utf-8")
    if engine is not None:
        row = f"| 文字起こし | {engine} |\n" if engine else ""
        (folder / f"meeting_report_{name}.md").write_text(
            f"# 会議記録\n\n| 項目 | 値 |\n|---|---|\n{row}\n---\n\n## 記録\n\n"
            "| 文字起こし | リアルタイム 本文中の表 |\n", encoding="utf-8")
    return folder


class BatchDetectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def _names(self, **kwargs):
        rows = scan_recordings(self.tmp)
        return {os.path.basename(r["path"]) for r in select_unprocessed(rows, **kwargs)}

    def test_only_recordings_without_postprocessing_are_selected(self):
        _recording(self.tmp, "new")
        _recording(self.tmp, "live", "リアルタイム Haas-ja v1.5 (日本語) / Parakeet (英語)")
        _recording(self.tmp, "done", "faster-whisper (large-v3-turbo)")
        _recording(self.tmp, "reused", "既存文字起こし再利用 (transcription_final.txt)")
        _recording(self.tmp, "legacy", "")
        (Path(self.tmp) / "unrelated").mkdir()
        self.assertEqual(self._names(), {"new", "live"})
        self.assertEqual(self._names(include_realtime=False), {"new"})

    def test_nested_and_directly_selected_recordings_are_found(self):
        folder = _recording(Path(self.tmp) / "2026" / "12", "nested")
        self.assertEqual(self._names(), {"nested"})
        self.assertEqual([r["path"] for r in scan_recordings(str(folder))], [str(folder)])

    def test_recordings_in_progress_and_empty_audio_are_skipped(self):
        _recording(self.tmp, "writing", metadata=False)
        old = _recording(self.tmp, "crashed", metadata=False)
        os.utime(old / "audio_main.mp3", (1_700_000_000, 1_700_000_000))
        empty = _recording(self.tmp, "empty")
        (empty / "audio_main.mp3").write_bytes(b"")
        current = _recording(self.tmp, "current")
        rows = scan_recordings(self.tmp, exclude=str(current))
        self.assertEqual([r["name"] for r in rows], ["crashed"])

    def test_batch_continues_after_failure_and_reports_overall_progress(self):
        seen = []

        def fake(folder, progress, cancel, backend):
            progress(0.5, "half")
            if folder == "bad":
                raise RuntimeError("broken")

        with (patch("gijiroku.postprocess.batch.post_process_folder", side_effect=fake),
              patch("gijiroku.postprocess.batch.traceback.print_exc")):
            result = process_batch(["bad", "good"], progress=lambda f, m: seen.append((f, m)))
        self.assertEqual(result, {"done": ["good"], "failed": [("bad", "broken")],
                                  "cancelled": False})
        self.assertIn((0.25, "[1/2] half"), seen)
        self.assertIn((0.75, "[2/2] half"), seen)

    def test_cancel_stops_the_remaining_recordings(self):
        with patch("gijiroku.postprocess.batch.post_process_folder",
                   side_effect=PostProcessCancelled) as run:
            result = process_batch(["a", "b"])
        run.assert_called_once()
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["failed"], [])


class OutputFolderTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.addCleanup(self.root.destroy)
        self.root.withdraw()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.settings = self.tmp / "settings.json"
        self.base = self.tmp / "app"
        self.base.mkdir()
        for target, value in (("gijiroku.gui.SETTINGS_PATH", str(self.settings)),
                              ("gijiroku.gui.BASE_DIR", str(self.base))):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _gui(self, root=None):
        with (patch.object(MeetingRecorderGUI, "_enumerate_audio_devices"),
              patch.object(MeetingRecorderGUI, "_populate_audio_listbox"),
              patch.object(MeetingRecorderGUI, "_detect_monitors"),
              patch.object(MeetingRecorderGUI, "_tick_level_meter")):
            return MeetingRecorderGUI(root or self.root)

    def test_choice_is_temporary_until_saved_as_default(self):
        target = self.tmp / "会議"
        target.mkdir()
        gui = self._gui()
        self.assertEqual(gui._output_root(), str(self.base))
        with patch("gijiroku.gui.filedialog.askdirectory", return_value=str(target)):
            gui._choose_output_dir()
        self.assertEqual(gui.entry_output.get(), str(target))
        gui._save_settings()   # an unrelated save must not persist the choice
        self.assertEqual(json.loads(self.settings.read_text(encoding="utf-8"))["output_dir"], "")

        gui._save_output_dir_as_default()
        self.assertEqual(str(gui.btn_default_output.cget("state")), "disabled")
        reopened = self._gui(tk.Toplevel(self.root))
        self.assertEqual(reopened._output_root(), str(target))

    def test_recordings_in_the_output_folder_are_listed(self):
        gui = self._gui()
        gui.OUTPUT_DIR = str(self.tmp / "out")
        _recording(self.base, "20261220_100000_old")
        newest = _recording(gui.OUTPUT_DIR, "20261221_100000_new")
        self.assertEqual({r["name"] for r in gui._scan_recordings()},
                         {"20261220_100000_old", "20261221_100000_new"})
        gui._load_latest_recording_shortcut()
        self.assertEqual(gui._last_record_dir, str(newest))

    def test_unavailable_output_folder_is_reported(self):
        blocker = self.tmp / "file"
        blocker.write_text("x", encoding="utf-8")
        gui = self._gui()
        with patch("gijiroku.gui.messagebox.showerror") as error:
            self.assertFalse(gui._output_dir_ready(str(blocker / "sub")))
        error.assert_called_once()

    def test_batch_dialog_starts_with_every_unprocessed_recording(self):
        parent = self.tmp / "親 フォルダ"
        fresh = _recording(parent, "a {new}")
        live = _recording(parent, "b live", "リアルタイム faster-whisper (base)")
        _recording(parent, "c done", "faster-whisper (base)")
        gui = self._gui()
        with (patch("gijiroku.gui.filedialog.askdirectory", return_value=str(parent)),
              patch.object(tk.Toplevel, "grab_set"), patch.object(gui, "_start_batch") as start):
            gui._run_batch()
            dialog = next(w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel)
                          and "一括処理" in w.title())
            pending = [dialog]
            while pending:
                widget = pending.pop()
                pending.extend(widget.winfo_children())
                if widget.winfo_class() == "TButton" and "2件を処理" in widget.cget("text"):
                    widget.invoke()
                    break
        start.assert_called_once_with([str(fresh), str(live)])

    def test_default_output_dir_and_long_names(self):
        with override_app_settings({"output_dir": str(self.tmp)}):
            self.assertEqual(default_output_dir(), str(self.tmp))
        self.assertEqual(recording_dir_name("C:\\r", "20261220_100000", "定例"),
                         "20261220_100000_定例")
        root, name = "C:\\" + "r" * 60, "会" * 200
        full = os.path.join(root, recording_dir_name(root, "20261220_100000", name),
                            report_filename(name, "html"))
        self.assertLess(len(full), 260)


if __name__ == "__main__":
    unittest.main()
