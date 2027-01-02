"""
engine.py - 回测引擎与模拟盘

回测口径
--------
- 信号在 t 日 **收盘后** 生成，t+1 日 **开盘价** 成交，杜绝未来函数。
- A 股 T+1：当日买入的 ETF 次日才能卖出。
- ETF 免印花税，仅计佣金（万 2.5，最低 5 元）+ 单边滑点（万 5）。
- 场外基金（016128）：按 T+1 日净值成交，无盘中滑点，申购费 0.12%（平台 1 折优惠，原费率 1.20%）；
  A 类赎回费按持有自然日分段：<7 日 1.5%、7~30 日 0.3%、≥30 日 0，份额精确到 0.01 份。
- 现金分红：新浪未复权行情在除息日价格自然跳空，引擎按持仓份额把现金分红
  计入现金，并同步下调持仓成本价，避免把除权当亏损、避免止损误触发。
- 份额拆分（真实份额口径）：回测使用原始未复权价；在 config.ETF_SPLITS 指定的
  拆分日，把持仓份额 ÷ratio、成本与峰值 ×ratio，使未复权价腰斩时持仓市值连续，
  成交价与份额均为当时真实值（与交易明细、K 线前复权价可互相换算）。
- 风控：单标的权重上限、无杠杆、个股止损与移动止盈（组合回撤熔断已移除，持仓数由策略目标决定）。
- 移动止盈：追踪持仓期最高收盘价，盈利且从峰值回撤达标时次日开盘卖出并切防御端，
  冷却期内禁止买回；除息日与成本价同步下调峰值，避免除权造成假止盈。

模拟盘基于同一引擎，输出「最新持仓 + 次日目标权重 + 待执行订单」，不接真实交易接口。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pandas as pd

from quant.core import config, dividends


class BacktestEngine:
    """事件驱动回测引擎。"""

    def __init__(self, data, strategy, trade_config=None, risk_config=None, window: int = 300):
        self.data = data
        self.strategy = strategy
        self.dates = next(iter(data.values())).index
        self.tc = {**config.trade_config(), **(trade_config or {})}
        self.rc = {**config.RISK_CONFIG, **(risk_config or {})}
        self.window = window  # 传给策略的最大历史窗口，兼顾性能与无未来函数

    # ---------- 交易成本 ----------
    def _fee(self, amount: float, code: str | None = None,
             short_redemption: bool = False, purchase: bool = False,
             holding_days: int | None = None, redemption_rate: float | None = None) -> float:
        # 场外基金（A 类）：申购费按平台 1 折优惠（016128 为 0.12%，原费率 1.20%）、0 印花税；
        # 赎回费按 FIFO 卖出份额的实际持有自然日分段（redemption_tiers，
        # 如 <7 日 1.5%、7~30 日 0.3%、≥30 日 0），兼容仅配置
        # short_redemption_days/short_redemption_fee 的旧字段。
        # 管理费/托管费已逐日计入净值，无销售服务费。
        if code and config.is_fund(code):
            spec = config.OFF_EXCHANGE_FUNDS[code]
            if purchase:
                return abs(amount) * float(spec.get("purchase_fee", 0.0))
            if redemption_rate is not None:
                return abs(amount) * float(redemption_rate)
            tiers = spec.get("redemption_tiers")
            if tiers and holding_days is not None:
                for tier in tiers:
                    if holding_days < int(tier["max_days"]):
                        return abs(amount) * float(tier["fee"])
                return 0.0
            if short_redemption:
                return abs(amount) * float(spec["short_redemption_fee"])
            return 0.0
        commission = max(abs(amount) * self.tc["commission_rate"], self.tc["min_commission"])
        stamp = abs(amount) * self.tc["stamp_duty"]
        return commission + stamp

    @staticmethod
    def _fund_redemption_rate(spec: dict, date, lots: list, sell_shares: float):
        """按 FIFO 卖出份额的实际持有天数计算加权赎回费率，并扣减买入批次。

        返回 (加权赎回费率, 剩余批次)。基金赎回按「先申购先赎回」确认份额，
        batches 为 [买入日, 剩余份额]，确保 7 日 / 30 日分段费率真实生效。
        """
        tiers = spec.get("redemption_tiers")
        need = float(sell_shares)
        weighted = 0.0
        remain: list = []
        for buy_date, lot_shares in lots:
            if need <= 1e-9:
                remain.append([buy_date, lot_shares])
                continue
            use = min(need, float(lot_shares))
            days = (date - pd.Timestamp(buy_date)).days
            rate = 0.0
            if tiers:
                for tier in tiers:
                    if days < int(tier["max_days"]):
                        rate = float(tier["fee"])
                        break
            elif days < int(spec["short_redemption_days"]):
                rate = float(spec["short_redemption_fee"])
            weighted += rate * use
            need -= use
            left = float(lot_shares) - use
            if left > 1e-9:
                remain.append([buy_date, left])
        return (weighted / float(sell_shares) if sell_shares > 0 else 0.0), remain

    # ---------- 风控约束 ----------
    def _apply_risk(self, target: dict[str, float]) -> dict[str, float]:
        if not target:
            return {}
        valid = {c: w for c, w in target.items() if c in config.SECTOR_ETFS and w > 0}
        # 单标的上限
        cap = float(self.rc["max_single_weight"])
        valid = {c: min(w, cap) for c, w in valid.items()}
        # 持仓数由策略目标权重自然决定，不再单独限制「最多持仓数」。
        # 总仓位无杠杆
        total = sum(valid.values())
        max_total = float(self.rc["max_total_position"])
        if total > max_total:
            valid = {c: w / total * max_total for c, w in valid.items()}
        return valid

    # ---------- 下单执行 ----------
    def _execute(self, date, target, cash, positions, open_prices,
                 stop_loss_codes=None, take_profit_codes=None):
        """
        stop_loss_codes: 当日因个股止损被强制剔除的标的集合，用于标注卖出原因。
        take_profit_codes: 当日因移动止盈被强制剔除的标的集合，用于标注卖出原因。
        组合回撤熔断已移除，不再有 liquidating 强制清仓路径。
        """
        trades = []
        stop_loss_codes = stop_loss_codes or set()
        take_profit_codes = take_profit_codes or set()
        equity = cash + sum(p["shares"] * open_prices.get(c, 0.0) for c, p in positions.items())
        target = self._apply_risk(target)
        target_value = {c: equity * w for c, w in target.items()}

        # 场内 ETF 按手（100 份）与佣金/滑点成交；场外基金按日净值申赎、
        # 份额精确到 0.01 份、无滑点、A 类收申购费，赎回费按 FIFO 份额持有天数分段计收。
        def _slip(code):
            return 0.0 if config.is_fund(code) else float(self.tc["slippage"])

        def _round_shares(code, raw):
            if config.is_fund(code):
                return int(max(0.0, raw) * 100) / 100.0
            lots = int(self.tc["lots"])
            return int(max(0.0, raw) / lots) * lots

        # 调仓阈值（买卖对称）：目标权重偏离超过该金额（按总资产占比）才交易，
        # 避免小幅漂移带来的成本侵蚀。卖出端与买入端共用同一口径。
        min_diff = float(self.rc["min_rebalance_diff"]) * equity

        # 1) 卖出（受 T+1 约束）
        for c in list(positions.keys()):
            pos = positions[c]
            px = open_prices.get(c)
            if px is None:
                continue
            held_value = pos["shares"] * px
            # 彻底调出目标 → 全额卖出；仍在目标内但超配超过 min_diff → 只卖超出部分。
            # 与买入端对称：两端都用 min_rebalance_diff（默认 2% 总资产）作为阈值。
            should_sell = (c not in target_value) or (held_value - target_value[c] >= min_diff)
            if not should_sell:
                continue
            if pos["buy_date"] >= date:  # T+1：当日买入不可卖
                continue
            exec_px = px * (1 - _slip(c))
            # 合并同日往返：标的仍在目标内（仅超配）时，只卖超出目标的部分，
            # 避免「全额清仓 → 买入阶段又买回」造成的双倍佣金与滑点。
            # 彻底调出目标（c not in target_value）才全额清仓。
            if c in target_value and target_value[c] > 0:
                excess_value = held_value - target_value[c]
                sell_shares = min(_round_shares(c, excess_value / exec_px), pos["shares"])
            else:
                sell_shares = pos["shares"]
            if sell_shares <= 0:
                continue
            amount = sell_shares * exec_px
            redemption_rate = None
            if config.is_fund(c):
                spec = config.OFF_EXCHANGE_FUNDS[c]
                redemption_rate, pos["lots"] = self._fund_redemption_rate(
                    spec, date, pos.get("lots", []), sell_shares)
            fee = self._fee(amount, c, redemption_rate=redemption_rate)
            cash += amount - fee
            # 卖出原因（优先级：个股止损 > 移动止盈 > 策略调仓）。
            # 策略可实现 describe_sell 钩子，给出更具体的文本（如「转熊切防御」）。
            if c in stop_loss_codes:
                reason = "个股止损"
            elif c in take_profit_codes:
                reason = "移动止盈"
            else:
                desc = getattr(self.strategy, "describe_sell", None)
                reason = (desc(date, c, target, held_value) if callable(desc) else None) or "策略调仓"
            trades.append({
                "date": date, "code": c, "name": config.SECTOR_ETFS[c],
                "side": "SELL", "shares": sell_shares, "price": round(exec_px, 4),
                "amount": round(amount, 2), "fee": round(fee, 2), "cash_after": round(cash, 2),
                "reason": reason,
            })
            pos["shares"] -= sell_shares
            if pos["shares"] <= 0:
                del positions[c]

        # 2) 买入 / 加仓（min_diff 已在上文按总资产口径算好，与卖出端共用）
        for c, tv in target_value.items():
            px = open_prices.get(c)
            if px is None:
                continue
            current_shares = positions[c]["shares"] if c in positions else 0
            diff = tv - current_shares * px
            if diff < min_diff:
                continue
            exec_px = px * (1 + _slip(c))
            shares = _round_shares(c, diff / exec_px)
            if shares <= 0:
                continue
            amount = shares * exec_px
            fee = self._fee(amount, c, purchase=True)
            # 现金不足则按比例缩减
            if amount + fee > cash:
                shares = _round_shares(c, max(0.0, cash - fee) / exec_px)
                if shares <= 0:
                    continue
                amount = shares * exec_px
                fee = self._fee(amount, c, purchase=True)
                if amount + fee > cash:
                    continue
            cash -= amount + fee
            if c in positions:
                pos = positions[c]
                total_cost = pos["cost"] * pos["shares"] + exec_px * shares
                pos["shares"] += shares
                pos["cost"] = total_cost / pos["shares"]
                pos["peak"] = max(pos.get("peak", pos["cost"]), exec_px)
                pos.setdefault("lots", []).append([date, shares])
            else:
                positions[c] = {"shares": shares, "cost": exec_px, "buy_date": date,
                                "first_buy_date": date, "peak": exec_px,
                                "lots": [[date, shares]]}
            trades.append({
                "date": date, "code": c, "name": config.SECTOR_ETFS[c],
                "side": "BUY", "shares": shares, "price": round(exec_px, 4),
                "amount": round(amount, 2), "fee": round(fee, 2), "cash_after": round(cash, 2),
            })

        return cash, positions, trades

    # ---------- 主循环 ----------
    def run(self) -> dict:
        cash = float(self.tc["initial_capital"])
        positions: dict[str, dict] = {}
        trades: list[dict] = []
        records: list[dict] = []

        pending_target: dict[str, float] = {}
        # 自定义调仓日历（如月末再平衡）的目标只在信号次日交易一次；
        # 普通策略每天都生成新目标，因此始终允许交易。
        pending_fresh = False
        last_rebalance_idx = -10**9
        rebalance_days = int(self.strategy.params.get("rebalance_days", 1))
        peak_all = cash      # 回撤统计用：全局历史最高，永不重置，保证报告=真实峰谷回撤
        forced_sell: set[str] = set()
        take_profit_sells: set[str] = set()
        # 止盈冷却：code -> 解锁交易日索引，期间禁止策略生成买回该标的的目标
        cooldown: dict[str, int] = {}
        tp_codes = set(self.strategy.take_profit_codes()) if getattr(self.strategy, "use_take_profit", False) else set()
        tp_trail = float(self.rc.get("take_profit_trail", 0.0))
        tp_cooldown = max(0, int(self.rc.get("take_profit_cooldown", 0)))
        tp_min_gap = float(self.rc.get("take_profit_min_gap", 0.0))
        # 高位止盈门槛以牛熊均线为基准，与策略的 ma_window 保持一致；
        # 预计算均线序列，避免逐日重复 rolling。
        tp_ma_window = int(self.strategy.params.get("ma_window", 260))
        tp_ma = {
            c: df["close"].rolling(tp_ma_window).mean()
            for c, df in self.data.items()
        }

        div_schedule = dividends.schedule(self.data)
        # 场外基金分红已逐日再投进复权净值，不另发现金；此处仅按当日持仓份额
        # 记录展示明细（in_nav=True），便于页面与报告披露每次分红，绝不重复入账。
        fund_div_schedule = dividends.fund_schedule(self.data)
        dividend_records: list[dict] = []
        fund_dividend_records: list[dict] = []
        # 份额拆分日对齐到交易日：{date: {code: ratio}}，ratio = 拆分后/拆分前净值比
        split_schedule: dict = {}
        for c in self.data:
            for ev in config.ETF_SPLITS.get(c, []):
                ex = pd.Timestamp(ev["ex_date"])
                later = self.dates[self.dates >= ex]
                if len(later):
                    split_schedule.setdefault(later[0], {})[c] = float(ev["ratio"])

        for i, date in enumerate(self.dates):
            # point-in-time：跳过尚未上市（价格为 NaN）的标的，绝不交易不存在的行情
            open_prices, close_prices = {}, {}
            for c, df in self.data.items():
                o, cl = df["open"].iloc[i], df["close"].iloc[i]
                # 场外基金：仅在当日已公布净值（volume=1）时允许申赎；
                # 未公布净值日沿用上一净值估值，避免按过期净值虚构成交。
                tradable = (not config.is_fund(c)) or float(df["volume"].iloc[i]) > 0
                if pd.notna(o) and tradable:
                    open_prices[c] = float(o)
                if pd.notna(cl):
                    close_prices[c] = float(cl)

            # 除息日：按昨日收盘持仓派发现金分红并下调成本价。
            # 未复权价格当天已自然除权下跌，把现金加回后权益连续；成本同步下调，
            # 使「现价/成本」的止损判断不受除权跳空干扰。
            for c, per_share in div_schedule.get(date, []):
                pos = positions.get(c)
                if not pos or pos["shares"] <= 0:
                    continue
                income = pos["shares"] * per_share
                cash += income
                pos["cost"] = max(0.0, pos["cost"] - per_share)
                # 峰值同步下调，避免除权跳空被误判为「从高点回撤」而假止盈
                pos["peak"] = max(0.0, pos.get("peak", pos["cost"]) - per_share)
                dividend_records.append({
                    "date": date, "code": c, "name": config.SECTOR_ETFS[c],
                    "shares": pos["shares"], "per_share": per_share,
                    "income": round(income, 2), "cash_after": round(cash, 2),
                })

            # 场外基金分红日：仅按当日持仓份额记录展示金额，不改动 cash / 成本 / 份额
            for c, per_share in fund_div_schedule.get(date, []):
                pos = positions.get(c)
                if not pos or pos["shares"] <= 0:
                    continue
                fund_dividend_records.append({
                    "date": date, "code": c, "name": config.SECTOR_ETFS[c],
                    "shares": pos["shares"], "per_share": per_share,
                    "income": round(pos["shares"] * per_share, 2), "in_nav": True,
                })

            # 份额拆分日：持仓份额 ×(1/ratio)，成本与峰值 ×ratio（真实份额口径）。
            # 未复权价在拆分日已自然腰斩，必须在当日估值与成交前调整持仓，
            # 否则会被当成暴跌并误触发止损/移动止盈。
            for c, ratio in split_schedule.get(date, {}).items():
                pos = positions.get(c)
                if pos and pos["shares"] > 0:
                    old_peak = pos.get("peak")
                    pos["shares"] /= ratio
                    pos["cost"] *= ratio
                    pos["peak"] = old_peak * ratio if old_peak is not None else pos["cost"]

            # 当日生效目标。自定义日历策略（如月末再平衡）只在「信号次日」用调仓目标交易；
            # 其余日子用「当前持仓权重」作为目标，使高买/低卖差额为 0 → 维持持仓不动。
            # 注意：不能传空目标，_execute 中 c not in target_value 会触发全额卖出。
            # 普通策略（如轮动）每天生成目标，pending_fresh 永远为 True。
            custom_calendar = self.strategy.is_rebalance_day(date, self.dates) is not None
            if custom_calendar and not pending_fresh:
                eq_open = cash + sum(
                    p["shares"] * open_prices.get(c, 0.0) for c, p in positions.items()
                )
                effective_target = {
                    c: p["shares"] * open_prices[c] / eq_open
                    for c, p in positions.items() if c in open_prices and eq_open > 0
                }
            else:
                effective_target = dict(pending_target)

            # 止损覆盖当日目标，并同步修正待执行目标
            # 否则次日会按旧目标立刻买回刚止损的标的，造成「止损-买回」循环与费用侵蚀
            if forced_sell:
                effective_target = {c: w for c, w in effective_target.items() if c not in forced_sell}
                pending_target = dict(effective_target)  # 等下次调仓日重新评估

            # 移动止盈覆盖当日目标：卖出的权重转给策略指定的防御端，并进入冷却期
            if take_profit_sells:
                for c in take_profit_sells:
                    freed = effective_target.pop(c, 0.0)
                    alt = self.strategy.take_profit_target(c)
                    for ac, aw in alt.items():
                        effective_target[ac] = effective_target.get(ac, 0.0) + freed * aw
                    cooldown[c] = i + tp_cooldown
                pending_target = dict(effective_target)

            # 传入本日生效的强制卖出状态，供成交明细标注卖出原因
            cash, positions, day_trades = self._execute(
                date, effective_target, cash, positions, open_prices,
                stop_loss_codes=forced_sell, take_profit_codes=take_profit_sells,
            )
            # 目标已用过一次，标记为非新鲜，避免后续日子反复按旧目标交易
            pending_fresh = False
            trades.extend(day_trades)
            forced_sell.clear()
            take_profit_sells.clear()

            # 收盘净值
            position_value = sum(p["shares"] * close_prices.get(c, 0.0) for c, p in positions.items())
            equity = cash + position_value
            peak_all = max(peak_all, equity)
            drawdown = equity / peak_all - 1.0 if peak_all > 0 else 0.0
            weights = {
                c: round(p["shares"] * close_prices.get(c, 0.0) / equity, 6)
                for c, p in positions.items()
            } if equity > 0 else {}
            records.append({
                "date": date, "cash": cash, "position_value": position_value,
                "equity": equity, "drawdown": drawdown, "weights": weights,
            })

            # 收盘后：个股止损检查（次日执行）。
            # 已移除组合回撤熔断：满仓单只时熔断线总是先于个股止损触发，
            # 使止损参数形同虚设；现只保留个股止损作为唯一主动风控。
            # 机械再平衡类策略（use_stop_loss = False）不做择时，跌了补仓而非割肉，
            # 故跳过止损；轮动等策略保持默认开启。
            stop_loss = float(self.rc["stop_loss"])
            if getattr(self.strategy, "use_stop_loss", True):
                sl_hook = getattr(self.strategy, "stop_loss_codes", None)
                sl_allowed = None
                if callable(sl_hook):
                    sl_codes = sl_hook()
                    if sl_codes is not None:
                        sl_allowed = set(sl_codes)
                for c, pos in positions.items():
                    if sl_allowed is not None and c not in sl_allowed:
                        continue
                    px = close_prices.get(c)
                    if px and px / pos["cost"] - 1.0 <= -stop_loss:
                        forced_sell.add(c)

            # 收盘后：移动止盈检测（次日执行）。仅对盈利持仓生效：
            # 必须现价高于成本（亏损交给止损），且从持仓期最高收盘价回撤超过阈值。
            # 检测用「更新前的 peak」，避免今日收盘价把峰值抬高而漏报。
            if tp_codes and tp_trail > 0:
                for c in tp_codes & positions.keys():
                    pos = positions[c]
                    px = close_prices.get(c)
                    peak = pos.get("peak", pos["cost"])
                    if not (px and peak > 0 and px > pos["cost"] and px / peak - 1.0 <= -tp_trail):
                        continue
                    # 高位止盈门槛：仅当现价显著高于牛熊均线时认定「涨高后见顶」，
                    # 牛市中途在年线附近的急跌属于正常回调，不触发止盈（无未来函数）。
                    if tp_min_gap > 0:
                        ma = tp_ma[c].iloc[i] if c in tp_ma else None
                        if ma is None or pd.isna(ma) or ma <= 0 or px / ma - 1.0 < tp_min_gap:
                            continue
                    take_profit_sells.add(c)
            for c, pos in positions.items():
                cl = close_prices.get(c)
                if cl is not None:
                    pos["peak"] = max(pos.get("peak", pos["cost"]), cl)

            # 收盘后：按调仓频率生成次日目标（无未来函数）
            # 策略可实现 is_rebalance_day 自定义调仓日历（如每月最后交易日）；
            # 返回 None 则沿用 rebalance_days 间隔逻辑，兼容所有既有策略。
            custom_day = self.strategy.is_rebalance_day(date, self.dates)
            if custom_day is not None:
                do_rebalance = bool(custom_day)
            else:
                do_rebalance = i - last_rebalance_idx >= rebalance_days
            if do_rebalance:
                start = max(0, i + 1 - self.window)
                sliced = {c: df.iloc[start:i + 1] for c, df in self.data.items()}
                pending_target = self.strategy.generate(date, sliced, positions and weights or {})
                pending_fresh = True  # 明日持仓执行本次调仓目标
                last_rebalance_idx = i

            # 冷却期内：策略生成的目标若仍包含刚止盈的标的，把权重转给防御端，
            # 避免「高位止盈 → 次日/下周立刻买回」的来回打脸与手续费侵蚀。
            for c, until in list(cooldown.items()):
                if i >= until:
                    del cooldown[c]
                elif pending_fresh and c in pending_target:
                    w = pending_target.pop(c)
                    for ac, aw in self.strategy.take_profit_target(c).items():
                        pending_target[ac] = pending_target.get(ac, 0.0) + w * aw

        daily = pd.DataFrame(records).set_index("date")
        equity_curve = daily["equity"]
        div_df = pd.DataFrame(dividend_records)
        fund_div_df = pd.DataFrame(fund_dividend_records)
        return {
            "daily": daily,
            "equity_curve": equity_curve,
            "trades": pd.DataFrame(trades),
            "dividends": div_df,
            "dividend_income": float(div_df["income"].sum()) if not div_df.empty else 0.0,
            "fund_dividends": fund_div_df,
            "fund_dividend_income": float(fund_div_df["income"].sum()) if not fund_div_df.empty else 0.0,
            "final_positions": positions,
            "final_cash": cash,
            "final_equity": float(equity_curve.iloc[-1]) if len(equity_curve) else cash,
            "strategy": self.strategy.name,
            "params": self.strategy.params,
        }


class SimAccount:
    """
    模拟盘：复用回测引擎跑完整历史，输出最新持仓、次日目标权重与待执行订单。

    这是「模拟」账户：不连接券商、不真实下单，仅用于跟踪策略状态与练习执行。
    """

    def __init__(self, data, strategy, trade_config=None, risk_config=None, state_file=None):
        self.data = data
        self.strategy = strategy
        self.tc = {**config.trade_config(), **(trade_config or {})}
        self.rc = {**config.RISK_CONFIG, **(risk_config or {})}
        self.state_file = Path(state_file) if state_file else config.OUTPUT_DIR / "sim_state.json"

    def get_signal(self) -> dict:
        """用截至最新交易日的数据生成次日目标，并给出相对当前持仓的加减仓建议。"""
        engine = BacktestEngine(self.data, self.strategy, self.tc, self.rc)
        result = engine.run()
        dates = engine.dates
        i = len(dates) - 1
        start = max(0, i + 1 - engine.window)
        sliced = {c: df.iloc[start:i + 1] for c, df in self.data.items()}
        target = engine._apply_risk(
            self.strategy.generate(dates[i], sliced, result["final_positions"] and {
                c: round(p["shares"] * float(self.data[c]["close"].iloc[i]) / result["final_equity"], 6)
                for c, p in result["final_positions"].items()
            } or {})
        )
        last_close = {c: float(df["close"].iloc[i]) for c, df in self.data.items()}
        current = {
            c: {"shares": p["shares"], "cost": round(p["cost"], 4),
                "market_value": round(p["shares"] * last_close.get(c, 0), 2)}
            for c, p in result["final_positions"].items()
        }
        orders = []
        for c, w in target.items():
            if c not in current:
                orders.append({"code": c, "name": config.SECTOR_ETFS[c], "action": "买入", "target_weight": w})
        for c in current:
            if c not in target:
                orders.append({"code": c, "name": config.SECTOR_ETFS[c], "action": "卖出", "target_weight": 0.0})
        return {
            "as_of": str(dates[i].date()),
            "source": "simulation",
            "final_equity": round(result["final_equity"], 2),
            "cash": round(result["final_cash"], 2),
            "current_positions": current,
            "target_weights_next_day": target,
            "orders": orders,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    def save_signal(self, signal: dict) -> Path:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps(signal, ensure_ascii=False, indent=2), encoding="utf-8")
        return self.state_file
