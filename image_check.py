# -*- coding: utf-8 -*-
"""图片识别：本地 OCR 为主，视觉模型为可选增强。

为什么默认走本地 OCR
--------------------
商业内容安全 API（腾讯云 AMS、百度 AIP）只判色情/暴恐/广告/辱骂，
**不判定「这是别人的身份证」或「这是社工库广告」**，会直接放行。
视觉大模型能判，但需要用户自备 provider 和 API key，有成本、有延迟。

而绝大多数开盒类图片——社工库广告、证件截图、快递面单、聊天记录——
**核心信息都在文字上**。本地 OCR 把字抠出来，交给 text_rules 判断，
零成本、零延迟、离线可用。

代价：对「没有文字的照片」（如手持身份证自拍）无效。那种场景需要
配置视觉模型（`vision_provider_id`），两者可以叠加。

依赖：`rapidocr-onnxruntime`（纯 ONNX，不需要 Paddle）。
未安装时自动降级，不影响插件加载。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re

_plugin_logger = None
_fallback_logger = logging.getLogger("doxxguard")


def _log():
    """惰性取 AstrBot 的插件 logger。

    顶层 `from astrbot.api import logger` 会触发 AstrBot 配置初始化，
    在单元测试时把 `data/t2i_templates` 写到当前目录。惰性加载避免这个副作用，
    也让本模块能脱离 AstrBot 单独测试。
    """
    global _plugin_logger
    if _plugin_logger is not None:
        return _plugin_logger
    try:
        from astrbot.api import logger as _l

        _plugin_logger = _l
    except Exception:
        _plugin_logger = _fallback_logger
    return _plugin_logger


# ---------------------------------------------------------------- OCR

_engine = None
_engine_failed = False


def _get_engine():
    """懒加载 OCR 引擎。首次初始化约 5 秒，之后复用。"""
    global _engine, _engine_failed
    if _engine is not None or _engine_failed:
        return _engine
    try:
        from rapidocr_onnxruntime import RapidOCR

        _engine = RapidOCR()
        _log().info("[doxxguard] 本地 OCR 引擎已就绪")
    except Exception as e:
        _engine_failed = True
        _log().warning(
            f"[doxxguard] 本地 OCR 不可用（{type(e).__name__}: {e}），"
            "图片检测将退化为仅视觉模型"
        )
    return _engine


def ocr_available() -> bool:
    return _get_engine() is not None


def ocr_image_sync(path: str) -> tuple[str, float]:
    """同步 OCR 一张本地图片，返回 (拼接文本, 平均置信度)。

    Args:
        path: 本地图片文件路径。
    """
    eng = _get_engine()
    if eng is None:
        return "", 0.0
    try:
        result, _ = eng(path)
    except Exception as e:
        _log().warning(f"[doxxguard] OCR 失败：{type(e).__name__}: {e}")
        return "", 0.0
    if not result:
        return "", 0.0

    texts = []
    confs = []
    for item in result:
        # rapidocr 返回 [box, text, confidence]
        try:
            text = str(item[1]).strip()
            conf = float(item[2])
        except (IndexError, TypeError, ValueError):
            continue
        if text:
            texts.append(text)
            confs.append(conf)
    avg = sum(confs) / len(confs) if confs else 0.0
    return "\n".join(texts), avg


async def ocr_image(path: str) -> tuple[str, float]:
    """OCR 放到线程池，避免阻塞事件循环（单张约 2-3 秒）。"""
    return await asyncio.to_thread(ocr_image_sync, path)


# ---------------------------------------------------------------- 视觉模型

SYSTEM_PROMPT = """你是群聊内容安全审核员，只判断一件事：这张图片是否与**非法获取或买卖
他人个人信息**（俗称「开盒」「社工库」「人肉」）有关。

判定为「是」的情形（任一命中即算）：

**A. 开盒服务广告 / 黑产推广**
- 出现「社工库」「开盒」「人肉」「查户籍」「查人」「查全家」「定位」
  「开房记录」「通话记录」等字样的广告图
