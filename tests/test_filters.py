# -*- coding: utf-8 -*-
"""会话 / 模型双筛选的回归测试（纯标准库，不需要 AstrBot）。

这里的用例锁定「只看某个模型」这一功能的统计口径：

- 按模型筛选后，命中率必须是该模型范围内的加权值，不是全局值
- 会话筛选与模型筛选同时生效时取交集，不是其中一个覆盖另一个
- 模型列表（overview.models）**不随筛选收窄**，否则选中一个模型后
  下拉框里只剩它自己，想换一个就得先清除
- 模型名缺失时用 provider_id 顶上，保证下拉框与记录取值一致

运行：
    python tests/test_filters.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from monitor import ContextMonitor, MonitorConfig, RoundRecord  # noqa: E402
import payloads  # noqa: E402

UMO_A = "aiocqhttp:GroupMessage:AAA"
UMO_B = "aiocqhttp:FriendMessage:BBB"


def _monitor() -> ContextMonitor:
    """两个会话、两个模型、跨三轮的混合数据。"""
    monitor = ContextMonitor(MonitorConfig(max_records=200, series_points=50))
    rows = [
        # (ts, umo, 模型, 未命中, 命中, 输出, 轮次)
        (1000.0, UMO_A, "deepseek-flash", 100, 900, 10, "t1"),
        (1001.0, UMO_A, "deepseek-flash", 200, 800, 20, "t1"),
        (1002.0, UMO_A, "qwen-max", 400, 600, 30, "t2"),
        (1003.0, UMO_B, "deepseek-flash", 800, 200, 40, "t3"),
        (1004.0, UMO_B, "qwen-max", 1000, 0, 50, "t3"),
    ]
    for ts, umo, model, other, cached, output, turn in rows:
        monitor.record(
            RoundRecord(
                ts=ts,
                umo=umo,
                turn_id=f"{umo}#{turn}",
                provider_id=f"{model}-provider",
                model=model,
                input_other=other,
                input_cached=cached,
                output=output,
                context_tokens=other + cached,
                context_limit=100000,
            )
        )
    return monitor


class ModelListTests(unittest.TestCase):
    """模型维度聚合。"""

    def test_lists_every_model_once(self):
        models = _monitor().model_list()
        keys = [item["key"] for item in models]
        self.assertEqual(sorted(keys), ["deepseek-flash", "qwen-max"])

    def test_aggregates_are_summed(self):
        models = {m["key"]: m for m in _monitor().model_list()}
        flash = models["deepseek-flash"]
        # 未命中 100+200+800 = 1100，命中 900+800+200 = 1900
        self.assertEqual(flash["input_other"], 1100)
        self.assertEqual(flash["input_cached"], 1900)
        self.assertEqual(flash["input_total"], 3000)
        self.assertEqual(flash["output_tokens"], 70)
        self.assertEqual(flash["calls"], 3)
        self.assertEqual(flash["sessions"], 2)
        self.assertAlmostEqual(flash["hit_rate"], 1900 / 3000, places=4)

    def test_turns_counted_per_model(self):
        models = {m["key"]: m for m in _monitor().model_list()}
        # deepseek-flash 落在 t1（UMO_A）和 t3（UMO_B）两轮里
        self.assertEqual(models["deepseek-flash"]["turns"], 2)
        self.assertEqual(models["qwen-max"]["turns"], 2)

    def test_sorted_by_total_tokens(self):
        models = _monitor().model_list()
        values = [item["total_tokens"] for item in models]
        self.assertEqual(values, sorted(values, reverse=True))

    def test_limit_applied(self):
        self.assertEqual(len(_monitor().model_list(1)), 1)

    def test_limit_never_zero(self):
        self.assertGreaterEqual(len(_monitor().model_list(0)), 1)

    def test_empty_monitor(self):
        self.assertEqual(ContextMonitor().model_list(), [])

    def test_falls_back_to_provider_id(self):
        """模型名为空时用 provider_id，否则下拉框会出现空串选项。"""
        monitor = ContextMonitor(MonitorConfig(max_records=10))
        monitor.record(
            RoundRecord(
                ts=1.0,
                umo=UMO_A,
                provider_id="openai-compatible",
                model="",
                input_other=10,
                input_cached=90,
            )
        )
        models = monitor.model_list()
        self.assertEqual(len(models), 1)
        self.assertEqual(models[0]["key"], "openai-compatible")


class ModelFilterTests(unittest.TestCase):
    """按模型筛选后各接口的口径。"""

    def test_totals_scoped_to_model(self):
        totals = _monitor().totals(model="qwen-max")
        # 未命中 400+1000 = 1400，命中 600+0 = 600
        self.assertEqual(totals["calls"], 2)
        self.assertEqual(totals["input_other"], 1400)
        self.assertEqual(totals["input_cached"], 600)
        self.assertEqual(totals["input_total"], 2000)
        self.assertAlmostEqual(totals["hit_rate"], 0.3, places=4)

    def test_totals_unfiltered_unchanged(self):
        monitor = _monitor()
        self.assertEqual(monitor.totals()["calls"], 5)
        self.assertEqual(monitor.totals()["input_total"], 5000)

    def test_hit_rate_differs_from_global(self):
        """筛选后的命中率必须重算，不能直接返回全局值。"""
        monitor = _monitor()
        glob = monitor.totals()["hit_rate"]
        flash = monitor.totals(model="deepseek-flash")["hit_rate"]
        self.assertNotAlmostEqual(glob, flash, places=3)
        self.assertAlmostEqual(flash, 1900 / 3000, places=4)

    def test_records_scoped_to_model(self):
        records = _monitor().recent_records(100, None, "qwen-max")
        self.assertEqual(len(records), 2)
        for item in records:
            self.assertEqual(item["model"], "qwen-max")

    def test_series_scoped_to_model(self):
        series = _monitor().series(None, None, "deepseek-flash")
        self.assertEqual(len(series), 3)
        for point in series:
            self.assertEqual(point["model"], "deepseek-flash")
        self.assertTrue(all("estimated" in p for p in series), "折线点要带估算标记")

    def test_sessions_scoped_to_model(self):
        sessions = _monitor().session_list(100, None, "qwen-max")
        self.assertEqual(len(sessions), 2)
        for item in sessions:
            self.assertEqual(item["model"], "qwen-max")
            self.assertEqual(item["calls"], 1)

    def test_turns_scoped_to_model(self):
        turns = _monitor().turn_list(50, None, "deepseek-flash")
        self.assertEqual(len(turns), 2)
        # UMO_A 的 t1 有两跳（各 1000 输入），UMO_B 的 t3 只有一跳（1000 输入），
        # 且 t3 里那条 qwen-max 记录不属于本次筛选
        by_umo = {item["umo"]: item for item in turns}
        self.assertEqual(by_umo[UMO_A]["calls"], 2)
        self.assertEqual(by_umo[UMO_A]["input_total"], 2000)
        self.assertEqual(by_umo[UMO_B]["calls"], 1)
        self.assertEqual(by_umo[UMO_B]["input_total"], 1000)

    def test_unknown_model_returns_empty(self):
        monitor = _monitor()
        self.assertEqual(monitor.totals(model="no-such-model")["calls"], 0)
        self.assertEqual(monitor.recent_records(100, None, "no-such-model"), [])
        self.assertEqual(monitor.session_list(100, None, "no-such-model"), [])


class CombinedFilterTests(unittest.TestCase):
    """会话 + 模型同时筛选取交集。"""

    def test_intersection(self):
        totals = _monitor().totals(UMO_A, "deepseek-flash")
        self.assertEqual(totals["calls"], 2)
        self.assertEqual(totals["input_other"], 300)
        self.assertEqual(totals["input_cached"], 1700)
        self.assertAlmostEqual(totals["hit_rate"], 1700 / 2000, places=4)

    def test_intersection_narrower_than_either(self):
        monitor = _monitor()
        both = monitor.totals(UMO_A, "deepseek-flash")["calls"]
        by_umo = monitor.totals(UMO_A)["calls"]
        by_model = monitor.totals(model="deepseek-flash")["calls"]
        self.assertLess(both, by_umo)
        self.assertLess(both, by_model)

    def test_session_detail_with_model(self):
        detail = _monitor().session_detail(UMO_A, 60, "qwen-max")
        self.assertIsNotNone(detail["session"])
        self.assertEqual(detail["session"]["calls"], 1)
        self.assertEqual(detail["session"]["model"], "qwen-max")
        self.assertEqual(len(detail["records"]), 1)

    def test_empty_because_of_combination(self):
        """会话 B 没有 qwen-max 的调用时…实际有；换 UMO_A + 不存在的模型。"""
        detail = _monitor().session_detail(UMO_A, 60, "no-such-model")
        self.assertIsNone(detail["session"])
        self.assertEqual(detail["records"], [])


class SnapshotFilterTests(unittest.TestCase):
    """首屏快照的筛选行为。"""

    def test_models_list_not_narrowed(self):
        """关键：选中模型后，模型下拉框仍要能看到别的模型。"""
        snap = _monitor().snapshot(model="qwen-max")
        keys = [item["key"] for item in snap["models"]]
        self.assertIn("deepseek-flash", keys, "模型列表不能被筛选收窄")
        self.assertIn("qwen-max", keys)
        self.assertEqual(len(keys), 2)

    def test_session_options_not_narrowed(self):
        """回归：选中会话后，会话下拉框仍要能看到别的会话。

        `sessions` 是筛选后的聚合结果（表格用），`session_options` 是
        下拉框数据源，必须全量。混用会导致选中一项后列表只剩它自己，
        想换另一项必须先点「全部会话」——这是真实发生过的缺陷。
        """
        snap = _monitor().snapshot(umo=UMO_A)
        # 聚合结果被筛过
        self.assertEqual(len(snap["sessions"]), 1)
        self.assertEqual(snap["sessions"][0]["umo"], UMO_A)
        # 但下拉框数据源是全量
        options = [item["umo"] for item in snap["session_options"]]
        self.assertEqual(len(options), 2, "会话选项不能被筛选收窄")
        self.assertIn(UMO_B, options)

    def test_session_options_full_when_unfiltered(self):
        snap = _monitor().snapshot()
        self.assertEqual(len(snap["session_options"]), 2)

    def test_session_options_stay_full_with_combined_filter(self):
        snap = _monitor().snapshot(umo=UMO_A, model="qwen-max")
        self.assertEqual(len(snap["sessions"]), 1)
        self.assertEqual(len(snap["session_options"]), 2, "两个筛选一起也不能收窄选项")

    def test_models_list_stays_full_with_combined_filter(self):
        snap = _monitor().snapshot(umo=UMO_A, model="qwen-max")
        self.assertEqual(len(snap["models"]), 2)

    def test_filter_echoed(self):
        snap = _monitor().snapshot(umo=UMO_A, model="deepseek-flash")
        self.assertEqual(snap["filter"], {"umo": UMO_A, "model": "deepseek-flash"})

    def test_filter_empty_when_unfiltered(self):
        snap = _monitor().snapshot()
        self.assertEqual(snap["filter"], {"umo": "", "model": ""})

    def test_selected_model_present(self):
        snap = _monitor().snapshot(model="qwen-max")
        self.assertIsNotNone(snap["selected_model"])
        self.assertEqual(snap["selected_model"]["calls"], 2)

    def test_selected_model_none_when_unfiltered(self):
        self.assertIsNone(_monitor().snapshot()["selected_model"])

    def test_selected_session_present(self):
        snap = _monitor().snapshot(umo=UMO_A)
        self.assertIsNotNone(snap["selected_session"])
        self.assertEqual(snap["selected_session"]["umo"], UMO_A)

    def test_selected_session_none_when_unfiltered(self):
        self.assertIsNone(_monitor().snapshot()["selected_session"])

    def test_all_sections_follow_filter(self):
        snap = _monitor().snapshot(umo=UMO_B, model="qwen-max")
        self.assertEqual(snap["totals"]["calls"], 1)
        for item in snap["records"]:
            self.assertEqual(item["umo"], UMO_B)
            self.assertEqual(item["model"], "qwen-max")
        for item in snap["sessions"]:
            self.assertEqual(item["umo"], UMO_B)
        for point in snap["series"]:
            self.assertEqual(point["model"], "qwen-max")


class NoCacheModelTests(unittest.TestCase):
    """「结构上不做缓存」的模型不应污染命中率。

    典型场景：`glm-4.6v-flash` 是免费模型，用来描述图片，故意不开缓存，
    命中率恒为 0 —— 那是设计如此，不是故障。如果不处理，它的 0% 会在
    折线图上每 12 个点扎一根针、在明细表里标一片红，把真正的低命中盖掉。
    """

    FREE = "glm-4.6v-flash"

    def _monitor(self) -> ContextMonitor:
        monitor = ContextMonitor(
            MonitorConfig(max_records=200, series_points=50, no_cache_models=(self.FREE,))
        )
        # 正常模型：命中 90%
        monitor.record(
            RoundRecord(
                ts=1000.0, umo=UMO_A, turn_id="t1", model="deepseek-flash",
                provider_id="p", input_other=100, input_cached=900, output=10,
            )
        )
        # 免费模型：恒 0%
        for i in range(3):
            monitor.record(
                RoundRecord(
                    ts=1001.0 + i, umo=UMO_A, turn_id=f"t{2 + i}", model=self.FREE,
                    provider_id="p", input_other=2000, input_cached=0, output=50,
                )
            )
        return monitor

    def test_marked_as_no_cache(self):
        records = self._monitor().recent_records(10)
        flags = {r["model"]: r["no_cache"] for r in records}
        self.assertTrue(flags[self.FREE])
        self.assertFalse(flags["deepseek-flash"])

    def test_hit_rate_not_dragged_down(self):
        """命中率应等于正常模型的 90%，不被免费模型的 0% 拉低。"""
        totals = self._monitor().totals()
        self.assertAlmostEqual(totals["hit_rate"], 0.9, places=4)
        # 如果没排除，会是 900 / (1000 + 6000) = 12.9%
        naive = 900 / 7000
        self.assertNotAlmostEqual(totals["hit_rate"], naive, places=2)

    def test_tokens_still_counted(self):
        """命中率排除它们，但用量合计必须照常计入。"""
        totals = self._monitor().totals()
        self.assertEqual(totals["calls"], 4)
        self.assertEqual(totals["input_total"], 7000)
        self.assertEqual(totals["no_cache_calls"], 3)
        self.assertEqual(totals["no_cache_input"], 6000)

    def test_recent_hit_rate_ignores_them(self):
        self.assertAlmostEqual(self._monitor().recent_hit_rate(20), 0.9, places=4)

    def test_session_hit_rate_clean(self):
        session = self._monitor().session_list()[0]
        self.assertAlmostEqual(session["hit_rate"], 0.9, places=4)
        self.assertEqual(session["calls"], 4, "调用次数仍要算上免费模型")
        self.assertEqual(session["no_cache_calls"], 3)

    def test_turn_hit_rate_clean(self):
        turns = {t["turn_id"]: t for t in self._monitor().turn_list(20)}
        self.assertAlmostEqual(turns["t1"]["hit_rate"], 0.9, places=4)
        # 纯免费模型那一轮没有可缓存调用 → 0，但会带 no_cache 标记
        self.assertEqual(turns["t2"]["no_cache_calls"], 1)

    def test_series_flags_for_rendering(self):
        points = self._monitor().series()
        for point in points:
            self.assertIn("no_cache", point)
        free_points = [p for p in points if p["model"] == self.FREE]
        self.assertTrue(free_points)
        self.assertTrue(all(p["no_cache"] for p in free_points))

    def test_model_list_flags(self):
        models = {m["key"]: m for m in self._monitor().model_list()}
        self.assertTrue(models[self.FREE]["no_cache"])
        self.assertFalse(models["deepseek-flash"]["no_cache"])

    def test_filtered_totals_also_clean(self):
        monitor = self._monitor()
        self.assertAlmostEqual(monitor.totals(UMO_A, "deepseek-flash")["hit_rate"], 0.9, places=4)
        # 只看免费模型：没有可缓存调用，命中率 0 但不会误导（有 no_cache 标记）
        only_free = monitor.totals(model=self.FREE)
        self.assertEqual(only_free["hit_rate"], 0.0)
        self.assertEqual(only_free["no_cache_calls"], 3)

    def test_partial_match_works(self):
        """配置里写片段就能匹配到完整模型名。"""
        monitor = ContextMonitor(
            MonitorConfig(max_records=10, no_cache_models=("4.6v",))
        )
        monitor.record(
            RoundRecord(ts=1.0, umo=UMO_A, model="glm-4.6v-flash",
                        input_other=100, input_cached=0)
        )
        self.assertTrue(monitor.recent_records(1)[0]["no_cache"])

    def test_case_insensitive(self):
        monitor = ContextMonitor(
            MonitorConfig(max_records=10, no_cache_models=("GLM-4.6V-FLASH",))
        )
        monitor.record(
            RoundRecord(ts=1.0, umo=UMO_A, model="glm-4.6v-flash",
                        input_other=100, input_cached=0)
        )
        self.assertTrue(monitor.recent_records(1)[0]["no_cache"])

    def test_empty_config_changes_nothing(self):
        """没配 no_cache_models 时行为与之前完全一致。"""
        monitor = ContextMonitor(MonitorConfig(max_records=10))
        monitor.record(
            RoundRecord(ts=1.0, umo=UMO_A, model="glm-4.6v-flash",
                        input_other=100, input_cached=0)
        )
        record = monitor.recent_records(1)[0]
        self.assertFalse(record["no_cache"])
        self.assertEqual(monitor.totals()["hit_rate"], 0.0)


class EmptyUmoTests(unittest.TestCase):
    """空 umo 不能被改写成 "unknown"。

    回归：聚合时把空 umo 映射成字符串 "unknown"，但筛选是拿这个字符串
    去比对记录里的空串，永远匹配不上 —— 面板上会多出一个点开是空的
    「unknown」选项。这类记录来自 provider 没上报会话标识的请求。
    """

    def _monitor(self) -> ContextMonitor:
        monitor = ContextMonitor(MonitorConfig(max_records=50))
        monitor.record(
            RoundRecord(ts=1.0, umo="", turn_id="t1", model="m1",
                        input_other=100, input_cached=900, output=10)
        )
        monitor.record(
            RoundRecord(ts=2.0, umo=UMO_A, turn_id="t2", model="m1",
                        input_other=50, input_cached=50, output=5)
        )
        return monitor

    def test_empty_umo_kept_verbatim(self):
        rows = self._monitor().session_list(10)
        umos = [item["umo"] for item in rows]
        self.assertIn("", umos, "空 umo 要原样保留")
        self.assertNotIn("unknown", umos, "不能凭空造出 unknown")

    def test_empty_umo_is_selectable(self):
        """关键：选中空 umo 必须能筛出记录，而不是空表。"""
        monitor = self._monitor()
        detail = monitor.session_detail("", 10)
        self.assertIsNotNone(detail["session"])
        self.assertEqual(detail["session"]["calls"], 1)
        self.assertEqual(len(detail["records"]), 1)

    def test_empty_umo_snapshot_filter(self):
        """snapshot 传空串也必须真的筛，不能退化成「不筛」。"""
        snap = self._monitor().snapshot(umo="")
        self.assertEqual(snap["totals"]["calls"], 1, "空串是有效筛选，只该命中空 umo 那条")
        self.assertIsNotNone(snap["selected_session"], "空串筛选也要给出选中会话")
        self.assertEqual(snap["selected_session"]["umo"], "")

    def test_none_means_no_filter(self):
        snap = self._monitor().snapshot()
        self.assertEqual(snap["totals"]["calls"], 2, "None 才是不筛")
        self.assertIsNone(snap["selected_session"])

    def test_unknown_string_matches_nothing(self):
        """回归：旧行为用 "unknown" 当 key，筛出来是空的。"""
        monitor = self._monitor()
        detail = monitor.session_detail("unknown", 10)
        self.assertIsNone(detail["session"])
        self.assertEqual(detail["records"], [])

    def test_empty_umo_in_series(self):
        series = self._monitor().series()
        self.assertEqual(len(series), 2)


class SeriesByTurnTests(unittest.TestCase):
    """按轮次聚合的折线：一轮一个点，加权命中率。"""

    def _monitor(self) -> ContextMonitor:
        monitor = ContextMonitor(MonitorConfig(max_records=200, series_points=50))
        # 第 1 轮：两次调用，一小一大（模拟 tool loop 里调工具那一步）
        monitor.record(
            RoundRecord(ts=1000.0, umo=UMO_A, turn_id="t1", model="m1",
                        input_other=100, input_cached=0, output=10,
                        context_tokens=100, context_limit=100000)
        )
        monitor.record(
            RoundRecord(ts=1005.0, umo=UMO_A, turn_id="t1", model="m1",
                        input_other=100, input_cached=900, output=20,
                        context_tokens=1000, context_limit=100000)
        )
        # 第 2 轮：一次调用，命中 50%
        monitor.record(
            RoundRecord(ts=1010.0, umo=UMO_B, turn_id="t2", model="m1",
                        input_other=500, input_cached=500, output=30,
                        context_tokens=1000, context_limit=100000)
        )
        return monitor

    def test_one_point_per_turn(self):
        points = self._monitor().series_by_turn()
        self.assertEqual(len(points), 2, "两轮应该只有两个点")
        self.assertEqual([p["turn_id"] for p in points], ["t1", "t2"])

    def test_turn_hit_rate_is_weighted(self):
        """关键：按 token 加权，不是各次命中率求平均。

        t1：命中 900 / 输入 1100 = 81.8%
        若错误地按调用平均会是 (0% + 90%) / 2 = 45%
        """
        points = {p["turn_id"]: p for p in self._monitor().series_by_turn()}
        self.assertAlmostEqual(points["t1"]["hit_rate"], 900 / 1100, places=3)
        self.assertNotAlmostEqual(points["t1"]["hit_rate"], 0.45, places=2)

    def test_turn_aggregates_calls(self):
        points = {p["turn_id"]: p for p in self._monitor().series_by_turn()}
        self.assertEqual(points["t1"]["calls"], 2)
        self.assertEqual(points["t2"]["calls"], 1)
        self.assertEqual(points["t1"]["output"], 30)

    def test_turn_ts_is_latest(self):
        """一轮的时间取最后一次调用，曲线才落在轮末。"""
        points = {p["turn_id"]: p for p in self._monitor().series_by_turn()}
        self.assertEqual(points["t1"]["ts"], 1005.0)

    def test_turn_context_is_max(self):
        points = {p["turn_id"]: p for p in self._monitor().series_by_turn()}
        self.assertEqual(points["t1"]["context_tokens"], 1000)

    def test_fewer_points_than_calls(self):
        """这就是用户要的效果：点变少，噪声被摊平。"""
        monitor = self._monitor()
        self.assertEqual(len(monitor.series()), 3, "调用级：3 个点")
        self.assertEqual(len(monitor.series_by_turn()), 2, "轮次级：2 个点")

    def test_all_no_cache_turn_marked(self):
        monitor = ContextMonitor(
            MonitorConfig(max_records=10, no_cache_models=("free",))
        )
        monitor.record(
            RoundRecord(ts=1.0, umo=UMO_A, turn_id="t1", model="free",
                        input_other=100, input_cached=0)
        )
        point = monitor.series_by_turn()[0]
        self.assertTrue(point["no_cache"], "整轮都是不缓存模型，这个点不该画成 0%")

    def test_mixed_turn_uses_cacheable_only(self):
        """一轮里混了不缓存模型：命中率只按可缓存的算。"""
        monitor = ContextMonitor(
            MonitorConfig(max_records=10, no_cache_models=("free",))
        )
        monitor.record(
            RoundRecord(ts=1.0, umo=UMO_A, turn_id="t1", model="normal",
                        input_other=100, input_cached=900)
        )
        monitor.record(
            RoundRecord(ts=2.0, umo=UMO_A, turn_id="t1", model="free",
                        input_other=5000, input_cached=0)
        )
        point = monitor.series_by_turn()[0]
        self.assertAlmostEqual(point["hit_rate"], 0.9, places=4)
        self.assertFalse(point["no_cache"])

    def test_filter_applied(self):
        points = self._monitor().series_by_turn(None, umo=UMO_A)
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0]["turn_id"], "t1")

    def test_turn_point_carries_usage_ratio(self):
        """轮次点必须自带窗口占比。

        为什么重要：「全部会话」模式下各会话窗口不同（1M 的群聊和 64K 的
        视觉模型会话混在一起），绝对 token 画在同一根轴上只反映「谁的窗口
        大」。前端在这个模式下改用占比，所以后端必须把占比算好给出去 ——
        缺了它前端只能自己拿 context_limit 除，很容易除出 0。
        """
        points = {p["turn_id"]: p for p in self._monitor().series_by_turn()}
        self.assertEqual(points["t1"]["context_limit"], 100000)
        self.assertAlmostEqual(points["t1"]["usage_ratio"], 0.01, places=4)

    def test_series_call_point_carries_usage_ratio(self):
        """调用级折线同样要带占比，且按各自的窗口算。"""
        monitor = ContextMonitor(MonitorConfig(max_records=10))
        monitor.record(
            RoundRecord(ts=1.0, umo=UMO_A, model="m1",
                        input_other=500, input_cached=0, context_tokens=500,
                        context_limit=1000)
        )
        monitor.record(
            RoundRecord(ts=2.0, umo=UMO_B, model="m2",
                        input_other=50000, input_cached=0, context_tokens=50000,
                        context_limit=1000000)
        )
        points = monitor.series()
        # 绝对 token 差 100 倍，占比却是 50% / 5% —— 这才是可比的量纲
        self.assertAlmostEqual(points[0]["usage_ratio"], 0.5, places=4)
        self.assertAlmostEqual(points[1]["usage_ratio"], 0.05, places=4)
        self.assertGreater(points[1]["context_tokens"], points[0]["context_tokens"])

    def test_no_compress_headroom_fields(self):
        """不要再往回加「距离压缩还剩多少」的推算字段。

        压缩阈值可被别的插件接管（使用环境里有一个在 60% 提前压缩的），
        而 AstrBot 内核默认 0.82。按任何固定阈值算出的余量都是错数字，
        用户会真的拿它判断还能聊多久。面板只给客观值。
        """
        point = self._monitor().series_by_turn()[0]
        for field in ("headroom_tokens", "compress_ratio", "compress_at"):
            self.assertNotIn(field, point, f"{field} 属于推算值，不该出现")

    def test_snapshot_returns_both_modes(self):
        snap = self._monitor().snapshot()
        self.assertIn("series", snap)
        self.assertIn("series_by_turn", snap)
        self.assertEqual(len(snap["series"]), 3, "调用级始终是全量")
        self.assertEqual(len(snap["series_by_turn"]), 2)

    def test_snapshot_chart_mode_echoed(self):
        self.assertEqual(self._monitor().snapshot(chart="turn")["chart_mode"], "turn")
        self.assertEqual(self._monitor().snapshot()["chart_mode"], "call")

    def test_first_step_marked_for_low_hit(self):
        """低命中的轮次要带 first_step，前端据此画淡而不是当告警。

        prompt cache 的固有特性：第一次读某段前缀必然未命中。这类低命中
        不是故障，视觉上不该和「缓存真出问题」抢一样的注意力。
        """
        points = {p["turn_id"]: p for p in self._monitor().series_by_turn()}
        # t2 命中 50%，阈值默认 0.3 → 不算 first_step
        self.assertFalse(points["t2"]["first_step"])

        monitor = ContextMonitor(
            MonitorConfig(max_records=10, low_hit_rate=0.3)
        )
        monitor.record(
            RoundRecord(ts=1.0, umo=UMO_A, turn_id="low", model="m",
                        input_other=900, input_cached=100)
        )
        point = monitor.series_by_turn()[0]
        self.assertLess(point["hit_rate"], 0.3)
        self.assertTrue(point["first_step"], "低命中轮次要标记 first_step")

    def test_first_step_respects_threshold(self):
        """阈值调高后，原本不算 first_step 的点会变成 first_step。"""
        monitor = ContextMonitor(MonitorConfig(max_records=10, low_hit_rate=0.8))
        monitor.record(
            RoundRecord(ts=1.0, umo=UMO_A, turn_id="t", model="m",
                        input_other=400, input_cached=600)
        )
        point = monitor.series_by_turn()[0]
        self.assertAlmostEqual(point["hit_rate"], 0.6, places=3)
        self.assertTrue(point["first_step"], "60% < 80% 阈值，应标 first_step")


class CrossModelWindowTests(unittest.TestCase):
    """跨模型会话的窗口不能被别的模型污染。

    跨模型会话：一个群聊先用 glm-4.6v-flash（64K）再用 deepseek-flash（1M）。
    如果记录窗口沿用「会话已有窗口」，之后所有 deepseek-flash 的记录都被
    错标成 64K —— 实测 200320 token 算成占用率 305%，进度条显示 100% 满。
    """

    LIMITS = {"glm-4.6v-flash": 65536, "deepseek-flash": 1048576}

    def _monitor(self) -> ContextMonitor:
        monitor = ContextMonitor(
            MonitorConfig(
                max_records=200,
                limit_resolver=lambda m: self.LIMITS.get(m, 0),
            )
        )
        # 先来一条 glm（小窗口）
        monitor.record(
            RoundRecord(ts=1000.0, umo=UMO_A, turn_id="t1", model="glm-4.6v-flash",
                        provider_id="p", input_other=100, input_cached=0, output=10,
                        context_tokens=100)
        )
        # 再来 deepseek（大窗口，200K 上下文）
        monitor.record(
            RoundRecord(ts=1010.0, umo=UMO_A, turn_id="t2", model="deepseek-flash",
                        provider_id="p", input_other=200000, input_cached=320,
                        output=100, context_tokens=200320)
        )
        return monitor

    def test_ledger_rows_get_own_model_limit(self):
        """账本记录要按自己的模型取窗口，不能沿用会话的。"""
        monitor = ContextMonitor(
            MonitorConfig(max_records=200,
                          limit_resolver=lambda m: self.LIMITS.get(m, 0))
        )
        monitor.merge_ledger([
            {"ts": 1000.0, "umo": UMO_A, "model": "glm-4.6v-flash",
             "input_other": 100, "input_cached": 0, "output": 10},
            {"ts": 1010.0, "umo": UMO_A, "model": "deepseek-flash",
             "input_other": 200000, "input_cached": 320, "output": 100},
        ])
        records = {r["model"]: r for r in monitor.recent_records(10)}
        self.assertEqual(records["glm-4.6v-flash"]["context_limit"], 65536)
        self.assertEqual(records["deepseek-flash"]["context_limit"], 1048576,
                         "deepseek 的记录不该被 glm 的 64K 污染")

    def test_session_uses_latest_model_limit(self):
        """会话聚合的窗口跟最新一条记录的模型走。"""
        session = self._monitor().session_list(10)[0]
        self.assertEqual(session["context_limit"], 1048576)
        self.assertEqual(session["context_tokens"], 200320)
        self.assertLessEqual(session["usage_ratio"], 1.0, "占用率不能超过 100%")
        self.assertAlmostEqual(session["usage_ratio_raw"], 200320 / 1048576, places=4)

    def test_session_reports_mixed_models(self):
        """跨模型会话要能被识别出来。"""
        session = self._monitor().session_list(10)[0]
        self.assertTrue(session["mixed_models"])
        self.assertEqual(sorted(session["models_used"]),
                         ["deepseek-flash", "glm-4.6v-flash"])

    def test_single_model_not_mixed(self):
        monitor = ContextMonitor(
            MonitorConfig(max_records=10, limit_resolver=lambda m: 1048576)
        )
        monitor.record(
            RoundRecord(ts=1.0, umo=UMO_A, model="deepseek-flash",
                        input_other=100, input_cached=0, context_tokens=100)
        )
        session = monitor.session_list(10)[0]
        self.assertFalse(session["mixed_models"])
        self.assertEqual(session["models_used"], ["deepseek-flash"])

    def test_filter_by_model_gives_correct_limit(self):
        """按 deepseek-flash 筛选时，窗口必须是 1M，占用率不能是 100%。"""
        monitor = self._monitor()
        rows = monitor.session_list(10, UMO_A, "deepseek-flash")
        self.assertTrue(rows)
        self.assertEqual(rows[0]["context_limit"], 1048576)
        self.assertLess(rows[0]["usage_ratio"], 0.5)


class SkipUnmarkedTests(unittest.TestCase):
    """没有会话标识的账本行是系统调用，不能进统计。"""

    def test_merge_skips_empty_umo(self):
        monitor = ContextMonitor(MonitorConfig(max_records=50))
        changed = monitor.merge_ledger([
            {"ts": 1.0, "umo": "", "model": "m",
             "input_other": 100, "input_cached": 0, "output": 10},
            {"ts": 2.0, "umo": UMO_A, "model": "m",
             "input_other": 200, "input_cached": 0, "output": 20},
        ])
        self.assertEqual(changed, 1, "空 umo 那条应被跳过")
        self.assertEqual(monitor.totals()["calls"], 1)
        umos = [s["umo"] for s in monitor.session_list(10)]
        self.assertNotIn("", umos, "不该出现未标记会话")
        self.assertNotIn("unknown", umos)

    def test_no_unmarked_in_snapshot(self):
        monitor = ContextMonitor(MonitorConfig(max_records=50))
        monitor.merge_ledger([
            {"ts": 1.0, "umo": "", "model": "m",
             "input_other": 100, "input_cached": 0, "output": 10},
        ])
        snap = monitor.snapshot()
        self.assertEqual(snap["session_options"], [])
        self.assertEqual(snap["totals"]["calls"], 0)




class PayloadFilterTests(unittest.TestCase):
    """payloads 层把筛选参数透传下去。"""

    def test_overview_passes_model(self):
        data = payloads.overview_payload(_monitor(), model="qwen-max")
        self.assertEqual(data["totals"]["calls"], 2)
        self.assertEqual(data["filter"]["model"], "qwen-max")

    def test_overview_none_means_no_filter(self):
        """None 才是「不筛」。空串现在有明确含义：未标记会话。"""
        data = payloads.overview_payload(_monitor(), model=None, umo=None)
        self.assertEqual(data["totals"]["calls"], 5)
        self.assertEqual(data["filter"], {"umo": "", "model": ""})

    def test_overview_empty_umo_filters_unmarked(self):
        """空串 = 筛「未标记会话」，不是「不筛」。

        这是刻意的：provider 没上报 umo 的调用是一个真实的会话分组，
        用户应该能筛它。用 None 表示不筛。
        """
        data = payloads.overview_payload(_monitor(), umo="")
        # 本 fixture 里没有空 umo 的记录，所以筛出来是空的
        self.assertEqual(data["totals"]["calls"], 0)

    def test_export_respects_model(self):
        text = payloads.export_csv(_monitor(), 100, None, "qwen-max")
        lines = [line for line in text.splitlines() if line.strip()]
        self.assertEqual(len(lines), 3, "表头 + 2 条 qwen-max 记录")
        self.assertIn("qwen-max", text)
        self.assertNotIn("deepseek-flash", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
