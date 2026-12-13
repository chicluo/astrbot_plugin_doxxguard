# -*- coding: utf-8 -*-
"""qq_official（QQ 官方机器人）群的处置动作：撤回消息、禁言、踢人。

为什么要自己写
--------------
botpy 只有频道撤回 `recall_message`（`/channels/...`），**没有群消息撤回**，
AstrBot 的 qq_official 适配器也没有封装。所以这里直接打 v2 群接口。

实现策略：优先复用适配器里**已经认证好的** HTTP 客户端
（`adapter.client.api._http`），这样不用自己管 access_token；
拿不到时退回到「自己取 token + urllib」。

接口（均要求机器人是群管理员）
------------------------------
- 撤回：DELETE /v2/groups/{group_openid}/messages/{message_id}
- 禁言：POST   /v2/groups/{group_openid}/restrict_chat_setting
- 踢人：POST   /v2/groups/{group_openid}/batch_remove_members
"""

from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.request

try:  # AstrBot 运行环境一定有 aiohttp；纯测试环境可能没有
    import aiohttp
except ModuleNotFoundError:  # pragma: no cover - 只在无依赖环境走到
    aiohttp = None

from astrbot.api import logger

TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
API_BASE = "https://api.sgroup.qq.com"

# 连接层异常才值得重发。aiohttp 缺席时只剩标准库的那几种。
_CONN_ERRORS: tuple = (asyncio.TimeoutError, OSError)
if aiohttp is not None:
    _CONN_ERRORS = _CONN_ERRORS + (aiohttp.ClientError,)

# 各接口的错误码含义（用于把失败原因说人话）
ERROR_HINTS = {
    "11253": "应用无接口访问权限（仅白名单机器人可用）",
    "11293": "鉴权失败，机器人非群成员",
    "11255": "请求的资源不存在",
    "40061001": "请求参数无效（message_id 可能已过期或格式不对）",
    "40103011": "开发者后台未开启「移除群成员」权限",
    "40103012": "群主未授予机器人「移除群成员」权限",
    "11310": "机器人无群管理权限",
}


class QQGroupActionError(Exception):
    """处置动作失败。"""

    def __init__(self, action: str, code, message: str):
        self.action = action
        self.code = code
        self.message = message
        super().__init__(f"{action} failed: code={code} {message}")


