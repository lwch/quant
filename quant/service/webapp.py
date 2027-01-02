"""
web.py - 本地 Web 回测界面后端

启动（在仓库根目录执行）：
    python3 web.py            # 默认 http://127.0.0.1:9000
    python3 web.py --port 9000

提供 REST API：
    GET  /api/config          策略列表、标的池、默认参数、数据状态
    GET  /api/global-config   全局配置（交易费率与参数、日报存档保留上限）
    POST /api/global-config   保存全局配置
    POST /api/backtest     运行回测并返回图表/指标/信号数据（成功后保存参数）
    POST /api/backtest/reset 清除已保存的回测参数并恢复内置默认
    POST /api/sim          仅生成模拟盘信号
    GET  /api/kline        单只 ETF 的 OHLCV + 均线数据（K 线图）
    GET  /api/wechat       微信推送配置（脱敏）
    POST /api/wechat       保存微信推送配置
    POST /api/wechat/test  发送微信测试消息
    GET  /api/scheduler    内置定时任务状态（含下次执行时间）
    POST /api/scheduler    保存定时任务设置（单任务或 body {"tasks": {...}} 批量）
    POST /api/scheduler/run 立即执行一次定时任务（body {"task": "signal"|"bull"|"report"}，默认 signal）
    GET  /bull             牛市雷达页面（筛选贴近 260 日线的 ETF）
    GET  /api/bull-radar   牛市雷达扫描结果（可调偏离度阈值）
    GET  /api/bull-radar/kline 牛市雷达详情 K 线（日/周/月/季线）
    GET  /api/bull-radar/detail 牛市雷达详情（涨跌情况与主力资金流）
    GET  /api/bull-radar/table-stats 牛市雷达表格批量统计（当日涨跌与主力净流入）
    GET  /report           区间涨跌报告页面（日报/周报/月报）
    GET  /compare          日报对比页面（多份存档同步滚动）
    GET  /settings         设置页面（全局配置、微信推送与定时任务）
    GET  /api/report/archive            日报存档清单（支持 ?page=&size= 分页）
    POST /api/report/archive/run        手动生成并保存当天日报离线 HTML
    GET  /api/report/archive/<filename> 下载或内联查看存档（?inline=1）
    DELETE /api/report/archive[/<filename>] 清空或删除指定存档
    GET  /header.css       公共顶部标题栏样式
    GET  /header.js        公共顶部标题栏与彩色图标
    GET  /theme.css        公共主题外观样式
    GET  /theme.js         公共主题切换与自定义配色（浏览器 localStorage 持久化）
    GET  /api/health       健康检查

说明：本服务仅在本地运行，回测引擎与数据源完全复用项目内各模块；
每日定时推送由服务内置后台线程执行，不依赖外部调度器。
"""

from __future__ import annotations

import argparse
import atexit
import json
import os
import threading
import time
from pathlib import Path

import numpy as np
import pandas as pd
from flask import Flask, jsonify, request, send_from_directory

from quant.core import analysis, benchmarks, config, data, dividends, engine, strategies
from quant.reports import archive, bull_radar, market_report
from quant.service import notify, scheduler

app = Flask(__name__, static_folder=None)
WEB_DIR = config.BASE_DIR / "web"
PAGES_DIR = WEB_DIR / "pages"      # HTML 页面
CSS_DIR = WEB_DIR / "css"          # 公共样式
JS_DIR = WEB_DIR / "js"            # 公共脚本与本地 ECharts
PWA_DIR = WEB_DIR / "pwa"          # PWA 清单与 Service Worker
ICONS_DIR = WEB_DIR / "icons"      # PWA 图标


@app.after_request
def _disable_stale_cache(resp):
    """接口与页面均禁止浏览器缓存，避免复权规则/数据更新后仍显示旧 K 线。"""
    if request.path.startswith("/api/") or request.path in (
        "/", "/bull", "/report", "/settings", "/compare",
        "/header.css", "/header.js", "/theme.css", "/theme.js"
    ):
        resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp


# ---------------------------------------------------------------------------
# 序列化工具
# ---------------------------------------------------------------------------
def _sample_idx(n: int, max_points: int = 600) -> np.ndarray:
    if n <= max_points:
        return np.arange(n)
    return np.unique(np.linspace(0, n - 1, max_points).astype(int))


def _strategy_label(key: str, params: dict | None = None) -> str:
    """策略中文名称：不附带具体标的/板块名，避免改标的后标题残留旧名称。"""
    return {
        "cycle_rotation": "牛熊风格轮动",
        "monthly_rebalance": "月末再平衡",
        "dividend_swing": "基金高抛低吸",
    }.get(key, key)


def _jsonable(obj):
    """把 numpy / pandas / Timestamp 转为可 JSON 序列化类型。"""
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating,)):
        return float(obj)
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, (pd.Timestamp,)):
        return str(obj.date())
    if isinstance(obj, np.ndarray):
        return [_jsonable(v) for v in obj.tolist()]
    return obj


