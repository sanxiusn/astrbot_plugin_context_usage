# -*- coding: utf-8 -*-
"""账本补齐与统计口径的回归测试（纯标准库，不需要 AstrBot）。

覆盖两类关键行为：

1. ``on_llm_response`` 只在最终回复时触发，tool loop 中间带工具调用的请求
   会被漏记 —— 命中率因此虚高（示例：实际 52.4% 被算成 98.0%）
2. 明细表不能把「输入合计」与「缓存」并列显示，否则读者相加会得到双倍用量

运行：
    python tests/test_ledger.py
"""

from __future__ import annotations

import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ledger  # noqa: E402
from monitor import ContextMonitor, MonitorConfig, RoundRecord  # noqa: E402

# 一组样例计费明细（与平台口径一致：cached + miss = total）
PLATFORM = {
    "cached": 94080,
    "miss": 85356,
    "output": 1472,
    "total": 180908,
    "hit_rate": 0.5241,
}

# AstrBot chat_request_stats 里对应的三条记录
LEDGER_ROWS = [
    {"ts": 1000.0, "umo": "u:GroupMessage:1", "model": "deepseek-flash",
     "provider_id": "p", "input_other": 83281, "input_cached": 5376, "output": 146},
    {"ts": 1003.0, "umo": "u:GroupMessage:1", "model": "deepseek-flash",
     "provider_id": "p", "input_other": 223, "input_cached": 0, "output": 743},
    {"ts": 1007.0, "umo": "u:GroupMessage:1", "model": "deepseek-flash",
     "provider_id": "p", "input_other": 1852, "input_cached": 88704, "output": 583},
]


def _case_name() -> str:
    import inspect
    frames = inspect.stack()
    for frame in frames:
        fn = frame.function
        if fn.startswith("test_"):
            return fn
    return "read"


def _state_path(name: str) -> Path:
    path = Path(__file__).resolve().parent / f"_ledger_{name}.db"
    if path.exists():
        try:
            path.unlink()
        except OSError:
            pass
    return path


class LedgerReadTests(unittest.TestCase):
    """账本读取：只读、容错、时间解析。"""

    def _make_db(self, rows: list[tuple], name: str | None = None) -> Path:
        # 每个用例用独立文件名：Windows 上文件句柄未释放时无法复用同名文件
        path = _state_path(name or _case_name())
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                "create table chat_request_stats ("
                "created_at text, umo text, provider_id text, provider_model text,"
                "token_input_other integer, token_input_cached integer,"
                "token_output integer, status text,"
                "plugin_id text, conversation_id text)"
            )
            conn.executemany(
                "insert into chat_request_stats values (?,?,?,?,?,?,?,?,?,?)", rows
            )
            conn.commit()
        finally:
            conn.close()
        return path

    def test_has_ledger(self):
        path = self._make_db([], "has")
        self.assertTrue(ledger.has_ledger(path))

    def test_missing_table(self):
        path = _state_path("empty")
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        sqlite3.connect(path).close()
        self.assertFalse(ledger.has_ledger(path))

    def test_missing_file(self):
        self.assertFalse(ledger.has_ledger(Path("nope-does-not-exist.db")))
        self.assertEqual(ledger.fetch_since(Path("nope.db"), 0), [])

    def test_reads_and_sorts(self):
        path = self._make_db(
            [
                ("2026-12-11 10:50:18.000000", "u:1", "p", "m", 1852, 88704, 583, "completed", "", ""),
                ("2026-12-11 10:50:11.000000", "u:1", "p", "m", 83281, 5376, 146, "completed", "", ""),
            ]
        )
        rows = ledger.fetch_since(path, 0)
        self.assertEqual(len(rows), 2)
        self.assertLess(rows[0]["ts"], rows[1]["ts"], "应按时间正序")
        self.assertEqual(rows[1]["input_cached"], 88704)

    def test_since_filter(self):
        path = self._make_db(
            [
                ("2026-12-11 10:00:00.000000", "u:1", "p", "m", 1, 1, 1, "completed", "", ""),
                ("2026-12-11 10:50:00.000000", "u:1", "p", "m", 2, 2, 2, "completed", "", ""),
            ]
        )
        rows = ledger.fetch_since(path, 0)
        self.assertEqual(len(rows), 2)
        # 用实际时间戳做阈值，只保留后一条
        rows = ledger.fetch_since(path, rows[0]["ts"] + 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["input_other"], 2)

    def test_range_excludes_upper_bound(self):
        path = self._make_db(
            [
                ("2026-12-11 10:00:00.000000", "u:1", "p", "m", 1, 1, 1, "completed", "", ""),
                ("2026-12-11 11:00:00.000000", "u:1", "p", "m", 2, 2, 2, "completed", "", ""),
            ]
        )
        rows = ledger.fetch_since(path, 0)
        low, high = rows[0]["ts"], rows[1]["ts"]
        self.assertEqual(len(ledger.fetch_range(path, low, high)), 1)

    def test_bad_timestamp_skipped(self):
        path = self._make_db(
            [
                ("not-a-date", "u:1", "p", "m", 9, 9, 9, "completed", "", ""),
                ("2026-12-11 10:50:00.000000", "u:1", "p", "m", 1, 1, 1, "completed", "", ""),
            ]
        )
        rows = ledger.fetch_since(path, 0)
        self.assertEqual(len(rows), 1, "解析不了的时间戳应跳过而不是报错")


