"""区间涨跌报告（日报 / 周报 / 月报）。

基于牛市雷达观察池（全市场 ETF 近 20 日成交额前 200，前复权）自动生成：
区间涨跌统计、热力网格、板块排行、市场广度趋势、牛市雷达状态与规则化研判。
历史行情复用 bull_radar 缓存（scan 结果含近 120 日收盘序列），生成约 1 秒。
"""
from __future__ import annotations

import threading
import time
from datetime import datetime

import numpy as np
import pandas as pd

import bull_radar

PERIOD_META = {
    "daily": ("日报", 1, "近 1 个交易日"),
    "weekly": ("周报", 5, "近 5 个交易日（1 周）"),
    "monthly": ("月报", 20, "近 20 个交易日（约 1 月）"),
}

# 内存缓存：随扫描缓存刷新，TTL 5 分钟
_REPORT_TTL = 300
_REPORT_CACHE: dict[str, tuple[float, dict]] = {}
_CACHE_LOCK = threading.Lock()

HEAT_TOP_N = 8
AMOUNT_TOP_N = 10
TREND_DAYS = 10

# 大盘指数：东财 K 线接口（JSON，~80 根日线），f56 成交额单位为千元
INDEX_DEFS = [
    ("上证指数", "000001.SH", "1.000001"),
    ("深证成指", "399001.SZ", "0.399001"),
    ("创业板指", "399006.SZ", "0.399006"),
    ("沪深300", "000300.SH", "1.000300"),
    ("科创50", "000688.SH", "1.000688"),
    ("中证500", "000905.SH", "1.000905"),
    ("中证1000", "000852.SH", "1.000852"),
    ("北证50", "899050.BJ", "0.899050"),
]
_EM_KLINE_URL = ("https://push2his.eastmoney.com/api/qt/stock/kline/get"
                 "?secid={secid}&klt=101&fqt=1&lmt=80&end=20500101"
                 "&fields1=f1,f2,f3&fields2=f51,f53,f56")

_IDX_TTL = 300
_IDX_CACHE: dict[str, tuple[float, dict]] = {}
_IDX_LOCK = threading.Lock()