def _inception_date(universe: dict, codes: list[str]) -> str | None:
    """给定标的全部上市（首个有效收盘价）的交易日；用于裁掉上市前的空仓平线。"""
    if not universe or not codes:
        return None
    dates = next(iter(universe.values())).index
    ok = pd.Series(True, index=dates)
    hit = False
    for c in codes:
        if c in universe:
            ok &= universe[c]["close"].notna()
            hit = True
    return str(dates[ok][0].date()) if hit and ok.any() else None


def _serialize_result(result: dict, idx: np.ndarray, codes: list[str] | None = None,
                      listed_from: str | None = None) -> dict:
    eq = result["equity_curve"].astype(float)
    dd = result["daily"]["drawdown"].astype(float)
    metrics = analysis.compute_metrics(result)
    ts = analysis.trade_stats(result["trades"])
    metrics.update({k: ts[k] for k in ("trade_count", "trade_win_rate", "profit_factor", "total_fees")})

    daily = result["daily"]
    # 月度持仓图的标的顺序须与前端 d.codes（用户勾选的标的及顺序）一致，
    # 否则列标签与数据错位。未传时用完整默认标的池顺序兜底。
    heat_codes = list(codes) if codes else list(config.SECTOR_ETFS.keys())

    def _div_rows(frame) -> list[dict]:
        if frame is None or frame.empty:
            return []
        rows = []
        for _, row in frame.iterrows():
            item = {
                "date": str(row["date"].date()) if hasattr(row["date"], "date") else str(row["date"]),
                "code": row["code"], "name": row["name"],
                "shares": round(float(row["shares"]), 2), "per_share": round(float(row["per_share"]), 4),
                "income": round(float(row["income"]), 2),
            }
            if "in_nav" in frame.columns:
                item["in_nav"] = bool(row["in_nav"])
            rows.append(item)
        return rows

    div_rows = _div_rows(result.get("dividends")) + _div_rows(result.get("fund_dividends"))
    div_rows.sort(key=lambda r: (r["date"], r["code"]))
    cash_div_income = round(float(result.get("dividend_income", 0.0)), 2)
    fund_div_income = round(float(result.get("fund_dividend_income", 0.0)), 2)

    # 调仓明细：用于净值与 K 线图标注买卖点。成交日 t+1 开盘，落在净值曲线 category 轴上。
    trades = result.get("trades")
    trade_rows = []
    if trades is not None and not trades.empty:
        from datetime import date as _date

        for _, row in trades.iterrows():
            d = row["date"]
            trade_rows.append({
                "date": str(d.date()) if hasattr(d, "date") else str(d),
                "code": row["code"], "name": row["name"],
                "side": row["side"], "shares": round(float(row["shares"]), 4),
                "price": round(float(row["price"]), 4), "amount": round(float(row["amount"]), 2),
                "fee": round(float(row["fee"]), 2),
                "cash_after": round(float(row.get("cash_after", 0.0)), 2),
                "reason": row.get("reason") if row["side"] == "SELL" else None,
                "pnl": None, "hold_days": None, "price_qfq": None,
            })
        # FIFO 配对：给每笔卖出补上已实现盈亏与持有天数，
        # 口径与 analysis.trade_stats 的胜率/盈亏因子一致（不含现金分红）。
        queues: dict[str, list[dict]] = {}
        for tr in trade_rows:
            q = queues.setdefault(tr["code"], [])
            if tr["side"] == "BUY":
                q.append({
                    "shares": tr["shares"], "price": tr["price"],
                    "fee_per": tr["fee"] / max(1, tr["shares"]),
                    "date": tr["date"], "eff_date": tr["date"],
                })
                continue
            need = tr["shares"]
            sell_fee_per = tr["fee"] / max(1, tr["shares"])
            pnl = 0.0
            buy_date = None
            while need > 0 and q:
                lot = q[0]
                # 跨份额拆分日：按真实份额口径换算买入 lot 的份额/成本/每份费用
                sh, bp, bf, eff = config.split_adjust_lot(
                    tr["code"], lot["eff_date"], tr["date"],
                    lot["shares"], lot["price"], lot["fee_per"])
                lot["shares"], lot["price"], lot["fee_per"], lot["eff_date"] = sh, bp, bf, eff
                use = min(need, sh)
                pnl += (tr["price"] - bp - sell_fee_per - bf) * use
                if buy_date is None:
                    buy_date = lot["date"]
                lot["shares"] -= use
                need -= use
                if lot["shares"] <= 1e-9:
                    q.pop(0)
            tr["pnl"] = round(pnl, 2)
            if buy_date:
                try:
                    tr["hold_days"] = (_date.fromisoformat(tr["date"])
                                       - _date.fromisoformat(buy_date)).days
                except ValueError:
                    pass

        # 前复权等价价：K 线已改为前复权，而成交价是未复权实际成交价。
        # 附带同一天的前复权因子换算价，供 K 线悬停与操作详情对照（两者显示同一组数字）。
        qfq_factors: dict[str, pd.Series] = {}
        for tr in trade_rows:
            code = tr["code"]
            if code not in qfq_factors:
                raw_full, _ = data.load_full_history(code)
                qfq_full = data.to_qfq(raw_full, code)
                qfq_factors[code] = qfq_full["close"] / raw_full["close"].replace(0, np.nan)
            factor = qfq_factors[code].get(pd.Timestamp(tr["date"]), np.nan)
            if pd.notna(factor):
                tr["price_qfq"] = round(tr["price"] * float(factor), 4)

    # 每月末持仓：按月聚合，取每月最后一个交易日的权重与持仓市值。
    wdf = pd.DataFrame(
        [{c: float(w.get(c, 0.0)) for c in heat_codes} for w in daily["weights"]],
        index=daily.index,
    )
    if len(wdf):
        month_last = wdf.groupby([wdf.index.year, wdf.index.month]).tail(1)
        monthly_months = [f"{ts.year}-{ts.month:02d}" for ts in month_last.index]
        monthly_weights = [
            [round(float(month_last.iloc[i].get(c, 0.0)), 4) for c in heat_codes]
            for i in range(len(month_last))
        ]
        monthly_values = [
            [round(float(month_last.iloc[i].get(c, 0.0)) *
                   float(daily["equity"].loc[month_last.index[i]]), 2)
             for c in heat_codes]
            for i in range(len(month_last))
        ]
    else:
        monthly_months, monthly_weights, monthly_values = [], [], []

    return {
        "dates": [str(eq.index[i].date()) for i in idx],
        "listed_from": listed_from,
        "equity": [round(float(eq.iloc[i]), 4) for i in idx],
        "drawdown": [round(float(dd.iloc[i]) * 100, 4) for i in idx],
        "monthly_holdings": {
            "months": monthly_months,
            "codes": heat_codes,
            "weights": monthly_weights,
            "values": monthly_values,
        },
        "metrics": metrics,
        "dividend_income": cash_div_income,
        "fund_dividend_income": fund_div_income,
        "total_dividend_income": round(cash_div_income + fund_div_income, 2),
        "dividends": div_rows,
        "trades": trade_rows,
    }


