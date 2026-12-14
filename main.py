# -*- coding: utf-8 -*-
"""astrbot_plugin_context_usage —— 会话上下文与缓存命中观测。

实时观测：
- 每个会话当前的上下文长度、上下文窗口占用率、历史峰值
- 全局缓存命中率、最近 N 次调用的滚动命中率
- 每一轮对话（一条用户消息触发的全部模型调用）的缓存命中率

数据来源：
- ``@filter.on_llm_request`` 拿到 ProviderRequest（上下文、system prompt、模型）
- ``@filter.on_llm_response`` 拿到 LLMResponse.usage（真实 token 与缓存命中数）

WebUI 可视化面板见 ``views/context-usage/``，后端接口见 ``api.py``。

指令（默认唤醒前缀 ``/``）::

    /ctx            查看当前会话与全局摘要
    /ctx top [N]    按上下文长度排行的会话
    /ctx panel      面板地址
    /ctx reset      清空统计（管理员）
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star, StarTools

from . import ledger as _ledger
from . import payloads
from .monitor import (
    ContextMonitor,
    MonitorConfig,
    RoundRecord,
    estimate_context_tokens,
)

PLUGIN_NAME = "astrbot_plugin_context_usage"
PLUGIN_VERSION = "1.0.0"

# 事件 extra 上挂载本次请求观测元数据的键
_META_KEY = "_context_usage_meta"

HELP_TEXT = """【上下文观测】
/ctx — 当前会话 + 全局摘要
/ctx top [N] — 上下文长度排行（默认 10）
/ctx turn — 最近几轮的缓存命中率
/ctx backfill — 从 AstrBot 账本重新拉取最近记录（管理员）
/ctx panel — 面板地址
/ctx reset — 清空统计（管理员）
"""


def _fmt_int(value: int | float) -> str:
    """把 12345 显示成 12,345。"""
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "0"


def _fmt_pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def _short(text: str, limit: int = 46) -> str:
    text = str(text or "").strip() or "(未知会话)"
    return text if len(text) <= limit else text[: limit - 1] + "…"


class ContextUsagePlugin(Star):
    """实时观测各会话上下文长度与缓存命中率。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.version = PLUGIN_VERSION
        self.config = config if config is not None else {}
        # 延迟解析数据目录：关掉持久化时不去创建目录（测试与只读部署都更干净）
        self._data_dir: Path | None = None
        self._data_dir_resolved = False
        self.monitor = ContextMonitor(
            MonitorConfig(
                max_records=self._get_int("max_records", 2000, 100, 100000),
                max_turns=self._get_int("max_turns", 500, 50, 20000),
                max_sessions=self._get_int("max_sessions", 500, 20, 20000),
                series_points=self._get_int("series_points", 240, 30, 2000),
                low_hit_rate=self._get_float("low_hit_rate", 0.3),
                high_usage=self._get_float("high_usage", 0.85),
                enabled=bool(self._get("enabled", True)),
                no_cache_models=self._get_list("no_cache_models", ()),
                limit_resolver=self._limit_for_model,
            ),
            state_path=self._state_path(),
        )
        self._save_task: asyncio.Task | None = None
        self._ledger_task: asyncio.Task | None = None
        self._ledger_cursor: float = 0.0
        self._api = None
        self._panel_prefs_memo: dict = {}
        self._register_web_api()

    # ------------------------------------------------------------------ 账本
    def _db_path(self) -> Path | None:
        """AstrBot 的 SQLite 数据库路径，用于读请求账本。

        ``DB_PATH`` 是相对数据目录拼出来的，取值依赖进程启动时的工作目录；
        在某些部署方式（便携版、被别的进程拉起）下可能指向错误位置。所以
        这里除了它还要试几个候选，并且**只接受真的存在且有账本表**的那个。
        """
        candidates: list[Path] = []
        try:
            from astrbot.core.config.default import DB_PATH

            candidates.append(Path(DB_PATH))
        except Exception:  # noqa: BLE001
            pass
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path

            base = Path(get_astrbot_data_path())
            candidates.append(base / "data_v4.db")
            candidates.append(base / "data_v3.db")
        except Exception:  # noqa: BLE001
            pass
        # 最可靠的一条：插件自己的数据目录是 <AstrBot 数据目录>/plugin_data/<插件名>，
        # 往上两层就是 AstrBot 数据目录。前两个候选都可能被 cwd 带偏，这条不会。
        data_dir = self._data_dir_of()
        if data_dir is not None:
            try:
                root = data_dir.parent.parent
                candidates.append(root / "data_v4.db")
                candidates.append(root / "data_v3.db")
            except (AttributeError, IndexError):
                pass

        # 便携版 / 安装版 / 用户目录版都可能。DB_PATH 与数据目录都可能被
        # cwd 带偏，所以按「常见布局」再猜一轮，最后才用真实探测收尾。
        home_data = Path.home() / ".astrbot" / "data"
        for name in ("data_v4.db", "data_v3.db"):
            candidates.append(home_data / name)
        # AstrBot 便携版：<安装目录>/data/data_v4.db
        try:
            import importlib.util

            spec = importlib.util.find_spec("astrbot")
            if spec and spec.origin:
                pkg_root = Path(spec.origin).resolve().parent.parent
                for name in ("data_v4.db", "data_v3.db"):
                    candidates.append(pkg_root / "data" / name)
        except Exception:  # noqa: BLE001
            pass

        for path in candidates:
            try:
                if path.is_file() and _ledger.has_ledger(path):
                    return path
            except OSError:
                continue
        # 都没命中时返回第一个存在的文件（至少 hook 路径还能工作）
        for path in candidates:
            try:
                if path.is_file():
                    return path
            except OSError:
                continue
        return None

    def _sync_ledger(self) -> int:
        """把账本里的新请求并入统计。

        这是对 ``on_llm_response`` 漏记的补齐：那个钩子只在最终回复时触发，
        tool loop 中间带工具调用的请求不会触发它。

        Returns:
            int: 新增或修正的记录条数。
        """
        db_path = self._db_path()
        if db_path is None or not _ledger.has_ledger(db_path):
            return 0
        # 首次运行回看 10 分钟，之后从上次游标续读
        since = self._ledger_cursor or (time.time() - 600)
        rows = _ledger.fetch_since(db_path, since)
        if not rows:
            return 0
        changed = self.monitor.merge_ledger(rows)
        self._ledger_cursor = max(row["ts"] for row in rows)
        if changed:
            logger.debug("上下文观测：从账本补齐 %d 条请求。", changed)
        return changed

    async def _ledger_loop(self, interval: int) -> None:
        try:
            while True:
                await asyncio.sleep(interval)
                try:
                    await asyncio.to_thread(self._sync_ledger)
                except Exception:  # noqa: BLE001
                    logger.debug("上下文观测：账本同步失败。", exc_info=True)
        except asyncio.CancelledError:
            raise

    # ------------------------------------------------------------------ 回填
    def backfill(self, limit: int | None = None) -> dict:
        """重新从账本拉取最近的调用记录，覆盖当前统计。

        与定时同步的区别：

        - 定时同步只补「游标之后」的新请求，历史缺口永远补不回来
        - 回填无视游标，直接取账本里最新的记录，**先清空再重建**

        为什么必须清空：账本记录和 hook 记录按 (umo, ts) 邻近去重，如果不清空，
        已经存在的记录会被当成「已并入」跳过，而旧记录里那些漏记的
        tool loop 步骤也补不回来 —— 结果是「按了回填但数字没变」。

        **按会话配额取，不是总共取 N 条。** 总共取会让活跃会话挤掉其他会话的
        全部记录，回填完只剩一两个会话有数据、其余点开是空的，面板看着很乱。
        现在每个会话各取最近 ``per_session_limit`` 条（默认 30）。

        Args:
            limit: 每个会话保留多少条；None 时用配置的
                ``backfill_per_session``（默认 30）。

        Returns:
            dict: ``{"restored", "requests", "available", "pruned",
                "per_session"}``。
        """
        db_path = self._db_path()
        if db_path is None or not _ledger.has_ledger(db_path):
            return {"restored": 0, "requests": 0, "available": 0, "error": "找不到账本"}

        # 每个会话各取最近 N 条，避免活跃会话把其他会话挤空
        if limit is None:
            limit = self._get_int("backfill_per_session", 30, 1, 2000)
        limit = max(1, int(limit))
        rows = _ledger.fetch_recent_per_session(db_path, per_session=limit)
        available = _ledger.count_rows(db_path)
        if not rows:
            return {"restored": 0, "requests": 0, "available": available,
                    "per_session": limit}

        # 先记下「当前会话表里有、但马上要重建出来的记录里没有」的会话。
        # 必须在 reset() 之前取：reset 会清空会话表，之后就没法知道哪些是
        # 需要报给用户的孤儿会话了。
        orphan_before = {
            s["umo"] for s in self.monitor.session_list(200)
        }

        # 清空后账本键一并清掉（reset 里做了），否则幂等键会挡住所有回填
        self.monitor.reset()
        restored = self.monitor.merge_ledger(rows)

        # 重建语义要完整：清掉「会话表里有、但记录里一条都没有」的会话。
        # 否则面板上会留着一批点开是空的选项（记录只保留 max_records 条，
        # 更早的会话必然没有明细了）。
        alive = {r["umo"] or "" for r in self.monitor.recent_records(len(rows))}
        pruned = len(orphan_before - alive)
        self.monitor.prune_orphan_sessions()
        self._ledger_cursor = max(row["ts"] for row in rows)
        self.monitor.save()
        logger.info(
            "上下文观测：已回填 %d 条账本记录（读取 %d 条，账本共 %d 条，清掉 %d 个空会话）。",
            restored,
            len(rows),
            available,
            pruned,
        )
        return {
            "restored": restored,
            "requests": len(rows),
            "available": available,
            "pruned": pruned,
            "per_session": limit,
        }

    # ------------------------------------------------------------------ 配置
    def _data_dir_of(self) -> Path | None:
        """插件数据目录，只在需要落盘时解析一次。"""
        if not self._data_dir_resolved:
            self._data_dir_resolved = True
            try:
                self._data_dir = StarTools.get_data_dir(PLUGIN_NAME)
            except Exception:  # noqa: BLE001 - 目录不可用时退化为不持久化
                logger.warning("上下文观测：数据目录不可用，本次运行不落盘。")
                self._data_dir = None
        return self._data_dir

    def _persist(self) -> bool:
        if not bool(self._get("persist", True)):
            return False
        return self._data_dir_of() is not None

    def _state_path(self) -> Path | None:
        """状态文件路径；不落盘时返回 None。"""
        if not self._persist():
            return None
        data_dir = self._data_dir_of()
        return (data_dir / "state.json") if data_dir else None

    # ------------------------------------------------------------------ 面板偏好
    #
    # 宿主把插件视图放在 <iframe sandbox="allow-scripts allow-forms
    # allow-downloads"> 里，没有 allow-same-origin —— origin 是 opaque，
    # 视图里的 localStorage 一碰就抛 SecurityError。所以偏好必须存后端。

    async def get_panel_prefs(self) -> dict:
        """读取面板偏好；从没存过时返回默认值。"""
        try:
            raw = await self.get_kv_data(payloads.PREFERENCE_KEY, None)
        except Exception:  # noqa: BLE001 - KV 不可用时降级到内存
            raw = None
        if raw is None:
            raw = self._panel_prefs_memo
        return payloads.normalize_prefs(raw)

    async def save_panel_prefs(self, prefs: dict) -> None:
        """保存面板偏好。KV 不可用时退化为进程内存，至少本次运行有效。"""
        normalized = payloads.normalize_prefs(prefs)
        self._panel_prefs_memo = normalized
        try:
            await self.put_kv_data(payloads.PREFERENCE_KEY, normalized)
        except Exception:  # noqa: BLE001
            logger.debug("上下文观测：偏好写入 KV 失败，改用内存。", exc_info=True)

    def _get(self, key: str, default=None):
        try:
            if key in self.config:
                return self.config[key]
        except Exception:  # noqa: BLE001
            pass
        return default

    def _get_int(self, key: str, default: int, low: int, high: int) -> int:
        try:
            value = int(self._get(key, default))
        except (TypeError, ValueError):
            return default
        return max(low, min(high, value))

    def _get_float(self, key: str, default: float) -> float:
        try:
            value = float(self._get(key, default))
        except (TypeError, ValueError):
            return default
        return max(0.0, min(1.0, value))

    def _get_list(self, key: str, default: tuple[str, ...]) -> tuple[str, ...]:
        """取一个字符串列表配置（也接受逗号分隔的字符串）。

        配置面板里没有原生的「字符串列表」控件，用户可能填成
        ``glm-4.6v-flash, glm-5.3-flash``，所以两种写法都要认。
        """
        raw = self._get(key, None)
        if raw is None:
            return default
        if isinstance(raw, str):
            items = raw.replace("\n", ",").split(",")
        elif isinstance(raw, (list, tuple)):
            items = list(raw)
        else:
            return default
        out = tuple(str(item).strip() for item in items if str(item).strip())
        return out or default

    def _get_dict(self, key: str) -> dict:
        """取一个「模型名 → 数值」的映射配置。

        支持三种写法，因为配置面板的输入控件不统一：

        - dict：``{"deepseek-flash": 131072}``
        - JSON 字符串：``'{"deepseek-flash": 131072}'``
        - 每行一条：``deepseek-flash:131072``（也接受 ``,`` 或 ``=`` 分隔）

        Returns:
            dict: 解析出来的映射；解析不了时返回空 dict（不抛错）。
        """
        raw = self._get(key, None)
        if not raw:
            return {}
        if isinstance(raw, dict):
            return dict(raw)
        if isinstance(raw, (list, tuple)):
            text = "\n".join(str(item) for item in raw)
        else:
            text = str(raw)

        text = text.strip()
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
                return dict(parsed) if isinstance(parsed, dict) else {}
            except ValueError:
                return {}

        out: dict[str, int] = {}
        for line in text.replace(";", "\n").splitlines():
            for sep in (":", "=", ","):
                if sep in line:
                    name, _, value = line.partition(sep)
                    name = name.strip()
                    if not name:
                        continue
                    try:
                        out[name] = int(float(value.strip()))
                    except (TypeError, ValueError):
                        continue
                    break
        return out

    # ------------------------------------------------------------------ Web API
    def _register_web_api(self) -> None:
        """注册可视化面板接口，失败不影响插件主功能。"""
        try:
            from .api import DashboardApi
        except Exception as exc:  # noqa: BLE001
            logger.warning("上下文观测：面板接口不可用（%s）。", exc)
            return
        try:
            self._api = DashboardApi(self)
            for route, handler, methods, desc in self._api.routes():
                self.context.register_web_api(route, handler, methods, desc)
            logger.info("上下文观测：已注册 %d 个面板接口。", len(self._api.routes()))
        except Exception as exc:  # noqa: BLE001
            logger.warning("上下文观测：注册面板接口失败（%s）。", exc)
            self._api = None

    # ------------------------------------------------------------------ 生命周期
    async def initialize(self) -> None:
        interval = self._get_int("save_interval_seconds", 120, 10, 3600)
        if self._persist() and interval > 0:
            self._save_task = asyncio.create_task(self._save_loop(interval))

        # 账本同步：补齐 on_llm_response 漏掉的 tool loop 中间请求
        ledger_interval = self._get_int("ledger_sync_seconds", 20, 5, 600)
        if ledger_interval > 0:
            self._ledger_task = asyncio.create_task(self._ledger_loop(ledger_interval))

        logger.info(
            "上下文观测：已启动（持久化 %s，记录上限 %d，账本同步 %ds）。",
            "开启" if self._persist() else "关闭",
            self.monitor.config.max_records,
            ledger_interval,
        )

    async def terminate(self) -> None:
        for task in (self._save_task, self._ledger_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
        self._save_task = None
        self._ledger_task = None
        # 卸载前补最后一把，避免刚聊完的请求还没进统计
        try:
            await asyncio.to_thread(self._sync_ledger)
        except Exception:  # noqa: BLE001
            logger.debug("上下文观测：退出前账本同步失败。", exc_info=True)
        if self._persist():
            self.monitor.save()

    async def _save_loop(self, interval: int) -> None:
        try:
            while True:
                await asyncio.sleep(interval)
                self.monitor.save()
        except asyncio.CancelledError:
            raise

    # ------------------------------------------------------------------ 上下文窗口
    def _limit_for_model(self, model: str) -> int:
        """按模型名解析上下文窗口（不依赖会话/provider 实例）。

        这是给账本回填用的：账本记录里没有窗口字段，而回填时会话表刚被
        清空、拿不到任何已有状态，只能按模型名查。

        顺序（先精确后模糊）：

        1. 插件配置里手填的 ``model_context_limits``（如 ``deepseek-flash:131072``）
        2. AstrBot 内置模型元数据（models.dev）
        3. 插件配置兜底 ``fallback_max_context_tokens``

        第 1 步是必要的：AstrBot 内置元数据里没有的模型（很多国内网关的
        别名）解析出来就是 0，占用率会全部显示 ``—``。

        Args:
            model: 模型名，例如 ``deepseek-flash``。

        Returns:
            int: 窗口大小；未知时 0。
        """
        if not model:
            return 0
        # 1. 手填映射（大小写无关，允许模型名是配置键的子串）
        mapping = self._get_dict("model_context_limits")
        if mapping:
            key = model.strip().lower()
            for raw_key, raw_value in mapping.items():
                token = str(raw_key or "").strip().lower()
                if not token:
                    continue
                if key == token or token in key:
                    try:
                        value = int(raw_value)
                    except (TypeError, ValueError):
                        continue
                    if value > 0:
                        return value
        # 2. AstrBot 内置元数据
        try:
            from astrbot.core.utils.llm_metadata import LLM_METADATAS

            info = LLM_METADATAS.get(model)
            if info:
                limit = int((info.get("limit") or {}).get("context") or 0)
                if limit > 0:
                    return limit
        except Exception:  # noqa: BLE001
            pass
        # 3. 兜底
        return self._get_int("fallback_max_context_tokens", 0, 0, 4_000_000)

    def _context_limit(self, event: AstrMessageEvent, umo: str) -> tuple[str, str, int]:
        """解析 provider id、模型名与上下文窗口大小。

        Returns:
            tuple: (provider_id, model, context_limit)；未知时为空串 / 0。
        """
        provider_id = ""
        model = str(event.get_extra("_agent_chat_model") or "")
        limit = 0
        provider = None
        try:
            provider = self.context.get_using_provider(umo)
        except Exception:  # noqa: BLE001 - 会话级模型偏好可能抛错
            provider = None
        if provider is None:
            return provider_id, model, limit
        try:
            meta = provider.meta()
            provider_id = str(getattr(meta, "id", "") or "")
            model = model or str(getattr(meta, "model", "") or "")
        except Exception:  # noqa: BLE001
            pass
        try:
            limit = int(provider.provider_config.get("max_context_tokens") or 0)
        except Exception:  # noqa: BLE001
            limit = 0
        if limit <= 0 and model:
            try:
                from astrbot.core.utils.llm_metadata import LLM_METADATAS

                info = LLM_METADATAS.get(model)
                if info:
                    limit = int((info.get("limit") or {}).get("context") or 0)
            except Exception:  # noqa: BLE001
                limit = 0
        if limit <= 0:
            limit = self._get_int("fallback_max_context_tokens", 0, 0, 4_000_000)
        return provider_id, model, max(0, limit)

    # ------------------------------------------------------------------ 钩子
    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        """记录本次请求的元数据，供 on_llm_response 使用。"""
        if not self.monitor.config.enabled:
            return
        meta = event.get_extra(_META_KEY)
        if not isinstance(meta, dict):
            meta = {
                "turn_id": self._new_turn_id(event),
                "step": 0,
            }
            event.set_extra(_META_KEY, meta)
        meta["step"] = int(meta.get("step") or 0) + 1
        meta["request"] = req
        # 每次请求单独记开始时间。不能用「turn 的开始时间」：一轮里 tool loop
        # 会有多步，每步都是一次独立请求，账本也按每次请求记一行。
        # 这个时间要拿去和账本的 created_at 对齐（那边也是请求开始时间），
        # 否则同一次请求会被当成两条重复计量。
        meta["request_started"] = time.time()
        meta["started"] = meta.get("started") or meta["request_started"]
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        meta["umo"] = umo

    @filter.on_llm_response()
    async def on_llm_response(self, event: AstrMessageEvent, resp: LLMResponse) -> None:
        """把一次调用的 token 用量写入统计。

        注意：这个钩子只在**最终回复**时触发。agent 的 tool loop 里带工具
        调用的中间步骤不会触发它，那些请求由账本同步补齐（见 ``_sync_ledger``）。
        """
        if not self.monitor.config.enabled:
            return
        try:
            record = self._build_record(event, resp)
        except Exception:  # noqa: BLE001 - 统计失败绝不影响消息流程
            logger.debug("上下文观测：记录失败。", exc_info=True)
            return
        if record is not None:
            self.monitor.record(record)
        # 顺带补一次账本，让同一轮里被漏掉的中间请求尽快出现
        try:
            await asyncio.to_thread(self._sync_ledger)
        except Exception:  # noqa: BLE001
            logger.debug("上下文观测：钩子内账本同步失败。", exc_info=True)

    def _new_turn_id(self, event: AstrMessageEvent) -> str:
        message_id = ""
        try:
            message_id = str(getattr(event.message_obj, "message_id", "") or "")
        except Exception:  # noqa: BLE001
            message_id = ""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        return f"{umo}#{message_id or uuid.uuid4().hex[:8]}"

    def _build_record(
        self, event: AstrMessageEvent, resp: LLMResponse
    ) -> RoundRecord | None:
        """从 hook 参数构造一条记录。"""
        meta = event.get_extra(_META_KEY) or {}
        if not isinstance(meta, dict):
            meta = {}
        umo = str(meta.get("umo") or getattr(event, "unified_msg_origin", "") or "")
        req = meta.get("request")
        provider_id, model, limit = self._context_limit(event, umo)

        usage = getattr(resp, "usage", None)
        input_other = int(getattr(usage, "input_other", 0) or 0)
        input_cached = int(getattr(usage, "input_cached", 0) or 0)
        output = int(getattr(usage, "output", 0) or 0)
        estimated = False

        context_tokens = input_other + input_cached
        if context_tokens <= 0:
            # provider 没回传 usage：用请求内容本地估算，并尽量复用
            # provider 自己给出的上下文估计（context_token_usage）。
            estimated = True
            hint = int(getattr(resp, "context_token_usage", 0) or 0)
            if hint > 0:
                context_tokens = hint
            elif req is not None:
                context_tokens = estimate_context_tokens(
                    system_prompt=str(getattr(req, "system_prompt", "") or ""),
                    contexts=getattr(req, "contexts", None),
                    prompt=getattr(req, "prompt", None),
                )
            input_other = context_tokens

        if context_tokens <= 0 and output <= 0:
            return None

        return RoundRecord(
            # 用请求**开始**时间，与 AstrBot 账本 created_at 的语义对齐。
            # 账本在 attempt() 进入时取 datetime.now(UTC)，如果这里用响应
            # 结束时间，一次慢请求（几秒）就会超出 3 秒去重容差，同一次
            # 请求被记成两条 —— 这正是「token 重复计量」的成因。
            ts=float(meta.get("request_started") or time.time()),
            umo=umo,
            turn_id=str(meta.get("turn_id") or ""),
            provider_id=provider_id,
            model=model,
            input_other=input_other,
            input_cached=input_cached,
            output=output,
            context_tokens=context_tokens,
            context_limit=limit,
            estimated=estimated,
            step=int(meta.get("step") or 1),
        )

    # ------------------------------------------------------------------ 指令
    @filter.command("ctx")
    async def cmd_ctx(self, event: AstrMessageEvent):  # noqa: D401
        """上下文与缓存观测摘要。"""
        args = self._split_args(event)
        sub = args[0].lower() if args else ""

        if sub in ("panel", "面板"):
            yield event.plain_result(self._panel_hint(event))
            return
        if sub in ("reset", "清空"):
            if not self._is_admin(event):
                yield event.plain_result("只有管理员可以清空统计。")
                return
            self.monitor.reset()
            self.monitor.save()
            yield event.plain_result("已清空上下文观测统计。")
            return
        if sub in ("backfill", "回填"):
            if not self._is_admin(event):
                yield event.plain_result("只有管理员可以回填统计。")
                return
            try:
                result = self.backfill()
            except Exception as exc:  # noqa: BLE001
                logger.error("上下文观测：账本回填失败。", exc_info=True)
                yield event.plain_result(f"回填失败：{exc}")
                return
            if result.get("error"):
                yield event.plain_result(f"回填失败：{result['error']}")
                return
            totals = self.monitor.totals()
            yield event.plain_result(
                f"已从账本回填 {result['restored']} 条请求"
                f"（账本共 {result['available']} 条，本次读取 {result['requests']} 条）。\n"
                f"当前累计 {_fmt_int(totals['calls'])} 次调用 / "
                f"{_fmt_int(totals['turns'])} 轮，"
                f"命中率 {_fmt_pct(totals['hit_rate'])}"
            )
            return
        if sub in ("top", "排行"):
            limit = 10
            if len(args) > 1:
                try:
                    limit = max(1, min(50, int(args[1])))
                except ValueError:
                    limit = 10
            yield event.plain_result(self._render_top(limit))
            return
        if sub in ("turn", "轮次"):
            yield event.plain_result(self._render_turns())
            return
        if sub in ("help", "-h", "--help", "帮助"):
            yield event.plain_result(HELP_TEXT)
            return
        yield event.plain_result(self._render_summary(event))

    def _split_args(self, event: AstrMessageEvent) -> list[str]:
        try:
            text = event.get_message_str() or ""
        except Exception:  # noqa: BLE001
            text = ""
        parts = text.strip().split()
        return parts[1:] if len(parts) > 1 else []

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        try:
            if getattr(event, "is_admin", None):
                return bool(event.is_admin())
        except Exception:  # noqa: BLE001
            pass
        try:
            for key in ("is_admin", "role", "sender_role"):
                value = event.get_extra(key)
                if value:
                    return True
        except Exception:  # noqa: BLE001
            pass
        return True  # 默认放行：观测数据本身不含敏感内容

    def _render_summary(self, event: AstrMessageEvent) -> str:
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        totals = self.monitor.totals()
        detail = self.monitor.session_detail(umo, limit=1)
        session = detail.get("session")
        lines = ["【上下文观测】"]
        if session:
            limit = session.get("context_limit") or 0
            usage = session.get("usage_ratio") or 0
            bar = self._bar(usage)
            window = _fmt_int(limit) if limit else "未知"
            lines.append(
                f"本会话上下文：{_fmt_int(session['context_tokens'])} / {window} "
                f"{bar} {_fmt_pct(usage)}"
            )
            lines.append(
                f"本会话峰值：{_fmt_int(session['peak_context_tokens'])}"
                f"，调用 {session['calls']} 次"
            )
            lines.append(f"本会话缓存命中：{_fmt_pct(session['hit_rate'])}")
            if session.get("last_estimated"):
                lines.append("（该会话最近一次 usage 缺失，数字为本地估算）")
        else:
            lines.append(f"本会话还没有模型调用记录。")
        lines.append("――――")
        lines.append(
            f"全局缓存命中：{_fmt_pct(totals['hit_rate'])}"
            f"（缓存 {_fmt_int(totals['input_cached'])} / 输入 {_fmt_int(totals['input_total'])}）"
        )
        lines.append(
            f"最近 {min(20, totals['calls']) or 0} 次命中："
            f"{_fmt_pct(self.monitor.recent_hit_rate(20))}"
        )
        lines.append(
            f"累计：{totals['calls']} 次调用 / {totals['turns']} 轮 / "
            f"{totals['sessions']} 个会话"
        )
        lines.append("更多：/ctx top、/ctx turn、/ctx panel")
        return "\n".join(lines)

    def _render_top(self, limit: int) -> str:
        sessions = self.monitor.session_list(limit)
        if not sessions:
            return "还没有任何会话记录。"
        lines = [f"【上下文排行 Top {len(sessions)}】"]
        for idx, item in enumerate(sessions, 1):
            limit_tokens = item.get("context_limit") or 0
            window = _fmt_int(limit_tokens) if limit_tokens else "?"
            lines.append(
                f"{idx}. {_short(item['umo'])} — "
                f"{_fmt_int(item['context_tokens'])}/{window} "
                f"({_fmt_pct(item.get('usage_ratio') or 0)}) "
                f"命中 {_fmt_pct(item['hit_rate'])}"
            )
        return "\n".join(lines)

    def _render_turns(self) -> str:
        turns = self.monitor.turn_list(8)
        if not turns:
            return "还没有任何轮次记录。"
        lines = ["【最近几轮缓存命中】"]
        for item in turns:
            lines.append(
                f"{_short(item['turn_id'], 40)} — "
                f"{item['calls']} 次调用，命中 {_fmt_pct(item['hit_rate'])}"
                f"，上下文 {_fmt_int(item['context_tokens'])}"
            )
        return "\n".join(lines)

    @staticmethod
    def _bar(ratio: float, width: int = 10) -> str:
        ratio = max(0.0, min(1.0, float(ratio or 0)))
        filled = int(round(ratio * width))
        return "█" * filled + "░" * (width - filled)

    def _panel_hint(self, event: AstrMessageEvent) -> str:
        return (
            "可视化面板：AstrBot WebUI → 插件 → 上下文与缓存观测 → 「观测面板」。\n"
            "面板里有实时上下文排行、全局/每轮缓存命中曲线与最近调用明细。"
        )
