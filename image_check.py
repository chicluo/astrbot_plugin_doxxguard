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
import re

from astrbot.api import logger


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
        logger.info("[doxxguard] 本地 OCR 引擎已就绪")
    except Exception as e:
        _engine_failed = True
        logger.warning(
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
        logger.warning(f"[doxxguard] OCR 失败：{type(e).__name__}: {e}")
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


def image_pixels(path: str) -> int:
    """读图片的像素总数；读不了返回 0。

    用来在 OCR 之前做尺寸过滤。实测抽样 40 张：空识别的 12 张全是
    <200k px 的小图（表情包缩略图、图标），耗时 141~660 ms 全是白干的；
    能出字的 28 张尺寸中位数 1098k px。所以小图直接跳过是纯收益。

    Args:
        path: 本地图片路径。

    Returns:
        宽 × 高；打不开时返回 0（调用方应当当作「不知道」，不要跳过）。
    """
    try:
        from PIL import Image

        with Image.open(path) as im:
            w, h = im.size
        return int(w) * int(h)
    except Exception:
        return 0


def file_digest(path: str) -> str:
    """算文件的 MD5，用于判断两张图是不是同一张。

    为什么不用 URL 去重：QQ 下发的图片 URL 里 `rkey` 每次都变（它是有时效的
    下载令牌），`fileid` 虽然稳定但不保证一定下发；而 `Image.fromURL()` 把
    URL 放进 `file` 字段、`url` 字段是空的，`convert_to_file_path()` 之后
    `url` 还会被改成本地路径。URL 这条路靠不住。

    内容哈希才反映「是不是同一张图」：重复发送、转发回环、同图多群刷屏都能识别。

    Args:
        path: 本地图片路径。

    Returns:
        32 位十六进制 MD5；读不了返回空串。
    """
    import hashlib

    try:
        h = hashlib.md5()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ""


# ------------------------------------------------------------ 合并转发里的图

_ATTACHMENT_URL_RE = re.compile(r"URL:\s*(\S+)")


def extract_embedded_image_urls(text: str) -> list[str]:
    """从合并转发的纯文本里抠出图片 URL。

    QQ 对 `message_type=102` 的聊天记录**不下发 attachments 数组**，但会把每张
    图的元信息写进 content 文本，形如：

        === 消息 2 ===
        [发送者] QQ用户
        [附件1] 类型:图片 文件名:xxx.jpg 尺寸:864x1920 大小:118.5KB URL:https://...

    不把 URL 抠出来，整条转发里的图就全瞎了——文字能命中，图片一张都查不到。
    这里只认带 `[附件N]` 或 `URL:` 的行，URL 之后不允许空白，避免把后文吃进来。

    Args:
        text: 合并转发的 content 文本。

    Returns:
        去重后的 URL 列表，保持出现顺序。
    """
    if not text or "URL:" not in text:
        return []
    urls: list[str] = []
    for line in text.splitlines():
        # 只认附件行。普通聊天里写一句「URL: https://xxx」不该触发下载。
        if "[附件" not in line:
            continue
        m = _ATTACHMENT_URL_RE.search(line)
        if not m:
            continue
        url = m.group(1).strip().rstrip("，。；、）)")
        if url.startswith(("http://", "https://")) and url not in urls:
            urls.append(url)
    return urls


def download_to_temp(url: str, max_bytes: int = 20 * 1024 * 1024) -> str:
    """把远程图片下到临时文件，返回路径。调用方负责删除。

    QQ 的 `multimedia.nt.qq.com.cn` 下载链接带 rkey，时效有限，所以是「用到
    才下、下完即删」，不做长期缓存。

    Args:
        url: 图片地址。
        max_bytes: 体积上限，超过就放弃。

    Returns:
        临时文件路径。

    Raises:
        Exception: 网络失败或超限时抛出，由调用方记日志跳过。
    """
    import os
    import tempfile
    import urllib.request

    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    fd, path = tempfile.mkstemp(prefix="doxxguard_", suffix=".img")
    os.close(fd)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = resp.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"图片超过 {max_bytes // 1024 // 1024}MB")
        if not data:
            raise ValueError("空响应")
        with open(path, "wb") as f:
            f.write(data)
        return path
    except Exception:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise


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