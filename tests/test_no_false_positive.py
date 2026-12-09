# -*- coding: utf-8 -*-
"""回归测试：把代码审查中发现的真实误判固定下来。

这些用例全部来自实测复现——曾经每一条都会在 act 模式下误撤回+误禁言。
改动 text_rules 时如果这些挂了，说明误杀面又扩大了。
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import text_rules as T


class TestNoFalsePositive(unittest.TestCase):
    """正常聊天绝不能被判违规。"""

    CASES = [
        # 跨行数字拼接：不能拼成手机号
        ("跨行数字", "138001\n38000"),
        ("跨行数字2", "电话：138001\n38000"),
        # 18 位单号：校验位不过，不能当身份证
        ("订单号18位", "订单号 123456202401151234"),
        ("快递单号样", "单号 202401151234567890"),
        # 15 位单号：和身份证无法区分时不算
        ("报名号15位", "报名号 202401151230456"),
        ("订单号15位", "订单号 202401151230456"),
        # 正常办事
        ("身份证丢了查资料", "我身份证丢了，要去查资料补办"),
        ("调查人员看户口", "调查人员查看了户口本"),
        ("办身份证", "我今天去办身份证了"),
        # 隐私保护讨论
        ("保护个人信息", "保护个人信息，别发手机号身份证"),
        ("身份证是隐私", "身份证是隐私信息，别乱发"),
        # 反开盒 / 科普 / 举报
        ("别开盒", "大家别开盒，这是违法的"),
        ("开盒是什么意思", "开盒是什么意思？有人科普一下吗"),
        ("举报开盒", "我要举报有人开盒"),
        ("警惕开盒", "警惕开盒，别乱给人发信息"),
        # 银行开户（正常业务）
        ("银行开户", "我去银行开户了"),
        ("客服人工查询", "客服说需要人工查询"),
        # 游戏群日常
        ("游戏聊天", "火盆转职卡怎么获得"),
        ("游戏聊天2", "18星四转也刮痧吗"),
        ("400电话", "客服电话 400-820-8820"),
        ("打码手机号", "我手机号是138****8000"),
    ]

    def test_all_pass(self):
        for name, s in self.CASES:
            with self.subTest(name=name, text=s):
                hits = T.check_text(s)
                self.assertFalse(
                    T.is_violation(hits),
                    msg=f"[{name}] 误判为违规: {[(h.kind, h.severity) for h in hits]}",
                )


class TestTruePositive(unittest.TestCase):
    """真实的开盒内容必须抓到。"""

    CASES = [
        ("真身份证", "他的身份证 11010519491231002X"),
        ("社工库广告", "环球社工库永久防丢链接"),
        ("开户暗号", "（开户8888）"),
        ("接单查人", "接单查人，收费开盒"),
        ("查户籍服务", "查户籍，一个人的全部信息"),
        ("永久防丢", "永久防丢链接 随时查"),
        ("手机号泄露", "他电话13800138000"),
    ]

    def test_all_hit(self):
        for name, s in self.CASES:
            with self.subTest(name=name, text=s):
                hits = T.check_text(s)
                self.assertTrue(
                    T.is_violation(hits),
                    msg=f"[{name}] 漏判: {[(h.kind, h.severity) for h in hits]}",
                )


class TestSeverityDesign(unittest.TestCase):
    """只有 high 才触发处置，medium 只记录。"""

    def test_medium_does_not_trigger(self):
        # 「开盒」在否定语境只给 medium
        hits = T.check_text("别开盒啊")
        self.assertTrue(hits, "应该至少记录一条")
        self.assertTrue(all(h.severity == "medium" for h in hits))
        self.assertFalse(T.is_violation(hits))
        # 但显式允许 medium 时会触发（给用户留开关）
        self.assertTrue(T.is_violation(hits, allow_medium_only=True))

    def test_id_card_is_high(self):
        hits = T.check_text("11010519491231002X")
        ids = [h for h in hits if h.kind == "id_card"]
        self.assertTrue(ids)
        self.assertEqual(ids[0].severity, "high")


class TestIdCardChecksum(unittest.TestCase):
    def test_valid_checksum(self):
        self.assertTrue(T._id18_valid("11010519491231002X"))

    def test_invalid_checksum(self):
        # 末位改错，校验位不通过
        self.assertFalse(T._id18_valid("110105194912310021"))

    def test_all_zeros_body(self):
        self.assertFalse(T._id18_valid("000000000000000000"))


if __name__ == "__main__":
    unittest.main(verbosity=2)