"""Tests for generic screen-share follow, hotkey capture switch, Whisper CUDA fallback, and server polling."""
import queue
import threading
import unittest
from unittest.mock import Mock, patch

from gijiroku.asr import whisper as whisper_mod
from gijiroku.gui import MeetingRecorderGUI
from gijiroku.server_client import ServerClientError, get_status
from gijiroku.share_follow import classify_share_bar, detect_share_source


class ShareFollowClassifierTests(unittest.TestCase):
    def test_classify_share_bar_supports_teams_zoom_and_browsers(self):
        self.assertEqual(
            classify_share_bar("ms-teams.exe", "TeamsWebView", "共有コントロール バー | Microsoft Teams"),
            "teams",
        )
        self.assertEqual(
            classify_share_bar("teams.exe", "TeamsWebView", "Sharing control bar | Microsoft Teams"),
            "teams",
        )
        self.assertEqual(
            classify_share_bar("Zoom.exe", "ZPFloatVideoWndClass", "画面の共有中"),
            "zoom",
        )
        self.assertEqual(
            classify_share_bar("zoom.exe", "Other", "You are screen sharing"),
            "zoom",
        )
        self.assertEqual(
            classify_share_bar("chrome.exe", "Chrome_WidgetWin_1", "meet.google.com が画面を共有しています"),
            "browser",
        )
        self.assertEqual(
            classify_share_bar("msedge.exe", "Chrome_WidgetWin_1", "meet.google.com is sharing your screen"),
            "browser",
        )
        # Normal windows must not trigger sharing detection.
        self.assertIsNone(classify_share_bar("ms-teams.exe", "TeamsWebView", "週次定例 | Microsoft Teams"))
        self.assertIsNone(classify_share_bar("chrome.exe", "Chrome_WidgetWin_1", "Google Meet - 定例"))
        self.assertIsNone(classify_share_bar("notepad.exe", "Notepad", "共有コントロール バー"))

    def test_detect_share_source_resolves_teams_window_and_generic_monitors(self):
        mon = {"left": 0, "top": 0, "width": 1920, "height": 1080}

        # Teams window share (border smaller than monitor) -> resolves exact window.
        with (patch("gijiroku.share_follow.find_share_bar", return_value=("teams", 101)),
              patch("gijiroku.share_follow.monitor_rect_of", return_value=mon),
              patch("gijiroku.share_follow.find_teams_share_border", return_value=(100, 100, 1100, 800)),
              patch("gijiroku.share_follow.find_shared_window", return_value=("資料.pptx - PowerPoint", 202))):
            self.assertEqual(detect_share_source(), ("window", ("資料.pptx - PowerPoint", 202)))

        # Teams full-monitor share -> returns monitor rect.
        with (patch("gijiroku.share_follow.find_share_bar", return_value=("teams", 101)),
              patch("gijiroku.share_follow.monitor_rect_of", return_value=mon),
              patch("gijiroku.share_follow.find_teams_share_border", return_value=(0, 0, 1920, 1080))):
            self.assertEqual(detect_share_source(), ("monitor", mon))

        # Zoom / browser sharing bar -> returns shared monitor rect.
        for provider in ("zoom", "browser"):
            with (patch("gijiroku.share_follow.find_share_bar", return_value=(provider, 303)),
                  patch("gijiroku.share_follow.monitor_rect_of", return_value=mon)):
                self.assertEqual(detect_share_source(), ("monitor", mon))


