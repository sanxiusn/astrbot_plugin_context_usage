# -*- coding: utf-8 -*-
"""面板接口的响应构造。

把「从 monitor 取数 → 组装成前端契约里的 JSON」这一步单独抽出来，好处是：

- ``api.py`` 只负责 HTTP 层（读参数、判断错误、返回响应）
- ``dev/mock_server.py`` 可以复用**同一份**构造逻辑造假数据，
  这样本地联调看到的字段和真机一模一样，不会出现「mock 有、真机没有」

本模块同样只用标准库，不 import astrbot。
"""

from __future__ import annotations

import csv
import io
from typing import Any

PLUGIN_NAME = "astrbot_plugin_context_usage"
PLUGIN_VERSION = "1.0.0"

MAX_LIMIT = 500

UNMARKED_UMO = "__unmarked__"
"""筛选「未标记会话」时线上传输的哨兵值。

为什么需要：provider 没上报会话标识时 umo 是空串，这是一个**真实存在的
会话**（有调用、有 token），用户应该能筛它。但空串在 query 里与「不传该
参数」难以区分 —— 空串被当成「不筛」，就永远筛不出这类记录。
所以线上用这个哨兵值，后端再换回空串。
"""

_EXPORT_HEADER = [
    "时间",
    "会话",
    "轮次",
    "第几步",
    "模型",
    "Provider",
    "输入(未缓存)",
    "输入(命中缓存)",
    "输入合计",
    "输出",
    "命中率",
    "上下文长度",
    "上下文窗口",
    "占用率",
    "是否估算",
]


def _csv_cell(value: Any) -> str:
    """把值转成安全的 CSV 单元格。

    Args:
        value: 任意值。

    Returns:
        str: 以 =+-@ 开头时加单引号，避免 Excel 当公式执行。
    """
    text = "" if value is None else str(value)
    if text[:1] in ("=", "+", "-", "@"):
        return "'" + text
    return text


def meta_payload(
    monitor,
    *,
    version: str = PLUGIN_VERSION,
    persist: bool = True,
    enabled: bool | None = None,
) -> dict[str, Any]:
    """面板初始化元数据。

    Args:
        monitor: ContextMonitor 实例。
        version: 插件版本。
        persist: 是否落盘。
        enabled: 是否启用；None 时取 monitor 的配置。

    Returns:
        dict: 见 docs/API.md 4.1。
    """
    config = monitor.config
    totals = monitor.totals()
    return {
        "plugin": PLUGIN_NAME,
        "version": version,
        "persist": bool(persist),
        "enabled": bool(config.enabled if enabled is None else enabled),
        "thresholds": {
            "low_hit_rate": config.low_hit_rate,
            "high_usage": config.high_usage,
        },
        "capacity": {
            "max_records": config.max_records,
            "max_turns": config.max_turns,
            "max_sessions": config.max_sessions,
            "series_points": config.series_points,
        },
        "counts": {
            "calls": totals["calls"],
            "turns": totals["turns"],
            "sessions": totals["sessions"],
        },
        "generated_at": totals["started_at"],
    }


def overview_payload(
    monitor,
    *,
    sessions: int = 60,
    records: int = 60,
    version: str = PLUGIN_VERSION,
    persist: bool = True,
    umo: str | None = None,
    model: str | None = None,
    chart: str = "call",
) -> dict[str, Any]:
    """首屏快照。

    Args:
        monitor: ContextMonitor 实例。
        sessions: 返回的会话数。
        records: 返回的明细条数。
        version: 插件版本。
        persist: 是否落盘。
        umo: 只统计该会话；None 表示全部。
        model: 只统计该模型；None 表示全部。
        chart: 折线聚合方式，``call`` 或 ``turn``。

    Returns:
        dict: 见 docs/API.md 4.2。
    """
    snapshot = monitor.snapshot(
        sessions,
        records,
        # 注意不要写 `umo or None`：空串是「未标记会话」这个有效筛选目标，
        # 用 or 会把它变成「不筛」。None 才是「不筛」。
        umo=umo,
        model=model or None,
        chart=chart,
    )
    snapshot["version"] = version
    snapshot["persist"] = bool(persist)
    return snapshot


def sessions_payload(
    monitor, limit: int = 100, umo: str | None = None, model: str | None = None
) -> dict[str, Any]:
    """会话排行。"""
    return {"sessions": monitor.session_list(limit, umo or None, model or None)}


def session_payload(
    monitor, umo: str, limit: int = 60, model: str | None = None
) -> dict[str, Any]:
    """单会话明细。"""
    return monitor.session_detail(umo, limit, model or None)


