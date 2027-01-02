"""
bull_radar.py - 牛市雷达：筛选「当前收盘价在 260 日线附近」的 ETF

口径
----
- 牛市候选定义：最新收盘价相对 260 交易日简单移动平均线的偏离度
  `bias = close / MA260 - 1` 满足 `|bias| <= threshold`（默认 ±3%，页面可调），
  **且必须同时满足均线形态硬性条件**：MA5/MA20/MA60/MA120 多头排列
  （`close > MA5 > MA20 > MA60 > MA120`）或均线粘合
  （`(max(MA) - min(MA)) / min(MA) <= 2%`）。
- 在命中的基础上按「即将进入」的程度细分状态：
  below_approaching（年线下方贴近且向上靠近，最优先）、
  just_above（近 20 日刚上穿或刚站上，次优先）、
  above（年线上方贴近）、below（年线下方且未向上靠近）。
- 观察池为「全市场场内 ETF 剔除货币/债券/跨境/商品后，按近 20 个交易日日均成交额取前 200 名」
  动态生成（缓存于 data/cache/radar/_pool.json，每日刷新一次）；列表来自新浪
  `fund_etf_category_sina`，近 20 日成交额优先用新浪日线 `成交量×收盘价` 估算（腾讯日线兜底）。
  拉取失败时回退到 config.BULL_RADAR_ETFS 的 22 只兜底池。观察池与交易白名单
  SECTOR_ETFS 完全隔离，不改变回测/模拟盘的白名单约束。
- 行情沿用 data.fetch_sina（全历史日线）并按 config.ETF_SPLITS 做拆分前复权，
  雷达缓存独立放在 data/cache/radar/，不污染主回测缓存。
"""

from __future__ import annotations

import ast
import html as html_lib
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import requests
from requests.adapters import HTTPAdapter

from quant.core import config, data

RADAR_CACHE_DIR = config.CACHE_DIR / "radar"
RADAR_CACHE_DIR.mkdir(parents=True, exist_ok=True)
MA_WINDOW = 260
DEFAULT_THRESHOLD = 0.03
# 均线形态硬性条件：多头排列或粘合（与大盘报告的多头排列口径一致）
MA_PATTERN_WINDOWS = (5, 20, 60, 120)
MA_CONVERGENCE_THRESHOLD = 0.02
MA_PATTERN_RULE_TEXT = (
    "MA5/MA20/MA60/MA120 多头排列（close > MA5 > MA20 > MA60 > MA120）"
    "或均线粘合（(max−min)/min ≤ 2%）"
)
SPARK_DAYS = 120
# A 股场内 ETF 单日涨跌幅上限 10%/20%（科创、创业板相关 ETF 为 20%）：
# 超过 20% 的跌幅（份额折算/拆分、大额除息）与超过 25% 的涨幅（份额合并，如 510100
# 于 2025-03-10 按 0.4972 合并、价格约 +100%）都只可能来自份额折算/合并；
# 涨幅处于 12%~25% 的合并（如 510100 2023-02-13 按 0.83788015 合并、+19.36%）
# 无法与 20% 涨停区分，统一通过下方 KNOWN_SPLITS 按基金公告精确补录。
SPLIT_RATIOS = [0.2, 0.25, 1 / 3, 0.4, 0.5, 2 / 3, 0.75, 0.8]
# 份额合并（价格向上跳）：价格为原份额的 1/ratio，前复权系数即价格实际涨幅
SPLIT_UP_RATIOS = sorted(round(1 / x, 4) for x in SPLIT_RATIOS)
SPLIT_DROP_LIMIT = 0.20
SPLIT_UP_LIMIT = 0.25
# 基金公告披露的精确份额折算/合并比例（合并后份额 ÷ 合并前份额），优先于跳空启发式，
# 避免非网格比例被误匹配到相邻的常见比例（如 510100 的 0.83788015 ≈ 1.1935 倍，
# 若按启发式会落到 1.25 倍，造成约 4.5% 的历史价格误差）。
KNOWN_SPLITS: dict[str, dict[str, float]] = {
    "510100": {"2023-02-13": 0.83788015},  # 易方达上证50ETF 份额合并，02-10 合并、02-13 复牌
}
# 缓存口径版本：v2 起同时做份额折算与现金分红除息前复权（旧缓存自动重建）；
# v3 起记录分红抓取状态，分红抓取失败的历史缓存不再被视为最新，下次扫描自动重试；
# v4 起对分红记录做「除息日价格反应」校验，与行情不符的分红不再强行复权（避免假跳空）；
# v5 起分红主源切换为新浪 hfq.js 累计分红（快、并发友好），东财页面降级为按需兜底；
# v6 起引入公告精确比例 KNOWN_SPLITS（覆盖 20% 涨停区间内的份额合并）
CACHE_VERSION = 6
# 分红记录按 7 天增量刷新：每日扫描只重抓约 1/7 的标的，既能把新分红发现延迟控制在
# 一周内，又避免「强制更新/每日日报」每次全量抓 200 个东财页面（约 20 秒且易被限流）
DIVIDEND_TTL_DAYS = 7
# 分红缓存格式版本：v2 起校验页面结构完整后才落盘；v3 起「无分红」必须由页面明确
# 出现「暂无分红」确认（避免把被限流裁剪的空表存成无分红，如 159813）；
# v4 起记录数据源（sina_hfq/eastmoney）与价格异常兜底检查时间
DIV_CACHE_VERSION = 4
DIVIDEND_URL = "https://fundf10.eastmoney.com/fhsp_{code}.html"
SINA_HFQ_URL = "https://finance.sina.com.cn/realstock/company/{symbol}/hfq.js"
_DIV_MEMO: dict[str, list[dict]] = {}
# 分红接口连续失败的熔断保护：连续失败后 5 分钟内不再逐只重试（避免东财不可达时拖垮扫描）
_DIV_FAIL_STREAK = 0
_DIV_DISABLED_UNTIL = 0.0
_DIV_STATE_LOCK = threading.Lock()
_DIV_FAILED: set[str] = set()
# 同进程内同一时刻只执行一次完整扫描，避免首次加载时连续刷新触发多个并发扫描
_SCAN_LOCK = threading.Lock()
# 线程本地 HTTP Session：复用 TCP/TLS 长连接，连续抓取同一域名时减少握手开销
_HTTP_LOCAL = threading.local()


def _http() -> requests.Session:
    s = getattr(_HTTP_LOCAL, "session", None)
    if s is None:
        s = requests.Session()
        s.headers.update({"User-Agent": "Mozilla/5.0"})
        adapter = HTTPAdapter(pool_connections=8, pool_maxsize=8, max_retries=0)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        _HTTP_LOCAL.session = s
    return s


def _cache_path(code: str) -> Path:
    return RADAR_CACHE_DIR / f"{code}.csv"


def _split_path(code: str) -> Path:
    return RADAR_CACHE_DIR / f"{code}_splits.json"


def _dividend_path(code: str) -> Path:
    return RADAR_CACHE_DIR / f"{code}_dividends.json"


def _read_adjust_meta(code: str) -> dict:
    """读取复权元信息：{version, splits, dividends, dividends_skipped}；兼容旧版纯 splits 列表。"""
    path = _split_path(code)
    empty = {"version": 0, "splits": [], "dividends": [], "dividends_skipped": [],
             "div_ok": False, "div_fetched_at": None}
    if not path.exists():
        return dict(empty)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return dict(empty)
    if isinstance(raw, dict):
        return {
            "version": int(raw.get("version", 0)),
            "splits": raw.get("splits") or [],
            "dividends": raw.get("dividends") or [],
            "dividends_skipped": raw.get("dividends_skipped") or [],
            "div_ok": bool(raw.get("div_ok", False)),
            "div_fetched_at": raw.get("div_fetched_at"),
        }
    return {"version": 1, "splits": raw if isinstance(raw, list) else [],
            "dividends": [], "dividends_skipped": [], "div_ok": False, "div_fetched_at": None}


def _write_adjust_meta(code: str, splits: list[dict], dividends: list[dict],
                       div_ok: bool = True, div_fetched_at: str | None = None,
                       dividends_skipped: list[dict] | None = None) -> None:
    payload = {"version": CACHE_VERSION, "splits": splits, "dividends": dividends,
               "dividends_skipped": dividends_skipped or [],
               "div_ok": bool(div_ok), "div_fetched_at": div_fetched_at}
    _split_path(code).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _div_circuit_open() -> bool:
    with _DIV_STATE_LOCK:
        return time.time() < _DIV_DISABLED_UNTIL


# ---------------------------------------------------------------------------
# 现金分红除息前复权
# ---------------------------------------------------------------------------
def _parse_dividend_html(html: str) -> list[dict]:
    """解析天天基金「分红送配」表格：除息日 + 每份分红。

    必须先校验页面结构完整：被限流/反爬拦截时接口仍可能返回 HTTP 200 的异常页面，
    若直接当成「无分红」写入缓存，会导致除息跳空长期无法复权（如 515100）。
    """
    if "每10份分红" not in html or "拆分折算" not in html:
        raise ValueError("分红页面结构异常（可能被限流或拦截）")
    events: list[dict] = []
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, "html.parser")
        rows = []
        for table in soup.find_all("table"):
            if "每10份分红" in table.get_text():
                for tr in table.find_all("tr"):
                    tds = [td.get_text(strip=True) for td in tr.find_all("td")]
                    if len(tds) >= 4:
                        rows.append(tds)
    except ImportError:
        text = re.sub(r"<[^>]+>", " ", html)
        rows = [
            m.groups()
            for m in re.finditer(
                r"(\d{4}-\d{2}-\d{2})\s+(\d{4}-\d{2}-\d{2})\s+每10份派现金([\d.]+)元",
                text,
            )
        ]
        rows = [[r[0], r[0], r[1], r[2]] for r in rows]
    seen = set()
    for tds in rows:
        if len(tds) < 4 or not re.match(r"\d{4}-\d{2}-\d{2}", tds[1] or ""):
            continue
        nums = re.findall(r"\d+\.\d+|\d+", tds[3])
        amount = None
        for n in nums:
            if n != "10":
                amount = float(n)
                break
        if amount is None and nums:
            amount = float(nums[-1])
        if amount is None or amount <= 0:
            continue
        ex_date = tds[2] if re.match(r"\d{4}-\d{2}-\d{2}", tds[2] or "") else tds[1]
        key = (ex_date, round(amount / 10.0, 6))
        if key in seen:
            continue
        seen.add(key)
        events.append({"ex_date": ex_date, "per_share": round(amount / 10.0, 6)})
    events.sort(key=lambda x: x["ex_date"])
    # 页面上「有结构但一行都没解析出来」且没有明确的「暂无分红」提示，说明表格被限流/裁剪，
    # 不能当作「无分红」写进缓存（否则会永久丢失该标的的分红，如 159813）
    if not events and "暂无分红" not in html:
        raise ValueError("分红表格为空（页面可能被限流或裁剪）")
    return events


def _read_dividends_cache(code: str) -> tuple[list[dict], str | None, int]:
    info = _read_dividends_cache_full(code)
    return info["events"], info["fetched_at"], info["version"]


def _read_dividends_cache_full(code: str) -> dict:
    """读取分红缓存完整信息：events/fetched_at/version/source/gap_checked_at。"""
    empty = {"events": [], "fetched_at": None, "version": 0,
             "source": None, "gap_checked_at": None}
    path = _dividend_path(code)
    if not path.exists():
        return empty
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                "events": raw.get("events") or [],
                "fetched_at": raw.get("fetched_at"),
                "version": int(raw.get("version", 0)),
                "source": raw.get("source"),
                "gap_checked_at": raw.get("gap_checked_at"),
            }
        return {**empty, "events": raw or []}
    except Exception:  # noqa: BLE001
        return empty


def _write_dividends_cache(code: str, events: list[dict], source: str,
                           gap_checked_at: str | None = None,
                           keep_fetched_at: bool = False) -> None:
    old = _read_dividends_cache_full(code)
    fetched_at = old["fetched_at"] if keep_fetched_at else \
        datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _dividend_path(code).write_text(
        json.dumps({"version": DIV_CACHE_VERSION,
                    "fetched_at": fetched_at,
                    "events": events,
                    "source": source,
                    "gap_checked_at": gap_checked_at or old["gap_checked_at"]},
                   ensure_ascii=False),
        encoding="utf-8",
    )


