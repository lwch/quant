"""
strategies.base - 策略基类与通用工具

设计原则
--------
1. 策略只输出 **目标权重** dict {code: weight}，不直接下单；下单由回测引擎统一执行。
2. 策略输入的数据严格截断到决策日（含）， **不允许访问未来数据**。
3. 策略可输出任意场内 ETF / 已配置场外基金代码；引擎只做风控约束（权重上限、总仓位）。
4. 参数全部可配置，便于 walk-forward 调优。

如何新增策略
------------
见本包 __init__.py 的「如何新增策略」说明。
"""

from __future__ import annotations

from abc import ABC, abstractmethod

import pandas as pd

from quant.core import config


class Strategy(ABC):
    """策略基类。所有策略须继承此类并实现 generate()。"""

    name = "base"

    # 风控开关（类属性，子类可覆盖）：默认开启个股止损、关闭移动止盈。
    # 机械再平衡类策略不做择时，跌了应补仓而非止损割肉，故关闭止损。
    # 组合回撤熔断已移除，不再需要对应开关。
    use_stop_loss = True
    use_take_profit = False

    def stop_loss_codes(self) -> set[str] | None:
        """返回需要个股止损监控的标的集合；None 表示全部持仓都监控。

        防御端/机械持仓跌了不应在低位割肉（策略目标仍是该标的，止损后很快又买回，
        只会锁定亏损并多付手续费），子类可覆盖为只监控进攻端标的。
        """
        return None

    def take_profit_codes(self) -> set[str]:
        """返回需要移动止盈监控的标的集合。默认空集（不启用）。"""
        return set()

    def take_profit_target(self, code: str) -> dict[str, float]:
        """止盈卖出后切换到的目标持仓。默认空仓，由子类指定防御端。"""
        return {}

    def __init__(self, params: dict | None = None):
        defaults = config.STRATEGY_PARAMS.get(self.name, {})
        self.params = config.normalize_params({**defaults, **(params or {})})

    @abstractmethod
    def generate(
        self,
        date: pd.Timestamp,
        data: dict[str, pd.DataFrame],
        current_weights: dict[str, float] | None = None,
    ) -> dict[str, float]:
        """
        在 date 日收盘后生成次日目标权重。

        data: {code: DataFrame}，每个 DataFrame 的索引 <= date。
        current_weights: 当前实际持仓权重 {code: weight}。
        return: {code: target_weight}，权重和 <= 1。
        """

    def describe_sell(self, date, code, target, held_value) -> str | None:
        """
        可选钩子：为策略主动卖出（非止损/非熔断）给出更具体的中文原因。
        引擎仅在卖出原因判定为「策略调仓」时调用；返回 None 时引擎回退为「策略调仓」。
        target 为当日生效目标权重，可据此判断切换方向。
        """
        return None

    def is_rebalance_day(self, date: pd.Timestamp, dates: pd.DatetimeIndex) -> bool | None:
        """
        可选钩子：决定 date 日收盘后是否调用 generate 重新评估目标权重。

        默认返回 None，表示完全由引擎的 rebalance_days 参数控制调仓频率。
        需要自定义调仓日历（如每月最后交易日）的策略可覆盖此方法，返回 True/False。
        dates 是回测区间的完整交易日索引（含 date 及之后），用于判断"月末最后一天"。
        注意：交易日历是事先公布的确定信息，用它判断月末不构成行情未来函数。
        """
        return None

    # ---------- 通用工具 ----------
    @staticmethod
    def _closes(data: dict[str, pd.DataFrame], code: str, n: int) -> pd.Series | None:
        # 去掉上市前的 NaN 空档，只保留该标的真实存在的收盘价序列；
        # 这样晚上市标的在上市前的回测日自然被跳过（有效序列不足 n 则返回 None）。
        s = data[code]["close"].dropna()
        return s.iloc[-n:] if len(s) >= n else None

    @staticmethod
    def _normalize(weights: dict[str, float], total: float = 1.0) -> dict[str, float]:
        s = sum(weights.values())
        if s <= 0:
            return {}
        return {c: round(w / s * total, 6) for c, w in weights.items() if w > 0}
