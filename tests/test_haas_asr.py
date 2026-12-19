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
        for name in ("sherpa", "models_dir", "threads", "hotwords_file", "reazon",
                     "parakeet", "lid", "punctuator", "_min_silence", "_max_speech"):
            setattr(session, name, None)
        with patch.object(FastJapaneseEnglishASR, "_make_vad", lambda self: Mock()):
            clone = session.clone_session()
        self.assertIs(clone.haas, haas)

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


if __name__ == "__main__":
    unittest.main()