def _parse_sina_hfq_events(text: str) -> list[dict]:
    """解析新浪 hfq.js（后复权数据）中的累计分红序列，返回逐条分红事件。

    数据形如 var hfq_xxx={"data":[{"d":"2026-12-22","f":"1","s":"3","u":"0.5906"},...]}
    - u 为截至该日的累计每份分红（与东财「每10份派现金」口径一致，按当时份额计）；
      相邻两条的 u 之差即为该次分红的每份金额（升序排列后做差）。
    - s 为累计份额折算系数，此处不使用：份额折算统一由价格跳空启发式检测。
    """
    if not text or not text.strip().startswith("var"):
        raise ValueError("新浪 hfq 数据返回格式异常")
    body = text.split("=", 1)[1].strip().rsplit("}", 1)[0].strip()
    data_ = ast.literal_eval(body + "}")
    rows = data_.get("data") if isinstance(data_, dict) else data_
    if not rows:
        return []
    events: list[dict] = []
    prev_u = 0.0
    for row in sorted(rows, key=lambda r: str(r.get("d"))):
        d = str(row.get("d"))
        if d == "1900-01-01":
            prev_u = float(row.get("u") or 0.0)
            continue
        u = float(row.get("u") or 0.0)
        du = round(u - prev_u, 6)
        if du > 1e-9:
            events.append({"ex_date": d, "per_share": du})
        prev_u = u
    return events


def _fetch_sina_hfq_events(code: str) -> list[dict]:
    r = _http().get(SINA_HFQ_URL.format(symbol=_sina_symbol(code)), timeout=8)
    r.raise_for_status()
    return _parse_sina_hfq_events(r.text)


def _fetch_dividends_eastmoney(code: str) -> list[dict]:
    """直接抓取东财「分红送配」页面（hfq 缺漏时的兜底），失败抛异常。"""
    url = DIVIDEND_URL.format(code=code)
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://fundf10.eastmoney.com/"}
    last: Exception | None = None
    for attempt in range(3):
        try:
            resp = _http().get(url, timeout=5, headers=headers)
            if resp.status_code in (429, 514, 503):
                time.sleep(0.2 * (attempt + 1))
                continue
            resp.raise_for_status()
            resp.encoding = resp.apparent_encoding or "utf-8"
            return _parse_dividend_html(resp.text)
        except (requests.RequestException, ValueError) as exc:
            # 连接失败或返回页面结构异常（拦截页）都按抓取失败处理
            last = exc
            time.sleep(0.25 * (attempt + 1))
    raise RuntimeError(f"东财分红页抓取失败：{last}")


def get_dividends(code: str, refresh: bool = False) -> list[dict]:
    """获取单只 ETF 的现金分红除息记录（缓存 7 天，失败时退回旧缓存）。

    主源为新浪 hfq.js 累计分红（响应 <2KB、与行情同源、并发友好，200 只约 2 秒），
    抓取失败或数据异常时兜底东财 fhsp 页面（约 40KB，限流 514/429 需退避重试，
    持续不可达连续 10 次后熔断 5 分钟）。新浪偶有缺漏（如漏记 510050 2026-12-02
    的分红），由 load_history 的「价格异常跳空」检测触发东财按需补抓。
    """
    global _DIV_FAIL_STREAK, _DIV_DISABLED_UNTIL
    if not refresh and code in _DIV_MEMO and code not in _DIV_FAILED:
        return _DIV_MEMO[code]
    cached, fetched_at, cache_ver = _read_dividends_cache(code)
    fresh = False
    if fetched_at and cache_ver >= DIV_CACHE_VERSION:
        try:
            age = (pd.Timestamp.now() - pd.Timestamp(fetched_at)).days
            fresh = age <= DIVIDEND_TTL_DAYS
        except Exception:  # noqa: BLE001
            fresh = False
    if fresh and not refresh:
        _DIV_MEMO[code] = cached
        return cached
    with _DIV_STATE_LOCK:
        if time.time() < _DIV_DISABLED_UNTIL:
            _DIV_MEMO[code] = cached
            return cached

    events: list[dict] | None = None
    source = ""
    try:
        events = _fetch_sina_hfq_events(code)
        source = "sina_hfq"
    except Exception:  # noqa: BLE001 - 主源失败走东财兜底
        pass
    if events is None:
        try:
            events = _fetch_dividends_eastmoney(code)
            source = "eastmoney"
        except Exception:  # noqa: BLE001
            events = None
    if events is None:
        cached, _, _ = _read_dividends_cache(code)
        with _DIV_STATE_LOCK:
            _DIV_FAILED.add(code)
            _DIV_FAIL_STREAK += 1
            if _DIV_FAIL_STREAK >= 10:
                _DIV_DISABLED_UNTIL = time.time() + 300
                _DIV_FAIL_STREAK = 0
        _DIV_MEMO[code] = cached
        return cached
    _write_dividends_cache(code, events, source)
    with _DIV_STATE_LOCK:
        _DIV_FAIL_STREAK = 0
        _DIV_FAILED.discard(code)
    _DIV_MEMO[code] = events
    return events


def restore_splits(df: pd.DataFrame, dividend_events: list[dict] | None = None,
                   code: str | None = None) -> tuple[pd.DataFrame, list[dict]]:
    """自动检测并前复权还原份额折算/合并。

    - 向下跳空（单日跌幅 > 20%）：份额折算（拆股），事件日前价格 × ratio；
    - 向上跳空（单日涨幅 > 25%）：份额合并（并股），事件日前价格 × ratio（>1）；
    - 公告披露的精确事件（KNOWN_SPLITS）不受涨跌停阈值限制，覆盖 12%~25% 区间的合并；
    - 已由现金分红除息解释的跌幅不计为份额折算（如红利低波100ETF 2023-12-21
      的 -25.6% 实际是每份 0.437 元的大额分红），避免二次复权。
    """
    if df is None or df.empty:
        return df, []
    close = df["close"].astype(float)
    ratio = close / close.shift(1)
    div_map: dict[pd.Timestamp, float] = {}
    for ev in (dividend_events or []):
        try:
            div_map[pd.Timestamp(ev["ex_date"])] = float(ev["per_share"])
        except Exception:  # noqa: BLE001
            continue
    known_map = KNOWN_SPLITS.get(str(code or ""), {})
    events = []
    for dt, r in ratio.dropna().items():
        if r <= 0:
            continue
        dt_str = dt.strftime("%Y-%m-%d")
        if dt_str in known_map:
            share_ratio = known_map[dt_str]
            kind = "merge" if share_ratio < 1 else "split"
            adj = (1.0 / share_ratio) if kind == "merge" else share_ratio
            events.append({
                "date": dt_str,
                "type": kind,
                "ratio": round(adj, 6),
                "drop": round(float(r - 1.0), 4),
                "source": "announcement",
            })
            continue
        kind = None
        if r < 1 - SPLIT_DROP_LIMIT:
            kind = "split"
        elif r > 1 + SPLIT_UP_LIMIT:
            kind = "merge"
        if kind is None:
            continue
        prev_close = float(close.shift(1).loc[dt])
        if kind == "split":
            div = div_map.get(pd.Timestamp(dt), 0.0)
            if div > 0 and prev_close > 0:
                div_ratio = (prev_close - div) / prev_close
                # 分红除息后理论跌幅与实际跌幅吻合（允许 5 个百分点误差），认定为纯除息
                if abs(div_ratio - r) <= 0.05:
                    continue
        pool = SPLIT_UP_RATIOS if kind == "merge" else SPLIT_RATIOS
        best = min(pool, key=lambda x: abs(x - r))
        adj = best if abs(best - r) <= 0.06 else round(float(r), 4)
        events.append({
            "date": dt_str,
            "type": kind,
            "ratio": round(adj, 6),
            "drop": round(float(r - 1.0), 4),
            "source": "heuristic",
        })
    out = df.copy()
    for ev in events:
        ex = pd.Timestamp(ev["date"])
        for col in ("open", "high", "low", "close"):
            if col in out.columns:
                out.loc[out.index < ex, col] = out.loc[out.index < ex, col].astype(float) * ev["ratio"]
    return out, events


def _dividend_matches_price(out: pd.DataFrame, pos: int,
                            prev_close: float, div_adj: float) -> bool:
    """校验分红记录与除息日价格反应是否自洽。

    现金分红除息后，交易所会把前收盘价下调为「除权参考价 = 前收盘 − 每份分红」，
    除息日开盘价应围绕该参考价波动。若分红比例较大（≥5%）而除息日开盘价却
    明显高于参考价（>12%，实际上仍贴着前收盘），说明这条分红记录并没有反映在
    行情序列里（如 159813 半导体ETF鹏华 2026-09-09 每10份派 2.08 元，实际
    价格完全未除权），强行按分红前复权会在该日凭空制造巨大跳空，故跳过。
    """
    ref = prev_close - div_adj
    if ref <= 0 or prev_close <= 0:
        return False
    exp_drop = div_adj / prev_close
    if exp_drop < 0.05:
        return True
    col = "open" if "open" in out.columns else "close"
    try:
        ex_open = float(out[col].iloc[pos])
    except Exception:  # noqa: BLE001
        return True
    if ex_open <= 0:
        return True
    return (ex_open / ref - 1.0) <= 0.12


def apply_dividends(
    df: pd.DataFrame,
    dividend_events: list[dict],
    split_events: list[dict] | None = None,
) -> tuple[pd.DataFrame, list[dict], list[dict]]:
    """按现金分红除息对历史价格前复权：除息日前价格乘以 (前收盘 - 每份分红) / 前收盘。

    若某次分红发生在份额折算/合并之前，其每份分红按原份额计，需乘以该日之后
    所有折算/合并事件的前复权系数，才能与已复权的价格序列保持同一份额口径。
    返回 (df, applied, skipped)：skipped 为与除息日价格反应不符、未参与复权的分红。
    """
    if df is None or df.empty or not dividend_events:
        return df, [], []
    out = df.copy()
    index = out.index
    applied: list[dict] = []
    skipped: list[dict] = []
    splits = split_events or []
    for ev in sorted(dividend_events, key=lambda x: x["ex_date"]):
        ex = pd.Timestamp(ev["ex_date"])
        pos = int(index.searchsorted(ex))
        if pos <= 0 or pos >= len(index):
            continue
        prev_close = float(out["close"].iloc[pos - 1])
        div = float(ev["per_share"])
        # 除息日之后发生的折算/合并：对原份额口径的分红做同比例换算
        post_factor = 1.0
        for sp in splits:
            try:
                if pd.Timestamp(sp["date"]) > ex:
                    post_factor *= float(sp["ratio"])
            except Exception:  # noqa: BLE001
                continue
        div_adj = div * post_factor
        if prev_close <= 0 or div_adj <= 0 or div_adj >= prev_close:
            continue
        if not _dividend_matches_price(out, pos, prev_close, div_adj):
            skipped.append({
                "date": ex.strftime("%Y-%m-%d"),
                "per_share": round(div, 6),
                "expected_drop": round(div_adj / prev_close, 4),
                "reason": "除息日未出现对应价格缺口",
            })
            continue
        factor = (prev_close - div_adj) / prev_close
        mask = out.index < ex
        for col in ("open", "high", "low", "close"):
            if col in out.columns:
                out.loc[mask, col] = out.loc[mask, col].astype(float) * factor
        applied.append({
            "date": ex.strftime("%Y-%m-%d"),
            "per_share": round(div, 6),
            "ratio": round(factor, 6),
        })
    return out, applied, skipped


def _read_cache(code: str) -> pd.DataFrame | None:
    path = _cache_path(code)
    if not path.exists():
        return None
    try:
        df = pd.read_csv(path, index_col=0, parse_dates=True)
        return df if not df.empty else None
    except Exception:  # noqa: BLE001 - 损坏缓存直接回退网络
        return None


def _write_cache(code: str, df: pd.DataFrame) -> None:
    df.to_csv(_cache_path(code))


# ---------------------------------------------------------------------------
# 历史行情抓取（并发下载 + 单 JS 解码器）
# ---------------------------------------------------------------------------
# akshare 的 fund_etf_hist_sina 每次调用都会新建 py_mini_racer 解码器且没有超时，
# 首次扫描 200 只串行调用需要 1~2 分钟，且接口无响应时会一直卡住。这里把「下载」
# 与「解码」拆开：下载用 requests 并发（线程安全），解码复用同一个 V8 实例并加锁
# 串行执行（单只约 20~30ms），输出与 akshare 完全一致（同一新浪源、同一解码函数）。
SINA_HISTORY_URL = (
    "https://finance.sina.com.cn/realstock/company/{symbol}/hisdata_klc2/klc_kl.js"
)
_DECODER_POOL: list = []
_DECODER_POOL_LOCK = threading.Lock()
_DECODER_INIT_LOCK = threading.Lock()
_DECODER_POOL_SIZE = 4
# 扫描前预取的原始 JS 文本 / 已解码 DataFrame / 预取失败原因（供 load_history 消费）
_PREFETCH_TEXTS: dict[str, str] = {}
_PREFETCH_FRAMES: dict[str, pd.DataFrame] = {}
_PREFETCH_ERRORS: dict[str, str] = {}
_PREFETCH_LOCK = threading.Lock()


