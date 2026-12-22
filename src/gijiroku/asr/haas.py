"""Japanese ASR with Haas-ja v1.5 (4-bit) on ONNX Runtime, without PyTorch.

Port of haas.py from StudioYebisu-ship-it/Haas-ja-v1.5-Ternary-4bit (Apache-2.0).
The encoder runs as ONNX (4-bit MatMulNBits, converted by setup_haas_asr.py);
the log-mel frontend and the TDT decoder with its KDA prediction network run in
numpy. Output text already contains Japanese punctuation.
"""
from __future__ import annotations

import math
import os
import threading
import unicodedata

import numpy as np

HAAS_DIR = "haas-ja-v1.5-q4-onnx"
HAAS_FILES = ("haas_encoder.onnx", "haas_decoder.npz", "tokenizer.model")
BLANK = 3072
SAMPLE_RATE = 16000
MAX_SEGMENT_SECONDS = 30


def haas_model_dir(models_dir: str) -> str:
    return os.path.join(models_dir, HAAS_DIR)


def haas_installed(models_dir: str) -> bool:
    folder = haas_model_dir(models_dir)
    return all(os.path.isfile(os.path.join(folder, name)) for name in HAAS_FILES)


def any_haas_installed(models_dir: str) -> bool:
    """True when either speech.cpp (Vulkan/CPU GGUF) or ONNX Haas is installed."""
    from .speech_cpp import speech_cpp_installed
    return speech_cpp_installed(models_dir) or haas_installed(models_dir)


def describe_haas_runtime(models_dir: str, device_pref: str = "auto") -> str:
    """Human-readable summary of the active Haas backend and device for GUI display."""
    from .speech_cpp import (
        list_speech_cpp_devices, select_speech_cpp_device,
        speech_cpp_dir, speech_cpp_installed, speech_cpp_model_path,
    )
    if speech_cpp_installed(models_dir):
        model_name = os.path.basename(speech_cpp_model_path(models_dir))
        quant = ""
        manifest = os.path.join(speech_cpp_dir(models_dir), "installation.json")
        if os.path.isfile(manifest):
            try:
                import json
                with open(manifest, "r", encoding="utf-8") as f:
                    info = json.load(f)
                quant = str(info.get("model_quant", "")).upper()
            except Exception:
                quant = ""
        model_label = quant or model_name
        try:
            devices = list_speech_cpp_devices(models_dir)
            chosen = select_speech_cpp_device(devices, device_pref)
            desc = next((d["description"] for d in devices if d["name"] == chosen), "")
            dev_text = f"{chosen} ({desc})" if desc and desc != chosen else chosen
        except Exception as exc:
            dev_text = f"検出エラー: {exc}"
        return f"現在のHaas: speech.cpp ({model_label}) / {dev_text}"
    if haas_installed(models_dir):
        return "現在のHaas: ONNX 4bit (CPU)（Vulkan高速化: python src/setup_speech_cpp.py）"
    return "現在のHaas: 未導入（python src/setup_speech_cpp.py を実行）"


def create_haas_asr(models_dir: str, *, threads: int = 4, mode: str = "intended",
                    device: str = "auto", keywords: str = "",
                    haas_dir: str = ""):
    """Instantiate embedded speech.cpp Haas (Vulkan/CPU) when installed, else ONNX."""
    from .speech_cpp import (
        SpeechCppHaasASR, speech_cpp_bin_dir, speech_cpp_dir,
        speech_cpp_installed, speech_cpp_model_path,
    )
    default_onnx = os.path.normpath(haas_model_dir(models_dir))
    default_scpp = os.path.normpath(speech_cpp_dir(models_dir))
    norm_arg = os.path.normpath(haas_dir) if haas_dir else ""
    prefer_speech_cpp = (
        speech_cpp_installed(models_dir)
        and (not norm_arg or norm_arg in (default_onnx, default_scpp))
    )
    if prefer_speech_cpp:
        try:
            return SpeechCppHaasASR(
                speech_cpp_model_path(models_dir),
                speech_cpp_bin_dir(models_dir),
                threads=threads, device=device, mode=mode, keywords=keywords,
            )
        except Exception as exc:
            if not haas_installed(models_dir):
                raise
            print(f"[Haas] speech.cpp の読み込みに失敗したため ONNX 版へフォールバックします: {exc}")
    target_dir = haas_dir if (haas_dir and norm_arg != default_scpp) else haas_model_dir(models_dir)
    return HaasJapaneseASR(target_dir, threads=threads, mode=mode)


def _layernorm(x, w, b, eps=1e-5):
    m = x.mean(-1, keepdims=True)
    v = ((x - m) ** 2).mean(-1, keepdims=True)
    return (x - m) / np.sqrt(v + eps) * w + b


def _sigmoid(x):
    return 1.0 / (1.0 + np.exp(-x))


def _silu(x):
    return x * _sigmoid(x)


