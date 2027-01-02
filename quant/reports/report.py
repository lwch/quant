"""
report.py - HTML 回测报告生成

风格：浅底深字研报风，首屏结论先行，A 股红涨绿跌。
所有 ECharts option 均在 Python 侧构造成 dict 后由 json.dumps 注入，
避免手写内联 JS 出现括号/引号失配导致整页图表失效。
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from quant.core import analysis, benchmarks, config

DISCLAIMER = (
    "> **免责声明**：以上内容基于公开数据和量化分析，仅供参考，不构成投资建议。"
    "市场有风险，投资需谨慎。任何投资决策应结合个人风险承受能力、资金状况和投资目标独立判断，"
    "必要时咨询持牌专业机构。过往表现不预示未来收益。"
)


def _pct(x: float) -> str:
    return f"{x * 100:.2f}%"


def _sample_idx(n: int, max_points: int = 600) -> np.ndarray:
    if n <= max_points:
        return np.arange(n)
    return np.unique(np.linspace(0, n - 1, max_points).astype(int))


def _compare_table(df: pd.DataFrame, bench_rows: list[dict] | None = None) -> str:
    headers = ["策略", "累计收益", "年化收益", "年化波动", "夏普", "索提诺", "最大回撤",
               "卡玛", "日胜率", "交易次数", "交易胜率", "总费用(元)"]
    rows = []
    for name, r in df.iterrows():
        ret_cls = "up" if r["total_return"] > 0 else "down"
        dd_cls = "down" if r["max_drawdown"] < 0 else ""
        rows.append(
            "<tr>"
            f"<td class='name'>{name}</td>"
            f"<td class='{ret_cls}'>{_pct(r['total_return'])}</td>"
            f"<td class='{ret_cls}'>{_pct(r['annual_return'])}</td>"
            f"<td>{_pct(r['annual_vol'])}</td>"
            f"<td>{r['sharpe']:.2f}</td>"
            f"<td>{r['sortino']:.2f}</td>"
            f"<td class='{dd_cls}'>{_pct(r['max_drawdown'])}</td>"
            f"<td>{r['calmar']:.2f}</td>"
            f"<td>{_pct(r['daily_win_rate'])}</td>"
            f"<td>{int(r['trade_count'])}</td>"
            f"<td>{_pct(r['trade_win_rate'])}</td>"
            f"<td>{r['total_fees']:,.0f}</td>"
            "</tr>"
        )
    for r in bench_rows or []:
        rows.append(
            "<tr class='bench-row'>"
            f"<td class='name'>基准·{r['strategy']}</td>"
            f"<td>{_pct(r['total_return'])}</td>"
            f"<td>{_pct(r['annual_return'])}</td>"
            f"<td>{_pct(r['annual_vol'])}</td>"
            f"<td>{r['sharpe']:.2f}</td>"
            f"<td>{r['sortino']:.2f}</td>"
            f"<td class='down'>{_pct(r['max_drawdown'])}</td>"
            f"<td>{r['calmar']:.2f}</td>"
            f"<td>{_pct(r['daily_win_rate'])}</td>"
            f"<td>{int(r['trade_count'])}</td>"
            f"<td>{_pct(r['trade_win_rate'])}</td>"
            f"<td>{r['total_fees']:,.0f}</td>"
            "</tr>"
        )
    return (
        "<table class='data-table'><thead><tr>"
        + "".join(f"<th>{h}</th>" for h in headers)
        + "</tr></thead><tbody>" + "".join(rows) + "</tbody></table>"
    )


def _build_payload(results: dict, cmp: pd.DataFrame, bench_results: dict | None = None) -> dict:
    plot_data = dict(results)
    bm_labels = benchmarks.label_map()
    bench_names: list[str] = []
    if bench_results:
        for key, res in bench_results.items():
            label = f"基准·{bm_labels.get(key, key)}"
            plot_data[label] = res
            bench_names.append(label)
    first = next(iter(plot_data.values()))
    dates_all = first["equity_curve"].index
    idx = _sample_idx(len(dates_all))
    # 并入成交日索引，保证调仓点能精确落到净值曲线 category 轴
    trade_positions = set()
    for res in results.values():
        t = res.get("trades")
        if t is not None and not t.empty:
            for d in t["date"]:
                loc = dates_all.get_indexer([d], method="nearest")
                if len(loc) and loc[0] >= 0:
                    trade_positions.add(int(loc[0]))
    if trade_positions:
        idx = sorted(set(int(i) for i in idx) | trade_positions)
    date_to_i = {str(dates_all[i].date()): j for j, i in enumerate(idx)}
    dates = [str(dates_all[i].date()) for i in idx]

    equity, drawdown = {}, {}
    for name, res in plot_data.items():
        eq = res["equity_curve"].astype(float)
        equity[name] = [round(float(eq.iloc[i]), 4) for i in idx]
        dd = res["daily"]["drawdown"].astype(float)
        drawdown[name] = [round(float(dd.iloc[i]) * 100, 4) for i in idx]

    # 买入点按标的配色并直接标注简称（名称从白名单动态派生）
    buy_palette = ["#c0392b", "#2980b9", "#8e44ad", "#16a085", "#e67e22"]
    buy_color = {c: buy_palette[i % len(buy_palette)]
                 for i, c in enumerate(config.SECTOR_ETFS.keys())}
    label_min_gap = max(4, len(dates) // 40)
    shown_label_x = []

    def claim_label(x):
        if any(x - prev < label_min_gap for prev in shown_label_x):
            return False
        shown_label_x.append(x)
        return True

    names = list(plot_data.keys())
    eq_series = []
    for n in names:
        s = {"name": n, "type": "line", "data": equity[n], "showSymbol": False,
             "lineStyle": {"width": 1.5 if n in bench_names else 2,
                           "type": "dashed" if n in bench_names else "solid",
                           "opacity": 0.85 if n in bench_names else 1}}
        # 策略行叠加调仓点（基准行不叠加）
        if n in results:
            t = results[n].get("trades")
            if t is not None and not t.empty:
                mp = []
                for _, row in t.iterrows():
                    d = row["date"]
                    ds = str(d.date()) if hasattr(d, "date") else str(d)
                    ci = date_to_i.get(ds)
                    if ci is None:
                        continue
                    is_buy = row["side"] == "BUY"
                    col = buy_color.get(row["code"], "#c0392b") if is_buy else "#1e8e5a"
                    mp.append({
                        "coord": [ci, equity[n][ci]],
                        "symbol": "triangle", "symbolRotate": 0 if is_buy else 180,
                        "symbolSize": 11,
                        "itemStyle": {"color": col, "borderColor": "#fff", "borderWidth": 1},
                        "label": ({"show": claim_label(ci), "formatter": config.etf_short(row["code"]),
                                   "position": "top", "distance": 4, "color": col,
                                   "fontSize": 10, "fontWeight": "bold",
                                   "textBorderColor": "#fff", "textBorderWidth": 2}
                                  if is_buy else {"show": False}),
                        "name": f"{ds} {'买入' if is_buy else '卖出'} {row['code']} {row['name']} @ {row['price']}",
                    })
                if mp:
                    s["markPoint"] = {"symbolKeepAspect": True, "z": 10, "data": mp}
        eq_series.append(s)
    opt_equity = {
        "tooltip": {"trigger": "axis"},
        "legend": {"data": names, "top": 0, "textStyle": {"color": "#4e5969"}},
        "grid": {"left": "6%", "right": "4%", "top": 44, "bottom": "12%"},
        "xAxis": {"type": "category", "data": dates, "axisLabel": {"interval": max(1, len(dates) // 8), "color": "#86909c"}},
        "yAxis": {"type": "value", "name": "组合净值", "scale": True, "axisLabel": {"color": "#86909c"}},
        "series": eq_series,
    }
    opt_drawdown = {
        "tooltip": {"trigger": "axis", "valueFormatter": "{c}%"},
        "legend": {"data": names, "top": 0, "textStyle": {"color": "#4e5969"}},
        "grid": {"left": "6%", "right": "4%", "top": 44, "bottom": "12%"},
        "xAxis": {"type": "category", "data": dates, "axisLabel": {"interval": max(1, len(dates) // 8), "color": "#86909c"}},
        "yAxis": {"type": "value", "name": "回撤(%)", "max": 0, "axisLabel": {"color": "#86909c"}},
        "series": [{"name": n, "type": "line", "data": drawdown[n], "showSymbol": False,
                    **({"areaStyle": {"opacity": 0.12}} if n not in bench_names else {}),
                    "lineStyle": {"width": 1.2 if n in bench_names else 1.5,
                                  "type": "dashed" if n in bench_names else "solid"}} for n in names],
    }

    # 指标对比柱状图（策略 + 基准）
    bar_cmp = cmp.copy()
    if bench_results:
        bdf = pd.DataFrame(benchmarks.metric_rows(bench_results)).set_index("strategy")
        bar_cmp = pd.concat([bar_cmp, bdf.reindex(columns=bar_cmp.columns).fillna(0)])
    bar_names = list(bar_cmp.index)
    opt_bar = {
        "tooltip": {"trigger": "axis"},
        "legend": {"data": ["年化收益", "最大回撤", "夏普(×10)"], "top": 0},
        "grid": {"left": "6%", "right": "4%", "top": 44, "bottom": "8%"},
        "xAxis": {"type": "category", "data": bar_names, "axisLabel": {"color": "#4e5969"}},
        "yAxis": {"type": "value", "axisLabel": {"formatter": "{value}"}},
        "series": [
            {"name": "年化收益", "type": "bar", "data": [round(float(bar_cmp.loc[n, "annual_return"]) * 100, 2) for n in bar_names]},
            {"name": "最大回撤", "type": "bar", "data": [round(float(bar_cmp.loc[n, "max_drawdown"]) * 100, 2) for n in bar_names]},
            {"name": "夏普(×10)", "type": "bar", "data": [round(float(bar_cmp.loc[n, "sharpe"]) * 10, 2) for n in bar_names]},
        ],
    }

    best = str(cmp.index[0])

    return {
        "optEquity": opt_equity, "optDrawdown": opt_drawdown,
        "optBar": opt_bar,
        "best": best,
    }


def generate_report(results: dict, meta: dict, signals: dict | None = None,
                    bench_results: dict | None = None, output_path: Path | None = None) -> Path:
    """生成 HTML 回测报告并返回路径。"""
    cmp = analysis.compare(results)
    payload = _build_payload(results, cmp, bench_results)

    best = str(cmp.index[0])
    best_m = analysis.compute_metrics(results[best])
    best_summary = analysis.format_summary(best_m)
    bench_rows = benchmarks.metric_rows(bench_results) if bench_results else []
    table_html = _compare_table(cmp, bench_rows)
    if bench_results:
        bm_labels = benchmarks.label_map()
        primary = config.PRIMARY_BENCHMARK
        pm = analysis.compute_metrics(bench_results[primary]) if primary in bench_results else None
        primary_label = bm_labels.get(primary, primary)
        excess = best_m["total_return"] - pm["total_return"] if pm else 0.0
        b_rows = "".join(
            f"<tr><td class='name'>{r['strategy']}</td>"
            f"<td>{_pct(r['total_return'])}</td><td>{_pct(r['annual_return'])}</td>"
            f"<td>{r['sharpe']:.2f}</td><td class='down'>{_pct(r['max_drawdown'])}</td></tr>"
            for r in bench_rows
        )
        bench_html = (
            "<h2>基准对比（多基准对照）</h2><div class='card'>"
            "<p class='muted'>基准为固定权重买入持有，<b>关闭止损</b>，与策略共用同一回测引擎、"
            "交易成本与初始资金；标的上市前自动跳过（point-in-time）。"
            "三条基准的净值/回撤线已加入下图，对比表末尾亦列出。</p>"
            "<table class='data-table'><thead><tr><th>基准</th><th>累计收益</th><th>年化收益</th>"
            f"<th>夏普</th><th>最大回撤</th></tr></thead><tbody>{b_rows}</tbody></table>"
            f"<p style='margin-top:14px'>最优策略 <b>{best}</b> 相对主基准（{primary_label}）超额 "
            f"<b class='{'up' if excess > 0 else 'down'}'>{_pct(excess)}</b>。</p>"
            "<p class='muted'>若策略不能稳定跑赢等权买入持有或满仓单押基准，说明主动择时/轮动未创造价值；"
            "判断时还需结合最大回撤看风险调整后收益，而非只看累计收益。</p></div>"
        )
    else:
        bench_html = ""

    # 分红明细：场内 ETF 按除息日现金入账；场外基金分红已逐日再投进复权净值，
    # 此处按当日持仓份额展示每次分红金额并标注「已含在复权净值」，不重复入账。
    div_parts = []
    total_div = 0.0
    has_fund_div = False
    for name, res in results.items():
        cash_d = res.get("dividends")
        fund_d = res.get("fund_dividends")
        frames = []
        if cash_d is not None and not cash_d.empty:
            frames.append(cash_d)
        if fund_d is not None and not fund_d.empty:
            frames.append(fund_d)
            has_fund_div = True
        if not frames:
            continue
        total_div += float(res.get("dividend_income", 0.0)) + float(res.get("fund_dividend_income", 0.0))
        merged = pd.concat(frames, ignore_index=True).sort_values(["date", "code"])
        rows = "".join(
            f"<tr><td class='name'>{str(r['date'].date()) if hasattr(r['date'],'date') else r['date']}</td>"
            f"<td>{r['code']} {r['name']}</td><td>{float(r['shares']):,.2f}</td>"
            f"<td>{r['per_share']:.4f}</td><td class='up'>¥{r['income']:,.2f}</td>"
            f"<td>{'已含在复权净值（再投）' if bool(r.get('in_nav', False)) else '现金入账'}</td></tr>"
            for _, r in merged.iterrows()
        )
        div_parts.append(
            f"<p class='muted'>策略：{name}</p>"
            "<table class='data-table'><thead><tr><th>除息日</th><th>标的</th><th>持仓份额</th>"
            f"<th>每份分红</th><th>分红金额</th><th>口径</th></tr></thead><tbody>{rows}</tbody></table>"
        )
    if div_parts:
        note = (
            "场内 ETF 采用未复权价成交，除息日按持仓份额把现金分红计入现金并下调成本价；"
            "场外基金分红已按日再投进复权净值，下表仅披露每次分红日期与金额，不重复入账。"
            if has_fund_div else
            "行情为新浪<b>未复权</b>价格，除息日价格自然跳空并非亏损。引擎在除息日按持仓份额"
            "把现金分红计入现金，并同步下调持仓成本价以免止损误触发；基准同样计入，口径一致。"
        )
        div_html = (
            "<h2>分红明细</h2><div class='card'>"
            f"<p class='muted'>{note}"
            f"回测区间内策略累计分红 <b class='up'>¥{total_div:,.2f}</b>。</p>"
            + "".join(div_parts) + "</div>"
        )
    else:
        div_html = ""

    if meta.get("is_synthetic"):
        source_badge = (
            "<div class='banner warn'>⚠️ 本次数据包含 <b>合成演示数据</b>：随机模拟，仅用于验证系统功能，"
            "不是真实行情，不可用于投资决策。合成标的：" +
            ", ".join(meta.get("synthetic_codes", [])) + "</div>"
        )
    elif meta.get("source") in ("sina", "mixed"):
        source_badge = (
            "<div class='banner ok'>✓ 数据来源：新浪财经真实行情（未复权）· 除息日价格跳空已由引擎按现金分红还原，"
            "权益曲线连续，不产生假回撤</div>"
        )
    elif meta.get("source") == "cache":
        source_badge = (
            "<div class='banner ok'>✓ 数据来源：本地缓存（真实行情，具体来源与复权方式见 data_meta.json）</div>"
        )
    else:
        source_badge = "<div class='banner ok'>✓ 数据来源：akshare 东方财富前复权日线（真实行情）</div>"

    signal_html = ""
    if signals:
        blocks = []
        for name, sig in signals.items():
            orders = sig.get("orders", [])
            order_rows = "".join(
                f"<tr><td>{o['code']} {o['name']}</td><td class='{'up' if o['action']=='买入' else 'down'}'>{o['action']}</td>"
                f"<td>{_pct(o['target_weight'])}</td></tr>" for o in orders
            ) or "<tr><td colspan='3'>无调仓建议</td></tr>"
            blocks.append(
                f"<div class='card'><h3>{name} · 模拟盘信号</h3>"
                f"<p class='muted'>截至 {sig['as_of']} ｜ 组合权益 ¥{sig['final_equity']:,.2f} ｜ 现金 ¥{sig['cash']:,.2f}</p>"
                f"<table class='data-table'><thead><tr><th>标的</th><th>动作</th><th>目标权重</th></tr></thead>"
                f"<tbody>{order_rows}</tbody></table></div>"
            )
        signal_html = "<h2>模拟盘（次日待执行信号）</h2>" + "".join(blocks)

    meta_line = (
        f"数据区间 {meta['start']} ~ {meta['end']} ｜ 交易日 {meta['trading_days']} ｜ "
        f"标的池 {len(meta['codes'])} 只 ETF ｜ 抓取时点 {meta['fetched_at']}"
    )

    html = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ETF 量化交易系统 · 回测报告</title>
<script src="../web/js/echarts.min.js"></script>
<script>if(typeof echarts==='undefined'){document.write('<script src="https://cdn.jsdelivr.net/npm/echarts@5/dist/echarts.min.js"><\\/script>');}</script>
<style>
:root{--bg:#f6f7f9;--card:#fff;--ink:#1d2129;--muted:#86909c;--line:#e5e6eb;--up:#c0392b;--down:#1e8e5a;--accent:#2c5282}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;line-height:1.6}
.wrap{max-width:1180px;margin:0 auto;padding:32px 20px 60px}
h1{font-size:26px;margin:0 0 6px}
h2{font-size:19px;margin:34px 0 14px;padding-left:10px;border-left:4px solid var(--accent)}
h3{font-size:15px;margin:0 0 8px}
.muted{color:var(--muted);font-size:13px}
.banner{padding:12px 16px;border-radius:8px;margin:14px 0;font-size:13px}
.banner.warn{background:#fff4e5;border:1px solid #ffd8a8;color:#a35a00}
.banner.ok{background:#eaf7ef;border:1px solid #b7e4c7;color:#1e7a46}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:20px;margin:14px 0;box-shadow:0 1px 3px rgba(0,0,0,.03)}
.tldr{background:linear-gradient(135deg,#fff 0%,#f0f4fa 100%);border-left:5px solid var(--accent)}
.tldr .big{font-size:15px;font-weight:600;margin:8px 0}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-top:14px}
.kpi{background:#fff;border:1px solid var(--line);border-radius:10px;padding:14px}
.kpi .label{font-size:12px;color:var(--muted)}
.kpi .value{font-size:22px;font-weight:700;margin-top:4px}
.up{color:var(--up)}.down{color:var(--down)}
.chart{width:100%;height:380px}
.data-table{width:100%;border-collapse:collapse;font-size:13px}
.data-table th,.data-table td{padding:9px 10px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}
.data-table th{background:#f2f3f5;color:#4e5969;font-weight:600;text-align:right}
.data-table td.name,.data-table th:first-child{text-align:left}
.data-table tr:hover td{background:#fafbfc}
.data-table tr.bench-row td{background:#f7f8fa;color:#6b7785}
.data-table tr.bench-row td.name{font-weight:600}
.data-table tr.bench-row:hover td{background:#eef0f3}
.footer{margin-top:34px;padding:16px;background:#fff;border:1px solid var(--line);border-radius:10px;color:#4e5969;font-size:13px}
.code{font-family:ui-monospace,Menlo,monospace;font-size:12px;color:var(--muted)}
</style>
</head>
<body>
<div class="wrap">
<h1>ETF 量化交易系统 · 回测报告</h1>
<p class="muted">__META_LINE__</p>
__SOURCE_BANNER__
<div class="card tldr">
<div class="muted">首屏结论 · 最优策略</div>
<div class="big">__BEST__ ｜ __BEST_SUMMARY__</div>
<div class="kpis">
<div class="kpi"><div class="label">累计收益</div><div class="value up">__TOTAL_RETURN__</div></div>
<div class="kpi"><div class="label">年化收益</div><div class="value up">__ANNUAL_RETURN__</div></div>
<div class="kpi"><div class="label">夏普比率</div><div class="value">__SHARPE__</div></div>
<div class="kpi"><div class="label">最大回撤</div><div class="value down">__MAX_DD__</div></div>
<div class="kpi"><div class="label">卡玛比率</div><div class="value">__CALMAR__</div></div>
</div>
</div>

__BENCH_HTML__
<h2>策略横向对比</h2>
<div class="card">__TABLE__</div>

<h2>净值曲线</h2>
<div class="card"><div id="chartEquity" class="chart"></div><p class="muted">口径：t 日收盘生成信号，t+1 日开盘成交；佣金万 2.5（最低 5 元），滑点万 5；ETF 免印花税。</p></div>

<h2>回撤曲线</h2>
<div class="card"><div id="chartDrawdown" class="chart"></div></div>

<h2>关键指标对比</h2>
<div class="card"><div id="chartBar" class="chart" style="height:340px"></div></div>

__SIGNAL_HTML__

__DIV_HTML__

<h2>风控与交易约束</h2>
<div class="card">
<p>本系统 <b>仅允许交易白名单内的 ETF</b>，标的池白名单共 __N_CODES__ 只，任何非白名单代码在数据层被直接拒绝。</p>
<p>约束：单标的权重 ≤ __SINGLE_CAP__ ｜ 总仓位 ≤ 100%（无杠杆）｜ 个股止损 __STOP_LOSS__ ｜ 移动止盈 __TP_TRAIL__（仅轮动策略，冷却 __TP_COOLDOWN__ 个交易日）。持仓数由策略目标权重决定，不设上限；组合回撤熔断已移除，主动风控为个股止损与移动止盈。</p>
<p class="muted">提示：历史回测收益通常偏乐观，实盘收益常见折扣约 3–5 成；策略拥挤、流动性变化与市场制度改变均可能导致失效。回测拟合度 80–90% 较合理，超过 95% 需警惕过拟合。</p>
</div>

<div class="footer">
<p>__DISCLAIMER__</p>
<p class="code">数据来源与时点：__META_LINE__ ｜ 标的池：__CODE_LIST__</p>
</div>
</div>
<script>
var PAYLOAD = __PAYLOAD__;
echarts.init(document.getElementById('chartEquity')).setOption(PAYLOAD.optEquity);
echarts.init(document.getElementById('chartDrawdown')).setOption(PAYLOAD.optDrawdown);
echarts.init(document.getElementById('chartBar')).setOption(PAYLOAD.optBar);
</script>
</body>
</html>
"""

    replacements = {
        "__META_LINE__": meta_line,
        "__SOURCE_BANNER__": source_badge,
        "__BEST__": best,
        "__BEST_SUMMARY__": best_summary,
        "__TOTAL_RETURN__": _pct(best_m["total_return"]),
        "__ANNUAL_RETURN__": _pct(best_m["annual_return"]),
        "__SHARPE__": f"{best_m['sharpe']:.2f}",
        "__MAX_DDD__": _pct(best_m["max_drawdown"]),
        "__MAX_DD__": _pct(best_m["max_drawdown"]),
        "__CALMAR__": f"{best_m['calmar']:.2f}",
        "__TABLE__": table_html,
        "__BENCH_HTML__": bench_html,
        "__SIGNAL_HTML__": signal_html,
        "__DIV_HTML__": div_html,
        "__N_CODES__": str(len(meta["codes"])),
        "__SINGLE_CAP__": _pct(config.RISK_CONFIG["max_single_weight"]),
        "__STOP_LOSS__": _pct(config.RISK_CONFIG["stop_loss"]),
        "__TP_TRAIL__": (_pct(config.RISK_CONFIG["take_profit_trail"])
                         if config.RISK_CONFIG["take_profit_trail"] > 0 else "关闭"),
        "__TP_COOLDOWN__": str(int(config.RISK_CONFIG["take_profit_cooldown"])),
        "__DISCLAIMER__": DISCLAIMER,
        "__CODE_LIST__": ", ".join(f"{c} {config.SECTOR_ETFS[c]}" for c in meta["codes"]),
        "__PAYLOAD__": json.dumps(payload, ensure_ascii=False),
    }
    for key, value in replacements.items():
        html = html.replace(key, value)

    out = output_path or config.OUTPUT_DIR / "backtest_report.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    return out