def _kline_payload(code: str, start: str, end: str) -> dict:
    """构造单只 ETF 的 K 线数据：日期 + OHLCV + 成交量 + 均线 + MACD。"""
    valid, _ = config.validate_codes([code])
    if not valid:
        raise ValueError(f"无效的 ETF 代码：{code}")
    code = valid[0]

    # 用全历史计算复权与均线，再切片到请求区间：窄区间也能看到正确的牛熊分界年线，
    # 且复权因子始终以真实的除息前收盘价为基准，不受用户选择的结束日影响。
    raw_full, source = data.load_full_history(code)
    # K 线统一展示前复权价格：本地缓存为未复权行情，按配置的分红事件还原，
    # 消除除息日跳空；回测仍按未复权价成交并单独计入现金分红，口径互不干扰。
    full = data.to_qfq(raw_full, code)
    closes = full["close"].astype(float)
    ma_bull = int(config.STRATEGY_PARAMS["cycle_rotation"]["ma_window"])
    ma_series = {w: closes.rolling(window=w, min_periods=w).mean() for w in (5, 10, 20, 60, ma_bull)}
    df = full.loc[(full.index >= pd.Timestamp(start)) & (full.index <= pd.Timestamp(end))]

    dates = [str(ts.date()) for ts in df.index]
    ohlc = [[round(float(df[c].iloc[i]), 4) for c in ("open", "close", "low", "high")]
            for i in range(len(df))]
    ma = {}
    for w, s in ma_series.items():
        sliced = s.reindex(df.index)
        ma[str(w)] = [None if pd.isna(v) else round(float(v), 4) for v in sliced]

    # MACD(12,26,9)：DIF = EMA12 - EMA26，DEA = EMA9(DIF)，柱 = 2*(DIF-DEA)（A 股常用口径）
    # 与均线同样在全历史前复权收盘价上计算后再切片，窄区间也有正确的 EMA 收敛值。
    ema_fast = closes.ewm(span=12, adjust=False).mean()
    ema_slow = closes.ewm(span=26, adjust=False).mean()
    dif = ema_fast - ema_slow
    dea = dif.ewm(span=9, adjust=False).mean()
    hist = 2.0 * (dif - dea)

    def _macd_values(s: pd.Series) -> list:
        sliced = s.reindex(df.index)
        return [None if pd.isna(v) else round(float(v), 4) for v in sliced]

    macd = {"dif": _macd_values(dif), "dea": _macd_values(dea), "hist": _macd_values(hist)}

    div_rows = [
        {"date": str(ts.date()), "per_share": float(v)}
        for ts, v in dividends.display_events_for(code, df.index)
    ]
    return {
        "code": code,
        "name": config.etf_name(code),
        "dates": dates,
        "ohlc": ohlc,                       # [open, close, low, high] —— ECharts candlestick 顺序
        "volume": ([0.0] * len(df)) if config.is_fund(code)
                  else [round(float(v), 2) for v in df["volume"].astype(float)],
        "ma": ma,
        "ma_bull": str(ma_bull),            # 牛熊分界均线窗口，供 K 线图动态显示
        "macd": macd,                       # {'dif','dea','hist'}，MACD(12,26,9)
        "dividends": div_rows,
        "is_fund": bool(config.is_fund(code)),
        "adjust": "qfq",
        "source": source,
        "adjust_note": "前复权（按现金分红还原，最新价不变）",
        "start": dates[0] if dates else start,
        "end": dates[-1] if dates else end,
    }


