# -*- coding: utf-8 -*-
"""上下文与缓存观测的统计核心。

这个模块**只使用标准库**，不 import astrbot，目的是让统计逻辑可以脱离
AstrBot 运行环境做单元测试（``tests/test_monitor.py``）。

主要概念：

- **一次调用（RoundRecord / call）**：一次 LLM 请求。Agent 的 tool loop 里
  一轮用户消息可能触发多次调用，每次调用都会产生一条记录。
- **一回合（turn）**：同一条用户消息触发的所有调用，用 ``turn_id`` 聚合。
- **上下文长度**：这次请求实际送进模型的输入 token 数（含命中缓存的部分）。
- **缓存命中率**：``命中缓存的输入 token ÷ 全部输入 token``。
"""

from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict, deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

# ---------------------------------------------------------------------------
# 估算器：与 AstrBot 内部 EstimateTokenCounter 的系数保持一致，作为无 usage
# 返回时的兜底。
# ---------------------------------------------------------------------------

_EMOJI_RANGES = (
    (0x200D, 0x200D),
    (0x2600, 0x27BF),
    (0xFE00, 0xFE0F),
    (0x1F000, 0x1FAFF),
)


def _is_emoji(ch: str) -> bool:
    code = ord(ch)
    for low, high in _EMOJI_RANGES:
        if low <= code <= high:
            return True
    return False


def estimate_tokens(text: str) -> int:
    """粗略估算一段文本的 token 数。

    纯 ASCII 按 0.3 token/字符，中文按 0.6，emoji 按 2.0，其余按 0.3。
    与 AstrBot 的 ``EstimateTokenCounter._estimate_tokens`` 一致。

    Args:
        text: 待估算文本。

    Returns:
        int: 估算出的 token 数（非负）。
    """
    if not text:
        return 0
    if text.isascii():
        return int(len(text) * 0.3)
    cjk = emoji = 0
    for ch in text:
        if "\u4e00" <= ch <= "\u9fff":
            cjk += 1
        elif _is_emoji(ch):
            emoji += 1
    other = len(text) - cjk - emoji
    return int(cjk * 0.6 + emoji * 2.0 + other * 0.3)


def estimate_context_tokens(
    system_prompt: str = "",
    contexts: Iterable[Any] | None = None,
    prompt: str | None = None,
) -> int:
    """估算一次请求的输入上下文长度。

    只在 provider 没有回传 usage 时使用，属于兜底值。

    Args:
        system_prompt: 系统提示词。
        contexts: OpenAI 格式的历史消息列表。
        prompt: 本轮用户输入。

    Returns:
        int: 估算的输入 token 数。
    """
    total = estimate_tokens(system_prompt or "")
    for item in contexts or ():
        if isinstance(item, str):
            total += estimate_tokens(item)
            continue
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if isinstance(content, str):
            total += estimate_tokens(content)
        elif isinstance(content, (list, tuple)):
            for part in content:
                if not isinstance(part, dict):
                    continue
                kind = part.get("type")
                if kind == "text":
                    total += estimate_tokens(part.get("text") or "")
                elif kind == "image_url":
                    total += 765  # 与 AstrBot 的 IMAGE_TOKEN_ESTIMATE 一致
                elif kind == "audio_url":
                    total += 500
        for call in item.get("tool_calls") or ():
            total += estimate_tokens(json.dumps(call, ensure_ascii=False))
    total += estimate_tokens(prompt or "")
    return max(0, int(total))


# ---------------------------------------------------------------------------
# 记录
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class RoundRecord:
    """一次 LLM 调用的观测结果。"""

    ts: float = 0.0
    umo: str = ""
    turn_id: str = ""
    provider_id: str = ""
    model: str = ""
    input_other: int = 0
    """未命中缓存的输入 token。"""
    input_cached: int = 0
    """命中缓存的输入 token。"""
    output: int = 0
    context_tokens: int = 0
    """本次请求的输入上下文总长度（input_other + input_cached）。"""
    context_limit: int = 0
    """模型上下文窗口，0 表示未知。"""
    estimated: bool = False
    """True 表示 usage 缺失，数字来自本地估算。"""
    no_cache: bool = False
    """True 表示该模型结构上不做 prompt cache（免费模型 / 纯视觉模型）。"""
    step: int = 1
    """本轮用户消息里的第几次模型调用。"""
    source: str = "hook"
    """数据来源：``hook`` = on_llm_response，``ledger`` = AstrBot 请求账本。

    on_llm_response 只在最终回复时触发，tool loop 的中间步骤不会触发，
    所以账本记录用来补齐这些缺口。两者按 (umo, ts) 邻近去重。
    """

    @property
    def input_total(self) -> int:
        return self.input_other + self.input_cached

    @property
    def hit_rate(self) -> float:
        total = self.input_total
        if total <= 0:
            return 0.0
        return self.input_cached / total

    @property
    def usage_ratio(self) -> float:
        """上下文占用率，窗口未知时返回 0。"""
        if self.context_limit <= 0:
            return 0.0
        return min(1.0, self.context_tokens / self.context_limit)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["input_total"] = self.input_total
        data["hit_rate"] = round(self.hit_rate, 4)
        data["usage_ratio"] = round(self.usage_ratio, 4)
        return data


@dataclass(slots=True)
class SessionState:
    """单个会话的最新状态。"""

    umo: str = ""
    provider_id: str = ""
    model: str = ""
    context_tokens: int = 0
    context_limit: int = 0
    peak_context_tokens: int = 0
    input_cached: int = 0
    input_total: int = 0
    calls: int = 0
    turns: int = 0
    output_tokens: int = 0
    last_ts: float = 0.0
    last_estimated: bool = False
    cacheable_cached: int = 0
    """命中缓存的输入 token，只算「会做缓存」的调用（命中率用）。"""
    cacheable_total: int = 0
    """输入合计，只算「会做缓存」的调用（命中率分母用）。"""
    no_cache_calls: int = 0
    """该会话里「不缓存」模型的调用次数。"""
    no_cache_input: int = 0
    """该会话里「不缓存」模型的输入 token 合计。"""
    models_used: list = field(default_factory=list)
    """该会话用过哪些模型（窗口是模型属性，跨模型会话要能看出来）。"""

    @property
    def mixed_models(self) -> bool:
        """该会话是否用过多个模型。"""
        return len(self.models_used) > 1

    @property
    def hit_rate(self) -> float:
        if self.cacheable_total <= 0:
            return 0.0
        return self.cacheable_cached / self.cacheable_total

    @property
    def usage_ratio(self) -> float:
        if self.context_limit <= 0:
            return 0.0
        return min(1.0, self.context_tokens / self.context_limit)

    @property
    def usage_ratio_raw(self) -> float:
        """未裁剪的占用率：大于 1 说明窗口配小了。"""
        if self.context_limit <= 0:
            return 0.0
        return self.context_tokens / self.context_limit

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["hit_rate"] = round(self.hit_rate, 4)
        data["usage_ratio"] = round(self.usage_ratio, 4)
        data["usage_ratio_raw"] = round(self.usage_ratio_raw, 4)
        data["mixed_models"] = self.mixed_models
        return data


@dataclass(slots=True)
class TurnState:
    """一次用户消息触发的全部调用聚合。"""

    turn_id: str = ""
    umo: str = ""
    calls: int = 0
    input_cached: int = 0
    input_total: int = 0
    output_tokens: int = 0
    context_tokens: int = 0
    context_limit: int = 0
    started_at: float = 0.0
    updated_at: float = 0.0
    cacheable_cached: int = 0
    cacheable_total: int = 0
    no_cache_calls: int = 0
    no_cache_input: int = 0

    @property
    def hit_rate(self) -> float:
        if self.cacheable_total <= 0:
            return 0.0
        return self.cacheable_cached / self.cacheable_total

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["hit_rate"] = round(self.hit_rate, 4)
        return data


