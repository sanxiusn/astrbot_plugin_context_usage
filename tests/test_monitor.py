# -*- coding: utf-8 -*-
"""monitor 的离线单元测试（不依赖 AstrBot 运行时）。

运行：
    python tests/test_monitor.py
或：
    python -m pytest tests/ -q
"""

from __future__ import annotations

import json
import shutil
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from monitor import (  # noqa: E402
    ContextMonitor,
    MonitorConfig,
    RoundRecord,
    estimate_context_tokens,
    estimate_tokens,
)


def _state_path(name: str) -> Path:
    """测试用的临时状态文件路径（直接建文件，不建目录）。"""
    path = Path(__file__).resolve().parent / f"_state_{name}.json"
    if path.exists():
        path.unlink()
    return path


class StateMigrationTests(unittest.TestCase):
    """落盘文件的兼容与自愈。

    锁定的是一组真实发生过的缺陷：旧版本把空 umo 改写成 `"unknown"` 存进
    会话表，但记录里存的是空串 —— 面板上于是多出一个「点开是空的 unknown」
    选项，而且怎么点都跳回全部会话。
    """

    def _write(self, name: str, payload: dict) -> Path:
        path = _state_path(name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def _record(self, umo: str, ts: float = 1.0, **kw) -> dict:
        base = {
            "ts": ts,
            "umo": umo,
            "turn_id": f"t{ts}",
            "provider_id": "p",
            "model": "m",
            "input_other": 100,
            "input_cached": 900,
            "output": 10,
            "context_tokens": 1000,
            "context_limit": 100000,
            "estimated": False,
            "no_cache": False,
            "step": 1,
            "source": "hook",
        }
        base.update(kw)
        return base

    def test_v2_with_unknown_key_is_rebuilt(self):
        """回归：v2 文件里带着 unknown 会话键 → 必须按记录重建掉。"""
        path = self._write(
            "unknown_key",
            {
                "version": 2,
                "totals": {"calls": 2},
                "sessions": [
                    # 旧代码把空 umo 存成了 "unknown"
                    {"umo": "unknown", "calls": 2, "input_total": 2000,
                     "input_cached": 1800, "cacheable_total": 2000,
                     "cacheable_cached": 1800},
                ],
                "turns": [],
                "records": [self._record("", 1.0), self._record("", 2.0)],
            },
        )
        monitor = ContextMonitor(MonitorConfig(max_records=50), state_path=path)
        umos = [s["umo"] for s in monitor.session_list(10)]
        self.assertEqual(umos, [""], "unknown 应被替换成真实的空 umo")
        self.assertNotIn("unknown", umos)

    def test_rebuild_keeps_empty_umo_session(self):
        """空 umo 的会话不能在重建时被丢掉（truthiness 判断会丢）。"""
        path = self._write(
            "empty_umo",
            {
                "version": 2,
                "totals": {"calls": 2},
                "sessions": [{"umo": "unknown", "calls": 2}],
                "turns": [],
                "records": [self._record("", 1.0), self._record("", 2.0)],
            },
        )
        monitor = ContextMonitor(MonitorConfig(max_records=50), state_path=path)
        rows = monitor.session_list(10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["calls"], 2)
        self.assertEqual(rows[0]["umo"], "")

    def test_rebuild_makes_totals_consistent(self):
        """重建后合计必须与记录一致，不能留下「合计 2 次、表里 0 次」。"""
        path = self._write(
            "totals_consistent",
            {
                "version": 2,
                "totals": {"calls": 99, "input_other": 99999},  # 故意写错
                "sessions": [{"umo": "unknown", "calls": 2}],
                "turns": [],
                "records": [self._record("", 1.0), self._record("", 2.0)],
            },
        )
        monitor = ContextMonitor(MonitorConfig(max_records=50), state_path=path)
        totals = monitor.totals()
        self.assertEqual(totals["calls"], 2, "合计应按记录重算")
        self.assertEqual(totals["input_other"], 200)
        self.assertEqual(totals["sessions"], 1)

    def test_v3_clean_file_not_rebuilt(self):
        """v3 且无脏键时不该重建（避免每次启动都白算一遍）。"""
        path = self._write(
            "clean",
            {
                "version": 3,
                "totals": {"calls": 1, "input_other": 100, "input_cached": 900},
                "sessions": [
                    {"umo": "u:1", "calls": 1, "input_total": 1000,
                     "input_cached": 900, "cacheable_total": 1000,
                     "cacheable_cached": 900, "context_tokens": 1000},
                ],
                "turns": [],
                "records": [self._record("u:1", 1.0)],
            },
        )
        monitor = ContextMonitor(MonitorConfig(max_records=50), state_path=path)
        self.assertEqual(monitor.totals()["calls"], 1)
        self.assertAlmostEqual(monitor.totals()["hit_rate"], 0.9, places=3)

    def test_session_outside_record_window_kept(self):
        """记录窗口外的会话不能被重建抹掉。

        records 有 max_records 上限、会话表独立保留更长历史，所以「会话键
        不在当前记录里」是正常情况，不是脏数据。
        """
        path = self._write(
            "outside_window",
            {
                "version": 3,
                "totals": {"calls": 2},
                "sessions": [
                    # 这个会话比记录窗口更早，记录里没有它
                    {"umo": "old:Session:gone", "calls": 50, "input_total": 5000,
                     "input_cached": 4000, "cacheable_total": 5000,
                     "cacheable_cached": 4000, "context_tokens": 1000},
                    {"umo": "unknown", "calls": 2},  # 旧代码的脏键
                ],
                "turns": [],
                "records": [self._record("", 1.0), self._record("", 2.0)],
            },
        )
        monitor = ContextMonitor(MonitorConfig(max_records=50), state_path=path)
        umos = {s["umo"] for s in monitor.session_list(20)}
        self.assertIn("old:Session:gone", umos, "记录窗口外的会话要保留")
        self.assertNotIn("unknown", umos, "脏键要清掉")
        self.assertIn("", umos, "空 umo 会话要按记录重建出来")

    def test_v1_file_rebuilt(self):
        path = self._write(
            "v1",
            {
                "version": 1,
                "totals": {"calls": 1},
                "sessions": [{"umo": "u:1", "calls": 1}],
                "turns": [],
                "records": [self._record("u:1", 1.0)],
            },
        )
        monitor = ContextMonitor(MonitorConfig(max_records=50), state_path=path)
        session = monitor.session_list(10)[0]
        self.assertAlmostEqual(session["hit_rate"], 0.9, places=3)

    def test_saved_version_is_3(self):
        path = _state_path("save_v3")
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        monitor = ContextMonitor(MonitorConfig(max_records=10), state_path=path)
        monitor.record(RoundRecord(ts=1.0, umo="u:1", input_other=1, input_cached=1))
        self.assertTrue(monitor.save())
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["version"], 3)


    def test_chinese_uses_point_six(self):
        self.assertEqual(estimate_tokens("上下文字符"), 3)

    def test_empty_is_zero(self):
        self.assertEqual(estimate_tokens(""), 0)

    def test_context_counts_history_and_prompt(self):
        total = estimate_context_tokens(
            system_prompt="你是助手",
            contexts=[
                {"role": "user", "content": "你好"},
                {"role": "assistant", "content": [{"type": "text", "text": "在的"}]},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "看图"},
                        {"type": "image_url", "image_url": {"url": "data:..."}},
                    ],
                },
            ],
            prompt="继续",
        )
        # 一张图 765 + 文本若干，量级应在 700 以上
        self.assertGreater(total, 700)


