"""cycle_rotation - 牛熊风格轮动：创业板牛市持有创业板、跌破年线切换防御端。"""

from __future__ import annotations

from quant.core import config
from quant.core.strategies.base import Strategy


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
        # 只对进攻端设个股止损；防御端已是在转熊后买入，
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
        # 文案按标的池动态取名，避免换防御标的后仍显示旧标的名
        bull_name = config.etf_short(bull)
        bear_name = config.etf_short(bear)
        if code == bull and bear in target:
            return f"{bull_name}转熊，切{config.etf_name(bear)}"
        if code == bear and bull in target:
            return f"{bull_name}转牛，切回{bull_name}"
        return "策略调仓"
