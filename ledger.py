# -*- coding: utf-8 -*-
"""从 AstrBot 自己的请求账本读用量。

## 为什么要读账本

``@filter.on_llm_response`` 只在**最终回复**时触发（AstrBot 的
``ToolLoopAgentRunner._flush_pending_response``）。Agent 的 tool loop 里，
带工具调用的中间步骤不会触发这个钩子 —— 于是「一次用户消息 → 先调工具再
回复」这种常见流程，插件只记到最后一跳，前面的请求全丢了。

实测数据（本地 AstrBot 4.30.3，2026-12-11 18:50）：

    AstrBot chat_request_stats : 3 条，other=85356 cached=94080 out=1472
    DeepSeek 开放平台同一小时   : 命中 94080 + 未命中 85356 + 输出 1472 = 180908
    插件 on_llm_response 记到   : 1 条，other=1852  cached=88704 out=583

三条对得上平台，一条只有三分之一，命中率从 52.4% 虚高到 98.0%。

## 账本在哪

AstrBot 每次请求都在 ``provider.sources.chat_request.attempt()`` 的 finally
里写一条 ``ChatRequestStat``（表 ``chat_request_stats``），带
``token_input_other`` / ``token_input_cached`` / ``token_output`` / ``umo`` /
``provider_model`` / ``created_at``。这才是权威来源。

本模块以**只读**方式打开数据库，不写、不加锁、不改 schema。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LEDGER_TABLE = "chat_request_stats"


def _connect(db_path: str | Path) -> sqlite3.Connection:
    """以只读方式打开数据库。

    Args:
        db_path: SQLite 文件路径。

    Returns:
        sqlite3.Connection: 只读连接，row_factory 设为 Row。

    Raises:
        sqlite3.Error: 打开失败（文件不存在、权限不足等）。

    Note:
        调用方必须用 :func:`closing` 包住返回值，``with conn`` 只管理事务
        不关闭连接，Windows 上会把文件句柄一直占着。
    """
    path = Path(db_path)
    uri = f"file:{path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=3.0)
    conn.row_factory = sqlite3.Row
    return conn


def has_ledger(db_path: str | Path) -> bool:
    """数据库里是否有请求账本表。

    Args:
        db_path: SQLite 文件路径。

    Returns:
        bool: 表存在且至少有一列可读时为 True。
    """
    try:
        with closing(_connect(db_path)) as conn:
            row = conn.execute(
                "select name from sqlite_master where type='table' and name=?",
                (LEDGER_TABLE,),
            ).fetchone()
            return row is not None
    except sqlite3.Error:
        return False


def _to_epoch(value: Any) -> float | None:
    """把账本里的 created_at 转成 Unix 秒。

    账本存的是 UTC 的 ISO 字符串（``2026-12-11 10:50:18.123456``），
    也可能带时区后缀。解析失败就返回 None，由调用方跳过。

    Args:
        value: 数据库里的原始值。

    Returns:
        float | None: Unix 秒，或 None。
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


_SELECT_COLUMNS = """
    created_at, umo, provider_model, provider_id,
    token_input_other, token_input_cached, token_output, status,
    plugin_id, conversation_id
"""


def _row(raw) -> dict[str, Any] | None:
    """把一行 SQL 结果转成统一字典；时间解析不出来时返回 None。"""
    ts = _to_epoch(raw["created_at"])
    if ts is None:
        return None
    return {
        "ts": ts,
        "umo": str(raw["umo"] or ""),
        "model": str(raw["provider_model"] or ""),
        "provider_id": str(raw["provider_id"] or ""),
        "input_other": int(raw["token_input_other"] or 0),
        "input_cached": int(raw["token_input_cached"] or 0),
        "output": int(raw["token_output"] or 0),
        "status": str(raw["status"] or ""),
        # 这两个字段用来区分「用户对话」和「别的插件自己发的请求」：
        # 记忆插件、标题生成这类调用的 plugin_id 有值、conversation_id 为空。
        "plugin_id": str(raw["plugin_id"] or ""),
        "conversation_id": str(raw["conversation_id"] or ""),
    }


