"""Haas-ja refine routing and audio splitting (model-free unless installed)."""
import unittest
from unittest.mock import Mock, patch

import numpy as np

from gijiroku.asr.fast import FastASREvent, FastJapaneseEnglishASR
from gijiroku.asr.haas import (HaasJapaneseASR, MAX_SEGMENT_SECONDS, SAMPLE_RATE,
                               haas_installed, haas_model_dir, split_long)
from gijiroku.paths import MODELS_DIR
from gijiroku.postprocess.transcribe import FAST_BACKENDS, POSTPROCESS_BACKENDS


class HaasRefineTests(unittest.TestCase):
    def make_session(self, haas=None):
        session = object.__new__(FastJapaneseEnglishASR)
        session.replacements = {}
        if haas is not None:
            session.haas = haas
        vad = Mock()
        vad.empty.return_value = True
        vad.is_speech_detected.return_value = False
        session._make_vad = lambda: vad
        session._init_session()
        session._decode_lang = Mock(return_value="reazon text")
        self.addCleanup(session.close_deferred_refinements)
        return session

    def refine(self, session, lang, fast_text="draft"):
        event = FastASREvent("refine", fast_text, lang, 0, SAMPLE_RATE)
        return session._refine_event(event, np.zeros(SAMPLE_RATE, dtype=np.float32))

    def test_japanese_refine_uses_haas_when_available(self):
        haas = Mock()
        haas.transcribe.return_value = "Haasの清書です。"
        session = self.make_session(haas)
        self.assertEqual(self.refine(session, "ja").text, "Haasの清書です。")
        haas.transcribe.assert_called_once()
        session._decode_lang.assert_not_called()

    def test_english_refine_keeps_parakeet(self):
        haas = Mock()
        session = self.make_session(haas)
        self.assertEqual(self.refine(session, "en").text, "reazon text")
        haas.transcribe.assert_not_called()
        session._decode_lang.assert_called_once()

    def test_without_haas_refine_uses_reazonspeech(self):
        session = self.make_session()
        self.assertIsNone(session.haas)
        self.assertEqual(self.refine(session, "ja").text, "reazon text")

    def test_glossary_replacements_apply_to_haas_output(self):
        haas = Mock()
        haas.transcribe.return_value = "ぎじろくスタジオで確認します。"
        session = self.make_session(haas)
        session.replacements = {"ぎじろくスタジオ": "GijirokuStudio"}
        self.assertEqual(self.refine(session, "ja").text, "GijirokuStudioで確認します。")

    def test_much_shorter_haas_result_keeps_the_live_final(self):
        haas = Mock()
        haas.transcribe.return_value = "短い"
        session = self.make_session(haas)
        long_final = "これはかなり長いライブ確定字幕のテキストです"
        self.assertEqual(self.refine(session, "ja", long_final).text, long_final)

    def test_cloned_role_session_shares_haas(self):
        haas = Mock()
        session = self.make_session(haas)
        session.haas_live = True
        for name in ("sherpa", "models_dir", "threads", "hotwords_file", "reazon",
                     "parakeet", "lid", "punctuator", "_min_silence", "_max_speech"):
            setattr(session, name, None)
        with patch.object(FastJapaneseEnglishASR, "_make_vad", lambda self: Mock()):
            clone = session.clone_session()
        self.assertIs(clone.haas, haas)
        self.assertTrue(clone.haas_live)

    def test_realtime_haas_backend_is_registered(self):
        from gijiroku.gui import FAST_REALTIME_BACKENDS, REALTIME_BACKENDS
        self.assertIn("haas_ja", [value for _, value in REALTIME_BACKENDS])
        self.assertIn("haas_ja", FAST_REALTIME_BACKENDS)

    def test_haas_live_uses_haas_for_japanese_partials_and_finals(self):
        from types import SimpleNamespace
        haas = Mock()
        haas.transcribe.return_value = "ぎじろくスタジオの途中字幕。"
        session = self.make_session(haas)
        session.haas_live = True
        session.replacements = {"ぎじろくスタジオ": "GijirokuStudio"}
        # Restore real _decode_lang so haas_live routing is exercised directly.
        session._decode_lang = FastJapaneseEnglishASR._decode_lang.__get__(session)
        session._decode = Mock(return_value="should not be used")
        session.reazon = Mock()
        session.parakeet = Mock()

        sr = SAMPLE_RATE
        chunk = np.zeros(session.window_size, dtype=np.float32)
        session.vad.is_speech_detected.return_value = True
        session.vad.current_segment = SimpleNamespace(
            samples=np.ones(8 * sr, dtype=np.float32) * 0.1)

        partials = []
        # 65 chunks ~= 2.08 s -> at 1.5 s cadence only 1 Japanese partial should fire.
        for _ in range(65):
            partials.extend(session.accept(chunk, lang_hint="ja"))

        self.assertEqual(len(partials), 1)
        self.assertEqual(partials[0].kind, "partial")
        self.assertEqual(partials[0].text, "GijirokuStudioの途中字幕。")
        # Partial draft window is capped to haas_partial_window (5.0 s).
        passed_audio = haas.transcribe.call_args.args[0]
        self.assertEqual(len(passed_audio), int(session.haas_partial_window * sr))
        session._decode.assert_not_called()

        # English partials keep using Parakeet without invoking Haas.
        haas.transcribe.reset_mock()
        session._decode.return_value = "english draft"
        session._last_partial = 0
        en_events = session.accept(chunk, lang_hint="en")
        self.assertEqual([(e.kind, e.language, e.text) for e in en_events],
                         [("partial", "en", "english draft")])
        haas.transcribe.assert_not_called()
        session._decode.assert_called_once()

    def test_haas_live_single_utterance_refine_skips_redundant_haas_call(self):
        haas = Mock()
        haas.transcribe.return_value = "単発の発話です。"
        session = self.make_session(haas)
        session.haas_live = True
        sr = SAMPLE_RATE
        session._push_history(np.zeros(3 * sr, dtype=np.float32))
        session._group = [(sr, 2 * sr, "ja", "単発の発話です。")]

        events = session._refine(force=True)
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0].kind, events[0].text), ("refine", "単発の発話です。"))
        haas.transcribe.assert_not_called()

        # Multiple utterances in one group are refined together with Haas.
        session._group = [
            (sr, 2 * sr, "ja", "一つ目。"),
            (2 * sr, 3 * sr, "ja", "二つ目。"),
        ]
        haas.transcribe.return_value = "一つ目と二つ目をまとめた清書。"
        events = session._refine(force=True)
        self.assertEqual(events[0].text, "一つ目と二つ目をまとめた清書。")
        haas.transcribe.assert_called_once()

    def test_haas_live_pads_utterance_edges_without_overlapping_previous_final(self):
        from types import SimpleNamespace
        haas = Mock()
        haas.transcribe.side_effect = ["一発目。", "二発目。"]
        session = self.make_session(haas)
        session.haas_live = True
        session._decode_lang = FastJapaneseEnglishASR._decode_lang.__get__(session)
        sr = SAMPLE_RATE
        # 5 seconds of distinct ramp values so we can verify exact slice boundaries.
        history = np.arange(5 * sr, dtype=np.float32)
        session._push_history(history)

        class _FakeVad:
            def __init__(self, segs):
                self._segs = list(segs)

            def empty(self):
                return not self._segs

            @property
            def front(self):
                return self._segs[0]

            def pop(self):
                self._segs.pop(0)

        # Utterance 1: 1.0s..2.0s -> padded to 0.75s..2.15s
        # Utterance 2: 2.1s..3.0s -> before-pad clamped to previous final end (2.0s), after-pad to 3.15s
        session.vad = _FakeVad([
            SimpleNamespace(start=1 * sr, samples=history[1 * sr:2 * sr]),
            SimpleNamespace(start=int(2.1 * sr), samples=history[int(2.1 * sr):3 * sr]),
        ])
        events = session._drain(lang_hint="ja")
        self.assertEqual([e.text for e in events], ["一発目。", "二発目。"])
        first_audio = haas.transcribe.call_args_list[0].args[0]
        second_audio = haas.transcribe.call_args_list[1].args[0]
        self.assertEqual(int(first_audio[0]), int(0.75 * sr))
        self.assertEqual(int(first_audio[-1]), int(2.15 * sr) - 1)
        self.assertEqual(int(second_audio[0]), 2 * sr)
        self.assertEqual(int(second_audio[-1]), int(3.15 * sr) - 1)

    def test_haas_realtime_backend_keeps_partials_disabled_in_both_mode(self):
        from types import SimpleNamespace
        from gijiroku.gui import MeetingRecorderGUI

        gui = MeetingRecorderGUI.__new__(MeetingRecorderGUI)
        gui.root = Mock()
        gui.REALTIME_BACKEND = "haas_ja"
        gui.REALTIME_CAPTION_MODE = "both"
        gui._asr_load_level = 0
        gui._asr_backlog_check = None
        session = SimpleNamespace(partials_enabled=True, defer_refinement=False)
        q = SimpleNamespace(pending_seconds=0.0)

        gui._update_asr_load({"": q}, {"": session})
        self.assertFalse(session.partials_enabled)

        gui.REALTIME_CAPTION_MODE = "partial_only"
        gui._update_asr_load({"": q}, {"": session})
        self.assertTrue(session.partials_enabled)

    def test_accept_avoids_copying_current_segment_every_frame_in_final_only(self):
        haas = Mock()
        session = self.make_session(haas)
        session.haas_live = True
        session.partials_enabled = False
        session._identify = Mock(return_value="ja")
        sr = SAMPLE_RATE

        class _CountingVad:
            def __init__(self):
                self.segment_reads = 0
                self._buf = []

            def accept_waveform(self, chunk):
                self._buf.append(chunk)

            def is_speech_detected(self):
                return True

            @property
            def current_segment(self):
                self.segment_reads += 1
                from types import SimpleNamespace
                return SimpleNamespace(samples=np.concatenate(self._buf))

            def empty(self):
                return True

        # With explicit Japanese hint and partials disabled, current_segment is never read.
        vad_ja = _CountingVad()
        session.vad = vad_ja
        session.accept(np.zeros(5 * sr, dtype=np.float32), lang_hint="ja")
        self.assertEqual(vad_ja.segment_reads, 0)

        # With auto language detection and partials disabled, current_segment is read once for LID.
        session._init_session = lambda: None
        session._speech_samples = 0
        session._early_lang = None
        vad_auto = _CountingVad()
        session.vad = vad_auto
        session.accept(np.zeros(5 * sr, dtype=np.float32), lang_hint=None)
        self.assertEqual(vad_auto.segment_reads, 1)
        session._identify.assert_called_once()

    def test_postprocess_backend_is_registered(self):
        self.assertIn("haas_ja", POSTPROCESS_BACKENDS)
        self.assertIn("haas_ja", FAST_BACKENDS)

    def test_haas_only_ja_skips_reazonspeech_and_keeps_short_haas_result(self):
        haas = Mock(return_value=None)
        haas.transcribe.return_value = "了解。"
        session = self.make_session(haas)
        session.haas_only_ja = True
        sr = SAMPLE_RATE
        speech = np.ones(sr, dtype=np.float32) * 0.1
        session._push_history(np.zeros(2 * sr, dtype=np.float32))

        class _FakeVad:
            def __init__(self, segs):
                self._segs = list(segs)

            def empty(self):
                return not self._segs

            @property
            def front(self):
                return self._segs[0]

            def pop(self):
                self._segs.pop(0)

            def is_speech_detected(self):
                return False

            def accept_waveform(self, _chunk):
                pass

            def flush(self):
                pass

        from types import SimpleNamespace
        session.vad = _FakeVad([SimpleNamespace(start=sr, samples=speech)])
        events = session.flush(lang_hint="ja")
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0].kind, events[0].language, events[0].text),
                         ("refine", "ja", "了解。"))
        session._decode_lang.assert_not_called()
        haas.transcribe.assert_called_once()

    def test_haas_only_ja_flushes_on_code_switch_so_japanese_still_uses_haas(self):
        haas = Mock()
        haas.transcribe.return_value = "日本語です。"
        session = self.make_session(haas)
        session.haas_only_ja = True
        session._decode_lang = Mock(return_value="English part.")
        sr = SAMPLE_RATE
        session._push_history(np.zeros(4 * sr, dtype=np.float32))
        langs = iter(["ja", "en"])
        session._identify = lambda _s: next(langs)

        class _FakeVad:
            def __init__(self, segs):
                self._segs = list(segs)

            def empty(self):
                return not self._segs

            @property
            def front(self):
                return self._segs[0]

            def pop(self):
                self._segs.pop(0)

            def is_speech_detected(self):
                return False

            def accept_waveform(self, _chunk):
                pass

            def flush(self):
                pass

        from types import SimpleNamespace
        session.vad = _FakeVad([
            SimpleNamespace(start=0, samples=np.ones(2 * sr, dtype=np.float32)),
            SimpleNamespace(start=2 * sr, samples=np.ones(2 * sr, dtype=np.float32)),
        ])
        # Avoid language-stability hysteresis requiring 2 segments on switch
        session._stable_language = lambda lang, _sec: lang
        events = session.flush(lang_hint=None)
        refines = [e for e in events if e.kind == "refine"]
        self.assertEqual([(e.language, e.text) for e in refines],
                         [("ja", "日本語です。"), ("en", "English part.")])
        haas.transcribe.assert_called_once()


