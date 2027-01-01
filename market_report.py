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
# 风格轮动指数：国证风格系列（全指价值/成长 = 399371/399370）+ 大小盘宽基
STYLE_DEFS = [
    ("大盘价值", "399373.SZ", "0.399373"),
    ("小盘成长", "399376.SZ", "0.399376"),
    ("全指价值", "399371.SZ", "0.399371"),
    ("全指成长", "399370.SZ", "0.399370"),
    ("大盘成长", "399372.SZ", "0.399372"),
    ("小盘价值", "399377.SZ", "0.399377"),
    ("沪深300", "000300.SH", "1.000300"),
    ("中证1000", "000852.SH", "1.000852"),
]
_EM_KLINE_URL = ("https://push2his.eastmoney.com/api/qt/stock/kline/get"
                 "?secid={secid}&klt=101&fqt=1&lmt=260&end=20500101"
                 "&fields1=f1,f2,f3&fields2=f51,f53,f56")

_IDX_TTL = 300
_IDX_CACHE: dict[str, tuple[float, dict]] = {}
_IDX_LOCK = threading.Lock()

# 主力资金流：
#   主源=东财 ulist.np/get 批量报价接口（f62=今日、f164=5日、f174=10日主力净流入元），
#         按报告周期切换主指标：日报=今日、周报=5日、月报=10日；
#   备源=新浪 MoneyFlow（netamount=全单净流入，仅当日快照），东财被限流/拦截时自动降级。
#   注：clist 列表接口在部分出口会被 WAF 断连，ulist 按池内代码批量查询更稳且只取所需标的。
_ULIST_URL = ("https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2"
              "&secids={secids}&fields=f12,f14,f62,f164,f174")
_SINA_FLOW_URL = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                  "MoneyFlow.ssi_ssfx_flzjtj?daima={daima}")
_FLOW_TTL = 300
_FLOW_CACHE: dict[str, tuple[float, dict, str]] = {}
_FLOW_LOCK = threading.Lock()


def _etf_secid(code: str) -> str:
    """ETF 东财 secid：沪市 51/56/58 开头，其余按深市处理。"""
    return ("1." if code[:2] in ("51", "56", "58") else "0.") + code


def _sina_daima(code: str) -> str:
    return ("sh" if code[:2] in ("51", "56", "58") else "sz") + code


def _flows_from_east(codes: list[str], session) -> dict[str, dict] | None:
    """东财批量报价接口：code → {inflow_today, inflow_5d, inflow_10d}（元）。失败返回 None。"""
    try:
        flows: dict[str, dict] = {}
        for i in range(0, len(codes), 100):  # 每批 100 只，避免 URL 过长
            batch = codes[i:i + 100]
            r = session.get(_ULIST_URL.format(secids=",".join(_etf_secid(c) for c in batch)),
                            timeout=10)
            diff = ((r.json() or {}).get("data") or {}).get("diff") or []
            for x in diff:
                code = str(x.get("f12") or "")
                today = x.get("f62")
                d5 = x.get("f164")
                d10 = x.get("f174")
                if code and isinstance(today, (int, float)):
                    flows[code] = {
                        "inflow_today": float(today),
                        "inflow_5d": float(d5) if isinstance(d5, (int, float)) else None,
                        "inflow_10d": float(d10) if isinstance(d10, (int, float)) else None,
                    }
        return flows or None
    except Exception:
        return None


def _flows_from_sina(codes: list[str], session) -> dict[str, dict]:
    """新浪逐只接口：code → {inflow_today(全单净流入), inflow_5d=None, inflow_10d=None}。低并发防限流。"""
    from concurrent.futures import ThreadPoolExecutor

    def _one(code: str) -> tuple[str, dict | None]:
        try:
            r = session.get(_SINA_FLOW_URL.format(daima=_sina_daima(code)), timeout=8)
            d = r.json()
            if not d or d.get("netamount") is None:
                return code, None
            return code, {"inflow_today": float(d["netamount"]),
                          "inflow_5d": None, "inflow_10d": None}
        except Exception:
            return code, None

    flows: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for code, f in ex.map(_one, codes):
            if f:
                flows[code] = f
    return flows