@dataclass
class MonitorConfig:
    """运行时可调参数，由插件配置注入。"""

    max_records: int = 2000
    max_turns: int = 500
    max_sessions: int = 500
    series_points: int = 240
    low_hit_rate: float = 0.3
    high_usage: float = 0.85
    enabled: bool = True
    no_cache_models: tuple[str, ...] = ()
    """结构上不做 prompt cache 的模型（免费模型、纯视觉模型等）。

    这些模型命中率恒为 0，那是设计如此、不是缺陷。把它们列进来之后，
    记录会带上 ``no_cache=True``，面板据此渲染成「不计缓存」而不是
    标红的 0.0% —— 否则每次调用的 0% 都会在图表上扎一根针、在明细里
    标一片红，把真正该看的低命中盖掉。
    """
    limit_resolver: Any = None
    """按模型名解析上下文窗口的回调 ``(model) -> int``。

    账本记录里没有上下文窗口字段，只能靠推断。插件把「provider 配置 →
    模型元数据 → 配置兜底」那套解析逻辑注入进来，回填出来的记录才有
    占用率可算。为 None 时窗口按未知处理（占用率显示 ``—``）。
    """


def _record_model_key(record: "RoundRecord") -> str:
    """一条记录的模型标识：模型名优先，没有时退回 provider id。

    为什么要退回：部分网关只回 provider id 不回模型名，模型名为空时如果
    不退回，筛选下拉框会出现一个空字符串选项，选它等于「什么都没筛」。
    """
    return str(record.model or record.provider_id or "")


# ---------------------------------------------------------------------------
# 缓存中断归因
# ---------------------------------------------------------------------------
#
# 上下文突然掉下去、命中率同时崩掉，是最容易被误读的现象。它至少有两种
# 完全不同的原因，而用户从「命中率 5%」这一列分辨不出来：
#
#   1. **被压缩**：上下文被摘要/截断重写，缓存前缀整个重建 → 下次几乎全冷
#   2. **前缀变动 / 过期**：上下文没怎么变，但缓存读不到了
#
# 区分它们很重要，因为**保活只能防第 2 种**。为了让前缀活着去做定时保活，
# 而实际失效原因是压缩，那笔钱纯属白花。

CACHE_BREAK_COMPRESSED = "compressed"
CACHE_BREAK_MODEL = "model_switch"
CACHE_BREAK_COLD = "cold"

COMPRESS_DROP_TOKENS = 4000
"""上下文回落多少 token 以上才判定为「被压缩」（相对阈值的兜底）。

**不能一有回落就判。** tool loop 里上一轮的临时工具结果被裁掉、系统提示
里的动态内容换了一段，都会造成几百到几千 token 的抖动，而缓存可能照样
命中（实测有一例回落 6804 token 但命中率仍 95.2%）—— 那是尾部截断，
前缀完好，不能叫压缩。

实测账本里「小幅回落」集中在 0.7%~3.3%（-1221 / -1340 / -2102 …），
真正的压缩集中在 24%~74%（-29543 / -44655 / -398414），中间是空的。
这个阈值落在空档里。
"""

COMPRESS_DROP_RATIO = 0.05
"""上下文回落超过上一条的多少比例才判定为「被压缩」。

为什么要配相对阈值：绝对阈值对长会话太松、对短会话太紧。一个 20 万
token 的会话掉 5000 只是 2.5%，属噪声；一个 3 万 token 的会话掉 5000
是 17%，那基本就是重写了。两个条件取**较严**的一个（都必须满足），
避免把抖动误报成压缩。
"""


def annotate_cache_breaks(
    entries: list[dict[str, Any]],
    *,
    low_hit_rate: float = 0.3,
    drop_tokens: int = COMPRESS_DROP_TOKENS,
    drop_ratio: float = COMPRESS_DROP_RATIO,
) -> list[dict[str, Any]]:
    """就地给记录补上「相对同一会话上一条」的上下文变化与缓存中断归因。

    只在**同一会话内**比较：不同会话各有各的上下文，跨会话比大小没有意义。

    Args:
        entries: 记录 dict 列表，需含 ``umo`` / ``ts`` / ``context_tokens`` /
            ``hit_rate`` / ``model`` / ``no_cache``。按 ``ts`` 排序后原地补字段。
        low_hit_rate: 低于该命中率才考虑归因；命中率够高就不算中断。
        drop_tokens: 上下文回落的绝对下限。
        drop_ratio: 上下文回落的相对下限（占上一条的比例）。

    Returns:
        list[dict]: 同一个列表（原地改了），每条新增：

        - ``prev_context_tokens``：同会话上一条的上下文；首条为 None
        - ``context_delta``：本次 − 上一条；首条为 None
        - ``gap_seconds``：距上一条请求的秒数；首条为 None
        - ``context_dropped``：是否发生了够格判压缩的回落
        - ``cache_break``：``compressed`` / ``model_switch`` / ``cold`` /
          None（没中断）
    """
    entries.sort(key=lambda item: float(item.get("ts") or 0))
    abs_gate = max(1, int(drop_tokens))
    try:
        ratio_gate = max(0.0, float(drop_ratio))
    except (TypeError, ValueError):
        ratio_gate = COMPRESS_DROP_RATIO
    prev_by_session: dict[str, dict[str, Any]] = {}
    for item in entries:
        umo = str(item.get("umo") or "")
        ctx = int(item.get("context_tokens") or 0)
        ts = float(item.get("ts") or 0)
        model = str(item.get("model") or "")
        prev = prev_by_session.get(umo)
        item["prev_context_tokens"] = None
        item["context_delta"] = None
        item["gap_seconds"] = None
        item["context_dropped"] = False
        item["cache_break"] = None
        if prev is not None:
            delta = ctx - prev["ctx"]
            item["prev_context_tokens"] = prev["ctx"]
            item["context_delta"] = delta
            # 双阈值：绝对回落够大 **且** 相对回落够大，才算压缩。
            # 只用绝对值时，10 万 token 的会话掉 1300（1.3%）会被误判；
            # 只用比例时，3 万 token 的会话掉 1200（4%）又不够格。
            abs_ok = delta <= -abs_gate
            ratio_ok = bool(prev["ctx"]) and (
                abs(delta) / prev["ctx"] >= ratio_gate
            )
            item["context_dropped"] = abs_ok and ratio_ok
            if prev["ts"] and ts:
                item["gap_seconds"] = round(ts - prev["ts"], 1)
            hit = float(item.get("hit_rate") or 0.0)
            if not item.get("no_cache") and hit < low_hit_rate:
                # 归因优先级：压缩 > 换模型 > 冷启动。
                # 压缩排最前，因为它最能解释「前缀整个重建」。
                if item["context_dropped"]:
                    item["cache_break"] = CACHE_BREAK_COMPRESSED
                elif model and prev["model"] and model != prev["model"]:
                    item["cache_break"] = CACHE_BREAK_MODEL
                else:
                    # 上下文没怎么变却读不到缓存：可能是过期，也可能是
                    # 系统提示/工具定义变了。两者从账本上分辨不出来，
                    # 所以老实标成「冷」，不假装知道原因。
                    item["cache_break"] = CACHE_BREAK_COLD
        prev_by_session[umo] = {"ctx": ctx, "ts": ts, "model": model}
    return entries


# ---------------------------------------------------------------------------
# 观测器
# ---------------------------------------------------------------------------