class GuiShareFollowAndHotkeyTests(unittest.TestCase):
    def _make_gui(self):
        gui = MeetingRecorderGUI.__new__(MeetingRecorderGUI)
        gui.root = Mock()
        gui.root.after.return_value = "timer-id"
        gui.preview = Mock()
        gui.btn_switch_target = Mock()
        gui._log = Mock()
        gui.is_recording = True
        gui.SHARE_FOLLOW_ENABLED = True
        gui._share_manual_override = False
        gui._share_follow_timer = None
        gui._recording_window = ("定例 | Teams", 10)
        gui._recording_rect = None
        gui._capture_base_source = ("window", ("定例 | Teams", 10))
        gui._capture_active_source = ("window", ("定例 | Teams", 10))
        return gui

    def test_auto_follow_switches_on_share_and_restores_when_stopped(self):
        gui = self._make_gui()
        shared_mon = {"left": 1920, "top": 0, "width": 1920, "height": 1080}

        with patch("gijiroku.gui.detect_share_source", return_value=("monitor", shared_mon)):
            gui._tick_share_follow()
        self.assertIsNone(gui._recording_window)
        self.assertEqual(gui._recording_rect, shared_mon)
        gui.preview.show_monitor.assert_called_once()

        with patch("gijiroku.gui.detect_share_source", return_value=None):
            gui._tick_share_follow()
        self.assertEqual(gui._recording_window, ("定例 | Teams", 10))
        self.assertIsNone(gui._recording_rect)
        gui.preview.start_window.assert_called_once_with("定例 | Teams", 10)

    def test_hotkey_toggle_overrides_auto_follow_and_restores_on_second_press(self):
        gui = self._make_gui()
        slide_win = ("window", ("発表資料.pptx - PowerPoint", 99))

        with patch("gijiroku.gui.active_foreground_target", return_value=slide_win):
            gui._toggle_share_source()
        self.assertTrue(gui._share_manual_override)
        self.assertEqual(gui._recording_window, ("発表資料.pptx - PowerPoint", 99))

        # Auto-follow must not clobber an explicit hotkey override.
        with patch("gijiroku.gui.detect_share_source", return_value=None):
            gui._tick_share_follow()
        self.assertEqual(gui._recording_window, ("発表資料.pptx - PowerPoint", 99))

        # Pressing hotkey again reverts to the original meeting target.
        gui._toggle_share_source()
        self.assertFalse(gui._share_manual_override)
        self.assertEqual(gui._recording_window, ("定例 | Teams", 10))


class WhisperCudaFallbackTests(unittest.TestCase):
    def test_cuda_unavailable_falls_back_to_cpu_int8(self):
        fake_cls = Mock()
        fake_mod = Mock(WhisperModel=fake_cls)
        with (patch.object(whisper_mod, "_cuda_usable", return_value=False),
              patch.dict("sys.modules", {"faster_whisper": fake_mod})):
            whisper_mod.load_whisper_model("large-v3-turbo", "cuda", "float16")
        fake_cls.assert_called_once_with("large-v3-turbo", device="cpu", compute_type="int8")


class ServerAutoPollTests(unittest.TestCase):
    def test_get_status_delegates_get_request(self):
        with patch("gijiroku.server_client._request", return_value={"id": "abc", "state": "running"}) as req:
            state = get_status("http://127.0.0.1:8443", "tok_123", "abc")
        self.assertEqual(state, {"id": "abc", "state": "running"})
        req.assert_called_once_with("http://127.0.0.1:8443", "tok_123", "abc", "GET")

    def test_server_poll_worker_reports_transitions_until_completed(self):
        stop_evt = threading.Event()
        q = queue.SimpleQueue()
        responses = iter([
            {"id": "j1", "state": "queued"},
            {"id": "j1", "state": "running"},
            {"id": "j1", "state": "completed"},
        ])
        with patch("gijiroku.gui.get_status", side_effect=lambda *_: next(responses)):
            MeetingRecorderGUI._server_poll_worker(
                "http://127.0.0.1:8443", "tok_123", "j1", stop_evt, q, interval=0.01
            )
        events = []
        while not q.empty():
            events.append(q.get_nowait())
        self.assertEqual([(k, p["state"]) for k, p in events],
                         [("state", "queued"), ("state", "running"), ("state", "completed")])

    def test_server_poll_worker_stops_after_consecutive_errors(self):
        stop_evt = threading.Event()
        q = queue.SimpleQueue()
        with patch("gijiroku.gui.get_status", side_effect=ServerClientError("offline")):
            MeetingRecorderGUI._server_poll_worker(
                "http://127.0.0.1:8443", "tok_123", "j1", stop_evt, q, interval=0.01
            )
        self.assertEqual(q.get_nowait(), ("error", "offline"))


if __name__ == "__main__":
    unittest.main()