def _comparison_row(row, name: str, is_benchmark: bool = False) -> dict:
    """把 analysis.compute_metrics/compare 的一行转成前端对比表结构。"""
    return {
        "strategy": name,
        "is_benchmark": is_benchmark,
        "total_return": round(float(row["total_return"]), 6),
        "annual_return": round(float(row["annual_return"]), 6),
        "annual_vol": round(float(row["annual_vol"]), 6),
        "sharpe": round(float(row["sharpe"]), 4),
        "sortino": round(float(row["sortino"]), 4),
        "max_drawdown": round(float(row["max_drawdown"]), 6),
        "calmar": round(float(row["calmar"]), 4),
        "daily_win_rate": round(float(row["daily_win_rate"]), 6),
        "trade_count": int(row["trade_count"]),
        "trade_win_rate": round(float(row["trade_win_rate"]), 6),
        "total_fees": round(float(row["total_fees"]), 2),
    }


def _run_backtest(payload: dict) -> dict:
    """核心回测流程，供 API 调用。"""
    names = payload.get("strategies") or []
    if not isinstance(names, list) or not names:
        raise ValueError("strategies 必须是非空数组；当前已注册策略："
                         f"{list(strategies.STRATEGY_REGISTRY) or '（空）'}")

    # 策略校验：只接受已注册的策略
    names = [n for n in names if n in strategies.STRATEGY_REGISTRY]
    if not names:
        raise ValueError("没有有效的策略；当前已注册策略："
                         f"{list(strategies.STRATEGY_REGISTRY) or '（空）'}")

    codes = payload.get("codes") or list(config.SECTOR_ETFS.keys())
    valid, _ = config.validate_codes(codes)
    if not valid:
        raise ValueError("标的池为空")

    start = payload.get("start") or config.DATA_CONFIG["start"]
    end = payload.get("end") or config.DATA_CONFIG["end"]
    trade_cfg = config.trade_config()
    initial = float(payload.get("initial_capital") or config.effective_initial_capital())
    if initial <= 0:
        raise ValueError("初始资金必须大于 0")

    trade_cfg = {**trade_cfg, "initial_capital": initial}
    risk_cfg = config.effective_risk_config()
    # 允许前端覆盖风控参数（已移除最多持仓数与组合回撤熔断）
    for key in ("max_single_weight", "max_total_position", "stop_loss", "min_rebalance_diff",
                "take_profit_trail", "take_profit_cooldown", "take_profit_min_gap"):
        if key in payload:
            risk_cfg[key] = float(payload[key])

    raw_params = payload.get("params") or {}
    strat_params = {n: config.normalize_params(raw_params.get(n)) for n in names}

    # 单标的策略所需标的必须存在于行情集中，即使用户在标的池里取消勾选
    for n in names:
        for key in config.CODE_PARAM_KEYS:
            c = (strat_params.get(n) or {}).get(key)
            if c:
                c = config.normalize_code(c)
                if c not in valid:
                    valid.append(c)

    universe, meta = data.load_universe(valid, start, end)

    # 单标的策略（如红利低波100高抛低吸）不需要标的上市前的空仓平线：
    # 若所选策略全部为单标的策略，直接把回测区间收敛到这些标的都上市之后，
    # 净值/回撤曲线、年化与超额指标均从真实可交易首日算起。
    single_codes = [
        str((strat_params.get(n) or config.STRATEGY_PARAMS.get(n, {})).get("code"))
        for n in names
        if "code" in (strat_params.get(n) or config.STRATEGY_PARAMS.get(n, {}))
    ]
    if single_codes and len(single_codes) == len(names):
        inception = _inception_date(universe, single_codes)
        if inception:
            dates = next(iter(universe.values())).index
            if pd.Timestamp(inception) > dates[0]:
                universe = {c: df.loc[inception:].copy() for c, df in universe.items()}
                meta["start"] = inception
                meta["trading_days"] = len(universe[next(iter(universe))])

    results = {}
    listed_from = {}
    for name in names:
        params = strat_params.get(name)
        strat = strategies.build_strategy(name, params)
        bt = engine.BacktestEngine(universe, strat, trade_cfg, risk_cfg)
        results[name] = bt.run()
        code = strat.params.get("code")
        listed_from[name] = _inception_date(universe, [str(code)]) if code else None

    # 基准对照：按本次回测实际用到的标的动态生成（等权买入持有 + 各标的满仓持有）
    used_codes = benchmarks.used_codes(results, valid)
    bench_specs = benchmarks.dynamic_specs(used_codes)
    bench_results = (benchmarks.run_specs(universe, bench_specs, trade_cfg, risk_cfg)
                     if payload.get("with_benchmark", True) else {})

    idx = _sample_idx(len(next(iter(results.values()))["equity_curve"]))
    # 把所有策略的成交日索引并入采样点，保证前端能把调仓标记精确落到净值曲线 category 轴上
    eq_index = next(iter(results.values()))["equity_curve"].index
    trade_positions = set()
    for r in results.values():
        t = r.get("trades")
        if t is not None and not t.empty:
            for d in t["date"]:
                loc = eq_index.get_indexer([d], method="nearest")
                if len(loc) and loc[0] >= 0:
                    trade_positions.add(int(loc[0]))
    if trade_positions:
        idx = np.union1d(idx, np.array(sorted(trade_positions), dtype=int))
    serial_results = {
        n: _serialize_result(r, idx, valid, listed_from.get(n)) for n, r in results.items()
    }

    spec_map = {s["key"]: s for s in bench_specs}
    bm_labels = {s["key"]: s["label"] for s in bench_specs}
    serial_benchmarks = []
    for key, res in bench_results.items():
        bq = res["equity_curve"].astype(float)
        bdd = res["daily"]["drawdown"].astype(float)
        spec = spec_map.get(key)
        # 单标的满仓基准记录上市日：从上市日起画，不补空仓平线
        b_inception = (_inception_date(universe, list(spec["weights"]))
                       if spec and len(spec["weights"]) == 1 else None)
        serial_benchmarks.append({
            "key": key,
            "label": bm_labels.get(key, key),
            "listed_from": b_inception,
            "dates": [str(bq.index[i].date()) for i in idx],
            "equity": [round(float(bq.iloc[i]), 4) for i in idx],
            "drawdown": [round(float(bdd.iloc[i]) * 100, 4) for i in idx],
            "metrics": analysis.compute_metrics(res),
        })
    # 保留主基准别名，供「超额(vs基准)」KPI 与旧版前端逻辑使用：多标的取等权，单标的取满仓
    serial_benchmark = serial_benchmarks[0] if serial_benchmarks else None

    # 对比表：策略行 + 基准行（基准标记为 is_benchmark，前端不参与最优策略排名）
    cmp = analysis.compare(results)
    comparison = [_comparison_row(row, name) for name, row in cmp.iterrows()]
    comparison += [_comparison_row(r, r["strategy"], True)
                   for r in benchmarks.metric_rows(bench_results, bm_labels)]

    # 模拟盘信号（可选）
    signals = {}
    if payload.get("with_signals"):
        for name in names:
            params = (payload.get("params") or {}).get(name)
            sim = engine.SimAccount(
                universe, strategies.build_strategy(name, params), trade_cfg, risk_cfg
            )
            signals[name] = sim.get_signal()

    return _jsonable({
        "meta": {k: meta[k] for k in ("source", "start", "end", "trading_days", "codes",
                                      "names", "is_synthetic", "adjust_note", "note", "fetched_at")},
        "codes": valid,
        "etf_names": {c: config.etf_name(c) for c in valid},
        "results": serial_results,
        "benchmarks": serial_benchmarks,
        "benchmark": serial_benchmark,
        "comparison": comparison,
        "signals": signals,
        "risk_config": risk_cfg,
    })


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    return send_from_directory(PAGES_DIR, "index.html")


