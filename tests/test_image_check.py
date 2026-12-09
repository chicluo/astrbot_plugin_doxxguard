# -*- coding: utf-8 -*-
"""image_check 的解析逻辑测试（不真的调模型）。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import _astrbot_stub  # noqa: E402

_astrbot_stub.install()

import image_check as I  # noqa: E402


class TestParseVerdict(unittest.TestCase):
    def test_plain_json(self):
        v = I.parse_verdict('{"doxxing": true, "category": "id_card", "detail": "身份证"}')
        self.assertTrue(v.doxxing)
        self.assertEqual(v.category, "id_card")

    def test_markdown_fenced(self):
        text = '```json\n{"doxxing": true, "category": "express", "detail": "快递单"}\n```'
        v = I.parse_verdict(text)
        self.assertTrue(v.doxxing)

    def test_string_bool(self):
        v = I.parse_verdict('{"doxxing": "true", "category": "x"}')
        self.assertTrue(v.doxxing)

    def test_no_violation(self):
        v = I.parse_verdict('{"doxxing": false, "category": "none", "detail": ""}')
        self.assertFalse(v.doxxing)

    def test_garbage_fails_open(self):
        v = I.parse_verdict("我不知道这是什么")
        self.assertFalse(v.doxxing)
        self.assertEqual(v.category, "parse_error")

    def test_empty(self):
        v = I.parse_verdict("")
        self.assertFalse(v.doxxing)


if __name__ == "__main__":
    unittest.main(verbosity=2)
