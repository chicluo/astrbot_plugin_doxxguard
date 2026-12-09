# -*- coding: utf-8 -*-
"""OCR 通道 + 社工库词表的集成测试。

真实图片测试需要自备样本：设置环境变量 `DOXXGUARD_TEST_IMAGE`
指向一张含「社工库 / 身份证 / 快递单」文字的图片。没有则跳过。
仓库里不放样本图——这类图本身含他人隐私。
"""

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import _astrbot_stub  # noqa: E402

_astrbot_stub.install()

import image_check as I  # noqa: E402
import text_rules as T  # noqa: E402

SAMPLE = Path(os.environ.get("DOXXGUARD_TEST_IMAGE", "")) if os.environ.get(
    "DOXXGUARD_TEST_IMAGE"
) else None


class TestSocialDbTerms(unittest.TestCase):
    def test_ocr_text_from_ad(self):
        """真实社工库广告图 OCR 出来的文字，应判违规。"""
        text = "\n".join(
            [
                "环球社工库永久防丢链接",
                "高级人工查询：@hqcia",
                "永久机器人ID：@kh8888",
                "（开户8888）",
                "QQ号 22.41",
                "电话 19个11...",
                "服务商：未知运营商",
            ]
        )
        hits = T.check_text(text)
        kinds = [h.kind for h in hits]
        self.assertIn("social_db", kinds)
        self.assertTrue(T.is_violation(hits))

    def test_social_db_word_alone(self):
        # 无歧义的黑话，单独出现即违规
        for s in ["有社工库吗", "开盒服务", "查户籍吗", "人肉搜索"]:
            with self.subTest(s=s):
                self.assertTrue(T.is_violation(T.check_text(s)))

    def test_ambiguous_words_need_context(self):
        """有歧义的词单独出现**不能**判违规，否则误杀正常聊天。"""
        for s in ["人工查询", "我去银行开户了", "客服说需要人工查询"]:
            with self.subTest(s=s):
                self.assertFalse(
                    T.is_violation(T.check_text(s)),
                    msg=f"{s} 被误判",
                )

    def test_normal_does_not_trigger(self):
        """「开户」在银行语境里是正常词，但单独出现不该判违规。

        注意：词表里有「人工查询」「开盒」等，这里只测没这些词的正常聊天。
        """
        for s in [
            "我去银行开户了",
            "今天办身份证",
            "这卡怎么转职",
            "客服电话 400-820-8820",
        ]:
            with self.subTest(s=s):
                hits = T.check_text(s)
                self.assertFalse(
                    T.is_violation(hits),
                    msg=f"{s} 误判: {[h.kind for h in hits]}",
                )


@unittest.skipUnless(
    SAMPLE and SAMPLE.exists(),
    "设置 DOXXGUARD_TEST_IMAGE 指向一张含敏感文字的图片才跑此项",
)
class TestOcr(unittest.TestCase):
    def test_ocr_available(self):
        self.assertTrue(I.ocr_available())

    def test_ocr_extracts_social_db(self):
        text, conf = I.ocr_image_sync(str(SAMPLE))
        self.assertTrue(text, "OCR 没识别出文字")
        self.assertGreater(conf, 0.8)
        self.assertIn("社工库", text)
        # OCR 文本丢给规则，必须命中
        hits = T.check_text(text)
        self.assertTrue(T.is_violation(hits), msg=f"OCR 文本未命中: {text}")


if __name__ == "__main__":
    unittest.main(verbosity=2)