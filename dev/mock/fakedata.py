# -*- coding: utf-8 -*-
"""本地联调用的假数据生成器。

不启动 AstrBot，也能造出和真机字段完全一致的统计数据，用于前端开发。
数字是伪造的，但**结构、口径、量级关系**都跟真机一致：

- 一轮（turn）= 一条用户消息，里面有 1~4 次模型调用（tool loop 的 step）
- 同一轮里第一步通常完全没命中缓存，后续步骤因为前缀复用命中率陡升
- 上下文长度随轮次增长，偶尔因压缩回落到一半
- 少量记录标成 ``estimated``，模拟 provider 不回 usage 的情况
"""

from __future__ import annotations

import math
import random
import time
from typing import Iterable

from monitor import ContextMonitor, MonitorConfig, RoundRecord

SESSIONS: list[tuple[str, str, int]] = [
    ("aiocqhttp:FriendMessage:1234567890", "deepseek-chat", 163840),
    ("aiocqhttp:GroupMessage:987654321", "deepseek-chat", 163840),
    ("webchat:FriendMessage:demo_user", "claude-sonnet-4.5", 200000),
    ("aiocqhttp:FriendMessage:2233445566", "gpt-4.1-mini", 1047576),
    ("telegram:FriendMessage:778899", "gemini-2.5-pro", 1048576),
    ("webchat:FriendMessage:test_bot", "qwen-max", 32768),
    ("discord:GroupMessage:445566", "deepseek-reasoner", 65536),
]


def _step_hit_rate(step: int, rng: random.Random) -> float:
    """模拟 prompt cache 在 tool loop 里的典型形态。

    第一步整段新上下文，命中率通常很低；第一步之后前缀已进缓存，
    后续步骤命中率迅速抬到高位。
    """
    if step <= 1:
        return max(0.0, min(0.6, rng.gauss(0.16, 0.14)))
    base = 0.62 + 0.34 * (1 - math.exp(-(step - 1) * 1.4))
    return max(0.0, min(0.985, base + rng.gauss(0, 0.05)))


def build(
    *,
    turns: int = 90,
    seed: int = 20261209,
    span_seconds: float = 7200.0,
    estimated_every: int = 37,
) -> ContextMonitor:
    """构造一份填好数据的 monitor。

    Args:
        turns: 生成多少轮对话。
        seed: 随机种子，保证多次运行结果可控。
        span_seconds: 数据时间跨度（秒）。
        estimated_every: 每 N 次调用把一条标成估算值。

    Returns:
        ContextMonitor: 已填充数据的实例（不落盘）。
    """
    rng = random.Random(seed)
    monitor = ContextMonitor(
        MonitorConfig(
            max_records=max(200, turns * 6),
            max_turns=500,
            max_sessions=500,
            series_points=240,
            low_hit_rate=0.3,
            high_usage=0.85,
        )
    )
    now = time.time()
    start = now - span_seconds

    context: dict[str, float] = {umo: rng.uniform(1800, 6000) for umo, _, _ in SESSIONS}
    total_calls = 0
    # 预估总调用数，用于把时间轴铺匀
    expected_calls = max(1, turns * 2)

    for turn_no in range(max(1, turns)):
        umo, model, limit = SESSIONS[turn_no % len(SESSIONS)]
        steps = rng.choices([1, 2, 3, 4], weights=[42, 31, 19, 8])[0]
        turn_id = f"{umo}#turn{turn_no:04d}"
        turn_start = start + span_seconds * (total_calls / expected_calls)

        for step in range(1, steps + 1):
            total_calls += 1
            grow = rng.uniform(1400, 3200) if step == 1 else rng.uniform(200, 1100)
            context[umo] = min(limit * 0.95, context[umo] + grow)
            # 接近窗口上限时触发一次压缩，长度回落
            if context[umo] > limit * 0.74 and rng.random() < 0.3:
                context[umo] *= rng.uniform(0.32, 0.52)

            rate = _step_hit_rate(step, rng)
            tokens = int(context[umo])
            cached = int(tokens * rate)
            other = max(1, tokens - cached)
            output = max(24, min(2400, int(rng.gauss(340, 180))))
            ts = turn_start + (step - 1) * rng.uniform(1.5, 12.0)

            monitor.record(
                RoundRecord(
                    ts=ts,
                    umo=umo,
                    turn_id=turn_id,
                    provider_id=model,
                    model=model,
                    input_other=other,
                    input_cached=cached,
                    output=output,
                    context_tokens=tokens,
                    context_limit=limit,
                    estimated=(total_calls % estimated_every == 0),
                    step=step,
                )
            )

        # 一轮结束，会话上下文再涨一点（用户下一条消息更长）
        context[umo] = min(limit * 0.95, context[umo] + rng.uniform(200, 900))

    return monitor


