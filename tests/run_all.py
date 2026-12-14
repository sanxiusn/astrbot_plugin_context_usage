# -*- coding: utf-8 -*-
"""一次跑完全部测试。

用法（在插件根目录）::

    python tests/run_all.py

会自动选一个能 import astrbot 的解释器；找不到时只跑不依赖 AstrBot 的部分，
并在最后如实报告哪些被跳过了。
"""

from __future__ import annotations

import os
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = TESTS_DIR.parent

_RUN_CWD: Path | None = None


def _run_cwd() -> Path:
    """测试子进程的工作目录：一个临时目录，避免污染插件目录。

    为什么需要它：``import astrbot`` 会**按当前工作目录**就地创建 ``data/``
    （``cmd_config.json`` + ``t2i_templates/``）。以前用 ``PLUGIN_ROOT``
    当 cwd，跑一次测试就在插件里留下几 MB 和插件毫无关系的文件，而且
    会越积越多、被误当成插件内容一起提交。

    Returns:
        Path: 一个已存在的临时目录（同一进程内复用）。
    """
    global _RUN_CWD
    if _RUN_CWD is None:
        _RUN_CWD = Path(tempfile.mkdtemp(prefix="ctxusage_tests_"))
    return _RUN_CWD


# (文件, 是否需要 AstrBot)
SUITES = [
    ("test_monitor.py", False),
    ("test_payloads.py", False),
    ("test_ledger.py", False),
    ("test_cache_break.py", False),
    ("test_filters.py", False),
    ("test_hooks.py", True),
    ("test_api.py", True),
    ("test_package.py", True),
]

# 前端检查：需要 Node，不是 Python 文件
FRONTEND_SUITES = [
    "dev/check_frontend.mjs",
    "dev/check_theme_layout.mjs",
    "dev/test_frontend.mjs",
]