@app.route("/echarts.min.js")
def echarts_js():
    """本地 ECharts 静态文件，避免离线环境 CDN 不可达导致图表空白。"""
    return send_from_directory(JS_DIR, "echarts.min.js")


@app.route("/header.css")
def header_css():
    """公共顶部标题栏样式（新增页面引入即可复用统一视觉）。"""
    return send_from_directory(CSS_DIR, "header.css")


@app.route("/header.js")
def header_js():
    """公共顶部标题栏与彩色图标（按当前路径自动高亮导航）。"""
    return send_from_directory(JS_DIR, "header.js", mimetype="application/javascript")


@app.route("/theme.css")
def theme_css():
    """公共主题外观样式（主题色由 /theme.js 注入到 :root）。"""
    return send_from_directory(CSS_DIR, "theme.css")


@app.route("/theme.js")
def theme_js():
    """公共主题脚本：主题配置保存在浏览器 localStorage，跨页与跨标签同步。"""
    return send_from_directory(JS_DIR, "theme.js", mimetype="application/javascript")


@app.route("/bull")
def bull_page():
    return send_from_directory(PAGES_DIR, "bull.html")


@app.route("/manifest.webmanifest")
def pwa_manifest():
    """PWA 应用清单。"""
    return send_from_directory(PWA_DIR, "manifest.webmanifest",
                               mimetype="application/manifest+json")


@app.route("/sw.js")
def pwa_service_worker():
    """PWA Service Worker，允许接管整个 scope。"""
    resp = send_from_directory(PWA_DIR, "sw.js", mimetype="application/javascript")
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp


@app.route("/icons/<path:filename>")
def pwa_icons(filename):
    """PWA 图标静态目录。"""
    return send_from_directory(ICONS_DIR, filename)


@app.route("/report")
def report_page():
    """区间涨跌报告页（日报/周报/月报）。"""
    return send_from_directory(PAGES_DIR, "report.html")


@app.route("/settings")
def settings_page():
    """定时任务设置页（集中管理信号推送、牛市雷达日报、每日日报存档）。"""
    return send_from_directory(PAGES_DIR, "settings.html")


@app.route("/compare")
def compare_page():
    """每日日报对比页（多份存档并排查看、同步滚动）。"""
    return send_from_directory(PAGES_DIR, "compare.html")


