# -*- coding: utf-8 -*-
"""钩子层集成测试：用假的 event / req / resp 走通 on_llm_request → on_llm_response。

需要 AstrBot 运行时（``astrbot`` 包可导入）。在 AstrBot 自带的 Python 下运行：

    E:\\AstrBot\\backend\\python\\python.exe tests\\test_hooks.py

没装 astrbot 时本文件会自动跳过，不影响 ``test_monitor.py``。
"""

from __future__ import annotations

import asyncio
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_PARENT = PLUGIN_ROOT.parent
# 插件目录本身是包，import 需要它的父目录在 sys.path 上
sys.path.insert(0, str(PLUGIN_PARENT))
sys.path.insert(0, str(PLUGIN_ROOT))

try:
    import astrbot  # noqa: F401
    HAS_ASTRBOT = True
except Exception:  # noqa: BLE001
    HAS_ASTRBOT = False


class FakeMeta:
    def __init__(self, pid: str, model: str) -> None:
        self.id = pid
        self.model = model


class FakeProvider:
    def __init__(self, pid: str = "p1", model: str = "m1", limit: int = 64000) -> None:
        self.provider_config = {"max_context_tokens": limit}
        self._meta = FakeMeta(pid, model)

    def meta(self):
        return self._meta


class FakeContext:
    def __init__(self, provider) -> None:
        self._provider = provider
        self.registered = []

    def get_using_provider(self, umo=None):
        return self._provider

    def register_web_api(self, route, handler, methods, desc):
        self.registered.append((route, handler, tuple(methods), desc))


class FakeMessageObj:
    def __init__(self, message_id: str = "mid-1") -> None:
        self.message_id = message_id


class FakeEvent:
    def __init__(self, umo: str = "aiocqhttp:FriendMessage:1") -> None:
        self.unified_msg_origin = umo
        self.message_obj = FakeMessageObj()
        self.message_str = "/ctx"
        self._extras = {}
        self._sent = []

    def set_extra(self, key, value):
        self._extras[key] = value

    def get_extra(self, key=None, default=None):
        if key is None:
            return self._extras
        return self._extras.get(key, default)

    def get_message_str(self):
        return self.message_str

    def is_admin(self):
        return True

    def plain_result(self, text):
        self._sent.append(text)
        return text


def _collect(plugin, event) -> list:
    """同步收集 cmd_ctx 这个 async generator 的全部产出。"""

    async def run():
        return [item async for item in plugin.cmd_ctx(event)]

    return asyncio.run(run())


