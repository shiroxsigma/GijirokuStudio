"""Tests for embedded speech.cpp (speech.dll via ctypes) Haas-ja v1.5 backend."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

import numpy as np

from gijiroku.asr.haas import any_haas_installed, create_haas_asr, describe_haas_runtime
from gijiroku.asr.speech_cpp import (
    SPEECH_CPP_BIN_SUBDIR,
    SPEECH_CPP_LIB_NAME,
    SpeechCppHaasASR,
    format_haas_keywords,
    list_speech_cpp_devices,
    select_speech_cpp_device,
    speech_cpp_bin_dir,
    speech_cpp_dir,
    speech_cpp_installed,
    speech_cpp_model_path,
)
from gijiroku.paths import MODELS_DIR
import setup_speech_cpp


class SpeechCppHelperTests(unittest.TestCase):
    def test_format_haas_keywords_combines_reading_and_aliases(self):
        terms = [
            {"form": "Haas", "reading": "ハース", "aliases": ["ハアス", "ハース"]},
            {"form": "GijirokuStudio", "reading": "", "aliases": []},
            {"form": "Haas", "reading": "重複は無視", "aliases": []},
            {"form": "", "reading": "空", "aliases": []},
        ]
        self.assertEqual(
            format_haas_keywords(terms),
            "Haas=ハース,ハアス\nGijirokuStudio",
        )

    def test_select_speech_cpp_device_preferences(self):
        devices = [
            {"name": "Vulkan0", "description": "RTX 3050 Ti", "kind": "gpu"},
            {"name": "Vulkan1", "description": "Intel Iris Xe", "kind": "igpu"},
            {"name": "CPU", "description": "CPU", "kind": "cpu"},
        ]
        self.assertEqual(select_speech_cpp_device(devices, "auto"), "Vulkan0")
        self.assertEqual(select_speech_cpp_device(devices, "igpu"), "Vulkan1")
        self.assertEqual(select_speech_cpp_device(devices, "cpu"), "CPU")
        self.assertEqual(select_speech_cpp_device(devices, "vulkan1"), "Vulkan1")

        igpu_only = [
            {"name": "Vulkan0", "description": "Intel Iris Xe", "kind": "igpu"},
            {"name": "CPU", "description": "CPU", "kind": "cpu"},
        ]
        self.assertEqual(select_speech_cpp_device(igpu_only, "auto"), "Vulkan0")
        self.assertEqual(select_speech_cpp_device(igpu_only, "igpu"), "Vulkan0")

        cpu_only = [{"name": "CPU", "description": "CPU", "kind": "cpu"}]
        self.assertEqual(select_speech_cpp_device(cpu_only, "auto"), "CPU")

    def test_installation_detection_and_factory_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(speech_cpp_installed(tmp))
            self.assertFalse(any_haas_installed(tmp))

            base = Path(speech_cpp_dir(tmp))
            bin_dir = base / SPEECH_CPP_BIN_SUBDIR
            bin_dir.mkdir(parents=True)
            (bin_dir / SPEECH_CPP_LIB_NAME).write_bytes(b"dll")
            (base / "Haas-629M-ja-v1.5-Q4_K.gguf").write_bytes(b"gguf")

            self.assertTrue(speech_cpp_installed(tmp))
            self.assertTrue(any_haas_installed(tmp))
            self.assertTrue(speech_cpp_model_path(tmp).endswith("Haas-629M-ja-v1.5-Q4_K.gguf"))

            fake_scpp = Mock()
            with patch("gijiroku.asr.speech_cpp.SpeechCppHaasASR", return_value=fake_scpp) as ctor:
                got = create_haas_asr(tmp, threads=3, mode="intended", device="igpu", keywords="A=エー")
            self.assertIs(got, fake_scpp)
            ctor.assert_called_once_with(
                speech_cpp_model_path(tmp),
                speech_cpp_bin_dir(tmp),
                threads=3, device="igpu", mode="intended", keywords="A=エー",
            )

            # If speech.cpp fails to load and ONNX is installed, fall back cleanly to ONNX.
            fake_onnx = Mock()
            with (patch("gijiroku.asr.speech_cpp.SpeechCppHaasASR", side_effect=RuntimeError("boom")),
                  patch("gijiroku.asr.haas.haas_installed", return_value=True),
                  patch("gijiroku.asr.haas.HaasJapaneseASR", return_value=fake_onnx) as onnx_ctor):
                got = create_haas_asr(tmp, threads=2, mode="verbatim")
            self.assertIs(got, fake_onnx)
            onnx_ctor.assert_called_once()

    def test_extract_speech_dll_bundle_flattens_nested_zip(self):
        with tempfile.TemporaryDirectory() as tmp:
            zpath = Path(tmp) / "bundle.zip"
            out_dir = Path(tmp) / "bin"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("speech-0.20.0/bin/speech.dll", b"dll")
                zf.writestr("speech-0.20.0/bin/ggml-vulkan.dll", b"vk")
                zf.writestr("speech-0.20.0/include/speech.h", b"hdr")
                zf.writestr("speech-0.20.0/ignore.obj", b"skip")
            setup_speech_cpp.extract_speech_dll_bundle(zpath, out_dir)
            self.assertTrue((out_dir / "speech.dll").is_file())
            self.assertTrue((out_dir / "ggml-vulkan.dll").is_file())
            self.assertTrue((out_dir / "speech.h").is_file())
            self.assertFalse((out_dir / "ignore.obj").exists())

    def test_describe_haas_runtime_reports_speech_cpp_onnx_or_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIn("未導入", describe_haas_runtime(tmp, "auto"))

            onnx_dir = Path(tmp) / "haas-ja-v1.5-q4-onnx"
            onnx_dir.mkdir()
            for fname in ("haas_encoder.onnx", "haas_decoder.npz", "tokenizer.model"):
                (onnx_dir / fname).write_bytes(b"x")
            self.assertIn("ONNX 4bit (CPU)", describe_haas_runtime(tmp, "auto"))

            scpp_dir = Path(speech_cpp_dir(tmp))
            (scpp_dir / SPEECH_CPP_BIN_SUBDIR).mkdir(parents=True)
            (scpp_dir / SPEECH_CPP_BIN_SUBDIR / SPEECH_CPP_LIB_NAME).write_bytes(b"dll")
            (scpp_dir / "Haas-629M-ja-v1.5-Q4_K.gguf").write_bytes(b"gguf")
            (scpp_dir / "installation.json").write_text('{"model_quant": "q4_k"}', encoding="utf-8")

            fake_devs = [
                {"name": "Vulkan0", "description": "Intel Iris Xe", "kind": "igpu"},
                {"name": "Vulkan1", "description": "RTX 3050 Ti", "kind": "gpu"},
                {"name": "CPU", "description": "Core i7", "kind": "cpu"},
            ]
            with patch("gijiroku.asr.speech_cpp.list_speech_cpp_devices", return_value=fake_devs):
                self.assertIn("speech.cpp (Q4_K) / Vulkan1 (RTX 3050 Ti)",
                              describe_haas_runtime(tmp, "auto"))
                self.assertIn("speech.cpp (Q4_K) / Vulkan0 (Intel Iris Xe)",
                              describe_haas_runtime(tmp, "igpu"))
                self.assertIn("speech.cpp (Q4_K) / CPU (Core i7)",
                              describe_haas_runtime(tmp, "cpu"))

    def test_save_and_load_glossary_roundtrip(self):
        from gijiroku import settings as gsettings
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "glossary.csv"
            with patch.object(gsettings, "GLOSSARY_PATH", str(csv_path)):
                saved = gsettings.save_glossary([
                    {"form": "Haas", "reading": "ハース", "aliases": ["ハアス", "Haas"]},
                    {"form": "GijirokuStudio", "reading": "ギジロクスタジオ", "aliases": ["議事録スタジオ"]},
                    {"form": "Haas", "reading": "重複", "aliases": []},
                    {"form": "", "reading": "無視", "aliases": []},
                ])
                self.assertEqual(len(saved), 2)
                loaded = gsettings.load_glossary()
                self.assertEqual(loaded, [
                    {"form": "Haas", "reading": "ハース", "aliases": ["ハアス"]},
                    {"form": "GijirokuStudio", "reading": "ギジロクスタジオ", "aliases": ["議事録スタジオ"]},
                ])
                self.assertEqual(
                    format_haas_keywords(loaded),
                    "Haas=ハース,ハアス\nGijirokuStudio=ギジロクスタジオ,議事録スタジオ",
                )


@unittest.skipUnless(speech_cpp_installed(MODELS_DIR), "speech.cpp 未導入 (python src/setup_speech_cpp.py)")
class InstalledSpeechCppTests(unittest.TestCase):
    def test_devices_and_silence_transcription(self):
        devices = list_speech_cpp_devices(MODELS_DIR)
        self.assertTrue(any(d["kind"] == "cpu" for d in devices))
        asr = SpeechCppHaasASR(
            speech_cpp_model_path(MODELS_DIR),
            speech_cpp_bin_dir(MODELS_DIR),
            threads=2, device="auto", mode="intended", keywords="Haas=ハース",
        )
        try:
            self.assertEqual(asr.transcribe(np.zeros(16000, dtype=np.float32)), "")
            self.assertEqual(asr.transcribe(np.zeros(0, dtype=np.float32)), "")
        finally:
            asr.close()


if __name__ == "__main__":
    unittest.main()
