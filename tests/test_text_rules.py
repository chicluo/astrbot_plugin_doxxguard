# -*- coding: utf-8 -*-
"""text_rules 单元测试。用标准库 unittest，无需 pytest。"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import text_rules as T


class TestNormalize(unittest.TestCase):
    def test_fullwidth_digits(self):
        self.assertEqual(T.normalize("１３８００１３８０００"), "13800138000")

    def test_zero_width_removed(self):
        self.assertEqual(T.normalize("身\u200b份\u200b证"), "身份证")

    def test_space_squash(self):
        self.assertEqual(T._squash("身 份 证"), "身份证")


class TestStrongSignals(unittest.TestCase):
    def test_valid_id_card(self):
        hits = T.check_text("他的号是 11010519491231002X")
        self.assertTrue(any(h.kind.startswith("id_card") for h in hits))

    def test_invalid_month_not_id(self):
        # 13 月不可能是身份证
        hits = T.check_text("编号 110105194913310021")
        self.assertFalse(any(h.kind == "id_card" for h in hits))

    def test_phone(self):
        hits = T.check_text("打我电话13800138000")
        self.assertTrue(any(h.kind == "phone" for h in hits))

    def test_phone_not_from_long_digits(self):
        # 20 位数字里不该切出手机号
        hits = T.check_text("12345678901234567890")
        self.assertFalse(any(h.kind == "phone" for h in hits))

    def test_id_card_fullwidth_bypass(self):
        hits = T.check_text("１１０１０５１９４９１２３１００２Ｘ")
        self.assertTrue(any(h.kind.startswith("id_card") for h in hits))

    def test_id_card_zero_width_bypass(self):
        hits = T.check_text("11010519491231002\u200b1")
        # 零宽被去掉后可能变成 19 位，不应误命中
        self.assertFalse(
            any(h.kind == "id_card" and len(h.detail) > 20 for h in hits)
        )


class TestWeakSignals(unittest.TestCase):
    def test_noun_alone_passes(self):
        # 单独讨论「身份证」不算违规
        hits = T.check_text("我今天去办身份证了")
        self.assertFalse(T.is_violation(hits))

    def test_noun_plus_verb(self):
        hits = T.check_text("帮我查户籍 我要他的身份证")
        self.assertTrue(T.is_violation(hits))

    def test_doxxing_word_alone_not_violation(self):
        # 「开盒」这两个字本身不是违规证据：讨论、谴责、科普、甚至口头恐吓
        # 都不该告警。真正的证据是号码/证件/社工库广告，那些由别的规则命中。
        for s in ("谁要开盒他", "某某被开盒了太惨了", "别开盒，违法", "这就是开盒"):
            with self.subTest(s=s):
                hits = T.check_text(s)
                self.assertFalse(T.is_violation(hits))
                self.assertTrue(any(h.kind == "doxxing_word" for h in hits))

    def test_black_market(self):
        hits = T.check_text("接单查人 收费开盒")
        self.assertTrue(T.is_violation(hits))

    def test_normal_chat_passes(self):
        for s in [
            "这卡怎么转职",
            "18星四转也刮痧吗",
            "有人知道火盆卡怎么获得吗",
            "收到快递了",
        ]:
            with self.subTest(s=s):
                self.assertFalse(T.is_violation(T.check_text(s)))


class TestMask(unittest.TestCase):
    def test_mask_hides_middle(self):
        raw = "110105194912310021"
        m = T._mask(raw)
        self.assertIn("*", m)
        self.assertEqual(len(m), len(raw))
        # 中间必须被遮住，只有首尾 3 位可见
        self.assertEqual(m[:3], raw[:3])
        self.assertEqual(m[-3:], raw[-3:])
        self.assertTrue(set(m[3:-3]) == {"*"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