def _fetch_flows(codes: list[str]) -> tuple[dict[str, dict], str]:
    """池内 ETF 主力资金流：返回 ({code: {inflow_today, inflow_5d}}, 来源 'east'|'sina')，缓存 5 分钟。"""
    key = "c:" + ",".join(sorted(set(codes)))[:400]
    with _FLOW_LOCK:
        hit = _FLOW_CACHE.get(key)
        if hit and time.time() - hit[0] < (_FLOW_TTL if hit[1] else 30):
            return hit[1], hit[2]

    session = _plain_session()
    flows = _flows_from_east(codes, session)
    source = "east"
    if not flows or len(flows) < max(20, len(codes) * 0.8):
        sina = _flows_from_sina(codes, session)
        if len(sina) > len(flows or {}):
            flows, source = sina, "sina"

    if not flows:
        print("[market_report] 主力资金流抓取失败（东财与新浪均无数据）", flush=True)
    with _FLOW_LOCK:
        _FLOW_CACHE[key] = (time.time(), flows, source)  # 空结果仅短缓存 30s（读取端判断）
    return flows, source


def _plain_session() -> "requests.Session":
    """独立 Session：与项目其它抓取保持一致（trust_env 默认，Linux 服务器直连、
    本机可走系统代理）；复用连接减少握手。"""
    import requests
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0"})
    return s


def _fetch_indices_raw() -> dict[str, dict | None]:
    """并行抓取大盘指数日线序列（收盘价 + 成交额），原始数据缓存 5 分钟。"""
    with _IDX_LOCK:
        hit = _IDX_CACHE.get("raw")
        if hit and time.time() - hit[0] < (_IDX_TTL if any(hit[1].values()) else 30):
            return hit[1]

    from concurrent.futures import ThreadPoolExecutor
    session = _plain_session()

    def _one(secid: str) -> tuple[str, dict | None]:
        try:
            r = session.get(_EM_KLINE_URL.format(secid=secid), timeout=8)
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

    secids = list(dict.fromkeys([d[2] for d in INDEX_DEFS + STYLE_DEFS]))
    with ThreadPoolExecutor(max_workers=10) as ex:
        results = dict(ex.map(_one, secids))

    with _IDX_LOCK:
        _IDX_CACHE["raw"] = (time.time(), results)  # 全失败时读取端仅短缓存 30s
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


_STYLE_CURVE_DAYS = {"daily": 25, "weekly": 60, "monthly": 120}
_STYLE_FULL_SCALE = {1: 6.0, 5: 12.0, 20: 24.0}  # 平衡条主周期满量程（pct）


