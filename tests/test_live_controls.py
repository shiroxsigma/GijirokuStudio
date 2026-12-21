"""Tests for window-title auto-fill and mid-recording mode/audio switching."""
import queue
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from gijiroku.asr.fast import FastASREvent
from gijiroku.audio.clock import CapturePacket
from gijiroku.audio.pipeline import FRAMES as AUDIO_FRAMES, RATE as AUDIO_RATE, RecordingProcessor
from gijiroku.gui import MeetingRecorderGUI, _EOF


class _FakeWidget:
    def __init__(self, initial=""):
        self.value = initial
        self.values = []

    def delete(self, _start, _end):
        self.value = ""

    def insert(self, _index, text):
        self.value += text

    def get(self):
        return self.value

    def configure(self, **kwargs):
        if "values" in kwargs:
            self.values = list(kwargs["values"])

    def set(self, value):
        self.value = value


class _FakeListbox:
    def __init__(self):
        self.items = []
        self.selected = set()

    def delete(self, _start, _end):
        self.items.clear()
        self.selected.clear()

    def insert(self, _end, text):
        self.items.append(text)

    def selection_set(self, index):
        self.selected.add(index)

    def selection_clear(self, _start, _end):
        self.selected.clear()

    def curselection(self):
        return tuple(sorted(self.selected))


class WindowNameAutoFillTests(unittest.TestCase):
    def test_picking_window_overwrites_existing_meeting_name_and_strips_app_suffix(self):
        gui = MeetingRecorderGUI.__new__(MeetingRecorderGUI)
        gui.root = Mock()
        gui.preview = Mock()
        gui.preview.control = object()
        gui._monitor_choices = ["全画面"]
        gui.combo_monitor = _FakeWidget("全画面")
        gui.entry_meeting = _FakeWidget("古い会議名")
        gui._update_region_label = Mock()
        gui._log = Mock()

        with patch("gijiroku.gui.pick_window", return_value=("定例ミーティング  \n  | Microsoft Teams", 12345)):
            gui._pick_record_window()

        self.assertEqual(gui.entry_meeting.get(), "定例ミーティング")
        self.assertEqual(gui.combo_monitor.get(), "ウィンドウ: 定例ミーティング  \n  | Microsoft Teams")
        gui.preview.start_window.assert_called_once_with("定例ミーティング  \n  | Microsoft Teams", 12345)

    def test_clean_window_meeting_name_handles_browsers_and_keeps_bare_app_name(self):
        from gijiroku.paths import clean_window_meeting_name
        self.assertEqual(
            clean_window_meeting_name("企画レビュー - 他 3 ページ - 職場 - Microsoft\u200b Edge"),
            "企画レビュー",
        )
        self.assertEqual(
            clean_window_meeting_name("Q4 Sync - Google Chrome"),
            "Q4 Sync",
        )
        self.assertEqual(
            clean_window_meeting_name("Microsoft Teams"),
            "Microsoft Teams",
        )

    def test_show_recording_done_dialog_offers_quick_open_when_html_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            html_path = Path(tmp) / "meeting_report_定例.html"
            html_path.write_text("<h1>定例</h1>", encoding="utf-8")
            gui = MeetingRecorderGUI.__new__(MeetingRecorderGUI)
            gui.root = Mock()
            gui.btn_open_last_html = Mock()
            gui._last_report_html = None

            with patch("gijiroku.gui.messagebox.askyesno", return_value=True) as ask, \
                 patch("gijiroku.gui.os.startfile") as startfile:
                gui._show_recording_done_dialog(42.0, tmp, str(html_path))

            ask.assert_called_once()
            startfile.assert_called_once_with(str(html_path))
            self.assertEqual(gui._last_report_html, str(html_path))


