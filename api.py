# -*- coding: utf-8 -*-
"""观测面板的后端 Web API（HTTP 层）。

视图通过 ``window.AstrBotPluginView``（旧版为 ``window.AstrBotPluginPage``）
bridge 调用这里的接口。路由必须以插件名开头：

    后端注册：/astrbot_plugin_context_usage/overview
    视图调用：bridge.apiGet("overview")

只使用 GET / POST —— bridge 只暴露 apiGet / apiPost，没有 PUT / DELETE。

响应体的组装逻辑在 ``payloads.py``，和 ``dev/mock_server.py`` 共用，
保证本地联调和真机字段完全一致。完整契约见 ``docs/API.md``。
"""

from __future__ import annotations

from typing import Any

from astrbot.api import logger
from astrbot.api.web import error_response, json_response, request, stream_response

from . import payloads
from .payloads import MAX_LIMIT, PLUGIN_NAME


def _int_param(value: Any, default: int, low: int, high: int) -> int:
    try:
        parsed = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, parsed))


def _str_param(value: Any, limit: int = 200) -> str:
    if value is None:
        return ""
    return str(value).strip()[:limit]


class DashboardApi:
    """面板后端：只做读取与少量维护操作，统计逻辑都在 monitor 里。"""

    def __init__(self, plugin) -> None:
        self.plugin = plugin

    # ------------------------------------------------------------------ 注册
    def routes(self) -> list[tuple[str, Any, list[str], str]]:
        base = f"/{PLUGIN_NAME}"
        return [
            (f"{base}/meta", self.meta, ["GET"], "面板元数据"),
            (f"{base}/overview", self.overview, ["GET"], "整体快照"),
            (f"{base}/sessions", self.sessions, ["GET"], "会话上下文排行"),
            (f"{base}/session", self.session, ["GET"], "单会话明细"),
            (f"{base}/records", self.records, ["GET"], "最近调用明细"),
            (f"{base}/turns", self.turns, ["GET"], "最近轮次命中率"),
            (f"{base}/models", self.models, ["GET"], "模型用量排行"),
            (f"{base}/series", self.series, ["GET"], "折线数据"),
            (f"{base}/export", self.export, ["GET"], "导出调用记录 CSV"),
            (f"{base}/prefs", self.get_prefs, ["GET"], "读取面板偏好"),
            (f"{base}/prefs/save", self.save_prefs, ["POST"], "保存面板偏好"),
            (f"{base}/backfill", self.backfill, ["POST"], "从账本回填最近记录"),
            (f"{base}/reset", self.reset, ["POST"], "清空统计"),
        ]

    # ------------------------------------------------------------------ 筛选
    def _filters(self) -> tuple[str | None, str | None]:
        """从 query 里取 (umo, model) 两个筛选条件。

        两个都可以单独给，也可以同时给（取交集）。空串一律视为「不筛」，
        这样前端清空下拉框时不用把参数删掉。

        ``umo`` 收到 :data:`payloads.UNMARKED_UMO` 哨兵时换成空串 —— 它代表
        「provider 没上报会话标识」的那批调用，是一个真实存在的筛选目标。

        Returns:
            tuple: ``(umo 或 None, model 或 None)``。
        """
        umo = _str_param(request.query.get("umo"), 400)
        if umo == payloads.UNMARKED_UMO:
            umo = ""
        elif not umo:
            umo = None
        model = _str_param(request.query.get("model"), 200) or None
        return umo, model

    def _is_unmarked(self, umo: str | None) -> bool:
        """筛选目标是否就是「未标记会话」（umo 为空串但确实在筛）。"""
        return umo == ""

    # ------------------------------------------------------------------ 属性
    @property
    def _monitor(self):
        return self.plugin.monitor

    def _version(self) -> str:
        return str(getattr(self.plugin, "version", payloads.PLUGIN_VERSION))

    def _persist(self) -> bool:
        try:
            return bool(self.plugin._persist())  # noqa: SLF001
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------ 端点
    async def meta(self):
        """面板初始化用的元数据：版本、阈值、容量、会话数。"""
        try:
            return json_response(
                payloads.meta_payload(
                    self._monitor,
                    version=self._version(),
                    persist=self._persist(),
                )
            )
        except Exception:  # noqa: BLE001
            logger.error("上下文观测：读取元数据失败。", exc_info=True)
            return error_response("读取元数据失败", status_code=500)

    async def overview(self):
        """一次请求拿到面板首屏需要的全部数据。

        支持 ``umo`` / ``model`` 两个筛选参数（取交集，空串视为不筛），
        以及 ``chart``（``call`` / ``turn``）选择折线的聚合方式。
        """
        try:
            session_limit = _int_param(request.query.get("sessions"), 60, 1, MAX_LIMIT)
            record_limit = _int_param(request.query.get("records"), 60, 1, MAX_LIMIT)
            umo, model = self._filters()
            chart = _str_param(request.query.get("chart"), 16) or "call"
            return json_response(
                payloads.overview_payload(
                    self._monitor,
                    sessions=session_limit,
                    records=record_limit,
                    version=self._version(),
                    persist=self._persist(),
                    umo=umo,
                    model=model,
                    chart=chart,
                )
            )
        except Exception:  # noqa: BLE001
            logger.error("上下文观测：读取总览失败。", exc_info=True)
            return error_response("读取统计失败", status_code=500)

    async def sessions(self):
        """按上下文长度排序的会话列表。"""
        limit = _int_param(request.query.get("limit"), 100, 1, MAX_LIMIT)
        umo, model = self._filters()
        return json_response(
            payloads.sessions_payload(self._monitor, limit, umo, model)
        )

    async def session(self):
        """单个会话的最新状态与最近记录。"""
        umo = _str_param(request.query.get("umo"), 400)
        if not umo:
            return error_response("缺少参数 umo")
        limit = _int_param(request.query.get("limit"), 60, 1, MAX_LIMIT)
        model = _str_param(request.query.get("model"), 200) or None
        return json_response(
            payloads.session_payload(self._monitor, umo, limit, model)
        )

    async def records(self):
        """最近调用明细，可按会话 / 模型筛选。"""
        limit = _int_param(request.query.get("limit"), 100, 1, MAX_LIMIT)
        umo, model = self._filters()
        return json_response(
            payloads.records_payload(self._monitor, limit, umo, model)
        )

    async def turns(self):
        """最近轮次聚合。"""
        limit = _int_param(request.query.get("limit"), 40, 1, MAX_LIMIT)
        umo, model = self._filters()
        return json_response(
            payloads.turns_payload(self._monitor, limit, umo, model)
        )

    async def models(self):
        """模型维度用量排行：面板「只看某个模型」的数据源。"""
        limit = _int_param(request.query.get("limit"), 100, 1, MAX_LIMIT)
        return json_response(payloads.models_payload(self._monitor, limit))

    async def series(self):
        """折线数据，可按会话 / 模型筛选，可选按轮次聚合。"""
        umo, model = self._filters()
        by_turn = _str_param(request.query.get("by"), 16) == "turn"
        points = _int_param(
            request.query.get("points"),
            self._monitor.config.series_points,
            2,
            2000,
        )
        return json_response(
            payloads.series_payload(self._monitor, points, umo, model, by_turn)
        )

    async def export(self):
        """把最近的调用记录导出成 CSV（UTF-8 BOM，Excel 直接打开不乱码）。"""
        limit = _int_param(request.query.get("limit"), 1000, 1, MAX_LIMIT)
        umo, model = self._filters()
        content = payloads.export_csv(self._monitor, limit, umo, model)
        return stream_response(
            iter([content.encode("utf-8")]),
            content_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="context_usage.csv"',
                "Cache-Control": "no-store",
            },
        )

    async def backfill(self):
        """从 AstrBot 请求账本重新拉取最近的调用记录。

        清空现有统计后按账本重建，用来修正历史缺口（早期版本漏记的
        tool loop 中间请求）。比「清空」多的就是它会立刻把数据填回来。
        """
        try:
            import asyncio

            # 不传 limit 时由插件按 max_records 决定（取少了会留下空会话）
            raw = _str_param(request.query.get("limit"), 16)
            limit = _int_param(raw, 0, 0, 5000) if raw else None
            result = await asyncio.to_thread(self.plugin.backfill, limit)
            if result.get("error"):
                return error_response(result["error"], status_code=400)
            return json_response(result)
        except Exception:  # noqa: BLE001
            logger.error("上下文观测：账本回填失败。", exc_info=True)
            return error_response("回填失败", status_code=500)

    async def reset(self):
        """清空统计并立即落盘。"""
        try:
            self._monitor.reset()
            self._monitor.save()
            return json_response({"status": "ok"})
        except Exception:  # noqa: BLE001
            logger.error("上下文观测：清空统计失败。", exc_info=True)
            return error_response("清空失败", status_code=500)

    # ------------------------------------------------------------------ 偏好
    async def get_prefs(self):
        """读取面板偏好（刷新间隔 / 自动刷新 / 会话筛选）。

        视图在 ``sandbox`` iframe 里，``localStorage`` 不可用，所以偏好存在
        插件后端。
        """
        try:
            raw = await self.plugin.get_panel_prefs()
        except Exception:  # noqa: BLE001
            logger.debug("上下文观测：读取偏好失败，返回默认值。", exc_info=True)
            raw = None
        return json_response(payloads.prefs_payload(raw))

    async def save_prefs(self):
        """保存面板偏好。非法字段会被收敛成合法值而不是报错。"""
        try:
            body = await request.json(default={}) or {}
        except Exception:  # noqa: BLE001
            body = {}
        prefs = payloads.normalize_prefs(body)
        try:
            await self.plugin.save_panel_prefs(prefs)
        except Exception:  # noqa: BLE001
            logger.error("上下文观测：保存偏好失败。", exc_info=True)
            return error_response("保存偏好失败", status_code=500)
        return json_response({"status": "ok", "prefs": prefs})