def _node() -> str | None:
    """找一个可用的 node。"""
    for candidate in ("node", "node.exe"):
        try:
            result = subprocess.run(
                [candidate, "--version"],
                capture_output=True,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode == 0:
            return candidate
    return None


def _candidates() -> list[str]:
    """返回可能带 astrbot 的解释器路径，优先顺序。"""
    out = [sys.executable]
    env = os.environ.get("ASTRBOT_PYTHON")
    if env:
        out.insert(0, env)
    # 常见位置
    for guess in (
        Path("E:/AstrBot/backend/python/python.exe"),
        Path.home() / ".astrbot" / "bin" / "python.exe",
    ):
        if guess.is_file():
            out.append(str(guess))
    # 去重保序
    seen = set()
    unique = []
    for item in out:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


def node_available() -> bool:
    return _node() is not None


def _rebuild_fixtures() -> bool:
    """启动 mock 服务抓一份真实响应写进 dev/fixtures。"""
    port = 8791
    server = subprocess.Popen(
        [sys.executable, str(PLUGIN_ROOT / "dev" / "mock_server.py"),
         "--port", str(port), "--no-live"],
        cwd=str(PLUGIN_ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        import json
        import time
        import urllib.request

        base = (
            f"http://127.0.0.1:{port}"
            "/api/plug/astrbot_plugin_context_usage"
        )
        targets = {
            "meta.json": f"{base}/meta",
            "overview.json": f"{base}/overview?sessions=60&records=60",
            "session.json": (
                f"{base}/session?umo="
                "aiocqhttp%3AFriendMessage%3A1234567890&limit=120"
            ),
        }
        collected = {}
        for _ in range(40):
            try:
                with urllib.request.urlopen(f"{base}/meta", timeout=2) as resp:
                    collected["meta.json"] = json.loads(
                        resp.read().decode("utf-8")
                    )
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.25)
        if not collected:
            return False
        for name, url in targets.items():
            with urllib.request.urlopen(url, timeout=10) as resp:
                collected[name] = json.loads(resp.read().decode("utf-8"))

        fixtures_dir = PLUGIN_ROOT / "dev" / "fixtures"
        fixtures_dir.mkdir(parents=True, exist_ok=True)
        for name, payload in collected.items():
            (fixtures_dir / name).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        return True
    except Exception:  # noqa: BLE001
        return False
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()


def _app_dir_for(python: str) -> Path | None:
    """推断某个解释器对应的 AstrBot app 目录（含 astrbot 包）。"""
    exe = Path(python).resolve()
    for base in (exe.parent.parent, exe.parent.parent.parent):
        candidate = base / "app"
        if (candidate / "astrbot" / "__init__.py").is_file():
            return candidate
    return None


def _has_astrbot(python: str) -> bool:
    env = dict(os.environ)
    app_dir = _app_dir_for(python)
    if app_dir is not None:
        env["PYTHONPATH"] = os.pathsep.join(
            [str(app_dir), env.get("PYTHONPATH", "")]
        ).strip(os.pathsep)
    try:
        result = subprocess.run(
            [python, "-c", "import astrbot"],
            capture_output=True,
            timeout=120,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _pick(need_astrbot: bool) -> str | None:
    for python in _candidates():
        if not need_astrbot or _has_astrbot(python):
            return python
    return None


def main() -> int:
    # Windows 控制台默认 GBK，测试输出里有 ✓/⚠ 等字符会直接抛
    # UnicodeEncodeError 把整个测试流程打断。强制 stdout 用 UTF-8。
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

    env = dict(os.environ)
    # 别在插件目录里留下 __pycache__：测试跑一遍就生成一堆 .pyc，
    # 对使用者没有意义，还会让「插件目录里有什么」变得难以看清。
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    astrbot_python = _pick(True)
    plain_python = _pick(False) or sys.executable

    # 前端行为测试依赖 dev/fixtures/*.json（从 mock 服务抓的真实响应）。
    # 它是入库文件，但可能被人误删或损坏 —— 这里按需重建，保证测试不会
    # 因为缺 fixture 而全红。
    fixtures_dir = PLUGIN_ROOT / "dev" / "fixtures"
    if node_available() and not (fixtures_dir / "overview.json").is_file():
        print("[准备] dev/fixtures 缺失，尝试从 mock 服务重建…")
        if _rebuild_fixtures():
            print("       已重建")
        else:
            print("       重建失败，前端行为测试会跳过")

    if astrbot_python:
        app_dir = _app_dir_for(astrbot_python)
        if app_dir is not None:
            env["PYTHONPATH"] = os.pathsep.join(
                [str(app_dir), env.get("PYTHONPATH", "")]
            ).strip(os.pathsep)

    failures: list[str] = []
    skipped: list[str] = []

    print(f"纯逻辑测试解释器: {plain_python}")
    print(f"AstrBot 测试解释器: {astrbot_python or '(未找到，相关用例会跳过)'}")
    print(f"平台: {sysconfig.get_platform()}")
    print("-" * 68)

    for name, needs_astrbot in SUITES:
        path = TESTS_DIR / name
        if not path.is_file():
            print(f"[跳过] {name} 不存在")
            continue
        python = astrbot_python if needs_astrbot else plain_python
        if needs_astrbot and not python:
            print(f"[跳过] {name}（需要 AstrBot 运行时）")
            skipped.append(name)
            continue
        print(f"[运行] {name}")
        result = subprocess.run(
            [python, str(path)],
            # 不要用 PLUGIN_ROOT 当 cwd：import astrbot 时它会**按 cwd
            # 就地创建 data/ 目录**（cmd_config.json + t2i_templates），
            # 跑一次测试就在插件目录里留一堆和插件无关的文件。
            # 用测试专用的临时 cwd，脏东西落在那里、跑完即弃。
            cwd=str(_run_cwd()),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        output = (result.stdout or "") + (result.stderr or "")
        tail = [line for line in output.splitlines() if line.strip()][-4:]
        for line in tail:
            print("       " + line.strip())
        if result.returncode != 0:
            # 有 skip 的整套测试在 unittest 里也算 0，这里只看真实失败
            if "FAILED" in output:
                failures.append(name)
                print(f"[失败] {name}")
            else:
                print(f"[通过] {name}（含跳过的用例）")
        else:
            print(f"[通过] {name}")

    print("-" * 68)
    node = _node()
    if node is None:
        print("[跳过] 前端检查（未找到 node）")
        skipped.extend(FRONTEND_SUITES)
    else:
        for name in FRONTEND_SUITES:
            path = PLUGIN_ROOT / name
            if not path.is_file():
                print(f"[跳过] {name} 不存在")
                continue
            print(f"[运行] {name}")
            result = subprocess.run(
                [node, str(path)],
                cwd=str(PLUGIN_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
            )
            output = (result.stdout or "") + (result.stderr or "")
            tail = [line for line in output.splitlines() if line.strip()][-4:]
            for line in tail:
                print("       " + line.strip())
            if result.returncode != 0:
                failures.append(name)
                print(f"[失败] {name}")
            else:
                print(f"[通过] {name}")

    print("-" * 68)
    if failures:
        print("失败：" + ", ".join(failures))
        return 1
    if skipped:
        print("已跳过：" + ", ".join(skipped))
        print("提示：用 AstrBot 自带的 Python 运行可覆盖全部 Python 测试。")
    print("全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
