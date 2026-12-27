"""
data.py - 数据层：akshare 拉取 + 本地缓存 + 合成演示数据降级

数据来源优先级
--------------
1. 本地缓存（若存在且允许）
2. akshare 实时拉取（真实行情，前复权日线）
3. 合成演示数据（仅当 akshare 不可用/拉取失败且 allow_synthetic=True）

重要说明
--------
合成数据是通过几何布朗运动生成的 **模拟数据**，唯一用途是验证系统功能与回测流程是否跑通。
它 **不是真实行情**，**不可用于任何投资决策**。所有输出都会明确标注 source="synthetic"。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

import config

_COLUMN_MAP = {
    "日期": "date",
    "开盘": "open",
    "收盘": "close",
    "最高": "high",
    "最低": "low",
    "成交量": "volume",
    "成交额": "amount",
}

_REQUIRED = ["open", "high", "low", "close", "volume"]


def _normalize(df: pd.DataFrame) -> pd.DataFrame:
    """把 akshare 返回的中文列 DataFrame 标准化为 DatetimeIndex + 英文列。"""
    df = df.rename(columns=_COLUMN_MAP).copy()
    if "date" not in df.columns:
        raise ValueError(f"数据缺少日期列，实际列：{list(df.columns)}")
    df["date"] = pd.to_datetime(df["date"])
    df = df.set_index("date").sort_index()
    for col in _REQUIRED:
        if col not in df.columns:
            raise ValueError(f"数据缺少必要列 {col}，实际列：{list(df.columns)}")
    df = df[_REQUIRED].astype(float)
    df = df[df["close"] > 0]
    return df


def fetch_akshare(code: str, start: str, end: str, adjust: str = "hfq") -> pd.DataFrame:
    """从 akshare 拉取单只 ETF 前复权日线。"""
    import akshare as ak  # 延迟导入，网络不可用时不影响其他功能

    raw = ak.fund_etf_hist_em(
        symbol=str(code),
        period="daily",
        start_date=str(start).replace("-", ""),
        end_date=str(end).replace("-", ""),
        adjust=adjust,
    )
    if raw is None or raw.empty:
        raise ValueError(f"akshare 未返回 {code} 的行情数据")
    return _normalize(raw)


def _sina_symbol(code: str) -> str:
    """新浪 ETF 代码前缀：5/6 开头为沪市，1/0/3 开头为深市。"""
    code = str(code)
    return ("sh" if code.startswith(("5", "6")) else "sz") + code


def fetch_sina(code: str, start: str, end: str) -> pd.DataFrame:
    """
    从新浪财经拉取 ETF 日线（真实行情，未复权）作为东财限流时的备用源。

    注意：新浪接口返回未复权价格，分红除权日可能出现价格跳空；
    元数据会标注实际使用的数据源，便于解读回测结果。
    """
    import akshare as ak

    raw = ak.fund_etf_hist_sina(symbol=_sina_symbol(code))
    if raw is None or raw.empty:
        raise ValueError(f"新浪未返回 {code} 的行情数据")
    # 返回全历史：缓存始终存全量，切片到请求区间由调用方负责，
    # 这样缓存不会因一次窄区间回测被截断，后续任意区间都能命中。
    return _normalize(raw)


def _cache_path(code: str) -> Path:
    return config.CACHE_DIR / f"{code}.csv"


def _source_map_path() -> Path:
    return config.CACHE_DIR / "_sources.json"


def _read_source_map() -> dict:
    """读取缓存来源映射，保证报告的数据源标注在多轮运行后仍准确。"""
    path = _source_map_path()
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_source_map(mapping: dict) -> None:
    _source_map_path().write_text(
        json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _read_cache(code: str) -> pd.DataFrame | None:
    path = _cache_path(code)
    if not path.exists():
        return None
    try:
        df = pd.read_csv(path, index_col="date", parse_dates=True)
        return _normalize(df.reset_index())
    except Exception:
        return None


def _write_cache(code: str, df: pd.DataFrame) -> None:
    df.to_csv(_cache_path(code), encoding="utf-8")


# ---------------------------------------------------------------------------
# 前复权换算
# ---------------------------------------------------------------------------
def load_full_history(code: str) -> tuple[pd.DataFrame, str]:
    """
    读取单只 ETF 的**全历史**未复权行情（优先本地缓存），返回 (df, source)。

    K 线前复权必须基于全历史计算：若只加载用户选中的区间，而区间结束日
    早于某笔分红，复权因子会误取区间最后一天的收盘价作为除息前价格。
    """
    valid, _ = config.validate_codes([code])
    if not valid:
        raise ValueError(f"非白名单 ETF 代码：{code}")
    code = valid[0]
    cached = _read_cache(code)
    if cached is not None and not cached.empty:
        return cached, _read_source_map().get(code, "cache")
    # 无缓存时拉新浪全历史（稳定、不受东财限流影响）
    raw = fetch_sina(code, "2000-01-01", "2100-01-01")
    if config.DATA_CONFIG["use_cache"]:
        _write_cache(code, raw)
        source_map = _read_source_map()
        source_map[code] = "sina"
        _write_source_map(source_map)
    return raw, "sina"


def to_qfq(
    df: pd.DataFrame,
    code: str,
    dividends: list[dict] | None = None,
) -> pd.DataFrame:
    """
    把未复权 OHLCV 换算为前复权（最新价不变，历史价按现金分红向下调整）。

    公式（与国内行情软件一致）：
        除权参考价 = 除息前一日收盘价 - 每份现金分红
        复权因子   = 除权参考价 / 除息前一日收盘价
        除息日之前的历史价 ×= 该因子（多次分红累乘）

    注意：
    - 只用于 K 线展示。回测引擎仍用未复权价成交 + 除息日现金入账，
      两套口径的收益结果一致，避免出现「假回撤」。
    - 成交量不调整（现金分红不改变份额）。
    - 若配置的分红事件早于数据起点，自动跳过。
    """
    if df is None or df.empty:
        return df
    # 先还原份额拆分（如 512800 的 1:2 拆分），再处理现金分红
    out = apply_splits(df, code)
    events = dividends if dividends is not None else config.ETF_DIVIDENDS.get(str(code), [])
    if not events:
        return out

    factor = pd.Series(1.0, index=out.index)
    for ev in events:
        ex = pd.Timestamp(ev["ex_date"])
        before = out.index[out.index < ex]
        if len(before) == 0:
            continue
        prev_close = float(out.loc[before[-1], "close"])
        cash = float(ev["per_share"])
        if prev_close <= 0 or cash <= 0:
            continue
        ratio = (prev_close - cash) / prev_close
        if ratio <= 0:
            continue
        factor.loc[out.index < ex] *= ratio

    for col in ("open", "high", "low", "close"):
        if col in out.columns:
            out[col] = out[col].astype(float) * factor
    return out


def apply_splits(df: pd.DataFrame, code: str) -> pd.DataFrame:
    """把未复权行情按份额拆分事件前复权（拆分日之前价格 × ratio），仅用于 K 线展示。

    回测采用「真实份额口径」：load_universe() 保留原始未复权价，由引擎在拆分日
    显式把持仓份额 ×(1/ratio)、成本与峰值 ×ratio，成交价与份额均为当时真实值。
    K 线图则用本函数做前复权，使拆分前后价格连续；_serialize_result 按同一天
    复权因子给出 price_qfq，保证调仓点与操作详情和 K 线坐标一致。

    自带「是否已复权」检测：若拆分日前后价格已连续（无腰斩），则跳过，
    避免对东财前复权数据或已校正缓存重复复权。成交量不调整（拆分不改变总资产）。
    """
    if df is None or df.empty:
        return df
    events = config.ETF_SPLITS.get(str(code), [])
    if not events:
        return df.copy()

    out = df.copy()
    for ev in events:
        ex = pd.Timestamp(ev["ex_date"])
        ratio = float(ev["ratio"])
        before = out.index[out.index < ex]
        after = out.index[out.index >= ex]
        if len(before) == 0 or len(after) == 0:
            continue
        prev_close = float(out.loc[before[-1], "close"])
        ex_close = float(out.loc[after[0], "close"])
        if prev_close <= 0 or ex_close <= 0:
            continue
        # 若拆分日前后价格连续（比值 < 1.5），说明数据已前复权，跳过
        if prev_close / ex_close < 1.5:
            continue
        for col in ("open", "high", "low", "close"):
            if col in out.columns:
                out.loc[out.index < ex, col] = out.loc[out.index < ex, col].astype(float) * ratio
    return out


# ---------------------------------------------------------------------------
# 合成演示数据（仅供功能验证，非投资数据）
# ---------------------------------------------------------------------------
def generate_synthetic(
    codes: list[str],
    start: str,
    end: str,
    seed: int = 20260101,
) -> dict[str, pd.DataFrame]:
    """
    生成合成演示数据：共同市场因子 + 行业特异因子，制造轮动特征。

    警告：该数据为随机模拟，不是真实行情，仅用于验证回测系统能否正常运行。
    """
    dates = pd.bdate_range(start=start, end=end)
    n = len(dates)
    rng = np.random.default_rng(seed)

    # 共同市场因子（牛熊周期）
    t = np.linspace(0, 6 * np.pi, n)
    market_drift = 0.0002 + 0.0004 * np.sin(t / 3)
    market = rng.normal(market_drift, 0.011, n)

    data: dict[str, pd.DataFrame] = {}
    for i, code in enumerate(codes):
        # 每个行业不同的漂移与波动，制造轮动差异
        drift = rng.normal(0.00015, 0.00035)
        vol = rng.uniform(0.008, 0.017)
        beta = rng.uniform(0.6, 1.3)
        idio = rng.normal(0, vol, n)
        ret = beta * market + idio + drift

        close = 100.0 * np.exp(np.cumsum(ret))
        # 用日内波动构造 open/high/low
        intraday = np.abs(rng.normal(0, 0.006, n))
        open_ = close * (1 + rng.normal(0, 0.003, n))
        high = np.maximum(open_, close) * (1 + intraday)
        low = np.minimum(open_, close) * (1 - intraday)
        volume = rng.integers(2_000_00, 2_000_000, n).astype(float)

        data[code] = pd.DataFrame(
            {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
            index=dates,
        )
    return data


# ---------------------------------------------------------------------------
# 统一加载入口
# ---------------------------------------------------------------------------
def load_universe(
    codes: list[str] | None = None,
    start: str | None = None,
    end: str | None = None,
    allow_synthetic: bool | None = None,
) -> tuple[dict[str, pd.DataFrame], dict]:
    """
    加载白名单 ETF 行情，返回 (数据字典, 元数据)。

    数据字典：{code: DataFrame(DatetimeIndex, open/high/low/close/volume)}
    元数据：包含 source / 抓取时点 / 被拒绝代码 / 是否合成等关键信息，供报告标注。
    """
    cfg = config.DATA_CONFIG
    codes = list(codes) if codes else list(config.SECTOR_ETFS.keys())
    start = start or cfg["start"]
    end = end or cfg["end"]
    allow_synthetic = cfg["synthetic_fallback"] if allow_synthetic is None else allow_synthetic

    valid, rejected = config.validate_codes(codes)
    if rejected:
        raise ValueError(
            f"检测到非白名单 ETF 代码，已拒绝：{rejected}。"
            f"系统仅允许交易白名单内的 ETF：{list(config.SECTOR_ETFS.keys())}"
        )
    if not valid:
        raise ValueError("标的池为空")

    data: dict[str, pd.DataFrame] = {}
    errors: dict[str, str] = {}
    missing: list[str] = []
    fetch_log: dict[str, str] = {}
    eastmoney_blocked = False
    source_map = _read_source_map()

    req_start, req_end = pd.Timestamp(start), pd.Timestamp(end)
    for code in valid:
        df = None
        raw_full = None
        if cfg["use_cache"]:
            cached = _read_cache(code)
            # 缓存存的是全历史，只要延伸到请求结束日即命中。
            # 起点不要求覆盖：部分标的是在请求起始日之后才上市的，其缓存最早
            # 只能到自身上市日，这是数据本身的边界，不是缓存失效。
            if (cached is not None and not cached.empty
                    and cached.index.max() >= req_end):
                df = cached.loc[(cached.index >= start) & (cached.index <= end)]
                fetch_log[code] = source_map.get(code, "cache")
        if df is None:
            # 优先东财前复权；一旦触发限流，后续标的直接走新浪，避免延长封禁
            if not eastmoney_blocked:
                try:
                    raw_full = fetch_akshare(code, start, end, cfg["adjust"])
                    fetch_log[code] = "akshare_hfq"
                except Exception as exc:  # noqa: BLE001 - 网络/接口异常统一降级
                    errors[code] = f"{type(exc).__name__}: {exc}"
                    if any(k in str(exc) for k in ("RateLimit", "限流", "断开")):
                        eastmoney_blocked = True
            if raw_full is None:
                try:
                    raw_full = fetch_sina(code, start, end)
                    fetch_log[code] = "sina"
                except Exception as exc:  # noqa: BLE001
                    errors[code] = (errors.get(code, "") + f" | sina: {type(exc).__name__}: {exc}").strip(" |")
            if raw_full is not None and not raw_full.empty:
                # 缓存写全量历史，后续任意区间回测都能命中
                if cfg["use_cache"]:
                    _write_cache(code, raw_full)
                    source_map[code] = fetch_log[code]
                df = raw_full.loc[(raw_full.index >= start) & (raw_full.index <= end)]
        if df is not None and not df.empty:
            data[code] = df

    # 部分或全部失败 → 合成降级（最后手段）
    if len(data) < len(valid):
        missing = [c for c in valid if c not in data]
        if allow_synthetic:
            synth = generate_synthetic(missing, start, end, cfg["synthetic_seed"])
            for c in synth:
                fetch_log[c] = "synthetic"
            data.update(synth)
        else:
            raise RuntimeError(f"以下标的行情获取失败且未允许合成降级：{missing}，错误：{errors}")

    if cfg["use_cache"]:
        _write_source_map(source_map)

    used = set(fetch_log.values())
    if "synthetic" in used:
        source = "synthetic" if len(used) == 1 else "mixed_with_synthetic"
    elif "sina" in used and "akshare_hfq" in used:
        source = "mixed"
    elif "sina" in used:
        source = "sina"
    elif "akshare_hfq" in used:
        source = "akshare"
    else:
        source = "cache"

    # 保留原始未复权价（含份额拆分日的自然腰斩）：回测引擎在拆分日按
    # config.ETF_SPLITS 显式把持仓份额 ×(1/ratio)、成本与峰值 ×ratio，
    # 因此成交价/份额是真实口径，而净值曲线连续、无假回撤。
    # K 线展示用的前复权由 to_qfq()（含 apply_splits）单独处理。

    # 对齐交易日：取所有标的日期「并集」，实现 point-in-time 标的池。
    # 某标的上市前无数据 → 用 NaN 填充，引擎与策略会跳过，不会用未来数据，
    # 也不会因为一个晚上市标的把整个回测区间拖到它上市之后。
    # 这样选 2019~2025 全标的池时，早期只有已上市的标的参与，新标的上市后自动加入。
    all_dates = None
    for df in data.values():
        idx = df.index
        all_dates = idx if all_dates is None else all_dates.union(idx)
    all_dates = pd.DatetimeIndex(sorted(all_dates)) if all_dates is not None else pd.DatetimeIndex([])
    # 价格前向填充（上市后遇停牌仍有价用于估值），成交量填 0；上市前的开头仍为 NaN，
    # 由引擎/策略跳过，绝不构造不存在的历史价格。
    aligned = {}
    for c, df in data.items():
        d = df.reindex(all_dates)
        for col in ("open", "high", "low", "close"):
            d[col] = d[col].ffill()
        d["volume"] = d["volume"].fillna(0.0)
        aligned[c] = d
    data = aligned

    meta = {
        "source": source,
        "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "start": str(all_dates.min().date()) if len(all_dates) else start,
        "end": str(all_dates.max().date()) if len(all_dates) else end,
        "trading_days": len(all_dates),
        "codes": valid,
        "names": {c: config.SECTOR_ETFS[c] for c in valid},
        "rejected": rejected,
        "errors": errors,
        "synthetic_codes": [c for c, s in fetch_log.items() if s == "synthetic"],
        "fetch_log": fetch_log,
        "is_synthetic": "synthetic" in used,
        "adjust_note": (
            "未复权价格（新浪源），分红除权日可能出现价格跳空。"
            if "sina" in used else
            "前复权价格（东财源）。" if "akshare_hfq" in used else "本地缓存数据。"
        ),
        "note": (
            "合成数据为随机模拟，仅用于系统功能验证，非真实行情，不可用于投资决策。"
            if "synthetic" in used
            else "真实行情，具体来源与复权方式见 source / adjust_note 字段。"
        ),
    }
    return data, meta


def save_meta(meta: dict, path: Path | None = None) -> Path:
    """把数据元数据写入 JSON，便于追溯来源与时点。"""
    path = path or config.OUTPUT_DIR / "data_meta.json"
    path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
