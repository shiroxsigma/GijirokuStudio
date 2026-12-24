"""配布用batがcmd.exeで壊れない形式（CRLF・BOMなしUTF-8）か確認する。"""
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class BatchFileFormatTests(unittest.TestCase):
    def test_batch_files_are_crlf_utf8_without_bom(self):
        for name in ("SETUP.bat", "RUN_EXE.bat"):
            with self.subTest(name=name):
                data = (ROOT / name).read_bytes()
                self.assertFalse(data.startswith(b"\xef\xbb\xbf"), "BOMがあります")
                rest = data.replace(b"\r\n", b"")
                self.assertNotIn(b"\n", rest, "LFだけの改行があります")
                self.assertNotIn(b"\r", rest, "CRだけの改行があります")
                self.assertTrue(data.endswith(b"\r\n"), "末尾に改行がありません")
                # chcp 65001 より前に日本語を書くと文字化けする
                head, found, _ = data.partition(b"chcp 65001")
                self.assertTrue(found, "chcp 65001 がありません")
                self.assertTrue(head.isascii())
                data.decode("utf-8")

    def test_git_keeps_batch_files_unconverted(self):
        rules = (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
        self.assertIn("*.bat -text", rules)


if __name__ == "__main__":
    unittest.main()