class MonitorTests(unittest.TestCase):
    def _record(self, **kwargs) -> RoundRecord:
        base = dict(
            ts=1000.0,
            umo="aiocqhttp:FriendMessage:1",
            turn_id="t1",
            provider_id="p1",
            model="m1",
            input_other=100,
            input_cached=900,
            output=50,
            context_tokens=1000,
            context_limit=128000,
        )
        base.update(kwargs)
        return RoundRecord(**base)

    def test_hit_rate_of_record(self):
        record = self._record()
        self.assertAlmostEqual(record.hit_rate, 0.9)

    def test_zero_input_does_not_divide_by_zero(self):
        record = self._record(input_other=0, input_cached=0, context_tokens=0)
        self.assertEqual(record.hit_rate, 0.0)
        self.assertEqual(record.usage_ratio, 0.0)

    def test_totals_aggregate(self):
        monitor = ContextMonitor()
        monitor.record(self._record())
        monitor.record(self._record(ts=1001.0, input_other=0, input_cached=1000))
        totals = monitor.totals()
        self.assertEqual(totals["calls"], 2)
        self.assertEqual(totals["input_cached"], 1900)
        self.assertEqual(totals["input_total"], 2000)
        self.assertAlmostEqual(totals["hit_rate"], 0.95)

    def test_session_state_keeps_latest_context(self):
        monitor = ContextMonitor()
        monitor.record(self._record(context_tokens=1000))
        monitor.record(self._record(ts=1002.0, context_tokens=2500))
        sessions = monitor.session_list()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["context_tokens"], 2500)
        self.assertEqual(sessions[0]["peak_context_tokens"], 2500)
        self.assertEqual(sessions[0]["calls"], 2)

    def test_turn_groups_multiple_calls(self):
        monitor = ContextMonitor()
        for step in (1, 2, 3):
            monitor.record(self._record(step=step, ts=1000.0 + step))
        turns = monitor.turn_list()
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["calls"], 3)
        self.assertAlmostEqual(turns[0]["hit_rate"], 0.9)

    def test_separate_umos_are_separate_sessions(self):
        monitor = ContextMonitor()
        monitor.record(self._record())
        monitor.record(self._record(umo="webchat:FriendMessage:2", turn_id="t2"))
        self.assertEqual(monitor.totals()["sessions"], 2)
        self.assertEqual(monitor.totals()["turns"], 2)

    def test_recent_hit_rate_window(self):
        monitor = ContextMonitor()
        monitor.record(self._record(input_other=1000, input_cached=0))
        monitor.record(self._record(ts=1001.0, input_other=0, input_cached=1000))
        self.assertAlmostEqual(monitor.recent_hit_rate(1), 1.0)
        self.assertAlmostEqual(monitor.recent_hit_rate(2), 0.5)

    def test_ring_buffer_respects_limit(self):
        monitor = ContextMonitor(MonitorConfig(max_records=10))
        for i in range(40):
            monitor.record(self._record(ts=1000.0 + i))
        self.assertEqual(len(monitor.recent_records(1000)), 10)
        self.assertEqual(monitor.totals()["calls"], 40)

    def test_series_points_limited(self):
        monitor = ContextMonitor(MonitorConfig(series_points=5))
        for i in range(20):
            monitor.record(self._record(ts=1000.0 + i))
        self.assertEqual(len(monitor.series()), 5)

    def test_reset_clears_everything(self):
        monitor = ContextMonitor()
        monitor.record(self._record())
        monitor.reset()
        totals = monitor.totals()
        self.assertEqual(totals["calls"], 0)
        self.assertEqual(totals["sessions"], 0)

    def test_snapshot_shape(self):
        monitor = ContextMonitor()
        monitor.record(self._record())
        snap = monitor.snapshot()
        for key in ("totals", "sessions", "turns", "records", "series", "config"):
            self.assertIn(key, snap)

    def test_persistence_roundtrip(self):
        path = _state_path("roundtrip")
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        monitor = ContextMonitor(state_path=path)
        monitor.record(self._record())
        self.assertTrue(monitor.save())

        restored = ContextMonitor(state_path=path)
        totals = restored.totals()
        self.assertEqual(totals["calls"], 1)
        self.assertEqual(totals["input_cached"], 900)
        self.assertEqual(len(restored.session_list()), 1)
        self.assertEqual(len(restored.recent_records()), 1)

    def test_turns_survive_restart(self):
        """轮次聚合必须落盘：否则重启后「累计轮次」有数、「最近轮次」却是空表。"""
        path = _state_path("turns")
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        monitor = ContextMonitor(state_path=path)
        for step in (1, 2, 3):
            monitor.record(self._record(step=step, ts=1000.0 + step))
        self.assertEqual(len(monitor.turn_list()), 1)
        self.assertTrue(monitor.save())

        restored = ContextMonitor(state_path=path)
        turns = restored.turn_list()
        self.assertEqual(len(turns), 1, "重启后轮次列表不应为空")
        self.assertEqual(turns[0]["calls"], 3)
        self.assertAlmostEqual(turns[0]["hit_rate"], 0.9)
        self.assertEqual(restored.totals()["turns"], monitor.totals()["turns"])

    def test_turns_rebuilt_from_records_when_missing(self):
        """老版本状态文件没有 turns 字段：从记录重建，避免数字对不上。"""
        path = _state_path("legacy")
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        monitor = ContextMonitor(state_path=path)
        monitor.record(self._record(ts=1000.0))
        monitor.record(self._record(ts=1001.0, step=2))
        self.assertTrue(monitor.save())

        # 模拟旧格式：删掉 turns 字段
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload.pop("turns", None)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        restored = ContextMonitor(state_path=path)
        turns = restored.turn_list()
        self.assertEqual(len(turns), 1, "应从记录重建出一个轮次")
        self.assertEqual(turns[0]["calls"], 2)
        self.assertEqual(turns[0]["input_total"], 2000)

    def test_corrupt_state_file_is_ignored(self):
        path = _state_path("corrupt")
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        path.write_text("{ not json", encoding="utf-8")
        monitor = ContextMonitor(state_path=path)  # 不应抛异常
        self.assertEqual(monitor.totals()["calls"], 0)

    def test_negative_values_are_clamped(self):
        monitor = ContextMonitor()
        monitor.record(self._record(input_other=-5, input_cached=-5, context_tokens=-1))
        record = monitor.recent_records()[0]
        self.assertEqual(record["input_total"], 0)
        self.assertEqual(record["context_tokens"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