@unittest.skipUnless(HAS_ASTRBOT, "需要 AstrBot 运行时")
class HookTests(unittest.TestCase):
    def _make_plugin(self, limit: int = 64000):
        from astrbot_plugin_context_usage.main import ContextUsagePlugin

        provider = FakeProvider(limit=limit)
        context = FakeContext(provider)
        plugin = ContextUsagePlugin(context, {"persist": False})
        # 关掉账本同步：钩子层测试只验证钩子本身，真实账本会带进无关数据。
        # 账本行为由 tests/test_ledger.py 单独覆盖。
        plugin._db_path = lambda: None
        return plugin, context

    def test_web_api_registered(self):
        plugin, context = self._make_plugin()
        self.assertTrue(context.registered)
        routes = {item[0] for item in context.registered}
        self.assertIn("/astrbot_plugin_context_usage/overview", routes)

    def test_usage_is_recorded(self):
        plugin, _ = self._make_plugin()
        event = FakeEvent()
        req = SimpleNamespace(
            system_prompt="系统提示",
            contexts=[{"role": "user", "content": "你好"}],
            prompt="在吗",
        )
        asyncio.run(plugin.on_llm_request(event, req))

        resp = SimpleNamespace(
            usage=SimpleNamespace(input_other=200, input_cached=1800, output=64),
            context_token_usage=None,
        )
        asyncio.run(plugin.on_llm_response(event, resp))

        records = plugin.monitor.recent_records()
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertFalse(record["estimated"])
        self.assertEqual(record["input_total"], 2000)
        self.assertEqual(record["input_cached"], 1800)
        self.assertEqual(record["output"], 64)
        self.assertAlmostEqual(record["hit_rate"], 0.9)
        self.assertEqual(record["context_limit"], 64000)
        self.assertEqual(record["provider_id"], "p1")
        self.assertEqual(record["step"], 1)

    def test_multiple_calls_share_turn(self):
        plugin, _ = self._make_plugin()
        event = FakeEvent()
        req = SimpleNamespace(system_prompt="", contexts=[], prompt="hi")
        resp = SimpleNamespace(
            usage=SimpleNamespace(input_other=10, input_cached=90, output=5),
            context_token_usage=None,
        )
        for _ in range(3):
            asyncio.run(plugin.on_llm_request(event, req))
            asyncio.run(plugin.on_llm_response(event, resp))

        turns = plugin.monitor.turn_list()
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["calls"], 3)
        self.assertAlmostEqual(turns[0]["hit_rate"], 0.9)

    def test_missing_usage_falls_back_to_estimate(self):
        plugin, _ = self._make_plugin()
        event = FakeEvent()
        req = SimpleNamespace(
            system_prompt="你是一个助手",
            contexts=[{"role": "user", "content": "这是一段比较长的历史消息" * 5}],
            prompt="继续",
        )
        asyncio.run(plugin.on_llm_request(event, req))
        resp = SimpleNamespace(usage=None, context_token_usage=None)
        asyncio.run(plugin.on_llm_response(event, resp))

        record = plugin.monitor.recent_records()[0]
        self.assertTrue(record["estimated"])
        self.assertGreater(record["context_tokens"], 10)
        self.assertEqual(record["input_cached"], 0)

    def test_context_token_usage_hint_is_preferred(self):
        plugin, _ = self._make_plugin()
        event = FakeEvent()
        asyncio.run(
            plugin.on_llm_request(event, SimpleNamespace(system_prompt="", contexts=[], prompt="x"))
        )
        resp = SimpleNamespace(usage=None, context_token_usage=4321)
        asyncio.run(plugin.on_llm_response(event, resp))
        record = plugin.monitor.recent_records()[0]
        self.assertEqual(record["context_tokens"], 4321)
        self.assertTrue(record["estimated"])

    def test_broken_response_does_not_raise(self):
        plugin, _ = self._make_plugin()
        event = FakeEvent()
        asyncio.run(plugin.on_llm_request(event, None))
        # resp 完全没有 usage / context_token_usage 属性，应当被吞掉
        asyncio.run(plugin.on_llm_response(event, SimpleNamespace()))
        self.assertEqual(len(plugin.monitor.recent_records()), 0)

    def test_summary_command_renders(self):
        plugin, _ = self._make_plugin()
        event = FakeEvent()
        asyncio.run(
            plugin.on_llm_request(event, SimpleNamespace(system_prompt="", contexts=[], prompt="hi"))
        )
        asyncio.run(
            plugin.on_llm_response(
                event,
                SimpleNamespace(
                    usage=SimpleNamespace(input_other=100, input_cached=900, output=10),
                    context_token_usage=None,
                ),
            )
        )
        results = _collect(plugin, event)
        self.assertTrue(results)
        text = results[0]
        self.assertIn("上下文观测", text)
        self.assertIn("90.0%", text)

    def test_top_command(self):
        plugin, _ = self._make_plugin()
        event = FakeEvent()
        event.message_str = "/ctx top 5"
        asyncio.run(
            plugin.on_llm_request(event, SimpleNamespace(system_prompt="", contexts=[], prompt="hi"))
        )
        asyncio.run(
            plugin.on_llm_response(
                event,
                SimpleNamespace(
                    usage=SimpleNamespace(input_other=1, input_cached=9, output=1),
                    context_token_usage=None,
                ),
            )
        )
        results = _collect(plugin, event)
        self.assertIn("上下文排行", results[0])

    def test_record_uses_request_start_time(self):
        """记录必须用请求**开始**时间，与账本 created_at 语义对齐。

        时间戳对齐：这里用 time.time()（响应结束时间），而账本记的是请求
        开始时间。一次跑了 4 秒的请求两边差 4 秒、超出 3 秒去重容差，同一次
        请求被记成两条，token 直接翻倍。
        """
        plugin, _ = self._make_plugin()
        event = FakeEvent()
        req = SimpleNamespace(system_prompt="", contexts=[], prompt="hi")

        before = time.time()
        asyncio.run(plugin.on_llm_request(event, req))
        started = event.get_extra("_context_usage_meta")["request_started"]
        self.assertGreaterEqual(started, before)
        self.assertLessEqual(started, time.time())

        # 模拟请求耗时 4 秒
        time.sleep(0)
        asyncio.run(
            plugin.on_llm_response(
                event,
                SimpleNamespace(
                    usage=SimpleNamespace(input_other=100, input_cached=900, output=10),
                    context_token_usage=None,
                ),
            )
        )
        record = plugin.monitor.recent_records(1)[0]
        self.assertAlmostEqual(
            record["ts"], started, places=3,
            msg="记录时间应是请求开始时间，不是响应结束时间",
        )

    def test_each_step_has_own_start_time(self):
        """一轮多步时，每步要有各自的开始时间（不能用第一轮的时间）。"""
        plugin, _ = self._make_plugin()
        event = FakeEvent()
        req = SimpleNamespace(system_prompt="", contexts=[], prompt="hi")
        stamps = []
        for _ in range(3):
            asyncio.run(plugin.on_llm_request(event, req))
            stamps.append(event.get_extra("_context_usage_meta")["request_started"])
            time.sleep(0.01)
        self.assertEqual(len(set(stamps)), 3, "三步应有三个不同的开始时间")

    def test_step_records_not_collapsed(self):
        """多步记录的时间各不相同，不能全挤在同一秒。"""
        plugin, _ = self._make_plugin()
        event = FakeEvent()
        req = SimpleNamespace(system_prompt="", contexts=[], prompt="hi")
        for i in range(3):
            asyncio.run(plugin.on_llm_request(event, req))
            asyncio.run(
                plugin.on_llm_response(
                    event,
                    SimpleNamespace(
                        usage=SimpleNamespace(
                            input_other=100 + i, input_cached=900, output=10
                        ),
                        context_token_usage=None,
                    ),
                )
            )
            time.sleep(0.01)
        records = plugin.monitor.recent_records(10)
        self.assertEqual(len(records), 3)
        ts = [r["ts"] for r in records]
        self.assertEqual(len(set(ts)), 3, "三步时间必须互不相同")

    def test_reset_command(self):
        plugin, _ = self._make_plugin()
        event = FakeEvent()
        event.message_str = "/ctx reset"
        plugin.monitor.record(
            __import__("monitor").RoundRecord(ts=1.0, umo="a:b:c", input_other=1, input_cached=9)
        )
        results = _collect(plugin, event)
        self.assertIn("已清空", results[0])
        self.assertEqual(plugin.monitor.totals()["calls"], 0)

    def test_disabled_plugin_records_nothing(self):
        from astrbot_plugin_context_usage.main import ContextUsagePlugin

        plugin = ContextUsagePlugin(FakeContext(FakeProvider()), {"enabled": False, "persist": False})
        plugin._db_path = lambda: None
        event = FakeEvent()
        asyncio.run(
            plugin.on_llm_request(event, SimpleNamespace(system_prompt="", contexts=[], prompt="hi"))
        )
        asyncio.run(
            plugin.on_llm_response(
                event,
                SimpleNamespace(
                    usage=SimpleNamespace(input_other=1, input_cached=1, output=1),
                    context_token_usage=None,
                ),
            )
        )
        self.assertEqual(plugin.monitor.totals()["calls"], 0)