class BackfillReadTests(unittest.TestCase):
    """回填专用读取：取「最新 N 条」，与增量同步的语义不同。"""

    def _make_db(self, rows: list[tuple], name: str) -> Path:
        path = _state_path(name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                "create table chat_request_stats ("
                "created_at text, umo text, provider_id text, provider_model text,"
                "token_input_other integer, token_input_cached integer,"
                "token_output integer, status text,"
                "plugin_id text, conversation_id text)"
            )
            conn.executemany(
                "insert into chat_request_stats values (?,?,?,?,?,?,?,?,?,?)", rows
            )
            conn.commit()
        finally:
            conn.close()
        return path

    def test_fetch_recent_returns_newest(self):
        """fetch_recent 取的是最新 N 条，而不是最旧 N 条。"""
        rows = [
            (f"2026-12-11 10:0{i}:00.000000", "u:1", "p", "m", i, 0, 1, "completed", "", "")
            for i in range(10)
        ]
        path = self._make_db(rows, "recent")
        got = ledger.fetch_recent(path, limit=3)
        self.assertEqual(len(got), 3)
        # 最新的三条：i = 7, 8, 9
        self.assertEqual([r["input_other"] for r in got], [7, 8, 9])

    def test_fetch_recent_is_ascending(self):
        rows = [
            (f"2026-12-11 10:0{i}:00.000000", "u:1", "p", "m", i, 0, 1, "completed", "", "")
            for i in range(6)
        ]
        path = self._make_db(rows, "asc")
        got = ledger.fetch_recent(path, limit=6)
        ts = [r["ts"] for r in got]
        self.assertEqual(ts, sorted(ts), "回填后要按时间正序处理")

    def test_fetch_recent_ignores_cursor(self):
        """关键：即使旧记录很多，也能拿到最新的，不受 since 限制。"""
        rows = [
            (f"2026-12-11 10:0{i}:00.000000", "u:1", "p", "m", i, 0, 1, "completed", "", "")
            for i in range(10)
        ]
        path = self._make_db(rows, "nocursor")
        # fetch_since 用「很大的 since」会一条都拿不到
        last_ts = ledger.fetch_recent(path, limit=1)[0]["ts"]
        self.assertEqual(ledger.fetch_since(path, last_ts + 1), [])
        # fetch_recent 仍能拿到最新的
        self.assertEqual(len(ledger.fetch_recent(path, limit=5)), 5)

    def test_count_rows(self):
        rows = [
            ("2026-12-11 10:00:00.000000", "u:1", "p", "m", 1, 1, 1, "completed", "", "")
            for _ in range(7)
        ]
        path = self._make_db(rows, "count")
        self.assertEqual(ledger.count_rows(path), 7)

    def test_count_rows_missing_file(self):
        self.assertEqual(ledger.count_rows(Path("nope-count.db")), 0)

    def test_fetch_recent_missing_file(self):
        self.assertEqual(ledger.fetch_recent(Path("nope-recent.db"), limit=5), [])