@app.route("/api/report")
def api_report():
    """区间涨跌报告数据：period=daily|weekly|monthly。"""
    try:
        period = request.args.get("period", "daily")
        refresh = request.args.get("refresh", "0") in ("1", "true", "True")
        result = market_report.build_report(period=period, refresh=refresh)
        return jsonify({"success": True, "data": result})
    except Exception as exc:  # noqa: BLE001 - 统一返回错误信息给前端
        return jsonify({"success": False, "error": f"{type(exc).__name__}: {exc}"}), 400


@app.route("/api/report/archive")
def api_report_archive_list():
    """列出已自动存档的每日日报 HTML 文件。

    支持 ?page=1&size=20 服务端分页（size 上限 100）；不传分页参数时返回全量，
    并附带 total / page / size / pages 供前端分页使用。
    """
    all_files = archive.list_archives()
    total = len(all_files)
    base = {"success": True, "dir": str(archive.ARCHIVE_DIR), "total": total,
            "keep_limit": archive.keep_limit()}
    page_arg = request.args.get("page")
    size_arg = request.args.get("size")
    if page_arg is None and size_arg is None:
        base.update({"files": all_files, "page": 1, "size": total, "pages": 1})
        return jsonify(base)
    try:
        page = max(1, int(page_arg or 1))
        size = min(100, max(1, int(size_arg or 20)))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "分页参数无效"}), 400
    pages = max(1, (total + size - 1) // size)
    page = min(page, pages)
    start = (page - 1) * size
    base.update({
        "files": all_files[start:start + size],
        "page": page,
        "size": size,
        "pages": pages,
    })
    return jsonify(base)


@app.route("/api/report/archive", methods=["DELETE"])
def api_report_archive_clear():
    """清空全部日报存档。"""
    try:
        return jsonify(archive.clear_archives())
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "error": f"{type(exc).__name__}: {exc}"}), 400


@app.route("/api/report/archive/run", methods=["POST"])
def api_report_archive_run():
    """手动立即生成并保存当天的日报 HTML 存档。"""
    try:
        res = archive.save_daily_report(force=True)
        return jsonify({"success": True, "data": res})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "error": f"{type(exc).__name__}: {exc}"}), 400


@app.route("/api/report/archive/<filename>")
def api_report_archive_file(filename):
    """下载或内联查看指定的日报存档（仅允许存档目录内的 .html 文件）。

    默认作为附件下载；带 ?inline=1 时在页面中内联渲染，供对比页 iframe 使用。
    """
    if not archive.get_archive_path(filename):
        return jsonify({"success": False, "error": "存档文件不存在"}), 404
    inline = request.args.get("inline") in ("1", "true", "True")
    return send_from_directory(archive.ARCHIVE_DIR, filename, as_attachment=not inline)


@app.route("/api/report/archive/<filename>", methods=["DELETE"])
def api_report_archive_delete(filename):
    """删除指定的日报存档。"""
    res = archive.delete_archive(filename)
    return jsonify(res), (200 if res.get("success") else 404)


@app.route("/api/bull-radar")
def api_bull_radar():
    """扫描观察池，找出收盘价在 260 日线附近的 ETF。"""
    try:
        threshold = float(request.args.get("threshold", bull_radar.DEFAULT_THRESHOLD))
        refresh = request.args.get("refresh", "0") in ("1", "true", "True")
        result = bull_radar.scan(threshold=threshold, refresh=refresh)
        return jsonify({"success": True, "data": result})
    except Exception as exc:  # noqa: BLE001 - 统一返回错误信息给前端
        return jsonify({"success": False, "error": f"{type(exc).__name__}: {exc}"}), 400


@app.route("/api/bull-radar/kline")
def api_bull_radar_kline():
    """牛市雷达详情 K 线：支持日线/周线/月线/季线。"""
    try:
        code = str(request.args.get("code", "")).strip()
        period = request.args.get("period", "day")
        bars = request.args.get("bars")
        refresh = request.args.get("refresh", "0") in ("1", "true", "True")
        result = bull_radar.kline(code, period=period, bars=bars, refresh=refresh)
        return jsonify({"success": True, "data": result})
    except Exception as exc:  # noqa: BLE001 - 统一返回错误信息给前端
        return jsonify({"success": False, "error": f"{type(exc).__name__}: {exc}"}), 400


@app.route("/api/bull-radar/detail")
def api_bull_radar_detail():
    """牛市雷达详情：涨跌情况与主力资金流。"""
    try:
        code = str(request.args.get("code", "")).strip()
        refresh = request.args.get("refresh", "0") in ("1", "true", "True")
        result = bull_radar.detail(code, refresh=refresh)
        return jsonify({"success": True, "data": result})
    except Exception as exc:  # noqa: BLE001 - 统一返回错误信息给前端
        return jsonify({"success": False, "error": f"{type(exc).__name__}: {exc}"}), 400


@app.route("/api/bull-radar/table-stats")
def api_bull_radar_table_stats():
    """牛市雷达表格批量统计：当日涨跌与主力净流入。"""
    try:
        codes = [c.strip() for c in str(request.args.get("codes", "")).split(",") if c.strip()]
        refresh = request.args.get("refresh", "0") in ("1", "true", "True")
        result = bull_radar.table_stats(codes, refresh=refresh)
        return jsonify({"success": True, "data": result})
    except Exception as exc:  # noqa: BLE001 - 统一返回错误信息给前端
        return jsonify({"success": False, "error": f"{type(exc).__name__}: {exc}"}), 400


