# -*- coding: utf-8 -*-
"""主插件：群聊「开盒」内容拦截。

流程
----
群消息 → 全量收下 → 前置过滤（群白名单/管理员/机器人自身/重复图）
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
import os
import re
import time
from pathlib import Path

from astrbot.api import AstrBotConfig, logger, star
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import At, Image, Plain
from astrbot.core.platform.message_type import MessageType

from . import image_check, qq_action, text_rules

PLUGIN_NAME = "astrbot_plugin_doxxguard"

ACTION_NOTIFY = "notify"
ACTION_ACT = "act"

# 官方禁言接口上限：30 天
MAX_MUTE_SECONDS = 30 * 86400


def _plugin_data_root() -> Path:
    """<AstrBot>/data/plugin_data，兼容 4.10 起的各版本。

    别用 get_astrbot_plugin_data_path()：它是 4.30 才有的内部函数，市场审核
    环境跑最低稳定版 4.10.0，import 直接就 plugin_import_failed
    （2026-12-28 实际被拦一次）。这里只用 4.10 就有的 get_astrbot_data_path()。
    """
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        return Path(get_astrbot_data_path()) / "plugin_data"
    except Exception:
        # 极端兜底：老版本或结构变动时按 ASTRBOT_ROOT / 当前工作目录推。
        root = os.environ.get("ASTRBOT_ROOT") or os.getcwd()
        return Path(root) / "data" / "plugin_data"


def _data_dir() -> Path:
    d = _plugin_data_root() / PLUGIN_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def _load_json(path: Path, default):
    try:
        return json.loads(path.read_text("utf-8"))
    except Exception:
        return default


def _as_dict(value) -> dict:
    """把配置里的映射读成 dict，兼容旧 dict 和新 JSON 字符串。

    4.10 的配置 schema 没有 dict 类型，动态键值表只能用 string 存 JSON；
    老配置里这些项仍是 dict，不能因为升级就丢掉。
    """
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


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
        self._actions: dict[str, qq_action.QQGroupActions] = {}
        # 工作量统计：notify 模式只记命中，看不到「到底检查了多少」，
        # 无法判断 OCR 是否在跑、成本多大。这里累计计数器，定期打日志。
        self._stats: dict[str, float] = {}
        self._stats_task: asyncio.Task | None = None
        # (platform_id, group_id) -> {"admin": True/False/None, "full": bool, "ts": float}
        # admin 要发 HTTP 探测，按 TTL 缓存；full 一旦为真就一直为真。
        self._caps: dict[tuple[str, str], dict] = {}
        # 图片内容哈希 -> {"ts", "sig"}。检测过但没命中的图在窗口内跳过，
        # 防止连发/转发回环重复跑 OCR。sig 同样是 text_rules 指纹：
        # 规则一改，旧的「放行」判断立即作废，图片会重新检测。
        # （黑名单同理，见 _bad_images。）
        self._seen_images: dict[str, dict] = {}
        # 已确认违规的图片哈希 -> {ts, kind, sig}。再次出现直接按违规处理，
        # 不再跑 OCR —— 否则「发一次被禁言，换个号再发同一张图」就放行了。
        # sig 是当时 text_rules 的指纹：规则一改，旧记录自动失效，避免
        # 「误判入库 -> 修了规则 -> 黑名单还在处置」这种修不掉的情况。
        self._bad_images: dict[str, dict] = {}
        self._bad_loaded = False

    # ------------------------------------------------------------ 统计
    def _bump(self, key: str, value: float = 1) -> None:
        self._stats[key] = self._stats.get(key, 0) + value

    async def initialize(self) -> None:
        if not self._cfg("stats_enable", True):
            logger.info("[doxxguard] 工作量统计未启用")
            return
        self._stats_task = asyncio.create_task(self._stats_loop())
        logger.info("[doxxguard] 工作量统计已启动（白天 30 分钟 / 夜间 2 小时）")

    async def terminate(self) -> None:
        task = getattr(self, "_stats_task", None)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._stats_task = None

    @staticmethod
    def _next_interval(hour: int) -> int:
        """按时段决定下次统计间隔（秒）。

        白天 08:00-24:00 半小时一次，夜间 00:00-08:00 两小时一次。
        夜里群里基本没人，打得勤只是刷日志。
        """
        return 1800 if 8 <= hour < 24 else 7200

    async def _stats_loop(self) -> None:
        # 启动后先等一个完整周期，避免刚重启就打一堆 0
        await asyncio.sleep(60)
        while True:
            try:
                hour = int(time.strftime("%H"))
                await asyncio.sleep(self._next_interval(hour))
                self._dump_stats()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[doxxguard] 统计循环异常")
                await asyncio.sleep(600)

    def _dump_stats(self) -> None:
        s = self._stats
        if not s:
            logger.info("[doxxguard] 本轮统计：无检查（群不活跃或全是重复图）")
            return
        text_n = int(s.get("text", 0))
        img_n = int(s.get("img", 0))
        ocr_ms = s.get("ocr_ms", 0.0)
        ocr_ok = int(s.get("ocr_ok", 0))
        avg = ocr_ms / ocr_ok if ocr_ok else 0
        fwd_t = int(s.get("fwd_text", 0))
        fwd_i = int(s.get("fwd_img", 0))
        # 「处置」提到最前面：这是唯一需要人一眼看到的数字，埋在行尾会被
        # 一长串括号淹掉。文本/图片两侧的「违规」也必须分开叫名字——原先
        # 两处都叫「违规」，看日志时极易把文本违规当成图片违规（2026-12-28
        # 实际看岔过一次）。
        logger.info(
            "[doxxguard] 本轮统计："
            f"处置 {int(s.get('acted', 0))} | "
            f"文本 {text_n} 条（文本违规 {int(s.get('text_hit', 0))}，"
            f"仅记录 {int(s.get('text_soft', 0))}） | "
            f"图片 {img_n} 张（OCR 成功 {ocr_ok}，"
            f"无文字 {int(s.get('ocr_empty', 0))}，"
            f"异常 {int(s.get('ocr_error', 0))}，"
            f"过小跳过 {int(s.get('ocr_tiny', 0))}，"
            f"低置信 {int(s.get('ocr_lowconf', 0))}，"
            f"图片违规 {int(s.get('img_hit', 0))}，"
            f"仅记录 {int(s.get('img_soft', 0))}，"
            f"已知违规 {int(s.get('img_known', 0))}）| "
            f"OCR 平均 {avg:.0f} ms 总计 {ocr_ms / 1000:.1f} s | "
            f"合并转发 {fwd_t} 条/{fwd_i} 图 | "
            f"重复跳过 {int(s.get('img_dup', 0))}"
        )
        self._stats = {}

    # ---------------------------------------------------------- 违规图库
    def _bad_path(self) -> Path:
        return _data_dir() / "bad_images.json"

    @staticmethod
    def _rules_sig() -> str:
        """text_rules.py 内容的指纹。

        黑名单里的每条记录都记下当时的指纹。规则一改指纹就变，旧记录随即
        失效、图片重新检测——这是「误判入库后修规则却仍然被处置」的解药。

        Returns:
            10 位十六进制串；读不到文件时返回空串（此时所有带 sig 的记录
            都会被当成失效，宁可多查一遍也不要错误处置）。
        """
        import hashlib

        try:
            return hashlib.md5(Path(text_rules.__file__).read_bytes()).hexdigest()[:10]
        except Exception:
            return ""

    def _load_bad(self) -> None:
        """懒加载违规图哈希库（只在第一次看图时读盘）。"""
        if self._bad_loaded:
            return
        self._bad_loaded = True
        data = _load_json(self._bad_path(), {})
        if not isinstance(data, dict):
            return
        for k, v in data.items():
            if isinstance(v, dict):
                rec = {
                    "ts": float(v.get("ts") or 0),
                    "kind": str(v.get("kind") or ""),
                    "sig": str(v.get("sig") or ""),
                }
            else:
                # 旧格式（纯时间戳）没有 sig，按失效处理
                try:
                    rec = {"ts": float(v), "kind": "", "sig": ""}
                except (TypeError, ValueError):
                    continue
            self._bad_images[str(k)] = rec
        if self._bad_images:
            cur = self._rules_sig()
            stale = sum(1 for r in self._bad_images.values() if r.get("sig") != cur)
            logger.info(
                f"[doxxguard] 已加载违规图哈希 {len(self._bad_images)} 条"
                + (f"（其中 {stale} 条因规则变更已失效，将重新检测）" if stale else "")
            )

    def _save_bad(self) -> None:
        """原子写违规图哈希库。命中很少，不必攒批。"""
        try:
            path = self._bad_path()
            tmp = path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self._bad_images, ensure_ascii=False, indent=0),
                encoding="utf-8",
            )
            tmp.replace(path)
        except Exception:
            logger.exception("[doxxguard] 写违规图哈希库失败")

    def _is_known_bad(self, digest: str) -> dict | None:
        """这张图是否在有效的违规图库里。

        Args:
            digest: 图片内容哈希。

        Returns:
            有效的记录字典；不在库中或记录已失效时返回 None。
        """
        if not bool(self._cfg("remember_bad_images", True)):
            return None
        rec = self._bad_images.get(digest)
        if not rec:
            return None
        # 规则改过就当没这条，重新检测一遍
        if rec.get("sig") != self._rules_sig():
            return None
        return rec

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
        creds = _as_dict(self._cfg("platform_credentials", {}))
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

    # -------------------------------------------------- 群能力（管理员/全量）
    #: 管理员探测结果的缓存时长（秒）。群主可能撤销管理员，所以要定期重查。
    _CAP_TTL = 600

    @staticmethod
    def _is_at_bot(event: AstrMessageEvent) -> bool:
        """这条群消息是不是 @ 了本机器人。

        **不能读 `raw.mentions`。** botpy 的 `GroupMessage._User` 只解出
        `member_openid` 一个字段，平台下发的 `is_you` / `id` / `username`
        全被丢掉，所以 `getattr(m, "is_you", False)` 永远是 False——
        之前按这个判，结果**任何群只要有一条消息就被认定「全量已开」**。

        改用消息链里的 `At` 组件：AstrBot 的适配器只有在
        `GROUP_AT_MESSAGE_CREATE`（`force_group_mention=True`）时才会补一个
        `At(qq=self_id)`；全量事件（`GROUP_MESSAGE_CREATE`）不补。
        这是当前唯一可靠的区分依据。

        Args:
            event: 群消息事件。

        Returns:
            是否 @ 了本机器人。拿不到判断依据时按 True 处理（保守：
            宁可当作「@ 消息」而不去认定全量已开）。
        """
        try:
            self_id = str(getattr(event.message_obj, "self_id", "") or "")
            for comp in event.get_messages():
                if isinstance(comp, At) and str(getattr(comp, "qq", "")) == self_id:
                    return True
        except Exception:
            return True
        return False

    async def _group_capability(
        self, event: AstrMessageEvent, pid: str, group_id: str
    ) -> tuple[bool | None, bool]:
        """判断这个群现在能不能用本插件。

        两个前提缺一不可：

        1. **bot 是群管理员**：撤回和禁言都要求管理员，不是管理员的话检测到
           也处置不了，告警只会让主人干着急。用 `restrict_chat_setting` 的
           GET 探测（非管理员返回 11310），结果按 `_CAP_TTL` 缓存。
        2. **群已开启「接收所有消息」**：没开的话 bot 只能收到 @ 它的消息，
           等于看不到群聊。判断方式是**收到一条不带 @bot 的群消息**——
           这只有全量模式下才可能发生，属于可靠的单向推断。

        Args:
            event: 群消息事件。
            pid: 平台实例 ID。
            group_id: 群 openid。

        Returns:
            (is_admin, full_message)。is_admin 为 None 表示无法确认。
        """
        key = (pid, group_id)
        cap = self._caps.get(key)
        if cap is None:
            cap = {"admin": None, "full": False, "ts": 0.0}
            self._caps[key] = cap

        if not cap["full"] and not self._is_at_bot(event):
            cap["full"] = True
            logger.info(
                f"[doxxguard] 群 {group_id[:8]}… 已开启全量消息（收到非 @ 消息）"
            )

        now = time.time()
        if cap["admin"] is None or now - cap["ts"] > self._CAP_TTL:
            api = self._action_api(event)
            admin = await api.is_bot_admin(group_id)
            if admin is not None:
                if admin != cap["admin"]:
                    logger.info(
                        f"[doxxguard] 群 {group_id[:8]}… 机器人管理员身份 = {admin}"
                    )
                cap["admin"] = admin
            cap["ts"] = now

        return cap["admin"], cap["full"]

    # ------------------------------------------------------------ 主流程
    # priority 必须**高于** platform_guard(100)：后者在 allow 模式下会把
    # 非白名单消息直接 stop_event()，普通群聊也在其中。doxxguard 要是排在
    # 它后面，在配了路由的实例上就一条消息都收不到（实际只在 066 上工作过）。
    # 提到 110 后先检测；没命中就正常放行，让守卫继续做它的路由判断。
    @filter.event_message_type(filter.EventMessageType.ALL, priority=110)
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

        # --- 前置能力校验 ---
        # bot 不是管理员 / 群没开「接收所有消息」，就不做任何事。
        # 这两种情况下检测出来也处置不了，告警只会变成噪音；干脆连检测都省了。
        need_admin = bool(self._cfg("require_bot_admin", True))
        need_full = bool(self._cfg("require_full_message", True))
        if need_admin or need_full:
            try:
                is_admin, full_msg = await self._group_capability(
                    event, pid, group_id
                )
            except Exception:
                logger.exception("[doxxguard] 群能力探测异常")
                return
            if need_admin and is_admin is not True:
                self._bump("skip_not_admin")
                logger.debug(
                    f"[doxxguard] 跳过 {group_id[:8]}…："
                    f"机器人不是管理员（{is_admin}）"
                )
                return
            if need_full and not full_msg:
                self._bump("skip_no_full")
                logger.debug(
                    f"[doxxguard] 跳过 {group_id[:8]}…：尚未确认全量消息"
                )
                return

        if not sender:
            return
        owners = self._owner_ids()
        if owners and sender in owners:
            logger.debug(f"[doxxguard] 跳过：发送者豁免 {sender[:12]}…")
            return

        # 冷却已取消。图片改由「文件内容哈希」去重（见 _analyze_image 第 0 步），
        # 文本规则是纯正则、每条毫秒级，没有节流必要。
        # 原来按用户 60 秒冷却，实测导致**连发两张图只查第一张**——两条消息
        # 间隔 2ms，第二张直接进不了检测，纯图消息连一行日志都不留。

        hits = []
        opts = self._cfg("text_rules", {}) or {}

        # --- 合并转发 / 并行消息展开 ---
        # AstrBot 的 qq_official 适配器只展开 103（引用），
        # 101/102 的正文和图片全在 msg_elements 嵌套里，不自己挖就漏检。
        fwd_text, fwd_images = ("", [])
        if self._cfg("forward_expand", True):
            try:
                fwd_text, fwd_images = self._extract_nested(event)
            except Exception:
                logger.exception("[doxxguard] 合并转发展开异常")
                fwd_text, fwd_images = "", []
            if fwd_text:
                self._bump("fwd_text")
                text = f"{text}\n{fwd_text}" if text else fwd_text
            if fwd_images:
                self._bump("fwd_img", len(fwd_images))

        # --- 文本 ---
        self._bump("text")
        try:
            text_hits = text_rules.check_text(
                text,
                id_card=opts.get("id_card", True),
                phone=opts.get("phone", True),
                bank_card=opts.get("bank_card", False),
                express=opts.get("express", False),
            )
            hits.extend(text_hits)
            if text_hits:
                # 「规则有反应」和「真的违规」是两回事：medium 只是记录，不处置。
                # 之前一律记成 text_hit，日志里看着像抓到了开盒，实际啥也没做。
                if any(h.severity == "high" for h in text_hits):
                    self._bump("text_hit")
                else:
                    self._bump("text_soft")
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

            # 转发/合并转发里的图**单独限额**，不占普通图片的额度。
            # 之前写的是「用掉普通图额度后剩下的给转发图」，等于默认配置下
            # 只查 2 张——日志里出现「合并转发 1 条/10 图」，实际 OCR 只跑了 2 张，
            # 另外 8 张全漏了。
            qlimit = int(self._cfg("max_images_in_quote", 3) or 3)
            for url in fwd_images[:qlimit]:
                try:
                    verdict = await self._check_image_url(url, opts)
                except Exception:
                    logger.exception("[doxxguard] 转发图片检查异常")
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
            self._bump("acted")
        except Exception:
            logger.exception("[doxxguard] 处置流程异常")

    # ------------------------------------------------ 合并转发 / 引用展开
    # QQ 官方协议里 message_type 有这几种：
    #   0 普通文本 / 3 结构化卡片 / 101 并行消息 / 102 聊天记录 / 103 引用消息
    # AstrBot 的 qq_official 适配器**只处理 103**，而且只读 msg_elements[0]。
    # 合并转发（102）的正文和图片全在 msg_elements 的嵌套结构里，
    # 不自己展开的话，插件收到的只是一条空消息或占位文本 → 完全漏检。

    #: 需要递归展开的消息类型
    _NESTED_MESSAGE_TYPES = (101, 102)
    #: 递归深度上限，防止畸形数据打爆栈
    _MAX_FORWARD_DEPTH = 6
    #: 图片后缀。attachments 里的元素可能既没有 content_type 也没有
    #: filename（实测平台只给 url），这时只能靠 URL 后缀判断。
    _IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")

    @staticmethod
    def _field(obj, name, default=None):
        """msg_elements 里的元素可能是 dict，也可能是 botpy 的对象。"""
        if isinstance(obj, dict):
            return obj.get(name, default)
        return getattr(obj, name, default)

    def _walk_elements(self, elements, depth=0):
        """递归提取 msg_elements 里的文本与图片 URL。

        Returns:
            (texts, image_urls) —— texts 是各段文本，images 是附件 URL。
        """
        texts: list[str] = []
        images: list[str] = []
        if depth > self._MAX_FORWARD_DEPTH or not elements:
            return texts, images

        for el in elements:
            content = self._field(el, "content")
            if content:
                s = str(content).strip()
                if s:
                    texts.append(s)

            atts = self._field(el, "attachments")
            if isinstance(atts, list):
                for att in atts:
                    url = self._field(att, "url")
                    if not url:
                        continue
                    ctype = str(self._field(att, "content_type") or "").lower()
                    fname = str(self._field(att, "filename") or "").lower()
                    # 平台常常只给 url，content_type / filename 都没有，
                    # 这时只能看 URL 后缀（去掉 query，别被 ?rkey= 干扰）。
                    bare = str(url).lower().split("?")[0]
                    if (
                        ctype.startswith("image")
                        or fname.endswith(self._IMAGE_EXTS)
                        or bare.endswith(self._IMAGE_EXTS)
                    ):
                        images.append(str(url))

            # 嵌套：101 并行消息 / 102 聊天记录可能再套下一层
            nested = self._field(el, "msg_elements")
            if isinstance(nested, list) and nested:
                sub_texts, sub_images = self._walk_elements(nested, depth + 1)
                texts.extend(sub_texts)
                images.extend(sub_images)

        return texts, images

    def _extract_nested(self, event):
        """从原始事件里取出合并转发的文本与图片。

        只处理 AstrBot 自己没展开的类型（101/102）。两条路都走：

        1. `msg_elements` 有值 → 递归展开（部分场景平台确实会下发）。
        2. `msg_elements` 为空 → 从 `content` 文本里解析。**这是实测的主路径**：
           平台把正文写成 `[消息内容] xxx`、附件写成 `[附件N] … URL:…`，
           全塞在一段纯文本里，数组字段是空的。

        Returns:
            (text, image_urls) —— 没有嵌套内容时返回 ("", [])。
        """
        try:
            raw = getattr(event.message_obj, "raw_message", None)
        except Exception:
            return "", []
        if raw is None:
            return "", []

        try:
            mtype = int(getattr(raw, "message_type", 0) or 0)
        except (TypeError, ValueError):
            mtype = 0

        if mtype not in self._NESTED_MESSAGE_TYPES:
            return "", []

        elements = getattr(raw, "msg_elements", None)
        texts: list[str] = []
        images: list[str] = []
        if elements:
            texts, images = self._walk_elements(elements)

        content = getattr(raw, "content", "") or ""
        if content:
            body = self._content_body(content)
            if body:
                texts.append(body)
            for url in image_check.extract_embedded_image_urls(content):
                if url not in images:
                    images.append(url)

        return "\n".join(texts), images

    #: 骨架文本里真正的消息内容行，例如 `[消息内容] 谁要迫害他？`
    _CONTENT_LINE_RE = re.compile(r"^\[消息内容\]\s*(.+)$", re.M)

    @classmethod
    def _content_body(cls, text: str) -> str:
        """从合并转发的骨架文本里挑出真正的消息内容。

        平台给的 content 长这样：

            [群聊的聊天记录]
            === 消息 5 ===
            [消息内容] 谁要迫害他？
            [发送者] QQ用户
            [附件1] 类型:图片 文件名:x.jpg 尺寸:864x1920 大小:118.5KB URL:https://…

        `=== 消息 N ===`、`[发送者]`、`[附件N]` 都是结构标记，没有检测价值；
        原样丢给正则还会被 URL 里的字母数字干扰（比如凑出 11 位数字）。
        所以只取 `[消息内容]` 后面的部分。

        Args:
            text: 原始 content。

        Returns:
            拼接后的正文；没有 `[消息内容]` 标记时退回原文。
        """
        parts = [m.group(1).strip() for m in cls._CONTENT_LINE_RE.finditer(text or "")]
        body = "\n".join(p for p in parts if p)
        return body or (text or "")

    async def _check_one_image(self, comp, event, text_opts) -> dict | None:
        """检查一张图片：先本地 OCR，再按需叠加视觉模型。

        返回带 `_hits` 的字典；无有效结果时返回 None。
        """
        # 先取 URL 再转换：`Image.fromURL()` 把地址存在 `file` 里、`url` 是空的，
        # 而 `convert_to_file_path()` 之后 `url` 会被改成本地路径。留证要留原始地址。
        raw_url = getattr(comp, "url", "") or getattr(comp, "file", "") or ""
        try:
            path = await comp.convert_to_file_path()
        except Exception as e:
            logger.debug(f"[doxxguard] 图片取本地路径失败：{e}")
            return None
        return await self._analyze_image(path, raw_url, text_opts)

    async def _check_image_url(self, url: str, text_opts) -> dict | None:
        """按 URL 检查图片（用于合并转发里的附件）。

        合并转发（message_type=102）的图片只以 URL 形式下发给 bot，
        没有现成的 Image 组件，得自己下载成临时文件再 OCR。
        """
        if not url:
            return None
        try:
            comp = Image.fromURL(url)
            path = await comp.convert_to_file_path()
        except Exception as e:
            logger.debug(f"[doxxguard] 转发图片下载失败：{type(e).__name__}: {e}")
            return None
        return await self._analyze_image(path, url, text_opts)

    async def _analyze_image(
        self, path: str, url: str, text_opts
    ) -> dict | None:
        """对一张已经落盘的图片跑 OCR / 视觉模型。"""

        verdict: dict = {
            "source": [],
            "category": "none",
            "detail": "",
            "text": "",
            "url": url,
            "_hits": [],
        }

        # 0) 去重：同一张图重复出现（连发、转发回环、多群刷屏）不必重复 OCR。
        #    用**文件内容哈希**而不是 URL —— QQ 的图片 URL 里 rkey 每次都变，
        #    fileid 也不保证下发，URL 靠不住；内容相同才是真的相同。
        digest = image_check.file_digest(path)
        if digest:
            now = time.time()

            # 必须在**读**之前加载。之前只在「命中入库」时懒加载，导致重启后
            # 黑名单是空的，同一张图还会照常跑一遍 OCR——「换号再发」绕不过去
            # 是小事，重复告警和重复算力才是真问题。
            self._load_bad()

            # 已知违规图：直接按违规处理，**不再检测**。
            # 否则「发一次被撤回+禁言，换个号再发同一张图」就绕过去了。
            # _is_known_bad 会核对规则指纹，规则改动后自动失效重检。
            rec = self._is_known_bad(digest)
            if rec is not None:
                self._bump("img_known")
                return {
                    "source": ["known"],
                    "category": "known_bad",
                    "detail": (
                        "已知违规图片（内容哈希命中，跳过检测）"
                        + (f"，原命中 {rec['kind']}" if rec.get("kind") else "")
                    ),
                    "text": "",
                    "url": url,
                    "digest": digest,
                    "_hits": [
                        text_rules.Hit(
                            "img:known_bad", "已知违规图片，直接处置", "high"
                        )
                    ],
                }

            ttl = int(self._cfg("image_dedup_seconds", 1800) or 0)
            cur_sig = self._rules_sig()
            prev = self._seen_images.get(digest)
            # 只有「同一条规则下检查过」才算数：规则改了就当没检查过。
            # 否则漏判被放行的图，修完规则还是会被白名单跳过。
            if (
                ttl > 0
                and prev
                and prev.get("sig") == cur_sig
                and now - prev.get("ts", 0) < ttl
            ):
                self._bump("img_dup")
                return None
            self._seen_images[digest] = {"ts": now, "sig": cur_sig}
            if len(self._seen_images) > 2000:
                cutoff = now - max(ttl, 600)
                for k in [
                    k
                    for k, v in self._seen_images.items()
                    if v.get("ts", 0) < cutoff or v.get("sig") != cur_sig
                ]:
                    self._seen_images.pop(k, None)

        # 1) 尺寸过滤：太小的图直接跳过 OCR。
        #    抽样 40 张的结果：空识别的 12 张全部 <200k px（表情包缩略图、
        #    图标），每张白花 141~660 ms；能出字的 28 张尺寸中位 1098k px。
        #    所以小图跑 OCR 是纯亏，跳过并单独计数，别混进「OCR 失败」。
        if self._cfg("ocr_enable", True):
            min_px = int(self._cfg("ocr_min_pixels", 40000) or 0)
            if min_px > 0:
                px = image_check.image_pixels(path)
                if 0 < px < min_px:
                    self._bump("ocr_tiny")
                    return None

        # 2) 本地 OCR：把图里的字抠出来，走文本规则
        if self._cfg("ocr_enable", True):
            self._bump("img")
            t0 = time.perf_counter()
            try:
                ocr_text, conf = await image_check.ocr_image(path)
                self._bump("ocr_ms", (time.perf_counter() - t0) * 1000)
                if ocr_text:
                    self._bump("ocr_ok")
                else:
                    # 空文本 = 图里没有可识别文字（照片/表情包/纯图），不是引擎故障
                    self._bump("ocr_empty")
            except Exception as e:
                ocr_text, conf = "", 0.0
                self._bump("ocr_error")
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
                        if any(h.severity == "high" for h in ocr_hits):
                            self._bump("img_hit")
                        else:
                            self._bump("img_soft")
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
                else:
                    # 识别出字但置信度太低，跳过了判断——统计里要看出来
                    self._bump("ocr_lowconf")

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

        # 命中就记进违规图库：这张图以后再出现直接处置，不必重跑 OCR。
        # 存的是内容哈希 + 规则指纹，不含图片本身，不涉及隐私。
        if verdict["_hits"] and digest and bool(
            self._cfg("remember_bad_images", True)
        ):
            self._load_bad()
            sig = self._rules_sig()
            rec = self._bad_images.get(digest)
            # 新图、或旧记录已因规则变更失效 —— 都按当前规则重记一条
            if rec is None or rec.get("sig") != sig:
                self._bad_images[digest] = {
                    "ts": time.time(),
                    "kind": verdict["_hits"][0].kind,
                    "sig": sig,
                }
                self._save_bad()
                logger.info(
                    f"[doxxguard] 违规图入库，当前 {len(self._bad_images)} 张"
                    f"（规则指纹 {sig}）"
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
            # 正文与 OCR 原文里的号码一律打码：告警要过 QQ 私聊，
            # 留证也可能被复制出去做反馈。命中项的 detail 早就打过码了。
            "text": text_rules.redact((event.get_message_str() or "")[:500]),
            "hits": [h.as_dict() for h in hits],
            # 图片判定里带着 Hit 对象，必须剔除才能 JSON 序列化
            "images": [self._redact_verdict(im) for im in image_verdicts],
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

    @staticmethod
    def _redact_verdict(im: dict) -> dict:
        """留证/告警前把 OCR 文本里的号码打码，并剔除不可序列化的 Hit 对象。

        Args:
            im: 图片判定字典。

        Returns:
            可以直接写 JSON 的副本。
        """
        out = {k: v for k, v in im.items() if k != "_hits"}
        if isinstance(out.get("text"), str):
            out["text"] = text_rules.redact(out["text"])
        return out

    async def _alert(self, record: dict):
        umo = str(self._cfg("alert_umo", "") or "").strip()
        if not umo:
            # alert_openids 是 {平台实例ID: openid}，必须拼成
            # <实例ID>:FriendMessage:<openid> 才是合法 umo。
            # 直接把 openid 当 umo 会抛 ValueError，被吞成「推送失败」。
            raw = _as_dict(self._cfg("alert_openids", {}))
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
                # **不输出 OCR 原文**：图里的姓名、住址、QQ 号没法用规则可靠
                # 打码，而告警要走 QQ 私聊。原文只留在本地 events.jsonl。
                conf = im.get("ocr_conf")
                conf_str = f"，OCR {conf}" if isinstance(conf, (int, float)) else ""
                lines.append(
                    f"  [{src}] {im.get('category')}：{im.get('detail')}{conf_str}"
                )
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

    @filter.command("doxxbad")
    async def cmd_bad(self, event: AstrMessageEvent):
        """/doxxbad [del <哈希前缀> | clear] —— 管理违规图库（仅主人、仅私聊）。

        黑名单命中的图片会被直接处置、不再检测，所以误判入库后必须能清。
        规则改动后旧记录会自动失效（见 `_rules_sig`），但规则没变却判错的
        情况只能手动删，这就是这个指令存在的理由。
        """
        if event.get_message_type() != MessageType.FRIEND_MESSAGE:
            return
        if str(event.get_sender_id() or "") not in self._owner_ids():
            return

        self._load_bad()
        cur = self._rules_sig()
        args = (event.get_message_str() or "").split()[1:]
        sub = args[0].lower() if args else ""

        if sub == "clear":
            n = len(self._bad_images)
            self._bad_images.clear()
            self._save_bad()
            yield event.plain_result(f"已清空违规图库（{n} 条），这些图会重新检测。")
            return

        if sub == "del" and len(args) >= 2:
            prefix = args[1].strip().lower()
            hit = [k for k in self._bad_images if k.startswith(prefix)]
            if not hit:
                yield event.plain_result(f"没有哈希以 {prefix} 开头的记录。")
                return
            for k in hit:
                self._bad_images.pop(k, None)
            self._save_bad()
            yield event.plain_result(
                f"已删除 {len(hit)} 条，剩余 {len(self._bad_images)} 条。"
            )
            return

        if sub == "prune":
            stale = [k for k, r in self._bad_images.items() if r.get("sig") != cur]
            for k in stale:
                self._bad_images.pop(k, None)
            self._save_bad()
            yield event.plain_result(
                f"已清理 {len(stale)} 条因规则变更失效的记录，"
                f"剩余 {len(self._bad_images)} 条。"
            )
            return

        # 默认：列出
        if not self._bad_images:
            yield event.plain_result("违规图库为空。")
            return

        lines = [f"违规图库 {len(self._bad_images)} 条（当前规则指纹 {cur}）"]
        stale = 0
        for k, r in sorted(
            self._bad_images.items(), key=lambda kv: -kv[1].get("ts", 0)
        )[:20]:
            ok = r.get("sig") == cur
            if not ok:
                stale += 1
            ts = time.strftime("%m-%d %H:%M", time.localtime(r.get("ts", 0)))
            lines.append(
                f"{k[:12]}…  {ts}  {r.get('kind') or '?'}"
                + ("" if ok else "  [已失效]")
            )
        if len(self._bad_images) > 20:
            lines.append(f"…另有 {len(self._bad_images) - 20} 条")
        if stale:
            lines.append(f"其中 {stale} 条因规则变更失效，发 /doxxbad prune 清理")
        lines.append("删除单条：/doxxbad del <哈希前缀>")
        yield event.plain_result("\n".join(lines))