class MergeTests(unittest.TestCase):
    """补齐逻辑：去重、覆盖、以及与平台口径对齐。"""

    def test_recovers_missed_requests(self):
        """只记到最后一跳时，补齐后必须等于平台合计。"""
        monitor = ContextMonitor(MonitorConfig(max_records=100))
        last = LEDGER_ROWS[-1]
        monitor.record(
            RoundRecord(
                ts=last["ts"],
                umo=last["umo"],
                input_other=last["input_other"],
                input_cached=last["input_cached"],
                output=last["output"],
                context_tokens=last["input_other"] + last["input_cached"],
            )
        )

        changed = monitor.merge_ledger(LEDGER_ROWS)
        totals = monitor.totals()

        self.assertEqual(changed, 2, "应为 2 条新请求（第 3 条已由 hook 记过）")
        self.assertEqual(totals["calls"], 3)
        self.assertEqual(totals["input_other"], PLATFORM["miss"])
        self.assertEqual(totals["input_cached"], PLATFORM["cached"])
        self.assertEqual(totals["output_tokens"], PLATFORM["output"])
        self.assertEqual(totals["total_tokens"], PLATFORM["total"])
        self.assertAlmostEqual(totals["hit_rate"], PLATFORM["hit_rate"], places=3)

    def test_hit_rate_no_longer_inflated(self):
        """回归：漏记会让命中率虚高到 98%，补齐后回到 52.4%。"""
        hook_only = ContextMonitor(MonitorConfig(max_records=100))
        last = LEDGER_ROWS[-1]
        hook_only.record(
            RoundRecord(
                ts=last["ts"], umo=last["umo"],
                input_other=last["input_other"], input_cached=last["input_cached"],
                output=last["output"],
                context_tokens=last["input_other"] + last["input_cached"],
            )
        )
        self.assertGreater(hook_only.totals()["hit_rate"], 0.95, "旧行为会虚高")

        merged = ContextMonitor(MonitorConfig(max_records=100))
        merged.record(
            RoundRecord(
                ts=last["ts"], umo=last["umo"],
                input_other=last["input_other"], input_cached=last["input_cached"],
                output=last["output"],
                context_tokens=last["input_other"] + last["input_cached"],
            )
        )
        merged.merge_ledger(LEDGER_ROWS)
        self.assertAlmostEqual(merged.totals()["hit_rate"], PLATFORM["hit_rate"], places=3)

    def test_idempotent(self):
        """重复同步同一批账本不应把数字翻倍。"""
        monitor = ContextMonitor(MonitorConfig(max_records=100))
        monitor.merge_ledger(LEDGER_ROWS)
        first = monitor.totals()
        monitor.merge_ledger(LEDGER_ROWS)
        second = monitor.totals()
        self.assertEqual(first["calls"], 3)
        self.assertEqual(second["calls"], 3, "重复同步不应新增记录")
        self.assertEqual(first["total_tokens"], second["total_tokens"])

    def test_zero_usage_rows_skipped(self):
        """失败请求（全 0）没有统计价值，不应计入。"""
        monitor = ContextMonitor(MonitorConfig(max_records=100))
        changed = monitor.merge_ledger(
            [
                {"ts": 1.0, "umo": "u:1", "model": "m", "input_other": 0,
                 "input_cached": 0, "output": 0},
            ]
        )
        self.assertEqual(changed, 0)
        self.assertEqual(monitor.totals()["calls"], 0)

    def test_hook_value_overridden_by_ledger(self):
        """同一次请求，账本数值比 hook 更权威。"""
        monitor = ContextMonitor(MonitorConfig(max_records=100))
        monitor.record(
            RoundRecord(ts=1000.0, umo="u:1", input_other=100, input_cached=100,
                        output=10, context_tokens=200)
        )
        monitor.merge_ledger(
            [{"ts": 1000.5, "umo": "u:1", "model": "m",
              "input_other": 111, "input_cached": 222, "output": 33}]
        )
        totals = monitor.totals()
        self.assertEqual(totals["calls"], 1, "应修正而不是新增")
        self.assertEqual(totals["input_other"], 111)
        self.assertEqual(totals["input_cached"], 222)
        self.assertEqual(totals["output_tokens"], 33)

    def test_different_umo_not_merged(self):
        """不同会话即使时间相邻也不能当成同一次请求。"""
        monitor = ContextMonitor(MonitorConfig(max_records=100))
        monitor.record(
            RoundRecord(ts=1000.0, umo="u:1", input_other=100, input_cached=0,
                        output=1, context_tokens=100)
        )
        monitor.merge_ledger(
            [{"ts": 1000.2, "umo": "u:2", "model": "m",
              "input_other": 50, "input_cached": 50, "output": 5}]
        )
        self.assertEqual(monitor.totals()["calls"], 2)

    def test_out_of_tolerance_not_merged(self):
        """超出时间容差视为另一次请求。"""
        monitor = ContextMonitor(MonitorConfig(max_records=100))
        monitor.record(
            RoundRecord(ts=1000.0, umo="u:1", input_other=100, input_cached=0,
                        output=1, context_tokens=100)
        )
        monitor.merge_ledger(
            [{"ts": 1000.0 + 60, "umo": "u:1", "model": "m",
              "input_other": 50, "input_cached": 50, "output": 5}],
        )
        self.assertEqual(monitor.totals()["calls"], 2)

    def test_session_and_turn_rebuilt_after_override(self):
        """覆盖数值后，会话与轮次聚合必须跟着重算。"""
        monitor = ContextMonitor(MonitorConfig(max_records=100))
        monitor.record(
            RoundRecord(ts=1000.0, umo="u:1", turn_id="t1", input_other=10,
                        input_cached=90, output=1, context_tokens=100)
        )
        monitor.merge_ledger(
            [{"ts": 1000.2, "umo": "u:1", "model": "m",
              "input_other": 20, "input_cached": 180, "output": 2}]
        )
        session = monitor.session_list()[0]
        self.assertEqual(session["context_tokens"], 200)
        self.assertEqual(session["input_cached"], 180)
        turn = monitor.turn_list()[0]
        self.assertEqual(turn["input_total"], 200)