def _sina_symbol(code: str) -> str:
    code = str(code)
    return ("sh" if code.startswith(("5", "6")) else "sz") + code


def _new_decoder():
    import py_mini_racer
    from akshare.stock.cons import hk_js_decode

    js = py_mini_racer.MiniRacer()
    js.eval(hk_js_decode)
    return js


def _prewarm_decoders(n: int = _DECODER_POOL_SIZE) -> None:
    """在调用线程里串行预创建 V8 解码器。

    libmini_racer 的 V8 平台初始化不是线程安全的：多线程同时 new MiniRacer 会触发
    `address_pool_manager Check failed: !pool->IsInitialized()` 崩溃，因此并行解码前
    先串行创建好实例，工作线程只做 call()。
    """
    with _DECODER_INIT_LOCK:
        with _DECODER_POOL_LOCK:
            have = len(_DECODER_POOL)
        for _ in range(max(0, n - have)):
            js = _new_decoder()
            with _DECODER_POOL_LOCK:
                _DECODER_POOL.append(js)


def _borrow_decoder():
    """从解码器池借出一个 V8 实例（无锁并行解码，最多 4 个实例）。"""
    with _DECODER_POOL_LOCK:
        if _DECODER_POOL:
            return _DECODER_POOL.pop()
    with _DECODER_INIT_LOCK:
        with _DECODER_POOL_LOCK:
            if _DECODER_POOL:
                return _DECODER_POOL.pop()
        return _new_decoder()


def _return_decoder(js) -> None:
    with _DECODER_POOL_LOCK:
        if len(_DECODER_POOL) < _DECODER_POOL_SIZE:
            _DECODER_POOL.append(js)
            return
    # 超出池上限的实例直接释放（GC 回收）


def _decode_sina_payload(text: str) -> pd.DataFrame:
    """把新浪 hisdata_klc2 的 JS 文本解码为标准 OHLCV DataFrame（与 akshare 结果一致）。"""
    if not text or "=" not in text:
        raise ValueError("新浪历史行情返回格式异常")
    payload = text.split("=", 1)[1].split(";")[0].replace('"', "")
    js = _borrow_decoder()
    try:
        rows = js.call("d", payload)
    finally:
        _return_decoder(js)
    if not rows:
        raise ValueError("新浪历史行情返回空数据")
    df = pd.DataFrame(rows)
    stamps = (pd.to_datetime(df["date"], errors="coerce", utc=True)
              .dt.tz_convert(None).dt.normalize())
    df = df.assign(date=stamps).dropna(subset=["date"]).set_index("date").sort_index()
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df[["open", "high", "low", "close", "volume"]].astype(float)
    return df[df["close"] > 0]


def _fetch_sina_history_text(code: str, timeout: float = 8.0) -> str:
    """下载单只 ETF 的新浪历史行情 JS 文本（纯 HTTP，可并发）。"""
    url = SINA_HISTORY_URL.format(symbol=_sina_symbol(code))
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            r = _http().get(url, timeout=timeout, headers={"User-Agent": "Mozilla/5.0"})
            r.raise_for_status()
            text = r.text or ""
            if "=" in text and len(text) > 200:
                return text
            raise ValueError("新浪历史行情返回为空")
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            time.sleep(0.2 * (attempt + 1))
    raise last_exc or RuntimeError("新浪历史行情请求失败")


def _history_cache_state(code: str) -> tuple[pd.DataFrame | None, dict, bool]:
    cached = _read_cache(code)
    meta = _read_adjust_meta(code)
    today = pd.Timestamp.today().normalize()
    _, div_fetched_at, div_ver = _read_dividends_cache(code)
    # 覆盖周末与长假：缓存最新日距今天不超过 10 天即视为最新，且复权口径为最新版本。
    # 另外必须确认分红记录已成功抓取并与之同步：首次冷启动若东财限流/超时导致分红缺失，
    # 不能把未复权的历史缓存当成最新，否则会一直保留大额除息造成的假跳空（如 515100）。
    base_ok = (cached is not None and not cached.empty
               and cached.index.max() >= today - pd.Timedelta(days=10)
               and meta["version"] >= CACHE_VERSION)
    div_ok = meta.get("div_ok", False)
    fresh = bool(base_ok and div_ok and div_ver >= DIV_CACHE_VERSION
                 and meta.get("div_fetched_at") == div_fetched_at)
    if base_ok and not fresh and _div_circuit_open():
        # 东财持续不可达的熔断窗口内沿用现有缓存，避免每轮扫描重复下载历史行情
        fresh = True
    return cached, meta, fresh


def _prefetch_histories(codes: list[str], deadline: float = 45.0) -> None:
    """并发下载并解码需要更新的 ETF 历史行情。

    下载用线程本地 Session 复用长连接并提高到 20 并发；解码用 4 个独立 V8 实例并行，
    200 只冷更新约 1~2 秒（原实现约 10 秒）。复权仍由 load_history 按顺序完成。
    """
    if not codes:
        return
    deadline = min(deadline, max(8.0, len(codes) * 0.12))
    results: dict[str, tuple[str | None, str | None]] = {}

    def _one(c: str):
        try:
            return c, _fetch_sina_history_text(c), None
        except Exception as exc:  # noqa: BLE001
            return c, None, f"{type(exc).__name__}: {exc}"

    ex = ThreadPoolExecutor(max_workers=20)
    fmap = {ex.submit(_one, c): c for c in codes}
    try:
        done, not_done = wait(fmap.keys(), timeout=deadline)
        for fut in done:
            code, text, err = fut.result()
            results[code] = (text, err)
        for fut in not_done:
            fut.cancel()
            results[fmap[fut]] = (None, "下载超时")
    finally:
        ex.shutdown(wait=False, cancel_futures=True)

    texts: list[tuple[str, str]] = []
    with _PREFETCH_LOCK:
        for code, (text, err) in results.items():
            if text:
                texts.append((code, text))
            else:
                _PREFETCH_ERRORS[code] = err or "下载失败"

    if not texts:
        return

    def _decode(item: tuple[str, str]):
        c, t = item
        try:
            return c, _decode_sina_payload(t), None
        except Exception as exc:  # noqa: BLE001
            return c, None, f"{type(exc).__name__}: {exc}"

    frames: dict[str, pd.DataFrame] = {}
    decode_errors: dict[str, str] = {}
    _prewarm_decoders()
    with ThreadPoolExecutor(max_workers=4) as dex:
        for code, frame, derr in dex.map(_decode, texts):
            if frame is not None:
                frames[code] = frame
            else:
                decode_errors[code] = derr or "解码失败"
    with _PREFETCH_LOCK:
        _PREFETCH_FRAMES.update(frames)
        _PREFETCH_ERRORS.update(decode_errors)


def _prefetch_dividends(codes: list[str], refresh: bool, deadline: float = 25.0) -> None:
    """并发预取分红除息记录（限时），超时/失败时写入旧缓存，后续不再逐个联网。

    主源新浪 hfq.js 响应极小，可开 16 并发；仅东财兜底路径仍受 514 限流约束。
    """
    if not codes:
        return
    with _DIV_STATE_LOCK:
        _DIV_FAILED.difference_update(codes)
    deadline = min(deadline, max(8.0, len(codes) * 0.12))

    def _one(c: str):
        return c, get_dividends(c, refresh)

    ex = ThreadPoolExecutor(max_workers=16)
    fmap = {ex.submit(_one, c): c for c in codes}
    try:
        done, not_done = wait(fmap.keys(), timeout=deadline)
        for fut in done:
            c = fmap[fut]
            try:
                _, events = fut.result()
                _DIV_MEMO.setdefault(c, events or [])
            except Exception:  # noqa: BLE001
                cached, _, _ = _read_dividends_cache(c)
                _DIV_MEMO.setdefault(c, cached)
        for fut in not_done:
            fut.cancel()
            c = fmap[fut]
            cached, _, _ = _read_dividends_cache(c)
            _DIV_MEMO.setdefault(c, cached)
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    # 并发下东财兜底偶发 514 限流：对失败项做一遍串行补抓（限时 8 秒）
    retry_codes = [c for c in codes if c in _DIV_FAILED]
    if retry_codes:
        retry_until = time.time() + 8.0
        for c in retry_codes:
            if time.time() >= retry_until:
                break
            if c not in _DIV_FAILED:
                continue
            _DIV_MEMO.pop(c, None)
            try:
                get_dividends(c, refresh=True)
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.05)


def _supplement_dividends_scan(codes: list[str], deadline: float = 12.0) -> None:
    """用东财「分红送配」页校验/补全新浪 hfq 分红记录（扫描阶段并行执行）。

    新浪 hfq 偶有缺漏（实测漏记 510050 2026-12-02、510300 2026-01-19 的分红），
    东财公告口径最全。只对 hfq 已报告有分红的标的（全池约 40 只）并行抓东财
    页面合并：两个来源都没有事件的标的不联网，避免冷启动回到全量抓 200 个
    东财页面的慢路径（约 20~60 秒）。hfq 为零但东财有记录的多为窗口外小额
    分红或错误记录（如 159813），金额影响小且可由 apply_dividends 的价格校验
    兜底，不在此处理。校验结果 7 天内不重复比对。
    """
    targets = []
    now = pd.Timestamp.now()
    for c in codes:
        if not _DIV_MEMO.get(c):
            continue
        checked_at = _read_dividends_cache_full(c).get("gap_checked_at")
        if checked_at:
            try:
                if (now - pd.Timestamp(checked_at)).days < DIVIDEND_TTL_DAYS:
                    continue
            except Exception:  # noqa: BLE001
                pass
        targets.append(c)
    if not targets:
        return

    def _one(c: str):
        try:
            return c, _fetch_dividends_eastmoney(c)
        except Exception:  # noqa: BLE001 - 校验失败沿用 hfq 结果
            return c, None

    results: dict[str, list[dict] | None] = {}
    ex = ThreadPoolExecutor(max_workers=12)
    fmap = {ex.submit(_one, c): c for c in targets}
    try:
        done, not_done = wait(fmap.keys(), timeout=deadline)
        for fut in done:
            c, events = fut.result()
            results[c] = events
        for fut in not_done:
            fut.cancel()
    finally:
        ex.shutdown(wait=False, cancel_futures=True)

    for c, em_events in results.items():
        hf_events = list(_DIV_MEMO.get(c) or [])
        if em_events is None:
            # 东财校验失败：保留 hfq 结果并记录已检查时间，避免下轮重复
            _write_dividends_cache(c, hf_events,
                                   source=_read_dividends_cache_full(c).get("source") or "sina_hfq",
                                   gap_checked_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                   keep_fetched_at=True)
            continue
        merged = {e["ex_date"]: e for e in hf_events}
        # 同日冲突以东财公告为准（如 159922 折算日分红的份额口径）
        for e in em_events:
            merged[e["ex_date"]] = e
        final = sorted(merged.values(), key=lambda x: x["ex_date"])
        changed = [(e["ex_date"], e["per_share"]) for e in final] != \
                  [(e["ex_date"], e["per_share"]) for e in hf_events]
        if changed:
            # 事件变化：刷新 fetched_at 使历史缓存判定为过期并按新分红重建
            _write_dividends_cache(c, final, source="sina_hfq+eastmoney")
        else:
            _write_dividends_cache(c, final, source="sina_hfq+eastmoney",
                                   gap_checked_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                   keep_fetched_at=True)
        _DIV_MEMO[c] = final


def load_history(code: str, refresh: bool = False,
                 div_refresh: bool | None = None) -> tuple[pd.DataFrame, str, list[dict], list[dict], bool]:
    """读取单只 ETF 的全历史日线（已还原份额折算 + 现金分红除息前复权）。

    返回 (df, source, splits, dividends, div_ok)；div_ok=False 表示分红记录抓取失败，
    当前序列可能仍包含未复权的除息跳空，缓存不会被标记为最新，下次扫描会自动重试。
    """
    cached, meta, fresh = _history_cache_state(code)
    if fresh and not refresh:
        return (cached, "cache", meta["splits"], meta["dividends"],
                bool(meta.get("div_ok", False)))
    if div_refresh is None:
        div_refresh = refresh
    try:
        with _PREFETCH_LOCK:
            frame = _PREFETCH_FRAMES.pop(code, None)
            text = _PREFETCH_TEXTS.pop(code, None)
            prefetch_err = _PREFETCH_ERRORS.pop(code, None)
        if frame is not None:
            raw = frame
        elif text is not None:
            raw = _decode_sina_payload(text)
        elif prefetch_err is not None:
            raise RuntimeError(prefetch_err)
        else:
            raw = _decode_sina_payload(_fetch_sina_history_text(code))
        raw = data.apply_splits(raw, code)
        divs = get_dividends(code, refresh=div_refresh)
        raw, splits = restore_splits(raw, divs, code=code)
        raw, applied_divs, skipped_divs = apply_dividends(raw, divs, splits)
        _, div_fetched_at, _ = _read_dividends_cache(code)
        div_ok = code not in _DIV_FAILED
        _write_cache(code, raw)
        _write_adjust_meta(code, splits, applied_divs, div_ok=div_ok,
                           div_fetched_at=div_fetched_at,
                           dividends_skipped=skipped_divs)
        return raw, "sina", splits, applied_divs, div_ok
    except Exception as exc:  # noqa: BLE001 - 网络失败时退回旧缓存
        if cached is not None and not cached.empty:
            return (cached, "cache_stale", meta["splits"], meta["dividends"],
                    bool(meta.get("div_ok", False)))
        raise RuntimeError(f"{code} 行情获取失败：{exc}") from exc