def _fetch_indices_raw() -> dict[str, dict | None]:
    """并行抓取大盘指数日线序列（收盘价 + 成交额），原始数据缓存 5 分钟。"""
    with _IDX_LOCK:
        hit = _IDX_CACHE.get("raw")
        if hit and time.time() - hit[0] < _IDX_TTL:
            return hit[1]

    import requests
    from concurrent.futures import ThreadPoolExecutor

    def _one(secid: str) -> tuple[str, dict | None]:
        try:
            r = requests.get(_EM_KLINE_URL.format(secid=secid),
                             headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
            data = (r.json() or {}).get("data") or {}
            klines = data.get("klines") or []
            if len(klines) < 2:
                return secid, None
            dates, closes, amounts = [], [], []
            for line in klines:
                parts = line.split(",")
                dates.append(parts[0])
                closes.append(float(parts[1]))
                amounts.append(float(parts[2]))
            return secid, {"dates": dates, "close": closes, "amount": amounts}
        except Exception:
            return secid, None

    with ThreadPoolExecutor(max_workers=8) as ex:
        results = dict(ex.map(_one, [d[2] for d in INDEX_DEFS]))

    with _IDX_LOCK:
        _IDX_CACHE["raw"] = (time.time(), results)
    return results


def _build_indices(n_days: int) -> list[dict]:
    """大盘指数区间概览：收盘、区间涨跌（点数）、当日涨跌、成交额、20 日线位置。"""
    raw = _fetch_indices_raw()
    out: list[dict] = []
    for name, code, secid in INDEX_DEFS:
        d = raw.get(secid)
        if not d or len(d["close"]) < max(n_days + 1, 2):
            continue
        closes, amounts = d["close"], d["amount"]
        close = closes[-1]
        prev = closes[-1 - n_days] if len(closes) > n_days else None
        ret = close / prev - 1.0 if prev else None
        points = close - prev if prev else None
        day_ret = closes[-1] / closes[-2] - 1.0 if len(closes) >= 2 and closes[-2] else None
        ma20 = float(np.mean(closes[-20:])) if len(closes) >= 20 else None
        out.append({
            "name": name,
            "code": code,
            "close": _clean(close, 2),
            "ret": _clean(ret, 6),
            "points": _clean(points, 2),
            "day_ret": _clean(day_ret, 6),
            "amount_yi": _clean(amounts[-1] / 1e5, 1),  # 千元 → 亿
            "ma20_bias": _clean(close / ma20 - 1.0, 6) if ma20 else None,
        })
    return out


def _clean(v, digits: int = 4):
    if v is None or (isinstance(v, float) and (pd.isna(v) or np.isinf(v))):
        return None
    try:
        return round(float(v), digits)
    except (TypeError, ValueError):
        return None


def build_report(period: str = "daily", refresh: bool = False) -> dict:
    """生成区间报告。refresh=True 时强制更新行情缓存后重算。"""
    period = period if period in PERIOD_META else "daily"
    now = time.time()
    if not refresh:
        with _CACHE_LOCK:
            hit = _REPORT_CACHE.get(period)
            if hit and now - hit[0] < _REPORT_TTL:
                return hit[1]

    label, n_days, days_text = PERIOD_META[period]
    scan = bull_radar.scan(refresh=refresh)
    universe, _pool_meta = bull_radar.get_universe(refresh=False)

    rows: list[dict] = []
    insufficient = 0
    base_dates: list[str] = []
    for it in scan["items"]:
        dates = it["spark"]["dates"]
        closes = it["spark"]["close"]
        spec = universe.get(it["code"], {})
        base = {
            "code": it["code"],
            "name": it["name"],
            "group": it["group"] or "其他",
            "close": it["close"],
            "bias": it["bias"],
            "status": it["status"],
            "status_label": it["status_label"],
            "hit": it["hit"],
            "amount_20d": it.get("amount_20d"),
            "amount_today": spec.get("amount_today"),
        }
        if len(closes) < n_days + 1 or not closes[-1]:
            insufficient += 1
            rows.append({**base, "ret": None, "new_high": False, "new_low": False})
            continue
        ret = float(closes[-1]) / float(closes[-1 - n_days]) - 1.0
        base_dates.append(dates[-1 - n_days])
        window = closes[-(n_days + 1):]
        rows.append({
            **base,
            "ret": round(ret, 6),
            "new_high": bool(closes[-1] >= max(window)),
            "new_low": bool(closes[-1] <= min(window)),
        })

    valid = [r for r in rows if r["ret"] is not None]
    valid = sorted(valid, key=lambda x: -x["ret"])
    rets = [r["ret"] for r in valid]
    up = sum(1 for v in rets if v > 0)
    down = sum(1 for v in rets if v < 0)
    flat = len(rets) - up - down
    as_of = scan.get("as_of")
    base_date = max(set(base_dates), key=base_dates.count) if base_dates else None

    # 广度趋势：近 TREND_DAYS 个交易日，全池每日上涨家数占比
    trend: dict[str, list[int]] = {}
    for it in scan["items"]:
        dates = it["spark"]["dates"]
        closes = it["spark"]["close"]
        for i in range(-min(TREND_DAYS, len(closes) - 1), 0):
            if closes[i - 1] and closes[i]:
                d = dates[i]
                t = trend.setdefault(d, [0, 0])
                t[1] += 1
                if closes[i] > closes[i - 1]:
                    t[0] += 1
    trend_dates = sorted(trend.keys())[-TREND_DAYS:]

    # 板块汇总
    groups: dict[str, list[dict]] = {}
    for r in valid:
        groups.setdefault(r["group"], []).append(r)
    group_stats = []
    for g, items in groups.items():
        grets = [r["ret"] for r in items]
        srt = sorted(items, key=lambda x: -x["ret"])
        group_stats.append({
            "group": g,
            "count": len(items),
            "up": sum(1 for v in grets if v > 0),
            "down": sum(1 for v in grets if v < 0),
            "mean": _clean(float(np.mean(grets)), 6),
            "median": _clean(float(np.median(grets)), 6),
            "best": {"code": srt[0]["code"], "name": srt[0]["name"], "ret": srt[0]["ret"]},
            "worst": {"code": srt[-1]["code"], "name": srt[-1]["name"], "ret": srt[-1]["ret"]},
        })
    group_stats.sort(key=lambda x: -(x["median"] or 0))

    # 成交额排行（日报用当日成交额，周/月报用近 20 日均额）
    amount_key = "amount_today" if period == "daily" else "amount_20d"
    amount_rows = [r for r in rows if r.get(amount_key)]
    amount_top = sorted(amount_rows, key=lambda x: -(x[amount_key] or 0))[:AMOUNT_TOP_N]

    above = sum(1 for r in valid if r["bias"] is not None and r["bias"] >= 0)
    biases = [r["bias"] for r in valid if r["bias"] is not None]
    bias_median = _clean(float(np.median(biases)), 6) if biases else None

    status_counts: dict[str, int] = {}
    for r in rows:
        status_counts[r["status"]] = status_counts.get(r["status"], 0) + 1

    kpi = {
        "total": len(rows),
        "valid": len(valid),
        "insufficient": insufficient,
        "up": up,
        "down": down,
        "flat": flat,
        "up_ratio": _clean(up / len(rets), 4) if rets else None,
        "mean": _clean(float(np.mean(rets)), 6) if rets else None,
        "median": _clean(float(np.median(rets)), 6) if rets else None,
        "best": {"code": valid[0]["code"], "name": valid[0]["name"],
                 "group": valid[0]["group"], "ret": valid[0]["ret"],
                 "close": valid[0]["close"]} if valid else None,
        "worst": {"code": valid[-1]["code"], "name": valid[-1]["name"],
                  "group": valid[-1]["group"], "ret": valid[-1]["ret"],
                  "close": valid[-1]["close"]} if valid else None,
        "new_high": sum(1 for r in valid if r["new_high"]),
        "new_low": sum(1 for r in valid if r["new_low"]),
        "above_ma260": above,
        "below_ma260": len(valid) - above,
        "bias_median": bias_median,
        "total_amount_today": _clean(sum(
            r.get("amount_today") or 0 for r in rows), 1) if period == "daily" else None,
        "status_counts": status_counts,
        "crossing_count": scan.get("crossing_count", 0),
        "hit_count": scan.get("hit_count", 0),
    }

    hits = [{"code": h["code"], "name": h["name"], "group": h["group"],
             "status_label": h["status_label"], "bias": h["bias"], "close": h["close"]}
            for h in scan.get("hits", [])]

    indices = _build_indices(n_days)
    insight = _build_insight(label, kpi, group_stats, valid, n_days, indices)
    turnover_total = None
    for idx in indices:
        if idx["name"] in ("上证指数", "深证成指") and idx["amount_yi"] is not None:
            turnover_total = (turnover_total or 0) + idx["amount_yi"]

    report = {
        "period": period,
        "label": label,
        "days": n_days,
        "days_text": days_text,
        "as_of": as_of,
        "base_date": base_date,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "pool": scan.get("pool", {}),
        "indices": indices,
        "turnover_total_yi": _clean(turnover_total, 1) if turnover_total else None,
        "kpi": kpi,
        "groups": group_stats,
        "tiles": sorted(valid, key=lambda x: -x["ret"]),
        "breadth_trend": {
            "dates": trend_dates,
            "up_ratio": [_clean(trend[d][0] / trend[d][1], 4) if trend[d][1] else None
                         for d in trend_dates],
        },
        "amount_top": [{
            "code": r["code"], "name": r["name"], "group": r["group"],
            "amount": _clean(r[amount_key], 1), "ret": r["ret"], "close": r["close"],
        } for r in amount_top],
        "amount_metric": "当日成交额" if period == "daily" else "近20日日均成交额",
        "hits": hits,
        "insight": insight,
    }

    with _CACHE_LOCK:
        _REPORT_CACHE[period] = (time.time(), report)
    return report


def _build_insight(label, kpi, group_stats, valid, n_days, indices=None) -> dict:
    """规则化研判文案：主线 / 广度 / 动量 / 雷达。detail 提供主线结构化明细。"""
    pct = lambda v: "—" if v is None else f"{float(v) * 100:+.2f}%"  # noqa: E731

    # 广度
    up_ratio = kpi["up_ratio"]
    if up_ratio is None:
        tone, breadth = "neutral", "样本不足，暂无法评估广度。"
    elif up_ratio >= 0.65:
        tone = "bullish"
        breadth = (f"普涨行情：{kpi['up']} 涨 / {kpi['down']} 跌（占比 {up_ratio:.0%}），"
                   f"全池平均 {pct(kpi['mean'])}。")
    elif up_ratio <= 0.35:
        tone = "bearish"
        breadth = (f"普跌行情：{kpi['up']} 涨 / {kpi['down']} 跌（仅 {up_ratio:.0%} 上涨），"
                   f"全池平均 {pct(kpi['mean'])}，注意风险。")
    else:
        tone = "neutral"
        breadth = (f"分化行情：{kpi['up']} 涨 / {kpi['down']} 跌（占比 {up_ratio:.0%}），"
                   f"平均 {pct(kpi['mean'])}、中位数 {pct(kpi['median'])}，结构重于指数。")

    # 动量主线（headline 概括 + detail 结构化明细）
    detail: dict = {}
    if group_stats:
        g = group_stats[0]
        lead = sorted([x for x in valid if x["group"] == g["group"]],
                      key=lambda x: -x["ret"])[:3]
        mainline = (f"领涨板块 <b>{g['group']}</b>（中位 {pct(g['median'])}，"
                    f"{g['up']} 涨 {g['down']} 跌）；"
                    + " · ".join(f"{r['name']} <b>{pct(r['ret'])}</b>" for r in lead))
        laggard = group_stats[-1]
        if laggard is not g:
            mainline += f"。垫底板块 <b>{laggard['group']}</b>（中位 {pct(laggard['median'])}）。"

        by_group: dict[str, list[dict]] = {}
        for r in valid:
            by_group.setdefault(r["group"], []).append(r)
        amount_key = "amount_today" if n_days == 1 else "amount_20d"
        total_amt = sum(r.get(amount_key) or 0 for r in valid)

        def _pack(gstat: dict) -> dict:
            items = by_group.get(gstat["group"], [])
            rets_i = [r["ret"] for r in items]
            amt = sum(r.get(amount_key) or 0 for r in items)
            amt20 = sum(r.get("amount_20d") or 0 for r in items)
            top = sorted(items, key=lambda x: -x["ret"])[:3]
            return {
                "group": gstat["group"],
                "median": gstat["median"],
                "mean": gstat["mean"],
                "up": gstat["up"],
                "down": gstat["down"],
                "count": gstat["count"],
                "spread": _clean(max(rets_i) - min(rets_i), 4) if rets_i else None,
                "new_high": sum(1 for r in items if r.get("new_high")),
                "amount_share": _clean(amt / total_amt, 4) if total_amt else None,
                "volume_ratio": _clean(amt / amt20, 2) if (n_days == 1 and amt20) else None,
                "top_etfs": [{"code": r["code"], "name": r["name"], "ret": r["ret"]}
                             for r in top],
            }

        detail["leaders"] = [_pack(g) for g in group_stats[:3]]
        detail["laggards"] = ([_pack(group_stats[-1])]
                              + ([_pack(group_stats[-2])] if len(group_stats) >= 2 and group_stats[-2] is not group_stats[0] else []))

        # 结构特征
        sh = next((ix for ix in (indices or []) if ix["name"] == "上证指数"), None)
        sh_ret = sh["ret"] if sh else None
        outperform = sum(1 for gs in group_stats
                         if gs["median"] is not None and sh_ret is not None and gs["median"] >= sh_ret)
        all_rets = sorted(r["ret"] for r in valid)
        structure_parts = []
        if len(all_rets) >= 10:
            p10, p90 = all_rets[int(len(all_rets) * 0.10)], all_rets[int(len(all_rets) * 0.90) - 1]
            structure_parts.append(
                f"全池收益从 10 分位 {pct(p10)} 到 90 分位 {pct(p90)}，"
                f"极差 {(p90 - p10) * 100:.1f} 个百分点"
                + ("（分化显著，结构重于指数）" if (p90 - p10) >= 0.05 else "（分化有限）"))
        if sh_ret is not None:
            structure_parts.append(
                f"{outperform}/{len(group_stats)} 个板块中位收益跑赢上证指数（{pct(sh_ret)}）")
        nh_by_group = sorted(((gs["group"],
                               sum(1 for r in by_group.get(gs["group"], []) if r.get("new_high")))
                              for gs in group_stats), key=lambda x: -x[1])
        if kpi["new_high"] and nh_by_group and nh_by_group[0][1]:
            structure_parts.append(
                f"创新高 {kpi['new_high']} 只主要集中于 {nh_by_group[0][0]}（{nh_by_group[0][1]} 只）")
        detail["structure"] = "；".join(structure_parts) + "。" if structure_parts else None
    else:
        mainline = "区间内无可比收益数据。"

    best = kpi.get("best")
    worst = kpi.get("worst")
    momentum = {
        "tone": "bullish" if kpi["new_high"] >= 20 else ("neutral" if kpi["new_high"] >= 5 else "bearish"),
        "title": "动量与新高" if n_days == 1 else "动量与区间新高",
        "body": (f"创{n_days}日新高 <b>{kpi['new_high']}</b> 只 / 创新低 <b>{kpi['new_low']}</b> 只。"
                 + (f"区间最强 <b>{best['name']}</b> {pct(best['ret'])}。" if best else "")
                 + (f"区间最弱 {worst['name']} {pct(worst['ret'])}。" if worst else "")),
    }

    # 牛市雷达
    above_ratio = (kpi["above_ma260"] / kpi["valid"]) if kpi["valid"] else None
    radar = {
        "tone": "bullish" if (above_ratio or 0) >= 0.5 else "bearish",
        "title": "牛市雷达 · 年线状态",
        "body": (f"年线上方 <b>{kpi['above_ma260']}</b> / 下方 <b>{kpi['below_ma260']}</b>"
                 + (f"（占比 {above_ratio:.0%}）" if above_ratio is not None else "")
                 + f"，距年线中位偏离 {pct(kpi['bias_median'])}。"
                 + f"即将上穿 <b>{kpi['status_counts'].get('below_approaching', 0)}</b> 只、"
                 + f"刚站上年线 <b>{kpi['status_counts'].get('just_above', 0)}</b> 只；"
                 + f"本期命中（|偏离|≤3%）<b>{kpi['hit_count']}</b> 只。"),
    }

    breadth_card = {
        "tone": tone, "title": "市场广度", "body": breadth,
        "tags": [f"上涨 {kpi['up']}", f"下跌 {kpi['down']}", f"平盘 {kpi['flat']}",
                 f"新高 {kpi['new_high']}", f"新低 {kpi['new_low']}"],
    }
    return {"mainline": mainline, "detail": detail, "cards": [breadth_card, momentum, radar]}
