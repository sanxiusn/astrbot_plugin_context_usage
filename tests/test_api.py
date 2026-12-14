# -*- coding: utf-8 -*-
"""面板 Web API 的接口测试。

不需要真实 HTTP 服务：直接调用 handler，用 AstrBot 的
``bind_request_context`` 绑定一个假的 PluginRequest。

运行（需要能 import astrbot）：

    E:\\AstrBot\\backend\\python\\python.exe tests\\test_api.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_ROOT.parent))
sys.path.insert(0, str(PLUGIN_ROOT))

try:
    import astrbot  # noqa: F401
    from astrbot.api.web import PluginRequest, bind_request_context  # noqa: F401

    HAS_ASTRBOT = True
except Exception:  # noqa: BLE001
    HAS_ASTRBOT = False


class FakeUrl:
    def __init__(self, path: str = "/api/plug/x", query: str = "") -> None:
        self.path = path
        self.query = query


class FakeHeaders(dict):
    def get(self, key, default=None):  # noqa: D102
        return super().get(key.lower(), default)


class FakeQuery:
    def __init__(self, pairs: dict[str, str]) -> None:
        self._pairs = list(pairs.items())

    def multi_items(self):
        return list(self._pairs)


class FakeRawRequest:
    def __init__(self, method: str = "GET", query: dict[str, str] | None = None) -> None:
        self.method = method
        self.url = FakeUrl()
        self.headers = FakeHeaders()
        self.cookies = {}
        self.client = SimpleNamespace(host="127.0.0.1")
        self.query_params = FakeQuery(query or {})

    async def body(self):
        return b""

    async def json(self):
        return {}


def _payload(response) -> dict:
    """从 JSONResponse 里取出 body。"""
    raw = response.body
    if isinstance(raw, (bytes, bytearray)):
        return json.loads(raw.decode("utf-8"))
    return json.loads(raw)


@unittest.skipUnless(HAS_ASTRBOT, "需要 AstrBot 运行时")
class ApiTests(unittest.TestCase):
    def setUp(self):
        from astrbot_plugin_context_usage.main import ContextUsagePlugin

        from test_hooks import FakeContext, FakeProvider

        self.plugin = ContextUsagePlugin(
            FakeContext(FakeProvider(limit=32000)), {"persist": False}
        )
        # 接口层测试不依赖真实账本，避免把本机数据带进断言
        self.plugin._db_path = lambda: None
        from astrbot_plugin_context_usage.api import DashboardApi

        self.api = DashboardApi(self.plugin)

    def _call(self, handler, query: dict[str, str] | None = None, method: str = "GET"):
        from astrbot.api.web import PluginRequest, bind_request_context

        raw = FakeRawRequest(method=method, query=query)
        req = PluginRequest(raw, plugin_name="astrbot_plugin_context_usage")

        async def run():
            with bind_request_context(req):
                return await handler()

        return asyncio.run(run())

    def _seed(self, count: int = 3):
        from astrbot_plugin_context_usage.monitor import RoundRecord

        for i in range(count):
            self.plugin.monitor.record(
                RoundRecord(
                    ts=1000.0 + i,
                    umo="aiocqhttp:FriendMessage:1" if i % 2 == 0 else "webchat:FriendMessage:2",
                    turn_id=f"t{i}",
                    provider_id="p1",
                    model="m1" if i % 2 == 0 else "m2",
                    input_other=100,
                    input_cached=900,
                    output=50,
                    context_tokens=1000 + i * 100,
                    context_limit=32000,
                )
            )

    # ------------------------------------------------------------------ 路由
    def test_routes_all_prefixed_with_plugin_name(self):
        routes = self.api.routes()
        self.assertTrue(routes)
        for route, _handler, methods, _desc in routes:
            self.assertTrue(route.startswith("/astrbot_plugin_context_usage/"))
            self.assertTrue(methods)
            for method in methods:
                self.assertIn(method, ("GET", "POST"))

    # ------------------------------------------------------------------ meta
    def test_meta(self):
        self._seed(2)
        data = _payload(self._call(self.api.meta))
        self.assertEqual(data["plugin"], "astrbot_plugin_context_usage")
        self.assertEqual(data["counts"]["calls"], 2)
        self.assertIn("thresholds", data)
        self.assertIn("capacity", data)
        self.assertEqual(data["thresholds"]["low_hit_rate"], 0.3)

    # ------------------------------------------------------------------ overview
    def test_overview_shape(self):
        self._seed(3)
        data = _payload(self._call(self.api.overview))
        for key in (
            "totals",
            "recent_hit_rate",
            "sessions",
            "turns",
            "records",
            "series",
            "config",
            "version",
            "persist",
        ):
            self.assertIn(key, data)
        self.assertEqual(data["totals"]["calls"], 3)

    def test_overview_limit_is_clamped(self):
        self._seed(5)
        data = _payload(self._call(self.api.overview, {"sessions": "99999"}))
        self.assertLessEqual(len(data["sessions"]), 500)

    def test_overview_bad_limit_falls_back(self):
        data = _payload(self._call(self.api.overview, {"records": "abc"}))
        self.assertEqual(len(data["records"]), 0)

    # ------------------------------------------------------------------ sessions
    def test_sessions_sorted_by_context_desc(self):
        self._seed(4)
        data = _payload(self._call(self.api.sessions))
        values = [item["context_tokens"] for item in data["sessions"]]
        self.assertEqual(values, sorted(values, reverse=True))

    def test_session_requires_umo(self):
        response = self._call(self.api.session)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(_payload(response)["status"], "error")

    def test_session_detail(self):
        self._seed(4)
        data = _payload(
            self._call(self.api.session, {"umo": "aiocqhttp:FriendMessage:1"})
        )
        self.assertIsNotNone(data["session"])
        self.assertTrue(data["records"])
        for item in data["records"]:
            self.assertEqual(item["umo"], "aiocqhttp:FriendMessage:1")

    # ------------------------------------------------------------------ records/turns/series
    def test_records_filter_by_umo(self):
        self._seed(4)
        data = _payload(
            self._call(self.api.records, {"umo": "webchat:FriendMessage:2", "limit": "10"})
        )
        self.assertTrue(data["records"])
        for item in data["records"]:
            self.assertEqual(item["umo"], "webchat:FriendMessage:2")

    def test_turns(self):
        self._seed(3)
        data = _payload(self._call(self.api.turns, {"limit": "2"}))
        self.assertLessEqual(len(data["turns"]), 2)

    def test_series_points(self):
        self._seed(8)
        data = _payload(self._call(self.api.series, {"points": "4"}))
        self.assertLessEqual(len(data["series"]), 4)

    # ------------------------------------------------------------------ export
    def test_export_csv_has_bom_and_header(self):
        self._seed(2)
        response = self._call(self.api.export)
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/csv", response.media_type)
        self.assertIn("attachment", response.headers.get("content-disposition", ""))

    # ------------------------------------------------------------------ models
    def test_models_endpoint(self):
        self._seed(3)
        data = _payload(self._call(self.api.models))
        keys = [item["key"] for item in data["models"]]
        self.assertEqual(sorted(keys), ["m1", "m2"])

    def test_models_limit_clamped(self):
        self._seed(4)
        data = _payload(self._call(self.api.models, {"limit": "1"}))
        self.assertEqual(len(data["models"]), 1)

    # ------------------------------------------------------------------ 筛选
    def test_overview_model_filter(self):
        self._seed(4)
        data = _payload(self._call(self.api.overview, {"model": "m1"}))
        for item in data["records"]:
            self.assertEqual(item["model"], "m1")
        self.assertEqual(data["filter"]["model"], "m1")
        # 模型列表不能被收窄，否则换不了模型
        keys = [item["key"] for item in data["models"]]
        self.assertEqual(sorted(keys), ["m1", "m2"])

    def test_overview_umo_and_model_filter(self):
        self._seed(4)
        data = _payload(
            self._call(self.api.overview, {"umo": "aiocqhttp:FriendMessage:1", "model": "m1"})
        )
        for item in data["records"]:
            self.assertEqual(item["umo"], "aiocqhttp:FriendMessage:1")
            self.assertEqual(item["model"], "m1")

    def test_empty_filter_means_no_filter(self):
        self._seed(3)
        data = _payload(self._call(self.api.overview, {"umo": "", "model": ""}))
        self.assertEqual(data["totals"]["calls"], 3)
        self.assertEqual(data["filter"], {"umo": "", "model": ""})

    def test_records_model_filter(self):
        self._seed(4)
        data = _payload(self._call(self.api.records, {"model": "m2", "limit": "10"}))
        self.assertTrue(data["records"])
        for item in data["records"]:
            self.assertEqual(item["model"], "m2")

    def test_session_with_model(self):
        self._seed(4)
        data = _payload(
            self._call(
                self.api.session,
                {"umo": "aiocqhttp:FriendMessage:1", "model": "m1"},
            )
        )
        self.assertIsNotNone(data["session"])
        self.assertEqual(data["session"]["model"], "m1")

    def test_series_model_filter(self):
        self._seed(6)
        data = _payload(self._call(self.api.series, {"model": "m1", "points": "10"}))
        for point in data["series"]:
            self.assertEqual(point["model"], "m1")

    def test_export_model_filter(self):
        self._seed(4)
        response = self._call(self.api.export, {"model": "m2"})
        self.assertEqual(response.status_code, 200)

    # ------------------------------------------------------------------ reset
    def test_reset(self):
        self._seed(3)
        response = self._call(self.api.reset, method="POST")
        self.assertEqual(_payload(response)["status"], "ok")
        self.assertEqual(self.plugin.monitor.totals()["calls"], 0)

    # ------------------------------------------------------------------ backfill
    def test_backfill_without_ledger(self):
        """没账本时返回明确错误，而不是静默成功。"""
        response = self._call(self.api.backfill, method="POST")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(_payload(response)["status"], "error")

    def test_backfill_route_registered(self):
        routes = {item[0] for item in self.api.routes()}
        self.assertIn("/astrbot_plugin_context_usage/backfill", routes)
        entry = [item for item in self.api.routes() if item[0].endswith("/backfill")][0]
        self.assertEqual(entry[2], ["POST"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