class QQGroupActions:
    """一个平台实例上的群处置动作集合。"""

    def __init__(self, adapter=None, appid: str = "", secret: str = ""):
        self._adapter = adapter
        self._appid = appid
        self._secret = secret
        self._token = ""
        self._token_exp = 0.0

    # ------------------------------------------------------------ token
    def _get_token(self) -> str:
        if self._token and time.time() < self._token_exp - 60:
            return self._token
        body = json.dumps(
            {"appId": self._appid, "clientSecret": self._secret}
        ).encode()
        req = urllib.request.Request(
            TOKEN_URL, data=body, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode())
        self._token = data.get("access_token") or ""
        try:
            self._token_exp = time.time() + int(data.get("expires_in") or 7200)
        except (TypeError, ValueError):
            self._token_exp = time.time() + 3600
        return self._token

    # ------------------------------------------------------------ 请求
    async def _request(self, method: str, path: str, payload: dict | None = None):
        """发一个 v2 请求，返回 (http_status, body_dict_or_text)。

        优先走适配器已认证的客户端（免 token 管理）。
        只有**连接层**异常才退到 urllib 重发；业务错误直接上抛，
        避免同一个动作被执行两次（第二次可能因幂等/msg_seq 报错或重复处置）。
        """
        adapter = self._adapter
        last_err: Exception | None = None

        if adapter is not None:
            try:
                from botpy.http import Route

                api = adapter.client.api
                route = Route(method, path)
                # 关键：不能传 json=None。botpy 的 request() 里写了
                # `if "json" in kwargs: json_.get("file_image")`，
                # 传 None 会抛 AttributeError，请求根本没发出去。
                if payload is None:
                    result = await api._http.request(route)
                else:
                    result = await api._http.request(route, json=payload)

                # botpy 在重试耗尽/超时时 return None（见 http.py
                # `if retry_time > 2: return`）。把它当错误，不能当成功。
                if result is None:
                    raise QQGroupActionError(
                        "request",
                        "empty_response",
                        "适配器返回 None（请求可能已超时或重试耗尽）",
                    )
                return 200, result
            except QQGroupActionError:
                raise
            except _CONN_ERRORS as e:
                # 连接层问题才值得重发
                last_err = e
                logger.warning(
                    f"[doxxguard] 适配器连接异常，尝试 fallback："
                    f"{type(e).__name__}: {e}"
                )
            except Exception as e:
                # 其他异常（含 HTTP 业务错误）直接上抛，不重发
                raise

        # fallback 需要 AppID/Secret；没配就不要发一个空 token 的请求，
        # 那样只会得到 11241 请求头格式错误，掩盖真正的原因。
        if not (self._appid and self._secret):
            raise QQGroupActionError(
                "request",
                "no_credentials",
                f"适配器请求失败且未配置 platform_credentials：{last_err}",
            )

        # fallback：自己发（阻塞调用放线程池，别卡住事件循环）
        token = await asyncio.to_thread(self._get_token)
        return await asyncio.to_thread(
            self._blocking_request, method, path, payload, token
        )

    def _blocking_request(self, method: str, path: str, payload, token: str):
        """同步发请求，由 `_request` 放进线程池调用。"""
        url = API_BASE + path
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": f"QQBot {token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                body = r.read().decode()
                try:
                    return r.status, json.loads(body)
                except ValueError:
                    return r.status, body
        except urllib.error.HTTPError as e:
            body = e.read().decode()
            try:
                return e.code, json.loads(body)
            except ValueError:
                return e.code, body

    @staticmethod
    def _raise_if_bad(action: str, status, body):
        if isinstance(body, dict):
            code = body.get("code")
            if code not in (None, 0):
                hint = ERROR_HINTS.get(str(code), "")
                msg = body.get("message") or ""
                raise QQGroupActionError(
                    action, code, f"{msg} {hint}".strip()
                )
        if isinstance(status, int) and status >= 400:
            raise QQGroupActionError(action, status, str(body)[:200])

    # ------------------------------------------------------------ 探测
    async def is_bot_admin(self, group_openid: str) -> bool | None:
        """探测机器人是不是这个群的管理员。

        QQ 没有「查机器人身份」的接口，但 `restrict_chat_setting` 的 GET
        只有管理员能调：非管理员返回 `11310 机器人无群管理权限`。
        （禁言/撤回同样要求管理员，所以这个探测和实际处置的前提是一致的。）

        Args:
            group_openid: 群 openid。

        Returns:
            True=管理员，False=确认不是，None=无法判断（接口不通/无权限/异常）。
            调用方应当把 None 当作「不能用」，宁可不动手。
        """
        path = f"/v2/groups/{group_openid}/restrict_chat_setting"
        try:
            status, body = await self._request("GET", path)
        except Exception as e:
            logger.debug(f"[doxxguard] 管理员探测异常：{type(e).__name__}: {e}")
            return None

        if isinstance(body, dict):
            code = body.get("code")
            if str(code) == "11310":
                return False
            if code in (None, 0):
                return True
            # 11253（白名单）/ 11293 之类，判断不了
            logger.debug(f"[doxxguard] 管理员探测返回 code={code} {body.get('message')}")
            return None
        if isinstance(status, int) and 200 <= status < 300:
            return True
        return None

    # ------------------------------------------------------------ 动作
    async def recall(self, group_openid: str, message_id: str) -> bool:
        """撤回一条群消息。"""
        path = f"/v2/groups/{group_openid}/messages/{message_id}"
        status, body = await self._request("DELETE", path)
        self._raise_if_bad("recall", status, body)
        return True

    async def mute(
        self, group_openid: str, member_openid: str, seconds: int
    ) -> bool:
        """禁言一个成员（最长 30 天）。

        请求体格式经实测确认（2026-12-09）：
        - ``op`` 必须在 **members 数组元素内部**，放顶层会报
          ``40103009 请求参数op无效``
        - ``mute_expire_at`` 必须是 ISO8601 字符串；传秒/毫秒时间戳会报
          ``40103009 请求参数mute_expire_at无效``
        """
        path = f"/v2/groups/{group_openid}/restrict_chat_setting"
        # 必须用带真实时区的 datetime：之前用 time.localtime() 拼死 "+08:00"，
        # 在 UTC 环境下（容器/服务器）会把本地时间当成本地时区，实际提前 8 小时到期。
        from datetime import datetime, timedelta, timezone

        expire_dt = datetime.now(timezone.utc) + timedelta(
            seconds=max(1, min(seconds, 30 * 86400))
        )
        # RFC 3339，带真实 UTC 偏移（Z 也可以，这里用 +00:00 更明确）
        expire = expire_dt.isoformat(timespec="seconds")
        payload = {
            "members": [
                {
                    "op": "add",
                    "member_openid": member_openid,
                    "mute_expire_at": expire,
                }
            ]
        }
        status, body = await self._request("POST", path, payload)
        self._raise_if_bad("mute", status, body)
        return True

    async def remove_members(
        self, group_openid: str, member_openids: list[str], *, reject: bool = False
    ) -> bool:
        """批量移除成员。

        **注意：这是内邀能力**。2026-12-09 实测普通开发者调用返回
        ``500 50105002 处理失败，请稍后重试``，不可用。保留此方法仅供
        将来开通权限后使用；插件主流程已不再调用它，改用禁言。
        """
        path = f"/v2/groups/{group_openid}/batch_remove_members"
        payload = {
            "members": [
                {"member_openid": o, "reject_add_request": reject}
                for o in member_openids[:20]
            ]
        }
        status, body = await self._request("POST", path, payload)
        self._raise_if_bad("remove_members", status, body)
        return True