@app.route("/api/health")
def health():
    return jsonify({"ok": True, "service": "quant-web"})


@app.route("/api/strategy-labels", methods=["POST"])
def api_strategy_labels():
    """按前端当前输入的参数返回策略标签与标的简称，供改标的时实时刷新页面文案。"""
    payload = request.get_json(force=True) or {}
    params = payload.get("params") or {}
    names_req = payload.get("strategies") or list(strategies.STRATEGY_REGISTRY)
    labels = {n: _strategy_label(n, params.get(n))
              for n in names_req if n in strategies.STRATEGY_REGISTRY}
    codes: set[str] = set()
    for p in params.values():
        if isinstance(p, dict):
            for k in config.CODE_PARAM_KEYS:
                if p.get(k):
                    codes.add(config.normalize_code(p[k]))
    return jsonify({"success": True, "labels": labels,
                    "names": {c: config.etf_name(c) for c in codes}})


@app.route("/api/config")
def api_config():
    return jsonify(_jsonable({
        "strategies": [
            {"key": k, "label": _strategy_label(k),
             "params": config.effective_strategy_params(k),
             "param_meta": config.STRATEGY_PARAM_META.get(k, {})}
            for k in strategies.STRATEGY_REGISTRY
        ],
        "etfs": [{"code": c, "name": n} for c, n in config.SECTOR_ETFS.items()],
        "benchmarks": [{"key": s["key"], "label": s["label"]} for s in benchmarks.benchmark_specs()],
        "primary_benchmark": config.PRIMARY_BENCHMARK,
        "strategy_benchmarks": config.STRATEGY_BENCHMARKS,
        "default_benchmark_keys": list(config.DEFAULT_BENCHMARK_KEYS),
        "defaults": {
            "start": config.DATA_CONFIG["start"],
            "end": config.DATA_CONFIG["end"],
            "initial_capital": config.effective_initial_capital(),
            "risk": config.effective_risk_config(),
        },
        "saved_backtest": config.load_global_config()["backtest"],
    }))


@app.route("/api/global-config", methods=["GET"])
def api_global_config_get():
    return jsonify({"success": True, "data": config.public_global_config()})


@app.route("/api/global-config", methods=["POST"])
def api_global_config_save():
    try:
        payload = request.get_json(force=True) or {}
        data = config.save_global_config(payload)
        return jsonify({"success": True, "data": data})
    except Exception as exc:  # noqa: BLE001 - 统一返回错误信息给前端
        return jsonify({"success": False, "error": f"{type(exc).__name__}: {exc}"}), 400


@app.route("/api/fund-fee/<code>", methods=["GET"])
def api_fund_fee_get(code):
    """单只场外基金当前生效的交易费率（含来源：manual/auto/default）。"""
    try:
        code = str(code).strip()
        if not config.is_fund(code):
            return jsonify({"success": False, "error": "该代码不是已配置的场外基金"}), 404
        fee = config.fund_fee_config(code)
        return jsonify({
            "success": True,
            "data": {
                "code": code,
                "name": config.etf_name(code),
                "fee": fee,
            },
        })
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "error": f"{type(exc).__name__}: {exc}"}), 400


@app.route("/api/fund-fee/<code>/refresh", methods=["POST"])
def api_fund_fee_refresh(code):
    """强制刷新单只基金的自动抓取费率（忽略 30 天缓存 TTL）。"""
    try:
        code = str(code).strip()
        if not config.is_fund(code):
            return jsonify({"success": False, "error": "该代码不是已配置的场外基金"}), 404
        from quant.core import fund_fee_fetch

        fetched = fund_fee_fetch.cached_fund_fee(code, force=True)
        fee = config.fund_fee_config(code)
        return jsonify({
            "success": True,
            "data": {
                "code": code,
                "name": config.etf_name(code),
                "fee": fee,
                "fetched": fetched is not None,
            },
        })
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "error": f"{type(exc).__name__}: {exc}"}), 400


@app.route("/api/kline")
def api_kline():
    """返回指定 ETF 的 K 线数据（OHLCV + 均线），供前端 K 线图使用。"""
    try:
        code = request.args.get("code", "")
        start = request.args.get("start") or config.DATA_CONFIG["start"]
        end = request.args.get("end") or config.DATA_CONFIG["end"]
        payload = _kline_payload(code, start, end)
        return jsonify({"success": True, "data": payload})
    except Exception as exc:  # noqa: BLE001 - 统一返回错误信息给前端
        return jsonify({"success": False, "error": f"{type(exc).__name__}: {exc}"}), 400


@app.route("/api/backtest", methods=["POST"])
def api_backtest():
    try:
        payload = request.get_json(force=True) or {}
        result = _run_backtest(payload)
        try:
            config.save_backtest_params(payload)
        except Exception as exc:  # noqa: BLE001 - 参数保存失败不应影响已完成的回测
            app.logger.warning("回测参数持久化失败：%s", exc)
        return jsonify({"success": True, "data": result})
    except Exception as exc:  # noqa: BLE001 - 统一返回错误信息给前端
        app.logger.exception("回测失败：%s", exc)
        return jsonify({"success": False, "error": f"{type(exc).__name__}: {exc}"}), 400


