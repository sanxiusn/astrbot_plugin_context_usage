# -*- coding: utf-8 -*-
"""payloads 的单元测试（纯标准库，不需要 AstrBot）。

运行：
    python tests/test_payloads.py
"""

from __future__ import annotations

import csv
import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from monitor import ContextMonitor, MonitorConfig, RoundRecord  # noqa: E402
from payloads import (  # noqa: E402
    DEFAULT_INTERVAL,
    INTERVAL_OPTIONS,
    export_csv,
    meta_payload,
    normalize_prefs,
    overview_payload,
    prefs_payload,
    records_payload,
    series_payload,
    session_payload,
    sessions_payload,
    turns_payload,
)


def _monitor(count: int = 4) -> ContextMonitor:
    monitor = ContextMonitor(MonitorConfig(max_records=100, series_points=50))
    for i in range(count):
        monitor.record(
            RoundRecord(
                ts=1000.0 + i,
                umo="aiocqhttp:FriendMessage:1" if i % 2 == 0 else "webchat:FriendMessage:2",
                turn_id=f"t{i // 2}",
                provider_id="p1",
                model="m1",
                input_other=100,
                input_cached=900,
                output=50,
                context_tokens=1000 + i * 100,
                context_limit=32000,
                estimated=(i == 0),
                step=1,
            )
        )
    return monitor


class MetaPayloadTests(unittest.TestCase):
    def test_shape(self):
        data = meta_payload(_monitor(), version="9.9.9", persist=True)
        self.assertEqual(data["plugin"], "astrbot_plugin_context_usage")
        self.assertEqual(data["version"], "9.9.9")
        self.assertTrue(data["persist"])
        self.assertTrue(data["enabled"])
        self.assertIn("low_hit_rate", data["thresholds"])
        self.assertIn("high_usage", data["thresholds"])
        self.assertIn("max_records", data["capacity"])
        self.assertEqual(data["counts"]["calls"], 4)
        self.assertEqual(data["counts"]["sessions"], 2)

    def test_non_persist(self):
        data = meta_payload(_monitor(1), persist=False)
        self.assertFalse(data["persist"])

    def test_empty_monitor(self):
        data = meta_payload(ContextMonitor())
        self.assertEqual(data["counts"]["calls"], 0)


class OverviewPayloadTests(unittest.TestCase):
    def test_required_keys(self):
        data = overview_payload(_monitor(), version="1.0.0", persist=True)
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

    def test_sessions_sorted_desc(self):
        data = overview_payload(_monitor(6), sessions=10, records=10)
        values = [item["context_tokens"] for item in data["sessions"]]
        self.assertEqual(values, sorted(values, reverse=True))

    def test_turns_newest_first(self):
        data = overview_payload(_monitor(6))
        turns = data["turns"]
        if len(turns) >= 2:
            self.assertGreaterEqual(turns[0]["updated_at"], turns[1]["updated_at"])

    def test_records_oldest_first(self):
        data = overview_payload(_monitor(6), records=10)
        ts = [item["ts"] for item in data["records"]]
        self.assertEqual(ts, sorted(ts))

    def test_limit_applied(self):
        data = overview_payload(_monitor(10), sessions=1, records=2)
        self.assertEqual(len(data["sessions"]), 1)
        self.assertEqual(len(data["records"]), 2)


class SlicedPayloadTests(unittest.TestCase):
    def test_sessions(self):
        data = sessions_payload(_monitor(4), 1)
        self.assertEqual(len(data["sessions"]), 1)

    def test_session_unknown_umo(self):
        data = session_payload(_monitor(2), "no:such:umo")
        self.assertIsNone(data["session"])
        self.assertEqual(data["records"], [])

    def test_session_filter(self):
        data = session_payload(_monitor(4), "aiocqhttp:FriendMessage:1")
        self.assertIsNotNone(data["session"])
        for item in data["records"]:
            self.assertEqual(item["umo"], "aiocqhttp:FriendMessage:1")

    def test_records_umo_filter(self):
        data = records_payload(_monitor(6), 10, "webchat:FriendMessage:2")
        self.assertTrue(data["records"])
        for item in data["records"]:
            self.assertEqual(item["umo"], "webchat:FriendMessage:2")

    def test_turns_limit(self):
        self.assertLessEqual(len(turns_payload(_monitor(6), 1)["turns"]), 1)

    def test_series_limit(self):
        self.assertLessEqual(len(series_payload(_monitor(10), 3)["series"]), 3)