- 提供「人工查询」「机器人查询」「开户」「代查」服务的宣传图
- 引流用的 QQ 号 / 机器人 ID / 群号 + 上述服务描述的组合
- 标注「永久防丢链接」「免费查」等话术的推广图

**B. 他人身份证件**
- 身份证、户口本、护照、驾驶证、学生证、社保卡的正面/反面照片
- 手持身份证自拍

**C. 他人隐私单据**
- 快递面单（含收件人姓名 + 手机号 + 地址）
- 通讯录截图、手机号列表截图
- 银行流水、征信报告、缴费单等含姓名与证件号/卡号
- 手写纸条写着某人的姓名、住址、电话、身份证号

**D. 公示他人隐私**
- 聊天截图里露出上述任一证件的号码或清晰照片
- 公开挂人时附带他人隐私信息（即使打码，能辨认身份也算）

判定为「否」的情形：
- 游戏截图、卡牌图鉴、成绩排行
- 普通聊天记录截图（不含证件号、住址、社工库字样）
- 商品图、风景、表情包、梗图
- 本人的自拍或普通生活照
- 公开信息的政府公告、公示名单（不含手机号/身份证号/门牌号）

注意：图片里的文字可能被涂黑或打码，只要**语义上指向**上述黑产服务
（如「社工库」「开盒」字样清晰可见），就判「是」。

只输出一个 JSON 对象，不要任何解释、不要 markdown 代码块：
{"doxxing": true 或 false, "category": "命中的类别，未命中填 none", "detail": "一句话说明看到了什么"}

category 取值：social_engineering_db（社工库广告）、id_card（身份证件）、
privacy_doc（隐私单据）、privacy_leak（公示隐私）、none。

如果图片模糊到无法判断，输出 {"doxxing": false, "category": "unclear", "detail": "模糊"}
"""


class ImageVerdict:
    __slots__ = ("doxxing", "category", "detail", "raw", "source")

    def __init__(
        self,
        doxxing: bool,
        category: str,
        detail: str,
        raw: str = "",
        source: str = "",
    ):
        self.doxxing = doxxing
        self.category = category
        self.detail = detail
        self.raw = raw
        self.source = source

    def __repr__(self) -> str:
        return f"ImageVerdict({self.doxxing}, {self.category}, {self.detail})"

    def as_dict(self) -> dict:
        return {
            "doxxing": self.doxxing,
            "category": self.category,
            "detail": self.detail,
            "source": self.source,
        }


_JSON_RE = re.compile(r"\{.*?\}", re.S)


def parse_verdict(text: str) -> ImageVerdict:
    """从模型输出里抠出 JSON。解析失败按「不违规」放行（fail-open）。

    宁可漏判也不误杀：误杀会撤回正常图片、禁言无辜用户，代价远高于漏判一条。
    """
    if not text:
        return ImageVerdict(False, "parse_error", "空响应")
    m = _JSON_RE.search(text)
    candidate = m.group(0) if m else text
    try:
        d = json.loads(candidate)
    except ValueError:
        return ImageVerdict(False, "parse_error", text[:120], text)
    flag = d.get("doxxing")
    if isinstance(flag, str):
        flag = flag.strip().lower() in ("true", "yes", "1", "是")
    return ImageVerdict(
        bool(flag),
        str(d.get("category") or "none"),
        str(d.get("detail") or "")[:200],
        text,
    )


async def check_image_vision(provider, image_url: str) -> ImageVerdict:
    """调用视觉模型判断一张图（需要用户配置支持图片的 provider）。"""
    if not image_url:
        return ImageVerdict(False, "no_url", "无图片地址", source="vision")
    try:
        resp = await provider.text_chat(
            prompt="判断这张图片是否与开盒/社工库/他人隐私信息有关。",
            image_urls=[image_url],
            system_prompt=SYSTEM_PROMPT,
        )
    except Exception as e:
        return ImageVerdict(
            False, "call_error", f"{type(e).__name__}: {e}", source="vision"
        )

    text = getattr(resp, "completion_text", None) or str(resp)
    v = parse_verdict(text)
    v.source = "vision"
    return v