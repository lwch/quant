"""
dividends.py - ETF 分红事件查询

背景
----
系统缓存使用新浪**未复权**价格，除息日价格会自然跳空（如高股息 ETF 在
除息日大额派现时，价格会明显跳空下跌）。
这不是真实亏损，而是现金分红的权利转移。回测引擎据此在除息日：
  1. 按持仓份额把现金分红计入现金；
  2. 同步下调持仓成本价，避免次日止损误判。

本模块负责把 config.ETF_DIVIDENDS 的分红事件按回测区间切片，并把
除息日对齐到实际交易日（除息日若非交易日则顺延到下一交易日）。
"""

from __future__ import annotations

import pandas as pd

from quant.core import config, data


def events_for(code: str, dates: pd.DatetimeIndex) -> list[tuple[pd.Timestamp, float]]:
    """
    返回该代码在 dates 覆盖区间内的分红事件 [(交易日, 每份分红), ...]。

    除息日若不在交易日序列中，顺延到其后的第一个交易日（除权价格跳空
    实际发生在复牌/交易日，分红在那天入账最贴近真实）。
    """
    raw = config.ETF_DIVIDENDS.get(str(code), [])
    if not raw or len(dates) == 0:
        return []
    first, last = dates[0], dates[-1]
    out: list[tuple[pd.Timestamp, float]] = []
    for ev in raw:
        ex = pd.Timestamp(ev["ex_date"])
        if ex < first or ex > last:
            continue
        if ex in dates:
            trade_day = ex
        else:
            later = dates[dates >= ex]
            if len(later) == 0:
                continue
            trade_day = later[0]
        out.append((trade_day, float(ev["per_share"])))
    return out


def schedule(data: dict[str, pd.DataFrame]) -> dict[pd.Timestamp, list[tuple[str, float]]]:
    """
    构建全区间分红日程：{交易日: [(code, 每份分红), ...]}。
    仅包含需要在除息日单独发现金入账的场内 ETF。
    引擎每个交易日 O(1) 查询，无需逐日扫描配置表。
    """
    dates = next(iter(data.values())).index
    sched: dict[pd.Timestamp, list[tuple[str, float]]] = {}
    for code in data:
        if config.is_fund(code):
            continue
        for trade_day, per_share in events_for(code, dates):
            sched.setdefault(trade_day, []).append((code, per_share))
    return sched


def fund_schedule(data: dict[str, pd.DataFrame]) -> dict[pd.Timestamp, list[tuple[str, float]]]:
    """场外基金分红展示日程（仅用于页面/报告披露，不入账现金）。"""
    if not data:
        return {}
    dates = next(iter(data.values())).index
    sched: dict[pd.Timestamp, list[tuple[str, float]]] = {}
    for code in data:
        if not config.is_fund(code):
            continue
        for ex, per_share in fund_events_for(code, dates):
            sched.setdefault(ex, []).append((code, per_share))
    return sched


def display_events_for(code: str, dates: pd.DatetimeIndex) -> list[tuple[pd.Timestamp, float]]:
    """返回区间内的分红事件（场内读配置入账表，场外读净值反推展示表）。"""
    if config.is_fund(code):
        return fund_events_for(code, dates)
    return events_for(code, dates)


def fund_events_for(code: str, dates: pd.DatetimeIndex) -> list[tuple[pd.Timestamp, float]]:
    """场外基金分红按区间切片，对齐到实际净值日。"""
    if len(dates) == 0:
        return []
    first, last = dates[0], dates[-1]
    out: list[tuple[pd.Timestamp, float]] = []
    for ex, per_share in data.fund_dividend_events(code):
        if ex < first or ex > last:
            continue
        if ex in dates:
            day = ex
        else:
            later = dates[dates >= ex]
            if len(later) == 0:
                continue
            day = later[0]
        out.append((day, per_share))
    return out