class ContextMonitor:
    """线程安全的统计容器：记录、聚合、快照、持久化。"""

    def __init__(
        self,
        config: MonitorConfig | None = None,
        state_path: str | Path | None = None,
    ) -> None:
        self.config = config or MonitorConfig()
        self.state_path = Path(state_path) if state_path else None
        self._lock = threading.RLock()
        self._recent: deque[RoundRecord] = deque(
            maxlen=max(10, int(self.config.max_records or 2000))
        )
        self._sessions: OrderedDict[str, SessionState] = OrderedDict()
        self._turns: OrderedDict[str, TurnState] = OrderedDict()
        self._started_at = time.time()
        # 账本幂等键：已经并入过的 (umo@ts)，避免同一时间窗反复拉取重复计数
        self._ledger_keys: set[str] = set()
        self._total_calls = 0
        self._total_input_other = 0
        self._total_input_cached = 0
        self._total_output = 0
        self._total_estimated = 0
        self._total_turns = 0
        # 「结构上不做缓存」的调用（免费模型 / 纯视觉模型）：命中率恒为 0，
        # 不计入命中率分母，但要单独报用量
        self._total_no_cache_calls = 0
        self._total_no_cache_input = 0
        self._load()

    # -- 写入 ---------------------------------------------------------------
    def _apply_no_cache(self, record: RoundRecord) -> None:
        """按配置给记录打上「该模型不做缓存」标记。

        判定放在写入时做而不是展示时做：一条记录来自哪个模型是确定的，
        配置改了以后历史记录也不该跟着变来变去。
        """
        patterns = self.config.no_cache_models or ()
        if not patterns:
            return
        key = _record_model_key(record).lower()
        if not key:
            return
        for pattern in patterns:
            token = str(pattern or "").strip().lower()
            if token and token in key:
                record.no_cache = True
                return

    def record(self, record: RoundRecord) -> None:
        """写入一条调用记录并更新全部聚合状态。

        Args:
            record: 已完成的一次 LLM 调用观测。
        """
        with self._lock:
            if not record.ts:
                record.ts = time.time()
            record.input_other = max(0, int(record.input_other))
            record.input_cached = max(0, int(record.input_cached))
            record.output = max(0, int(record.output))
            record.context_tokens = max(0, int(record.context_tokens))
            record.context_limit = max(0, int(record.context_limit))
            # 钩子路径有时也拿不到窗口（provider 没配 + 元数据没有）。
            # 这里补一次解析，免得同一批数据里有的记录有窗口、有的没有。
            if record.context_limit <= 0:
                resolved = self._guess_limit(record.umo or "", record.model or "")
                if resolved > 0:
                    record.context_limit = resolved
            self._apply_no_cache(record)

            self._recent.append(record)
            self._total_calls += 1
            self._total_input_other += record.input_other
            self._total_input_cached += record.input_cached
            self._total_output += record.output
            if record.estimated:
                self._total_estimated += 1
            if record.no_cache:
                self._total_no_cache_calls += 1
                self._total_no_cache_input += record.input_total
            self._update_session(record)
            self._update_turn(record)
            self._trim_sessions()

    def merge_ledger(
        self,
        rows: Iterable[dict[str, Any]],
        *,
        tolerance: float = 3.0,
    ) -> int:
        """把 AstrBot 请求账本里的记录并入统计，跳过已经记过的请求。

        为什么需要它：``on_llm_response`` 只在最终回复时触发，agent 的
        tool loop 里带工具调用的中间步骤不会触发，那些请求就漏了。账本
        （``chat_request_stats``）每次请求都写一条，可以补齐。

        去重分两步：

        1. **账本自身幂等**：用 ``(umo, 账本时间戳)`` 作为键。同一时间窗被
           反复拉取（定时同步 + hook 内补 + 卸载前补）时不会重复计入。
        2. **与 hook 记录合并**：同 ``umo`` 且时间相差不超过 ``tolerance``
           秒，视为同一次请求，用账本数值覆盖 hook 数值（账本更权威）。

        Args:
            rows: :func:`ledger.fetch_since` 返回的记录列表。
            tolerance: 与 hook 记录判定「同一次请求」的时间容差（秒）。

        Returns:
            int: 实际新增或修正的记录条数。
        """
        changed = 0
        with self._lock:
            for row in rows:
                ts = float(row.get("ts") or 0)
                if ts <= 0:
                    continue
                umo = str(row.get("umo") or "")
                other = max(0, int(row.get("input_other") or 0))
                cached = max(0, int(row.get("input_cached") or 0))
                output = max(0, int(row.get("output") or 0))
                if other + cached + output <= 0:
                    # 失败请求 / 无 usage，没有统计价值
                    continue
                if not umo:
                    # 没有会话标识：AstrBot 自己的系统调用（标题生成、摘要等），
                    # 不属于任何用户会话。收进来只会在面板上多出一个「未标记
                    # 会话」选项，点开全是零散系统调用，没有统计价值。
                    continue
                if str(row.get("plugin_id") or ""):
                    # 别的插件自己发的 LLM 请求（记忆插件、摘要插件等）。
                    # 它们挂在用户会话上、却和这轮对话无关，收进来会让
                    # 「上下文长度」出现与对话无关的假下坠 —— 一条 8K 的
                    # 旁路请求混在 210K 的对话里，曲线就掉一个坑。
                    continue

                key = self._ledger_key(umo, ts)
                if key in self._ledger_keys:
                    continue  # 这条账本已经并入过

                match = self._find_hook_near(umo, ts, tolerance)
                if match is None:
                    # 时间对不上（账本记开始时间、钩子记结束时间，慢请求会差
                    # 好几秒）：退一步按 token 指纹认。不认的话同一次请求会
                    # 被记两条，token 直接翻倍。
                    match = self._find_hook_by_tokens(umo, other, cached, output)
                if match is not None:
                    # 同一次请求已经由 hook 记过：以账本为准修正数值，
                    # 仍保留 hook 推断出的步号与上下文窗口。
                    delta_other = other - match.input_other
                    delta_cached = cached - match.input_cached
                    delta_output = output - match.output
                    if delta_other or delta_cached or delta_output:
                        match.input_other = other
                        match.input_cached = cached
                        match.output = output
                        match.context_tokens = other + cached
                        match.estimated = False
                        match.source = "ledger"
                        self._total_input_other += delta_other
                        self._total_input_cached += delta_cached
                        self._total_output += delta_output
                        if match.no_cache:
                            # 不缓存模型的输入量单独累计，命中率分母要跟着走
                            self._total_no_cache_input += delta_other + delta_cached
                        self._reindex()
                        changed += 1
                    self._ledger_keys.add(key)
                    continue

                # 账本里全新的一条：hook 完全没记到（tool loop 中间步骤）
                model = str(row.get("model") or "")
                limit = self._guess_limit(umo, model)
                record = RoundRecord(
                    ts=ts,
                    umo=umo,
                    turn_id="",
                    provider_id=str(row.get("provider_id") or ""),
                    model=model,
                    input_other=other,
                    input_cached=cached,
                    output=output,
                    context_tokens=other + cached,
                    context_limit=limit,
                    estimated=False,
                    step=1,
                    source="ledger",
                )
                self._apply_no_cache(record)
                self._recent.append(record)
                self._total_calls += 1
                self._total_input_other += other
                self._total_input_cached += cached
                self._total_output += output
                if record.no_cache:
                    self._total_no_cache_calls += 1
                    self._total_no_cache_input += record.input_total
                self._update_session(record)
                self._update_turn(record)
                self._trim_sessions()
                self._ledger_keys.add(key)
                changed += 1
            return changed

    @staticmethod
    def _ledger_key(umo: str, ts: float) -> str:
        """账本记录的幂等键：会话 + 时间戳（毫秒精度）。"""
        return f"{umo}@{round(ts, 3)}"

    @staticmethod
    def _token_fingerprint(umo: str, other: int, cached: int, output: int) -> tuple:
        """同一次请求的 token 指纹：会话 + 三个用量数字。

        这是时间戳之外的**第二道去重防线**。账本记的是请求开始时间、钩子记的
        是响应时间，一次慢请求两者可能差好几秒，超过去重容差就会把同一次请求
        记成两条（token 被重复计量）。但同一次请求的用量数字必然完全一致，
        而两次不同请求三者同时相同的概率极低。
        """
        return (umo, int(other), int(cached), int(output))

    def _find_hook_near(self, umo: str, ts: float, tolerance: float):
        """只在 hook 记录里找同一次请求（账本记录由幂等键去重）。"""
        for record in reversed(self._recent):
            if record.source == "ledger":
                continue
            if record.umo != umo:
                continue
            if abs(record.ts - ts) <= tolerance:
                return record
        return None

    def _find_hook_by_tokens(self, umo: str, other: int, cached: int, output: int):
        """按 token 指纹找已记录的 hook 请求（时间戳对不上时的兜底）。

        只在最近一小段记录里找，避免把很久以前恰好同 token 的请求误判成
        同一次。用记录条数而不是秒数作窗口：同一次请求的账本行与钩子行
        在时间上必然相邻，中间不会插进太多别的请求。
        """
        if other + cached + output <= 0:
            return None
        fingerprint = self._token_fingerprint(umo, other, cached, output)
        for record in list(self._recent)[-40:]:
            if record.source == "ledger":
                continue
            if self._token_fingerprint(
                record.umo, record.input_other, record.input_cached, record.output
            ) == fingerprint:
                return record
        return None

    def _guess_limit(self, umo: str, model: str) -> int:
        """给账本记录补上下文窗口。

        顺序很重要：**先按模型解析，再退回会话已知窗口**。

        为什么不能把会话窗口放前面：一个会话可能先后用过不同模型（群聊里
        主模型 + 免费的视觉模型很常见）。窗口是**模型**的属性，不是会话的。
        如果先拿会话已有的窗口，这个会话最早由 glm（64K）建起来，之后所有
        deepseek-flash（1M）的记录都会被错标成 64K，占用率显示 100%、
        进度条一直满 —— 这是真实发生过的缺陷。

        Args:
            umo: 会话标识。
            model: 这条记录的模型名。

        Returns:
            int: 窗口大小；解析不出时退回会话已知窗口；都没有则 0（未知）。
        """
        resolver = self.config.limit_resolver
        if resolver is not None and model:
            try:
                resolved = int(resolver(model) or 0)
            except Exception:  # noqa: BLE001 - 解析失败不影响统计
                resolved = 0
            if resolved > 0:
                return resolved
        state = self._sessions.get(umo)
        if state is not None and state.context_limit > 0:
            return state.context_limit
        return 0

    def _reindex(self) -> None:
        """修正某条记录后，重建会话与轮次聚合。

        账本修正会改掉历史记录的数值，增量更新容易算错，直接全量重算。
        记录量有上限（默认 2000 条），这个代价可以接受。
        """
        self._sessions.clear()
        self._turns.clear()
        for record in self._recent:
            self._update_session(record)
            self._update_turn(record)
        self._trim_sessions()

    def _update_session(self, record: RoundRecord) -> None:
        # 空 umo 原样保留（见 _session_rows 的说明）：改写会让筛选匹配不上
        umo = record.umo or ""
        state = self._sessions.get(umo)
        if state is None:
            state = SessionState(umo=umo)
            self._sessions[umo] = state
            self._sessions.move_to_end(umo)
        state.provider_id = record.provider_id or state.provider_id
        # 记录模型集合：窗口是模型属性，跨模型会话要能看出来
        key = _record_model_key(record)
        if key and key not in state.models_used:
            state.models_used = state.models_used + [key]
        # 窗口、模型、上下文都跟「最新那条」走。跨模型会话里这点很关键：
        # 拿错模型的窗口会让占用率显示 100%（例如 glm 的 64K 套到
        # deepseek 的 200K 上下文上）。
        if record.ts >= state.last_ts:
            state.model = record.model or state.model
            state.context_tokens = record.context_tokens
            state.context_limit = record.context_limit or state.context_limit
        state.peak_context_tokens = max(state.peak_context_tokens, record.context_tokens)
        state.input_cached += record.input_cached
        state.input_total += record.input_total
        state.output_tokens += record.output
        state.calls += 1
        state.last_ts = record.ts
        state.last_estimated = record.estimated
        if record.no_cache:
            state.no_cache_calls += 1
            state.no_cache_input += record.input_total
        else:
            state.cacheable_cached += record.input_cached
            state.cacheable_total += record.input_total
        self._sessions.move_to_end(umo)

    def _update_turn(self, record: RoundRecord) -> None:
        turn_id = record.turn_id or f"{record.umo}:{int(record.ts)}"
        turn = self._turns.get(turn_id)
        if turn is None:
            turn = TurnState(turn_id=turn_id, umo=record.umo, started_at=record.ts)
            self._turns[turn_id] = turn
            self._total_turns += 1
            session = self._sessions.get(record.umo or "")
            if session is not None:
                session.turns += 1
        turn.calls += 1
        turn.input_cached += record.input_cached
        turn.input_total += record.input_total
        turn.output_tokens += record.output
        if record.no_cache:
            turn.no_cache_calls += 1
            turn.no_cache_input += record.input_total
        else:
            turn.cacheable_cached += record.input_cached
            turn.cacheable_total += record.input_total
        turn.context_tokens = record.context_tokens
        turn.context_limit = record.context_limit or turn.context_limit
        turn.updated_at = record.ts
        self._turns.move_to_end(turn_id)
        while len(self._turns) > max(50, self.config.max_turns):
            self._turns.popitem(last=False)

    def _trim_sessions(self) -> None:
        limit = max(50, self.config.max_sessions)
        while len(self._sessions) > limit:
            self._sessions.popitem(last=False)

    # -- 读取 ---------------------------------------------------------------
    #
    # 所有读取接口都支持两个筛选条件（可以同时给，取交集）：
    #
    #   1. ``umo``   —— 只算某个会话（「只看这个群」）
    #   2. ``model`` —— 只算某个模型（「只看 deepseek-flash 花了多少」）
    #
    # 不带筛选时走缓存好的增量计数器（快，O(1)）；带筛选时从最近记录重算
    # （慢一点，但记录量有上限 max_records，代价可接受）。
    #
    # 模型名可能为空（provider 没上报），此时用 provider_id 顶上，保证
    # 筛选下拉框与记录里的取值一致，不会出现「选了却一条都不匹配」。

    @staticmethod
    def model_key(record_or_row) -> str:
        """取一条记录/一行的模型标识：模型名优先，退回 provider id。"""
        if isinstance(record_or_row, dict):
            return str(
                record_or_row.get("model") or record_or_row.get("provider_id") or ""
            )
        return str(
            getattr(record_or_row, "model", "")
            or getattr(record_or_row, "provider_id", "")
            or ""
        )

    @staticmethod
    def _match(record: RoundRecord, umo: str | None, model: str | None) -> bool:
        """一条记录是否落在 (会话, 模型) 筛选范围内。

        约定：``None`` 表示「不筛」，**空串是一个合法取值**（= 未标记会话）。
        所以这里用 ``is not None`` 判断，不能写 ``if umo``。
        """
        if umo is not None and (record.umo or "") != umo:
            return False
        if model is not None and _record_model_key(record) != model:
            return False
        return True

    def _filtered(
        self, umo: str | None = None, model: str | None = None
    ) -> list[RoundRecord]:
        """按筛选条件取记录（时间正序）。``None`` = 不筛，空串 = 未标记会话。"""
        with self._lock:
            if umo is None and model is None:
                return list(self._recent)
            return [r for r in self._recent if self._match(r, umo, model)]

    def _totals_of(self, records: list[RoundRecord]) -> dict[str, Any]:
        """从一组记录重算全局汇总（筛选视图用）。

        命中率只统计「会做缓存」的记录：``no_cache`` 的模型（免费模型、
        纯视觉模型）命中率恒为 0，把它们算进分母只会无端拉低整体表现，
        让人误以为缓存出了问题。它们的 token 仍计入用量合计。
        """
        input_other = sum(r.input_other for r in records)
        input_cached = sum(r.input_cached for r in records)
        output = sum(r.output for r in records)
        input_total = input_other + input_cached
        turn_ids = {r.turn_id or f"{r.umo}:{int(r.ts)}" for r in records}

        cacheable = [r for r in records if not r.no_cache]
        c_cached = sum(r.input_cached for r in cacheable)
        c_total = sum(r.input_total for r in cacheable)
        no_cache_input = sum(r.input_total for r in records if r.no_cache)

        return {
            "calls": len(records),
            "turns": len(turn_ids),
            "sessions": len({r.umo for r in records}),
            "input_total": input_total,
            "input_other": input_other,
            "input_cached": input_cached,
            "output_tokens": output,
            "total_tokens": input_total + output,
            "hit_rate": round(c_cached / c_total, 4) if c_total else 0.0,
            "estimated_calls": sum(1 for r in records if r.estimated),
            "no_cache_calls": sum(1 for r in records if r.no_cache),
            "no_cache_input": no_cache_input,
            "started_at": self._started_at,
        }

    def totals(
        self, umo: str | None = None, model: str | None = None
    ) -> dict[str, Any]:
        """汇总；给了筛选条件就只算该范围内的记录。

        命中率的分母只含「会做缓存」的调用：``no_cache`` 模型恒为 0%，
        算进去会把整体命中率无端拉低。它们的 token 仍计入用量合计，
        并单独用 ``no_cache_input`` / ``no_cache_calls`` 报出来。
        """
        if umo is not None or model is not None:
            return self._totals_of(self._filtered(umo, model))
        with self._lock:
            input_total = self._total_input_other + self._total_input_cached
            cache_total = input_total - self._total_no_cache_input
            cache_cached = self._total_input_cached
            return {
                "calls": self._total_calls,
                "turns": self._total_turns,
                "sessions": len(self._sessions),
                "input_total": input_total,
                "input_other": self._total_input_other,
                "input_cached": self._total_input_cached,
                "output_tokens": self._total_output,
                "total_tokens": input_total + self._total_output,
                "hit_rate": round(cache_cached / cache_total, 4) if cache_total else 0.0,
                "estimated_calls": self._total_estimated,
                "no_cache_calls": self._total_no_cache_calls,
                "no_cache_input": self._total_no_cache_input,
                "started_at": self._started_at,
            }

    def recent_hit_rate(
        self, window: int = 20, umo: str | None = None, model: str | None = None
    ) -> float:
        """最近 window 次调用的缓存命中率（可限定会话 / 模型）。

        「不缓存」的调用不参与计算，否则免费模型的 0% 会把滚动窗口砸下来，
        看着像缓存突然坏了。
        """
        records = [r for r in self._filtered(umo, model)[-max(1, window) :] if not r.no_cache]
        cached = sum(r.input_cached for r in records)
        total = sum(r.input_total for r in records)
        return round(cached / total, 4) if total else 0.0

    @staticmethod
    def _session_rows(records: list[RoundRecord]) -> list[dict[str, Any]]:
        """从一组记录按会话聚合，产出与会话列表同形的行（筛选视图用）。

        **空 umo 不再改写成 ``"unknown"``**。改写过就埋了一个真实的 bug：
        聚合时用 ``"unknown"`` 当 key，但筛选（``_match``）是拿这个字符串去
        比对记录里的空串，永远匹配不上 —— 面板上会多出一个点开是空的
        「unknown」选项。现在空 umo 原样保留为空串，由前端负责显示成
        「未标记会话」，筛选靠空串也能正确命中。
        """
        rows: dict[str, dict[str, Any]] = {}
        turn_seen: dict[str, set[str]] = {}
        for record in records:
            umo = record.umo or ""
            state = rows.get(umo)
            if state is None:
                state = {
                    "umo": umo,
                    "provider_id": "",
                    "model": "",
                    "context_tokens": 0,
                    "context_limit": 0,
                    "peak_context_tokens": 0,
                    "input_cached": 0,
                    "input_total": 0,
                    "calls": 0,
                    "turns": 0,
                    "output_tokens": 0,
                    "last_ts": 0.0,
                    "last_estimated": False,
                    "_cacheable_cached": 0,
                    "_cacheable_total": 0,
                    "no_cache_calls": 0,
                    "no_cache_input": 0,
                    "_models": set(),
                    "_last_record_ts": -1.0,
                }
                rows[umo] = state
                turn_seen[umo] = set()
            state["provider_id"] = record.provider_id or state["provider_id"]
            state["model"] = record.model or state["model"]
            state["context_tokens"] = record.context_tokens
            # 窗口、模型、上下文都跟「最新的那条记录」走：它们是这次请求的
            # 属性，不能被列表顺序决定（记录不是严格按时间排的）。
            # 跨模型会话里这点很关键 —— 拿错模型的窗口会让占用率显示 100%。
            if record.ts >= state["_last_record_ts"]:
                state["_last_record_ts"] = record.ts
                state["model"] = record.model or state["model"]
                state["context_limit"] = record.context_limit or state["context_limit"]
                state["context_tokens"] = record.context_tokens
            state["_models"].add(record.model or record.provider_id or "")
            state["peak_context_tokens"] = max(
                state["peak_context_tokens"], record.context_tokens
            )
            state["input_cached"] += record.input_cached
            state["input_total"] += record.input_total
            state["output_tokens"] += record.output
            state["calls"] += 1
            state["last_ts"] = max(state["last_ts"], record.ts)
            state["last_estimated"] = record.estimated
            if record.no_cache:
                state["no_cache_calls"] += 1
                state["no_cache_input"] += record.input_total
            else:
                state["_cacheable_cached"] += record.input_cached
                state["_cacheable_total"] += record.input_total
            turn_seen[umo].add(record.turn_id or f"{umo}:{int(record.ts)}")

        out: list[dict[str, Any]] = []
        for umo, state in rows.items():
            state["turns"] = len(turn_seen[umo])
            total = state["_cacheable_total"]
            state["hit_rate"] = (
                round(state["_cacheable_cached"] / total, 4) if total else 0.0
            )
            state.pop("_cacheable_cached", None)
            state.pop("_cacheable_total", None)
            state.pop("_last_record_ts", None)
            # 该会话用过哪些模型。窗口是模型属性，跨模型会话的占用率只能
            # 对着「最新那个模型」的窗口算；把模型集合暴露出去，前端可以
            # 提示用户这个数字的分母换了。
            models = state.pop("_models", set())
            state["models_used"] = sorted(m for m in models if m)
            state["mixed_models"] = len(state["models_used"]) > 1
            limit = state["context_limit"]
            raw = state["context_tokens"] / limit if limit else 0.0
            # usage_ratio 是给进度条用的，clamp 到 1；同时给出未裁剪的
            # usage_ratio_raw —— 大于 1 说明窗口配小了，占用率根本不准。
            state["usage_ratio"] = round(min(1.0, raw), 4) if limit else 0.0
            state["usage_ratio_raw"] = round(raw, 4) if limit else 0.0
            # 不推算「距离压缩还剩多少」：压缩阈值可被其它插件接管（本环境
            # 就有一个在 60% 提前压缩的），按写死的阈值算出来的余量是错的，
            # 而用户会拿它判断还能聊多久。这里只给客观值。
            out.append(state)
        return out

    def session_list(
        self,
        limit: int = 100,
        umo: str | None = None,
        model: str | None = None,
    ) -> list[dict[str, Any]]:
        """按上下文长度降序返回会话列表（可按会话 / 模型筛选）。"""
        if umo is not None or model is not None:
            items = self._session_rows(self._filtered(umo, model))
        else:
            with self._lock:
                items = [s.to_dict() for s in self._sessions.values()]
        items.sort(key=lambda item: (item["context_tokens"], item["last_ts"]), reverse=True)
        return items[: max(1, limit)]

    def session_detail(
        self, umo: str, limit: int = 60, model: str | None = None
    ) -> dict[str, Any]:
        """单个会话的最新状态 + 最近记录（可按模型筛选）。

        记录带「上下文变化 / 缓存中断归因」标注（见 :func:`annotate_cache_breaks`）。
        标注在**完整记录序列**上算完再截取，否则窗口内第一条会因为看不到
        前一条而被误标成「首条无对比」。
        """
        records = self._filtered(umo, model)
        rows = self._session_rows(records)
        state = rows[0] if rows else None
        entries = annotate_cache_breaks(
            [r.to_dict() for r in records],
            low_hit_rate=self.config.low_hit_rate,
        )
        return {
            "session": state,
            "records": entries[-max(1, limit) :],
        }

    def recent_records(
        self,
        limit: int = 100,
        umo: str | None = None,
        model: str | None = None,
    ) -> list[dict[str, Any]]:
        """最近的调用记录，可按会话 / 模型过滤。

        每条带 ``context_delta`` / ``cache_break`` 等归因字段。标注必须在
        **整个筛选后的序列**上做：只看最后 N 条的话，窗口里第一条找不到
        同会话的上一条，上下文回落就测不出来，压缩会被漏标。
        """
        records = self._filtered(umo, model)
        entries = annotate_cache_breaks(
            [r.to_dict() for r in records],
            low_hit_rate=self.config.low_hit_rate,
        )
        return entries[-max(1, limit) :]

    def turn_list(
        self,
        limit: int = 50,
        umo: str | None = None,
        model: str | None = None,
    ) -> list[dict[str, Any]]:
        """最近的回合聚合（新的在前）；带筛选时按记录重算。"""
        if umo is not None or model is not None:
            return self._turn_rows(self._filtered(umo, model), limit)
        with self._lock:
            turns = [t.to_dict() for t in list(self._turns.values())[-max(1, limit) :]]
        turns.reverse()
        return turns

    @staticmethod
    def _turn_rows(records: list[RoundRecord], limit: int) -> list[dict[str, Any]]:
        """从一组记录按轮次聚合，产出与轮次列表同形的行。"""
        rows: dict[str, dict[str, Any]] = {}
        for record in records:
            turn_id = record.turn_id or f"{record.umo}:{int(record.ts)}"
            state = rows.get(turn_id)
            if state is None:
                state = {
                    "turn_id": turn_id,
                    "umo": record.umo,
                    "calls": 0,
                    "input_cached": 0,
                    "input_total": 0,
                    "output_tokens": 0,
                    "context_tokens": 0,
                    "context_limit": 0,
                    "started_at": record.ts,
                    "updated_at": record.ts,
                    "_cacheable_cached": 0,
                    "_cacheable_total": 0,
                    "no_cache_calls": 0,
                    "no_cache_input": 0,
                }
                rows[turn_id] = state
            state["calls"] += 1
            state["input_cached"] += record.input_cached
            state["input_total"] += record.input_total
            state["output_tokens"] += record.output
            if record.no_cache:
                state["no_cache_calls"] += 1
                state["no_cache_input"] += record.input_total
            else:
                state["_cacheable_cached"] += record.input_cached
                state["_cacheable_total"] += record.input_total
            state["context_tokens"] = record.context_tokens
            state["context_limit"] = record.context_limit or state["context_limit"]
            state["updated_at"] = max(state["updated_at"], record.ts)
        items = list(rows.values())
        for state in items:
            total = state.pop("_cacheable_total", 0)
            cached = state.pop("_cacheable_cached", 0)
            state["hit_rate"] = round(cached / total, 4) if total else 0.0
        items.sort(key=lambda item: item["updated_at"])
        return list(reversed(items[-max(1, limit) :]))

    def model_list(self, limit: int = 100) -> list[dict[str, Any]]:
        """按用量降序返回每个模型的聚合用量。

        这是「只看某个模型」筛选的数据源。会话 / 模型 / 轮次都没法直接读出
        模型维度，所以从最近记录现算。

        Args:
            limit: 最多返回多少个模型。

        Returns:
            list[dict]: 每项含 model / provider_id / calls / turns / sessions /
                input_total / input_other / input_cached / output_tokens /
                total_tokens / hit_rate / context_limit / last_ts / last_estimated。
        """
        with self._lock:
            records = list(self._recent)
        rows: dict[str, dict[str, Any]] = {}
        turn_seen: dict[str, set[str]] = {}
        umo_seen: dict[str, set[str]] = {}
        for record in records:
            key = _record_model_key(record)
            if not key:
                continue
            state = rows.get(key)
            if state is None:
                state = {
                    "model": record.model or "",
                    "provider_id": record.provider_id or "",
                    "calls": 0,
                    "turns": 0,
                    "sessions": 0,
                    "input_total": 0,
                    "input_other": 0,
                    "input_cached": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "context_limit": 0,
                    "last_ts": 0.0,
                    "last_estimated": False,
                    "no_cache": False,
                }
                rows[key] = state
                turn_seen[key] = set()
                umo_seen[key] = set()
            state["provider_id"] = record.provider_id or state["provider_id"]
            state["model"] = record.model or state["model"]
            state["calls"] += 1
            state["input_other"] += record.input_other
            state["input_cached"] += record.input_cached
            state["output_tokens"] += record.output
            state["context_limit"] = max(state["context_limit"], record.context_limit)
            state["last_ts"] = max(state["last_ts"], record.ts)
            state["last_estimated"] = record.estimated
            state["no_cache"] = state["no_cache"] or record.no_cache
            turn_seen[key].add(record.turn_id or f"{record.umo}:{int(record.ts)}")
            umo_seen[key].add(record.umo)

        items: list[dict[str, Any]] = []
        for key, state in rows.items():
            state["turns"] = len(turn_seen[key])
            state["sessions"] = len(umo_seen[key])
            input_total = state["input_other"] + state["input_cached"]
            state["input_total"] = input_total
            state["total_tokens"] = input_total + state["output_tokens"]
            state["hit_rate"] = (
                round(state["input_cached"] / input_total, 4) if input_total else 0.0
            )
            state["key"] = key
            items.append(state)
        items.sort(key=lambda item: item["total_tokens"], reverse=True)
        return items[: max(1, limit)]

    def series_by_turn(
        self,
        points: int | None = None,
        umo: str | None = None,
        model: str | None = None,
    ) -> list[dict[str, Any]]:
        """按**轮次**聚合的折线数据（每次调用一点 → 每轮一点）。

        为什么需要它：一轮用户消息里 tool loop 会调很多次，其中「调工具」
        那几步输入小、命中率低，一次一点地画出来会在图上扎出一串噪声针，
        把整体趋势盖住。按轮次聚合后，一轮只出一个加权命中率：
        ``Σ命中 ÷ Σ输入``（同一口径，不是对各次命中率求平均）。

        与 :meth:`series` 的区别：

        - ``series``：一次调用一个点（看单次构成用）
        - ``series_by_turn``：一轮一个点（看趋势用）

        Args:
            points: 取最近多少轮，默认 ``series_points``。
            umo: 只统计该会话。
            model: 只统计该模型。

        Returns:
            list[dict]: 每轮一项，按时间正序。字段与 ``series`` 对齐，
                另外带 ``calls``（这一轮里有几次调用）、``turn_id``、以及
                ``first_step``（命中率是否主要由新上下文决定）。
                注意 ``series_points`` 在轮次级也按「轮」计数 —— 同样的
                点数覆盖的时间窗更长，这正是它更适合看趋势的原因。
        """
        count = points or self.config.series_points
        records = self._filtered(umo, model)

        rows: dict[str, dict[str, Any]] = {}
        for record in records:
            turn_id = record.turn_id or f"{record.umo}:{int(record.ts)}"
            state = rows.get(turn_id)
            if state is None:
                state = {
                    "ts": record.ts,
                    "umo": record.umo,
                    "model": _record_model_key(record),
                    "turn_id": turn_id,
                    "calls": 0,
                    "output": 0,
                    "context_tokens": 0,
                    "context_limit": 0,
                    "estimated": False,
                    "no_cache": False,
                    "_cached": 0,
                    "_total": 0,
                    "_last_ts": record.ts,
                }
                rows[turn_id] = state
            state["calls"] += 1
            state["output"] += record.output
            state["context_tokens"] = record.context_tokens
            state["context_limit"] = record.context_limit or state["context_limit"]
            state["context_tokens"] = max(state["context_tokens"], record.context_tokens)
            state["estimated"] = state["estimated"] or record.estimated
            # 整轮都来自不缓存模型时，这个点也不参与命中率
            state["no_cache"] = state["no_cache"] or record.no_cache
            if not record.no_cache:
                state["_cached"] += record.input_cached
                state["_total"] += record.input_total
            # 一轮里模型/起始时间以最后一次调用为准（step 递增）
            if record.ts >= state["_last_ts"]:
                state["_last_ts"] = record.ts
                state["model"] = _record_model_key(record)
                state["ts"] = record.ts
                state["umo"] = record.umo or state["umo"]

        items = list(rows.values())
        for state in items:
            total = state.pop("_total", 0)
            cached = state.pop("_cached", 0)
            state.pop("_last_ts", None)
            state["hit_rate"] = round(cached / total, 4) if total else 0.0
            # 上下文占比：按每个点自己的窗口算。跨模型 / 跨会话时窗口不同，
            # 直接拿绝对 token 数画一张图没有可比性 —— 这也是「全部会话」
            # 模式下曲线毫无意义的根源。前端在单选会话时用绝对 token，
            # 多会话时改用这个占比，同一根轴才有意义。
            limit = state["context_limit"]
            state["usage_ratio"] = (
                round(min(1.0, state["context_tokens"] / limit), 4) if limit else 0.0
            )
            state["usage_ratio_raw"] = (
                round(state["context_tokens"] / limit, 4) if limit else 0.0
            )
            # 只有「整轮都没有可缓存调用」才标成不计缓存。
            # 注意不能只看 no_cache 标记 —— 一轮里若混了不缓存模型（例如
            # 主模型 + 免费视觉模型），这一轮仍然有可计算的命中率，标成
            # 不计缓存会把正常的点从曲线上抹掉。
            state["no_cache"] = total == 0
            # first_step：这一轮以「新上下文」为主（缓存还没建起来）。
            # 这类低命中是 prompt cache 的固有特性（第一次读这段前缀必然
            # 未命中），不是异常，前端可以画得淡一些。
            state["first_step"] = state["hit_rate"] < self.config.low_hit_rate
        items.sort(key=lambda item: item["ts"])
        # 在**完整**（截断前）的轮次序列上标注上下文回落，否则窗口里第一轮
        # 找不到上一轮、压缩会被漏标。截断放在标注之后。
        annotate_cache_breaks(items, low_hit_rate=self.config.low_hit_rate)
        return items[-max(2, count) :]

    def series(
        self,
        points: int | None = None,
        umo: str | None = None,
        model: str | None = None,
    ) -> list[dict[str, Any]]:
        """最近 N 次调用的折线数据：时间、命中率、上下文长度、占比与中断归因。"""
        count = points or self.config.series_points
        entries = annotate_cache_breaks(
            [
                {
                    "ts": r.ts,
                    "umo": r.umo,
                    "model": _record_model_key(r),
                    "estimated": r.estimated,
                    "no_cache": r.no_cache,
                    "hit_rate": round(r.hit_rate, 4),
                    "context_tokens": r.context_tokens,
                    "context_limit": r.context_limit,
                    # 占比是每个点自己的窗口算的（跨模型会话里窗口会变），
                    # 因此不能用一个全局上限去缩放曲线。
                    "usage_ratio": round(r.usage_ratio, 4),
                    "output": r.output,
                }
                for r in self._filtered(umo, model)
            ],
            low_hit_rate=self.config.low_hit_rate,
        )
        # 先标注再截取：窗口里第一条若拿不到同会话上一条，就测不出回落。
        return entries[-max(2, count) :]

    def snapshot(
        self,
        session_limit: int = 100,
        record_limit: int = 80,
        *,
        umo: str | None = None,
        model: str | None = None,
        chart: str = "call",
    ) -> dict[str, Any]:
        """给 WebUI 页面的完整快照。

        Args:
            session_limit: 返回多少个会话。
            record_limit: 返回多少条明细。
            umo: 只统计该会话；None 表示全部会话。
            model: 只统计该模型；None 表示全部模型。
            chart: 折线聚合方式。``call`` = 一次调用一个点（看单次构成）；
                ``turn`` = 一轮一个点（看趋势，把 tool loop 的噪声摊平）。
                两者会同时返回：``series`` 永远是调用级，``series_by_turn``
                永远是轮次级，前端按需选用，切换时不用重新请求。

        Returns:
            dict: 全部字段都按 umo / model 筛过；**但 ``models`` 与
            ``session_options`` 例外** —— 它们始终是全量列表。理由见下：
            下拉框的数据源不能跟着筛选收窄，否则选中一项之后列表里就只剩
            它自己，想换另一项必须先清空筛选。
        """
        selected_session = None
        sessions = self.session_list(session_limit, umo, model)
        # 空串是「未标记会话」这个有效筛选，所以用 is not None 判断
        if umo is not None:
            selected_session = sessions[0] if sessions else None

        # 下拉框数据源：全量，不随任何筛选收窄
        session_options = self.session_list(200)
        models = self.model_list(200)
        selected_model = None
        if model:
            selected_model = next(
                (item for item in models if item["key"] == model), None
            )

        return {
            "totals": self.totals(umo, model),
            "recent_hit_rate": self.recent_hit_rate(20, umo, model),
            "sessions": sessions,
            "session_options": session_options,
            "turns": self.turn_list(40, umo, model),
            "records": self.recent_records(record_limit, umo, model),
            "series": self.series(None, umo, model),
            "series_by_turn": self.series_by_turn(None, umo, model),
            "chart_mode": "turn" if chart == "turn" else "call",
            "models": models,
            "filter": {"umo": umo or "", "model": model or ""},
            "selected_session": selected_session,
            "selected_model": selected_model,
            "config": {
                "max_records": self.config.max_records,
                "series_points": self.config.series_points,
                "low_hit_rate": self.config.low_hit_rate,
                "high_usage": self.config.high_usage,
            },
            "generated_at": time.time(),
        }

    # -- 维护 ---------------------------------------------------------------
    def prune_orphan_sessions(self) -> int:
        """删掉「在会话表里、但当前记录里一条都没有」的会话。

        回填之后必须调一次。回填是「先清空再按账本重建」，记录只保留
        ``max_records`` 条；如果会话表里还留着更早的会话，面板上就会出现
        一批**点开是空的**选项 —— 用户会以为这些会话坏了。

        保留它们没有意义：没有记录就没有明细、没有折线，会话行上那些
        聚合数字也无从核对。

        Returns:
            int: 清掉的会话数。
        """
        with self._lock:
            alive = {r.umo or "" for r in self._recent}
            dead = [umo for umo in self._sessions if umo not in alive]
            for umo in dead:
                self._sessions.pop(umo, None)
            # 轮次同理：没有对应记录的轮次也清掉
            dead_turns = [
                tid
                for tid, turn in self._turns.items()
                if (turn.umo or "") not in alive
            ]
            for tid in dead_turns:
                self._turns.pop(tid, None)
            if dead:
                self._total_turns = len(self._turns)
            return len(dead)

    def reset(self) -> None:
        """清空全部统计。"""
        with self._lock:
            self._recent.clear()
            self._sessions.clear()
            self._turns.clear()
            # 清空后账本键也要清，否则「清空统计」后再同步会把旧账本当成
            # 已并入而全部跳过，面板永远是空的。
            self._ledger_keys.clear()
            self._total_calls = 0
            self._total_input_other = 0
            self._total_input_cached = 0
            self._total_output = 0
            self._total_estimated = 0
            self._total_turns = 0
            self._total_no_cache_calls = 0
            self._total_no_cache_input = 0
            self._started_at = time.time()

    def save(self) -> bool:
        """把聚合状态与最近记录落盘。

        Returns:
            bool: 是否写入成功。
        """
        if self.state_path is None:
            return False
        with self._lock:
            payload = {
                "version": 3,
                "saved_at": time.time(),
                "started_at": self._started_at,
                "totals": {
                    "calls": self._total_calls,
                    "input_other": self._total_input_other,
                    "input_cached": self._total_input_cached,
                    "output": self._total_output,
                    "estimated": self._total_estimated,
                    "turns": self._total_turns,
                    "no_cache_calls": self._total_no_cache_calls,
                    "no_cache_input": self._total_no_cache_input,
                },
                "sessions": [s.to_dict() for s in self._sessions.values()],
                "turns": [t.to_dict() for t in self._turns.values()],
                "records": [r.to_dict() for r in self._recent],
            }
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.state_path)
            return True
        except OSError:
            return False

    def _load(self) -> None:
        if self.state_path is None or not self.state_path.is_file():
            return
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(payload, dict):
            return
        totals = payload.get("totals") or {}
        try:
            self._total_calls = int(totals.get("calls") or 0)
            self._total_input_other = int(totals.get("input_other") or 0)
            self._total_input_cached = int(totals.get("input_cached") or 0)
            self._total_output = int(totals.get("output") or 0)
            self._total_estimated = int(totals.get("estimated") or 0)
            self._total_turns = int(totals.get("turns") or 0)
            self._total_no_cache_calls = int(totals.get("no_cache_calls") or 0)
            self._total_no_cache_input = int(totals.get("no_cache_input") or 0)
            self._started_at = float(payload.get("started_at") or time.time())
        except (TypeError, ValueError):
            pass
        # 需要按记录重建的两种情况：
        #
        # 1. v1 文件没有 cacheable_* / no_cache_* 字段 —— 命中率分母里混着
        #    不缓存模型的 0%
        # 2. 会话表里存在 `unknown` 这种「旧代码把空 umo 改写来的」键
        #
        # 判据必须精确。不能用「会话键不在记录里」来判断：记录有 max_records
        # 上限、会话表独立保留，一个较早的会话完全可能不在当前记录窗口里，
        # 那属于正常情况，重建反而会把它抹掉。
        version = int(payload.get("version") or 1)
        need_rebuild = version < 3
        if not need_rebuild:
            for item in payload.get("sessions") or ():
                if not isinstance(item, dict):
                    continue
                # 只有「unknown」是旧代码的产物。真实的空 umo 会存成空串，
                # 那是合法会话，不能当成脏数据。
                if str(item.get("umo") or "") == "unknown":
                    need_rebuild = True
                    break

        for item in payload.get("sessions") or ():
            if not isinstance(item, dict):
                continue
            # 注意不能写 `not item.get("umo")`：空 umo 是「未标记会话」，
            # 是一个合法会话，用 truthiness 判断会把它整条丢掉。
            if "umo" not in item:
                continue
            fields = {k: v for k, v in item.items() if k in SessionState.__slots__}
            fields.pop("hit_rate", None)
            fields.pop("usage_ratio", None)
            try:
                self._sessions[str(item["umo"])] = SessionState(**fields)
            except TypeError:
                continue
        for item in payload.get("turns") or ():
            if not isinstance(item, dict) or not item.get("turn_id"):
                continue
            fields = {k: v for k, v in item.items() if k in TurnState.__slots__}
            fields.pop("hit_rate", None)
            try:
                self._turns[str(item["turn_id"])] = TurnState(**fields)
            except TypeError:
                continue
        for item in payload.get("records") or ():
            if not isinstance(item, dict):
                continue
            fields = {k: v for k, v in item.items() if k in RoundRecord.__slots__}
            try:
                self._recent.append(RoundRecord(**fields))
            except TypeError:
                continue
        # 重启后重建账本幂等键：已落盘的账本记录不该被再并一次
        for record in self._recent:
            if record.source == "ledger":
                self._ledger_keys.add(self._ledger_key(record.umo, record.ts))

        if need_rebuild:
            # 落盘文件里有旧代码留下的脏数据（v1 缺 cacheable_* 字段，或
            # 带着 `unknown` 会话键）。按记录重算会话表与轮次表，让它们与
            # 记录自洽。
            #
            # 注意保留那些「记录窗口之外」的会话：records 有 max_records 上限，
            # 而会话表独立保留更长的历史，重建时不该把它们抹掉。
            kept = {
                umo: state
                for umo, state in self._sessions.items()
                if umo != "unknown" and umo not in {r.umo or "" for r in self._recent}
            }
            for record in self._recent:
                self._apply_no_cache(record)
            self._sessions.clear()
            self._sessions.update(kept)
            self._turns.clear()
            self._total_calls = 0
            self._total_input_other = 0
            self._total_input_cached = 0
            self._total_output = 0
            self._total_estimated = 0
            self._total_turns = 0
            self._total_no_cache_calls = 0
            self._total_no_cache_input = 0
            for record in self._recent:
                self._total_calls += 1
                self._total_input_other += record.input_other
                self._total_input_cached += record.input_cached
                self._total_output += record.output
                if record.estimated:
                    self._total_estimated += 1
                if record.no_cache:
                    self._total_no_cache_calls += 1
                    self._total_no_cache_input += record.input_total
                self._update_session(record)
                self._update_turn(record)
            self._trim_sessions()

        # 老版本的状态文件没有 turns 字段：从已加载的记录重建，避免
        # 「累计轮次有数、最近轮次却空表」的错位显示。必须在 records
        # 加载之后做。
        if not self._turns and self._recent:
            for record in list(self._recent):
                turn_id = record.turn_id or f"{record.umo}:{int(record.ts)}"
                turn = self._turns.get(turn_id)
                if turn is None:
                    turn = TurnState(
                        turn_id=turn_id,
                        umo=record.umo,
                        started_at=record.ts,
                    )
                    self._turns[turn_id] = turn
                turn.calls += 1
                turn.input_cached += record.input_cached
                turn.input_total += record.input_total
                turn.output_tokens += record.output
                if record.no_cache:
                    turn.no_cache_calls += 1
                    turn.no_cache_input += record.input_total
                else:
                    turn.cacheable_cached += record.input_cached
                    turn.cacheable_total += record.input_total
                turn.context_tokens = record.context_tokens
                turn.context_limit = record.context_limit or turn.context_limit
                turn.updated_at = record.ts
            self._turns = OrderedDict(
                sorted(self._turns.items(), key=lambda kv: kv[1].updated_at)
            )
        while len(self._turns) > max(50, self.config.max_turns):
            self._turns.popitem(last=False)
