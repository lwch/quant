"""
strategies.py - 策略框架与内置策略

设计原则
--------
1. 策略只输出 **目标权重** dict {code: weight}，不直接下单；下单由回测引擎统一执行。
2. 策略输入的数据严格截断到决策日（含）， **不允许访问未来数据**。
3. 所有策略只能输出白名单内的 ETF 代码（引擎会二次校验）。
4. 参数全部可配置，便于 walk-forward 调优。

当前内置策略
------------
- CycleRotation   ：牛熊风格轮动（创业板 ↔ 银行ETF）
- MonthlyRebalance：月末固定权重再平衡（创业板 + 银行ETF）
- DividendSwing   ：红利低波100基金（016128）年线偏离高抛低吸（分红再投复权净值）

如何新增策略
------------
1. 继承 Strategy 基类，设置唯一的 name，实现 generate(date, data, current_weights)。
2. 如需默认参数，在 config.py 的 STRATEGY_PARAMS 中增加同名键。
3. 在文件末尾的 STRATEGY_REGISTRY 中注册：{"name": YourClass}。
注册后 Web 界面与命令行会自动识别该策略，无需改动其他模块。
"""

from __future__ import annotations

from abc import ABC, abstractmethod

import numpy as np
import pandas as pd

import config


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


class CycleRotation(Strategy):
    """
    牛熊风格轮动：创业板牛市持有创业板、跌破年线切换防御端 ETF（默认银行ETF）。

    逻辑（只用决策日及之前数据，无未来函数）：
      1. 以创业板 ETF 收盘价相对其 N 日移动均线（默认 260 = 牛熊分界年线）判断牛熊：
         收盘价在年线之上视为牛市 → 满仓创业板；
         收盘价跌破年线（可选缓冲带）视为转熊 → 切换到防御端 ETF（默认银行ETF）。
      2. 防御标的尚未上市时，转熊信号下降为「空仓持币」，不交易不存在的行情。
      3. 缓冲带 buffer：跌破年线 (1-buffer) 才确认转熊，减少均线附近来回切换。

      4. 入场质量过滤（可选，默认关闭）：新建仓时若年线趋势仍向下、或价格过度偏离年线
       （暴涨追高），则暂不切入创业板、先待在防御端 ETF。已持有创业板时不过滤，出场规则不变，
       避免把大级别牛市的持仓洗出去。仅用决策日及之前数据，无未来函数。
      5. 移动止盈（由引擎执行）：追踪创业板持仓期最高收盘价，若处于盈利状态且从峰值回撤
       达到 RISK_CONFIG["take_profit_trail"]（默认 15%，0=关闭），**并且现价高于牛熊均线
       take_profit_min_gap（默认 15%，0=不限高度）以上**（即「涨高后见顶」），则次日开盘
       提前切到防御端 ETF 锁定利润，并在 take_profit_cooldown 个交易日内禁止买回，
       避免刚止盈就接回；年线附近的急跌视为牛市中途回调，不触发止盈。

    参数：ma_window=260, buffer=0.0, bull_code=159915, bear_code=512800, rebalance_days=5,
          slope_min=-1.0(年线斜率下限，默认关闭), gap_max=10.0(距年线上限，默认关闭)
    """

    name = "cycle_rotation"
    # 牛市端涨高后见顶回落时提前止盈锁定利润，切换防御端并冷却，避免立刻买回
    use_take_profit = True

    def stop_loss_codes(self) -> set[str]:
        # 只对进攻端（创业板）设个股止损；防御端（银行）已是在转熊后买入，
        # 再按 10% 止损会割在熊市低点、随后又买回，只产生无谓亏损。
        # 防御端的退出由「创业板转牛，切回创业板」信号承担。
        return {str(self.params["bull_code"])}

    def take_profit_codes(self) -> set[str]:
        return {str(self.params["bull_code"])}

    def take_profit_target(self, code: str) -> dict[str, float]:
        if code == str(self.params["bull_code"]):
            return {str(self.params["bear_code"]): 1.0}
        return {}

    def generate(self, date, data, current_weights=None):
        p = self.params
        ma_window = int(p["ma_window"])
        buffer = float(p["buffer"])
        bull = str(p["bull_code"])
        bear = str(p["bear_code"])

        s = data[bull]["close"].dropna()
        if len(s) < ma_window:
            # 历史不足：默认持有创业板
            return {bull: 1.0}
        ma_series = s.rolling(ma_window).mean()
        ma = ma_series.iloc[-1]
        bullish = bool(s.iloc[-1] > ma * (1.0 - buffer))

        def defensive():
            # 转熊 / 过滤：防御标的有有效行情则切换，否则空仓
            if bear in data and data[bear]["close"].notna().any():
                return {bear: 1.0}
            return {}

        if not bullish:
            return defensive()

        # 已持有创业板：维持原样，不被入场过滤洗出；出场仍由上面的年线判断决定
        if current_weights and current_weights.get(bull, 0) > 0.5:
            return {bull: 1.0}

        # 新建仓：入场质量过滤（默认哨兵值 -1 / 10 不触发，结果与原策略完全一致）
        slope_min = float(p.get("slope_min", -1.0))
        gap_max = float(p.get("gap_max", 10.0))
        if slope_min > -1.0 and len(ma_series) > 20:
            slope = ma / ma_series.iloc[-21] - 1.0     # 年线 20 日斜率
            if slope < slope_min:
                return defensive()
        if gap_max < 10.0:
            gap = s.iloc[-1] / ma - 1.0                # 价格高于年线的幅度
            if gap > gap_max:
                return defensive()
        return {bull: 1.0}

    def describe_sell(self, date, code, target, held_value):
        p = self.params
        bull = str(p["bull_code"])
        bear = str(p["bear_code"])
        # 文案按白名单动态取名，避免换防御标的后仍显示旧标的名
        bull_name = config.etf_short(bull)
        bear_name = config.etf_short(bear)
        if code == bull and bear in target:
            return f"{bull_name}转熊，切{bear_name}ETF"
        if code == bear and bull in target:
            return f"{bull_name}转牛，切回{bull_name}"
        return "策略调仓"