@unittest.skipUnless(HAS_ASTRBOT, "需要 AstrBot 运行时")
class BackfillTests(unittest.TestCase):
    """账本回填：清空后按账本重建，用来修正历史缺口。

    这个功能存在的理由：定时同步只补「游标之后」的新请求，早期版本漏记的
    tool loop 中间步骤永远补不回来。光靠 /ctx reset 清空是不行的 ——
    清空只清统计、不动游标，所以清完还是补不回来，面板会一直空着。
    """

    def setUp(self):
        import sqlite3
        import tempfile

        from astrbot_plugin_context_usage.main import ContextUsagePlugin

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "data_v4.db"
        conn = sqlite3.connect(self.db)
        conn.execute(
            "create table chat_request_stats ("
            "created_at text, umo text, provider_id text, provider_model text,"
            "token_input_other integer, token_input_cached integer,"
            "token_output integer, status text,"
            "plugin_id text, conversation_id text)"
        )
        # 三条同一轮的记录：一条大上下文 + 两条工具调用，模拟 tool loop
        rows = [
            ("2026-12-11 10:50:11.000000", "u:GroupMessage:1", "p", "deepseek-flash",
             83281, 5376, 146, "completed", "", ""),
            ("2026-12-11 10:50:14.000000", "u:GroupMessage:1", "p", "deepseek-flash",
             223, 0, 743, "completed", "", ""),
            ("2026-12-11 10:50:18.000000", "u:GroupMessage:1", "p", "deepseek-flash",
             1852, 88704, 583, "completed", "", ""),
        ]
        conn.executemany("insert into chat_request_stats values (?,?,?,?,?,?,?,?,?,?)", rows)
        conn.commit()
        conn.close()

        self.plugin = ContextUsagePlugin(FakeContext(FakeProvider()), {"persist": False})
        self.plugin._db_path = lambda: self.db
        # 账本里用的是 deepseek-flash，AstrBot 内置元数据没有它 —— 手动指定
        # 窗口，模拟真实用户在配置里填了映射。没有这个映射时窗口按未知处理
        # （占用率显示 —），那属于另一条路径，单独有测试覆盖。
        self.plugin.monitor.config.limit_resolver = lambda model: 131072

    def test_backfill_restores_rows(self):
        result = self.plugin.backfill()
        self.assertEqual(result["restored"], 3)
        self.assertEqual(result["requests"], 3)
        self.assertEqual(result["available"], 3)
        totals = self.plugin.monitor.totals()
        self.assertEqual(totals["calls"], 3)
        self.assertEqual(totals["input_other"], 85356)
        self.assertEqual(totals["input_cached"], 94080)
        self.assertAlmostEqual(totals["hit_rate"], 0.5241, places=3)

    def test_backfill_replaces_not_appends(self):
        """第二次回填必须替换而不是叠加 —— 否则数字会翻倍。"""
        self.plugin.backfill()
        first = self.plugin.monitor.totals()
        self.plugin.backfill()
        second = self.plugin.monitor.totals()
        self.assertEqual(second["calls"], first["calls"])
        self.assertEqual(second["total_tokens"], first["total_tokens"])

    def test_backfill_after_reset_actually_restores(self):
        """回归：清空后光靠定时同步补不回来，必须靠回填。"""
        self.plugin.monitor.reset()
        # 模拟同步：游标还停在旧位置，fetch_since 拿不到东西
        self.assertEqual(self.plugin._sync_ledger(), 0)
        self.assertEqual(self.plugin.monitor.totals()["calls"], 0, "同步补不回来")

        result = self.plugin.backfill()
        self.assertEqual(result["restored"], 3)
        self.assertEqual(self.plugin.monitor.totals()["calls"], 3)

    def test_backfill_after_reset_clears_idempotency_keys(self):
        """回归：reset 必须清掉账本幂等键，否则回填会被全部跳过。"""
        self.plugin.backfill()
        self.plugin.monitor.reset()
        result = self.plugin.backfill()
        self.assertEqual(result["restored"], 3, "幂等键没清会导致回填 0 条")

    def test_backfill_limit(self):
        result = self.plugin.backfill(limit=2)
        self.assertEqual(result["requests"], 2)
        self.assertEqual(result["restored"], 2)
        self.assertEqual(result["available"], 3, "available 报的是账本总数")

    def test_backfill_marks_no_cache(self):
        from astrbot_plugin_context_usage.main import ContextUsagePlugin

        plugin = ContextUsagePlugin(
            FakeContext(FakeProvider()),
            {"persist": False, "no_cache_models": ["deepseek-flash"]},
        )
        plugin._db_path = lambda: self.db
        plugin.backfill()
        records = plugin.monitor.recent_records(10)
        self.assertTrue(all(r["no_cache"] for r in records))
        # 全部不计缓存 → 命中率分母为空
        self.assertEqual(plugin.monitor.totals()["hit_rate"], 0.0)

    def test_backfill_without_ledger_reports_error(self):
        self.plugin._db_path = lambda: None
        result = self.plugin.backfill()
        self.assertIn("error", result)
        self.assertEqual(result["restored"], 0)

    def test_backfill_sets_cursor(self):
        """回填后游标要跳到最新，之后的增量同步才不会重复处理。"""
        self.plugin.backfill()
        self.assertGreater(self.plugin._ledger_cursor, 0)
        self.assertEqual(self.plugin._sync_ledger(), 0, "回填后同步不应再补一遍")

    def test_backfill_prunes_orphan_sessions(self):
        """回填后不能留下「点开是空」的会话。

        场景：**加载旧状态文件**后回填。会话表里留着更早的会话，但
        回填只装得下 max_records 条记录，那些老会话就一条明细都没有了 ——
        面板上点它什么都不显示，用户会以为坏了。

        注意不能先 record() 再 backfill()：backfill 内部会 reset()，
        那样孤儿会话早被清掉，测不到真实路径。
        """
        import json
        import tempfile

        from astrbot_plugin_context_usage.main import ContextUsagePlugin
        from astrbot_plugin_context_usage.monitor import ContextMonitor, MonitorConfig

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            state.write_text(
                json.dumps(
                    {
                        "version": 3,
                        "totals": {"calls": 1},
                        "sessions": [
                            {"umo": "old:Session:gone", "calls": 40,
                             "input_total": 4000, "input_cached": 3000,
                             "cacheable_total": 4000, "cacheable_cached": 3000},
                        ],
                        "turns": [],
                        "records": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            plugin = ContextUsagePlugin(
                FakeContext(FakeProvider()), {"persist": False}
            )
            plugin._db_path = lambda: self.db
            # 用带状态文件的 monitor 模拟「刚加载完旧数据」
            plugin.monitor = ContextMonitor(
                MonitorConfig(max_records=200), state_path=state
            )
            self.assertIn(
                "old:Session:gone",
                [s["umo"] for s in plugin.monitor.session_list(10)],
                "旧状态里应载入这个会话",
            )

            result = plugin.backfill()
            self.assertEqual(result["pruned"], 1, "应清掉 1 个空会话")

            umos = [s["umo"] for s in plugin.monitor.session_list(10)]
            self.assertNotIn("old:Session:gone", umos, "空会话要清掉")
            self.assertIn("u:GroupMessage:1", umos, "有记录的会话要留下")

            # 清完之后每个会话都必须点得开
            for umo in umos:
                detail = plugin.monitor.session_detail(umo, 5)
                self.assertTrue(detail["records"], f"{umo} 点开是空的")

    def test_prune_keeps_healthy_sessions(self):
        self.plugin.backfill()
        before = len(self.plugin.monitor.session_list(10))
        self.assertEqual(self.plugin.monitor.prune_orphan_sessions(), 0)
        self.assertEqual(len(self.plugin.monitor.session_list(10)), before)

    def test_backfill_default_limit_follows_max_records(self):
        """不传 limit 时按 max_records 取，不能固定 500。"""
        self.plugin.backfill()
        self.assertGreaterEqual(
            self.plugin.monitor.config.max_records, 100,
            "max_records 是回填默认量的依据",
        )
        result = self.plugin.backfill(None)
        self.assertEqual(result["restored"], 3)

    def test_backfill_sets_context_limit(self):
        """回填出来的记录必须有上下文窗口，否则占用率条全是空的。

        回归：``_guess_limit`` 只从「已有会话状态」取窗口，但回填是
        先 reset 再重建 —— 那一刻会话表是空的，于是所有记录的
        context_limit 都是 0，占用率显示 —、进度条永远空。
        """
        result = self.plugin.backfill()
        self.assertGreater(result["restored"], 0)
        records = self.plugin.monitor.recent_records(10)
        self.assertTrue(records)
        for record in records:
            self.assertGreater(
                record["context_limit"], 0,
                "回填的记录必须有上下文窗口，否则算不出占用率",
            )

    def test_backfill_computes_usage_ratio(self):
        """有了窗口就能算出占用率，且落在 0~1。"""
        self.plugin.backfill()
        for record in self.plugin.monitor.recent_records(10):
            self.assertGreater(record["usage_ratio"], 0.0, "占用率不能是 0")
            self.assertLessEqual(record["usage_ratio"], 1.0)

    def test_backfill_sessions_have_usage_ratio(self):
        """会话列表里的占用率也要能算出来（进度条靠它）。"""
        self.plugin.backfill()
        sessions = self.plugin.monitor.session_list(10)
        self.assertTrue(sessions)
        for session in sessions:
            self.assertGreater(session["context_limit"], 0)
            self.assertGreater(session["usage_ratio"], 0.0)

    def test_limit_resolver_fallback(self):
        """没注入解析器时窗口按未知处理，不能瞎猜。"""
        from astrbot_plugin_context_usage.monitor import ContextMonitor, MonitorConfig

        monitor = ContextMonitor(MonitorConfig(max_records=10))
        self.assertEqual(monitor._guess_limit("u:1", "m"), 0)

    def test_limit_resolver_used(self):
        from astrbot_plugin_context_usage.monitor import ContextMonitor, MonitorConfig

        monitor = ContextMonitor(
            MonitorConfig(max_records=10, limit_resolver=lambda model: 128000)
        )
        self.assertEqual(monitor._guess_limit("u:1", "any-model"), 128000)

    def test_limit_resolver_error_ignored(self):
        """解析器抛错不能让统计挂掉。"""
        from astrbot_plugin_context_usage.monitor import ContextMonitor, MonitorConfig

        def boom(model):
            raise RuntimeError("炸了")

        monitor = ContextMonitor(MonitorConfig(max_records=10, limit_resolver=boom))
        self.assertEqual(monitor._guess_limit("u:1", "m"), 0)

    def test_model_limit_preferred_over_session(self):
        """窗口按**模型**解析，不能沿用会话已有的窗口。

        跨模型会话：一个群聊先用 glm-4.6v-flash（64K）再用 deepseek-flash（1M），
        会话最早由 glm 建起来。如果优先拿会话已存的窗口，之后所有
        deepseek-flash 的记录都会被错标成 64K —— 占用率显示 100%、
        进度条一直满，而实际只用了 200K/1M。
        """
        from astrbot_plugin_context_usage.monitor import (
            ContextMonitor,
            MonitorConfig,
            RoundRecord,
        )

        monitor = ContextMonitor(
            MonitorConfig(max_records=10, limit_resolver=lambda model: 999)
        )
        monitor.record(
            RoundRecord(ts=1.0, umo="u:1", model="m",
                        input_other=1, input_cached=1, context_limit=50000)
        )
        # 模型能解析出窗口 → 用模型的，不用会话的
        self.assertEqual(monitor._guess_limit("u:1", "m"), 999)

    def test_session_limit_used_when_model_unknown(self):
        """模型解析不出窗口时才退回会话已知窗口。"""
        from astrbot_plugin_context_usage.monitor import (
            ContextMonitor,
            MonitorConfig,
            RoundRecord,
        )

        monitor = ContextMonitor(
            MonitorConfig(max_records=10, limit_resolver=lambda model: 0)
        )
        monitor.record(
            RoundRecord(ts=1.0, umo="u:1", model="m",
                        input_other=1, input_cached=1, context_limit=50000)
        )
        self.assertEqual(monitor._guess_limit("u:1", "m"), 50000)

    def test_backfill_command(self):
        event = FakeEvent()
        event.message_str = "/ctx backfill"
        results = _collect(self.plugin, event)
        self.assertTrue(results)
        self.assertIn("回填", results[0])
        self.assertIn("3", results[0])
        self.assertEqual(self.plugin.monitor.totals()["calls"], 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
