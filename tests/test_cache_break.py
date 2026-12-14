# -*- coding: utf-8 -*-
"""缓存中断归因（annotate_cache_breaks）的测试。

这套逻辑回答的问题是用户最容易误读的那一个：**命中率突然掉到 5%，
是缓存过期了，还是上下文被压缩了？**

两者的处理方式完全相反：

- 过期 → 可以靠定时保活避免（花一点点钱维持前缀）
- 压缩 → 保活完全无效（前缀已经被重写），那笔钱纯属浪费

所以这里测的重点不是「能不能标出低命中」，而是**会不会误判**：
把 tail 截断、小幅抖动当成压缩，会让人误以为该去调压缩阈值；
把真压缩漏掉，会让人白白花钱做保活。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from monitor import (  # noqa: E402
    CACHE_BREAK_COLD,
    CACHE_BREAK_COMPRESSED,
    CACHE_BREAK_MODEL,
    ContextMonitor,
    MonitorConfig,
    RoundRecord,
    annotate_cache_breaks,
)

UMO_A = "aiocqhttp:GroupMessage:AAA"
UMO_B = "aiocqhttp:FriendMessage:BBB"


def entry(
    ts: float,
    ctx: int,
    hit: float,
    *,
    umo: str = UMO_A,
    model: str = "deepseek-flash",
    no_cache: bool = False,
) -> dict:
    """造一条待标注的记录。"""
    return {
        "ts": ts,
        "umo": umo,
        "context_tokens": ctx,
        "hit_rate": hit,
        "model": model,
        "no_cache": no_cache,
    }


class CompressDetectionTests(unittest.TestCase):
    """压缩判定：大幅回落 + 低命中。"""

    def test_real_compression_detected(self):
        """这一例来自真实账本：188496 -> 143841，回落 23.7%，命中 0.1%。"""
        entries = [
            entry(1000.0, 188496, 0.99),
            entry(1000.0 + 5400, 143841, 0.001),
        ]
        annotate_cache_breaks(entries)
        self.assertEqual(entries[1]["context_delta"], -44655)
        self.assertTrue(entries[1]["context_dropped"])
        self.assertEqual(entries[1]["cache_break"], CACHE_BREAK_COMPRESSED)

    def test_severe_compression(self):
        """大幅压缩：536790 -> 138376（-74.2%），命中 5%。"""
        entries = [entry(1.0, 536790, 0.95), entry(2.0, 138376, 0.05)]
        annotate_cache_breaks(entries)
        self.assertEqual(entries[1]["cache_break"], CACHE_BREAK_COMPRESSED)

    def test_small_absolute_drop_on_large_context_is_not_compression(self):
        """**关键回归**：10 万 token 掉 1300（1.3%）是噪声，不是压缩。

        早期只用「绝对回落 > 1000」判定，真实账本里 98335 -> 97080 这种
        1.3% 的抖动被误标成压缩了 12 条。那会让用户以为压缩阈值设得太低。
        """
        entries = [entry(1.0, 98335, 0.95), entry(2.0, 97080, 0.16)]
        annotate_cache_breaks(entries)
        self.assertFalse(entries[1]["context_dropped"], "1.3% 的回落不该算压缩")
        self.assertEqual(entries[1]["cache_break"], CACHE_BREAK_COLD)

    def test_medium_drop_below_absolute_gate_not_compressed(self):
        """回落比例够大但绝对值很小（短会话）也不判压缩。"""
        entries = [entry(1.0, 5000, 0.9), entry(2.0, 3800, 0.1)]
        annotate_cache_breaks(entries)
        # 回落 1200（24%），比例够，但绝对值 < 4000
        self.assertFalse(entries[1]["context_dropped"])

    def test_tail_truncation_with_good_hit_not_flagged(self):
        """**关键回归**：回落 6804 但命中率 95.2% —— 尾部截断，前缀完好。

        这种不能标成压缩：缓存明明还是命中的。
        """
        entries = [entry(1.0, 28578, 0.9), entry(2.0, 21774, 0.952)]
        annotate_cache_breaks(entries)
        self.assertTrue(entries[1]["context_dropped"], "回落确实够大")
        self.assertIsNone(entries[1]["cache_break"], "但命中率高，不算缓存中断")

    def test_growth_is_not_compression(self):
        entries = [entry(1.0, 90000, 0.95), entry(2.0, 99900, 0.99)]
        annotate_cache_breaks(entries)
        self.assertEqual(entries[1]["context_delta"], 9900)
        self.assertFalse(entries[1]["context_dropped"])
        self.assertIsNone(entries[1]["cache_break"])


class ColdDetectionTests(unittest.TestCase):
    """冷启动 / 过期：上下文没怎么变，却读不到缓存。"""

    def test_flat_context_low_hit_is_cold(self):
        """上下文几乎没变却读不到缓存：88112 -> 88135（+23），命中 18%。"""
        entries = [entry(1.0, 88112, 0.98), entry(2.0 + 35000, 88135, 0.18)]
        annotate_cache_breaks(entries)
        self.assertEqual(entries[1]["cache_break"], CACHE_BREAK_COLD)
        self.assertFalse(entries[1]["context_dropped"])

    def test_gap_seconds_recorded(self):
        """空闲时长要记下来 —— 它是判断「是不是过期」的唯一线索。"""
        entries = [entry(1000.0, 50000, 0.9), entry(1000.0 + 7200, 50000, 0.05)]
        annotate_cache_breaks(entries)
        self.assertEqual(entries[1]["gap_seconds"], 7200)

    def test_high_hit_not_flagged_as_break(self):
        entries = [entry(1.0, 50000, 0.9), entry(2.0, 50100, 0.95)]
        annotate_cache_breaks(entries)
        self.assertIsNone(entries[1]["cache_break"])


class ModelSwitchTests(unittest.TestCase):
    def test_model_change_attributed(self):
        """换模型导致低命中：不能算成压缩或过期。"""
        entries = [
            entry(1.0, 50000, 0.9, model="deepseek-flash"),
            entry(2.0, 50000, 0.02, model="glm-5.3-flash"),
        ]
        annotate_cache_breaks(entries)
        self.assertEqual(entries[1]["cache_break"], CACHE_BREAK_MODEL)

    def test_compress_wins_over_model_switch(self):
        """同时换模型又压缩：优先报压缩，因为它更能解释前缀重建。"""
        entries = [
            entry(1.0, 200000, 0.9, model="deepseek-flash"),
            entry(2.0, 40000, 0.0, model="glm-5.3-flash"),
        ]
        annotate_cache_breaks(entries)
        self.assertEqual(entries[1]["cache_break"], CACHE_BREAK_COMPRESSED)


class SessionIsolationTests(unittest.TestCase):
    """只在同一会话内比较：跨会话比大小没有意义。"""

    def test_different_sessions_not_compared(self):
        entries = [
            entry(1.0, 200000, 0.9, umo=UMO_A),
            # 另一个会话，上下文小很多，但这是两条独立的对话
            entry(2.0, 20000, 0.9, umo=UMO_B),
        ]
        annotate_cache_breaks(entries)
        self.assertIsNone(entries[1]["context_delta"], "跨会话不该比上下文")
        self.assertIsNone(entries[1]["cache_break"])
        self.assertEqual(entries[1]["prev_context_tokens"], None)

    def test_first_record_has_no_delta(self):
        annotate_cache_breaks([entry(1.0, 50000, 0.9)])
        # 首条没有可比较对象

    def test_sessions_tracked_independently(self):
        entries = [
            entry(1.0, 100000, 0.99, umo=UMO_A),
            entry(2.0, 20000, 0.0, umo=UMO_B),   # B 的第一条
            entry(3.0, 105000, 0.99, umo=UMO_A),  # A 的第二条
        ]
        annotate_cache_breaks(entries)
        by_ts = {e["ts"]: e for e in entries}
        self.assertEqual(by_ts[3.0]["prev_context_tokens"], 100000, "A 应比自己的上一条")
        self.assertEqual(by_ts[3.0]["context_delta"], 5000)

    def test_no_cache_model_not_attributed(self):
        """不缓存模型命中率恒为 0 属正常，不能标成中断。"""
        entries = [
            entry(1.0, 50000, 0.9),
            entry(2.0, 50000, 0.0, model="glm-4.6v-flash", no_cache=True),
        ]
        annotate_cache_breaks(entries)
        self.assertIsNone(entries[1]["cache_break"])


class OrderingTests(unittest.TestCase):
    def test_input_unsorted_is_sorted(self):
        """输入乱序也要正确：先按时间排序再比较。"""
        entries = [
            entry(3.0, 120000, 0.99),
            entry(1.0, 100000, 0.99),   # 最早
            entry(2.0, 110000, 0.99),
        ]
        annotate_cache_breaks(entries)
        by_ts = {e["ts"]: e for e in entries}
        self.assertEqual(by_ts[2.0]["context_delta"], 10000)
        self.assertEqual(by_ts[3.0]["context_delta"], 10000)


class IntegrationTests(unittest.TestCase):
    """接到 ContextMonitor 之后，接口输出里要带这些字段。"""

    def _monitor(self) -> ContextMonitor:
        monitor = ContextMonitor(MonitorConfig(max_records=100, low_hit_rate=0.3))
        # 正常两轮
        monitor.record(
            RoundRecord(ts=1.0, umo=UMO_A, model="ds", input_other=100,
                        input_cached=89900, context_tokens=90000,
                        context_limit=1048576)
        )
        monitor.record(
            RoundRecord(ts=2.0, umo=UMO_A, model="ds", input_other=100,
                        input_cached=99800, context_tokens=99900,
                        context_limit=1048576)
        )
        # 压缩：掉到 4 万且全冷
        monitor.record(
            RoundRecord(ts=100.0, umo=UMO_A, model="ds", input_other=40000,
                        input_cached=0, context_tokens=40000,
                        context_limit=1048576)
        )
        return monitor

    def test_records_carry_attribution(self):
        rows = self._monitor().recent_records(20)
        self.assertEqual(len(rows), 3)
        self.assertIn("cache_break", rows[-1])
        self.assertEqual(rows[-1]["cache_break"], CACHE_BREAK_COMPRESSED)
        self.assertEqual(rows[-1]["context_delta"], -59900)

    def test_records_attribution_computed_before_truncation(self):
        """截取窗口时，窗口内第一条仍要能看到上一条的对比。

        如果先截断再标注，窗口里第一条拿不到上一条，压缩就被漏掉了 ——
        「最近 10 条」里正好只有压缩后那一条时，用户看到的是「无变化」。

        用真实的量级（10 万 token 掉到 3 万），否则绝对阈值本身就判不出来，
        测的就不是「先标注还是先截断」这件事了。
        """
        monitor = ContextMonitor(MonitorConfig(max_records=100, low_hit_rate=0.3))
        for i in range(1, 6):
            monitor.record(
                RoundRecord(ts=float(i), umo=UMO_A, model="ds",
                            input_other=1000, input_cached=99000,
                            context_tokens=100000, context_limit=1048576)
            )
        # 最后一条压缩回落到 3 万，缓存全冷
        monitor.record(
            RoundRecord(ts=99.0, umo=UMO_A, model="ds", input_other=30000,
                        input_cached=0, context_tokens=30000,
                        context_limit=1048576)
        )
        rows = monitor.recent_records(1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["cache_break"], CACHE_BREAK_COMPRESSED,
                         "只取 1 条也要能判出压缩")
        self.assertEqual(rows[0]["context_delta"], -70000)

    def test_series_carry_attribution(self):
        points = self._monitor().series()
        self.assertIn("cache_break", points[0])
        self.assertIsNone(points[0]["cache_break"])
        self.assertEqual(points[-1]["cache_break"], CACHE_BREAK_COMPRESSED)

    def test_session_detail_carry_attribution(self):
        detail = self._monitor().session_detail(UMO_A)
        self.assertEqual(detail["records"][-1]["cache_break"], CACHE_BREAK_COMPRESSED)

    def test_series_by_turn_passes_through(self):
        points = self._monitor().series_by_turn()
        for point in points:
            self.assertIn("cache_break", point)


if __name__ == "__main__":
    unittest.main(verbosity=0)