@app.route("/api/backtest/reset", methods=["POST"])
def api_backtest_reset():
    """清除已保存的回测参数，恢复内置默认（对应页面「恢复默认」）。"""
    try:
        return jsonify({"success": True, "data": config.reset_backtest_params()})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "error": f"{type(exc).__name__}: {exc}"}), 400


@app.route("/api/sim", methods=["POST"])
def api_sim():
    try:
        payload = request.get_json(force=True) or {}
        payload["with_signals"] = True
        result = _run_backtest(payload)
        return jsonify({"success": True, "data": {"signals": result["signals"], "meta": result["meta"]}})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "error": f"{type(exc).__name__}: {exc}"}), 400


@app.route("/api/wechat", methods=["GET"])
def api_wechat_get():
    return jsonify({"success": True, "data": notify.public_config()})


@app.route("/api/wechat", methods=["POST"])
def api_wechat_save():
    try:
        payload = request.get_json(force=True) or {}
        if payload.get("clear_target"):
            notify.clear_target()
        else:
            notify.save_config(payload)
        return jsonify({"success": True, "data": notify.public_config()})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "error": f"{type(exc).__name__}: {exc}"}), 400


@app.route("/api/wechat/test", methods=["POST"])
def api_wechat_test():
    try:
        if notify.load_config()["channel"] in notify.PUSHPLUS_CHANNELS:
            title, content = notify.build_test_html()
            res = notify.send_message(title, content, template="html")
        else:
            res = notify.send_message(
                "✅ ETF 量化系统 · 微信推送测试",
                "微信推送通道已连通。每日定时推送由本 Web 服务内置调度器按页面设定时间自动执行。",
            )
        return jsonify({"success": res["success"], "data": res, "config": notify.public_config()})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "error": f"{type(exc).__name__}: {exc}"}), 400


@app.route("/api/scheduler", methods=["GET"])
def api_scheduler_get():
    return jsonify({"success": True, "data": scheduler.public_config()})


@app.route("/api/scheduler", methods=["POST"])
def api_scheduler_save():
    try:
        payload = request.get_json(force=True) or {}
        scheduler.save_config(payload)
        return jsonify({"success": True, "data": scheduler.public_config()})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "error": f"{type(exc).__name__}: {exc}"}), 400


@app.route("/api/scheduler/run", methods=["POST"])
def api_scheduler_run():
    try:
        payload = request.get_json(silent=True) or {}
        task = str(payload.get("task") or "signal")
        res = scheduler.run_once("manual", task=task)
        return jsonify({
            "success": res["success"],
            "data": res,
            "scheduler": scheduler.public_config(),
            "config": notify.public_config(),
        })
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "error": f"{type(exc).__name__}: {exc}"}), 400


def _warm_bull_radar() -> None:
    """启动 3 秒后在后台预热牛市雷达（构建观察池/刷新行情与分红）。

    让容器重启后的首次页面访问大概率命中热缓存，而不是让用户点「扫描」时
    才开始几十秒的冷启动；预热失败不影响服务（用户手动扫描会再试）。
    """
    from quant.reports import bull_radar

    def _run():
        time.sleep(3)
        try:
            res = bull_radar.scan(bull_radar.DEFAULT_THRESHOLD, refresh=False)
            hits = res.get("hit_count") if isinstance(res, dict) else None
            print(f"[预热] 牛市雷达后台扫描完成：命中 {hits} 只")
        except Exception as exc:  # noqa: BLE001 - 预热失败静默，用户扫描时会重试
            print(f"[预热] 牛市雷达后台扫描失败：{type(exc).__name__}: {exc}")

    threading.Thread(target=_run, daemon=True, name="bull-warmup").start()


def main():
    parser = argparse.ArgumentParser(description="ETF 量化交易系统 Web 界面")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--ssl-certfile", default=None,
                        help="HTTPS 证书（PEM 格式 fullchain），也可用环境变量 SSL_CERTFILE")
    parser.add_argument("--ssl-keyfile", default=None,
                        help="HTTPS 私钥（PEM 格式未加密 key），也可用环境变量 SSL_KEYFILE")
    args = parser.parse_args()

    certfile = args.ssl_certfile or os.environ.get("SSL_CERTFILE")
    keyfile = args.ssl_keyfile or os.environ.get("SSL_KEYFILE")
    ssl_context = None
    if certfile and keyfile:
        if os.path.isfile(certfile) and os.path.isfile(keyfile):
            ssl_context = (certfile, keyfile)
        else:
            print(f"⚠️ 证书文件不存在（cert={certfile}, key={keyfile}），回退为 HTTP 启动")
            certfile = keyfile = None

    scheduler.start()
    atexit.register(scheduler.stop)
    _warm_bull_radar()
    scheme = "https" if ssl_context else "http"
    print(f"启动 Web 服务：{scheme}://{args.host}:{args.port}（内置每日定时推送已启动）")
    app.run(host=args.host, port=args.port, debug=args.debug, threaded=True,
            ssl_context=ssl_context)


if __name__ == "__main__":
    main()
