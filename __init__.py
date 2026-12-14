# -*- coding: utf-8 -*-
"""astrbot_plugin_context_usage

实时观测各会话上下文长度、全局与每轮缓存命中率。

模块划分：
- ``monitor``：纯标准库的统计核心（可离线单测）
- ``api``    ：WebUI 面板后端接口
- ``main``   ：Star 插件本体与 ``/ctx`` 指令
"""

from .main import ContextUsagePlugin

__all__ = ["ContextUsagePlugin"]