def refresh(monitor: ContextMonitor, *, count: int = 1, seed: int | None = None) -> None:
    """向已有 monitor 追加少量新数据，模拟「实时」增长。

    追加的是一条完整的新轮次（可能包含多个 step），上下文基于该会话
    当前长度继续增长，所以面板上的曲线会真的往上走。

    Args:
        monitor: 目标 monitor。
        count: 追加多少轮。
        seed: 随机种子；None 时用当前时间。
    """
    rng = random.Random(seed if seed is not None else int(time.time() * 1000))
    existing = monitor.session_list(50)
    if existing:
        pool = [
            (
                str(item.get("umo") or ""),
                str(item.get("model") or "demo-model"),
                int(item.get("context_limit") or 128000),
                float(item.get("context_tokens") or 4000),
            )
            for item in existing
        ]
    else:
        pool = [(umo, model, limit, 4000.0) for umo, model, limit in SESSIONS[:3]]

    now = time.time()
    for index in range(max(1, count)):
        umo, model, limit, current = rng.choice(pool)
        steps = rng.choices([1, 2, 3], weights=[55, 32, 13])[0]
        turn_id = f"{umo}#live{int(now * 1000) + index}"
        context = current

        for step in range(1, steps + 1):
            context = min(limit * 0.95, context + rng.uniform(300, 2200))
            rate = _step_hit_rate(step, rng)
            tokens = int(context)
            cached = int(tokens * rate)
            monitor.record(
                RoundRecord(
                    ts=now + index * 0.5 + step * 0.2,
                    umo=umo,
                    turn_id=turn_id,
                    provider_id=model,
                    model=model,
                    input_other=max(1, tokens - cached),
                    input_cached=cached,
                    output=max(24, int(rng.gauss(300, 150))),
                    context_tokens=tokens,
                    context_limit=limit,
                    estimated=(rng.random() < 0.04),
                    step=step,
                )
            )


def rebuild(monitor: ContextMonitor, *, seed: int = 20261209) -> None:
    """原地重建一整份数据，模拟真机的「从账本回填」。

    真机是清空后从 SQLite 账本重建；mock 里没有账本，所以清空后用同一颗
    随机种子重新造一遍 —— 效果等价：数字会重置成一份完整的历史，而不是
    清零或叠加。

    Args:
        monitor: 目标 monitor（会被清空后重新填充）。
        seed: 随机种子，保证可重复。
    """
    monitor.reset()
    fresh = build(seed=seed)
    for record in list(fresh._recent):  # noqa: SLF001 - 同包内复用，故意直取
        monitor.record(
            RoundRecord(
                ts=record.ts,
                umo=record.umo,
                turn_id=record.turn_id,
                provider_id=record.provider_id,
                model=record.model,
                input_other=record.input_other,
                input_cached=record.input_cached,
                output=record.output,
                context_tokens=record.context_tokens,
                context_limit=record.context_limit,
                estimated=record.estimated,
                step=record.step,
            )
        )


def iter_sessions() -> Iterable[tuple[str, str, int]]:
    """暴露会话定义，方便 mock 服务做参数校验。"""
    return iter(SESSIONS)
