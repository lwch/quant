"""区间涨跌报告（日报 / 周报 / 月报）。

基于牛市雷达观察池（全市场 ETF 近 20 日成交额前 200，前复权）自动生成：
区间涨跌统计、热力网格、板块排行、市场广度趋势、牛市雷达状态与轮动研判。
历史行情复用 bull_radar 缓存（scan 结果含近 120 日收盘序列），生成约 1 秒。
"""
from __future__ import annotations

import threading
import time
from datetime import datetime

import numpy as np
import pandas as pd

from quant.reports import bull_radar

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

# 大盘指数：东财 K 线接口（JSON，~80 根日线），f56 成交额单位为千元；不可达时切腾讯日 K 备源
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
# 备源：腾讯日 K（newfqkline），行结构 [日期, 开, 收, 高, 低, 量(手), ..., 成交额(万元), ...]
_TX_KLINE_URL = ("https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
                 "?param={sym},day,,,260,qfq")

_IDX_TTL = 300
_IDX_PARTIAL_TTL = 30  # 残缺结果最多保留 30s，之后只补抓缺失标的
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


def _tx_symbol(secid: str) -> str:
    """东财 secid → 腾讯代码：1.xxxxxx=sh、0.399xxx=sz、0.899xxx=北交所 bj。"""
    market, code = secid.split(".", 1)
    if market == "1":
        return "sh" + code
    return ("bj" if code.startswith("899") else "sz") + code


def _parse_em_kline(secid: str, session) -> dict | None:
    """东财日 K：行 "日期,收盘,成交额(千元)"。"""
    try:
        r = session.get(_EM_KLINE_URL.format(secid=secid), timeout=8)
        data = (r.json() or {}).get("data") or {}
        klines = data.get("klines") or []
        if len(klines) < 2:
            return None
        dates, closes, amounts = [], [], []
        for line in klines:
            parts = line.split(",")
            dates.append(parts[0])
            closes.append(float(parts[1]))
            amounts.append(float(parts[2]))
        return {"dates": dates, "close": closes, "amount": amounts, "source": "east"}
    except Exception:
        return None


def _parse_tx_kline(secid: str, session) -> dict | None:
    """腾讯日 K 备源：行 [日期, 开, 收, 高, 低, 量, ..., 成交额(万元), ...]，成交额换算为千元。"""
    try:
        sym = _tx_symbol(secid)
        r = session.get(_TX_KLINE_URL.format(sym=sym), timeout=8)
        node = ((r.json() or {}).get("data") or {}).get(sym) or {}
        rows = node.get("day") or node.get("qfqday") or []
        dates, closes, amounts = [], [], []
        for row in rows:
            if len(row) < 9:
                continue
            dates.append(str(row[0]))
            closes.append(float(row[2]))
            amounts.append(float(row[8]) * 10.0)  # 万元 → 千元，与东财 f56 口径一致
        if len(closes) < 2:
            return None
        return {"dates": dates, "close": closes, "amount": amounts, "source": "tencent"}
    except Exception:
        return None


def _fetch_one_index(secid: str, session) -> dict | None:
    """单只指数日线：东财主源 → 腾讯备源，偶发限流/超时再串行重试一轮。"""
    d = _parse_em_kline(secid, session) or _parse_tx_kline(secid, session)
    if not d:
        time.sleep(0.25)
        d = _parse_tx_kline(secid, session) or _parse_em_kline(secid, session)
    return d


def _fetch_indices_raw() -> dict[str, dict | None]:
    """并行抓取大盘指数日线序列（收盘价 + 成交额），原始数据缓存 5 分钟。

    主源东财，单只失败/空响应时自动切换腾讯日 K 备源；缓存残缺时仅对缺失标的
    补抓（短缓存 30s 防频繁打接口），避免部分标的偶发失败导致指数长期缺失。
    """
    secids = list(dict.fromkeys([d[2] for d in INDEX_DEFS + STYLE_DEFS]))
    now = time.time()
    with _IDX_LOCK:
        hit = _IDX_CACHE.get("raw")
        if hit and now - hit[0] < _IDX_TTL:
            base = hit[1]
            if all(base.get(s) for s in secids):
                return base
            if now - hit[0] < _IDX_PARTIAL_TTL:
                return base
        else:
            base = {}

    todo = [s for s in secids if not base.get(s)]
    if todo:
        from concurrent.futures import ThreadPoolExecutor
        session = _plain_session()

        def _one(sid: str) -> tuple[str, dict | None]:
            return sid, _fetch_one_index(sid, session)

        with ThreadPoolExecutor(max_workers=5) as ex:
            base.update(dict(ex.map(_one, todo)))

    if not any(base.values()):
        print("[market_report] 指数 K 线抓取失败（东财与腾讯均无数据）", flush=True)
    with _IDX_LOCK:
        _IDX_CACHE["raw"] = (time.time(), base)
    return base


def _indices_source() -> str:
    """指数行情实际来源：'east' 主源 / 'tencent' 备源 / 'none' 均失败。"""
    vals = [d for d in _fetch_indices_raw().values() if d]
    if not vals:
        return "none"
    return "tencent" if any(d.get("source") == "tencent" for d in vals) else "east"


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


def _build_market(n_days: int, indices: list[dict]) -> dict:
    """大盘扩展统计：两市量能、均线站位、多周期指数表现、波动回撤。复用已缓存日线，零额外请求。"""
    raw = _fetch_indices_raw()
    sh, sz = raw.get("1.000001"), raw.get("0.399001")

    # 两市合计成交额（千元 → 亿）
    turnover: dict = {}
    if sh and sz and len(sh["amount"]) == len(sz["amount"]) >= 21:
        amt = [(a + b) / 1e5 for a, b in zip(sh["amount"], sz["amount"])]
        today, prev = amt[-1], amt[-2]
        ma5 = float(np.mean(amt[-5:]))
        ma20 = float(np.mean(amt[-20:]))
        direction, streak = 0, 0
        for i in range(len(amt) - 1, 0, -1):
            d = 1 if amt[i] > amt[i - 1] else (-1 if amt[i] < amt[i - 1] else 0)
            if direction == 0:
                if d == 0:
                    break
                direction = d
            if d != direction:
                break
            streak += 1
        turnover = {
            "today": _clean(today, 1),
            "prev": _clean(prev, 1),
            "chg_yi": _clean(today - prev, 1),
            "chg_pct": _clean((today / prev - 1) * 100, 2) if prev else None,
            "ma5": _clean(ma5, 1),
            "ma20": _clean(ma20, 1),
            "ratio5": _clean(today / ma5, 2) if ma5 else None,
            "ratio20": _clean(today / ma20, 2) if ma20 else None,
            "rank20": _clean(sum(1 for v in amt[-20:] if v <= today) / 20.0, 2),
            "streak": streak,
            "streak_dir": "连续放大" if direction > 0 else ("连续萎缩" if direction < 0 else "持平"),
        }

    # 主要指数多周期表现与均线站位
    ma_breadth = {"ma20": 0, "ma60": 0, "ma120": 0, "ma250": 0, "bull_align": 0}
    multi: list[dict] = []
    for name, code, secid in INDEX_DEFS:
        d = raw.get(secid)
        if not d or len(d["close"]) < 61:
            continue
        c = d["close"]
        ma = {n: float(np.mean(c[-n:])) if len(c) >= n else None
              for n in (5, 20, 60, 120, 250)}

        def _r(n: int):
            return _clean((c[-1] / c[-1 - n] - 1.0) * 100, 2) if len(c) > n else None

        bias = {n: _clean((c[-1] / ma[n] - 1.0) * 100, 2) if ma[n] else None
                for n in (20, 60, 120, 250)}
        for n in (20, 60, 120, 250):
            if bias[n] is not None and bias[n] >= 0:
                ma_breadth[f"ma{n}"] += 1
        bull = bool(ma[5] and ma[20] and ma[60] and ma[120]
                    and c[-1] > ma[5] > ma[20] > ma[60] > ma[120])
        if bull:
            ma_breadth["bull_align"] += 1
        multi.append({
            "name": name, "code": code, "close": _clean(c[-1], 2),
            "ret1": _r(1), "ret5": _r(5), "ret20": _r(20), "ret60": _r(60),
            "dd60": _clean((c[-1] / max(c[-60:]) - 1.0) * 100, 2),
            "ma20_bias": bias[20], "ma60_bias": bias[60], "bull_align": bull,
        })
    ma_breadth["total"] = len(multi)

    # 上证波动与回撤
    vol: dict = {}
    if sh and len(sh["close"]) >= 61:
        c = np.array(sh["close"], dtype=float)
        daily_rets = c[-21:] / c[-22:-1] - 1.0
        vol = {
            "ann_vol20": _clean(float(np.std(daily_rets, ddof=1)) * np.sqrt(252) * 100, 1),
            "up_days20": int(np.sum(c[-20:] > c[-21:-1])),
            "dd20": _clean((c[-1] / np.max(c[-20:]) - 1.0) * 100, 2),
            "dd60": _clean((c[-1] / np.max(c[-60:]) - 1.0) * 100, 2),
        }

    # 指数分化（近 20 日最强 vs 最弱）
    spread: dict = {}
    if multi:
        srt = sorted(multi, key=lambda x: -(x["ret20"] if x["ret20"] is not None else -999))
        best, worst = srt[0], srt[-1]
        spread = {
            "best": best["name"], "best_ret20": best["ret20"],
            "worst": worst["name"], "worst_ret20": worst["ret20"],
            "gap_pct": _clean((best["ret20"] or 0) - (worst["ret20"] or 0), 2),
        }

    return {
        "turnover": turnover,
        "ma_breadth": ma_breadth,
        "volatility": vol,
        "spread": spread,
        "multi": multi,
        "period_days": n_days,
    }