class LiveSubtitleModeSwitchTests(unittest.TestCase):
    def test_switch_live_transcription_on_off_and_on_keeps_offset_and_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            gui = MeetingRecorderGUI.__new__(MeetingRecorderGUI)
            gui.root = Mock()
            gui.root.after = lambda _delay, fn, *args: fn(*args)
            gui._log = Mock()
            gui.label_status = Mock()
            gui.is_recording = True
            gui._recording_dir = tmp
            gui._record_start = time.time() - 12.5
            gui._recording_separate = False
            gui._recording_used_realtime = False
            gui.REALTIME_BACKEND = "fast_ja_en"
            gui.TARGET_RATE = AUDIO_RATE
            gui.TRANSCRIBE_RATE = 16000
            gui.transcribe_queue = None
            gui.transcribe_role_queues = {}
            gui._transcribe_thread = None
            gui._transcribe_stop_event = threading.Event()
            gui._transcribe_lock = threading.Lock()
            gui._transcribe_offset_samples = 0
            gui._audio_finished = threading.Event()
            gui._fast_final_segments = []
            gui._fast_refined_segments = []
            gui.transcription_file = None
            gui.refined_transcription_file = None
            gui.transcriber = None
            gui._translation_worker = None
            gui._stop_translation = Mock()

            started_calls = []

            def _fake_start(dir_name, *, append=False):
                started_calls.append((dir_name, append, gui._transcribe_offset_samples))
                gui._transcribe_stop_event.clear()
                gui.transcriber = Mock()
                gui.transcriber.pending_refinement_count = 0
                gui.transcriber.drain_deferred_refinements.return_value = []
                gui.transcription_file = open(
                    Path(dir_name) / "transcription.txt", "a" if append else "w", encoding="utf-8")
                gui.refined_transcription_file = open(
                    Path(dir_name) / "transcription_refined.txt", "a" if append else "w", encoding="utf-8")
                worker = threading.Thread(
                    target=lambda: gui._transcribe_stop_event.wait(2.0), daemon=True)
                worker.start()
                gui._transcribe_thread = worker

            gui._transcription_start = _fake_start

            # Turn ON mid-recording -> append=False, positive sample offset.
            gui._switch_live_transcription(True)
            self.assertEqual(len(started_calls), 1)
            self.assertFalse(started_calls[0][1])
            self.assertGreater(started_calls[0][2], 10 * 16000)
            self.assertIsNotNone(gui.transcribe_queue)
            self.assertTrue(gui._recording_used_realtime)

            # Record a fast event and verify offset is applied to timestamps.
            gui._leakage_guard = Mock(is_leakage=lambda _t: False)
            gui._publish_transcript = Mock()
            gui._rt_lang = "ja"
            gui._rt_detected_lang = "ja"
            gui._transcribe_start = time.time()
            ev = FastASREvent("final", "途中から字幕", "ja", 16000, 32000)
            gui._record_fast_results([ev])
            self.assertGreater(ev.start_sample, 11 * 16000)

            # Turn OFF mid-recording -> stops worker, clears queues, keeps segments.
            gui._switch_live_transcription(False)
            self.assertIsNone(gui._transcribe_thread)
            self.assertIsNone(gui.transcribe_queue)
            self.assertEqual(len(gui._fast_final_segments), 1)

            # Turn ON again -> opens files in append mode.
            gui._switch_live_transcription(True)
            self.assertEqual(len(started_calls), 2)
            self.assertTrue(started_calls[1][1])

            # Clean stop.
            gui._switch_live_transcription(False)