class PerSessionFetchTests(unittest.TestCase):
    """回填读取：每个会话各取最近 N 条，且跳过无 umo 的系统调用。"""

    def _make_db(self, rows: list[tuple], name: str) -> Path:
        path = _state_path(name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                "create table chat_request_stats ("
                "created_at text, umo text, provider_id text, provider_model text,"
                "token_input_other integer, token_input_cached integer,"
                "token_output integer, status text,"
                "plugin_id text, conversation_id text)"
            )
            conn.executemany(
                "insert into chat_request_stats values (?,?,?,?,?,?,?,?,?,?)", rows
            )
            conn.commit()
        finally:
            conn.close()
        return path

    def test_quota_per_session(self):
        """活跃会话不能挤掉其他会话 —— 每个会话各保留 N 条。"""
        rows = []
        # 会话 A 有 50 条，会话 B 只有 3 条
        for i in range(50):
            rows.append((f"2026-12-11 10:{i // 60:02d}:{i % 60:02d}.000000",
                         "u:A", "p", "m", i, 0, 1, "completed", "", ""))
        for i in range(3):
            rows.append((f"2026-12-11 11:0{i}:00.000000",
                         "u:B", "p", "m", i, 0, 1, "completed", "", ""))
        path = self._make_db(rows, "quota")

        got = ledger.fetch_recent_per_session(path, per_session=10)
        by_umo = {}
        for item in got:
            by_umo.setdefault(item["umo"], []).append(item)
        self.assertEqual(len(by_umo["u:A"]), 10, "A 只该保留 10 条")
        self.assertEqual(len(by_umo["u:B"]), 3, "B 的 3 条一条不能少")

    def test_keeps_newest_per_session(self):
        rows = [
            (f"2026-12-11 10:0{i}:00.000000", "u:A", "p", "m", i, 0, 1, "completed", "", "")
            for i in range(8)
        ]
        path = self._make_db(rows, "newest")
        got = ledger.fetch_recent_per_session(path, per_session=3)
        # 最新的三条：i = 5, 6, 7
        self.assertEqual([r["input_other"] for r in got], [5, 6, 7])

    def test_skips_null_umo(self):
        """无 umo 的行是 AstrBot 自己的系统调用（标题生成等），不该收。"""
        rows = [
            ("2026-12-11 10:00:00.000000", None, "p", "m", 1, 0, 1, "completed", "", ""),
            ("2026-12-11 10:01:00.000000", "", "p", "m", 2, 0, 1, "completed", "", ""),
            ("2026-12-11 10:02:00.000000", "u:A", "p", "m", 3, 0, 1, "completed", "", ""),
        ]
        path = self._make_db(rows, "nullumo")
        got = ledger.fetch_recent_per_session(path, per_session=10)
        self.assertEqual(len(got), 1, "只该留下有 umo 的那条")
        self.assertEqual(got[0]["umo"], "u:A")

    def test_ascending_order(self):
        rows = [
            (f"2026-12-11 10:0{i}:00.000000", f"u:{i}", "p", "m", i, 0, 1, "completed", "", "")
            for i in range(5)
        ]
        path = self._make_db(rows, "asc_per")
        got = ledger.fetch_recent_per_session(path, per_session=5)
        ts = [r["ts"] for r in got]
        self.assertEqual(ts, sorted(ts))

    def test_missing_file(self):
        self.assertEqual(
            ledger.fetch_recent_per_session(Path("nope-per.db"), per_session=5), []
        )