class ExportTests(unittest.TestCase):
    def test_bom_and_header(self):
        text = export_csv(_monitor(2))
        self.assertTrue(text.startswith("\ufeff"))
        rows = list(csv.reader(io.StringIO(text[1:])))
        self.assertEqual(rows[0][0], "时间")
        self.assertEqual(len(rows[0]), 15)
        self.assertEqual(len(rows), 3)  # 表头 + 2 条

    def test_estimated_column(self):
        text = export_csv(_monitor(2))
        rows = list(csv.reader(io.StringIO(text[1:])))
        flags = [row[-1] for row in rows[1:]]
        self.assertIn("是", flags)
        self.assertIn("否", flags)

    def test_formula_injection_is_escaped(self):
        monitor = ContextMonitor()
        monitor.record(
            RoundRecord(ts=1.0, umo="=cmd|'/c calc'!A1", input_other=1, input_cached=1)
        )
        text = export_csv(monitor)
        self.assertIn("'=cmd", text)

    def test_empty_export_has_header_only(self):
        text = export_csv(ContextMonitor())
        rows = list(csv.reader(io.StringIO(text[1:])))
        self.assertEqual(len(rows), 1)


class PrefsTests(unittest.TestCase):
    """面板偏好：视图在 sandbox iframe 里用不了 localStorage，口径收敛必须在后端。"""

    def test_defaults_when_nothing_saved(self):
        prefs = normalize_prefs(None)
        self.assertEqual(prefs["interval"], DEFAULT_INTERVAL)
        self.assertTrue(prefs["auto"])
        self.assertEqual(prefs["scope"], "")

    def test_valid_values_kept(self):
        prefs = normalize_prefs({"interval": 10000, "auto": False, "scope": "a:b:c"})
        self.assertEqual(prefs["interval"], 10000)
        self.assertFalse(prefs["auto"])
        self.assertEqual(prefs["scope"], "a:b:c")

    def test_every_allowed_interval(self):
        for value in INTERVAL_OPTIONS:
            self.assertEqual(normalize_prefs({"interval": value})["interval"], value)

    def test_illegal_interval_falls_back(self):
        for bad in (999, 0, -1, "abc", None, 3.7, [], {}):
            self.assertEqual(
                normalize_prefs({"interval": bad})["interval"], DEFAULT_INTERVAL
            )

    def test_auto_only_accepts_bool(self):
        self.assertFalse(normalize_prefs({"auto": False})["auto"])
        for bad in ("false", 0, 1, "yes", None, []):
            self.assertTrue(
                normalize_prefs({"auto": bad})["auto"],
                f"{bad!r} 不应被当成 false",
            )

    def test_scope_trimmed_and_capped(self):
        self.assertEqual(normalize_prefs({"scope": "  x  "})["scope"], "x")
        long = "y" * 1000
        self.assertEqual(len(normalize_prefs({"scope": long})["scope"]), 400)

    def test_scope_non_string_ignored(self):
        for bad in (123, None, ["a"], {"b": 1}):
            self.assertEqual(normalize_prefs({"scope": bad})["scope"], "")

    def test_model_defaults_empty(self):
        self.assertEqual(normalize_prefs(None)["model"], "")

    def test_model_trimmed_and_capped(self):
        self.assertEqual(normalize_prefs({"model": "  deepseek-flash  "})["model"], "deepseek-flash")
        self.assertEqual(len(normalize_prefs({"model": "m" * 999})["model"]), 200)

    def test_model_non_string_ignored(self):
        for bad in (123, None, ["a"], {"b": 1}, True):
            self.assertEqual(normalize_prefs({"model": bad})["model"], "")

    def test_garbage_input_returns_defaults(self):
        for bad in ("str", 123, [], object()):
            prefs = normalize_prefs(bad)
            self.assertEqual(prefs["interval"], DEFAULT_INTERVAL)
            self.assertTrue(prefs["auto"])

    def test_extra_keys_dropped(self):
        prefs = normalize_prefs({"interval": 2000, "evil": "x", "__proto__": {}})
        self.assertEqual(set(prefs), {"interval", "auto", "scope", "model", "grain"})

    def test_grain_defaults_to_turn(self):
        """默认按轮次：按调用会把 tool loop 的小调用画成噪声针。"""
        self.assertEqual(normalize_prefs(None)["grain"], "turn")

    def test_grain_accepts_valid_values(self):
        for value in ("call", "turn"):
            self.assertEqual(normalize_prefs({"grain": value})["grain"], value)

    def test_grain_illegal_falls_back(self):
        for bad in ("callx", "CALL", "", 123, None, [], {}, True):
            self.assertEqual(
                normalize_prefs({"grain": bad})["grain"], "turn", f"{bad!r} 不该被接受"
            )

    def test_payload_shape(self):
        data = prefs_payload({"interval": 5000})
        self.assertIn("prefs", data)
        self.assertEqual(data["prefs"]["interval"], 5000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