def fetch_since(
    db_path: str | Path,
    since_epoch: float,
    *,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """读取某时间点之后的全部请求记录。

    Args:
        db_path: SQLite 文件路径。
        since_epoch: 起始 Unix 秒，只返回 created_at 不早于它的记录。
        limit: 一次最多取多少条，防止异常数据把内存吃满。注意这是
            **最新**的 limit 条：增量同步要的是「刚刚发生的」，这个语义
            正好。

    Returns:
        list[dict]: 每条含 ts / umo / model / input_other / input_cached /
            output / status。按时间正序。
    """
    sql = f"""
        select {_SELECT_COLUMNS}
        from {LEDGER_TABLE}
        order by created_at desc
        limit ?
    """
    rows: list[dict[str, Any]] = []
    try:
        with closing(_connect(db_path)) as conn:
            for raw in conn.execute(sql, (max(1, int(limit)),)):
                item = _row(raw)
                if item is None or item["ts"] < since_epoch:
                    continue
                rows.append(item)
    except sqlite3.Error:
        return []
    rows.sort(key=lambda item: item["ts"])
    return rows


def fetch_recent(
    db_path: str | Path,
    *,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """读取**最近** limit 条请求记录（不看游标，用于回填）。

    与 :func:`fetch_since` 的区别只在排序方向的操作顺序：这里先按时间
    倒序取够 limit 条、再翻回正序，所以拿到的一定是「最新的那批」。
    ``fetch_since`` 是先倒序取 limit 条再按 since 过滤 —— 用来做回填时
    会因为历史记录太多而永远只拿到最近的一段。

    Args:
        db_path: SQLite 文件路径。
        limit: 要取多少条（从最新往回数）。

    Returns:
        list[dict]: 按时间正序。至少有一条可用记录时才返回非空。
    """
    sql = f"""
        select {_SELECT_COLUMNS}
        from {LEDGER_TABLE}
        order by created_at desc
        limit ?
    """
    rows: list[dict[str, Any]] = []
    try:
        with closing(_connect(db_path)) as conn:
            for raw in conn.execute(sql, (max(1, int(limit)),)):
                item = _row(raw)
                if item is None:
                    continue
                rows.append(item)
    except sqlite3.Error:
        return []
    rows.sort(key=lambda item: item["ts"])
    return rows


def fetch_recent_per_session(
    db_path: str | Path,
    *,
    per_session: int = 30,
) -> list[dict[str, Any]]:
    """每个会话各取最近 ``per_session`` 条（回填用）。

    为什么不是「总共取 N 条」：总取法会让活跃会话挤掉其他会话的全部记录，
    回填完只剩一两个会话有数据、其余点开是空的。

    **跳过没有 umo 的记录**：AstrBot 自己也会发 LLM 请求（会话标题生成、
    摘要等），那些请求的 ``umo`` 是 NULL、``plugin_id`` 也空，不属于任何
    用户会话。收进来只会在面板上多一个「未标记会话」选项，点开全是零散
    系统调用，没有统计价值。

    Args:
        db_path: SQLite 文件路径。
        per_session: 每个会话保留多少条。

    Returns:
        list[dict]: 按时间正序。字段同 :func:`fetch_since`。
    """
    per_session = max(1, int(per_session))
    sql = f"""
        select {_SELECT_COLUMNS}
        from (
            select *, row_number() over (
                partition by ifnull(umo, '') order by created_at desc
            ) as rn
            from {LEDGER_TABLE}
            where umo is not null and umo <> ''
        )
        where rn <= ?
        order by created_at
    """
    rows: list[dict[str, Any]] = []
    try:
        with closing(_connect(db_path)) as conn:
            for raw in conn.execute(sql, (per_session,)):
                item = _row(raw)
                if item is None:
                    continue
                rows.append(item)
    except sqlite3.Error:
        # 老版本 SQLite 不支持窗口函数：退回「总共取一大把」，至少能出数据
        return fetch_recent(db_path, limit=per_session * 20)
    rows.sort(key=lambda item: item["ts"])
    return rows


def count_rows(db_path: str | Path) -> int:
    """账本里有多少条记录（用于给用户报「能回填多少」）。

    Args:
        db_path: SQLite 文件路径。

    Returns:
        int: 记录总数；读不到时为 0。
    """
    try:
        with closing(_connect(db_path)) as conn:
            row = conn.execute(f"select count(*) from {LEDGER_TABLE}").fetchone()
            return int(row[0] or 0) if row else 0
    except sqlite3.Error:
        return 0


def fetch_range(
    db_path: str | Path,
    since_epoch: float,
    until_epoch: float,
) -> list[dict[str, Any]]:
    """读取给定时间窗内的请求记录。

    Args:
        db_path: SQLite 文件路径。
        since_epoch: 窗口起点（含）。
        until_epoch: 窗口终点（不含）。

    Returns:
        list[dict]: 同 :func:`fetch_since`，只保留窗口内记录。
    """
    return [
        item
        for item in fetch_since(db_path, since_epoch)
        if item["ts"] < until_epoch
    ]