def _build_style(period: str, n_days: int) -> dict:
    """风格轮动：四象限风格卡、价值/成长与大盘/小盘相对强度、净值/RS 曲线。"""
    raw = _fetch_indices_raw()
    series = {}
    for name, code, secid in STYLE_DEFS:
        d = raw.get(secid)
        if d and len(d["close"]) >= 2:
            series[name] = d

    def _ret(name: str, n: int) -> float | None:
        d = series.get(name)
        if not d:
            return None
        c = d["close"]
        if len(c) <= n:
            return None
        return (c[-1] / c[-1 - n] - 1.0) * 100.0  # pct

    def _card(name: str, code: str) -> dict:
        d = series.get(name)
        rets = {str(n): _clean(_ret(name, n), 2) for n in (1, 5, 20, 60, 120, 250)}
        return {
            "name": name, "code": code,
            "close": _clean(d["close"][-1], 2) if d else None,
            "main": rets.get(str(n_days)),
            "rets": rets,
        }

    cards = [_card(n, c) for n, c, _ in STYLE_DEFS[:4]]

    def _balance(a: str, b: str, mid_days: int, a_label: str, b_label: str) -> dict:
        """相对收益平衡条：主周期差值 + 中期（120日）差值与方向判断。"""
        ra, rb = _ret(a, n_days), _ret(b, n_days)
        ma, mb = _ret(a, mid_days), _ret(b, mid_days)
        main_diff = (ra - rb) if (ra is not None and rb is not None) else None
        mid_diff = (ma - mb) if (ma is not None and mb is not None) else None
        mid_tone = ("中期" + a_label + "主导" if mid_diff is not None and mid_diff >= 0
                    else "中期" + b_label + "主导") if mid_diff is not None else "中期数据不足"
        if main_diff is None:
            cur_tone = "当期数据不足"
        elif abs(main_diff) < 0.2:
            cur_tone = "当期基本均衡"
        else:
            cur_tone = "当期" + (a_label if main_diff > 0 else b_label) + "占优"
        if main_diff is not None and mid_diff is not None and main_diff * mid_diff < 0:
            cur_tone += " / 阶段性反转"
        return {
            "a": a, "b": b, "a_label": a_label, "b_label": b_label,
            "main_diff": _clean(main_diff, 2), "mid_diff": _clean(mid_diff, 2),
            "mid_days": mid_days, "full_scale": _STYLE_FULL_SCALE.get(n_days, 20.0),
            "mid_tone": mid_tone, "cur_tone": cur_tone,
            "a_main": _clean(ra, 2), "b_main": _clean(rb, 2),
            "a_mid": _clean(ma, 2), "b_mid": _clean(mb, 2),
        }

    val_growth = _balance("全指价值", "全指成长", 120, "价值", "成长")
    large_small = _balance("沪深300", "中证1000", 120, "大盘", "小盘")

    # 净值曲线：大盘价值 vs 小盘成长（起点=100），RS = 价值/成长×100
    curve_days = _STYLE_CURVE_DAYS.get(period, 25)
    dv, sg = series.get("大盘价值"), series.get("小盘成长")
    dates, vnet, gnet, rs = [], [], [], []
    if dv and sg and len(dv["dates"]) == len(sg["dates"]) and len(dv["close"]) > curve_days:
        d_dates = dv["dates"][-1 - curve_days:]
        v_close = dv["close"][-1 - curve_days:]
        g_close = sg["close"][-1 - curve_days:]
        v_base, g_base = v_close[0], g_close[0]
        if v_base and g_base:
            for dt, vc, gc in zip(d_dates, v_close, g_close):
                v, g = vc / v_base * 100.0, gc / g_base * 100.0
                dates.append(dt)
                vnet.append(_clean(v, 2))
                gnet.append(_clean(g, 2))
                rs.append(_clean(v / g * 100.0, 2) if g else None)

    # 国证四风格（大/小 × 价值/成长）当期强弱排序
    _quad_names = ("大盘价值", "大盘成长", "小盘价值", "小盘成长")
    quad = sorted(
        [{"name": n, "code": c, "ret": _clean(_ret(n, n_days), 2)}
         for n, c, _ in STYLE_DEFS if n in _quad_names and _ret(n, n_days) is not None],
        key=lambda x: -x["ret"],
    )

    return {
        "main_label": {1: "今日", 5: "近5日", 20: "近20日"}.get(n_days, f"近{n_days}日"),
        "cards": cards,
        "val_growth": val_growth,
        "large_small": large_small,
        "curve": {"days": curve_days, "dates": dates, "value_net": vnet,
                  "growth_net": gnet, "rs": rs},
        "quad": quad,
    }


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
    style = _build_style(period, n_days)

    # 主力资金流：按报告周期切换主指标（日报=今日 / 周报=近5日 / 月报=近10日）
    # 东财超大单+大单口径；东财不可用时降级新浪全单口径（仅当日快照）
    flows, flow_source = _fetch_flows([r["code"] for r in rows])
    _FLOW_SPEC = {
        "daily": ("inflow_today", "inflow_5d", "今日", "5日"),
        "weekly": ("inflow_5d", "inflow_today", "近5日", "今日"),
        "monthly": ("inflow_10d", "inflow_5d", "近10日", "5日"),
    }
    main_key, sub_key, main_label, sub_label = _FLOW_SPEC[period]
    flow_degraded = False
    # 区间字段覆盖不足（新浪降级或接口字段缺失）时回退当日快照
    if flow_source == "sina" and period != "daily":
        main_key, sub_key, main_label, sub_label, flow_degraded = (
            "inflow_today", None, "今日", None, True)
    elif period != "daily":
        covered = sum(1 for f in flows.values() if f.get(main_key) is not None)
        if covered < max(20, len(rows) * 0.8):
            main_key, sub_key, main_label, sub_label, flow_degraded = (
                "inflow_today", None, "今日", None, True)

    pool_flow_main = pool_flow_sub = 0.0
    has_sub = False
    flow_rows: list[dict] = []
    for r in rows:
        f = flows.get(r["code"])
        if not f or f.get(main_key) is None:
            continue
        r["flow_main"] = f[main_key]
        r["flow_sub"] = f.get(sub_key) if sub_key else None
        flow_rows.append(r)
        pool_flow_main += f[main_key]
        if r["flow_sub"] is not None:
            pool_flow_sub += r["flow_sub"]
            has_sub = True

    flow_groups = []
    for gs in group_stats:
        items = [r for r in flow_rows if r["group"] == gs["group"]]
        m = sum(r["flow_main"] or 0 for r in items)
        sub_vals = [r["flow_sub"] for r in items if r.get("flow_sub") is not None]
        flow_groups.append({
            "group": gs["group"], "count": len(items),
            "main_yi": _clean(m / 1e8, 2),
            "sub_yi": _clean(sum(sub_vals) / 1e8, 2) if sub_vals else None,
        })
    flow_groups.sort(key=lambda x: -(x["main_yi"] or 0))
    _flow_by_group = {fg["group"]: fg for fg in flow_groups}

    # 板块轮动：每行附上同周期板块主力净流入
    for gs in group_stats:
        fg = _flow_by_group.get(gs["group"])
        gs["flow_main_yi"] = fg["main_yi"] if fg else None
        gs["flow_sub_yi"] = fg["sub_yi"] if fg else None

    # 热力网格：每只 ETF 附上同周期主力净流入（亿元）
    tiles = []
    for r in sorted(valid, key=lambda x: -x["ret"]):
        tiles.append({
            **r,
            "flow_yi": _clean(r["flow_main"] / 1e8, 2) if r.get("flow_main") is not None else None,
        })

    insight = _build_insight(label, kpi, group_stats, valid, n_days, indices,
                             flow_by_group=_flow_by_group, main_label=main_label)

    _flow_sorted = sorted(flow_rows, key=lambda x: -x["flow_main"])
    flow_top_in = [{"code": r["code"], "name": r["name"], "group": r["group"],
                    "main_yi": _clean(r["flow_main"] / 1e8, 2), "ret": r["ret"]}
                   for r in _flow_sorted[:8]]
    flow_top_out = [{"code": r["code"], "name": r["name"], "group": r["group"],
                     "main_yi": _clean(r["flow_main"] / 1e8, 2), "ret": r["ret"]}
                    for r in reversed(_flow_sorted[-8:])]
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
        "style": style,
        "flows": {
            "main_label": main_label,
            "sub_label": sub_label,
            "degraded": flow_degraded,
            "pool_main_yi": _clean(pool_flow_main / 1e8, 1),
            "pool_sub_yi": _clean(pool_flow_sub / 1e8, 1) if has_sub else None,
            "matched": len(flow_rows),
            "source": flow_source,
            "groups": flow_groups,
            "top_in": flow_top_in,
            "top_out": flow_top_out,
        },
        "kpi": kpi,
        "groups": group_stats,
        "tiles": tiles,
        "breadth_trend": {
            "dates": trend_dates,
            "up_ratio": [_clean(trend[d][0] / trend[d][1], 4) if trend[d][1] else None
                         for d in trend_dates],
        },
        "amount_top": [{
            "code": r["code"], "name": r["name"], "group": r["group"],
            "amount": _clean(r[amount_key], 1), "ret": r["ret"], "close": r["close"],
            "flow_yi": _clean(r["flow_main"] / 1e8, 2) if r.get("flow_main") is not None else None,
        } for r in amount_top],
        "amount_metric": "当日成交额" if period == "daily" else "近20日日均成交额",
        "hits": hits,
        "insight": insight,
    }

    with _CACHE_LOCK:
        _REPORT_CACHE[period] = (time.time(), report)
    return report