class SplitLongTests(unittest.TestCase):
    def test_short_audio_is_one_segment(self):
        wave = np.ones(10 * SAMPLE_RATE, dtype=np.float32)
        parts = list(split_long(wave))
        self.assertEqual(len(parts), 1)
        self.assertEqual(len(parts[0]), len(wave))

    def test_concurrent_haas_transcribe_calls_are_serialized(self):
        import threading
        import time

        model = object.__new__(HaasJapaneseASR)
        model._lock = threading.Lock()
        active = 0
        max_active = 0

        def fake_features(_seg):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            time.sleep(0.05)
            active -= 1
            return None, 0

        model._features = fake_features
        model._encode = lambda _f, _n: None
        model._decode = lambda _e, _n: []
        model._detokenize = lambda _ids: "ok"

        wave = np.ones(1600, dtype=np.float32)
        results = []
        threads = [
            threading.Thread(target=lambda: results.append(model.transcribe(wave)))
            for _ in range(3)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(results, ["ok", "ok", "ok"])
        self.assertEqual(max_active, 1)

    def test_long_audio_splits_at_quiet_point_without_losing_samples(self):
        sr = SAMPLE_RATE
        wave = np.ones(75 * sr, dtype=np.float32)
        wave[25 * sr:25 * sr + 640] = 0  # quiet 40 ms inside the 22-30 s search window
        parts = list(split_long(wave))
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(p) <= MAX_SEGMENT_SECONDS * sr for p in parts))
        self.assertEqual(sum(len(p) for p in parts), len(wave))
        self.assertAlmostEqual(len(parts[0]) / sr, 25.02, delta=0.05)


@unittest.skipUnless(haas_installed(MODELS_DIR), "Haasモデル未導入 (python src/setup_haas_asr.py)")
class InstalledHaasModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.model = HaasJapaneseASR(haas_model_dir(MODELS_DIR), threads=2)

    def test_silence_and_empty_audio_give_no_text(self):
        self.assertEqual(self.model.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32)), "")
        self.assertEqual(self.model.transcribe(np.zeros(0, dtype=np.float32)), "")

    def test_very_short_audio_is_accepted(self):
        self.assertIsInstance(self.model.transcribe(np.zeros(100, dtype=np.float32)), str)

    def test_intended_mode_runs_on_installed_model(self):
        intended = HaasJapaneseASR(haas_model_dir(MODELS_DIR), threads=2, mode="intended")
        self.assertEqual(intended.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32)), "")


if __name__ == "__main__":
    unittest.main()
