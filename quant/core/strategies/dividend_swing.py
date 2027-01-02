"""dividend_swing - 红利低波100基金年线偏离高抛低吸（场外净值申赎）。"""

from __future__ import annotations

import pandas as pd

from quant.core.strategies.base import Strategy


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