def _build_insight(label, kpi, group_stats, valid, n_days, indices=None,
                   flow_by_group=None, main_label=None) -> dict:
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
        _lf = (flow_by_group or {}).get(g["group"], {}).get("main_yi")
        _flow_txt = (f"，{main_label}主力净流入 <b class=\"{'up' if _lf >= 0 else 'down'}\">{_lf:+.2f} 亿</b>"
                     if _lf is not None else "")
        mainline = (f"领涨板块 <b>{g['group']}</b>（中位 {pct(g['median'])}，"
                    f"{g['up']} 涨 {g['down']} 跌{_flow_txt}）；"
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
                "flow_main_yi": (flow_by_group or {}).get(gstat["group"], {}).get("main_yi"),
                "flow_sub_yi": (flow_by_group or {}).get(gstat["group"], {}).get("sub_yi"),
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
        _fg_sorted = sorted([fg for fg in (flow_by_group or {}).values()
                             if fg.get("main_yi") is not None], key=lambda x: -x["main_yi"])
        if _fg_sorted:
            structure_parts.append(
                f"{main_label}主力资金：{_fg_sorted[0]['group']}净流入 {_fg_sorted[0]['main_yi']:+.2f} 亿居首，"
                f"{_fg_sorted[-1]['group']} {_fg_sorted[-1]['main_yi']:+.2f} 亿垫底")
        detail["flow_label"] = main_label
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
