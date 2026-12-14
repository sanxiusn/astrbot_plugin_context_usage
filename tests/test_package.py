# -*- coding: utf-8 -*-
"""用 AstrBot 自己的加载器校验插件包是否合法。

校验内容（等价于真实加载时会做的事）：

1. ``metadata.yaml`` 能否被 AstrBot 的 ``_load_plugin_metadata`` 解析
2. 必需字段是否齐全（name / author / desc / version）
3. ``views`` 声明是否与 ``views/<name>/index.html`` 对得上
4. ``_conf_schema.json`` 是否是合法 JSON、每个配置项是否有 type/default

需要 AstrBot 运行时：用 AstrBot 自带的 Python 执行本文件即可
（``<AstrBot 目录>/backend/python/python.exe tests/test_package.py``）。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_NAME = "astrbot_plugin_context_usage"

try:
    import astrbot  # noqa: F401

    HAS_ASTRBOT = True
except Exception:  # noqa: BLE001
    HAS_ASTRBOT = False


def _state_file(name: str) -> Path:
    """测试用的临时文件路径（直接建文件，不建目录）。"""
    path = Path(__file__).resolve().parent / f"_pkg_{name}"
    if path.exists():
        path.unlink()
    return path


class StructureTests(unittest.TestCase):
    """不依赖 AstrBot 的结构检查，任何环境都能跑。"""

    def test_required_files(self):
        for name in (
            "main.py",
            "__init__.py",
            "metadata.yaml",
            "_conf_schema.json",
            "README.md",
            "CHANGELOG.md",
        ):
            self.assertTrue((PLUGIN_ROOT / name).is_file(), f"缺少 {name}")

    def test_views_entry_exists(self):
        entry = PLUGIN_ROOT / "views" / "context-usage" / "index.html"
        self.assertTrue(entry.is_file(), "缺少视图入口 index.html")

    def test_conf_schema_is_valid(self):
        schema = json.loads(
            (PLUGIN_ROOT / "_conf_schema.json").read_text(encoding="utf-8")
        )
        self.assertIsInstance(schema, dict)
        allowed = {
            "string",
            "text",
            "int",
            "float",
            "bool",
            "object",
            "list",
            "dict",
            "file",
            "template_list",
        }
        for key, spec in schema.items():
            self.assertIn("type", spec, f"{key} 缺少 type")
            self.assertIn(spec["type"], allowed, f"{key} 的 type 非法")
            self.assertIn("description", spec, f"{key} 缺少 description")

    def test_metadata_yaml_fields(self):
        text = (PLUGIN_ROOT / "metadata.yaml").read_text(encoding="utf-8")
        for field in ("name:", "author:", "desc:", "version:"):
            self.assertIn(field, text)
        self.assertIn(PLUGIN_NAME, text)

    def test_view_name_matches_directory(self):
        text = (PLUGIN_ROOT / "metadata.yaml").read_text(encoding="utf-8")
        self.assertIn("context-usage", text)
        self.assertIn("plugin_page", text)

    def test_no_hardcoded_astrbot_paths(self):
        """插件里不应出现本机绝对路径。"""
        markers = (
            "E:" + chr(92) + "AstrBot",
            "C:" + chr(92) + "Users",
            "/" + "home" + "/",
            "/" + "opt" + "/" + "astrbot",
        )
        for path in PLUGIN_ROOT.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            content = path.read_text(encoding="utf-8")
            for marker in markers:
                self.assertNotIn(marker, content, f"{path.name} 含绝对路径 {marker}")

    def test_view_does_not_fetch_directly(self):
        """视图必须走 bridge，不能自己 fetch 宿主接口。"""
        for path in (PLUGIN_ROOT / "views").rglob("*.js"):
            content = path.read_text(encoding="utf-8")
            self.assertNotIn("fetch(", content, f"{path.name} 直接用了 fetch")
        for path in (PLUGIN_ROOT / "views").rglob("*.html"):
            content = path.read_text(encoding="utf-8")
            self.assertIn(
                "AstrBotPluginView",
                content,
                f"{path.name} 未使用 AstrBotPluginView",
            )


@unittest.skipUnless(HAS_ASTRBOT, "需要 AstrBot 运行时")
class LoaderTests(unittest.TestCase):
    """用 AstrBot 自己的加载器过一遍，确保真机能装上。"""

    def test_metadata_parsed_by_astrbot(self):
        from astrbot.core.star.star_manager import PluginManager

        metadata = PluginManager._load_plugin_metadata(str(PLUGIN_ROOT))
        self.assertIsNotNone(metadata)
        self.assertEqual(metadata.name, PLUGIN_NAME)
        self.assertEqual(metadata.version, "1.0.0")
        self.assertTrue(metadata.author)
        self.assertTrue(metadata.desc)
        names = [view.name for view in metadata.views]
        self.assertEqual(names, ["context-usage"])
        self.assertEqual(metadata.views[0].target, "plugin_page")

    def test_dependency_check_clean(self):
        from astrbot.core.star.star_manager import PluginManager

        metadata = PluginManager._load_plugin_metadata(str(PLUGIN_ROOT))
        # 插件不依赖其它插件：metadata.yaml 里没有 dependencies 字段
        self.assertFalse(getattr(metadata, "dependencies", None))

    def test_conf_schema_accepted_by_config(self):
        from astrbot.core.config.astrbot_config import AstrBotConfig

        schema = json.loads(
            (PLUGIN_ROOT / "_conf_schema.json").read_text(encoding="utf-8")
        )
        path = _state_file("conf.json")
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        path.write_text("{}", encoding="utf-8")
        config = AstrBotConfig(config_path=str(path), schema=schema)
        self.assertIn("enabled", config)
        self.assertTrue(config["enabled"])
        self.assertEqual(config["low_hit_rate"], 0.3)
        self.assertEqual(config["max_records"], 2000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
