"""monthly_rebalance - 月末固定权重再平衡。"""

from __future__ import annotations

from quant.core.strategies.base import Strategy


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