# ---------------------------------------------------------------------------
# 动态观察池：全市场 ETF 近 20 日成交额前 N（剔除货币/债券）
# ---------------------------------------------------------------------------
POOL_PATH = RADAR_CACHE_DIR / "_pool.json"
POOL_SIZE = 200
POOL_TTL_DAYS = 1
# 货币/债券类 ETF 不适合用 260 日线判断牛市，按名称关键词剔除
POOL_EXCLUDE_KEYWORDS = (
    "货币", "日利", "添益", "现金", "快线", "保证金", "理财", "短融",
    "债", "国债", "城投", "信用", "转债", "利率", "存单", "质押",
)
# 跨境（QDII/港股/海外）与商品类 ETF 同样剔除，不进入观察池
POOL_CROSSBORDER_KEYWORDS = (
    "恒生", "恒指", "港股", "香港", "H股", "纳指", "纳斯达克", "标普", "道琼斯",
    "日经", "东证", "德国", "DAX", "法国", "CAC", "中概", "海外", "亚太",
    "东南亚", "沙特", "越南", "美国", "中韩", "中日", "全球", "国际", "QDII",
    "225", "日本", "韩国", "印度", "巴西", "英国", "欧洲", "亚洲", "东盟", "新兴市场",
)
POOL_COMMODITY_KEYWORDS = (
    "黄金", "白银", "豆粕", "原油", "商品", "金ETF", "上海金", "沪金", "能源化工",
)
# 注意：「黄金股 ETF」跟踪的是黄金开采股票而非商品，不属于商品类，需保留
POOL_COMMODITY_EXCEPTION = ("黄金股", "黄金股票")


def is_excluded_name(name: str) -> bool:
    """观察池剔除规则：货币/债券、跨境、商品（黄金股 ETF 例外保留）。"""
    if any(k in name for k in POOL_EXCLUDE_KEYWORDS):
        return True
    if any(k in name for k in POOL_CROSSBORDER_KEYWORDS):
        return True
    eff = name
    for ex in POOL_COMMODITY_EXCEPTION:
        eff = eff.replace(ex, "")
    return any(k in eff for k in POOL_COMMODITY_KEYWORDS)
# 板块分类规则：按顺序匹配名称关键词，命中即归入该组
# 主题关键词（科技/医药/消费等）优先于宽基，避免「创业板人工智能」被归入宽基
POOL_GROUP_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("红利", ("红利", "低波", "股息", "高息")),
    ("跨境", ("恒生", "港股", "香港", "H股", "纳指", "纳斯达克", "标普", "道琼斯",
              "日经", "德国", "法国", "中概", "海外", "亚太", "东南亚", "沙特",
              "越南", "美国", "中韩", "中日", "全球", "国际", "QDII")),
    ("商品", ("黄金", "白银", "豆粕", "原油", "商品", "金ETF")),
    ("金融", ("银行", "证券", "券商", "保险", "金融", "非银")),
    ("医药", ("医药", "医疗", "生物", "创新药", "中药", "疫苗", "器械", "药")),
    ("科技", ("半导体", "芯片", "科技", "人工智能", "AI", "算力", "云计算", "软件",
              "通信", "5G", "传媒", "游戏", "电子", "计算机", "机器人", "数据",
              "信创", "互联网", "信息安全", "网络安全")),
    ("消费", ("消费", "酒", "食品", "饮料", "家电", "旅游", "农业", "养殖", "畜牧",
              "零售", "免税")),
    ("制造", ("军工", "新能源", "光伏", "电池", "储能", "汽车", "智能车", "装备",
              "机械", "航空", "航天", "工业母机", "电网", "电力设备", "卫星", "新材料")),
    ("周期", ("煤炭", "石油", "能源", "化工", "钢铁", "建材", "基建", "地产",
              "房地产", "电力", "公用", "有色", "稀土", "资源", "交通", "物流",
              "港口", "环保")),
    ("宽基", ("沪深300", "中证500", "中证1000", "中证2000", "中证A500", "A500",
              "A50", "A100", "上证50", "上证180", "上证380", "上证580", "上证指数",
              "科创50", "科创100", "科创200", "科创综指", "创业板", "深证100",
              "深证成指", "中证100", "中证800", "中证A50", "北证50", "双创", "MSCI",
              "价值", "成长",
              "300", "500", "1000", "2000", "50", "100", "180", "800")),
)
POOL_RULE_TEXT = "全市场场内 ETF 剔除货币/债券/跨境/商品后，按近 20 日日均成交额取前 200 名"
TENCENT_KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"


def classify_group(name: str) -> str:
    # 黄金股 ETF 属股票型（周期/有色），不归入商品
    if any(k in name for k in POOL_COMMODITY_EXCEPTION):
        return "周期"
    for group, keywords in POOL_GROUP_RULES:
        if any(k in name for k in keywords):
            return group
    return "其他"


SINA_ETF_LIST_URL = (
    "https://vip.stock.finance.sina.com.cn/quotes_service/api/jsonp.php/"
    "IO.XSRV2.CallbackList['da_yPT46_Ll7K6WD']/Market_Center.getHQNodeDataSimple"
)


