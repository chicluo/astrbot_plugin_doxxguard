# -*- coding: utf-8 -*-
"""工作量统计的逻辑测试（不启动 AstrBot）。

main.py 里用的是相对导入（`from . import ...`），所以这里先把插件目录
伪造成一个包再导入，否则会报 "attempted relative import with no known parent package"。
"""

import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import _astrbot_stub  # noqa: E402

_astrbot_stub.install()

# 把插件目录注册成包，让相对导入能解析
_PKG = "doxxguard_under_test"
if _PKG not in sys.modules:
    pkg = types.ModuleType(_PKG)
    pkg.__path__ = [str(ROOT)]
    sys.modules[_PKG] = pkg

import importlib  # noqa: E402

M = importlib.import_module(f"{_PKG}.main")


class TestInterval(unittest.TestCase):
    """白天 30 分钟、夜间 2 小时。"""

    def test_daytime(self):
        for h in range(8, 24):
            with self.subTest(hour=h):
                self.assertEqual(M.DoxxGuard._next_interval(h), 1800)

    def test_night(self):
        for h in range(0, 8):
            with self.subTest(hour=h):
                self.assertEqual(M.DoxxGuard._next_interval(h), 7200)

    def test_boundaries(self):
        self.assertEqual(M.DoxxGuard._next_interval(7), 7200)
        self.assertEqual(M.DoxxGuard._next_interval(8), 1800)
        self.assertEqual(M.DoxxGuard._next_interval(23), 1800)


class TestBump(unittest.TestCase):
    def setUp(self):
        self.g = M.DoxxGuard.__new__(M.DoxxGuard)
        self.g._stats = {}

    def test_accumulate(self):
        self.g._bump("text")
        self.g._bump("text")
        self.assertEqual(self.g._stats["text"], 2)

    def test_float(self):
        self.g._bump("ocr_ms", 123.5)
        self.g._bump("ocr_ms", 76.5)
        self.assertEqual(self.g._stats["ocr_ms"], 200.0)

    def test_new_key_starts_from_zero(self):
        self.g._bump("never_seen")
        self.assertEqual(self.g._stats["never_seen"], 1)


class TestDumpStats(unittest.TestCase):
    def _make(self, stats):
        g = M.DoxxGuard.__new__(M.DoxxGuard)
        g._stats = dict(stats)
        return g

    def test_empty_clears(self):
        g = self._make({})
        g._dump_stats()
        self.assertEqual(g._stats, {})

    def test_no_zero_division(self):
        """OCR 成功 0 张时平均耗时不能除零。"""
        g = self._make({"img": 3, "ocr_empty": 3})
        g._dump_stats()
        self.assertEqual(g._stats, {})

    def test_resets_after_dump(self):
        g = self._make({"text": 5, "text_hit": 1, "ocr_ms": 300, "ocr_ok": 2})
        g._dump_stats()
        self.assertEqual(g._stats, {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