class MonthlyRebalance(Strategy):
    """
    月末再平衡：每月最后一个交易日，把两只 ETF 调回固定目标权重（默认 50/50）。

    逻辑（无未来函数）：
      1. 只在「本月最后一个交易日」收盘后生成目标权重，次日开盘执行；
         其余交易日不产生新目标，维持现有持仓自然漂移。
      2. 月末判定用完整交易日历：若下一个交易日与当前日期跨月，或当前为回测末尾，
         则今天就是本月最后交易日。交易日历是事先公布的确定信息，不是行情数据。
      3. 目标权重为两只 ETF 的固定比例，未上市的空仓部分不强行补齐。

    参数：bull_code=159915, bear_code=512800, weight_bull=0.5, weight_bear=0.5
    """

    name = "monthly_rebalance"
    # 机械再平衡不做择时：跌了补仓、涨了减仓，故关闭个股止损，
    # 否则止损清仓会打断固定比例持有逻辑（且清仓后月末才重建，长期空仓）。
    use_stop_loss = False

    def is_rebalance_day(self, date, dates) -> bool:
        # 找到 date 在完整交易日索引中的位置
        pos = dates.searchsorted(date)
        if pos < 0 or pos >= len(dates):
            return False
        # 区间最后一个交易日：视为所在月的月末
        if pos == len(dates) - 1:
            return True
        nxt = dates[pos + 1]
        # 下一个交易日跨月 → 今天就是本月最后交易日
        return (nxt.year, nxt.month) != (date.year, date.month)

    def generate(self, date, data, current_weights=None):
        p = self.params
        bull = str(p["bull_code"])
        bear = str(p["bear_code"])
        wb = max(0.0, float(p["weight_bull"]))
        wa = max(0.0, float(p["weight_bear"]))
        total = wb + wa
        if total <= 0:
            return {}
        target: dict[str, float] = {}
        for code, w in ((bull, wb), (bear, wa)):
            # 未上市（全为 NaN）的标的跳过，不交易不存在的行情
            if code in data and data[code]["close"].notna().any():
                target[code] = w / total
        return target

    def describe_sell(self, date, code, target, held_value):
        return "月末再平衡，调回目标权重"


