# -*- coding: utf-8 -*-
"""主插件：群聊「开盒」内容拦截。

流程
----
群消息 → 全量收下 → 前置过滤（群白名单/管理员/机器人自身/冷却）
      → 文本规则（正则+词表）
      → 图片：交给视觉模型
      → 命中：按配置处置（撤回/禁言/踢人）+ 私聊告警 + 留证

设计取舍
--------
- **默认只告警不处置**。开盒误判的代价很高（撤回正常消息、禁言无辜用户），
  所以 action_mode 默认 `notify`，先用一周看误报，再切 `act`。
- **告警只走私聊给主人**，群里不提示，避免打草惊蛇也让被误判者难堪。
- **图片检查按概率采样**，因为每张图都是一次模型调用。
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from astrbot.api import AstrBotConfig, logger, star
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Image, Plain
from astrbot.core.platform.message_type import MessageType
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

from . import image_check, qq_action, text_rules

PLUGIN_NAME = "astrbot_plugin_doxxguard"

ACTION_NOTIFY = "notify"
ACTION_ACT = "act"

# 官方禁言接口上限：30 天
MAX_MUTE_SECONDS = 30 * 86400


def _data_dir() -> Path:
    d = Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def _load_json(path: Path, default):
    try:
        return json.loads(path.read_text("utf-8"))
    except Exception:
        return default


def _append_jsonl(path: Path, obj: dict) -> None:
    """追加一条留证。序列化失败要打日志，不能静默吞掉。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(obj, ensure_ascii=False, default=str)
        with path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception as e:
        logger.error(
            f"[doxxguard] 留证写入失败：{type(e).__name__}: {e}"
        )


