# -*- coding: utf-8 -*-
"""合并转发（message_type=101/102）展开的测试。

背景：AstrBot 的 qq_official 适配器只展开 103（引用），而且只读
msg_elements[0]。101 并行消息 / 102 聊天记录的正文与图片都在嵌套结构里，
不自己递归挖就会整条漏检。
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

_PKG = "doxxguard_under_test"
if _PKG not in sys.modules:
    pkg = types.ModuleType(_PKG)
    pkg.__path__ = [str(ROOT)]
    sys.modules[_PKG] = pkg

import importlib  # noqa: E402

M = importlib.import_module(f"{_PKG}.main")


def make_guard():
    g = M.DoxxGuard.__new__(M.DoxxGuard)
    g._stats = {}
    return g


class FakeRaw:
    """伪造 botpy 的原始消息对象。"""

    def __init__(self, message_type, msg_elements=None):
        self.message_type = message_type
        if msg_elements is not None:
            self.msg_elements = msg_elements


class FakeEvent:
    def __init__(self, raw):
        self.message_obj = types.SimpleNamespace(raw_message=raw)


class TestWalkElements(unittest.TestCase):
    def setUp(self):
        self.g = make_guard()

    def test_plain_text(self):
        t, i = self.g._walk_elements([{"content": "你好"}])
        self.assertEqual(t, ["你好"])
        self.assertEqual(i, [])

    def test_image_attachment(self):
        t, i = self.g._walk_elements(
            [
                {
                    "content": "",
                    "attachments": [
                        {"url": "https://x/a.jpg", "content_type": "image/jpeg"}
                    ],
                }
            ]
        )
        self.assertEqual(i, ["https://x/a.jpg"])

    def test_image_by_filename_when_no_content_type(self):
        """content_type 缺失时靠后缀判断。"""
        _, i = self.g._walk_elements(
            [{"attachments": [{"url": "https://x/b.png"}]}]
        )
        self.assertEqual(i, ["https://x/b.png"])

    def test_non_image_attachment_ignored(self):
        _, i = self.g._walk_elements(
            [{"attachments": [{"url": "https://x/a.mp4", "content_type": "video/mp4"}]}]
        )
        self.assertEqual(i, [])

    def test_nested_elements(self):
        """嵌套一层（聊天记录里再套聊天记录）。"""
        t, i = self.g._walk_elements(
            [
                {
                    "content": "外层",
                    "msg_elements": [
                        {"content": "内层1"},
                        {
                            "content": "内层2",
                            "attachments": [{"url": "https://x/n.jpg"}],
                        },
                    ],
                }
            ]
        )
        self.assertEqual(t, ["外层", "内层1", "内层2"])
        self.assertEqual(i, ["https://x/n.jpg"])

    def test_depth_limit(self):
        """超深嵌套不会无限递归。"""
        node = {"content": "最内"}
        for _ in range(10):
            node = {"content": "层", "msg_elements": [node]}
        t, _ = self.g._walk_elements([node])
        self.assertLessEqual(len(t), M.DoxxGuard._MAX_FORWARD_DEPTH + 1)

    def test_object_not_dict(self):
        """元素是对象而不是 dict 时也要能取。"""

        class El:
            content = "对象文本"
            attachments = [types.SimpleNamespace(url="https://x/o.jpg")]

        t, i = self.g._walk_elements([El()])
        self.assertEqual(t, ["对象文本"])
        self.assertEqual(i, ["https://x/o.jpg"])

    def test_empty(self):
        self.assertEqual(self.g._walk_elements(None), ([], []))
        self.assertEqual(self.g._walk_elements([]), ([], []))


class TestExtractNested(unittest.TestCase):
    def setUp(self):
        self.g = make_guard()

    def test_type_102_expanded(self):
        """102 聊天记录要被展开。"""
        raw = FakeRaw(102, [{"content": "身份证 11010519491231002X"}])
        text, imgs = self.g._extract_nested(FakeEvent(raw))
        self.assertIn("11010519491231002X", text)

    def test_type_101_expanded(self):
        raw = FakeRaw(101, [{"content": "并行消息内容"}])
        text, _ = self.g._extract_nested(FakeEvent(raw))
        self.assertEqual(text, "并行消息内容")

    def test_type_103_skipped(self):
        """103 由 AstrBot 自己处理，这里不重复。"""
        raw = FakeRaw(103, [{"content": "引用内容"}])
        text, imgs = self.g._extract_nested(FakeEvent(raw))
        self.assertEqual(text, "")
        self.assertEqual(imgs, [])

    def test_type_0_skipped(self):
        raw = FakeRaw(0)
        self.assertEqual(self.g._extract_nested(FakeEvent(raw)), ("", []))

    def test_no_msg_elements(self):
        raw = FakeRaw(102)
        self.assertEqual(self.g._extract_nested(FakeEvent(raw)), ("", []))

    def test_no_raw_message(self):
        ev = types.SimpleNamespace(message_obj=types.SimpleNamespace())
        self.assertEqual(self.g._extract_nested(ev), ("", []))

    def test_bad_message_type(self):
        raw = FakeRaw("不是数字", [{"content": "x"}])
        self.assertEqual(self.g._extract_nested(FakeEvent(raw)), ("", []))


class TestForwardTextGoesThroughRules(unittest.TestCase):
    """展开出来的文本确实会命中规则。"""

    def test_id_card_in_forward_is_violation(self):
        import text_rules as T

        raw = FakeRaw(
            102,
            [{"content": "他的身份证 11010519491231002X"}],
        )
        g = make_guard()
        text, _ = g._extract_nested(FakeEvent(raw))
        hits = T.check_text(text)
        self.assertTrue(T.is_violation(hits), "转发里的身份证号应判违规")

    def test_normal_forward_passes(self):
        import text_rules as T

        raw = FakeRaw(102, [{"content": "今天天气不错"}, {"content": "出去走走"}])
        g = make_guard()
        text, _ = g._extract_nested(FakeEvent(raw))
        self.assertFalse(T.is_violation(T.check_text(text)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