def _fetch_etf_directory() -> list[dict]:
    """全市场 ETF 列表（新浪，含代码/名称/当日成交额），按当日成交额降序。

    直接用 requests + 超时（akshare 封装无超时，外网异常时可能长期挂起）。
    """
    params = {
        "page": "1",
        "num": "5000",
        "sort": "symbol",
        "asc": "0",
        "node": "etf_hq_fund",
        "[object HTMLDivElement]": "qvvne",
    }
    r = _http().get(SINA_ETF_LIST_URL, params=params, timeout=10,
                    headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    text = r.text or ""
    start, end = text.find("(["), text.rfind("])")
    if start < 0 or end < 0:
        raise RuntimeError("新浪 ETF 列表返回格式异常")
    data_json = json.loads(text[start + 1:end + 1])
    rows: list[dict] = []
    for raw in data_json:
        sym = str(raw.get("symbol") or "").strip()
        code = str(raw.get("code") or "").strip()
        if sym[:2] in ("sh", "sz"):
            code = sym[2:] if not code else code
        if len(code) != 6 or not code.isdigit():
            continue
        if sym[:2] not in ("sh", "sz"):
            sym = _sina_symbol(code)
        name = str(raw.get("name") or "").strip()
        try:
            amount = float(raw.get("amount") or 0)
        except (TypeError, ValueError):
            amount = 0.0
        rows.append({
            "code": code,
            "symbol": sym,
            "name": name,
            "amount_today": amount,
        })
    rows.sort(key=lambda x: -x["amount_today"])
    return rows


SINA_KLINE_URL = ("https://quotes.sina.cn/cn/api/json_v2.php/"
                  "CN_MarketDataService.getKLineData")


def _fetch_amount_20d_sina(symbol: str) -> tuple[float | None, str | None]:
    """新浪日线 JSON：近 20 个交易日「成交量(股) × 收盘价」估算日均成交额。

    直接用 requests 而非 akshare（akshare 内部 py_mini_racer 不支持多线程并发）。
    """
    url = f"{SINA_KLINE_URL}?symbol={symbol}&scale=240&ma=no&datalen=20"
    for attempt in range(2):
        try:
            r = _http().get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
            rows = r.json()
            if not isinstance(rows, list) or not rows:
                return None, None
            vals: list[float] = []
            last_date: str | None = None
            for k in rows[-20:]:
                try:
                    amt = float(k["close"]) * float(k["volume"])
                except (KeyError, TypeError, ValueError):
                    continue
                if amt > 0:
                    vals.append(amt)
                last_date = str(k.get("day"))
            if vals:
                return sum(vals) / len(vals), last_date
            return None, None
        except Exception:  # noqa: BLE001 - 单只失败尝试重试，仍失败走腾讯兜底
            time.sleep(0.2 * (attempt + 1))
    return None, None


def _fetch_amount_20d_tencent(symbol: str) -> tuple[float | None, str | None]:
    """腾讯日线估算近 20 个交易日日均成交额（成交量单位：手 ×100股 × 收盘价）。"""
    today = pd.Timestamp.today()
    start = (today - pd.Timedelta(days=90)).strftime("%Y-%m-%d")
    end = (today + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    url = f"{TENCENT_KLINE_URL}?param={symbol},day,{start},{end},30,qfq"
    for attempt in range(2):
        try:
            r = _http().get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
            j = r.json()
            d = (j.get("data") or {}).get(symbol) or {}
            kl = d.get("qfqday") or d.get("day") or []
            vals: list[float] = []
            last_date: str | None = None
            for k in kl[-20:]:
                if len(k) >= 6:
                    vals.append(float(k[2]) * float(k[5]) * 100.0)
                    last_date = str(k[0])
            if vals:
                return sum(vals) / len(vals), last_date
            return None, None
        except Exception:  # noqa: BLE001 - 单只失败走兜底
            time.sleep(0.2 * (attempt + 1))
    return None, None


def _fetch_amount_20d(symbol: str) -> tuple[float | None, str | None]:
    """近 20 日日均成交额：优先新浪日线（成交量×收盘价），失败再用腾讯日线估算。"""
    amt, last_date = _fetch_amount_20d_sina(symbol)
    if amt is not None:
        return amt, last_date
    return _fetch_amount_20d_tencent(symbol)


def _read_pool() -> dict | None:
    if not POOL_PATH.exists():
        return None
    try:
        raw = json.loads(POOL_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not raw.get("items"):
            return None
        # 剔除规则变更后旧缓存作废，强制重建
        if raw.get("rule") != POOL_RULE_TEXT:
            return None
        return raw
    except Exception:  # noqa: BLE001
        return None


def _write_pool(pool: dict) -> None:
    POOL_PATH.write_text(json.dumps(pool, ensure_ascii=False, indent=1), encoding="utf-8")


def _fallback_pool(error: str | None = None) -> dict:
    items = [{
        "code": c,
        "name": spec["name"],
        "group": spec["group"],
        "amount_20d": None,
        "amount_today": None,
    } for c, spec in config.BULL_RADAR_ETFS.items()]
    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "as_of": None,
        "rule": POOL_RULE_TEXT,
        "top_n": POOL_SIZE,
        "total_scanned": len(items),
        "source": "config_fallback",
        "error": error,
        "items": items,
    }


def _build_pool(top_n: int = POOL_SIZE, deadline: float = 30.0) -> dict:
    """全市场目录 → 剔除货币/债券/跨境/商品 → 并行取近 20 日日均成交额 → 取前 top_n。

    并发抓取设总时限，超时未返回的标的退回当日成交额参与排序，避免外网异常时无限等待。
    """
    directory = _fetch_etf_directory()
    cand = [r for r in directory if not is_excluded_name(r["name"])]
    if not cand:
        raise RuntimeError("全市场 ETF 列表为空")
    # 先按当日成交额粗筛，减少并发请求量：近 20 日成交额前 200 通常落在当日成交额前 500 内
    pre = cand[:max(500, top_n * 3)]
    stats: list[tuple[float | None, str | None]] = [(None, None)] * len(pre)
    ex = ThreadPoolExecutor(max_workers=20)
    fmap = {ex.submit(_fetch_amount_20d, r["symbol"]): i for i, r in enumerate(pre)}
    try:
        done, not_done = wait(fmap.keys(), timeout=deadline)
        for fut in done:
            try:
                stats[fmap[fut]] = fut.result()
            except Exception:  # noqa: BLE001 - 单只失败用当日成交额兜底
                stats[fmap[fut]] = (None, None)
        for fut in not_done:
            fut.cancel()
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    merged: list[dict] = []
    for row, (amt20, last_date) in zip(pre, stats):
        amount_20d = amt20 if amt20 is not None else row["amount_today"]
        merged.append({**row, "amount_20d": amount_20d, "last_date": last_date})
    merged.sort(key=lambda x: -(x["amount_20d"] or 0))
    picked = merged[:top_n]
    items = [{
        "code": r["code"],
        "name": r["name"],
        "group": classify_group(r["name"]),
        "amount_20d": round(float(r["amount_20d"] or 0), 0),
        "amount_today": round(float(r["amount_today"] or 0), 0),
    } for r in picked]
    dates = [r["last_date"] for r in picked if r.get("last_date")]
    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "as_of": max(dates) if dates else None,
        "rule": POOL_RULE_TEXT,
        "top_n": top_n,
        "total_scanned": len(cand),
        "source": "dynamic",
        "error": None,
        "items": items,
    }


def get_pool(refresh: bool = False) -> dict:
    """获取观察池：当日已构建且非强制刷新时读缓存，失败回退旧缓存/配置兜底池。"""
    cached = _read_pool()
    today = pd.Timestamp.now().strftime("%Y-%m-%d")
    fresh = bool(cached and str(cached.get("generated_at", "")).startswith(today)
                 and cached.get("source") == "dynamic")
    if fresh and not refresh:
        return cached
    try:
        pool = _build_pool()
        _write_pool(pool)
        return pool
    except Exception as exc:  # noqa: BLE001 - 网络异常不阻断页面
        if cached and cached.get("items"):
            cached = dict(cached)
            cached["stale"] = True
            cached["error"] = f"{type(exc).__name__}: {exc}"
            return cached
        return _fallback_pool(f"{type(exc).__name__}: {exc}")


def get_universe(refresh: bool = False) -> tuple[dict[str, dict], dict]:
    """返回 (code -> spec, pool 元信息)。spec 含 name/group/amount_20d/amount_today。"""
    pool = get_pool(refresh=refresh)
    universe = {
        x["code"]: {
            "name": x["name"],
            "group": x.get("group") or classify_group(x["name"]),
            "amount_20d": x.get("amount_20d"),
            "amount_today": x.get("amount_today"),
        }
        for x in pool.get("items", [])
    }
    meta = {
        "rule": pool.get("rule", POOL_RULE_TEXT),
        "top_n": pool.get("top_n", POOL_SIZE),
        "total_scanned": pool.get("total_scanned"),
        "generated_at": pool.get("generated_at"),
        "as_of": pool.get("as_of"),
        "source": pool.get("source", "config_fallback"),
        "stale": bool(pool.get("stale")),
        "error": pool.get("error"),
    }
    return universe, meta


def _universe_spec(code: str, refresh: bool = False) -> dict | None:
    """解析单只标的的 spec：优先当前动态池，其次配置兜底池。"""
    universe, _ = get_universe(refresh=refresh)
    if code in universe:
        return universe[code]
    if code in config.BULL_RADAR_ETFS:
        spec = config.BULL_RADAR_ETFS[code]
        return {"name": spec["name"], "group": spec["group"],
                "amount_20d": None, "amount_today": None}
    return None


def _ma_pattern(close: pd.Series, ma_map: dict[int, pd.Series]) -> dict:
    """判定当前均线形态：多头排列或粘合，二者满足其一即通过硬性条件。"""
    vals = [ma_map[w].iloc[-1] for w in MA_PATTERN_WINDOWS]
    if any(pd.isna(v) for v in vals) or min(float(v) for v in vals) <= 0:
        return {
            "ma_pattern": "insufficient", "ma_pattern_label": "均线数据不足",
            "ma_pattern_ok": False, "ma_spread": None,
            "ma_bull_align": False, "ma_converging": False,
            "ma_values": None,
        }
    mas = [round(float(v), 4) for v in vals]
    cur_close = float(close.iloc[-1])
    spread = (max(mas) - min(mas)) / min(mas)
    bull_align = cur_close > mas[0] > mas[1] > mas[2] > mas[3]
    converging = spread <= MA_CONVERGENCE_THRESHOLD
    if bull_align:
        pattern, label = "bull_align", ("多头排列·粘合" if converging else "多头排列")
    elif converging:
        pattern, label = "converging", "均线粘合"
    else:
        pattern, label = "divergent", "均线发散"
    return {
        "ma_pattern": pattern,
        "ma_pattern_label": label,
        "ma_pattern_ok": bull_align or converging,
        "ma_spread": round(spread, 6),
        "ma_bull_align": bull_align,
        "ma_converging": converging,
        "ma_values": mas,
    }


def _analyze(code: str, spec: dict, threshold: float, refresh: bool,
             div_refresh: bool | None = None) -> dict:
    df, source, splits, dividends, div_ok = load_history(code, refresh, div_refresh=div_refresh)
    close = df["close"].astype(float)
    ma = close.rolling(MA_WINDOW, min_periods=MA_WINDOW).mean()
    ma20 = close.rolling(20, min_periods=20).mean()
    ma_map = {w: close.rolling(w, min_periods=w).mean() for w in MA_PATTERN_WINDOWS}
    last_date = close.index[-1]
    item = {
        "code": code,
        "name": spec["name"],
        "group": spec["group"],
        "amount_20d": spec.get("amount_20d"),
        "date": last_date.strftime("%Y-%m-%d"),
        "source": source,
        "close": round(float(close.iloc[-1]), 4),
        "ma260": None,
        "bias": None,
        "short_bias": None,
        "bias_change_20d": None,
        "crossed_up_20d": False,
        "ma_pattern": "insufficient",
        "ma_pattern_label": "均线数据不足",
        "ma_pattern_ok": False,
        "ma_spread": None,
        "ma_bull_align": False,
        "ma_converging": False,
        "ma_values": None,
        "status": "insufficient",
        "status_label": "上市不足260日",
        "hit": False,
        "splits": splits,
        "dividends": dividends,
        "dividends_skipped": _read_adjust_meta(code).get("dividends_skipped") or [],
        "dividends_ok": bool(div_ok),
        "spark": {"dates": [], "close": [], "ma260": []},
    }
    if pd.isna(ma.iloc[-1]):
        return item

    cur_close = float(close.iloc[-1])
    cur_ma = float(ma.iloc[-1])
    bias = cur_close / cur_ma - 1.0
    short_bias = cur_close / float(ma20.iloc[-1]) - 1.0 if not pd.isna(ma20.iloc[-1]) else None
    mp = _ma_pattern(close, ma_map)

    # 20 日前偏离度：判断是「从下向上靠近年线」还是「从上方回落」
    prev_bias = None
    if len(close) > 20 and not pd.isna(ma.iloc[-21]) and float(ma.iloc[-21]) > 0:
        prev_bias = float(close.iloc[-21]) / float(ma.iloc[-21]) - 1.0
    bias_change = bias - prev_bias if prev_bias is not None else None

    # 近 20 个交易日是否出现由下向上穿越年线
    recent = pd.DataFrame({"c": close.iloc[-21:], "m": ma.iloc[-21:]}).dropna()
    crossed_up = bool(((recent["c"].shift(1) < recent["m"].shift(1))
                       & (recent["c"] >= recent["m"])).any()) if len(recent) >= 2 else False

    near_ma260 = abs(bias) <= threshold
    # 硬性条件：年线附近 + 均线粘合/多头排列，两者缺一不可
    hit = near_ma260 and mp["ma_pattern_ok"]
    if not near_ma260:
        status = "confirmed_bull" if bias > threshold else "bearish"
        label = "已站上年线" if bias > threshold else "年线下方"
    elif not mp["ma_pattern_ok"]:
        status, label = "ma_filtered", "均线未达标"
    elif bias < 0:
        if bias_change is not None and bias_change > 0:
            status, label = "below_approaching", "即将上穿"
        else:
            status, label = "below", "贴近年线(下方)"
    else:
        if crossed_up or bias <= threshold / 2:
            status, label = "just_above", "刚站上年线"
        else:
            status, label = "above", "年线上方贴近"

    tail = close.iloc[-SPARK_DAYS:]
    tail_ma = ma.iloc[-SPARK_DAYS:]
    item.update({
        "ma260": round(cur_ma, 4),
        "bias": round(bias, 6),
        "short_bias": round(short_bias, 6) if short_bias is not None else None,
        "bias_change_20d": round(bias_change, 6) if bias_change is not None else None,
        "crossed_up_20d": crossed_up,
        **mp,
        "status": status,
        "status_label": label,
        "hit": hit,
        "spark": {
            "dates": [d.strftime("%Y-%m-%d") for d in tail.index],
            "close": [round(float(v), 4) for v in tail.values],
            "ma260": [round(float(v), 4) if not pd.isna(v) else None for v in tail_ma.values],
        },
    })
    return item


_STATUS_PRIORITY = {
    "below_approaching": 0,
    "just_above": 1,
    "above": 2,
    "below": 3,
    "ma_filtered": 4,
    "confirmed_bull": 5,
    "bearish": 6,
    "insufficient": 7,
}

# 详情 K 线支持的周期：日线直接取日线，周/月/季线由日线 OHLCV 聚合。
# MA260 始终是「日线 260 交易日年线」，在每个周期最后一根 K 线上取对应日值，
# 保持「牛市 = 收盘价在 260 日线附近」的口径不随周期改变。
PERIODS = {"day": "日线", "week": "周线", "month": "月线", "quarter": "季线"}
MAX_BARS = 10000


def _clean(v, digits: int = 4):
    if v is None or pd.isna(v):
        return None
    return round(float(v), digits)


def kline(code: str, period: str = "day", bars: int | None = None,
          refresh: bool = False) -> dict:
    """返回牛市雷达详情 K 线（日/周/月/季线），已还原份额折算。"""
    spec = _universe_spec(code)
    if spec is None:
        raise ValueError(f"标的不在当前牛市雷达观察池（近20日成交额前{POOL_SIZE}）内：{code}")
    period = (period or "day").lower()
    if period not in PERIODS:
        period = "day"
    df, source, splits, dividends, div_ok = load_history(code, refresh)
    df = df.copy()
    close = df["close"].astype(float)
    # 均线沿用日线口径：与硬条件 MA_PATTERN_WINDOWS 及 MA260 一致，
    # 周/月/季线取该周期最后一个实际交易日对应的日线均线值。
    for w in (*MA_PATTERN_WINDOWS, MA_WINDOW):
        df[f"ma{w}"] = close.rolling(w, min_periods=w).mean()
    ma_cols = [f"ma{w}" for w in (*MA_PATTERN_WINDOWS, MA_WINDOW)]

    if period == "day":
        agg = df.copy()
    else:
        freq = {"week": "W", "month": "M", "quarter": "Q"}[period]
        key = df.index.to_period(freq)
        first_idx = df.index.to_series().groupby(key).first()
        last_idx = df.index.to_series().groupby(key).last()
        vol = df["volume"] if "volume" in df.columns else pd.Series(0.0, index=df.index)
        agg = pd.DataFrame({
            "open": df["open"].astype(float).groupby(key).first(),
            "high": df["high"].astype(float).groupby(key).max(),
            "low": df["low"].astype(float).groupby(key).min(),
            "close": df["close"].astype(float).groupby(key).last(),
            "volume": vol.astype(float).groupby(key).sum(),
            **{c: df[c].groupby(key).last() for c in ma_cols},
        })
        # 用该周期最后一个实际交易日作为 K 线日期（不用日历周末/月末）
        agg.index = pd.DatetimeIndex(last_idx.values)

    # 默认返回该周期的全部历史 K 线；仅在显式传入 bars 时截取最近 N 根
    if bars is not None:
        try:
            n = max(20, min(MAX_BARS, int(bars)))
            agg = agg.tail(n)
        except (TypeError, ValueError):
            pass

    # MACD(12,26,9)：按当前周期收盘价计算；柱状图用 A 股常用的 2 倍口径 (DIF−DEA)×2
    macd_close = agg["close"].astype(float)
    ema12 = macd_close.ewm(span=12, adjust=False).mean()
    ema26 = macd_close.ewm(span=26, adjust=False).mean()
    dif = ema12 - ema26
    dea = dif.ewm(span=9, adjust=False).mean()
    hist = (dif - dea) * 2

    return {
        "code": code,
        "name": spec["name"],
        "group": spec["group"],
        "period": period,
        "period_label": PERIODS[period],
        "ma_window": MA_WINDOW,
        "source": source,
        "splits": splits,
        "dividends": dividends,
        "dividends_skipped": _read_adjust_meta(code).get("dividends_skipped") or [],
        "dividends_ok": bool(div_ok),
        "as_of": agg.index[-1].strftime("%Y-%m-%d") if not agg.empty else None,
        "bars": len(agg),
        "dates": [d.strftime("%Y-%m-%d") for d in agg.index],
        "open": [_clean(v) for v in agg["open"].values],
        "high": [_clean(v) for v in agg["high"].values],
        "low": [_clean(v) for v in agg["low"].values],
        "close": [_clean(v) for v in agg["close"].values],
        "volume": [_clean(v, 0) for v in agg["volume"].values],
        **{c: [_clean(v) for v in agg[c].values] for c in ma_cols},
        "dif": [_clean(v) for v in dif.values],
        "dea": [_clean(v) for v in dea.values],
        "macd": [_clean(v) for v in hist.values],
    }


# ---------------------------------------------------------------------------
# 详情：涨跌情况 + 主力资金流
# 行情：东财 push2 -> 新浪 hq.sinajs.cn -> 本地前复权日线
# 资金流：东财 push2（主力=超大单+大单）-> 新浪 MoneyFlow（主力=特大单+大单）
# 按交易日缓存于 data/cache/radar/{code}_flow.json，失败时回退缓存
EASTMONEY_QUOTE_URL = "https://push2.eastmoney.com/api/qt/stock/get"
EASTMONEY_FLOW_URL = "https://push2.eastmoney.com/api/qt/stock/fflow/daykline/get"
SINA_QUOTE_URL = "https://hq.sinajs.cn/list={symbol}"
SINA_MONEYFLOW_HIST = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                       "MoneyFlow.ssl_qsfx_zjlrqs")
SINA_MONEYFLOW_TODAY = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                        "MoneyFlow.ssi_ssfx_flzjtj")
_EASTMONEY_FLOW_FIELDS = "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65"