class DividendSwing(Strategy):
    """
    红利低波100基金（016128）高抛低吸：按净值相对年线的偏离度分档加减仓。

    逻辑（只用决策日及之前数据，无未来函数）：
      1. 偏离度 bias = 收盘价 / MA(ma_window) - 1；低于均线越深越便宜，高于越多越贵。
      2. 把 bias 在 [low_bias, high_bias] 之间线性映射到 [max_weight, min_weight]：
         bias <= low_bias  → 满仓（max_weight，默认 100%）
         bias >= high_bias → 底仓（min_weight，默认 40%）
      3. 目标仓位按 step（默认 20%）离散成档位，并叠加 hysteresis 滞回带
         （默认 0.02：偏离度需越过相邻档位边界 2 个百分点才换档），配合引擎
         min_rebalance_diff（总资产 2%），避免在均线附近来回加减仓。
      4. 关闭个股止损：均值回归策略下跌是加仓机会，止损割肉会破坏低吸逻辑；
         高位保留底仓而非清仓，既锁定部分利润，也避免单边上涨行情踏空、持续领取分红。
      5. 场外基金分红已通过「分红再投复权净值」逐日反映在净值曲线中，无需
         额外现金入账；A 类管理费/托管费已含在净值（无销售服务费），申购费 0.12%
         （平台 1 折优惠，原费率 1.20%），赎回费按持有自然日 <7 日 1.5%、
         7~30 日 0.3%、≥30 日 0。

    参数：code=016128, ma_window=240, low_bias=-0.03, high_bias=0.10,
          min_weight=0.4, max_weight=1.0, step=0.2, hysteresis=0.02, rebalance_days=1
    """

    name = "dividend_swing"
    # 高抛低吸：跌了补仓而非止损割肉，故关闭个股止损
    use_stop_loss = False

    def __init__(self, params: dict | None = None):
        super().__init__(params)
        # 记录「触发减仓的信号日」偏离度，供次日成交时 describe_sell 输出准确原因
        self._last_sell_bias: float | None = None

    def generate(self, date, data, current_weights=None):
        p = self.params
        code = str(p["code"])
        if code not in data:
            return {}
        s = data[code]["close"].dropna()
        if s.empty:
            return {}
        ma_window = max(2, int(p["ma_window"]))
        if len(s) < ma_window:
            # 上市未满一个完整均线周期：直接持有，不做高抛低吸
            self._last_sell_bias = None
            return {code: 1.0}
        ma = s.rolling(ma_window).mean().iloc[-1]
        if not ma or pd.isna(ma) or ma <= 0:
            return {}
        bias = float(s.iloc[-1] / ma - 1.0)

        lo, hi = float(p["low_bias"]), float(p["high_bias"])
        mn, mx = max(0.0, float(p["min_weight"])), min(1.0, float(p["max_weight"]))
        step = max(0.05, float(p["step"]))
        level = (hi - bias) / (hi - lo) if hi > lo else 0.5
        level = max(0.0, min(1.0, level))
        raw = mn + (mx - mn) * level
        wgt = round(raw / step) * step
        wgt = max(mn, min(mx, wgt))
        held = float((current_weights or {}).get(code, 0.0))

        # 档位滞回：以当前持仓档位为中心建立 ±(0.5 + hyst) 档的死区，
        # 只有偏离度越过相邻档位边界达到 hysteresis 才换档，避免边界附近反复买卖。
        # 场外基金零申赎费时边界往返尤其明显，滞回可显著降换手且提升收益/夏普。
        hyst = float(p.get("hysteresis", 0.0))
        if hyst > 0 and held > 0 and hi > lo:
            span = (mx - mn) / step
            idx = max(0.0, min(span, level * span))
            cur_idx = max(0.0, min(span, (held - mn) / step))
            band = 0.5 + hyst / (hi - lo) * span
            if idx <= cur_idx + band and idx >= cur_idx - band:
                wgt = held

        self._last_sell_bias = bias if wgt + 1e-6 < held else None
        return {code: round(wgt, 4)} if wgt > 0 else {}

    def describe_sell(self, date, code, target, held_value):
        bias = self._last_sell_bias
        ma_window = int(self.params["ma_window"])
        if bias is not None:
            return f"高抛减仓（偏离{ma_window}日线{bias*100:+.1f}%）"
        return "策略调仓"


# ---------------------------------------------------------------------------
# 策略注册表
# 新增策略后在此注册，例如：{"my_strategy": MyStrategy}
# ---------------------------------------------------------------------------
STRATEGY_REGISTRY: dict[str, type[Strategy]] = {
    "cycle_rotation": CycleRotation,
    "monthly_rebalance": MonthlyRebalance,
    "dividend_swing": DividendSwing,
}


def build_strategy(name: str, params: dict | None = None) -> Strategy:
    """按名称构造策略。"""
    if name not in STRATEGY_REGISTRY:
        raise ValueError(
            f"未知策略 {name}。当前已注册策略：{list(STRATEGY_REGISTRY) or '（空）'}。"
            "请先实现策略类并注册到 STRATEGY_REGISTRY。"
        )
    return STRATEGY_REGISTRY[name](params)