def _build_market_judge(period: str, indices: list[dict], market: dict, kpi: dict) -> dict | None:
    """大盘研判：指数多周期趋势、均线站位、量能、结构与波动给出的条件化判断。"""
    multi = (market or {}).get("multi") or []
    if not indices or not multi:
        return None
    tv = market.get("turnover") or {}
    mb = market.get("ma_breadth") or {}
    vol = market.get("volatility") or {}
    sp = market.get("spread") or {}
    n = len(multi)

    def _avg(key: str):
        vals = [m[key] for m in multi if m.get(key) is not None]
        return sum(vals) / len(vals) if vals else None

    def _pos(key: str) -> int:
        return sum(1 for m in multi if (m.get(key) or 0) > 0)

    def _sp(v, digits: int = 2) -> str:
        return "—" if v is None else f"{float(v):+.{digits}f}%"

    def _cl(v) -> str:
        return "up" if (v is not None and v >= 0) else "down"

    def _amt(v) -> str:
        return "—" if v is None else f"{float(v):,.0f} 亿"

    r1, r5, r20, r60 = _avg("ret1"), _avg("ret5"), _avg("ret20"), _avg("ret60")
    p1, p5, p20, p60 = _pos("ret1"), _pos("ret5"), _pos("ret20"), _pos("ret60")
    a20, a60 = mb.get("ma20") or 0, mb.get("ma60") or 0
    a120, a250 = mb.get("ma120") or 0, mb.get("ma250") or 0
    bull = mb.get("bull_align") or 0
    a20r, a60r = a20 / n, a60 / n

    period_word = {"daily": "当日", "weekly": "近5日", "monthly": "近20日"}.get(period, "本周期")
    prets = [x["ret"] * 100 for x in indices if x.get("ret") is not None]
    pavg = sum(prets) / len(prets) if prets else None
    pup = sum(1 for v in prets if v > 0)
    ur, med = kpi.get("up_ratio"), kpi.get("median")

    # 趋势判定：均线站位 + 20 / 60 日方向；再用本周期指数均值与池内广度区分反弹 / 回踩
    pts_trend = sum([a20r >= 0.5, a60r >= 0.5, (r20 or 0) > 0, (r60 or 0) > 0])
    if pts_trend >= 3 and a20r >= 0.5:
        trend = "上行趋势"
    elif pts_trend <= 1 and a20r <= 0.5:
        trend = "趋势偏弱"
    else:
        trend = "震荡整理"
    short_up = bool(pavg is not None and pavg > 0 and (ur or 0) >= 0.5)
    short_dn = bool(pavg is not None and pavg < 0 and (ur or 0) < 0.5)
    if trend == "趋势偏弱":
        if short_up:
            regime, tone = "弱势反弹", "diverge"
        elif pavg is not None and pavg <= -1.0:
            regime, tone = "弱势下行", "weak"
        else:
            regime, tone = "弱势震荡", "weak"
    elif trend == "上行趋势":
        regime, tone = ("上行回踩", "diverge") if short_dn else ("上行趋势", "confirm")
    else:
        regime = "震荡偏强" if short_up else ("震荡偏弱" if short_dn else "震荡整理")
        tone = "diverge"

    seg = [
        f"{period_word} {n} 大指数 <b>{pup} 涨 / {n - pup} 跌</b>，平均 "
        f"<b class=\"{_cl(pavg)}\">{_sp(pavg)}</b>",
        f"均线站位 <b>{a20}/{n}</b> 站上 20 日线、<b>{a60}/{n}</b> 站上 60 日线"
        + (f"，近 20 日平均 <b class=\"{_cl(r20)}\">{_sp(r20)}</b>、近 60 日 "
           f"<b class=\"{_cl(r60)}\">{_sp(r60)}</b>" if r20 is not None and r60 is not None else ""),
    ]
    if tv.get("today") is not None:
        seg.append(f"两市成交 <b>{_amt(tv['today'])}</b>"
                   + (f"（较上日 {_sp(tv.get('chg_pct'))}，{tv.get('streak_dir', '')} {tv.get('streak', 0)} 日）"
                      if tv.get("chg_pct") is not None else "")
                   + (f"，为 20 日均量 <b>{float(tv['ratio20']):.2f}×</b>" if tv.get("ratio20") is not None else ""))
    if sp.get("gap_pct") is not None:
        seg.append(f"近 20 日最强 <b>{sp.get('best')}</b> <b class=\"{_cl(sp.get('best_ret20'))}\">{_sp(sp.get('best_ret20'))}</b>、"
                   f"最弱 <b>{sp.get('worst')}</b> <b class=\"{_cl(sp.get('worst_ret20'))}\">{_sp(sp.get('worst_ret20'))}</b>，"
                   f"首尾差 <b>{float(sp['gap_pct']):.1f}pct</b>")
    verdict = "；".join(seg) + f"。整体呈「<b>{regime}</b>」格局"
    if ur is not None and med is not None:
        verdict += (f"，全池 ETF 上涨占比 <b>{ur:.0%}</b>、中位 "
                    f"<b class=\"{_cl(med)}\">{_sp(med * 100)}</b>")
    verdict += "。"

    stats = [
        {"label": f"{period_word}均值", "value": _sp(pavg)},
        {"label": "20日线站位", "value": f"{a20}/{n}"},
        {"label": "量能/20日均", "value": f"{float(tv['ratio20']):.2f}×" if tv.get("ratio20") is not None else "—"},
        {"label": "20日分化", "value": f"{float(sp['gap_pct']):.1f}pp" if sp.get("gap_pct") is not None else "—"},
        {"label": "上证20日年化波动", "value": f"{float(vol['ann_vol20']):.1f}%" if vol.get("ann_vol20") is not None else "—"},
    ]

    pts = []
    # 1) 多周期趋势
    if r1 is not None and r20 is not None:
        if r1 > 0 and r20 < 0:
            k1, interp1 = "obs", "周期越短越强、越长越弱，属超跌修复，尚未确认趋势反转"
        elif r1 < 0 and r20 > 0:
            k1, interp1 = "obs", "中长期仍向上、短期回踩，关注回踩承接力度"
        elif r1 > 0 and r20 > 0:
            k1, interp1 = "drv", "短中期同向走强，趋势延续性较好"
        else:
            k1, interp1 = "rsk", "短中期同向走弱，下行压力仍在"
        pts.append({"kind": k1, "label": "趋势",
                    "text": (f"当日均 <b class=\"{_cl(r1)}\">{_sp(r1)}</b>（{p1}/{n} 涨）→ 近 5 日 "
                             f"<b class=\"{_cl(r5)}\">{_sp(r5)}</b>（{p5}/{n}）→ 近 20 日 "
                             f"<b class=\"{_cl(r20)}\">{_sp(r20)}</b>（{p20}/{n}）→ 近 60 日 "
                             f"<b class=\"{_cl(r60)}\">{_sp(r60)}</b>（{p60}/{n}）；{interp1}。")})

    # 2) 均线站位
    if a20r >= 0.75:
        k2, interp2 = "drv", "多数指数站上 20 日线，短期均线支撑有效"
    elif a20r <= 0.25:
        k2, interp2 = "rsk", "仅少数指数站上 20 日线，反弹需先收复该线才能确认转强"
    else:
        k2, interp2 = "obs", "多空夹杂，均线尚未形成一致方向"
    pts.append({"kind": k2, "label": "均线",
                "text": (f"站上 20 日线 <b>{a20}/{n}</b>、60 日线 <b>{a60}/{n}</b>、120 日线 "
                         f"<b>{a120}/{n}</b>、250 日线 <b>{a250}/{n}</b>；均线多头排列 <b>{bull}/{n}</b>。{interp2}。")})

    # 3) 量能
    if tv.get("today") is not None:
        ratio20 = tv.get("ratio20")
        ratio5 = tv.get("ratio5")
        if ratio20 is not None and float(ratio20) < 0.8:
            k3, interp3 = "rsk", "量能明显低于 20 日均量，反弹缺乏增量资金配合"
        elif ratio20 is not None and float(ratio20) > 1.2:
            k3, interp3 = "drv", "量能显著高于 20 日均量，增量资金活跃"
        elif ratio5 is not None and float(ratio5) >= 1 and (tv.get("chg_yi") or 0) > 0:
            k3, interp3 = "obs", "短线量能回升但仅在月均附近，持续性待观察"
        else:
            k3, interp3 = "obs", "量能处于月均附近，方向选择仍需放量确认"
        txt3 = (f"两市成交 <b>{_amt(tv['today'])}</b>"
                + (f"，较上日 <b class=\"{_cl(tv.get('chg_yi'))}\">{float(tv['chg_yi']):+,.0f} 亿</b>"
                   f"（{_sp(tv.get('chg_pct'))}）" if tv.get("chg_yi") is not None else "")
                + (f"，{tv.get('streak_dir', '')} {tv.get('streak', 0)} 日" if tv.get("streak") else "")
                + (f"；5 日均量 <b>{_amt(tv.get('ma5'))}</b>（{float(ratio5):.2f}×）" if ratio5 is not None else "")
                + (f"、20 日均量 <b>{_amt(tv.get('ma20'))}</b>（{float(ratio20):.2f}×）" if ratio20 is not None else "")
                + (f"，处近 20 日 <b>{float(tv['rank20']):.0%}</b> 分位" if tv.get("rank20") is not None else "")
                + f"。{interp3}。")
        pts.append({"kind": k3, "label": "量能", "text": txt3})

    # 4) 指数结构分化
    srt = sorted(multi, key=lambda x: -(x.get("ret20") if x.get("ret20") is not None else -999))
    if len(srt) >= 4:
        gap = sp.get("gap_pct")
        best2, worst2 = srt[:2], list(reversed(srt[-2:]))
        k4 = "rsk" if (gap is not None and float(gap) >= 8) else "obs"
        interp4 = "指数间分化显著，大小盘 / 成长价值剪刀差较大" if k4 == "rsk" else "指数间分化可控"
        txt4 = ("近 20 日 "
                + "、".join(f"<b>{x['name']}</b> <b class=\"{_cl(x.get('ret20'))}\">{_sp(x.get('ret20'))}</b>" for x in best2)
                + " 相对抗跌；"
                + "、".join(f"<b>{x['name']}</b> <b class=\"{_cl(x.get('ret20'))}\">{_sp(x.get('ret20'))}</b>" for x in worst2)
                + " 领跌"
                + (f"，首尾差 <b>{float(gap):.1f}pct</b>" if gap is not None else "")
                + f"；{interp4}。")
        dd = sorted(multi, key=lambda x: (x.get("dd60") if x.get("dd60") is not None else 0))[0]
        if dd.get("dd60") is not None:
            txt4 += f"距 60 日高回撤最深为 <b>{dd['name']} {float(dd['dd60']):.2f}%</b>。"
        pts.append({"kind": k4, "label": "结构", "text": txt4})

    # 5) 波动与池内广度交叉验证
    parts5, k5 = [], "obs"
    if vol.get("ann_vol20") is not None:
        parts5.append(f"上证 20 日年化波动 <b>{float(vol['ann_vol20']):.1f}%</b>、近 20 日 <b>{vol.get('up_days20', 0)}/20</b> 个上涨日、"
                      f"距 20 日高 <b class=\"{_cl(vol.get('dd20'))}\">{_sp(vol.get('dd20'))}</b>、距 60 日高 "
                      f"<b class=\"{_cl(vol.get('dd60'))}\">{_sp(vol.get('dd60'))}</b>")
        if vol.get("dd60") is not None and float(vol["dd60"]) <= -10:
            k5 = "rsk"
    if ur is not None and pavg is not None:
        if ur >= 0.65 and pavg <= 0:
            parts5.append(f"全池 ETF 上涨占比 <b>{ur:.0%}</b> 而指数收跌，存在指数弱、个股 / ETF 强的背离")
            k5 = "rsk"
        elif ur <= 0.35 and pavg >= 0:
            parts5.append(f"全池 ETF 上涨占比仅 <b>{ur:.0%}</b> 而指数收涨，权重护盘、赚钱效应偏弱")
            k5 = "rsk"
        elif (ur >= 0.65 and pavg > 0) or (ur <= 0.35 and pavg < 0):
            parts5.append(f"全池 ETF 上涨占比 <b>{ur:.0%}</b> 与指数方向一致，情绪与指数同步")
        else:
            parts5.append(f"全池 ETF 上涨占比 <b>{ur:.0%}</b>，与指数方向基本匹配")
    if parts5:
        pts.append({"kind": k5, "label": "风险", "text": "；".join(parts5) + "。"})

    ma20_amt, ma5_amt = tv.get("ma20"), tv.get("ma5")
    if tone == "confirm":
        watch = (f"趋势延续看量能与均线：成交维持在 20 日均量（约 <b>{_amt(ma20_amt)}</b>）上方、"
                 f"20 日线站位保持 <b>{max(4, (n * 3 + 3) // 4)}/{n}</b> 以上可继续偏多；"
                 f"若成交跌破 5 日均量（约 <b>{_amt(ma5_amt)}</b>）且 60 日线站位回落至 {n // 2}/{n} 以下，注意转为震荡。")
    elif regime == "弱势反弹":
        watch = (f"反弹确认看两点：两市成交能否连续站稳 20 日均量（约 <b>{_amt(ma20_amt)}</b>）且 20 日线站位回升至 "
                 f"<b>{max(3, n // 2)}/{n}</b> 以上；若成交退回 5 日均量（约 <b>{_amt(ma5_amt)}</b>）下方、"
                 f"指数在 20 日线附近再度受阻，则弱势格局未改，维持防守。")
    elif tone == "weak":
        watch = (f"弱势格局先看止跌：成交需止跌回升至 20 日均量（约 <b>{_amt(ma20_amt)}</b>）以上并伴随 20 日线站位回到 "
                 f"<b>{max(3, n // 2)}/{n}</b> 以上；若成交继续萎缩或 20 日线站位降至 0–1/{n}，则下行趋势延续。")
    else:
        watch = (f"震荡市以量价配合定方向：放量站上 20 日均量（约 <b>{_amt(ma20_amt)}</b>）且 20 日线站位升至 "
                 f"<b>{max(4, (n * 3 + 3) // 4)}/{n}</b> 以上偏多；缩量至 5 日均量（约 <b>{_amt(ma5_amt)}</b>）下方且"
                 f"站位降至 {max(1, n // 4)}/{n} 以下偏空。")

    return {
        "tone": tone, "regime": regime, "verdict": verdict,
        "stats": stats, "points": pts, "watch": watch,
    }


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
    if refresh:
        with _IDX_LOCK:
            _IDX_CACHE.pop("raw", None)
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
    market = _build_market(n_days, indices)
    market_judge = _build_market_judge(period, indices, market, kpi)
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

    _flow_sorted = sorted(flow_rows, key=lambda x: -x["flow_main"])
    flow_top_in = [{"code": r["code"], "name": r["name"], "group": r["group"],
                    "main_yi": _clean(r["flow_main"] / 1e8, 2), "ret": r["ret"]}
                   for r in _flow_sorted[:8]]
    flow_top_out = [{"code": r["code"], "name": r["name"], "group": r["group"],
                     "main_yi": _clean(r["flow_main"] / 1e8, 2), "ret": r["ret"]}
                    for r in reversed(_flow_sorted[-8:])]
    flows_report = {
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
    }
    insight = _build_insight(label, kpi, group_stats, valid, n_days, indices,
                             flow_by_group=_flow_by_group, main_label=main_label,
                             flows=flows_report)
    heat_judge = _build_heat_judge(label, main_label, tiles, valid, kpi,
                                   group_stats, flows_report)
    rotation = _build_rotation(period, n_days, label, kpi, group_stats, valid,
                               indices, style, flows_report)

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
        "market": market,
        "market_source": _indices_source(),
        "market_judge": market_judge,
        "turnover_total_yi": _clean(turnover_total, 1) if turnover_total else None,
        "style": style,
        "flows": flows_report,
        "kpi": kpi,
        "groups": group_stats,
        "tiles": tiles,
        "heat_judge": heat_judge,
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
        "rotation": rotation,
    }

    with _CACHE_LOCK:
        _REPORT_CACHE[period] = (time.time(), report)
    return report


