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


class TestAtMarkup(unittest.TestCase):
    """@ 标记不能被当成「引流号」。

    AstrBot 把 @ 渲染成 `<@openid>`，openid 是 32 位十六进制字母数字，正好
    符合 `@[A-Za-z0-9_]{4,}`，再往后 24 字内出现「查询」就命中
    `social_db_pattern/引流号+查询`。线上真实误杀过：群友 @ 人问
    「有没有那种一键查询…」，直接被撤回并禁言 3600 秒。
    """

    # 虚构的 openid：形状与真实值一致（32 位十六进制），但不对应任何账号
    OID = "A1B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4"

    def test_at_user_then_normal_question(self):
        for s in (
            f"<@{self.OID}> 有没有那种一键查询没fc的所有官铺",
            f"<@{self.OID}> 帮我查询一下成绩",
            f"<@{self.OID}> 查人在吗",
            f"[At:{self.OID}] 怎么查询自己的战力",
            "<@all> 有没有查询教程",
        ):
            with self.subTest(s=s):
                self.assertFalse(T.is_violation(T.check_text(s)))

    def test_plain_text_at_still_catches_ads(self):
        # 手打的 `@账号` 是内容本身，黑产引流照样要抓
        self.assertTrue(T.is_violation(T.check_text("@hqcia 人工查询户口")))

    def test_openid_does_not_form_phone(self):
        # openid 里的数字片段不该被拼成手机号
        hits = T.check_text(f"<@{self.OID}> 你好")
        self.assertFalse(any(h.kind == "phone" for h in hits))

    def test_normalize_strips_markup(self):
        self.assertNotIn(self.OID, T.normalize(f"<@{self.OID}> 你好"))
        self.assertNotIn("At:", T.normalize(f"[At:{self.OID}] 你好"))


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
