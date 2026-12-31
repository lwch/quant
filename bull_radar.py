"""
bull_radar.py - 牛市雷达：筛选「当前收盘价在 260 日线附近」的 ETF

口径
----
- 牛市候选定义：最新收盘价相对 260 交易日简单移动平均线的偏离度
  `bias = close / MA260 - 1` 满足 `|bias| <= threshold`（默认 ±3%，页面可调）。
- 在命中的基础上按「即将进入」的程度细分状态：
  below_approaching（年线下方贴近且向上靠近，最优先）、
  just_above（近 20 日刚上穿或刚站上，次优先）、
  above（年线上方贴近）、below（年线下方且未向上靠近）。
- 观察池为 config.BULL_RADAR_ETFS（主流宽基/行业场内 ETF），与交易白名单
  SECTOR_ETFS 完全隔离，不改变回测/模拟盘的白名单约束。
- 行情沿用 data.fetch_sina（全历史日线）并按 config.ETF_SPLITS 做拆分前复权，
  雷达缓存独立放在 data/cache/radar/，不污染主回测缓存。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pandas as pd

import config
import data

RADAR_CACHE_DIR = config.CACHE_DIR / "radar"
RADAR_CACHE_DIR.mkdir(parents=True, exist_ok=True)
MA_WINDOW = 260
DEFAULT_THRESHOLD = 0.03
SPARK_DAYS = 120
# A 股场内 ETF 单日涨跌幅上限 10%/20%，超过 20% 的跌幅只可能来自份额折算或大额除息。
# 按常见折算比例匹配后对折算日之前的价格前复权，避免 260 日线出现假跳空。
SPLIT_RATIOS = [0.2, 0.25, 1 / 3, 0.4, 0.5, 2 / 3, 0.75, 0.8]
SPLIT_DROP_LIMIT = 0.20


def _cache_path(code: str) -> Path:
    return RADAR_CACHE_DIR / f"{code}.csv"


def _split_path(code: str) -> Path:
    return RADAR_CACHE_DIR / f"{code}_splits.json"


def _read_splits(code: str) -> list[dict]:
    path = _split_path(code)
    if not path.exists():
        return []
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []


def _write_splits(code: str, events: list[dict]) -> None:
    _split_path(code).write_text(json.dumps(events, ensure_ascii=False), encoding="utf-8")


def restore_splits(df: pd.DataFrame) -> tuple[pd.DataFrame, list[dict]]:
    """自动检测并前复权还原份额折算（未复权源中超过 20% 的单日跌幅）。"""
    if df is None or df.empty:
        return df, []
    close = df["close"].astype(float)
    ratio = close / close.shift(1)
    events = []
    for dt, r in ratio[ratio < 1 - SPLIT_DROP_LIMIT].items():
        if pd.isna(r) or r <= 0:
            continue
        best = min(SPLIT_RATIOS, key=lambda x: abs(x - r))
        adj = best if abs(best - r) <= 0.06 else round(float(r), 4)
        events.append({
            "date": dt.strftime("%Y-%m-%d"),
            "ratio": round(adj, 4),
            "drop": round(float(r - 1.0), 4),
        })
    out = df.copy()
    for ev in events:
        ex = pd.Timestamp(ev["date"])
        for col in ("open", "high", "low", "close"):
            if col in out.columns:
                out.loc[out.index < ex, col] = out.loc[out.index < ex, col].astype(float) * ev["ratio"]
    return out, events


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


def load_history(code: str, refresh: bool = False) -> tuple[pd.DataFrame, str, list[dict]]:
    """读取单只 ETF 的全历史日线（已还原份额折算），返回 (df, source, splits)。"""
    cached = _read_cache(code)
    today = pd.Timestamp.today().normalize()
    # 覆盖周末与长假：缓存最新日距今天不超过 10 天即视为最新
    fresh = (cached is not None and not cached.empty
             and cached.index.max() >= today - pd.Timedelta(days=10))
    if fresh and not refresh:
        return cached, "cache", _read_splits(code)
    try:
        raw = data.fetch_sina(code, "2000-01-01", "2100-01-01")
        raw = data.apply_splits(raw, code)
        raw, splits = restore_splits(raw)
        _write_cache(code, raw)
        _write_splits(code, splits)
        return raw, "sina", splits
    except Exception as exc:  # noqa: BLE001 - 网络失败时退回旧缓存
        if cached is not None and not cached.empty:
            return cached, "cache_stale", _read_splits(code)
        raise RuntimeError(f"{code} 行情获取失败：{exc}") from exc


def _analyze(code: str, spec: dict, threshold: float, refresh: bool) -> dict:
    df, source, splits = load_history(code, refresh)
    close = df["close"].astype(float)
    ma = close.rolling(MA_WINDOW, min_periods=MA_WINDOW).mean()
    ma20 = close.rolling(20, min_periods=20).mean()
    last_date = close.index[-1]
    item = {
        "code": code,
        "name": spec["name"],
        "group": spec["group"],
        "date": last_date.strftime("%Y-%m-%d"),
        "source": source,
        "close": round(float(close.iloc[-1]), 4),
        "ma260": None,
        "bias": None,
        "short_bias": None,
        "bias_change_20d": None,
        "crossed_up_20d": False,
        "status": "insufficient",
        "status_label": "上市不足260日",
        "hit": False,
        "splits": splits,
        "spark": {"dates": [], "close": [], "ma260": []},
    }
    if pd.isna(ma.iloc[-1]):
        return item

    cur_close = float(close.iloc[-1])
    cur_ma = float(ma.iloc[-1])
    bias = cur_close / cur_ma - 1.0
    short_bias = cur_close / float(ma20.iloc[-1]) - 1.0 if not pd.isna(ma20.iloc[-1]) else None

    # 20 日前偏离度：判断是「从下向上靠近年线」还是「从上方回落」
    prev_bias = None
    if len(close) > 20 and not pd.isna(ma.iloc[-21]) and float(ma.iloc[-21]) > 0:
        prev_bias = float(close.iloc[-21]) / float(ma.iloc[-21]) - 1.0
    bias_change = bias - prev_bias if prev_bias is not None else None

    # 近 20 个交易日是否出现由下向上穿越年线
    recent = pd.DataFrame({"c": close.iloc[-21:], "m": ma.iloc[-21:]}).dropna()
    crossed_up = bool(((recent["c"].shift(1) < recent["m"].shift(1))
                       & (recent["c"] >= recent["m"])).any()) if len(recent) >= 2 else False

    hit = abs(bias) <= threshold
    if not hit:
        status = "confirmed_bull" if bias > threshold else "bearish"
        label = "已站上年线" if bias > threshold else "年线下方"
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
    "confirmed_bull": 4,
    "bearish": 5,
    "insufficient": 6,
}


def scan(threshold: float = DEFAULT_THRESHOLD,
         refresh: bool = False,
         codes: list[str] | None = None) -> dict:
    """扫描观察池，返回命中与全部结果。"""
    threshold = max(0.001, min(0.20, float(threshold)))
    universe = config.BULL_RADAR_ETFS
    selected = [c for c in (codes or universe.keys()) if c in universe]
    if not selected:
        selected = list(universe.keys())

    items, errors = [], []
    for code in selected:
        try:
            items.append(_analyze(code, universe[code], threshold, refresh))
        except Exception as exc:  # noqa: BLE001 - 单只失败不影响整体扫描
            errors.append({"code": code, "error": str(exc)})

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
        "as_of": max(dates) if dates else None,
        "universe_size": len(selected),
        "hit_count": len(hits),
        "crossing_count": sum(1 for x in items if x["status"] in ("below_approaching", "just_above")),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "hits": hits,
        "items": items,
        "errors": errors,
    }