class DoxxGuard(star.Star):
    def __init__(self, context: star.Context, config: AstrBotConfig) -> None:
        super().__init__(context, config)
        self.config = config
        # (platform_id, member_openid) -> 上次检查的时间戳
        self._cooldown: dict[tuple[str, str], float] = {}
        self._actions: dict[str, qq_action.QQGroupActions] = {}

    # ------------------------------------------------------------ 配置
    def _cfg(self, key, default=None):
        try:
            return self.config.get(key, default)
        except AttributeError:
            return default

    def _in_scope(self, event: AstrMessageEvent) -> bool:
        groups = {
            str(g).strip()
            for g in (self._cfg("group_scope", ["0"]) or [])
            if str(g).strip()
        }
        if not groups:
            return False
        if "0" in groups:
            return True
        return str(event.get_group_id() or "") in groups

    def _owner_ids(self) -> set[str]:
        raw = self._cfg("owner_openids", []) or []
        if isinstance(raw, str):
            raw = [x for x in raw.replace(",", " ").split() if x]
        return {str(x).strip() for x in raw if str(x).strip()}

    def _action_api(self, event: AstrMessageEvent) -> qq_action.QQGroupActions | None:
        pid = str(event.unified_msg_origin).split(":", 1)[0]
        if pid in self._actions:
            return self._actions[pid]
        adapter = None
        try:
            adapter = self.context.get_platform_inst(pid)
        except Exception:
            pass
        creds = self._cfg("platform_credentials", {}) or {}
        appid = ""
        secret = ""
        if isinstance(creds, dict):
            pair = creds.get(pid) or {}
            if isinstance(pair, dict):
                appid = str(pair.get("appid") or "")
                secret = str(pair.get("secret") or "")
        inst = qq_action.QQGroupActions(adapter=adapter, appid=appid, secret=secret)
        self._actions[pid] = inst
        return inst

    # ------------------------------------------------------------ 主流程
    @filter.event_message_type(filter.EventMessageType.ALL, priority=60)
    async def guard(self, event: AstrMessageEvent):
        # 只把「取字段」这类可预期操作放在 try 里；检查和处置各自的
        # 异常在内部处理，避免一个 bug 被外层静默吞掉。
        try:
            if event.get_message_type() != MessageType.GROUP_MESSAGE:
                return
            if not str(event.get_platform_name()).startswith("qq_official"):
                return
            group_id = str(event.get_group_id() or "")
            sender = str(event.get_sender_id() or "")
            pid = str(event.unified_msg_origin).split(":", 1)[0]
            text = event.get_message_str() or ""
        except Exception as e:
            logger.warning(f"[doxxguard] 取事件字段失败：{e}")
            return

        if not self._in_scope(event):
            logger.debug(f"[doxxguard] 跳过：群不在作用范围 {group_id}")
            return
        if not sender:
            return
        owners = self._owner_ids()
        if owners and sender in owners:
            logger.debug(f"[doxxguard] 跳过：发送者豁免 {sender[:12]}…")
            return

        # 冷却：**进入检查前就记时间**，否则每条消息每张图都会跑 OCR。
        # 之前写成「命中后才记」，等于没节流。
        ck = (pid, sender)
        cooldown = int(self._cfg("user_cooldown_seconds", 60) or 60)
        now = time.time()
        if now - self._cooldown.get(ck, 0) < cooldown:
            return
        self._cooldown[ck] = now
        self._prune_cooldown(now, cooldown)

        hits = []

        # --- 文本 ---
        opts = self._cfg("text_rules", {}) or {}
        try:
            hits.extend(
                text_rules.check_text(
                    text,
                    id_card=opts.get("id_card", True),
                    phone=opts.get("phone", True),
                    bank_card=opts.get("bank_card", False),
                    express=opts.get("express", False),
                )
            )
        except Exception:
            logger.exception("[doxxguard] 文本规则异常")

        # --- 图片 ---
        image_verdicts = []
        if self._cfg("image_enable", True):
            try:
                images = [
                    c for c in event.get_messages() if isinstance(c, Image)
                ]
            except Exception:
                images = []
            limit = int(self._cfg("max_images_per_message", 2) or 2)
            for comp in images[:limit]:
                try:
                    verdict = await self._check_one_image(comp, event, opts)
                except Exception:
                    logger.exception("[doxxguard] 图片检查异常")
                    continue
                if verdict is None:
                    continue
                image_verdicts.append(verdict)
                hits.extend(verdict.get("_hits", []))

        violation = text_rules.is_violation(
            hits, allow_medium_only=bool(self._cfg("medium_counts", False))
        )
        if not violation:
            return

        try:
            await self._handle(event, hits, image_verdicts)
        except Exception:
            logger.exception("[doxxguard] 处置流程异常")

    def _prune_cooldown(self, now: float, cooldown: int) -> None:
        """字典只增不减会长期膨胀，超过阈值时清掉过期项。"""
        if len(self._cooldown) < 500:
            return
        ttl = max(cooldown * 4, 600)
        for k in [k for k, t in self._cooldown.items() if now - t > ttl]:
            self._cooldown.pop(k, None)

    async def _check_one_image(self, comp, event, text_opts) -> dict | None:
        """检查一张图片：先本地 OCR，再按需叠加视觉模型。

        返回带 `_hits` 的字典；无有效结果时返回 None。
        """
        try:
            path = await comp.convert_to_file_path()
        except Exception as e:
            logger.debug(f"[doxxguard] 图片取本地路径失败：{e}")
            return None

        verdict: dict = {
            "source": [],
            "category": "none",
            "detail": "",
            "text": "",
            "url": getattr(comp, "url", "") or "",
            "_hits": [],
        }

        # 1) 本地 OCR：把图里的字抠出来，走文本规则
        if self._cfg("ocr_enable", True):
            try:
                ocr_text, conf = await image_check.ocr_image(path)
            except Exception as e:
                ocr_text, conf = "", 0.0
                logger.warning(f"[doxxguard] OCR 异常：{e}")
            if ocr_text:
                verdict["text"] = ocr_text[:500]
                verdict["ocr_conf"] = round(conf, 3)
                min_conf = float(self._cfg("ocr_min_confidence", 0.5) or 0.5)
                if conf >= min_conf:
                    ocr_hits = text_rules.check_text(
                        ocr_text,
                        id_card=text_opts.get("id_card", True),
                        phone=text_opts.get("phone", True),
                        bank_card=text_opts.get("bank_card", False),
                        express=text_opts.get("express", False),
                    )
                    if ocr_hits:
                        verdict["source"].append("ocr")
                        verdict["category"] = ocr_hits[0].kind
                        verdict["detail"] = (
                            f"图中文字命中 {len(ocr_hits)} 项："
                            + "、".join(h.detail for h in ocr_hits[:3])
                        )
                        for h in ocr_hits:
                            # 标成 img:xxx，告警里能看出是图里识别出来的
                            h.kind = f"img:{h.kind}"
                        verdict["_hits"] = ocr_hits

        # 2) 视觉模型（可选，需配置 provider）
        vid = str(self._cfg("vision_provider_id", "") or "").strip()
        if vid:
            try:
                provider = self.context.get_provider_by_id(vid)
            except Exception:
                provider = None
            if provider is not None:
                v = await image_check.check_image_vision(provider, path)
                if v.doxxing:
                    verdict["source"].append("vision")
                    verdict["category"] = v.category
                    verdict["detail"] = (
                        f"{verdict['detail']}；视觉模型：{v.detail}"
                        if verdict["detail"]
                        else f"视觉模型：{v.detail}"
                    )
                    verdict["_hits"].append(
                        text_rules.Hit(
                            f"img:vision:{v.category}", v.detail, "high"
                        )
                    )

        if not verdict["source"]:
            # 没有命中，但如果 OCR 出了文字，也记一笔方便调试
            if verdict["text"]:
                verdict["source"].append("ocr_nohit")
                verdict["category"] = "none"
            else:
                return None
        return verdict

    # ------------------------------------------------------------ 处置
    async def _handle(self, event: AstrMessageEvent, hits, image_verdicts):
        group_id = str(event.get_group_id() or "")
        sender = str(event.get_sender_id() or "")
        mode = str(self._cfg("action_mode", ACTION_NOTIFY) or ACTION_NOTIFY)

        record = {
            "ts": int(time.time()),
            "group_id": group_id,
            "sender": sender,
            "sender_name": event.get_sender_name(),
            "message_id": getattr(event.message_obj, "message_id", ""),
            "text": (event.get_message_str() or "")[:500],
            "hits": [h.as_dict() for h in hits],
            # 图片判定里带着 Hit 对象，必须剔掉才能 JSON 序列化
            "images": [
                {k: v for k, v in im.items() if k != "_hits"}
                for im in image_verdicts
            ],
            "mode": mode,
            "actions": [],
        }

        if mode == ACTION_ACT:
            api = self._action_api(event)
            mid = getattr(event.message_obj, "message_id", "")
            if self._cfg("act_recall", True) and mid and group_id:
                try:
                    await api.recall(group_id, mid)
                    record["actions"].append("recall:ok")
                except Exception as e:
                    record["actions"].append(f"recall:fail:{e}")

            # 禁言是主要处置手段（最长 30 天）。踢人是内邀能力，官方接口
            # 对普通开发者返回 50105002，所以这里不做踢人。
            mute_sec = int(self._cfg("act_mute_seconds", 0) or 0)
            if mute_sec > 0 and group_id and sender:
                mute_sec = min(mute_sec, MAX_MUTE_SECONDS)
                try:
                    await api.mute(group_id, sender, mute_sec)
                    record["actions"].append(f"mute:ok:{mute_sec}")
                except Exception as e:
                    record["actions"].append(f"mute:fail:{e}")

        _append_jsonl(_data_dir() / "events.jsonl", record)
        await self._alert(record)

        # act 模式下已经处置，别让这条消息再走默认流水线
        # （否则机器人还会对开盒内容生成回复）。
        if mode == ACTION_ACT:
            try:
                event.stop_event()
            except Exception:
                pass

    async def _alert(self, record: dict):
        umo = str(self._cfg("alert_umo", "") or "").strip()
        if not umo:
            # alert_openids 是 {平台实例ID: openid}，必须拼成
            # <实例ID>:FriendMessage:<openid> 才是合法 umo。
            # 直接把 openid 当 umo 会抛 ValueError，被吞成「推送失败」。
            raw = self._cfg("alert_openids", {}) or {}
            if isinstance(raw, dict):
                for pid, openid in raw.items():
                    if pid and openid:
                        umo = f"{pid}:FriendMessage:{openid}"
                        break
        if not umo:
            logger.warning(
                "[doxxguard] 命中但未配置告警目标（alert_umo / alert_openids）"
            )
            self._alert_to_file(record, "未配置告警目标")
            return

        lines = ["【开盒拦截】" + ("已处置" if record["mode"] == ACTION_ACT else "仅告警")]
        lines.append(f"群：{record['group_id']}")
        lines.append(
            f"发送者：{record['sender_name']}（{record['sender'][:8]}…）"
        )
        lines.append(f"时间：{time.strftime('%m-%d %H:%M:%S', time.localtime(record['ts']))}")
        for h in record["hits"]:
            lines.append(f"· {h['kind']}: {h['detail']}")
        if record["text"]:
            lines.append(f"原文：{record['text'][:200]}")
        if record["images"]:
            lines.append(f"图片：{len(record['images'])} 张")
            for im in record["images"]:
                src = "、".join(im.get("source") or []) or "?"
                lines.append(f"  [{src}] {im.get('category')}：{im.get('detail')}")
                if im.get("ocr_conf"):
                    lines.append(f"    OCR 置信度 {im['ocr_conf']}")
                if im.get("text"):
                    lines.append(f"    图中文字：{im['text'][:200]}")
        if record["actions"]:
            lines.append("动作：" + "、".join(record["actions"]))
        if record["message_id"]:
            lines.append(f"message_id：{record['message_id']}")

        text = "\n".join(lines)
        try:
            await self.context.send_message(umo, MessageChain([Plain(text)]))
        except Exception as e:
            logger.warning(f"[doxxguard] 告警推送失败：{e}")
            self._alert_to_file(record, f"推送失败 {e}")

    def _alert_to_file(self, record: dict, reason: str) -> None:
        """告警送不出去时落到文件，至少不丢。

        私聊主动消息有每日配额，耗尽会静默失败；这里兜底留痕。
        """
        try:
            path = _data_dir() / "alerts_failed.jsonl"
            _append_jsonl(
                path, {"reason": reason, **record}
            )
        except Exception:
            logger.exception("[doxxguard] 告警兜底落盘也失败了")

    # ------------------------------------------------------------ 指令
    @filter.command("doxxguard")
    async def cmd_status(self, event: AstrMessageEvent):
        """/doxxguard —— 查看拦截状态（仅主人、仅私聊）。"""
        if event.get_message_type() != MessageType.FRIEND_MESSAGE:
            return
        if str(event.get_sender_id() or "") not in self._owner_ids():
            return
        scope = self._cfg("group_scope", [])
        yield event.plain_result(
            "开盒拦截配置\n"
            f"作用群：{scope}\n"
            f"模式：{self._cfg('action_mode', ACTION_NOTIFY)}\n"
            f"文本规则：{self._cfg('text_rules', {})}\n"
            f"图片审核：{self._cfg('image_enable', True)}\n"
            f"告警目标：{self._cfg('alert_umo', '') or '(由 alert_openids 解析)'}"
        )