def records_payload(
    monitor,
    limit: int = 100,
    umo: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """调用明细。"""
    return {"records": monitor.recent_records(limit, umo or None, model or None)}


def turns_payload(
    monitor, limit: int = 40, umo: str | None = None, model: str | None = None
) -> dict[str, Any]:
    """轮次聚合。"""
    return {"turns": monitor.turn_list(limit, umo or None, model or None)}


def models_payload(monitor, limit: int = 100) -> dict[str, Any]:
    """模型维度用量排行（「只看某个模型」筛选的数据源）。"""
    return {"models": monitor.model_list(limit)}


def series_payload(
    monitor,
    points: int | None = None,
    umo: str | None = None,
    model: str | None = None,
    by_turn: bool = False,
) -> dict[str, Any]:
    """折线数据。

    Args:
        by_turn: True 时按轮次聚合（一轮一点），False 时按调用（一次一点）。
    """
    if by_turn:
        return {"series": monitor.series_by_turn(points, umo or None, model or None)}
    return {"series": monitor.series(points, umo or None, model or None)}


def export_csv(
    monitor,
    limit: int = 1000,
    umo: str | None = None,
    model: str | None = None,
) -> str:
    """把调用记录导出成带 BOM 的 CSV 文本。

    Args:
        monitor: ContextMonitor 实例。
        limit: 最多导出多少条。
        umo: 只导出该会话。
        model: 只导出该模型。

    Returns:
        str: 以 \\ufeff 开头的 CSV 文本。
    """
    rows = monitor.recent_records(limit, umo or None, model or None)
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(_EXPORT_HEADER)
    for item in rows:
        writer.writerow(
            [
                _csv_cell(item.get("ts")),
                _csv_cell(item.get("umo")),
                _csv_cell(item.get("turn_id")),
                _csv_cell(item.get("step")),
                _csv_cell(item.get("model")),
                _csv_cell(item.get("provider_id")),
                _csv_cell(item.get("input_other")),
                _csv_cell(item.get("input_cached")),
                _csv_cell(item.get("input_total")),
                _csv_cell(item.get("output")),
                _csv_cell(item.get("hit_rate")),
                _csv_cell(item.get("context_tokens")),
                _csv_cell(item.get("context_limit")),
                _csv_cell(item.get("usage_ratio")),
                "是" if item.get("estimated") else "否",
            ]
        )
    return "\ufeff" + buffer.getvalue()


# ---------------------------------------------------------------------------
# 面板偏好（刷新间隔 / 自动刷新开关 / 会话筛选）
# ---------------------------------------------------------------------------
#
# 为什么存在后端：插件视图被宿主放在
#   <iframe sandbox="allow-scripts allow-forms allow-downloads">
# 里，没有 allow-same-origin，origin 是 opaque，localStorage 一访问就抛
# SecurityError。所以偏好只能存到插件后端，借 KV 存储落盘。

PREFERENCE_KEY = "panel_prefs"

INTERVAL_OPTIONS = (2000, 3000, 5000, 10000, 30000)
DEFAULT_INTERVAL = 3000
MAX_SCOPE_LEN = 400
MAX_MODEL_LEN = 200
GRAIN_OPTIONS = ("call", "turn")
DEFAULT_GRAIN = "turn"


def normalize_prefs(raw: Any) -> dict[str, Any]:
    """把任意输入收敛成合法的面板偏好。

    Args:
        raw: 可能是 None、dict、或来自旧版本的脏数据。

    Returns:
        dict: ``{"interval": int, "auto": bool, "scope": str, "model": str,
            "grain": str}``，字段一定齐全且合法。
    """
    prefs: dict[str, Any] = {
        "interval": DEFAULT_INTERVAL,
        "auto": True,
        "scope": "",
        "model": "",
        "grain": DEFAULT_GRAIN,
    }
    if not isinstance(raw, dict):
        return prefs

    try:
        interval = int(raw.get("interval"))
    except (TypeError, ValueError):
        interval = DEFAULT_INTERVAL
    if interval in INTERVAL_OPTIONS:
        prefs["interval"] = interval

    auto = raw.get("auto")
    if isinstance(auto, bool):
        prefs["auto"] = auto

    scope = raw.get("scope")
    if isinstance(scope, str):
        prefs["scope"] = scope.strip()[:MAX_SCOPE_LEN]

    model = raw.get("model")
    if isinstance(model, str):
        prefs["model"] = model.strip()[:MAX_MODEL_LEN]

    grain = raw.get("grain")
    if isinstance(grain, str) and grain in GRAIN_OPTIONS:
        prefs["grain"] = grain

    return prefs


def prefs_payload(raw: Any) -> dict[str, Any]:
    """偏好读取接口的响应体。"""
    return {"prefs": normalize_prefs(raw)}