def _eastmoney_secid(code: str) -> str:
    return ("1." if code[:1] in ("5", "6") else "0.") + code


def _sina_symbol(code: str) -> str:
    return ("sh" if code[:1] in ("5", "6") else "sz") + code


def _flow_cache_path(code: str) -> Path:
    return RADAR_CACHE_DIR / f"{code}_flow.json"


def _read_flow_cache(code: str) -> dict | None:
    try:
        return json.loads(_flow_cache_path(code).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_flow_cache(code: str, payload: dict) -> None:
    try:
        _flow_cache_path(code).write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _fetch_json_retry(url: str, params: dict | None = None, attempts: int = 2,
                      headers: dict | None = None) -> dict | list | None:
    hdr = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}
    if headers:
        hdr.update(headers)
    for i in range(attempts):
        try:
            r = _http().get(url, params=params, headers=hdr, timeout=8)
            if r.ok:
                return r.json()
        except (requests.RequestException, ValueError):
            if i + 1 < attempts:
                time.sleep(0.3 * (i + 1))
    return None


def _fetch_text_retry(url: str, headers: dict, attempts: int = 2) -> str | None:
    for i in range(attempts):
        try:
            r = _http().get(url, headers=headers, timeout=8)
            if r.ok:
                return r.text
        except requests.RequestException:
            if i + 1 < attempts:
                time.sleep(0.3 * (i + 1))
    return None


def _fetch_eastmoney_detail(code: str) -> dict:
    """东财实时行情与日线资金流（主力=超大单+大单）。"""
    secid = _eastmoney_secid(code)
    out: dict = {}

    q = _fetch_json_retry(EASTMONEY_QUOTE_URL, {
        "secid": secid,
        "fields": "f43,f44,f45,f46,f47,f48,f57,f58,f60,f169,f170,f171",
    })
    qd = (q or {}).get("data")
    if isinstance(qd, dict) and qd.get("f43") is not None:
        # 东财价格类字段为「实际值 × 1000」，成交量单位为手
        def _p(v):
            return round(float(v) / 1000.0, 4) if v not in (None, "-") else None

        out["quote"] = {
            "close": _p(qd.get("f43")),
            "high": _p(qd.get("f44")),
            "low": _p(qd.get("f45")),
            "open": _p(qd.get("f46")),
            "prev_close": _p(qd.get("f60")),
            "change": _p(qd.get("f169")),
            "pct_chg": _clean(qd.get("f170"), 2),
            "amplitude": _clean(qd.get("f171"), 2),
            "volume": _clean(qd.get("f47"), 0),
            "amount": _clean(qd.get("f48"), 0),
            "name": qd.get("f58"),
            "source": "eastmoney",
        }

    f = _fetch_json_retry(EASTMONEY_FLOW_URL, {
        "lmt": 30,
        "klt": 101,
        "secid": secid,
        "fields1": "f1,f2,f3,f7",
        "fields2": _EASTMONEY_FLOW_FIELDS,
    })
    klines = ((f or {}).get("data") or {}).get("klines") or []
    rows = []
    for line in klines:
        parts = line.split(",")
        if len(parts) < 14:
            continue
        def _num(idx):
            try:
                return float(parts[idx])
            except (ValueError, IndexError):
                return None

        rows.append({
            "date": parts[0],
            "main_net": _num(1),
            "small_net": _num(2),
            "medium_net": _num(3),
            "large_net": _num(4),
            "super_large_net": _num(5),
            "main_pct": _num(6),
            "small_pct": _num(7),
            "medium_pct": _num(8),
            "large_pct": _num(9),
            "super_large_pct": _num(10),
            "close": _num(11),
            "pct_chg": _num(12),
        })
    if rows:
        out["flow_rows"] = rows
    return out


def _fetch_sina_detail(code: str) -> dict:
    """新浪行情与资金流兜底（主力=特大单 r0 + 大单 r1）。"""
    sym = _sina_symbol(code)
    out: dict = {}
    hdr = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"}
    txt = _fetch_text_retry(SINA_QUOTE_URL.format(symbol=sym), hdr)
    if txt:
        m = re.search(r'hq_str_' + sym + r'="([^"]*)"', txt)
        if m:
            p = m.group(1).split(",")
            if len(p) >= 33:
                try:
                    op, prev, close, high, low = (float(p[1]), float(p[2]), float(p[3]),
                                                  float(p[4]), float(p[5]))
                    if prev > 0:
                        out["quote"] = {
                            "close": round(close, 4),
                            "open": round(op, 4),
                            "prev_close": round(prev, 4),
                            "high": round(high, 4),
                            "low": round(low, 4),
                            "change": round(close - prev, 4),
                            "pct_chg": round((close / prev - 1.0) * 100.0, 2),
                            "amplitude": round((high - low) / prev * 100.0, 2),
                            "volume": int(float(p[8])),
                            "amount": round(float(p[9]), 0),
                            "date": p[30],
                            "name": p[0],
                            "source": "sina",
                        }
                except ValueError:
                    pass

    today = _fetch_json_retry(SINA_MONEYFLOW_TODAY, {"daima": sym}, headers=hdr)
    hist = _fetch_json_retry(SINA_MONEYFLOW_HIST,
                             {"page": 1, "num": 30, "sort": "opendate", "asc": 0, "daima": sym},
                             headers=hdr)
    if isinstance(today, dict) and today.get("netamount") is not None:
        def _d(k):
            try:
                return float(today.get(k) or 0)
            except (TypeError, ValueError):
                return 0.0

        r0 = _d("r0_in") - _d("r0_out")
        r1 = _d("r1_in") - _d("r1_out")
        r2 = _d("r2_in") - _d("r2_out")
        r3 = _d("r3_in") - _d("r3_out")
        turnover = _d("r0") + _d("r1") + _d("r2") + _d("r3")
        main = r0 + r1
        latest_date = None
        if isinstance(hist, list) and hist and isinstance(hist[0], dict):
            latest_date = hist[0].get("opendate")
        rows = []
        if isinstance(hist, list):
            for row in hist:
                if isinstance(row, dict) and row.get("opendate"):
                    try:
                        rows.append({
                            "date": row["opendate"],
                            "main_net": float(row.get("netamount") or 0),
                            "pct_chg": round(float(row.get("changeratio") or 0) * 100.0, 2),
                        })
                    except (TypeError, ValueError):
                        pass
        out["flow_rows"] = rows
        out["flow_sina"] = {
            "date": latest_date,
            "main_net": main,
            "main_pct": round(main / turnover * 100.0, 2) if turnover > 0 else None,
            "super_large_net": r0,
            "large_net": r1,
            "medium_net": r2,
            "small_net": r3,
            "turnover": turnover,
        }
    return out


def detail(code: str, refresh: bool = False) -> dict:
    """牛市雷达详情：涨跌情况 + 主力资金流。

    涨跌区间统计基于本地前复权日线；实时行情与主力资金流优先东财、新浪兜底，
    按交易日缓存于 data/cache/radar/{code}_flow.json，网络失败时回退缓存。
    """
    spec = _universe_spec(code)
    if spec is None:
        raise ValueError(f"标的不在牛市雷达观察池（近20日成交额前{POOL_SIZE}）内：{code}")
    df, source, _, _, _ = load_history(code, refresh)
    closes = df["close"].astype(float)
    as_of = closes.index[-1].strftime("%Y-%m-%d")

    def _ret(n: int):
        if len(closes) <= n:
            return None
        prev = float(closes.iloc[-1 - n])
        if prev <= 0:
            return None
        return round((float(closes.iloc[-1]) / prev - 1.0) * 100.0, 2)

    daily_pct = closes.pct_change().dropna() * 100.0
    recent20 = daily_pct.tail(20)
    change_info = {
        "1d": _ret(1),
        "5d": _ret(5),
        "20d": _ret(20),
        "60d": _ret(60),
        "up_days_20d": int((recent20 > 0).sum()) if len(recent20) else None,
        "down_days_20d": int((recent20 < 0).sum()) if len(recent20) else None,
        "max_up_20d": round(float(recent20.max()), 2) if len(recent20) else None,
        "max_down_20d": round(float(recent20.min()), 2) if len(recent20) else None,
        "source": source,
    }

    cached = _read_flow_cache(code)
    fresh_cache = cached and cached.get("date") == as_of
    remote = {}
    if not (fresh_cache and not refresh):
        remote = _fetch_eastmoney_detail(code)
        if not remote.get("quote") or not remote.get("flow_rows"):
            sina = _fetch_sina_detail(code)
            remote["quote"] = remote.get("quote") or sina.get("quote")
            remote["flow_sina"] = sina.get("flow_sina")
            remote["sina_rows"] = sina.get("flow_rows")

    if remote.get("quote") or remote.get("flow_rows") or remote.get("flow_sina"):
        cached = {
            "date": as_of,
            "quote": remote.get("quote"),
            "flow_rows": remote.get("flow_rows"),
            "flow_sina": remote.get("flow_sina"),
            "sina_rows": remote.get("sina_rows"),
            "fetched_at": datetime.now().isoformat(timespec="seconds"),
        }
        _write_flow_cache(code, cached)
    cache_valid = cached and cached.get("date") == as_of

    quote = dict(remote.get("quote") or (cache_valid and cached.get("quote")) or {})
    if not quote or quote.get("close") is None:
        # 行情源均不可达时用本地日线兜底当日涨跌
        prev = float(closes.iloc[-2]) if len(closes) > 1 else None
        last = float(closes.iloc[-1])
        quote = {
            "close": round(last, 4),
            "prev_close": round(prev, 4) if prev else None,
            "change": round(last - prev, 4) if prev else None,
            "pct_chg": round((last / prev - 1.0) * 100.0, 2) if prev else None,
            "source": "local",
        }

    fund_flow = None
    rows = remote.get("flow_rows") or (cache_valid and cached.get("flow_rows")) or []
    if rows:
        latest = rows[-1]
        fund_flow = {
            "date": latest["date"],
            "source": "eastmoney",
            "source_label": "东方财富",
            "stale": latest["date"] != as_of,
            "main_net": latest["main_net"],
            "main_pct": latest["main_pct"],
            "super_large_net": latest["super_large_net"],
            "super_large_pct": latest["super_large_pct"],
            "large_net": latest["large_net"],
            "large_pct": latest["large_pct"],
            "medium_net": latest["medium_net"],
            "medium_pct": latest["medium_pct"],
            "small_net": latest["small_net"],
            "small_pct": latest["small_pct"],
            "main_net_5d": round(sum(r["main_net"] for r in rows[-5:] if r["main_net"] is not None), 0)
                if any(r["main_net"] is not None for r in rows[-5:]) else None,
            "main_net_20d": round(sum(r["main_net"] for r in rows[-20:] if r["main_net"] is not None), 0)
                if any(r["main_net"] is not None for r in rows[-20:]) else None,
            "days": len(rows),
        }
    else:
        sina_flow = remote.get("flow_sina") or (cache_valid and cached.get("flow_sina"))
        if sina_flow:
            srows = remote.get("sina_rows") or (cache_valid and cached.get("sina_rows")) or []
            fund_flow = {
                "date": sina_flow.get("date") or as_of,
                "source": "sina",
                "source_label": "新浪财经",
                "stale": (sina_flow.get("date") or as_of) != as_of,
                "main_net": sina_flow["main_net"],
                "main_pct": sina_flow["main_pct"],
                "super_large_net": sina_flow["super_large_net"],
                "large_net": sina_flow["large_net"],
                "medium_net": sina_flow["medium_net"],
                "small_net": sina_flow["small_net"],
                "main_net_5d": round(sum(r["main_net"] for r in srows[:5]), 0) if srows else None,
                "main_net_20d": round(sum(r["main_net"] for r in srows[:20]), 0) if srows else None,
                "days": len(srows),
            }

    return {
        "code": code,
        "name": spec["name"],
        "as_of": as_of,
        "quote": quote,
        "change": change_info,
        "fund_flow": fund_flow,
    }


