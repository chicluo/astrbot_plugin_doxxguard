# -*- coding: utf-8 -*-
"""测试环境 shim：在没有 AstrBot 的环境里伪造 `astrbot.api.logger`。

**这不是插件代码，只在测试时 import。** 插件本身严格要求从 `astrbot.api`
导入 logger（AstrBot 插件市场的规定），因此不能为了测试方便改插件。

CI 里没有装 AstrBot，但我们要能跑 `image_check` / `qq_action` 的纯逻辑测试，
所以在这个模块里临时注册一个假的 `astrbot` 包到 `sys.modules`。
"""

from __future__ import annotations

import sys
import types


def install() -> None:
    """注册假的 astrbot.api.logger，已安装则跳过。"""
    if "astrbot.api" in sys.modules:
        return

    try:
        import astrbot.api  # noqa: F401  真的有 AstrBot 就用真的

        return
    except ModuleNotFoundError:
        pass

    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")

    class _NullLogger:
        def _noop(self, *a, **k):
            return None

        debug = info = warning = error = critical = _noop

        def exception(self, *a, **k):
            return None

        def log(self, *a, **k):
            return None

    api.logger = _NullLogger()
    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api