def _build_insight(label, kpi, group_stats, valid, n_days, indices=None,
                   flow_by_group=None, main_label=None, flows=None) -> dict:
    """主线概括、结构化明细与主线研判（供主线区块使用）。"""
    pct = lambda v: "—" if v is None else f"{float(v) * 100:+.2f}%"  # noqa: E731
    _b = lambda v: f'<b class="{"up" if v >= 0 else "down"}">{v:+.2f} 亿</b>'  # noqa: E731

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
        _fg_sorted = sorted([fg for fg in (flow_by_group or {}).values()
                             if fg.get("main_yi") is not None], key=lambda x: -x["main_yi"])
        _flow_rank = {fg["group"]: i + 1 for i, fg in enumerate(_fg_sorted)}
        _pool_flow = (flows or {}).get("pool_main_yi")
        _degraded = bool((flows or {}).get("degraded"))
        _scope = "全单净流入快照" if _degraded else "超大单+大单"

        def _pack(gstat: dict) -> dict:
            items = by_group.get(gstat["group"], [])
            rets_i = [r["ret"] for r in items]
            amt = sum(r.get(amount_key) or 0 for r in items)
            amt20 = sum(r.get("amount_20d") or 0 for r in items)
            top = sorted(items, key=lambda x: -x["ret"])[:3]
            spread = _clean(max(rets_i) - min(rets_i), 4) if rets_i else None
            vr = _clean(amt / amt20, 2) if (n_days == 1 and amt20) else None
            f = (flow_by_group or {}).get(gstat["group"], {}).get("main_yi")
            rk = _flow_rank.get(gstat["group"])
            win = gstat["up"] / gstat["count"] if gstat["count"] else 0
            med = gstat["median"]
            notes = []
            if f is not None:
                if med is not None and med > 0 and f > 0 and rk and rk <= 3:
                    notes.append("价量资金同向")
                elif med is not None and med > 0 and f <= 0:
                    notes.append("价强资金背离")
                elif med is not None and med < 0 and f > 0:
                    notes.append("跌势获资金承接")
                elif med is not None and med < 0 and f < 0:
                    notes.append("价跌资金撤离")
                elif f > 0:
                    notes.append("资金温和承接")
            if vr is not None and vr < 0.9:
                notes.append("缩量推进" if (med or 0) > 0 else "缩量整理")
            elif vr is not None and vr >= 1.15:
                notes.append("显著放量")
            if spread is not None and spread >= 0.05:
                notes.append("组内分化大")
            elif win >= 0.85 and gstat["count"] >= 3:
                notes.append("板块内普涨")
            return {
                "group": gstat["group"],
                "median": gstat["median"],
                "mean": gstat["mean"],
                "up": gstat["up"],
                "down": gstat["down"],
                "count": gstat["count"],
                "spread": spread,
                "new_high": sum(1 for r in items if r.get("new_high")),
                "amount_share": _clean(amt / total_amt, 4) if total_amt else None,
                "volume_ratio": vr,
                "flow_main_yi": f,
                "flow_rank": rk,
                "note": " · ".join(notes[:2]) if notes else None,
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
        gap = None
        structure_parts = []
        if len(all_rets) >= 10:
            p10, p90 = all_rets[int(len(all_rets) * 0.10)], all_rets[int(len(all_rets) * 0.90) - 1]
            gap = (p90 - p10) * 100
            structure_parts.append(
                f"全池收益从 10 分位 {pct(p10)} 到 90 分位 {pct(p90)}，"
                f"极差 {gap:.1f} 个百分点"
                + ("（分化显著，结构重于指数）" if gap >= 5 else "（分化有限）"))
        if sh_ret is not None:
            structure_parts.append(
                f"{outperform}/{len(group_stats)} 个板块中位收益跑赢上证指数（{pct(sh_ret)}）")
        nh_by_group = sorted(((gs["group"],
                               sum(1 for r in by_group.get(gs["group"], []) if r.get("new_high")))
                              for gs in group_stats), key=lambda x: -x[1])
        if kpi["new_high"] and nh_by_group and nh_by_group[0][1]:
            structure_parts.append(
                f"创新高 {kpi['new_high']} 只主要集中于 {nh_by_group[0][0]}（{nh_by_group[0][1]} 只）")
        if _fg_sorted:
            structure_parts.append(
                f"{main_label}主力资金：{_fg_sorted[0]['group']}净流入 {_fg_sorted[0]['main_yi']:+.2f} 亿居首，"
                f"{_fg_sorted[-1]['group']} {_fg_sorted[-1]['main_yi']:+.2f} 亿垫底")
        detail["structure"] = "；".join(structure_parts) + "。" if structure_parts else None

        # 主线研判：收益 × 资金 × 广度 × 量能
        li = detail["leaders"][0]
        lag_i = detail["laggards"][0]
        lf, lrk = li["flow_main_yi"], li["flow_rank"]
        win = li["up"] / li["count"] if li["count"] else None
        spread = li["spread"]
        vr = li["volume_ratio"]
        if lf is None:
            tone, conf = "watch", "资金待验证"
        elif lf <= 0:
            tone, conf = "diverge", "价强资金背离"
        elif lrk and lrk <= 3:
            tone, conf = "confirm", "价量资金共振"
        else:
            tone, conf = "watch", "资金同向但分散"

        flow_clause = (f"{main_label}主力（{_scope}）{_b(lf)}"
                       + (f"、居板块第 {lrk}/{len(_fg_sorted)} 位" if lrk else "")
                       if lf is not None else f"{main_label}主力资金暂无覆盖")
        tail_clause = (f"垫底 <b>{laggard['group']}</b>（{pct(laggard['median'])}），"
                       f"首尾中位差 {(g['median'] - laggard['median']) * 100:.1f} 个百分点。"
                       if laggard is not g and g["median"] is not None and laggard["median"] is not None else "")
        verdict = (f"{label}主线指向 <b>{g['group']}</b>（中位 {pct(g['median'])}，"
                   f"{li['up']}/{li['count']} 只上涨），{flow_clause}，判定为「<b>{conf}</b>」。"
                   + tail_clause)

        pts = []
        if lf is None:
            pts.append(["rsk", "资金覆盖", f"资金覆盖不足，当前仅能依据区间收益与板块广度判断主线，需等待资金数据恢复后再做确认。"])
        elif lf <= 0:
            pts.append(["rsk", "价量背离", f"领涨板块中位收益 {pct(g['median'])} 居首，但{main_label}主力净流出 "
                                          f"<b>{abs(lf):.2f} 亿</b>，上涨更多由价差与情绪驱动，缺乏增量资金背书，追高需谨慎。"])
        elif lrk and lrk <= 3:
            share = (f"，占全池主力净流入 {lf / _pool_flow:.1%}"
                     if _pool_flow and _pool_flow > 0 and lf > 0 else "")
            pts.append(["drv", "资金共振", f"领涨板块资金同步居于前列（第 {lrk} 位{share}），价格与增量资金形成同向共振，"
                                          f"主线确认度较高。"])
        else:
            pts.append(["obs", "资金分散", f"资金方向同向但仅列第 {lrk or '—'} 位，增量资金尚未向单一板块集中，"
                                          f"主线仍处于扩散与轮动阶段，宜均衡参与而非押注单一方向。"])

        if win is not None:
            pts.append(["obs", "板块广度", f"{li['up']} 涨 {li['down']} 跌（胜率 {win:.0%}），"
                                          + (f"组内首尾极差 {spread * 100:.1f} 个百分点，"
                                             + ("内部分化明显，应精选核心标的、回避高位补涨" if spread >= 0.05
                                                else "组内一致性较好，板块效应相对扎实")
                                             if spread is not None else "")
                                          + (f"；当日量能 {vr:.2f} 倍（20 日均额，"
                                             + ("放量确认" if vr >= 1.1 else "缩量推进，持续性待验证" if vr < 0.9 else "量能平稳")
                                             + "）" if vr is not None else "") + "。"])
        if gap is not None:
            pts.append(["obs", "市场扩散", f"{outperform}/{len(group_stats)} 个板块中位收益跑赢上证"
                                          f"（{pct(sh_ret)}），全池 10→90 分位极差 {gap:.1f} 个百分点，"
                                          + ("赚钱效应集中在少数主线，结构重于指数" if gap >= 5
                                             else "板块间分化温和，主线优势不突出") + "。"])
        if li.get("amount_share") is not None:
            pts.append(["obs", "成交高度", f"领涨板块占观察池成交额 {li['amount_share']:.1%}，"
                                          f"创新高 {li['new_high']} 只；对照弱势方向 <b>{lag_i['group']}</b>"
                                          f"（{pct(lag_i['median'])}，{_b(lag_i['flow_main_yi']) if lag_i['flow_main_yi'] is not None else '资金暂无覆盖'}），"
                                          f"关注强势方向的资金是否向次级板块外溢。"])
        if _degraded:
            pts.append(["rsk", "口径提示", f"多日资金源暂不可用，{main_label}资金为当日全单净流入快照，"
                                          f"与{label}收益周期不完全一致，请结合价格与广度交叉验证。"])

        if lf is not None and lf <= 0:
            watch = (f"若 <b>{g['group']}</b> {main_label}主力净流出继续扩大、"
                     f"板块胜率跌破 50% 且中位收益跌出板块前 3，则价强资金背离确认，需下调关注；"
                     f"若主力转为净流入并进入板块资金前 3，可上修为主线候选。")
        else:
            watch = (f"若 <b>{g['group']}</b> {main_label}主力净流入转负、板块胜率跌破 50% "
                     f"且中位收益跌出板块前 3，则主线判定失效；若资金排名升至首位且组内首尾极差收窄至 "
                     f"3 个百分点以内，可上调为主线核心。")
        detail["judge"] = {
            "tone": tone, "conf": conf, "verdict": verdict,
            "points": [{"kind": k, "label": lb, "text": t} for k, lb, t in pts], "watch": watch,
        }
    else:
        mainline = "区间内无可比收益数据。"
        detail["judge"] = None

    return {"mainline": mainline, "detail": detail}


def _build_heat_judge(label, main_label, tiles, valid, kpi, group_stats, flows) -> dict:
    """热力网格研判：涨跌分布、头部/尾部集中度与价格-资金一致性。"""
    pct = lambda v: "—" if v is None else f"{float(v) * 100:+.2f}%"  # noqa: E731
    _b = lambda v: f'<b class="{"up" if v >= 0 else "down"}">{v:+.2f} 亿</b>'  # noqa: E731

    if not valid:
        return None
    flows = flows or {}
    _degraded = bool(flows.get("degraded"))
    _scope = "全单净流入快照" if _degraded else "超大单+大单"
    n = len(valid)
    up, down = kpi["up"], kpi["down"]
    ur = up / n if n else 0
    rets = sorted(r["ret"] for r in valid)
    med = kpi["median"]
    gap = ((rets[int(n * 0.90) - 1] - rets[int(n * 0.10)]) * 100) if n >= 10 else None
    big_up = sum(1 for v in rets if v >= 0.03)
    big_dn = sum(1 for v in rets if v <= -0.03)
    max_abs = max(0.02, min(0.10, abs(tiles[0]["ret"] or 0), abs(tiles[-1]["ret"] or 0)))
    capped_up = sum(1 for t in tiles if (t["ret"] or 0) >= max_abs)
    capped_dn = sum(1 for t in tiles if (t["ret"] or 0) <= -max_abs)

    top8, bot8 = tiles[:8], list(reversed(tiles[-8:]))

    def _grp_count(arr):
        cnt: dict[str, int] = {}
        for t in arr:
            cnt[t["group"]] = cnt.get(t["group"], 0) + 1
        top = sorted(cnt.items(), key=lambda x: -x[1])
        return top[0] if top else ("—", 0)

    t_grp, t_cnt = _grp_count(top8)
    b_grp, b_cnt = _grp_count(bot8)

    flow_tiles = [t for t in tiles if t.get("flow_yi") is not None]
    align_up = [t for t in flow_tiles if t["ret"] > 0 and t["flow_yi"] > 0]
    diverge_up = [t for t in flow_tiles if t["ret"] > 0 and t["flow_yi"] < 0]
    diverge_dn = [t for t in flow_tiles if t["ret"] < 0 and t["flow_yi"] > 0]
    flow_up = sum(1 for t in flow_tiles if t["ret"] > 0)
    align_ratio = (len(align_up) / flow_up) if flow_up else None

    if ur >= 0.65:
        regime, tone = "普涨扩散", "confirm"
    elif ur <= 0.35:
        regime, tone = "普跌调整", "weak"
    else:
        regime, tone = "结构分化", "diverge"

    same_grp = (t_grp == b_grp and t_grp != "—")
    verdict = (f"{label}全池 {n} 只 ETF <b>{up} 涨 / {down} 跌</b>（上涨占比 {ur:.0%}，"
               f"中位 {pct(med)}），呈「{regime}」格局；涨幅头部集中于 <b>{t_grp}</b>"
               f"（{t_cnt}/8 只），跌幅尾部集中于 <b>{b_grp}</b>（{b_cnt}/8 只）"
               + ("，两端同属该板块，板块内部剧烈分化" if same_grp else "，强弱两端分属不同方向") + "。")

    stats = [
        {"label": "上涨占比", "value": f"{ur:.0%}（{up}/{n}）"},
        {"label": "10→90 分位差", "value": f"{gap:.1f}pp" if gap is not None else "—"},
        {"label": "价涨资金同向率", "value": f"{align_ratio:.0%}" if align_ratio is not None else "—"},
        {"label": "年线上方占比", "value": f"{kpi['above_ma260'] / kpi['valid']:.0%}" if kpi.get("valid") else "—"},
    ]

    pts = []
    pts.append(["obs", "分布极值", f"涨幅 ≥3% 共 <b>{big_up}</b> 只、跌幅 ≥3% 共 <b>{big_dn}</b> 只；"
                                  f"最强 {kpi['best']['name']} <b>{pct(kpi['best']['ret'])}</b>、"
                                  f"最弱 {kpi['worst']['name']} <b>{pct(kpi['worst']['ret'])}</b>"
                                  + (f"，首尾差 {(kpi['best']['ret'] - kpi['worst']['ret']) * 100:.1f} 个百分点"
                                     if kpi.get("best") and kpi.get("worst") else "") + "。"])
    if flow_tiles:
        du = sorted(diverge_up, key=lambda x: x["flow_yi"])[:2]
        dd = sorted(diverge_dn, key=lambda x: -x["flow_yi"])[:2]
        pts.append(["drv" if align_ratio is not None and align_ratio >= 0.6 else "obs", "资金同向",
                    f"上涨且有资金覆盖的 {flow_up} 只中，"
                    + (f"<b>{len(align_up)} 只（{align_ratio:.0%}）</b> 同步获{main_label}主力净流入"
                       if align_ratio is not None else "暂无同向样本") + "。"])
        if diverge_up or diverge_dn:
            seg = []
            if diverge_up:
                seg.append(f"「涨但主力流出」{len(diverge_up)} 只，以 "
                           + "、".join(f"{t['name']}（{_b(t['flow_yi'])}）" for t in du) + " 为代表，需防冲高回落")
            if diverge_dn:
                seg.append(f"「跌但主力流入」{len(diverge_dn)} 只，以 "
                           + "、".join(f"{t['name']}（{_b(t['flow_yi'])}）" for t in dd) + " 为代表，存在低位承接")
            pts.append(["rsk" if len(diverge_up) > len(align_up) else "obs", "资金背离", "；".join(seg) + "。"])
    else:
        pts.append(["rsk", "资金覆盖", f"{main_label}主力资金暂无覆盖，热力分布仅反映价格涨跌，无法校验资金承接。"])

    seg2 = [f"满色阶 ≈ {max_abs * 100:.1f}%，"
            + (f"涨幅封顶 {capped_up} 只、跌幅封顶 {capped_dn} 只，两端强度被截断" if (capped_up or capped_dn)
               else "两端均未触及封顶，色阶可完整区分强弱")]
    if kpi.get("valid"):
        seg2.append(f"年线上方 {kpi['above_ma260']}/{kpi['valid']}（{kpi['above_ma260'] / kpi['valid']:.0%}）、"
                    f"创新高 {kpi['new_high']} / 新低 {kpi['new_low']}")
    pts.append(["obs", "色阶位置", "；".join(seg2) + "。"])
    if _degraded:
        pts.append(["rsk", "口径提示", f"{main_label}资金为当日全单净流入快照，与{label}收益周期不完全一致，"
                                      f"资金背离统计仅供参考。"])

    if ur < 0.4:
        watch = (f"当前上涨占比已低于 40%，若跌幅尾部持续扩散且「跌但主力流入」收窄，"
                 f"则维持防守；若上涨占比回升至 50% 以上、<b>{t_grp}</b> 头部效应重现且"
                 f"价涨资金同向率抬升，可确认修复启动。")
    elif ur >= 0.65:
        watch = (f"若上涨占比跌破 50%、涨幅头部由 <b>{t_grp}</b> 切换至低位防守板块且"
                 f"「涨但主力流出」扩大，则普涨结构转弱；反之维持 60% 以上且资金同向率抬升，"
                 f"可确认赚钱效应向全池扩散。")
    else:
        watch = (f"若上涨占比跌破 40%、涨幅头部由 <b>{t_grp}</b> 切换至低位防守板块且"
                 f"「涨但主力流出」持续扩大，则当前热力结构转弱；反之若上涨占比升破 60% 且"
                 f"价涨资金同向率抬升，可确认赚钱效应向全池扩散。")
    return {
        "tone": tone, "regime": regime, "verdict": verdict,
        "stats": stats, "points": [{"kind": k, "label": lb, "text": t} for k, lb, t in pts],
        "watch": watch, "degraded": _degraded,
    }


_VALUE_KW = ("银行", "红利", "价值", "国企", "电力", "煤炭", "运营商", "保险", "交运", "公用")
_GROWTH_KW = ("科技", "半导体", "芯片", "AI", "人工智能", "成长", "新能源", "医药",
              "创新药", "计算机", "软件", "通信", "电子", "军工", "机器人", "电池", "光伏")


def _build_rotation(period: str, n_days: int, label: str, kpi: dict,
                    group_stats: list[dict], valid: list[dict], indices: list[dict],
                    style: dict, flows: dict) -> dict:
    """轮动研判：区间收益 × 主力资金 × 风格象限交叉统计的条件化配置排序。"""

    def _cls(v):
        return "up" if (v is not None and v >= 0) else "down"

    def _fp(v):
        return "—" if v is None else f"{float(v) * 100:+.2f}%"

    def _sp(v):
        return "—" if v is None else f"{float(v):+.2f}%"

    def _yi(v):
        return "—" if v is None else f"{float(v):+.2f} 亿"

    def _b(cls, txt):
        return f'<b class="{cls}">{txt}</b>'

    def _pct_b(v):
        return _b(_cls(v), _fp(v))

    def _yi_b(v):
        return _b(_cls(v), _yi(v))

    def _tag(kind, text):
        return {"kind": kind, "text": text}

    flows = flows or {}
    style = style or {}
    main_label = flows.get("main_label") or "今日"
    sub_label = flows.get("sub_label")
    flow_scope = "全单净流入" if flows.get("source") == "sina" else "超大单+大单"
    pool_main = flows.get("pool_main_yi")
    fg_by_group = {fg["group"]: fg for fg in flows.get("groups", [])}
    vg = style.get("val_growth") or {}
    ls = style.get("large_small") or {}
    quad = style.get("quad") or []
    rs = (style.get("curve") or {}).get("rs") or []
    rs_delta = (_clean(rs[-1] - rs[0], 2)
                if len(rs) >= 2 and rs[0] is not None and rs[-1] is not None else None)

    # 板块结构化指标（收益质量 / 量能 / 广度 / 资金）
    by_group: dict[str, list[dict]] = {}
    for r in valid:
        by_group.setdefault(r["group"], []).append(r)
    amount_key = "amount_today" if n_days == 1 else "amount_20d"
    total_amt = sum(r.get(amount_key) or 0 for r in valid)
    ginfo: dict[str, dict] = {}
    for gs in group_stats:
        items = by_group.get(gs["group"], [])
        rets = [r["ret"] for r in items]
        amt = sum(r.get(amount_key) or 0 for r in items)
        amt20 = sum(r.get("amount_20d") or 0 for r in items)
        fg = fg_by_group.get(gs["group"], {})
        srt = sorted(items, key=lambda x: -x["ret"])
        above = sum(1 for r in items if r.get("bias") is not None and r["bias"] >= 0)
        ginfo[gs["group"]] = {
            "group": gs["group"], "count": len(items), "up": gs["up"], "down": gs["down"],
            "median": gs["median"], "mean": gs["mean"],
            "spread": (max(rets) - min(rets)) if rets else None,
            "new_high": sum(1 for r in items if r.get("new_high")),
            "new_low": sum(1 for r in items if r.get("new_low")),
            "amount_share": (amt / total_amt) if total_amt else None,
            "volume_ratio": (amt / amt20) if (n_days == 1 and amt20) else None,
            "above_ratio": (above / len(items)) if items else None,
            "flow_main_yi": fg.get("main_yi"), "flow_sub_yi": fg.get("sub_yi"),
            "top2": srt[:2], "bottom2": list(reversed(srt[-2:])) if srt else [],
        }
    flow_ranked = sorted([g for g in ginfo.values() if g["flow_main_yi"] is not None],
                         key=lambda x: -x["flow_main_yi"])
    flow_rank = {g["group"]: i + 1 for i, g in enumerate(flow_ranked)}
    ret_rank = {g["group"]: i + 1 for i, g in enumerate(group_stats)}

    def _g_stats(g):
        win = f"（胜率 {g['up'] / g['count']:.0%}）" if g["count"] else ""
        seg = [f"中位 {_pct_b(g['median'])}、均值 {_pct_b(g['mean'])}，{g['up']} 涨 {g['down']} 跌{win}"]
        if g["spread"] is not None:
            seg.append(f"组内首尾极差 {g['spread'] * 100:.1f} 个百分点")
        if g["amount_share"] is not None:
            seg.append(f"占观察池成交额 {g['amount_share']:.1%}")
        if g["volume_ratio"] is not None:
            seg.append(f"当日量能 {g['volume_ratio']:.2f} 倍（20 日均额基准）")
        if g["new_high"] or g["new_low"]:
            seg.append(f"创新高 {g['new_high']} 只 / 创新低 {g['new_low']} 只")
        if g["above_ratio"] is not None:
            seg.append(f"年线上方占比 {g['above_ratio']:.0%}")
        return "；".join(seg) + "。"

    def _g_leaders(g):
        return "、".join(f"{r['name']} {_pct_b(r['ret'])}" for r in g["top2"])

    def _g_laggards(g):
        return "、".join(f"{r['name']} {_pct_b(r['ret'])}" for r in g["bottom2"])

    def _g_flow(g):
        f = g["flow_main_yi"]
        if f is None:
            return f"{main_label}主力资金暂无覆盖。"
        rk = flow_rank.get(g["group"])
        s = (f"{main_label}主力{flow_scope} {_yi_b(f)}"
             + (f"，居 {len(flow_ranked)} 个板块第 {rk} 位" if rk else ""))
        if sub_label and g["flow_sub_yi"] is not None:
            s += f"；{sub_label} {_yi_b(g['flow_sub_yi'])}"
        if f > 0 and pool_main and pool_main > 0:
            s += f"，占全池净流入 {f / pool_main:.1%}"
        elif f < 0 and pool_main and pool_main < 0:
            s += f"，占全池净流出 {f / pool_main:.1%}"
        return s + "。"

    # 候选：领涨主线 / 资金先行或次级轮动 / 弱势或资金撤离
    lead = ginfo[group_stats[0]["group"]] if group_stats else None
    alt = next((g for g in flow_ranked if g["group"] != (lead or {}).get("group")), None)
    if alt is None and len(group_stats) > 1:
        alt = ginfo[group_stats[1]["group"]]
    chosen = {(lead or {}).get("group"), (alt or {}).get("group")}
    weak = next((ginfo[gs["group"]] for gs in reversed(group_stats)
                 if gs["group"] not in chosen), None)
    if weak is None and flow_ranked:
        weak = next((g for g in reversed(flow_ranked) if g["group"] not in chosen), None)

    # 市场状态判定
    all_rets = sorted(r["ret"] for r in valid)
    p10 = all_rets[int(len(all_rets) * 0.10)] if len(all_rets) >= 10 else None
    p90 = all_rets[int(len(all_rets) * 0.90) - 1] if len(all_rets) >= 10 else None
    spread_all = (p90 - p10) if (p10 is not None and p90 is not None) else None
    above_ratio = (kpi["above_ma260"] / kpi["valid"]) if kpi.get("valid") else None
    up_ratio = kpi.get("up_ratio")
    turnover = sum(ix.get("amount_yi") or 0 for ix in indices
                   if ix["name"] in ("上证指数", "深证成指")) or None

    style_bits = []
    for d, a_lbl, b_lbl in ((vg.get("main_diff"), "价值", "成长"),
                            (ls.get("main_diff"), "大盘", "小盘")):
        if d is None:
            continue
        if abs(d) < 0.2:
            style_bits.append(f"{a_lbl}/{b_lbl}均衡")
        else:
            style_bits.append(f"{a_lbl}占优" if d > 0 else f"{b_lbl}占优")
    if up_ratio is None:
        tone, state_word, rating = "n", "样本不足", "中性"
    elif up_ratio >= 0.65:
        tone, state_word, rating = "ow", "普涨 / 风险偏好回升", "偏强"
    elif up_ratio <= 0.35:
        tone, state_word, rating = "uw", "普跌 / 防御占优", "偏弱"
    else:
        tone, state_word, rating = "n", "结构分化 / 精选主线", "中性"
    state_title = state_word + (" · " + " / ".join(style_bits) if style_bits else "")

    state_parts = []
    if up_ratio is not None:
        state_parts.append(
            f"{label}观察池 {kpi['up']} 涨 / {kpi['down']} 跌 / {kpi['flat']} 平，"
            f"上涨占比 {_b(_cls(up_ratio - 0.5), f'{up_ratio:.0%}')}，"
            f"平均 {_pct_b(kpi.get('mean'))}、中位 {_pct_b(kpi.get('median'))}")
    else:
        state_parts.append("本期可比标的不足，广度与收益分布暂无法评估")
    if spread_all is not None:
        state_parts.append(
            f"全池收益 10→90 分位为 {_fp(p10)} 至 {_fp(p90)}，极差 {spread_all * 100:.1f} 个百分点"
            + ("（分化显著，结构配置优先于指数择时）" if spread_all >= 0.05 else "（分化有限，指数方向权重更高）"))
    state_parts.append(
        f"创新高 <b>{kpi['new_high']}</b> 只 / 创新低 <b>{kpi['new_low']}</b> 只，"
        f"年线上方 {kpi['above_ma260']}/{kpi['valid']}"
        + (f"（{above_ratio:.0%}）" if above_ratio is not None else "")
        + f"，距年线中位偏离 {_pct_b(kpi.get('bias_median'))}")
    if turnover:
        state_parts.append(f"两市合计成交额 {turnover:,.0f} 亿")
    if pool_main is not None:
        state_parts.append(
            f"{main_label}全池主力净流入 {_yi_b(pool_main)}（{flow_scope}口径，{flows.get('matched', 0)} 只覆盖）")
    state_body = "；".join(state_parts) + "。"

    watch_parts = []
    if group_stats:
        lag = ginfo[group_stats[-1]["group"]]
        watch_parts.append(f"垫底板块 <b>{lag['group']}</b> 中位 {_pct_b(lag['median'])}"
                           + (f"、{main_label}主力 {_yi_b(lag['flow_main_yi'])}"
                              if lag["flow_main_yi"] is not None else ""))
    if flow_ranked and flow_ranked[-1]["flow_main_yi"] is not None and flow_ranked[-1]["flow_main_yi"] < 0:
        wf = flow_ranked[-1]
        watch_parts.append(f"资金流出首位 <b>{wf['group']}</b> {_yi_b(wf['flow_main_yi'])}")
    if above_ratio is not None and above_ratio < 0.5:
        watch_parts.append(f"年线下方标的占比 {1 - above_ratio:.0%}，趋势修复尚未完成")
    if up_ratio is not None and pool_main is not None and up_ratio >= 0.6 and pool_main < 0:
        watch_parts.append("上涨广度与主力资金背离，需防冲高回落")
    if kpi.get("new_low", 0) >= 10:
        watch_parts.append(f"创新低 {kpi['new_low']} 只，弱势尾部仍未出清")
    watch = "；".join(watch_parts) + "。" if watch_parts else "暂无显著结构风险信号。"

    # 风格 × 板块交叉验证
    quad_txt = " &gt; ".join(
        f"{q['name']} {_b(_cls(q['ret']), _sp(q['ret']))}" for q in quad) if quad else "数据不足"
    cross_parts = []
    if quad:
        cross_parts.append(f"国证四风格当期强弱：{quad_txt}，最强象限为 <b>{quad[0]['name']}</b>。")
    for bd, lbl in ((vg, "价值/成长"), (ls, "大盘/小盘")):
        if bd.get("main_diff") is None:
            continue
        mid = bd.get("mid_diff")
        txt = (f"{lbl}当期 {_b(_cls(bd['main_diff']), f'{bd['main_diff']:+.2f} pct')}"
               + (f"（{bd['a_main']:+.2f}% vs {bd['b_main']:+.2f}%）"
                  if bd.get("a_main") is not None and bd.get("b_main") is not None else "")
               + f"；中期 {bd.get('mid_days', 120)} 日 "
               + (_b(_cls(mid), f"{mid:+.2f} pct") if mid is not None else "—")
               + (f"，{bd['mid_tone']}" if bd.get("mid_tone") else ""))
        if "反转" in (bd.get("cur_tone") or ""):
            txt += "，<b>出现阶段性反转</b>"
        cross_parts.append(txt + "。")
    if rs_delta is not None:
        cross_parts.append(
            f"大盘价值/小盘成长 RS 由 {rs[0]:.2f} 变动至 {rs[-1]:.2f}"
            f"（{_b(_cls(rs_delta), f'{rs_delta:+.2f}')}），"
            + ("价值端相对强度抬升" if rs_delta > 0 else "成长端相对强度抬升") + "。")
    if lead and vg.get("main_diff") is not None:
        g = lead["group"]
        is_val = any(k in g for k in _VALUE_KW)
        is_gro = any(k in g for k in _GROWTH_KW)
        if is_val or is_gro:
            aligned = (is_val and vg["main_diff"] > 0) or (is_gro and vg["main_diff"] < 0)
            cross_parts.append(
                f"领涨板块 <b>{g}</b> 与当期{'价值' if is_val else '成长'}风格"
                + ("<b>同向共振</b>，风格确认度较高。"
                   if aligned else "<b>方向背离</b>，更依赖板块自身资金与广度，需防风格回摆。"))
        else:
            cross_parts.append(
                f"领涨板块 <b>{g}</b> 属宽基/主题型分组，与价值—成长风格并非线性对应，"
                "以组内资金与广度确认优先级。")
    style_check = "".join(cross_parts)

    # 配置排序卡：超配 / 标配 / 低配
    views: list[dict] = []
    if lead:
        f = lead["flow_main_yi"]
        rk = flow_rank.get(lead["group"])
        resonance = f is not None and f > 0 and (rk is not None and rk <= 3)
        title = f"① {lead['group']} · {'动量资金共振' if resonance else '领涨主线'}"
        body = [f"<b>{lead['group']}</b> 为当期收益龙头：{_g_stats(lead)}"
                f"代表标的 {_g_leaders(lead)}。"]
        if f is not None:
            body.append(f"资金面：{_g_flow(lead)}")
        if resonance:
            body.append("量价资金同向，主线确认度较高。")
        elif f is None:
            body.append("主力资金数据暂缺，价格领涨的持续性仍待资金面验证。")
        elif f <= 0:
            body.append("价格领先但主力资金未同步跟进，属价差驱动，持续性需资金验证。")
        else:
            body.append("收益居首但资金排名靠后，需观察后续增量承接。")
        risk = []
        if lead["spread"] is not None and lead["spread"] >= 0.05:
            risk.append(f"组内首尾分化 {lead['spread'] * 100:.1f} 个百分点，回避高位补涨、优选核心标的")
        if lead["volume_ratio"] is not None and lead["volume_ratio"] < 0.95:
            risk.append(f"当日量能 {lead['volume_ratio']:.2f} 倍，缩量推进持续性待验证")
        if f is not None and f <= 0:
            risk.append(f"{main_label}主力净流出 {_yi(f)}，涨势缺乏资金背书")
        if not risk:
            risk.append("短期涨幅与资金集中度偏高，以回踩分批而非追高执行")
        body.append("克制边界：" + "；".join(risk) + "。")
        tags = [_tag("drv", f"收益 · 中位 {_fp(lead['median'])}")]
        if f is not None:
            tags.append(_tag("drv" if f > 0 else "rsk", f"资金 · {main_label} {_yi(f)}"))
        if lead["volume_ratio"] is not None:
            tags.append(_tag("drv" if lead["volume_ratio"] >= 1 else "rsk",
                             f"量能 · {lead['volume_ratio']:.2f} 倍"))
        if lead["new_high"]:
            tags.append(_tag("drv", f"新高 · {lead['new_high']} 只"))
        for r in risk[:2]:
            tags.append(_tag("rsk", r.split("，")[0][:26]))
        views.append({
            "cls": "ow", "rating": "超配 OW", "title": title,
            "body": "".join(body), "tags": tags,
            "trigger": (f"<b>下调条件：</b>{lead['group']}{main_label}主力资金转负且板块中位收益回落至 0 以下，"
                        "或组内上涨占比跌破 40%、当期占优风格相对强度转弱，则降回标配。"),
        })

    if alt:
        f = alt["flow_main_yi"]
        rk = flow_rank.get(alt["group"])
        rr = ret_rank.get(alt["group"])
        flow_first = rk == 1 and rr is not None and rr > 1
        title = f"② {alt['group']} · {'资金先行' if flow_first else '次级轮动'}"
        body = [f"<b>{alt['group']}</b>：{_g_stats(alt)}代表标的 {_g_leaders(alt)}。"]
        if f is not None:
            body.append(f"资金面：{_g_flow(alt)}")
        if f is None:
            body.append(f"定位理由：收益列第 {rr}，但主力资金数据暂缺，仅作次级轮动观察，"
                        "待资金与量能同步确认后再考虑上调。")
        elif flow_first:
            body.append(f"定位理由：主力资金居全板块首位但收益仅列第 {rr}，属资金先行、价格待确认的轮动候选；"
                        "若后续量能与广度跟上，具备向主线切换的条件。")
        elif f <= 0 or (rk is not None and rr is not None and rk > rr):
            body.append(f"定位理由：收益（第 {rr}）领先于资金（第 {rk or '—'}），"
                        "涨幅更多来自价格修复而非增量资金，以标配参与、不宜追高。")
        else:
            body.append(f"定位理由：收益（第 {rr}）与资金（第 {rk or '—'}）均处前列，"
                        "可作为主线的次级接力方向，兼顾轮动扩散与回撤控制。")
        tags = [_tag("drv", f"资金 · {main_label} {_yi(f)}") if f is not None else _tag("rsk", "资金覆盖不足")]
        if rr is not None:
            tags.append(_tag("drv", f"收益排名 · 第 {rr}"))
        if alt["amount_share"] is not None:
            tags.append(_tag("drv", f"成交占比 · {alt['amount_share']:.1%}"))
        if alt["spread"] is not None and alt["spread"] >= 0.05:
            tags.append(_tag("rsk", f"分化 · {alt['spread'] * 100:.1f} pct"))
        if f is not None and f <= 0:
            tags.append(_tag("rsk", "主力净流出"))
        views.append({
            "cls": "n", "rating": "标配 N", "title": title,
            "body": "".join(body), "tags": tags,
            "trigger": (f"<b>升级条件：</b>{alt['group']}{main_label}主力净流入保持板块前三且中位收益进入前二、"
                        "组内上涨占比超 65%，则上调至超配；<b>降级条件：</b>资金转负或中位收益跌破全池中位，则转入低配观察。"),
        })

    if weak:
        f = weak["flow_main_yi"]
        ar = weak["above_ratio"]
        title = f"③ {weak['group']} · {'资金撤离' if (f is not None and f < 0) else '弱势降权'}"
        body = [f"<b>{weak['group']}</b>：{_g_stats(weak)}代表弱势标的 {_g_laggards(weak)}。"]
        if f is not None:
            body.append(f"资金面：{_g_flow(weak)}")
        if f is not None and f > 0 and (weak["median"] or 0) < 0:
            body.append("关键区分（价格弱势但资金逆势承接）：当期收益垫底而主力资金未同步撤离，"
                        "属多空分歧位而非一致看空，宜等待价格止跌与广度修复后再评估回补。")
        elif ar is not None and ar >= 0.6:
            mid_txt = (f"且{vg.get('mid_tone')}，"
                       if vg.get("mid_tone") else "")
            body.append(f"关键区分（战术降权而非清仓）：组内仍有 {ar:.0%} 标的位于年线上方，"
                        + mid_txt + "当期回落更偏向获利了结与资金再分配，保留观察底仓。")
        else:
            ar_txt = "数据不足" if ar is None else f"{ar:.0%}"
            body.append(f"趋势判断：组内年线上方占比仅 {ar_txt}，价格与资金同步走弱，"
                        "中期趋势已受损，降低暴露并等待右侧信号。")
        tags = []
        if f is not None:
            tags.append(_tag("rsk" if f < 0 else "drv", f"资金 · {main_label} {_yi(f)}"))
        tags.append(_tag("rsk", f"收益 · 中位 {_fp(weak['median'])}"))
        if weak["new_low"]:
            tags.append(_tag("rsk", f"新低 · {weak['new_low']} 只"))
        if ar is not None and ar >= 0.6:
            tags.append(_tag("drv", f"年线上方 · {ar:.0%}"))
        views.append({
            "cls": "uw", "rating": "低配 UW", "title": title,
            "body": "".join(body), "tags": tags,
            "trigger": (f"<b>回补条件：</b>{weak['group']}"
                        + (f"{main_label}主力净流出收窄转正、" if f is not None and f < 0 else
                           (f"{main_label}主力资金转为正流入、" if f is not None else "主力资金转为净流入、"))
                        + "板块中位收益回到全池中位以上，且当期占优风格相对强度企稳，则回补至标配；"
                        "若组内年线上方占比继续下滑且资金持续流出，则维持低配。"),
        })

    # 整体节奏与失效条件
    top3 = sum(g["flow_main_yi"] for g in flow_ranked[:3] if g["flow_main_yi"] is not None)
    conc = (top3 / pool_main) if (pool_main and pool_main > 0) else None
    foot = [
        f"市场状态判定：<b>{state_title}</b>（{rating}）。"
        + (f"资金前 3 板块贡献全池净流入 {conc:.0%}，集中度偏高，主线扩散不足时易出现高低切换。"
           if conc is not None else "")
        + f"结构风险点：{watch}",
        (f"整体失效条件：若{label}占优风格与领涨板块同时逆转、全池上涨占比跌破 35% 且主力资金连续净流出，"
         "则以上超配 / 标配排序整体失效，应下调仓位并回到防守配置；"
         "反之若上涨广度维持 65% 以上且资金净流入扩散至 3 个以上板块，可由精选主线转向均衡配置。"
         "以上均为基于当期统计的条件化观察，不含消息面与机构观点，不构成投资建议。"),
    ]
    degraded = bool(flows.get("degraded") or flows.get("source") == "sina")
    if degraded:
        foot.insert(0, "口径提示：多日主力资金源暂不可用，本期资金指标已降级为当日全单净流入快照"
                    "（非东财超大单+大单口径），与区间收益的周期不完全一致，请结合价格与广度交叉验证。")

    return {
        "state": {"title": state_title, "rating": rating, "cls": tone,
                  "body": state_body, "watch": watch},
        "views": views,
        "style_check": style_check,
        "foot": foot,
        "meta": {"main_label": main_label, "sub_label": sub_label,
                 "flow_scope": flow_scope, "period_label": label,
                 "degraded": degraded},
    }
