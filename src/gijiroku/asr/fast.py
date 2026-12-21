"""Japanese/English streaming ASR adapted for GijirokuStudio.

Pipeline: Silero VAD -> early Whisper LID -> ReazonSpeech (ja) / Parakeet
(en), with partial drafts, Japanese punctuation, and an idle-time refine pass.
With haas_dir, the Japanese refine pass uses Haas-ja v1.5 instead of
ReazonSpeech (drafts and first finals stay on the faster ReazonSpeech); with
haas_live=True, Japanese partials and finals also run directly on Haas-ja.
"""
from __future__ import annotations

import glob
import os
import tempfile
from dataclasses import dataclass

import numpy as np


REAZON_DIR = "sherpa-onnx-zipformer-ja-en-reazonspeech-2025-01-17"
PARAKEET_DIR = "sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8"
LID_DIR = "sherpa-onnx-whisper-tiny"


@dataclass
class FastASREvent:
    kind: str                 # partial | final | refine
    text: str
    language: str
    start_sample: int = 0
    end_sample: int = 0
    speaker: str = ""
    stable_text: str = ""


class FastJapaneseEnglishASR:
    sample_rate = 16000
    window_size = 512
    partial_every = 1.0
    partial_window = 8.0
    haas_partial_every = 1.5
    haas_partial_window = 5.0
    refine_gap = 2.0
    refine_max = 25.0
    haas = None
    haas_live = False
    haas_pad_before = 0.25
    haas_pad_after = 0.15

    def __init__(self, models_dir: str, threads: int = 4,
                 min_silence: float = 0.35, max_speech: float = 12.0,
                 hotwords_file: str = "", replacements: dict | None = None,
                 haas_dir: str = "", haas_live: bool = False,
                 haas_mode: str = "verbatim", haas_device: str = "auto",
                 haas_keywords: str = ""):
        if haas_live and not haas_dir:
            from .speech_cpp import speech_cpp_installed
            if not speech_cpp_installed(models_dir):
                raise ValueError("haas_live には haas_dir が必要です")
        try:
            import sherpa_onnx
        except ImportError as exc:
            raise RuntimeError("setup_fast_asr.py を実行してください") from exc
        self.sherpa = sherpa_onnx
        self.models_dir = models_dir
        self.threads = max(1, int(threads))
        self.hotwords_file = hotwords_file
        self.replacements = replacements or {}
        self.haas_live = bool(haas_live)
        self.reazon = None if self.haas_live else self._build_reazon()
        self.parakeet = self._build_parakeet()
        self.lid = self._build_lid()
        if self.haas_live:
            self.punctuator = None
        else:
            from .punct import JapanesePunctuator
            self.punctuator = JapanesePunctuator(
                os.path.join(models_dir, "mojicast-punct-onnx"), self.threads)
        if haas_dir or self.haas_live:
            from .haas import create_haas_asr
            self.haas = create_haas_asr(
                models_dir, threads=self.threads, mode=haas_mode,
                device=haas_device, keywords=haas_keywords, haas_dir=haas_dir)

        self._min_silence = min_silence
        self._max_speech = max_speech
        self._init_session()

        silence = np.zeros(self.sample_rate, dtype=np.float32)
        self._identify(silence)
        if self.reazon is not None:
            self._decode(self.reazon, silence, "ja", punctuate=False)
        self._decode(self.parakeet, silence, "en", punctuate=False)
        if self.haas_live and self.haas is not None:
            self.haas.transcribe(silence)

    def _make_vad(self):
        vad_path = self._required(os.path.join(self.models_dir, "silero_vad.onnx"), "VAD")
        cfg = self.sherpa.VadModelConfig(
            silero_vad=self.sherpa.SileroVadModelConfig(
                model=vad_path, min_silence_duration=self._min_silence,
                min_speech_duration=0.25, window_size=self.window_size,
                max_speech_duration=self._max_speech),
            sample_rate=self.sample_rate, num_threads=1)
        return self.sherpa.VoiceActivityDetector(cfg, buffer_size_in_seconds=60)

    def _init_session(self):
        self.vad = self._make_vad()
        self._pending = np.zeros(0, dtype=np.float32)
        self._history = np.zeros(0, dtype=np.float32)
        self._history_offset = 0
        self._audio_pos = 0
        self._speech_samples = 0
        self._last_partial = 0
        self._early_lang = None
        self._group = []
        self._last_lang = None
        self._pending_lang = None
        self._pending_lang_count = 0
        self._partial_prev = ""
        self._partial_stable = ""
        self.partials_enabled = True
        self.haas_only_ja = False
        self.defer_refinement = False
        self._last_final_end = 0
        self._last_refined_end = 0
        self._deferred_audio = None
        self._deferred_groups = []

    def clone_session(self):
        """New independent VAD/timeline sharing the heavy recognizers."""
        other = self.__class__.__new__(self.__class__)
        for name in ("sherpa", "models_dir", "threads", "hotwords_file",
                     "replacements", "reazon", "parakeet", "lid", "punctuator",
                     "haas", "haas_live", "_min_silence", "_max_speech"):
            setattr(other, name, getattr(self, name))
        other._init_session()
        return other

    @staticmethod
    def _find(folder: str, pattern: str) -> str:
        hits = glob.glob(os.path.join(folder, pattern))
        return hits[0] if hits else ""

    @staticmethod
    def _required(path: str, label: str) -> str:
        if not path or not os.path.isfile(path):
            raise RuntimeError(f"高速ASRの{label}がありません。setup_fast_asr.py を実行してください")
        return path

    def _build_reazon(self):
        folder = os.path.join(self.models_dir, REAZON_DIR)
        return self.sherpa.OfflineRecognizer.from_transducer(
            encoder=self._required(self._find(folder, "encoder-*.int8.onnx"), "日本語encoder"),
            decoder=self._required(self._find(folder, "decoder-*.int8.onnx"), "日本語decoder"),
            joiner=self._required(self._find(folder, "joiner-*.int8.onnx"), "日本語joiner"),
            tokens=self._required(os.path.join(folder, "tokens.txt"), "日本語tokens"),
            num_threads=self.threads, decoding_method="modified_beam_search",
            modeling_unit="cjkchar", hotwords_file=self.hotwords_file,
            hotwords_score=2.0)

    def _build_parakeet(self):
        folder = os.path.join(self.models_dir, PARAKEET_DIR)
        return self.sherpa.OfflineRecognizer.from_transducer(
            encoder=self._required(self._find(folder, "encoder*.onnx"), "英語encoder"),
            decoder=self._required(self._find(folder, "decoder*.onnx"), "英語decoder"),
            joiner=self._required(self._find(folder, "joiner*.onnx"), "英語joiner"),
            tokens=self._required(os.path.join(folder, "tokens.txt"), "英語tokens"),
            num_threads=self.threads, model_type="nemo_transducer")

    def _build_lid(self):
        folder = os.path.join(self.models_dir, LID_DIR)
        cfg = self.sherpa.SpokenLanguageIdentificationWhisperConfig(
            encoder=self._required(os.path.join(folder, "tiny-encoder.int8.onnx"), "LID encoder"),
            decoder=self._required(os.path.join(folder, "tiny-decoder.int8.onnx"), "LID decoder"))
        return self.sherpa.SpokenLanguageIdentification(
            self.sherpa.SpokenLanguageIdentificationConfig(
                whisper=cfg, num_threads=self.threads))

    @staticmethod
    def _clean(text: str) -> str:
        for junk in ("［", "］", "〈", "〉"):
            text = text.replace(junk, "")
        return text.strip()

    def _identify(self, samples: np.ndarray) -> str:
        clip = samples[:4 * self.sample_rate]
        stream = self.lid.create_stream()
        stream.accept_waveform(self.sample_rate, clip)
        lang = self.lid.compute(stream)
        return "en" if "en" in lang.lower() else "ja"

    def _decode(self, recognizer, samples, lang, punctuate=True) -> str:
        stream = recognizer.create_stream()
        stream.accept_waveform(self.sample_rate, samples)
        recognizer.decode_stream(stream)
        text = self._clean(stream.result.text)
        for wrong, right in self.replacements.items():
            text = text.replace(wrong, right)
        if text and lang == "ja" and punctuate:
            text = self.punctuator.restore(text)
        return text

    @staticmethod
    def _has_kana(text):
        return any("\u3040" <= c <= "\u30ff" for c in text)

    def _stable_language(self, detected, speech_seconds):
        if self._last_lang is None:
            return detected
        if detected == self._last_lang:
            self._pending_lang = None
            self._pending_lang_count = 0
            return detected
        if speech_seconds < 2.0:
            return self._last_lang
        if detected == self._pending_lang:
            self._pending_lang_count += 1
        else:
            self._pending_lang = detected
            self._pending_lang_count = 1
        if self._pending_lang_count < 2:
            return self._last_lang
        self._pending_lang = None
        self._pending_lang_count = 0
        return detected

    @staticmethod
    def _common_prefix(a, b):
        n = min(len(a), len(b))
        i = 0
        while i < n and a[i] == b[i]:
            i += 1
        return a[:i]

    def _partial_event(self, text, lang):
        common = self._common_prefix(self._partial_prev, text)
        if len(common) > len(self._partial_stable):
            self._partial_stable = common
        elif not text.startswith(self._partial_stable):
            self._partial_stable = common
        self._partial_prev = text
        return FastASREvent("partial", text, lang, stable_text=self._partial_stable)

    def _decode_haas(self, samples) -> str:
        text = self.haas.transcribe(samples)
        for wrong, right in self.replacements.items():
            text = text.replace(wrong, right)
        return text

    def _decode_lang(self, samples, lang, punctuate=True):
        if lang == "ja" and self.haas_live and self.haas is not None:
            return self._decode_haas(samples)
        rec = self.parakeet if lang == "en" else self.reazon
        return self._decode(rec, samples, lang, punctuate)

    def _push_history(self, chunk):
        self._history = np.concatenate((self._history, chunk))
        keep = 60 * self.sample_rate
        if len(self._history) > keep:
            drop = len(self._history) - keep
            self._history = self._history[drop:]
            self._history_offset += drop

    def _history_slice(self, start, end):
        lo = max(start, self._history_offset) - self._history_offset
        hi = max(end, self._history_offset) - self._history_offset
        return self._history[lo:hi].copy()

    def _refine(self, force=False, allow_silence=True):
        if not self._group:
            return []
        last_end = self._group[-1][1]
        if not force:
            silence_due = (allow_silence
                           and self._audio_pos - last_end >= self.refine_gap * self.sample_rate)
            length_due = last_end - self._group[0][0] >= self.refine_max * self.sample_rate
            if not (silence_due or length_due):
                return []
        group = self._group
        self._group = []
        langs = [x[2] for x in group]
        lang = max(set(langs), key=langs.count)
        fast = " ".join(x[3] for x in group if x[3])
        event = FastASREvent("refine", fast, lang, group[0][0], last_end)
        samples = None
        # Do not destroy genuine code-switching by forcing a majority model,
        # and avoid re-decoding a single utterance already decoded by Haas.
        if (len(set(langs)) == 1
                and not (self.haas_live and self.haas is not None
                         and lang == "ja" and len(group) == 1)):
            slice_start = min(group[0][0],
                              max(self._last_refined_end, group[0][0] - self.sample_rate))
            samples = self._history_slice(slice_start, last_end)
        self._last_refined_end = max(self._last_refined_end, last_end)
        if self.defer_refinement:
            offset = size = 0
            if samples is not None:
                try:
                    if self._deferred_audio is None:
                        self._deferred_audio = tempfile.TemporaryFile()
                    offset = self._deferred_audio.tell()
                    size = self._deferred_audio.write(memoryview(samples))
                except OSError as exc:
                    # Live finals are already decoded; losing a correction
                    # must not discard the other events from this accept().
                    print(f"[高速ASR] 補正用音声を一時保存できません: {exc}")
                    return []
            self._deferred_groups.append((event, offset, size))
            return []
        refined = self._refine_event(event, samples)
        return [refined] if refined.text else []

    def _decode_refine(self, samples, lang):
        if lang != "ja" or self.haas is None:
            return self._decode_lang(samples, lang)
        return self._decode_haas(samples)

    def _refine_event(self, event, samples):
        if samples is not None:
            text = self._decode_refine(samples, event.language)
            if self.haas_only_ja and self.haas is not None and event.language == "ja":
                if text and text.isascii() and any(c.isalpha() for c in text):
                    retry = self._decode_lang(samples, "en")
                    if retry:
                        event.language, text = "en", retry
                event.text = text
            elif len(text) >= 0.7 * len(event.text):
                event.text = text
        return event

    @property
    def pending_refinement_count(self):
        return len(self._deferred_groups)

    def drain_deferred_refinements(self):
        """Decode queued groups after all live streams have emitted their finals."""
        try:
            for event, offset, size in self._deferred_groups:
                try:
                    samples = None
                    if size:
                        self._deferred_audio.seek(offset)
                        audio = self._deferred_audio.read(size)
                        if len(audio) != size:
                            raise OSError("補正用音声を読み取れません")
                        samples = np.frombuffer(audio, dtype=np.float32)
                    refined = self._refine_event(event, samples)
                except (OSError, RuntimeError, ValueError) as exc:
                    print(f"[高速ASR] 区間 {event.start_sample / self.sample_rate:.1f}s の補正をスキップ: {exc}")
                    continue
                yield refined
        finally:
            self.close_deferred_refinements()

    def close_deferred_refinements(self):
        self._deferred_groups.clear()
        if self._deferred_audio is not None:
            self._deferred_audio.close()
            self._deferred_audio = None

    def _padded_utterance(self, samples, start, end):
        """Extend a VAD span slightly using history so Haas does not clip edges."""
        if not len(self._history):
            return samples
        pad_before = int(self.haas_pad_before * self.sample_rate)
        pad_after = int(self.haas_pad_after * self.sample_rate)
        lo = max(self._last_final_end, start - pad_before)
        hi = min(self._history_offset + len(self._history), end + pad_after)
        if lo < self._history_offset or hi <= lo:
            return samples
        sliced = self._history_slice(lo, hi)
        return sliced if len(sliced) >= len(samples) else samples

    def _drain(self, lang_hint=None):
        out = []
        while not self.vad.empty():
            segment = self.vad.front
            samples = np.asarray(segment.samples, dtype=np.float32)
            start, end = int(segment.start), int(segment.start + len(samples))
            self.vad.pop()
            lang = lang_hint if lang_hint in ("ja", "en") else self._early_lang
            if lang not in ("ja", "en"):
                lang = self._identify(samples)
            lang = self._stable_language(lang, len(samples) / self.sample_rate)
            if self.haas_only_ja and self.haas is not None:
                if self._group and self._group[-1][2] != lang:
                    out.extend(self._refine(force=True))
                if lang == "ja":
                    self._group.append((start, end, "ja", ""))
                    self._last_lang = "ja"
                    self._last_final_end = max(self._last_final_end, end)
                    self._early_lang = None
                    self._partial_prev = ""
                    self._partial_stable = ""
                    continue
            decode_samples = (self._padded_utterance(samples, start, end)
                              if (lang == "ja" and self.haas_live and self.haas is not None)
                              else samples)
            text = self._decode_lang(decode_samples, lang)
            # If the decoded script strongly contradicts LID, retry once with
            # the other specialist before displaying anything.
            if text and ((lang == "en" and self._has_kana(text))
                         or (lang == "ja" and text.isascii()
                             and any(c.isalpha() for c in text))):
                other = "ja" if lang == "en" else "en"
                if self.haas_only_ja and self.haas is not None and other == "ja":
                    if self._group and self._group[-1][2] != "ja":
                        out.extend(self._refine(force=True))
                    self._group.append((start, end, "ja", ""))
                    self._last_lang = "ja"
                    self._last_final_end = max(self._last_final_end, end)
                    self._early_lang = None
                    self._partial_prev = ""
                    self._partial_stable = ""
                    continue
                retry_samples = (self._padded_utterance(samples, start, end)
                                 if (other == "ja" and self.haas_live and self.haas is not None)
                                 else samples)
                retry = self._decode_lang(retry_samples, other)
                if retry:
                    lang, text = other, retry
            if text:
                out.append(FastASREvent("final", text, lang, start, end))
                self._group.append((start, end, lang, text))
                self._last_lang = lang
            self._last_final_end = max(self._last_final_end, end)
            self._speech_samples = 0
            self._early_lang = None
            self._partial_prev = ""
            self._partial_stable = ""
        return out

    def accept(self, samples: np.ndarray, lang_hint: str | None = None):
        events = []
        samples = np.asarray(samples, dtype=np.float32).reshape(-1)
        if len(samples):
            self._pending = np.concatenate((self._pending, samples))
        while len(self._pending) >= self.window_size:
            chunk = self._pending[:self.window_size]
            self._pending = self._pending[self.window_size:]
            self.vad.accept_waveform(chunk)
            self._push_history(chunk)
            self._audio_pos += len(chunk)
            if self.vad.is_speech_detected():
                self._speech_samples += len(chunk)
                need_early_lid = (
                    lang_hint not in ("ja", "en")
                    and self._early_lang is None
                    and self._speech_samples >= 2 * self.sample_rate
                )
                lang = (lang_hint if lang_hint in ("ja", "en")
                        else (self._early_lang or self._last_lang or "ja"))
                use_haas_partial = (self.haas_live and self.haas is not None
                                    and lang == "ja")
                p_every = self.haas_partial_every if use_haas_partial else self.partial_every
                p_window = self.haas_partial_window if use_haas_partial else self.partial_window
                need_partial = (
                    self.partials_enabled
                    and self._audio_pos - self._last_partial >= p_every * self.sample_rate
                    and self._speech_samples >= self.sample_rate // 2
                )
                # Only materialize current_segment.samples when LID or a partial
                # decode is actually due; copying it every 32 ms is O(N^2) on
                # long utterances and starves live Haas decoding.
                if need_early_lid or need_partial:
                    cur = np.asarray(self.vad.current_segment.samples, dtype=np.float32)
                    self._speech_samples = len(cur)
                    if need_early_lid and len(cur) >= 2 * self.sample_rate:
                        self._early_lang = self._identify(cur)
                        lang = self._early_lang
                        use_haas_partial = (self.haas_live and self.haas is not None
                                            and lang == "ja")
                        p_every = self.haas_partial_every if use_haas_partial else self.partial_every
                        p_window = self.haas_partial_window if use_haas_partial else self.partial_window
                        need_partial = (
                            self.partials_enabled
                            and self._audio_pos - self._last_partial >= p_every * self.sample_rate
                            and len(cur) >= self.sample_rate // 2
                        )
                    if need_partial and len(cur) >= self.sample_rate // 2:
                        self._last_partial = self._audio_pos
                        draft = cur[-int(p_window * self.sample_rate):]
                        text = self._decode_lang(draft, lang, punctuate=False)
                        if text:
                            events.append(self._partial_event(text, lang))
            else:
                self._speech_samples = 0
            events.extend(self._drain(lang_hint))
            # Long narration may never contain a two-second pause. Refine a
            # bounded group as soon as finalized spans reach refine_max;
            # otherwise use the normal idle-gap trigger.
            events.extend(self._refine(
                allow_silence=not self.vad.is_speech_detected()))
        return events

    def flush(self, lang_hint: str | None = None):
        events = []
        if len(self._pending):
            padded = np.pad(self._pending, (0, self.window_size - len(self._pending)))
            self.vad.accept_waveform(padded)
            self._push_history(padded)
            self._audio_pos += len(padded)
            self._pending = np.zeros(0, dtype=np.float32)
        self.vad.flush()
        events.extend(self._drain(lang_hint))
        events.extend(self._refine(force=True))
        return events