# ---------------------------------------------------------------------------
# 列表批量统计：当日涨跌 + 主力净流入（供牛市雷达表格一次展示全池）
# 优先东财批量 ulist.np/get（单请求取全池），失败降级新浪批量行情 + 并发资金流，
# 按交易日缓存于 data/cache/radar/_table_stats.json
# ---------------------------------------------------------------------------
TABLE_STATS_PATH = RADAR_CACHE_DIR / "_table_stats.json"
EASTMONEY_BATCH_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"


def _fetch_eastmoney_batch(codes: list[str]) -> dict[str, dict]:
    """东财批量行情：f3 当日涨跌幅、f62 主力净流入（元）、f184 主力净占比。"""
    if not codes:
        return {}
    j = _fetch_json_retry(EASTMONEY_BATCH_URL, {
        "secids": ",".join(_eastmoney_secid(c) for c in codes),
        "fields": "f12,f13,f14,f2,f3,f62,f184",
        "fltt": 2, "invt": 2,
    }, attempts=1)
    rows = (j or {}).get("data")
    if isinstance(rows, dict):
        rows = rows.get("diff") or []
    if not isinstance(rows, list):
        return {}
    code_set = set(codes)
    out: dict[str, dict] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        code = str(r.get("f12") or "")
        if code not in code_set:
            continue
        try:
            pct = float(r["f3"])
        except (KeyError, TypeError, ValueError):
            continue
        try:
            main = float(r["f62"]) if r.get("f62") not in (None, "-") else None
        except (TypeError, ValueError):
            main = None
        try:
            main_pct = float(r["f184"]) if r.get("f184") not in (None, "-") else None
        except (TypeError, ValueError):
            main_pct = None
        out[code] = {
            "pct_chg": round(pct, 2),
            "main_net": main,
            "main_pct": main_pct,
            "quote_source": "eastmoney",
            "flow_source": "eastmoney" if main is not None else None,
        }
    return out


def _fetch_sina_quotes_batch(codes: list[str]) -> dict[str, dict]:
    """新浪批量实时行情（每批 60 只），取当日涨跌幅。"""
    hdr = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"}
    out: dict[str, dict] = {}
    for i in range(0, len(codes), 60):
        chunk = codes[i:i + 60]
        txt = _fetch_text_retry(
            SINA_QUOTE_URL.format(symbol=",".join(_sina_symbol(c) for c in chunk)),
            hdr, attempts=2)
        if not txt:
            continue
        for m in re.finditer(r'hq_str_(?:sh|sz)(\d{6})="([^"]*)"', txt):
            code, payload = m.group(1), m.group(2).split(",")
            if len(payload) < 33:
                continue
            try:
                prev, close = float(payload[2]), float(payload[3])
                if prev <= 0 or close <= 0:
                    continue
                out[code] = {
                    "pct_chg": round((close / prev - 1.0) * 100.0, 2),
                    "close": round(close, 4),
                    "prev_close": round(prev, 4),
                    "date": payload[30],
                    "quote_source": "sina",
                }
            except ValueError:
                continue
    return out


def _fetch_sina_flow_batch(codes: list[str]) -> dict[str, dict]:
    """新浪并发资金流（主力 = 特大单 r0 + 大单 r1），单只失败不阻断。"""
    if not codes:
        return {}
    hdr = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"}

    def _one(c: str):
        try:
            j = _fetch_json_retry(SINA_MONEYFLOW_TODAY, {"daima": _sina_symbol(c)},
                                  attempts=1, headers=hdr)
            if not isinstance(j, dict) or j.get("netamount") is None:
                return c, None

            def _d(k):
                try:
                    return float(j.get(k) or 0)
                except (TypeError, ValueError):
                    return 0.0

            r0 = _d("r0_in") - _d("r0_out")
            r1 = _d("r1_in") - _d("r1_out")
            r2 = _d("r2_in") - _d("r2_out")
            r3 = _d("r3_in") - _d("r3_out")
            turnover = _d("r0") + _d("r1") + _d("r2") + _d("r3")
            main = r0 + r1
            return c, {
                "main_net": round(main, 0),
                "main_pct": round(main / turnover * 100.0, 2) if turnover > 0 else None,
                "flow_source": "sina",
            }
        except Exception:  # noqa: BLE001 - 单只失败留空
            return c, None

    out: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=12) as ex:
        for c, v in ex.map(_one, codes):
            if v is not None:
                out[c] = v
    return out


