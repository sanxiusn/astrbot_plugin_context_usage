# -*- coding: utf-8 -*-
"""本地联调服务：不启动 AstrBot，也能用真接口 + 假数据开发前端。

用法（在插件根目录）::

    python dev/mock_server.py                 # http://127.0.0.1:8765
    python dev/mock_server.py --port 9000
    python dev/mock_server.py --no-live       # 不自动追加新数据

它会做四件事：

1. 用 ``dev/mock/fakedata.py`` 造一份和真机字段一致的统计
2. **直接复用** ``payloads.py`` 组装响应，字段永不漂移
3. 把 ``views/context-usage/`` 当静态目录托管
4. 注入 ``dev/mock/bridge-mock.js``，在浏览器里伪造
   ``window.AstrBotPluginView``，所以视图代码一行都不用改

打开 http://127.0.0.1:8765/views/context-usage/index.html 即可。
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_ROOT))
sys.path.insert(0, str(PLUGIN_ROOT / "dev" / "mock"))

import fakedata  # noqa: E402
import payloads  # noqa: E402

VIEWS_ROOT = PLUGIN_ROOT / "views"
BRIDGE_MOCK = PLUGIN_ROOT / "dev" / "mock" / "bridge-mock.js"

ROUTES: dict[str, tuple[str, str]] = {
    # 路径后缀 -> (方法, payloads 函数名)
    "meta": ("GET", "meta_payload"),
    "overview": ("GET", "overview_payload"),
    "sessions": ("GET", "sessions_payload"),
    "session": ("GET", "session_payload"),
    "records": ("GET", "records_payload"),
    "turns": ("GET", "turns_payload"),
    "models": ("GET", "models_payload"),
    "series": ("GET", "series_payload"),
    "export": ("GET", "export_csv"),
    "prefs": ("GET", "prefs_payload"),
    "prefs/save": ("POST", "save_prefs"),
    "backfill": ("POST", "backfill"),
    "reset": ("POST", "reset"),
}


def _int(value, default: int, low: int, high: int) -> int:
    try:
        parsed = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, parsed))


class State:
    """进程内共享的假数据与开关。"""

    def __init__(self, live: bool = True) -> None:
        self.monitor = fakedata.build()
        self.live = live
        self.lock = threading.Lock()
        self.version = payloads.PLUGIN_VERSION
        # 模拟插件后端的 KV 存储：偏好存在服务端，不在浏览器
        self.prefs: dict = {}

    def tick(self) -> None:
        if not self.live:
            return
        with self.lock:
            fakedata.refresh(self.monitor, count=1)


def _build_body(state: State, name: str, query: dict[str, list[str]]):
    """按接口名组装响应体。"""
    monitor = state.monitor
    first = lambda key, default=None: (query.get(key) or [default])[0]  # noqa: E731
    # 两个筛选条件：空串一律当「不筛」
    umo = (first("umo") or "").strip() or None
    model = (first("model") or "").strip() or None

    if name == "meta":
        return payloads.meta_payload(monitor, version=state.version)
    if name == "overview":
        return payloads.overview_payload(
            monitor,
            sessions=_int(first("sessions"), 60, 1, 500),
            records=_int(first("records"), 60, 1, 500),
            version=state.version,
            umo=umo,
            model=model,
            chart=(first("chart") or "call"),
        )
    if name == "sessions":
        return payloads.sessions_payload(
            monitor, _int(first("limit"), 100, 1, 500), umo, model
        )
    if name == "session":
        if not umo:
            return {"__error__": ("缺少参数 umo", 400)}
        return payloads.session_payload(
            monitor, umo, _int(first("limit"), 60, 1, 500), model
        )
    if name == "records":
        return payloads.records_payload(
            monitor, _int(first("limit"), 100, 1, 500), umo, model
        )
    if name == "turns":
        return payloads.turns_payload(
            monitor, _int(first("limit"), 40, 1, 500), umo, model
        )
    if name == "models":
        return payloads.models_payload(monitor, _int(first("limit"), 100, 1, 500))
    if name == "series":
        return payloads.series_payload(
            monitor,
            _int(first("points"), 240, 2, 2000),
            umo,
            model,
            by_turn=(first("by") or "") == "turn",
        )
    if name == "export":
        return payloads.export_csv(
            monitor, _int(first("limit"), 1000, 1, 500), umo, model
        )
    if name == "prefs":
        return payloads.prefs_payload(state.prefs)
    if name == "backfill":
        # 真机从账本重建；mock 里没有账本，用假数据重建一次模拟同样的效果
        before = monitor.totals()["calls"]
        fakedata.rebuild(monitor)
        return {
            "restored": monitor.totals()["calls"],
            "requests": monitor.totals()["calls"],
            "available": monitor.totals()["calls"],
            "previous": before,
        }
    if name == "reset":
        return {"status": "ok"}
    return {"__error__": (f"未知接口 {name}", 404)}


class Handler(BaseHTTPRequestHandler):
    state: State
    server_version = "AstrBotMock/1.0"

    def log_message(self, fmt, *args):  # noqa: A003
        sys.stderr.write("[mock] " + fmt % args + "\n")

    # ------------------------------------------------------------------ 工具
    def _send(self, status: int, body: bytes, content_type: str, extra=None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _error(self, message: str, status: int = 400) -> None:
        self._json({"status": "error", "message": message, "data": None}, status)

    # ------------------------------------------------------------------ 路由
    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self.send_response(302)
            self.send_header("Location", "/views/context-usage/index.html")
            self.end_headers()
            return

        if path.startswith("/api/plug/astrbot_plugin_context_usage/"):
            name = path.rsplit("/", 1)[-1]
            if path.endswith("/prefs/save"):
                name = "prefs/save"
            method, _ = ROUTES.get(name, ("GET", ""))
            if method != "GET":
                self._error("该方法需要使用 POST", 405)
                return
            self._handle_api(name, query)
            return

        self._serve_static(path)

    def do_POST(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""

        if path.startswith("/api/plug/astrbot_plugin_context_usage/"):
            name = path.rsplit("/", 1)[-1]
            # prefs/save 带斜杠，取后两段
            if path.endswith("/prefs/save"):
                name = "prefs/save"
            method, _ = ROUTES.get(name, ("GET", ""))
            if method != "POST":
                self._error("该方法需要使用 GET", 405)
                return
            self._handle_api(name, query, body)
            return
        self._error("未找到路由", 404)

    def _handle_api(self, name: str, query, body: bytes = b"") -> None:
        if name not in ROUTES:
            self._error(f"未知接口 {name}", 404)
            return

        # 保存偏好：模拟后端 KV，字段非法时同样收敛而不是报错
        if name == "prefs/save":
            try:
                payload = json.loads(body.decode("utf-8")) if body else {}
            except ValueError:
                payload = {}
            with self.state.lock:
                self.state.prefs = payloads.normalize_prefs(payload)
                saved = self.state.prefs
            self._json({"status": "ok", "prefs": saved})
            return

        with self.state.lock:
            body_data = _build_body(self.state, name, query)
            if name == "reset":
                self.state.monitor.reset()
                fakedata.refresh(self.state.monitor, count=1)
        if isinstance(body_data, dict) and "__error__" in body_data:
            message, status = body_data["__error__"]
            self._error(message, status)
            return
        if name == "export":
            data = body_data.encode("utf-8")
            self._send(
                200,
                data,
                "text/csv; charset=utf-8",
                {"Content-Disposition": 'attachment; filename="context_usage.csv"'},
            )
            return
        self._json(body_data)

    def _serve_static(self, path: str) -> None:
        rel = path.lstrip("/")
        target = (PLUGIN_ROOT / rel).resolve()
        try:
            target.relative_to(PLUGIN_ROOT)
        except ValueError:
            self._error("非法路径", 403)
            return
        if not target.is_file():
            self._error("文件不存在", 404)
            return

        data = target.read_bytes()
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if mime.startswith("text/") or mime in (
            "application/javascript",
            "application/json",
        ):
            mime += "; charset=utf-8"

        # 视图 HTML 注入 bridge 伪造层
        if target.suffix == ".html" and "views" in target.parts:
            bridge_tag = b'<script src="/dev/mock/bridge-mock.js"></script>'
            if bridge_tag not in data:
                marker = b"</head>"
                if marker in data:
                    data = data.replace(marker, bridge_tag + marker, 1)
                else:
                    data += bridge_tag
        self._send(200, data, mime)


def main() -> int:
    parser = argparse.ArgumentParser(description="AstrBot 上下文观测面板本地联调服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-live", action="store_true", help="不自动追加新数据")
    parser.add_argument("--tick", type=float, default=2.0, help="追加数据的间隔秒数")
    args = parser.parse_args()

    state = State(live=not args.no_live)
    Handler.state = state

    if state.live:
        def loop() -> None:
            while True:
                time.sleep(max(0.5, args.tick))
                state.tick()

        threading.Thread(target=loop, daemon=True).start()

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}/views/context-usage/index.html"
    print(f"[mock] 服务已启动：{url}")
    print(f"[mock] 接口前缀：http://{args.host}:{args.port}/api/plug/astrbot_plugin_context_usage/")
    print("[mock] Ctrl+C 退出")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[mock] 已退出")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
