"""
analysis.py - 绩效分析与交易统计

指标口径：按 252 个交易日/年折算；无风险利率默认 2%（可在 compute_metrics 中覆盖）。
所有指标基于每日收盘净值，交易成本已计入回测净值。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant.core import config

TRADING_DAYS = 252


def compute_metrics(result: dict, risk_free: float = 0.02) -> dict:
    """计算单策略核心绩效指标。"""
    equity = result["equity_curve"].astype(float)
    daily = result["daily"]
    if len(equity) < 2:
        return {"strategy": result.get("strategy", "unknown"), "error": "数据不足"}

    rets = equity.pct_change().dropna()
    years = len(equity) / TRADING_DAYS
    total_return = float(equity.iloc[-1] / equity.iloc[0] - 1.0)
    annual_return = float((equity.iloc[-1] / equity.iloc[0]) ** (1 / years) - 1.0) if years > 0 else 0.0
    ann_vol = float(rets.std(ddof=0) * np.sqrt(TRADING_DAYS)) if len(rets) > 1 else 0.0
    excess = rets - risk_free / TRADING_DAYS
    sharpe = float(excess.mean() / rets.std(ddof=0) * np.sqrt(TRADING_DAYS)) if rets.std(ddof=0) > 0 else 0.0
    downside = rets[rets < 0].std(ddof=0)
    sortino = float(excess.mean() / downside * np.sqrt(TRADING_DAYS)) if downside and downside > 0 else 0.0

    dd = daily["drawdown"].astype(float)
    max_dd = float(dd.min())
    trough = dd.idxmin()
    peak = equity.loc[:trough].idxmax() if trough in equity.index else equity.index[0]
    after = equity.loc[trough:]
    recovered = after[after >= equity.loc[peak]]
    recovery = recovered.index[0] if len(recovered) else None
    calmar = float(annual_return / abs(max_dd)) if max_dd < 0 else 0.0

    return {
        "strategy": result.get("strategy", "unknown"),
        "start": str(equity.index[0].date()),
        "end": str(equity.index[-1].date()),
        "trading_days": len(equity),
        "total_return": total_return,
        "annual_return": annual_return,
        "annual_vol": ann_vol,
        "sharpe": sharpe,
        "sortino": sortino,
        "max_drawdown": max_dd,
        "calmar": calmar,
        "daily_win_rate": float((rets > 0).mean()) if len(rets) else 0.0,
        "dd_peak": str(peak.date()),
        "dd_trough": str(trough.date()),
        "dd_recovery": str(recovery.date()) if recovery is not None else "未收复",
        "final_equity": float(equity.iloc[-1]),
    }


def trade_stats(trades: pd.DataFrame) -> dict:
    """基于 FIFO 配对计算已实现盈亏与交易胜率。"""
    if trades is None or trades.empty:
        return {"trade_count": 0, "trade_win_rate": 0.0, "profit_factor": 0.0,
                "avg_win": 0.0, "avg_loss": 0.0, "total_fees": 0.0}

    t = trades.sort_values("date").copy()
    queues: dict[str, list[list[float]]] = {}
    realized: list[float] = []
    for _, r in t.iterrows():
        c = r["code"]
        q = queues.setdefault(c, [])
        if r["side"] == "BUY":
            q.append([float(r["shares"]), float(r["price"]),
                      float(r["fee"]) / max(1, float(r["shares"])), str(r["date"])])
        else:
            need = float(r["shares"])
            sell_fee_per = float(r["fee"]) / max(1, need)
            while need > 0 and q:
                lot = q[0]
                sh, bp, bf, eff = config.split_adjust_lot(
                    c, lot[3], r["date"], lot[0], lot[1], lot[2])
                lot[0], lot[1], lot[2], lot[3] = sh, bp, bf, eff
                use = min(need, sh)
                pnl = (float(r["price"]) - bp - sell_fee_per - bf) * use
                realized.append(pnl)
                lot[0] -= use
                need -= use
                if lot[0] <= 1e-9:
                    q.pop(0)

    wins = [p for p in realized if p > 0]
    losses = [p for p in realized if p < 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    return {
        "trade_count": int(len(t)),
        "closed_round_trips": len(realized),
        "trade_win_rate": float(len(wins) / len(realized)) if realized else 0.0,
        "profit_factor": float(gross_win / gross_loss) if gross_loss > 0 else 0.0,
        "avg_win": float(np.mean(wins)) if wins else 0.0,
        "avg_loss": float(np.mean(losses)) if losses else 0.0,
        "total_fees": float(t["fee"].sum()),
    }


def compare(results: dict[str, dict]) -> pd.DataFrame:
    """多策略横向对比表。"""
    rows = []
    for name, res in results.items():
        m = compute_metrics(res)
        s = trade_stats(res.get("trades"))
        m.update({k: s[k] for k in ("trade_count", "trade_win_rate", "profit_factor", "total_fees")})
        rows.append(m)
    df = pd.DataFrame(rows).set_index("strategy")
    return df.sort_values("annual_return", ascending=False)


def format_summary(metrics: dict) -> str:
    """生成报告首屏结论文字。"""
    def pct(x):
        return f"{x * 100:.2f}%"
    return (
        f"区间 {metrics['start']} ~ {metrics['end']}（{metrics['trading_days']} 个交易日），"
        f"累计收益 {pct(metrics['total_return'])}，年化 {pct(metrics['annual_return'])}，"
        f"夏普 {metrics['sharpe']:.2f}，最大回撤 {pct(metrics['max_drawdown'])}，"
        f"卡玛 {metrics['calmar']:.2f}。"
    )
