# -*- coding: utf-8 -*-
"""测试环境 shim：在没有 AstrBot 的环境里伪造 `astrbot` 包。

**这不是插件代码，只在测试时 import。** 插件本身严格要求从 `astrbot.api`
导入 logger 等（AstrBot 插件市场的规定），不能为了测试方便改插件。

CI 里没有装 AstrBot，但我们要能在纯 Python 环境跑规则、图片、统计的测试，
所以在这个模块里临时注册一个假的 `astrbot` 包到 `sys.modules`。

假的实现只做「导入能过」：装饰器原样返回函数，`Star` 不做事，
`AstrBotConfig` 是 dict 子类。测试不会真的走 AstrBot 的事件分发。
"""

from __future__ import annotations

import sys
import types


class _NullLogger:
    def _noop(self, *a, **k):
        return None

    debug = info = warning = error = critical = _noop

    def exception(self, *a, **k):
        return None

    def log(self, *a, **k):
        return None


def _make_config_class():
    class AstrBotConfig(dict):
        """最小可用的配置容器（真实实现还带 schema，这里不需要）。"""

    return AstrBotConfig


def install() -> None:
    """注册假的 astrbot 包，已安装则跳过。"""
    if "astrbot.api" in sys.modules:
        return

    try:
        import astrbot.api  # noqa: F401  真的有 AstrBot 就用真的

        return
    except ModuleNotFoundError:
        pass

    AstrBotConfig = _make_config_class()

    # ---- astrbot.api ----
    astrbot = types.ModuleType("astrbot")
    astrbot.__path__ = []
    api = types.ModuleType("astrbot.api")
    api.__path__ = []
    api.logger = _NullLogger()
    api.AstrBotConfig = AstrBotConfig

    # ---- astrbot.api.star ----
    star_mod = types.ModuleType("astrbot.api.star")

    class Star:
        def __init__(self, context=None, config=None):
            self.context = context
            self.config = config if config is not None else AstrBotConfig()

    star_mod.Star = Star
    star_mod.Context = object
    star_mod.AstrBotConfig = AstrBotConfig
    api.star = star_mod

    # ---- astrbot.api.event.filter ----
    class EventMessageType:
        ALL = "ALL"
        GROUP_MESSAGE = "GROUP_MESSAGE"
        FRIEND_MESSAGE = "FRIEND_MESSAGE"

    def _passthrough(*args, **kwargs):
        def wrap(fn):
            return fn

        return wrap

    filter_mod = types.ModuleType("astrbot.api.event.filter")
    filter_mod.EventMessageType = EventMessageType
    filter_mod.event_message_type = _passthrough
    filter_mod.command = _passthrough

    # ---- astrbot.api.event ----
    event_mod = types.ModuleType("astrbot.api.event")
    event_mod.AstrMessageEvent = object
    event_mod.MessageChain = lambda chain=None: chain
    event_mod.filter = filter_mod
    api.event = event_mod

    # ---- astrbot.api.message_components ----
    comps = types.ModuleType("astrbot.api.message_components")

    class Image:
        def __init__(self, url: str = "", **kwargs):
            self.url = url

        @classmethod
        def fromURL(cls, url: str):
            return cls(url=url)

    class Plain:
        def __init__(self, text: str = "", **kwargs):
            self.text = text

    class At:
        def __init__(self, qq: str = "", name: str = "", **kwargs):
            self.qq = qq
            self.name = name

    comps.Image = Image
    comps.Plain = Plain
    comps.At = At
    api.message_components = comps

    # ---- astrbot.core.* ----
    core = types.ModuleType("astrbot.core")
    core.__path__ = []

    platform = types.ModuleType("astrbot.core.platform")
    platform.__path__ = []

    message_type = types.ModuleType("astrbot.core.platform.message_type")

    class MessageType:
        GROUP_MESSAGE = "GroupMessage"
        FRIEND_MESSAGE = "FriendMessage"

    message_type.MessageType = MessageType
    platform.message_type = message_type

    utils = types.ModuleType("astrbot.core.utils")
    utils.__path__ = []
    astrbot_path = types.ModuleType("astrbot.core.utils.astrbot_path")
    astrbot_path.get_astrbot_plugin_data_path = lambda: "."
    # 插件主实现已改用 4.10 就有的公开函数（get_astrbot_plugin_data_path
    # 是 4.30 才加的，市场审核环境跑 4.10 会 import 失败）。
    astrbot_path.get_astrbot_data_path = lambda: "."
    utils.astrbot_path = astrbot_path

    astrbot.api = api
    astrbot.core = core

    for name, mod in {
        "astrbot": astrbot,
        "astrbot.api": api,
        "astrbot.api.star": star_mod,
        "astrbot.api.event": event_mod,
        "astrbot.api.event.filter": filter_mod,
        "astrbot.api.message_components": comps,
        "astrbot.core": core,
        "astrbot.core.platform": platform,
        "astrbot.core.platform.message_type": message_type,
        "astrbot.core.utils": utils,
        "astrbot.core.utils.astrbot_path": astrbot_path,
    }.items():
        sys.modules[name] = mod
