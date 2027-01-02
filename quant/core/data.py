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
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from quant.core import config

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


def fetch_open_fund(code: str, start: str = "2000-01-01", end: str = "2100-01-01") -> pd.DataFrame:
    """
    从 akshare 拉取场外开放式基金全历史净值，并还原为「分红再投复权净值」。

    场外基金无盘中 OHLC，只有每日单位净值/累计净值：
      - 单位净值：除息日会自然下跌，反映现金分红离场；
      - 累计净值：单位净值 + 累计每份分红（不加再投）；
      - 两者差值 d = 累计净值 - 单位净值，其日增量 Δd 即当日每份分红。

    按每日总回报率 r_t = (单位净值_t + Δd_t) / 单位净值_{t-1} - 1 连乘，
    得到分红再投口径的复权净值，作为回测成交价与 K 线展示价。
    其 open/high/low/close 均为当日复权净值，volume=1 表示当日已公布净值（供引擎
    判断是否可申赎；未公布净值的交易日由估值前向填充但不成交）；按 T+1 日净值成交。
    """
    import akshare as ak

    # 东财净值接口偶发限流/超时，重试一次可显著降低偶发失败
    unit = cum = None
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            unit = ak.fund_open_fund_info_em(symbol=str(code), indicator="单位净值走势")
            cum = ak.fund_open_fund_info_em(symbol=str(code), indicator="累计净值走势")
            if unit is not None and not unit.empty and cum is not None and not cum.empty:
                break
            last_exc = ValueError(f"akshare 未返回 {code} 的基金净值数据")
        except Exception as exc:  # noqa: BLE001 - 记录后重试
            last_exc = exc
        if attempt == 0:
            time.sleep(1.5)
    if unit is None or unit.empty or cum is None or cum.empty:
        raise ValueError(f"akshare 未返回 {code} 的基金净值数据") from last_exc
    df = unit.merge(cum, on="净值日期", how="inner")
    df["净值日期"] = pd.to_datetime(df["净值日期"])
    df = df.set_index("净值日期").sort_index()
    for col in ("单位净值", "累计净值"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["单位净值", "累计净值"])
    df = df[df["单位净值"] > 0]
    if df.empty:
        raise ValueError(f"{code} 的净值数据为空")

    dividend = (df["累计净值"] - df["单位净值"]).diff().fillna(0.0).clip(lower=0.0)
    # 同步落盘分红事件（仅用于页面/报告展示，回测收益已含在复权净值中，不重复入账）
    _write_fund_dividends(code, dividend[dividend > 1e-4])
    total_ret = (df["单位净值"] + dividend) / df["单位净值"].shift(1) - 1.0
    total_ret = total_ret.fillna(0.0).clip(lower=-0.99)
    nav = float(df["单位净值"].iloc[0]) * (1.0 + total_ret).cumprod()
    out = pd.DataFrame({
        "open": nav, "high": nav, "low": nav, "close": nav,
        "volume": 1.0,  # 1 = 当日已公布净值，可申赎；0 = 未公布净值（仅估值填充）
    }, index=df.index)
    out.index.name = "date"
    return out.loc[(out.index >= pd.Timestamp(start)) & (out.index <= pd.Timestamp(end))]


def _fund_dividend_path(code: str) -> Path:
    return config.CACHE_DIR / f"{code}_dividends.json"