class LiveAudioDeviceSwitchTests(unittest.TestCase):
    def test_reconfigure_keeps_unchanged_mic_and_swaps_speaker_on_live_timeline(self):
        gui = MeetingRecorderGUI.__new__(MeetingRecorderGUI)
        gui.root = Mock()
        gui.root.after = lambda _delay, fn, *args: fn(*args)
        gui._log = Mock()
        gui.is_recording = True
        gui.stop_event = threading.Event()
        gui._audio_finished = threading.Event()
        gui.TARGET_RATE = AUDIO_RATE
        gui.AUDIO_GAIN = 1.0
        gui.ECHO_DELAY_MS = 0
        gui.AUDIO_DIAGNOSTIC_SECONDS = 0
        gui._audio_packets = 0
        gui._queue_overflow_count = 0
        gui._audio_origin = time.monotonic()
        gui._audio_stop_time = None
        gui._audio_error = None
        gui._recording_dir = None
        gui._microphone_gate = None
        gui.transcribe_queue = None
        gui.transcribe_role_queues = {}
        gui._audio_level = 0.0

        dev_spk_a = {"kind": "speaker", "name": "Speaker A [Loopback]", "api": "WASAPI"}
        dev_spk_b = {"kind": "speaker", "name": "Speaker B [Loopback]", "api": "WASAPI"}
        dev_mic = {"kind": "mic", "name": "Headset Mic", "api": "WASAPI"}

        gui._recording_processor = RecordingProcessor(["speaker", "mic"], 1.0, 0)
        q_spk_a = queue.Queue()
        q_mic = queue.Queue()
        q_spk_b = queue.Queue()
        act_a = threading.Event(); act_a.set()
        act_mic = threading.Event(); act_mic.set()
        act_b = threading.Event(); act_b.set()
        t_a = Mock()
        t_mic = Mock()
        t_b = Mock()

        slot_a = {"key": gui._audio_device_slot_key(dev_spk_a), "dev": dev_spk_a,
                  "active": act_a, "queue": q_spk_a, "thread": t_a}
        slot_mic = {"key": gui._audio_device_slot_key(dev_mic), "dev": dev_mic,
                    "active": act_mic, "queue": q_mic, "thread": t_mic}
        slot_state = {"slots": [slot_a, slot_mic], "retired": [], "devices": [dev_spk_a, dev_mic]}

        started = []

        def _fake_start_slot(dev, _speakers):
            started.append(dev["name"])
            return {"key": gui._audio_device_slot_key(dev), "dev": dict(dev),
                    "active": act_b, "queue": q_spk_b, "thread": t_b}

        gui._start_audio_slot = _fake_start_slot

        written_other = bytearray()
        gui._write_audio = lambda _raw, roles: written_other.extend(roles["相手"])

        reconfig_q = queue.Queue()
        active = threading.Event(); active.set()
        mixer = threading.Thread(
            target=gui._mixer_loop_n,
            args=(active, [q_spk_a, q_mic], [dev_spk_a, dev_mic]),
            kwargs={"reconfig_queue": reconfig_q, "slot_state": slot_state},
            daemon=True,
        )
        mixer.start()

        # Request swap from Speaker A -> Speaker B while keeping Headset Mic.
        reconfig_q.put([dev_spk_b, dev_mic])
        deadline = time.monotonic() + 2.0
        while not started and time.monotonic() < deadline:
            time.sleep(0.01)

        self.assertEqual(started, ["Speaker B [Loopback]"])
        self.assertFalse(act_a.is_set())          # old speaker stopped
        self.assertTrue(act_mic.is_set())         # unchanged mic kept running
        self.assertIn(t_a, slot_state["retired"])
        self.assertEqual([d["name"] for d in slot_state["devices"]],
                         ["Speaker B [Loopback]", "Headset Mic"])

        # Feed audible audio on new Speaker B and verify it reaches the recording output.
        now = time.monotonic()
        tone = np.full((AUDIO_FRAMES * 6, 2), 0.3, dtype=np.float32)
        q_spk_b.put(CapturePacket(now, AUDIO_RATE, tone))
        time.sleep(0.32)

        gui._audio_stop_time = time.monotonic()
        gui.stop_event.set()
        active.clear()
        q_spk_b.put(_EOF)
        q_mic.put(_EOF)
        mixer.join(timeout=3)

        self.assertFalse(mixer.is_alive())
        other_samples = np.frombuffer(written_other, dtype=np.int16)
        self.assertGreater(int(np.max(np.abs(other_samples))), 2000)

    def test_refresh_preserves_live_selection_and_meeting_preset_applies_live(self):
        gui = MeetingRecorderGUI.__new__(MeetingRecorderGUI)
        gui.is_recording = True
        gui._log = Mock()
        gui.listbox_audio = _FakeListbox()
        gui._audio_reconfig_queue = queue.Queue()
        dev_spk1 = {"kind": "speaker", "name": "HDMI Display [Loopback]", "api": "WASAPI", "is_default": False}
        dev_spk2 = {"kind": "speaker", "name": "Headphones [Loopback]", "api": "WASAPI", "is_default": True}
        dev_mic = {"kind": "mic", "name": "USB Mic", "api": "WASAPI", "is_default": True}
        gui._recording_selected_audio = [dev_spk1, dev_mic]

        def _enum():
            gui._audio_devices = [dev_spk1, dev_spk2, dev_mic]

        gui._enumerate_audio_devices = _enum
        gui._refresh_audio_devices()
        # Preserves currently recording devices (dev_spk1 + dev_mic) rather than resetting.
        self.assertEqual(gui.listbox_audio.curselection(), (0, 2))

        # Clicking "all speakers + headset mic" during recording selects all speakers + mic and queues swap.
        gui._select_meeting_audio()
        queued = gui._audio_reconfig_queue.get_nowait()
        self.assertEqual([d["name"] for d in queued],
                         ["HDMI Display [Loopback]", "Headphones [Loopback]", "USB Mic"])


if __name__ == "__main__":
    unittest.main()