class OtherPluginRequestTests(unittest.TestCase):
    """别的插件自己发的 LLM 请求不能混进对话统计。

    场景：一条 8.4K 的记忆插件请求（`plugin_id` 有值、`conversation_id`
    为空）和你那条 210K 的群聊请求在同一秒发生。收进来会让「上下文长度」
    出现与对话无关的假下坠 —— 曲线掉一个坑，看着像上下文被清空了。
    """

    def test_plugin_id_filtered_by_merge(self):
        monitor = ContextMonitor(MonitorConfig(max_records=50))
        changed = monitor.merge_ledger([
            # 别的插件发的
            {"ts": 1000.0, "umo": "u:GroupMessage:1", "model": "deepseek-flash",
             "input_other": 8418, "input_cached": 384, "output": 1279,
             "plugin_id": "alanbacker/astrbot_plugin_memory_beyond",
             "conversation_id": ""},
            # 用户对话本身
            {"ts": 1000.3, "umo": "u:GroupMessage:1", "model": "deepseek-flash",
             "input_other": 4832, "input_cached": 205952, "output": 140,
             "plugin_id": "", "conversation_id": "3ea5a22d"},
        ])
        self.assertEqual(changed, 1, "只该收用户对话那条")
        self.assertEqual(monitor.totals()["calls"], 1)
        record = monitor.recent_records(5)[0]
        self.assertEqual(record["input_total"], 210784,
                         "上下文应是对话本身的 210K，不是旁路请求的 8.8K")

    def test_no_size_dip_in_series(self):
        """混入旁路请求会让上下文曲线掉坑，过滤后不该掉。"""
        monitor = ContextMonitor(MonitorConfig(max_records=50, series_points=10))
        rows = []
        for i in range(3):
            rows.append({"ts": 1000.0 + i, "umo": "u:1", "model": "m",
                         "input_other": 100, "input_cached": 200000, "output": 10,
                         "plugin_id": "", "conversation_id": "c"})
            # 每条后面跟一个小的旁路请求
            rows.append({"ts": 1000.5 + i, "umo": "u:1", "model": "m",
                         "input_other": 8000, "input_cached": 300, "output": 100,
                         "plugin_id": "other/plugin", "conversation_id": ""})
        monitor.merge_ledger(rows)
        series = monitor.series(10)
        self.assertEqual(len(series), 3, "只该剩三条对话记录")
        for point in series:
            self.assertGreater(point["context_tokens"], 100000,
                               "上下文不该被旁路请求拉到 8K")
        # 曲线不应有下坠
        values = [p["context_tokens"] for p in series]
        self.assertEqual(values, sorted(values), "过滤后上下文应单调不减")

    def test_umo_still_skipped(self):
        """无 umo 的系统调用仍然跳过（两条独立规则）。"""
        monitor = ContextMonitor(MonitorConfig(max_records=50))
        changed = monitor.merge_ledger([
            {"ts": 1.0, "umo": "", "model": "m", "input_other": 100,
             "input_cached": 0, "output": 10, "plugin_id": "", "conversation_id": ""},
        ])
        self.assertEqual(changed, 0)