def _write_fund_dividends(code: str, div: pd.Series) -> None:
    """把场外基金分红事件落盘，供展示用（不参与引擎现金入账）。"""
    events = [
        {"date": str(ts.date()), "per_share": round(float(v), 4)}
        for ts, v in div.items() if pd.notna(v) and float(v) > 1e-4
    ]
    try:
        _fund_dividend_path(code).write_text(
            json.dumps(events, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError:
        pass


def fund_dividend_events(code: str) -> list[tuple[pd.Timestamp, float]]:
    """返回场外基金全历史分红事件 [(除息日, 每份分红), ...]。

    分红已通过「分红再投复权净值」逐日计入收益，引擎不重复发放现金；
    本函数只供页面分红明细、K 线除息标记与报告披露使用。
    缓存文件缺失时重新拉取净值并重建。
    """
    code = config.normalize_code(code)
    if not config.is_fund(code):
        return []
    path = _fund_dividend_path(code)
    if not path.exists():
        try:
            fetch_open_fund(code)
        except Exception:  # noqa: BLE001 - 展示数据缺失不应中断回测
            return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    return [(pd.Timestamp(ev["date"]), float(ev["per_share"])) for ev in raw]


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
        raise ValueError(f"无效的 ETF 代码：{code}")
    code = valid[0]
    cached = _read_cache(code)
    if cached is not None and not cached.empty:
        return cached, _read_source_map().get(code, "cache")
    # 场外基金走净值接口；ETF 走新浪全历史（稳定、不受东财限流影响）
    if config.is_fund(code):
        raw = fetch_open_fund(code)
        source = "fund_nav"
    else:
        try:
            raw = fetch_sina(code, "2000-01-01", "2100-01-01")
        except Exception:  # noqa: BLE001 - 场内通道失败时尝试净值通道兜底
            raw = None
        source = "sina"
        if raw is None or raw.empty:
            # 全市场基金列表不可用（拉取失败且无缓存）时会漏识别场外基金，
            # 把它误送进新浪通道；此处回退净值通道兜底，自愈后按净值落缓存
            try:
                raw = fetch_open_fund(code)
                source = "fund_nav"
            except Exception:  # noqa: BLE001 - 两条通道都失败才向上抛错
                raw = None
        if raw is None or raw.empty:
            raise ValueError(f"未获取到 {code} 的行情数据（场内与基金净值通道均失败）")
    if config.DATA_CONFIG["use_cache"]:
        _write_cache(code, raw)
        source_map = _read_source_map()
        source_map[code] = source
        _write_source_map(source_map)
    return raw, source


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
    # 场外基金净值本身已是分红再投复权口径，无需二次复权
    if config.is_fund(code):
        return df.copy()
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
        if config.is_fund(i_code := codes[i]):
            # 场外基金只有日净值，无盘中波动与成交量（volume=1 表示当日净值已公布）
            open_ = high = low = close
            volume = np.ones(n, dtype=float)
        else:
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
# ---------------------------------------------------------------------------
# 最新交易日探测：用于定时推送前「按最新交易日补抓」
# ---------------------------------------------------------------------------
# 选沪深300ETF（510300）的新浪日线作为基准：成交最活跃、极少停牌，其最后一根
# K 线的日期即当前数据源已披露的最新交易日。内存缓存 5 分钟避免同一轮推送重复请求。
_LATEST_TD_CACHE: dict[str, object] = {"date": None, "at": 0.0}
_LATEST_TD_TTL = 300.0
_LATEST_TD_URL = (
    "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
    "?symbol=sh510300&scale=240&ma=no&datalen=5"
)


def latest_trade_date(refresh: bool = False) -> pd.Timestamp | None:
    """返回数据源已披露的最新交易日；接口异常或解析失败返回 None（调用方退回宽松判定）。"""
    now = time.time()
    cached = _LATEST_TD_CACHE.get("date")
    if (not refresh and isinstance(cached, pd.Timestamp)
            and now - float(_LATEST_TD_CACHE.get("at") or 0.0) < _LATEST_TD_TTL):
        return cached
    try:
        import requests

        r = requests.get(_LATEST_TD_URL, timeout=8, headers={"User-Agent": "Mozilla/5.0"})
        rows = r.json()
        if isinstance(rows, list) and rows:
            day = str(rows[-1].get("day") or "")[:10]
            ts = pd.Timestamp(day)
            if not pd.isna(ts):
                _LATEST_TD_CACHE.update(date=ts, at=now)
                return ts
    except Exception:  # noqa: BLE001 - 探测失败不阻断数据加载
        pass
    return None


def load_universe(
    codes: list[str] | None = None,
    start: str | None = None,
    end: str | None = None,
    allow_synthetic: bool | None = None,
    strict_latest: bool = False,
) -> tuple[dict[str, pd.DataFrame], dict]:
    """
    加载标的行情，返回 (数据字典, 元数据)。

    接受任意场内 ETF / 已配置场外基金代码（不设强制白名单），
    未传 codes 时使用默认标的池 SECTOR_ETFS。

    数据字典：{code: DataFrame(DatetimeIndex, open/high/low/close/volume)}
    元数据：包含 source / 抓取时点 / 是否合成等关键信息，供报告标注。

    strict_latest=True 时按「最新交易日」判定缓存：
    - 先探测数据源最新可得的交易日（见 latest_trade_date）；
    - 缓存的最后日期早于该交易日 → 视为过期，仅重新抓取这些缺失标的并写回缓存；
    - 缓存已覆盖最新交易日 → 直接复用，不重复请求；
    - 探测失败时退回原有的「覆盖近 7 天即视为最新」宽松规则。
    默认 False，回测页面仍走宽松规则，避免每次点击都触发网络请求。
    """
    cfg = config.DATA_CONFIG
    codes = list(codes) if codes else list(config.SECTOR_ETFS.keys())
    start = start or cfg["start"]
    end = end or cfg["end"]
    allow_synthetic = cfg["synthetic_fallback"] if allow_synthetic is None else allow_synthetic

    valid, rejected = config.validate_codes(codes)
    if not valid:
        raise ValueError("标的池为空")

    data: dict[str, pd.DataFrame] = {}
    errors: dict[str, str] = {}
    missing: list[str] = []
    fetch_log: dict[str, str] = {}
    eastmoney_blocked = False
    source_map = _read_source_map()
    target_day = latest_trade_date() if strict_latest else None
    refetched: list[str] = []

    req_start, req_end = pd.Timestamp(start), pd.Timestamp(end)
    today = pd.Timestamp.today().normalize()
    for code in valid:
        df = None
        raw_full = None
        cached = None
        if cfg["use_cache"]:
            cached = _read_cache(code)
            # 缓存存的是全历史，只要延伸到请求结束日即命中。
            # 起点不要求覆盖：部分标的是在请求起始日之后才上市的，其缓存最早
            # 只能到自身上市日，这是数据本身的边界，不是缓存失效。
            if cached is not None and not cached.empty:
                cache_end = cached.index.max()
                if strict_latest and target_day is not None:
                    # 严格模式：缓存须覆盖最新交易日（或至少覆盖请求结束日）
                    fresh = cache_end >= target_day or cache_end >= req_end
                else:
                    # 请求结束日在今天或之后（默认 end=当年末）时，当日行情尚未生成，
                    # 缓存覆盖到最近 7 天内即视为最新，避免每次回测都重复请求接口触发限流。
                    fresh = (cache_end >= req_end or
                             (req_end >= today and cache_end >= today - pd.Timedelta(days=7)))
                if fresh:
                    df = cached.loc[(cached.index >= start) & (cached.index <= end)]
                    fetch_log[code] = source_map.get(code, "cache")
                elif strict_latest:
                    refetched.append(code)
        if df is None:
            if config.is_fund(code):
                # 场外基金：按日净值拉取并还原分红再投复权净值
                try:
                    raw_full = fetch_open_fund(code)
                    fetch_log[code] = "fund_nav"
                except Exception as exc:  # noqa: BLE001
                    errors[code] = f"{type(exc).__name__}: {exc}"
            # 优先东财前复权；一旦触发限流，后续标的直接走新浪，避免延长封禁
            elif not eastmoney_blocked:
                try:
                    raw_full = fetch_akshare(code, start, end, cfg["adjust"])
                    fetch_log[code] = "akshare_hfq"
                except Exception as exc:  # noqa: BLE001 - 网络/接口异常统一降级
                    errors[code] = f"{type(exc).__name__}: {exc}"
                    if any(k in str(exc) for k in ("RateLimit", "限流", "断开", "_BrokerProtocolError")):
                        eastmoney_blocked = True
            if raw_full is None:
                try:
                    raw_full = fetch_sina(code, start, end)
                    fetch_log[code] = "sina"
                except Exception as exc:  # noqa: BLE001
                    errors[code] = (errors.get(code, "") + f" | sina: {type(exc).__name__}: {exc}").strip(" |")
            # 场内两条通道都失败，且该代码未被判定为基金 → 可能是全市场基金列表
            # 不可用时漏识别的场外基金，回退净值通道兜底（列表恢复后自动回到最优路径）
            if (raw_full is None or raw_full.empty) and not config.is_fund(code):
                try:
                    raw_full = fetch_open_fund(code)
                    fetch_log[code] = "fund_nav"
                except Exception as exc:  # noqa: BLE001
                    errors[code] = (errors.get(code, "") + f" | fund_nav: {type(exc).__name__}: {exc}").strip(" |")
            if raw_full is not None and not raw_full.empty:
                # 缓存写全量历史，后续任意区间回测都能命中
                if cfg["use_cache"]:
                    _write_cache(code, raw_full)
                    source_map[code] = fetch_log[code]
                df = raw_full.loc[(raw_full.index >= start) & (raw_full.index <= end)]
            elif cached is not None and not cached.empty:
                # 严格模式补抓失败（网络异常/数据源未更新）时沿用已有缓存，避免整条推送失败
                df = cached.loc[(cached.index >= start) & (cached.index <= end)]
                fetch_log[code] = source_map.get(code, "cache")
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
    elif "fund_nav" in used and len(used) == 1:
        source = "fund_nav"
    elif "fund_nav" in used and ("sina" in used or "akshare_hfq" in used):
        source = "mixed"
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
    # 场外基金只按交易日公布净值；若用户只勾选基金，仍需以 A 股交易日历为基准对齐，
    # 否则「仅勾选基金」与「全标的」的净值披露日集合不同，会算出不一致的回测结果。
    if any(config.is_fund(c) for c in valid):
        cal = _read_cache("159915")
        if cal is None or cal.empty:
            cal = _read_cache("512800")
        if cal is not None and not cal.empty:
            cal_idx = cal.index[(cal.index >= req_start) & (cal.index <= req_end)]
            all_dates = cal_idx if all_dates is None else all_dates.union(cal_idx)
    all_dates = pd.DatetimeIndex(sorted(all_dates)) if all_dates is not None else pd.DatetimeIndex([])
    # 价格前向填充（上市后遇停牌/基金未公布净值仍有价用于估值），成交量填 0；
    # 上市前的开头仍为 NaN，由引擎/策略跳过，绝不构造不存在的历史价格。
    # 场外基金用 volume=1 标记「当日已公布净值」：未公布的交易日（如建仓期按周披露）
    # 只沿用上一净值估值，不允许按旧净值申赎；引擎据此跳过这些日期的成交。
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
        "names": {c: config.etf_name(c) for c in valid},
        "rejected": rejected,
        "errors": errors,
        "synthetic_codes": [c for c, s in fetch_log.items() if s == "synthetic"],
        "fetch_log": fetch_log,
        "strict_latest": bool(strict_latest),
        "latest_trade_date": str(target_day.date()) if target_day is not None else None,
        "refetched_codes": refetched,
        "is_synthetic": "synthetic" in used,
        "adjust_note": (
            "场外基金分红再投复权净值，按 T+1 日净值成交（无盘中滑点）。"
            if "fund_nav" in used else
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