def _positions(n):
    p = np.arange(n - 1, -n, -1, dtype=np.float32)
    d = np.arange(0, 1024, 2, dtype=np.float32)
    a = p[:, None] * np.exp(d * np.float32(-math.log(10000) / 1024))
    return np.stack((np.sin(a), np.cos(a)), -1).reshape(-1, 1024).astype(np.float32)


def split_long(wave):
    """Split audio over 30 s at the quietest 40 ms between 22 s and 30 s."""
    sr = SAMPLE_RATE
    while len(wave) > MAX_SEGMENT_SECONDS * sr:
        stop = min(MAX_SEGMENT_SECONDS * sr, len(wave) - sr)
        region = wave[22 * sr:stop - stop % 640].reshape(-1, 640)
        cut = 22 * sr + int((region.astype(np.float64) ** 2).mean(1).argmin()) * 640 + 320
        yield wave[:cut]
        wave = wave[cut:]
    yield wave


class HaasJapaneseASR:
    """Offline recognizer for 16 kHz mono float32 audio."""

    def __init__(self, model_dir: str, threads: int = 4, mode: str = "verbatim"):
        try:
            import onnxruntime as ort
            import sentencepiece as spm
        except ImportError as exc:
            raise RuntimeError("Haasには onnxruntime と sentencepiece が必要です") from exc
        missing = [n for n in HAAS_FILES if not os.path.isfile(os.path.join(model_dir, n))]
        if missing:
            raise RuntimeError("Haasモデルがありません。python src/setup_haas_asr.py を実行してください")
        if mode not in ("verbatim", "intended"):
            raise ValueError(f"Haasの認識モードが不正です: {mode}")

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = max(1, int(threads))
        opts.inter_op_num_threads = 1
        self.encoder = ort.InferenceSession(
            os.path.join(model_dir, "haas_encoder.onnx"), opts,
            providers=["CPUExecutionProvider"])
        with np.load(os.path.join(model_dir, "haas_decoder.npz")) as npz:
            w = {k: npz[k] for k in npz.files}
        self.tokenizer = spm.SentencePieceProcessor(
            model_file=os.path.join(model_dir, "tokenizer.model"))
        self.pieces = [self.tokenizer.id_to_piece(i)
                       for i in range(self.tokenizer.get_piece_size())]
        self.punctuation = {p for p in self.pieces
                            if len(p) == 1 and unicodedata.category(p).startswith("P")}
        if mode == "intended" and "mode_tags.prednet_term" not in w:
            raise ValueError("このHaasモデルは intended モードに対応していません")
        self.mode = mode
        self.device_name = "CPU"
        self.backend_label = "ONNX (CPU)"
        self._lock = threading.Lock()

        self.window = np.zeros(512, np.float32)
        self.window[56:456] = w["preprocessor.featurizer.window"]
        self.fb = w["preprocessor.featurizer.fb"][0]
        pre = "decoder.prediction.dec_rnn."
        self.kda = []
        for i in range(2):
            p = f"{pre}layers.{i}."
            self.kda.append({
                "norm_w": w[f"{pre}norms.{i}.weight"], "norm_b": w[f"{pre}norms.{i}.bias"],
                "qkv": np.concatenate([w[p + c + "_proj.weight"] for c in "qkv"]),
                "conv": np.concatenate([w[p + c + "_conv1d.weight"] for c in "qkv"])[:, 0],
                "f0": w[p + "f_proj.0.weight"], "f1": w[p + "f_proj.1.weight"],
                "A": -np.exp(w[p + "A_log"])[:, None], "dt_bias": w[p + "dt_bias"],
                "b": w[p + "b_proj.weight"], "o_norm": w[p + "o_norm.weight"],
                "g0": w[p + "g_proj.0.weight"], "g1": w[p + "g_proj.1.weight"],
                "g1b": w[p + "g_proj.1.bias"], "o": w[p + "o_proj.weight"],
            })
        self.final_w, self.final_b = w[pre + "final_norm.weight"], w[pre + "final_norm.bias"]
        self.embed = w["decoder.prediction.embed.weight"]
        self.mode_term = w.get("mode_tags.prednet_term")
        self.jp_w, self.jp_b = w["joint.pred.weight"], w["joint.pred.bias"]
        self.jo_wt = np.ascontiguousarray(w["joint.joint_net.2.weight"].T)
        self.jo_b = w["joint.joint_net.2.bias"]

    # -------------------------------------------------------------- frontend
    def _features(self, wave):
        length = max(len(wave), 480)
        if len(wave) < 480:
            wave = np.pad(wave, (0, 480 - len(wave)))
        x = np.empty_like(wave)
        x[0] = wave[0]
        x[1:] = wave[1:] - np.float32(0.97) * wave[:-1]
        n_frames = 1 + len(x) // 160
        xp = np.pad(x, (256, 256))
        idx = np.arange(n_frames)[:, None] * 160 + np.arange(512)[None, :]
        spec = np.fft.rfft(xp[idx] * self.window, axis=-1)
        power = (spec.real ** 2 + spec.imag ** 2).astype(np.float32)
        mel = np.log(self.fb @ power.T + np.float32(2 ** -24))
        n = length // 160
        avg = mel[:, :n].sum(-1) / n
        diff = mel - avg[:, None]
        diff[:, n:] = 0
        std = np.sqrt((diff ** 2).sum(-1) / max(n - 1, 1))
        feats = (diff / (std[:, None] + np.float32(1e-5))).T
        feats = np.pad(feats, ((0, -feats.shape[0] % 16), (0, 0)))
        return feats[None, None].astype(np.float32), (n + 7) // 8

    def _encode(self, feats, enc_len):
        steps = feats.shape[2] // 8
        pad = np.arange(steps) >= enc_len
        mask = np.broadcast_to(pad[None, :], (steps, steps))
        return self.encoder.run(["enc"], {
            "features": feats, "pos": _positions(steps),
            "attn_mask": np.ascontiguousarray(mask)[None, None],
            "pad": pad[None, :, None],
            "conv_drop": np.zeros((4, steps), np.float32),
        })[0][0]

    # -------------------------------------------------------------- decoder
    def _predict(self, label, state=None):
        x = self.embed[label].copy()
        if self.mode == "intended":
            x = x + self.mode_term[0]
        new = []
        for i, w in enumerate(self.kda):
            h = _layernorm(x, w["norm_w"], w["norm_b"])
            if state is None:
                hist = np.zeros((960, 3), np.float32)
                memory = np.zeros((5, 64, 64), np.float32)
            else:
                hist, memory = state[i]
            conv = np.concatenate((hist, (w["qkv"] @ h)[:, None]), -1)
            q, k, v = _silu((conv * w["conv"]).sum(-1)).reshape(3, 5, 64)
            q = q / np.sqrt((q ** 2).sum(-1, keepdims=True) + 1e-6)
            k = k / np.sqrt((k ** 2).sum(-1, keepdims=True) + 1e-6)
            f = w["f1"] @ (w["f0"] @ h)
            decay = w["A"] * np.logaddexp(0.0, f + w["dt_bias"]).astype(np.float32).reshape(5, 64)
            beta = _sigmoid(w["b"] @ h)
            memory = memory * np.exp(decay)[..., None]
            err = v - (memory * k[..., None]).sum(-2)
            memory = memory + (beta[:, None] * k)[..., None] * err[:, None, :]
            y = (memory * (q * 0.125)[..., None]).sum(-2)
            y = y / np.sqrt((y ** 2).mean(-1, keepdims=True) + 1e-5) * w["o_norm"]
            gate = w["g1"] @ (w["g0"] @ h) + w["g1b"]
            x = x + w["o"] @ (y.reshape(-1) * _sigmoid(gate))
            new.append((conv[:, 1:], memory))
        x = _layernorm(x, self.final_w, self.final_b)
        return (self.jp_w @ x + self.jp_b).astype(np.float32), new

    def _decode(self, enc, n_frames):
        """Greedy TDT decoding (token + duration heads), as in haas.py."""
        pred, state = self._predict(BLANK)
        tokens = []
        t = count = 0
        last = enc.shape[0] - 1
        while t < n_frames:
            scores = np.maximum(enc[min(t, last)] + pred, 0) @ self.jo_wt + self.jo_b
            idx = int(scores[:BLANK + 1].argmax())
            emit = idx != BLANK
            if emit:
                tokens.append(idx)
                pred, state = self._predict(idx, state)
            dt = int(scores[BLANK + 1:].argmax())
            count += emit
            if not (emit and count < 10):
                dt = max(dt, 1)
            if dt > 0:
                count = 0
            t += dt
        return tokens

    def _detokenize(self, ids):
        text = self.tokenizer.decode_pieces([self.pieces[i] for i in ids])
        kept = [c for i, c in enumerate(text)
                if not (c.isspace() and i + 1 < len(text) and text[i + 1] in self.punctuation)]
        return "".join(kept).strip()

    # -------------------------------------------------------------- public
    def transcribe(self, samples) -> str:
        """Transcribe 16 kHz mono audio of any length (split at 30 s)."""
        wave = np.asarray(samples, dtype=np.float32).reshape(-1)
        if not len(wave) or not np.isfinite(wave).all():
            return ""
        lock = getattr(self, "_lock", None)
        parts = []
        if lock is not None:
            with lock:
                for segment in split_long(wave):
                    feats, enc_len = self._features(segment)
                    parts.append(self._detokenize(self._decode(self._encode(feats, enc_len), enc_len)))
        else:
            for segment in split_long(wave):
                feats, enc_len = self._features(segment)
                parts.append(self._detokenize(self._decode(self._encode(feats, enc_len), enc_len)))
        return "".join(parts)