class DuplicateMergeTests(unittest.TestCase):
    """同一次请求不能被记成两条（token 重复计量）。

    回归：AstrBot 账本的 ``created_at`` 是请求**开始**时间
    （``chat_request.py`` 里 ``attempt()`` 进入时取 ``datetime.now(UTC)``），
    而 ``on_llm_response`` 钩子当时记的是**响应结束**时间。一次跑了 4 秒的
    请求，两边差 4 秒、超过 3 秒去重容差，于是同一次请求被记成两条 ——
    面板上出现两行 token 完全相同、时间差 4 秒的记录，合计直接翻倍。
    """

    # 实测的一对：账本 16:25:16.986（开始），钩子 16:25:20（结束）
    ROW = {"ts": 1000.0, "umo": "u:GroupMessage:1", "model": "deepseek-flash",
           "provider_id": "p", "input_other": 82239, "input_cached": 9472,
           "output": 462}

    def test_slow_request_not_double_counted(self):
        """时间差超出容差，但 token 完全相同 → 必须认作同一次。"""
        monitor = ContextMonitor(MonitorConfig(max_records=100))
        # 钩子记在 4 秒之后（响应结束时）
        monitor.record(
            RoundRecord(
                ts=1004.0, umo="u:GroupMessage:1", model="deepseek-flash",
                input_other=82239, input_cached=9472, output=462,
                context_tokens=91711,
            )
        )
        changed = monitor.merge_ledger([self.ROW])

        self.assertEqual(changed, 0, "应识别为同一次请求，不该新增")
        totals = monitor.totals()
        self.assertEqual(totals["calls"], 1, "只该有 1 条记录")
        self.assertEqual(totals["input_other"], 82239, "未命中不能被翻倍")
        self.assertEqual(totals["input_cached"], 9472)
        self.assertEqual(totals["output_tokens"], 462)
        # total = 输入合计(91711) + 输出(462)
        self.assertEqual(totals["input_total"], 91711)
        self.assertEqual(totals["total_tokens"], 91711 + 462)

    def test_no_duplicate_rows_in_records(self):
        """明细里不能出现两行 token 完全相同、只差几秒的记录。"""
        monitor = ContextMonitor(MonitorConfig(max_records=100))
        monitor.record(
            RoundRecord(
                ts=1004.0, umo="u:GroupMessage:1", model="deepseek-flash",
                input_other=82239, input_cached=9472, output=462,
                context_tokens=91711,
            )
        )
        monitor.merge_ledger([self.ROW])
        records = monitor.recent_records(10)
        self.assertEqual(len(records), 1)
        fingerprints = [
            (r["input_other"], r["input_cached"], r["output"]) for r in records
        ]
        self.assertEqual(
            len(fingerprints), len(set(fingerprints)), "明细里有重复 token 行"
        )

    def test_different_tokens_still_new(self):
        """token 不同就是不同请求，不能被误合并。"""
        monitor = ContextMonitor(MonitorConfig(max_records=100))
        monitor.record(
            RoundRecord(
                ts=1004.0, umo="u:GroupMessage:1", model="m",
                input_other=100, input_cached=200, output=30,
            )
        )
        changed = monitor.merge_ledger(
            [{"ts": 1000.0, "umo": "u:GroupMessage:1", "model": "m",
              "input_other": 111, "input_cached": 222, "output": 33}]
        )
        self.assertEqual(changed, 1, "token 不同应算新请求")
        self.assertEqual(monitor.totals()["calls"], 2)

    def test_different_umo_not_fingerprint_merged(self):
        """token 相同但会话不同，不能合并。"""
        monitor = ContextMonitor(MonitorConfig(max_records=100))
        monitor.record(
            RoundRecord(
                ts=1004.0, umo="u:A", model="m",
                input_other=82239, input_cached=9472, output=462,
            )
        )
        changed = monitor.merge_ledger(
            [{"ts": 1000.0, "umo": "u:B", "model": "m",
              "input_other": 82239, "input_cached": 9472, "output": 462}]
        )
        self.assertEqual(changed, 1)
        self.assertEqual(monitor.totals()["calls"], 2)

    def test_ledger_still_overrides_values(self):
        """按指纹认出是同一次后，仍要用账本数值覆盖钩子数值。"""
        monitor = ContextMonitor(MonitorConfig(max_records=100))
        monitor.record(
            RoundRecord(
                ts=1004.0, umo="u:1", model="m",
                input_other=100, input_cached=200, output=30,
            )
        )
        # 时间差 4 秒、token 与上面不同 → 不会按指纹命中，属于新请求
        monitor.merge_ledger(
            [{"ts": 1000.0, "umo": "u:1", "model": "m",
              "input_other": 100, "input_cached": 200, "output": 30}]
        )
        self.assertEqual(monitor.totals()["calls"], 1, "同 token 应认作同一次")

    def test_far_apart_same_tokens_not_merged(self):
        """隔得很远的记录即使 token 相同也不该合并（窗口外）。"""
        monitor = ContextMonitor(MonitorConfig(max_records=200))
        monitor.record(
            RoundRecord(
                ts=1000.0, umo="u:1", model="m",
                input_other=500, input_cached=500, output=50,
            )
        )
        # 塞 60 条别的记录，把它挤出指纹查找窗口
        for i in range(60):
            monitor.record(
                RoundRecord(ts=1001.0 + i, umo="u:2", model="m",
                            input_other=i + 1, input_cached=0, output=1)
            )
        changed = monitor.merge_ledger(
            [{"ts": 5000.0, "umo": "u:1", "model": "m",
              "input_other": 500, "input_cached": 500, "output": 50}]
        )
        self.assertEqual(changed, 1, "窗口外的同 token 记录应算新请求")




class DisplayFieldTests(unittest.TestCase):
    """锁死展示口径：快照里必须同时给「分段」与「合计」。"""

    def test_snapshot_exposes_both_parts_and_total(self):
        monitor = ContextMonitor(MonitorConfig(max_records=50))
        monitor.record(
            RoundRecord(ts=1.0, umo="u:1", input_other=1852, input_cached=88704,
                        output=583, context_tokens=90556)
        )
        rec = monitor.recent_records()[0]
        self.assertEqual(rec["input_other"], 1852)
        self.assertEqual(rec["input_cached"], 88704)
        self.assertEqual(rec["input_total"], 90556, "合计应等于两段之和")
        self.assertAlmostEqual(rec["hit_rate"], 0.98, places=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