def table_stats(codes: list[str], refresh: bool = False) -> dict:
    """批量返回 {code: {pct_chg, main_net, main_pct, ...}}，按交易日缓存。"""
    clean = [str(c).strip() for c in (codes or []) if str(c).strip().isdigit()]
    as_of = None
    for c in clean[:5]:
        df = _read_cache(c)
        if df is not None and not df.empty:
            as_of = df.index[-1].strftime("%Y-%m-%d")
            break
    try:
        cached = json.loads(TABLE_STATS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cached = {}
    if (not refresh and isinstance(cached, dict)
            and cached.get("as_of") == as_of and isinstance(cached.get("stats"), dict)):
        wanted = {c: cached["stats"][c] for c in clean if c in cached["stats"]}
        return {"as_of": as_of, "stats": wanted,
                "generated_at": cached.get("generated_at"), "from_cache": True}

    stats: dict[str, dict] = {}
    for c, v in _fetch_eastmoney_batch(clean).items():
        stats[c] = v
    need_quote = [c for c in clean if stats.get(c, {}).get("pct_chg") is None]
    need_flow = [c for c in clean if stats.get(c, {}).get("main_net") is None]
    for c, v in _fetch_sina_quotes_batch(need_quote).items():
        stats.setdefault(c, {}).update(v)
    for c, v in _fetch_sina_flow_batch(need_flow).items():
        stats.setdefault(c, {}).update(v)
    for c in clean:
        if stats.get(c, {}).get("pct_chg") is not None:
            continue
        df = _read_cache(c)
        if df is not None and len(df) >= 2:
            try:
                prev, last = float(df["close"].iloc[-2]), float(df["close"].iloc[-1])
                if prev > 0:
                    stats.setdefault(c, {})["pct_chg"] = round((last / prev - 1.0) * 100.0, 2)
                    stats[c]["quote_source"] = "local"
            except (TypeError, ValueError):
                continue

    payload = {"as_of": as_of,
               "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
               "stats": stats}
    if as_of and stats:
        try:
            TABLE_STATS_PATH.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    return {**payload, "from_cache": False}


def scan(threshold: float = DEFAULT_THRESHOLD,
         refresh: bool = False,
         codes: list[str] | None = None) -> dict:
    """扫描观察池，返回命中与全部结果。同一时刻只允许一个扫描执行，避免并发重复抓取。"""
    with _SCAN_LOCK:
        return _scan_impl(threshold=threshold, refresh=refresh, codes=codes)


def _scan_impl(threshold: float, refresh: bool, codes: list[str] | None) -> dict:
    threshold = max(0.001, min(0.20, float(threshold)))
    universe, pool_meta = get_universe(refresh=refresh)
    norm_codes = []
    for c in (codes or []):
        s = str(c).strip()
        if s.endswith(".0"):
            s = s[:-2]
        s = s.zfill(6) if s.isdigit() else s
        if s in universe:
            norm_codes.append(s)
    selected = norm_codes or list(universe.keys())

    with _PREFETCH_LOCK:
        _PREFETCH_TEXTS.clear()
        _PREFETCH_FRAMES.clear()
        _PREFETCH_ERRORS.clear()
    # 先并行预取分红除息记录（缺失/过期才联网，按 7 天增量刷新，不再随强制更新全量重抓），
    # 再判断哪些历史缓存需要重建：新分红入账或上次分红抓取失败都会触发重算
    _prefetch_dividends(selected, False)
    # 用东财页面并行校验/补全 hfq 分红（仅对声明有分红的约 40 只联网，7 天增量）
    _supplement_dividends_scan(selected)
    need_hist = []
    for c in selected:
        _, _, fresh = _history_cache_state(c)
        if refresh or not fresh:
            need_hist.append(c)
    # 并发下载并并行解码需要更新的历史行情，复权与写缓存由后续循环完成
    _prefetch_histories(need_hist)

    items, errors = [], []
    for code in selected:
        try:
            items.append(_analyze(code, universe[code], threshold, refresh, div_refresh=False))
        except Exception as exc:  # noqa: BLE001 - 单只失败不影响整体扫描
            errors.append({"code": code, "error": str(exc)})
    with _PREFETCH_LOCK:
        _PREFETCH_TEXTS.clear()
        _PREFETCH_FRAMES.clear()
        _PREFETCH_ERRORS.clear()

    def sort_key(x):
        # 命中优先，按状态优先级再按贴近程度；未命中按 |bias| 从近到远
        return (0 if x["hit"] else 1,
                _STATUS_PRIORITY.get(x["status"], 9),
                abs(x["bias"]) if x["bias"] is not None else 999)

    items.sort(key=sort_key)
    hits = [x for x in items if x["hit"]]
    dates = [x["date"] for x in items if x["date"]]
    return {
        "ma_window": MA_WINDOW,
        "threshold": threshold,
        "ma_pattern_windows": list(MA_PATTERN_WINDOWS),
        "ma_convergence_threshold": MA_CONVERGENCE_THRESHOLD,
        "ma_pattern_rule": MA_PATTERN_RULE_TEXT,
        "as_of": max(dates) if dates else None,
        "universe_size": len(selected),
        "hit_count": len(hits),
        "crossing_count": sum(1 for x in items if x["status"] in ("below_approaching", "just_above")),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "pool": pool_meta,
        "hits": hits,
        "items": items,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# 每日自动更新 + 微信报告
# ---------------------------------------------------------------------------
REPORT_PATH = RADAR_CACHE_DIR / "_report.json"
REPORT_HIT_LIMIT = 15

# 报告中的分组顺序：先「即将上穿」，再「刚站上年线」，最后贴近年线上/下方
_STATUS_SECTIONS = (
    ("below_approaching", "🚀 即将上穿（年线下方向上靠近）", "#c0392b", "#fef2f2"),
    ("just_above", "✅ 刚站上年线", "#b45309", "#fff7ed"),
    ("above", "📈 年线上方贴近", "#1d4ed8", "#eff6ff"),
    ("below", "📉 年线下方贴近", "#475569", "#f8fafc"),
)


def _pct_text(v) -> str:
    if v is None:
        return "—"
    return f"{float(v) * 100:+.2f}%"


def _amount_text(v) -> str:
    if not v:
        return "—"
    v = float(v)
    if v >= 1e8:
        return f"{v / 1e8:.1f}亿"
    if v >= 1e4:
        return f"{v / 1e4:.0f}万"
    return f"{v:.0f}元"


def _compact_hit(x: dict, new_codes: set[str]) -> dict:
    return {
        "code": x.get("code"),
        "name": x.get("name"),
        "group": x.get("group"),
        "close": x.get("close"),
        "ma260": x.get("ma260"),
        "bias": x.get("bias"),
        "bias_change_20d": x.get("bias_change_20d"),
        "amount_20d": x.get("amount_20d"),
        "status": x.get("status"),
        "status_label": x.get("status_label"),
        "ma_pattern": x.get("ma_pattern"),
        "ma_pattern_label": x.get("ma_pattern_label"),
        "ma_spread": x.get("ma_spread"),
        "is_new": x.get("code") in new_codes,
    }


def _load_report() -> dict | None:
    try:
        raw = json.loads(REPORT_PATH.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) and raw.get("hits") is not None else None
    except Exception:  # noqa: BLE001 - 缓存缺失/损坏视为无缓存
        return None


def _write_report(report: dict) -> None:
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")


def build_report_markdown(r: dict) -> str:
    """生成企业微信 / Server酱 / 自定义 Webhook 用的 Markdown 日报。"""
    pool = r.get("pool") or {}
    counts = r.get("counts") or {}
    as_of = r.get("as_of") or "—"
    lines = [
        f"**数据截止**：{as_of} · 更新于 {r.get('generated_at', '—')}",
        f"**观察池**：{r.get('universe_size', 0)} 只（{pool.get('rule') or POOL_RULE_TEXT}）",
        f"**扫描口径**：|收盘 / MA{MA_WINDOW} − 1| ≤ ±{r.get('threshold', DEFAULT_THRESHOLD) * 100:.1f}%"
        f" + 均线形态硬条件（{MA_PATTERN_RULE_TEXT}）"
        f" · 命中 **{r.get('hit_count', 0)}** 只"
        f"（即将上穿 {counts.get('below_approaching', 0)} · 刚站上年线 {counts.get('just_above', 0)}）",
    ]
    new_hits = [h for h in r.get("hits", []) if h.get("is_new")]
    exited = r.get("exited") or []
    if new_hits:
        lines.append("**🆕 较上次新进**：" + "、".join(f"{h['name']}（{h['code']}）" for h in new_hits))
    if exited:
        lines.append("**↩ 较上次退出**：" + "、".join(f"{h['name']}（{h['code']}）" for h in exited))
    lines.append("")

    hits = r.get("hits") or []
    if hits:
        remain = REPORT_HIT_LIMIT
        for status, label, _accent, _tint in _STATUS_SECTIONS:
            group = [h for h in hits if h.get("status") == status]
            if not group:
                continue
            lines.append(f"**{label}**（{len(group)} 只）")
            for h in group[:remain]:
                new_tag = "🆕 " if h.get("is_new") else ""
                lines.append(
                    f"- {new_tag}**{h['name']}**（{h['code']}）· {h.get('group') or '其他'}"
                    f" · {h.get('ma_pattern_label') or '均线达标'}"
                    f" · 偏离 {_pct_text(h.get('bias'))} · 20日均额 {_amount_text(h.get('amount_20d'))}"
                )
            remain = max(0, remain - len(group))
            lines.append("")
        if r.get("hit_count", 0) > REPORT_HIT_LIMIT:
            lines.append(f"*其余 {r['hit_count'] - REPORT_HIT_LIMIT} 只命中未列出，详见牛市雷达页面。*")
            lines.append("")
    else:
        lines.append(
            f"今日没有 ETF 同时满足「年线 ±{r.get('threshold', DEFAULT_THRESHOLD) * 100:.1f}% 附近」"
            "与「均线多头排列 / 粘合」的硬性条件。"
        )
        nearest = r.get("nearest") or []
        if nearest:
            lines.append("**最接近年线的 5 只**：")
            for x in nearest:
                lines.append(
                    f"- {x['name']}（{x['code']}）· 偏离 {_pct_text(x.get('bias'))} · {x.get('status_label', '')}"
                )
        lines.append("")
    if r.get("errors"):
        lines.append(f"⚠ 本次有 {len(r['errors'])} 只 ETF 行情更新失败，已沿用缓存或跳过。")
        lines.append("")
    lines.append("仅供研究参考，不构成投资建议 · 牛市雷达")
    return "\n".join(lines)


def build_report_html(r: dict) -> str:
    """生成 PushPlus（template=html）用的卡片式日报，纯内联样式适配微信服务号。"""
    esc = html_lib.escape
    pool = r.get("pool") or {}
    counts = r.get("counts") or {}
    as_of = r.get("as_of") or "—"
    th = r.get("threshold", DEFAULT_THRESHOLD) * 100
    parts = [
        '<div style="font-family:-apple-system,BlinkMacSystemFont,\'PingFang SC\','
        '\'Helvetica Neue\',Arial,sans-serif;color:#1f2937;font-size:14px;line-height:1.7;'
        'max-width:640px;margin:0 auto">',
        '<div style="background:#1e3a8a;color:#ffffff;padding:16px 18px;border-radius:10px">',
        '<div style="font-size:18px;font-weight:700;letter-spacing:.3px">📡 牛市雷达 · 年线附近扫描</div>',
        f'<div style="font-size:12px;opacity:.85;margin-top:6px">数据截止 {esc(str(as_of))} · '
        f'观察池 {r.get("universe_size", 0)} 只 · 阈值 ±{th:.1f}% · 均线多头排列/粘合</div>',
        "</div>",
    ]

    def stat(label: str, value, color: str) -> str:
        return (
            '<div style="flex:1;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;'
            'padding:8px 6px;text-align:center">'
            f'<div style="font-size:11px;color:#64748b">{esc(label)}</div>'
            f'<div style="font-size:20px;font-weight:700;color:{color};line-height:1.3">{value}</div>'
            "</div>"
        )

    parts += [
        '<div style="display:flex;gap:8px;margin-top:14px">',
        stat("命中年线附近", r.get("hit_count", 0), "#b91c1c"),
        stat("即将上穿", counts.get("below_approaching", 0), "#c0392b"),
        stat("刚站上年线", counts.get("just_above", 0), "#b45309"),
        "</div>",
    ]

    new_hits = [h for h in r.get("hits", []) if h.get("is_new")]
    exited = r.get("exited") or []
    if new_hits or exited:
        notes = []
        if new_hits:
            notes.append("🆕 新进：" + "、".join(esc(f"{h['name']}（{h['code']}）") for h in new_hits))
        if exited:
            notes.append("↩ 退出：" + "、".join(esc(f"{h['name']}（{h['code']}）") for h in exited))
        parts.append(
            '<div style="background:#fffbeb;border:1px solid #fde68a;border-radius:8px;'
            'padding:9px 12px;margin-top:12px;font-size:12px;color:#92400e">'
            + "<br/>".join(notes) + "</div>"
        )

    hits = r.get("hits") or []
    if hits:
        remain = REPORT_HIT_LIMIT
        for status, label, accent, tint in _STATUS_SECTIONS:
            group = [h for h in hits if h.get("status") == status]
            if not group or remain <= 0:
                continue
            rows_html = []
            for h in group[:remain]:
                new_tag = (
                    '<span style="display:inline-block;background:#fee2e2;color:#b91c1c;'
                    'padding:1px 5px;border-radius:4px;font-size:10px;margin-right:4px">NEW</span>'
                    if h.get("is_new") else ""
                )
                bias_color = "#b91c1c" if (h.get("bias") or 0) >= 0 else "#15803d"
                rows_html.append(
                    '<tr>'
                    f'<td style="padding:6px 0;border-bottom:1px solid #f1f5f9">{new_tag}'
                    f'<b>{esc(str(h.get("name")))}</b> '
                    f'<span style="color:#94a3b8;font-size:12px">{esc(str(h.get("code")))}</span>'
                    f'<div style="font-size:11px;color:#64748b;margin-top:1px">{esc(str(h.get("group") or "其他"))}'
                    f' · {esc(str(h.get("ma_pattern_label") or "均线达标"))}'
                    f' · 20日均额 {esc(_amount_text(h.get("amount_20d")))}</div></td>'
                    f'<td style="padding:6px 0;border-bottom:1px solid #f1f5f9;text-align:right;'
                    f'font-weight:700;color:{bias_color};white-space:nowrap">{esc(_pct_text(h.get("bias")))}</td>'
                    "</tr>"
                )
            remain = max(0, remain - len(group))
            parts += [
                f'<div style="border:1px solid #e2e8f0;border-radius:10px;padding:12px 14px;'
                f'margin-top:12px;background:#ffffff">',
                f'<div style="font-size:14px;font-weight:700;color:{accent};border-left:4px solid {accent};'
                f'padding-left:8px;margin-bottom:6px">{esc(label)}（{len(group)} 只）</div>',
                '<table style="width:100%;border-collapse:collapse;font-size:13px">'
                + "".join(rows_html) + "</table>",
                "</div>",
            ]
        if r.get("hit_count", 0) > REPORT_HIT_LIMIT:
            parts.append(
                f'<div style="font-size:12px;color:#64748b;margin-top:10px">'
                f'其余 {r["hit_count"] - REPORT_HIT_LIMIT} 只命中未列出，详见牛市雷达页面。</div>'
            )
    else:
        nearest = r.get("nearest") or []
        lines = "".join(
            f'<div style="padding:4px 0;border-bottom:1px solid #f1f5f9">'
            f'{esc(str(x.get("name")))} <span style="color:#94a3b8;font-size:12px">{esc(str(x.get("code")))}</span>'
            f' · 偏离 {esc(_pct_text(x.get("bias")))}</div>'
            for x in nearest
        )
        parts.append(
            '<div style="border:1px solid #e2e8f0;border-radius:10px;padding:12px 14px;'
            'margin-top:12px;background:#ffffff">'
            f'<div style="font-size:13px;color:#475569">今日没有 ETF 收盘价落在年线 ±{th:.1f}% 区间内。'
            + ("最接近年线的 5 只：" + lines if lines else "")
            + "</div></div>"
        )

    if r.get("errors"):
        parts.append(
            f'<div style="font-size:12px;color:#b45309;margin-top:10px">'
            f'⚠ 本次有 {len(r["errors"])} 只 ETF 行情更新失败，已沿用缓存或跳过。</div>'
        )
    parts += [
        '<div style="font-size:11px;color:#94a3b8;margin-top:14px;text-align:center">'
        f"更新于 {esc(str(r.get('generated_at', '—')))} · 仅供研究参考，不构成投资建议</div>",
        "</div>",
    ]
    return "".join(parts)


def _report_cache_fresh(cached: dict, now: datetime) -> bool:
    """判断当日缓存报告是否可直接复用。

    收盘后（>=15:05）生成的报告当日一直有效；盘中/早晨生成的报告只在 30 分钟内有效，
    既让推送失败重试复用缓存，也保证收盘后的定时任务会重新拉取当日最终收盘行情。
    """
    try:
        built = datetime.strptime(str(cached.get("generated_at")), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return False
    if built.hour > 15 or (built.hour == 15 and built.minute >= 5):
        return True
    return (now - built) <= timedelta(minutes=30)


def daily_report(threshold: float = DEFAULT_THRESHOLD, refresh: bool = True,
                 force: bool = False) -> dict:
    """刷新观察池与全部 ETF 日线，生成牛市雷达日报（标题/正文摘要/Markdown/HTML）。

    force=False 时同一天内重复调用直接复用当日已生成的报告缓存，避免推送失败重试
    或页面重复触发时反复刷新 200 只 ETF；force=True 强制重新拉取行情并重建报告。
    报告与上一次（不同数据截止日）的命中列表对比，标注新进/退出。
    """
    threshold = max(0.001, min(0.20, float(threshold)))
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    cached = _load_report()
    if (not force and cached
            and cached.get("generated_date") == today
            and abs(float(cached.get("threshold", 0)) - threshold) < 1e-9
            and cached.get("ma_pattern_rule") == MA_PATTERN_RULE_TEXT
            and _report_cache_fresh(cached, now)):
        return cached

    res = scan(threshold=threshold, refresh=refresh)
    hit_items = res.get("hits") or []
    cur_codes = {x["code"] for x in hit_items}
    prev = cached if (cached and cached.get("as_of") and cached.get("as_of") != res.get("as_of")) else None
    prev_hits = (prev or {}).get("hits") or []
    prev_codes = {h.get("code") for h in prev_hits if h.get("code")}
    new_codes = (cur_codes - prev_codes) if prev else set()

    hits = [_compact_hit(x, new_codes) for x in hit_items]
    exited = [
        {"code": h.get("code"), "name": h.get("name"), "bias": h.get("bias"),
         "status_label": h.get("status_label")}
        for h in prev_hits if h.get("code") not in cur_codes
    ] if prev else []
    counts = {key: 0 for key, *_ in _STATUS_SECTIONS}
    for h in hits:
        counts[h["status"]] = counts.get(h["status"], 0) + 1
    nearest = []
    if not hits:
        cand = [x for x in (res.get("items") or []) if x.get("bias") is not None]
        cand.sort(key=lambda x: abs(x["bias"]))
        nearest = [
            {"code": x["code"], "name": x["name"], "bias": x["bias"],
             "status_label": x.get("status_label")}
            for x in cand[:5]
        ]

    as_of = res.get("as_of") or today
    report = {
        "generated_date": today,
        "generated_at": res.get("generated_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "as_of": res.get("as_of"),
        "threshold": threshold,
        "ma_window": res.get("ma_window", MA_WINDOW),
        "ma_pattern_rule": res.get("ma_pattern_rule", MA_PATTERN_RULE_TEXT),
        "universe_size": res.get("universe_size", 0),
        "hit_count": res.get("hit_count", 0),
        "crossing_count": res.get("crossing_count", 0),
        "pool": res.get("pool") or {},
        "counts": counts,
        "hits": hits,
        "exited": exited,
        "prev_as_of": (prev or {}).get("as_of"),
        "nearest": nearest,
        "errors": [{"code": e.get("code"), "error": e.get("error")} for e in (res.get("errors") or [])],
    }
    report["title"] = f"📡 牛市雷达 · {as_of} ｜ 命中 {report['hit_count']} 只"
    report["markdown"] = build_report_markdown(report)
    report["html"] = build_report_html(report)
    _write_report(report)
    return report
