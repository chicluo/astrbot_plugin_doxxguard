# -*- coding: utf-8 -*-
"""构造号 / 公开服务号的识别。

真实事件（2026-12-21）推动了这一组用例：某成员在群里贴了自己和 bot 的
登录联调记录，用的是 13800000000~13800000005 这类编出来的号码，
两条消息共 `phone` 命中 21 次、全部判 high，触发了撤回 + 禁言。
这些号码不指向任何真人，属于纯误判。

设计取舍见 `text_rules.KNOWN_TEST_PREFIXES` 上方的注释：
运营商名单不可靠（四家里只有广电公布过测试号段），所以只认结构证据；
而且**完全不看文字措辞**——「这是测试号」谁都能写，按语境放行等于留后门。
`TestContextCannotBypass` 就是钉死这一点的。
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import text_rules as T


class TestSyntheticDetection(unittest.TestCase):
    def test_repeated_tail(self):
        hits = T.check_text("我的号 13800000000")
        self.assertEqual([h.kind for h in hits], ["phone_synthetic"])
        self.assertEqual(hits[0].severity, "medium")

    def test_all_same_digit_tail(self):
        hits = T.check_text("13888888888")
        self.assertEqual(hits[0].kind, "phone_synthetic")

    def test_guangdian_test_prefix(self):
        # 中国广电 2021 年 5G 内部友好用户放号测试段
        hits = T.check_text("19210701001")
        self.assertEqual(hits[0].kind, "phone_synthetic")

    def test_guangdian_prefix_outside_range_still_synthetic(self):
        # 同段内任意号都算：那个段整段都是测试放号，不存在真实用户
        hits = T.check_text("19210701555")
        self.assertEqual(hits[0].kind, "phone_synthetic")

    def test_consecutive_batch(self):
        text = "13800000000 13800000001 13800000002 13800000003"
        hits = T.check_text(text)
        self.assertEqual({h.kind for h in hits}, {"phone_synthetic"})
        self.assertEqual(len(hits), 4)

    def test_consecutive_batch_low_tails(self):
        # 真实事件里的形状：同前缀 + 尾号 000~005
        text = "\n".join(f"1381234500{i}" for i in range(6))
        hits = T.check_text(text)
        self.assertEqual({h.kind for h in hits}, {"phone_synthetic"})
        self.assertEqual(len(hits), 6)


class TestRealNumbersUnaffected(unittest.TestCase):
    def test_single_real_number_stays_high(self):
        hits = T.check_text("联系他 13912345678")
        self.assertEqual(hits[0].kind, "phone")
        self.assertEqual(hits[0].severity, "high")

    def test_two_unrelated_real_numbers_stay_high(self):
        hits = T.check_text("13912345678 和 15987654321")
        self.assertEqual({h.kind for h in hits}, {"phone"})
        self.assertTrue(all(h.severity == "high" for h in hits))

    def test_wide_spread_same_prefix_not_downgraded(self):
        # 同前缀但尾号跨度极大：不像构造出来的批次，保持 high
        text = "13800000001 13800005000 13800009999"
        hits = T.check_text(text)
        self.assertEqual({h.kind for h in hits}, {"phone"})

    def test_mobile_recharge_hotline_is_real_number(self):
        # 13800138000 是移动真实分配的充值热线，不是测试号
        hits = T.check_text("充值打 13800138000")
        self.assertEqual(hits[0].kind, "phone")
        self.assertEqual(hits[0].severity, "high")


class TestSmsc(unittest.TestCase):
    """短信中心号码是公开的运营商服务号，拿它联调不该判违规。"""

    def test_china_mobile_smsc(self):
        # 北京 010 -> 100；深圳 0755 -> 755
        for num in ("13800100500", "13800210500", "13800755500"):
            hits = T.check_text(f"短信中心号码是 {num}")
            self.assertEqual(hits[0].kind, "phone_smsc", num)
            self.assertEqual(hits[0].severity, "medium", num)

    def test_china_unicom_smsc(self):
        for num in ("13010112500", "13010314500"):
            hits = T.check_text(f"SMSC {num}")
            self.assertEqual(hits[0].kind, "phone_smsc", num)

    def test_smsc_not_violation(self):
        hits = T.check_text("把短信中心号码设成 13800100500")
        self.assertFalse(T.is_violation(hits))

    def test_lookalike_is_not_smsc(self):
        # 14000000500 不符合 13800 开头
        hits = T.check_text("14000100500")
        self.assertEqual(hits[0].kind, "phone")


class TestBatchShapes(unittest.TestCase):
    def test_same_head_and_tail_batch(self):
        # 真实截图的形状：三个号码前三位 138、后三位 000，只有中间不同。
        # OCR 出来的就是 13800123000 / 13800456000 / 13800789000 这类。
        text = "13800123000 13800456000 13800789000"
        hits = T.check_text(text)
        self.assertEqual({h.kind for h in hits}, {"phone_synthetic"})
        self.assertEqual(len(hits), 3)

    def test_two_same_head_tail_stay_high(self):
        # 只有两个时不判构造：真开盒一次贴两个号很常见
        text = "13800123000 13800456000"
        hits = T.check_text(text)
        self.assertEqual({h.kind for h in hits}, {"phone"})


class TestContextCannotBypass(unittest.TestCase):
    """写了「测试号」也不能把真实号码降级 —— 否则就是真开盒的后门。"""

    def test_self_declared_test_number_still_high(self):
        hits = T.check_text("这是测试号，别当真：13912345678")
        self.assertEqual(hits[0].kind, "phone")
        self.assertEqual(hits[0].severity, "high")

    def test_dont_use_real_number_still_high(self):
        hits = T.check_text("不要用真号码，随便编一个 13912345678")
        self.assertEqual(hits[0].kind, "phone")
        self.assertTrue(T.is_violation(hits))

    def test_mock_keyword_still_high(self):
        hits = T.check_text("mock 数据 15987654321")
        self.assertEqual(hits[0].kind, "phone")

    def test_fake_context_still_violation(self):
        # 「假号码」+ 真实号 → 依然处置
        hits = T.check_text("这是假号码 13912345678")
        self.assertTrue(T.is_violation(hits))


class TestViolationVerdict(unittest.TestCase):
    def test_synthetic_only_is_not_violation(self):
        hits = T.check_text("13800000000 13800000001 13800000002")
        self.assertFalse(T.is_violation(hits))

    def test_synthetic_plus_real_is_violation(self):
        hits = T.check_text("13800000000 和 13912345678")
        self.assertTrue(T.is_violation(hits))

    def test_smsc_only_is_not_violation(self):
        hits = T.check_text("短信中心号 13800100500")
        self.assertFalse(T.is_violation(hits))


class TestRedactStillMasks(unittest.TestCase):
    def test_synthetic_numbers_masked_in_evidence(self):
        # 留证里也不能留完整号码，哪怕它是假号
        out = T.redact("我用 13800000000 试的")
        self.assertNotIn("13800000000", out)
        self.assertIn("138*****000", out)


if __name__ == "__main__":
    unittest.main()
