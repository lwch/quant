"""
config.py - 全局配置与 ETF 标的池

标的池说明
----------
SECTOR_ETFS 为系统的**默认标的池**（首页标的池标签、默认全选与基准配置的来源），
系统不设强制白名单：数据层、策略层与回测层均接受任意场内 ETF / 已配置场外基金代码，
数据按需从行情源抓取；池外标的的简称由 etf_name() 回退为代码本身显示。

默认标的池：创业板ETF（159915）+ 银行ETF（512800）+ 红利低波100基金（016128，高抛低吸策略专用）。
016128 为景顺长城中证红利低波动100ETF发起联接A（场外指数基金，按日净值申赎），与场内 515100
跟踪同一指数；数据层按「分红再投复权净值」加载，引擎按 T+1 日净值成交、申购费 0.12%
（平台 1 折优惠，原费率 1.20%）、持有 <7 天赎回 1.5%、7~30 天 0.3%、≥30 天 0。
A 类无销售服务费，管理 0.50% + 托管 0.10%/年，长期持有费率低于 C 类（销售服务费 0.10%/年）。
如需调整默认池，只修改 SECTOR_ETFS 与 STRATEGY_PARAMS 中的 bear_code / code 即可；
策略展示标签、卖出原因文案、参数提示等会依据标的池动态生成。
"""

import json
import logging
import os
import re
import threading
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# 回测数据结束日默认到当年末（实际数据截止到数据源最新交易日），跨年自动跟随，无需手改
_YEAR_END = f"{datetime.now().year}-12-31"

# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------
# 仓库根目录：本文件位于 quant/core/ 下，parents[2] 即项目根（data/、output/、web/ 所在处）
BASE_DIR = Path(__file__).resolve().parents[2]
CACHE_DIR = BASE_DIR / "data" / "cache"
OUTPUT_DIR = BASE_DIR / "output"
CACHE_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

# 全局配置（交易费率与参数）与微信/调度配置同目录，Docker 下落在 /app/config 卷；
# 可用 GLOBAL_CONFIG_PATH 单独覆盖，WECHAT_CONFIG_PATH 决定默认配置目录。
GLOBAL_CONFIG_PATH = Path(
    os.environ.get("GLOBAL_CONFIG_PATH")
    or (
        Path(os.environ.get("WECHAT_CONFIG_PATH")
             or (BASE_DIR / "data" / "wechat_config.json")).parent
        / "global_config.json"
    )
)

# ---------------------------------------------------------------------------
# 标的池（默认标的池，非强制白名单）
# 键：6 位代码；值：简称
# 说明：创业板ETF + 银行ETF 为成长/防御轮动搭配；红利低波100基金（016128，场外）
#       用于「均线偏离高抛低吸」策略，按分红再投复权净值成交。
# 本表决定首页标的池标签、默认全选与基准配置的标的；系统不限制池外代码，
# 数据层/策略层/回测层均接受任意场内 ETF / 已配置场外基金，按需抓取行情。
# ---------------------------------------------------------------------------
SECTOR_ETFS = {
    "159915": "创业板ETF",       # 易方达创业板ETF，2011-12 上市
    "512800": "银行ETF",         # 华宝中证银行ETF，2017-08 上市（金融/银行板块）
    "016128": "红利低波100基金", # 景顺长城中证红利低波动100ETF发起联接A，2022-08-02 成立（场外）
}

# 场外开放式基金（按日净值成交，无盘中 K 线/滑点）
# A 类份额：申购费 1.20%（平台 1 折 0.12%）；赎回费按持有自然日分段：
#   <7 日 1.5%、7(含)~30 日 0.3%、≥30 日 0；管理费 0.50% + 托管费 0.10%/年、
#   无销售服务费（0%），已逐日计入基金净值。
OFF_EXCHANGE_FUNDS = {
    "016128": {
        "name": "景顺长城中证红利低波动100ETF发起联接A",
        "inception": "2022-08-02",
        "share_class": "A",
        "purchase_fee": 0.0012,
        "redemption_tiers": [
            {"max_days": 7, "fee": 0.015},
            {"max_days": 30, "fee": 0.003},
        ],
        "short_redemption_days": 7,
        "short_redemption_fee": 0.015,
    },
}

# 场外基金按份额类别（A/B/C 等）的默认交易费率（仅作自动抓取失败时的兜底）。
# 优先级：自动抓取（天天基金 F10 费率页，见 fund_fee_fetch）> 份额类别默认 > 代码内置兜底。
# 手工费率配置已移除：设置页只支持基金的增删注册（name/inception/share_class）。
# 说明：sales_service_fee 为销售服务费年费率，已逐日计入净值，引擎不重复扣减，仅作对照；
# redemption_tiers 按持有自然日分段（持有 < max_days 适用该档费率，超出最高档为 0）。
FUND_SHARE_CLASSES = {
    "A": {
        "purchase_fee": 0.0012,
        "sales_service_fee": 0.0,
        "redemption_tiers": [
            {"max_days": 7, "fee": 0.015},
            {"max_days": 30, "fee": 0.003},
        ],
    },
    "B": {
        "purchase_fee": 0.0,
        "sales_service_fee": 0.0,
        "redemption_tiers": [
            {"max_days": 7, "fee": 0.015},
            {"max_days": 30, "fee": 0.005},
            {"max_days": 365, "fee": 0.002},
        ],
    },
    "C": {
        "purchase_fee": 0.0,
        "sales_service_fee": 0.001,
        "redemption_tiers": [
            {"max_days": 7, "fee": 0.015},
        ],
    },
}
FUND_CLASS_LABELS = {
    "A": "A 类 · 前端申购费",
    "B": "B 类 · 后端收费",
    "C": "C 类 · 销售服务费",
}

# ---------------------------------------------------------------------------
# 牛市雷达兜底观察池（独立于默认标的池 SECTOR_ETFS）
# 仅用于 /bull 页面扫描「收盘价贴近 260 日线」的场内 ETF，不参与回测/模拟盘。
# 正常运行时观察池由 bull_radar 动态生成：全市场 ETF 剔除货币/债券后，
# 按近 20 日日均成交额取前 200 名（缓存 data/cache/radar/_pool.json）；
# 本表仅在全市场列表/成交额接口异常时作为兜底池使用。
# ---------------------------------------------------------------------------
BULL_RADAR_ETFS = {
    "159915": {"name": "创业板ETF", "group": "宽基"},
    "510300": {"name": "沪深300ETF", "group": "宽基"},
    "510500": {"name": "中证500ETF", "group": "宽基"},
    "588000": {"name": "科创50ETF", "group": "宽基"},
    "512800": {"name": "银行ETF", "group": "金融"},
    "512880": {"name": "证券ETF", "group": "金融"},
    "159928": {"name": "消费ETF", "group": "消费"},
    "512690": {"name": "酒ETF", "group": "消费"},
    "512170": {"name": "医疗ETF", "group": "医药"},
    "512010": {"name": "医药ETF", "group": "医药"},
    "512480": {"name": "半导体ETF", "group": "科技"},
    "512760": {"name": "芯片ETF", "group": "科技"},
    "159995": {"name": "芯片ETF华夏", "group": "科技"},
    "512660": {"name": "军工ETF", "group": "制造"},
    "516160": {"name": "新能源ETF", "group": "制造"},
    "515030": {"name": "新能源车ETF", "group": "制造"},
    "159930": {"name": "能源ETF", "group": "周期"},
    "515220": {"name": "煤炭ETF", "group": "周期"},
    "510880": {"name": "红利ETF", "group": "红利"},
    "512890": {"name": "红利低波ETF", "group": "红利"},
    "515100": {"name": "红利低波100ETF", "group": "红利"},
}


# 场内 ETF 代码前缀（沪市 50/51/52/56/58 与深市 159）；16 开头的 LOF 归场外申赎口径
ETF_CODE_PREFIXES = ("50", "51", "52", "56", "58", "159")


def _is_etf_like(code: str) -> bool:
    """场内 ETF 判定：标的池命中或场内代码前缀命中（优先于场外基金判定）。"""
    return (code in SECTOR_ETFS or code in BULL_RADAR_ETFS
            or code.startswith(ETF_CODE_PREFIXES))


# 全市场场外基金代码列表（akshare fund_name_em）磁盘缓存：TTL 7 天
FUND_LIST_CACHE_PATH = CACHE_DIR / "_fund_codes.json"
FUND_LIST_TTL_SECONDS = 7 * 86400
_FUND_LIST_MEMO: dict = {"ts": 0.0, "codes": None}


def _fund_list() -> dict[str, str] | None:
    """全市场场外基金 {代码: 简称}，带磁盘缓存与降级。

    拉取失败时回退磁盘旧缓存；连缓存都没有则返回 None（is_fund 按代码前缀
    兜底判定，非场内 ETF 前缀的 6 位代码仍按场外基金处理，不阻塞主流程）。
    """
    import time as _time

    now = _time.time()
    # 成功与失败（None）结果都做 5 分钟进程内缓存，避免高频调用反复拉取
    if _FUND_LIST_MEMO["ts"] and now - _FUND_LIST_MEMO["ts"] < 300:
        return _FUND_LIST_MEMO["codes"]

    cached: dict[str, str] | None = None
    try:
        raw = json.loads(FUND_LIST_CACHE_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("codes"):
            cached = {str(k): str(v) for k, v in raw["codes"].items()}
            fresh = now - float(raw.get("ts") or 0) < FUND_LIST_TTL_SECONDS
            if fresh:
                _FUND_LIST_MEMO.update(ts=now, codes=cached)
                return cached
    except Exception:  # noqa: BLE001 - 缓存缺失/损坏时直接重新拉取
        cached = None

    codes: dict[str, str] | None = None
    try:
        import akshare as ak

        df = ak.fund_name_em()
        if df is not None and not df.empty:
            codes = {str(r["基金代码"]).zfill(6): str(r["基金简称"])
                     for _, r in df.iterrows()}
    except Exception as exc:  # noqa: BLE001 - 网络失败时回退旧缓存
        logger.warning("全市场基金列表拉取失败：%s", exc)

    if codes is not None:
        try:
            FUND_LIST_CACHE_PATH.write_text(
                json.dumps({"ts": now, "codes": codes}, ensure_ascii=False),
                encoding="utf-8")
        except OSError:
            pass
        _FUND_LIST_MEMO.update(ts=now, codes=codes)
        return codes
    if cached is not None:
        _FUND_LIST_MEMO.update(ts=now, codes=cached)
    return cached


def fund_list_name(code) -> str | None:
    """返回代码在全市场基金列表中的官方简称；不在列表或列表不可用时返回 None。"""
    codes = _fund_list()
    if not codes:
        return None
    return codes.get(str(code).zfill(6))


def is_fund(code) -> bool:
    """判断标的是否为场外开放式基金（按日净值成交）。

    判定顺序：内置 OFF_EXCHANGE_FUNDS > 全局配置注册基金 > 场内 ETF 优先排除
    > 全市场基金列表（akshare，磁盘缓存 7 天）。场内 ETF（标的池命中或
    场内代码前缀 50/51/52/56/58/159）优先排除，避免天天基金列表收录的
    ETF 申赎代码（如 510300）被误判为场外。
    全市场列表不可用时按代码前缀兜底：非场内 ETF 前缀的 6 位代码一律按场外
    基金处理，保证任意场外基金在列表拉取失败时仍能走净值通道（不误送新浪）。
    """
    code = str(code)
    if code in OFF_EXCHANGE_FUNDS or code in _configured_fund_codes():
        return True
    if _is_etf_like(code):
        return False
    name = fund_list_name(code)
    if name is not None:
        return True
    # 列表不可用：非场内前缀的 6 位代码按场外基金兜底（无白名单语义）
    return bool(re.fullmatch(r"\d{6}", code))


_FUND_CODES_CACHE = {"key": None, "codes": frozenset()}


def _config_file_key():
    """全局配置文件的 (路径, mtime_ns, 大小) 指纹，用于失效缓存。"""
    try:
        st = GLOBAL_CONFIG_PATH.stat()
        return (str(GLOBAL_CONFIG_PATH), st.st_mtime_ns, st.st_size)
    except OSError:
        return (str(GLOBAL_CONFIG_PATH), None, None)


def _configured_fund_codes() -> frozenset:
    """全局配置中建有费率配置的（非内置）基金代码集合，带文件指纹缓存。"""
    key = _config_file_key()
    if _FUND_CODES_CACHE["key"] != key:
        try:
            funds = load_global_config()["fund"]["funds"]
        except Exception:  # noqa: BLE001 - 配置异常时按无自定义基金处理
            funds = {}
        _FUND_CODES_CACHE["key"] = key
        _FUND_CODES_CACHE["codes"] = frozenset(
            c for c in funds if c not in OFF_EXCHANGE_FUNDS)
    return _FUND_CODES_CACHE["codes"]


def etf_name(code) -> str:
    """返回标的简称；不在标的池内的代码回退为代码本身。

    展示文案（策略标签、卖出原因、参数提示）统一走这里，
    这样调整防御标的时只需改标的池与 bear_code，不会残留旧标的名。
    费率配置中的基金返回其配置名称；未注册的场外基金回退到
    全市场基金列表的官方简称。
    """
    code = str(code)
    if code in SECTOR_ETFS:
        return SECTOR_ETFS[code]
    try:
        ov = load_global_config()["fund"]["funds"].get(code) or {}
    except Exception:  # noqa: BLE001 - 展示名称不应中断业务
        ov = {}
    if ov.get("name"):
        return ov["name"]
    name = fund_list_name(code)
    return name or code


def etf_short(code) -> str:
    """返回去掉「ETF」「基金」后缀的简称，用于紧凑标签，如「创业板ETF」→「创业板」。"""
    return etf_name(code).replace("ETF", "").replace("基金", "")


# 策略参数中标的代码字段：前端数字输入可能丢掉前导零（016128 → 16128），需统一归一化
CODE_PARAM_KEYS = {"code", "bull_code", "bear_code"}


def normalize_code(value) -> str:
    """把标的代码归一化为 6 位字符串，兼容整数/浮点/缺前导零输入。"""
    s = str(value).strip()
    if s.endswith(".0"):
        s = s[:-2]
    return s.zfill(6) if s.isdigit() else s


def normalize_params(params: dict | None) -> dict:
    """归一化策略参数中的标的代码字段，其余参数保持原值。"""
    out = dict(params or {})
    for k in CODE_PARAM_KEYS:
        if k in out:
            out[k] = normalize_code(out[k])
    return out

# ---------------------------------------------------------------------------
# 数据配置
# ---------------------------------------------------------------------------
DATA_CONFIG = {
    "start": "2012-01-01",        # 回测数据起始日（创业板ETF 2011-12 上市；银行ETF 2017-08 上市，上市前自动跳过）
    "end": _YEAR_END,             # 回测数据结束日（默认到当年末；实际数据截止到数据源最新交易日）
    "adjust": "hfq",              # 前复权（消除分红/拆分跳空）
    "source": "akshare",          # 数据源：akshare
    "use_cache": True,            # 优先读本地缓存
    "synthetic_fallback": True,   # akshare 不可用时生成合成演示数据（仅用于功能验证）
    "synthetic_seed": 20260101,   # 合成数据随机种子（保证可复现）
}

# ---------------------------------------------------------------------------
# 回测 / 模拟盘交易参数
# ---------------------------------------------------------------------------
TRADE_CONFIG = {
    "initial_capital": 1_000_000.0,  # 初始资金（元，全局默认；回测页可按次覆盖）
    "commission_rate": 0.00025,      # 佣金费率：万分之 2.5（买卖双向）
    "min_commission": 5.0,           # 单笔最低佣金（元）
    "stamp_duty": 0.0,               # 印花税：ETF 免征印花税，故为 0
    "slippage": 0.0005,              # 单边滑点：万分之 5
    "lots": 100,                     # 最小交易单位（份），ETF 为 100 份/手
    "execute_price": "open",         # 成交价：t+1 日开盘价（信号在 t 日收盘后生成，无未来函数）
    "signal_price": "close",         # 信号计算价：t 日收盘价
}

# ---------------------------------------------------------------------------
# 全局配置（服务端持久化：交易费率/参数、场外基金费率、日报存档保留上限）
# ---------------------------------------------------------------------------
# 以上 TRADE_CONFIG 是代码内置默认值；设置页「全局配置」可修改其中的费率/参数、
# 场外基金按份额类别（A/B/C）的费率及单只基金单独覆盖、日报存档保留上限，
# 并写入 GLOBAL_CONFIG_PATH（权限 0600）。回测、基准、模拟盘、定时推送统一走
# trade_config() / fund_fee_config()，日报存档滚动清理走 archive_config()，
# 保存后立即生效，无需重启服务；execute_price / signal_price 为防未来函数口径，不可改。
# 主题外观仅保存在浏览器 localStorage，不走服务端配置。

# 可在「全局配置」页面编辑的交易参数及校验范围（值均为配置文件中的规范小数）
TRADE_CONFIG_META = {
    "commission_rate": {"label": "佣金费率", "unit": "万分之", "factor": 10000,
                        "min": 0.0, "max": 0.05, "step": "0.1", "fmt": "g",
                        "desc": "场内 ETF 买卖双向佣金比例，如万分之 2.5 = 0.00025"},
    "min_commission": {"label": "单笔最低佣金", "unit": "元", "factor": 1,
                       "min": 0.0, "max": 10000.0, "step": "1", "fmt": "g",
                       "desc": "单笔成交佣金不足此金额时按此收取"},
    "stamp_duty": {"label": "印花税", "unit": "万分之", "factor": 10000,
                   "min": 0.0, "max": 0.05, "step": "0.1", "fmt": "g",
                   "desc": "ETF 免征印花税，默认 0；保留可配置以适配其他费率口径"},
    "slippage": {"label": "单边滑点", "unit": "万分之", "factor": 10000,
                 "min": 0.0, "max": 0.05, "step": "0.1", "fmt": "g",
                 "desc": "场内 ETF 买入/卖出各计一次，场外基金按净值成交不计滑点"},
    "initial_capital": {"label": "初始资金", "unit": "元", "factor": 1,
                        "min": 1.0, "max": 1e12, "step": "10000", "fmt": "g",
                        "desc": "回测与模拟盘默认初始资金，回测页仍可按次覆盖"},
    "lots": {"label": "最小交易单位", "unit": "份/手", "factor": 1,
             "min": 1, "max": 100000, "step": "1", "fmt": "d",
             "desc": "场内 ETF 委托数量按此整数倍取整，默认 100 份/手"},
}

# 日报存档滚动保留上限：环境变量 REPORT_ARCHIVE_KEEP 提供部署级初始值，
# 设置页「全局配置」可覆盖并持久化，修改后下一次存档立即按新上限清理。
try:
    DEFAULT_ARCHIVE_KEEP = max(1, int(os.environ.get("REPORT_ARCHIVE_KEEP") or 100))
except ValueError:
    DEFAULT_ARCHIVE_KEEP = 100

ARCHIVE_CONFIG_META = {
    "keep": {"label": "日报存档保留上限", "unit": "份", "factor": 1,
             "min": 1, "max": 1000, "step": "1", "fmt": "d",
             "desc": "每次日报存档成功后按数据日期倒序清理，仅保留最近 N 份离线 HTML"},
}

# 场外基金费率涉及的引擎字段（值由 fund_fee_fetch 自动抓取或类别默认兜底）
FUND_FEE_KEYS = ("purchase_fee", "sales_service_fee", "redemption_tiers")
_GLOBAL_LOCK = threading.Lock()


def _copy_fund_class(spec: dict) -> dict:
    return {
        "purchase_fee": float(spec.get("purchase_fee", 0.0)),
        "sales_service_fee": float(spec.get("sales_service_fee", 0.0)),
        "redemption_tiers": [dict(t) for t in spec.get("redemption_tiers", [])],
    }


def _default_fund_config() -> dict:
    # 手工费率配置已移除：场外基金费率统一自动抓取（fund_fee_fetch），
    # 持久化配置只保留基金注册信息（name/inception/share_class）。
    return {"funds": {}}


def _default_global_config() -> dict:
    return {
        "trade": {k: TRADE_CONFIG[k] for k in TRADE_CONFIG_META},
        "archive": {"keep": DEFAULT_ARCHIVE_KEEP},
        "fund": _default_fund_config(),
        "updated_at": None,
    }


def _coerce_archive_value(key: str, value) -> int:
    meta = ARCHIVE_CONFIG_META[key]
    if isinstance(value, bool):
        raise ValueError(f"{meta['label']}不是有效整数")
    v = float(value)
    if not (meta["min"] <= v <= meta["max"]):
        raise ValueError(f"{meta['label']}须在 {meta['min']:g} ~ {meta['max']:g} {meta['unit']}之间")
    iv = int(round(v))
    if abs(v - iv) > 1e-9:
        raise ValueError(f"{meta['label']}须为整数")
    return iv


def _coerce_trade_value(key: str, value) -> float | int:
    meta = TRADE_CONFIG_META[key]
    if isinstance(value, bool):
        raise ValueError(f"{meta['label']}不是有效数值")
    v = float(value)
    if not (meta["min"] <= v <= meta["max"]):
        factor = meta["factor"]
        lo = round(meta["min"] * factor, 6)
        hi = round(meta["max"] * factor, 6)
        raise ValueError(f"{meta['label']}须在 {lo:g} ~ {hi:g} {meta['unit']}之间")
    if key == "lots":
        iv = int(round(v))
        if abs(v - iv) > 1e-9:
            raise ValueError("最小交易单位须为整数")
        return iv
    if key == "initial_capital":
        return round(v, 2)
    return v


def _coerce_fund_section(partial: dict, base: dict) -> dict:
    """合并校验 fund 分组（仅基金注册信息，不含费率——费率统一自动抓取）。

    funds 为可动态增删的场外基金注册表：
    - 添加：提交任意 6 位基金代码 + name（名称，用于展示），可附 inception 与
      share_class；费率自动从天天基金 F10 费率页抓取（fund_fee_fetch），
      旧版提交的费率字段（purchase_fee 等）一律忽略。
    - 删除：传 null 或 {} 移除该基金的注册（内置基金恢复仅内置信息）。
    注册的基金在回测/模拟盘中按场外基金口径（T+1 日净值申赎）计费。
    """
    if not isinstance(partial, dict):
        raise ValueError("场外基金配置格式错误")
    # classes 为旧版手工费率配置，已废弃：读取旧配置文件时忽略，不再报错
    unknown = set(partial) - {"classes", "funds"}
    if unknown:
        raise ValueError(f"不支持的场外基金配置分组：{sorted(unknown)}")
    out = {"funds": {k: dict(v) for k, v in base["funds"].items()}}
    funds = partial.get("funds")
    if funds is not None:
        if not isinstance(funds, dict):
            raise ValueError("场外基金注册配置格式错误")
        # 显式传空对象表示清空全部基金注册（如「恢复默认」）
        if not funds:
            out["funds"] = {}
        for code, val in funds.items():
            code = str(code)
            if not re.fullmatch(r"\d{6}", code):
                raise ValueError(f"无效的基金代码：{code}（须为 6 位数字）")
            if val is None or val == {}:
                out["funds"].pop(code, None)
                continue
            if not isinstance(val, dict):
                raise ValueError(f"基金 {code} 的配置格式错误")
            # 费率字段（FUND_FEE_KEYS）为旧版手工配置残留：忽略不报错
            allowed = {"share_class", "name", "inception"}
            unknown = set(val) - allowed - set(FUND_FEE_KEYS)
            if unknown:
                raise ValueError(f"不支持的基金配置字段：{sorted(unknown)}")
            if "name" in val and (not isinstance(val["name"], str) or not val["name"].strip()):
                raise ValueError(f"基金 {code} 的名称须为非空字符串")
            if "inception" in val and val["inception"] is not None:
                try:
                    datetime.strptime(str(val["inception"]), "%Y-%m-%d")
                except ValueError as exc:
                    raise ValueError(f"基金 {code} 的成立日期格式须为 YYYY-MM-DD") from exc
            prev = out["funds"].get(code) or {}
            # 基础信息：以上次保存值为基线，本次显式提交的覆盖之
            info = {k: prev[k] for k in ("name", "inception", "share_class") if k in prev}
            for k in ("name", "inception"):
                v = val.get(k)
                if v is not None and str(v).strip():
                    info[k] = str(v).strip()
            if code not in OFF_EXCHANGE_FUNDS and not info.get("name"):
                raise ValueError(f"新增基金 {code} 须提供基金名称（name）")
            cls = (val.get("share_class") or prev.get("share_class")
                   or OFF_EXCHANGE_FUNDS.get(code, {}).get("share_class") or "A")
            if cls not in FUND_SHARE_CLASSES:
                raise ValueError(f"不支持的份额类别：{cls}")
            out["funds"][code] = {**info, "share_class": cls}
    return out


_CFG_CACHE = {"key": None, "cfg": None}


def _config_file_key():
    """全局配置文件的 (路径, mtime_ns, 大小) 指纹，用于失效缓存。"""
    try:
        st = GLOBAL_CONFIG_PATH.stat()
        return (str(GLOBAL_CONFIG_PATH), st.st_mtime_ns, st.st_size)
    except OSError:
        return (str(GLOBAL_CONFIG_PATH), None, None)


def load_global_config() -> dict:
    """读取全局配置；文件缺失或损坏时回退到代码默认值。

    结果按文件指纹（mtime/大小）缓存，未变化时返回深拷贝，避免反复解析 JSON。
    """
    key = _config_file_key()
    cached = _CFG_CACHE
    if cached["key"] == key and cached["cfg"] is not None:
        return json.loads(json.dumps(cached["cfg"]))
    cfg = _default_global_config()
    if GLOBAL_CONFIG_PATH.exists():
        try:
            raw = json.loads(GLOBAL_CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 配置损坏时静默回退默认值
            raw = None
        if isinstance(raw, dict):
            trade = raw.get("trade") or {}
            if isinstance(trade, dict):
                for k in TRADE_CONFIG_META:
                    if k in trade:
                        try:
                            cfg["trade"][k] = _coerce_trade_value(k, trade[k])
                        except (ValueError, TypeError):
                            pass
            archive = raw.get("archive") or {}
            if isinstance(archive, dict):
                for k in ARCHIVE_CONFIG_META:
                    if k in archive:
                        try:
                            cfg["archive"][k] = _coerce_archive_value(k, archive[k])
                        except (ValueError, TypeError):
                            pass
            fund = raw.get("fund") or {}
            if isinstance(fund, dict):
                try:
                    cfg["fund"] = _coerce_fund_section(fund, cfg["fund"])
                except (ValueError, TypeError, KeyError):
                    pass
            cfg["updated_at"] = raw.get("updated_at")
    cached["key"] = key
    cached["cfg"] = cfg
    return json.loads(json.dumps(cfg))


def save_global_config(payload: dict) -> dict:
    """校验并持久化全局配置（交易费率、场外基金费率、日报存档上限），返回公开配置。"""
    if not isinstance(payload, dict):
        raise ValueError("配置格式错误：需为 JSON 对象")
    with _GLOBAL_LOCK:
        cfg = load_global_config()
        trade = payload.get("trade")
        if trade is not None:
            if not isinstance(trade, dict):
                raise ValueError("交易费率配置格式错误")
            unknown = set(trade) - set(TRADE_CONFIG_META)
            if unknown:
                raise ValueError(f"不支持的交易参数：{sorted(unknown)}")
            for k, v in trade.items():
                cfg["trade"][k] = _coerce_trade_value(k, v)
        archive = payload.get("archive")
        if archive is not None:
            if not isinstance(archive, dict):
                raise ValueError("日报存档配置格式错误")
            unknown = set(archive) - set(ARCHIVE_CONFIG_META)
            if unknown:
                raise ValueError(f"不支持的存档参数：{sorted(unknown)}")
            for k, v in archive.items():
                cfg["archive"][k] = _coerce_archive_value(k, v)
        fund = payload.get("fund")
        if fund is not None:
            cfg["fund"] = _coerce_fund_section(fund, cfg["fund"])
        cfg["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        GLOBAL_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = GLOBAL_CONFIG_PATH.with_suffix(GLOBAL_CONFIG_PATH.suffix + ".tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, GLOBAL_CONFIG_PATH)
        _CFG_CACHE["key"] = None   # 立即失效缓存，确保本次保存结果可被读到
        _FUND_CODES_CACHE["key"] = None
    return public_global_config()


def public_global_config() -> dict:
    """返回给前端的全局配置（含字段元信息，便于表单渲染与校验）。"""
    cfg = load_global_config()
    return {
        "trade": cfg["trade"],
        "trade_meta": TRADE_CONFIG_META,
        "archive": cfg["archive"],
        "archive_meta": ARCHIVE_CONFIG_META,
        "fund": cfg["fund"],
        "fund_meta": {
            "classes": list(FUND_SHARE_CLASSES),
            "class_labels": FUND_CLASS_LABELS,
            "fund_list": [
                {"code": code, "name": spec["name"], "short": etf_name(code),
                 "share_class": spec.get("share_class", "A"), "custom": False}
                for code, spec in OFF_EXCHANGE_FUNDS.items()
            ] + [
                {"code": code, "name": ov.get("name") or code,
                 "short": ov.get("name") or code,
                 "share_class": ov.get("share_class", "A"), "custom": True}
                for code, ov in cfg["fund"]["funds"].items()
                if code not in OFF_EXCHANGE_FUNDS
            ],
        },
        "defaults": {
            "trade": {k: TRADE_CONFIG[k] for k in TRADE_CONFIG_META},
            "archive": {"keep": DEFAULT_ARCHIVE_KEEP},
            "fund": _default_fund_config(),
        },
        "updated_at": cfg["updated_at"],
        "config_file": (
            str(GLOBAL_CONFIG_PATH.relative_to(BASE_DIR))
            if GLOBAL_CONFIG_PATH.is_relative_to(BASE_DIR) else str(GLOBAL_CONFIG_PATH)
        ),
    }


def trade_config() -> dict:
    """当前生效的交易参数：内置默认值 + 全局配置持久化覆盖。"""
    return {**TRADE_CONFIG, **load_global_config()["trade"]}


def archive_config() -> dict:
    """当前生效的日报存档配置：环境变量初始值 + 全局配置持久化覆盖。"""
    return load_global_config()["archive"]


def fund_fee_config(code) -> dict:
    """场外基金当前生效的费率配置（优先级从高到低）：

    1. 自动抓取（天天基金 F10 费率页，本地缓存 30 天，见 fund_fee_fetch）
    2. 份额类别默认费率（代码级 FUND_SHARE_CLASSES，仅作抓取失败时的兜底）
    3. OFF_EXCHANGE_FUNDS 代码内置兜底

    手工费率配置已移除：持久化配置只保留基金注册信息（name/inception/share_class），
    费率不再支持手工覆盖。返回字典包含基金基础信息与 purchase_fee /
    sales_service_fee / redemption_tiers / share_class / fee_source 等字段，
    供回测引擎与模拟盘统一使用。fee_source 标识费率来源：auto（自动抓取）/
    default（类别默认）。自动抓取失败时静默回退到类别默认，不阻塞回测。
    """
    code = str(code)
    spec = dict(OFF_EXCHANGE_FUNDS.get(code, {}))
    cfg = load_global_config()["fund"]
    override = cfg["funds"].get(code) or {}
    for k in ("name", "inception"):
        if override.get(k):
            spec[k] = override[k]
    share_class = override.get("share_class") or spec.get("share_class") or "A"
    fee = _copy_fund_class(FUND_SHARE_CLASSES[share_class])
    fee_source = "default"
    if is_fund(code):
        from quant.core import fund_fee_fetch  # 延迟导入，避免无网络环境影响启动

        auto = fund_fee_fetch.cached_fund_fee(code)
        if auto:
            fee_source = "auto"
            for k in FUND_FEE_KEYS:
                if auto.get(k) is not None:
                    fee[k] = auto[k]
            fetched_at = auto.get("fetched_at")
            if fetched_at:
                spec["fee_fetched_at"] = fetched_at
    fee.setdefault("short_redemption_days", spec.get("short_redemption_days", 7))
    fee.setdefault("short_redemption_fee", spec.get("short_redemption_fee", 0.015))
    return {**spec, **fee, "share_class": share_class, "fee_source": fee_source}


# ---------------------------------------------------------------------------
# 风控参数
# ---------------------------------------------------------------------------
RISK_CONFIG = {
    # 单标的上限放宽到 100%（允许满仓单只），否则二选一轮动会被权重上限截断。
    "max_single_weight": 1.0,    # 单只 ETF 目标权重上限 100%（允许满仓单只）
    "max_total_position": 1.0,   # 总仓位上限 100%（无杠杆）
    "stop_loss": 0.10,           # 个股止损线：相对成本回撤 10% 强制平仓
    # 移动止盈（仅对启用 use_take_profit 的策略生效，如牛熊轮动）：
    #   追踪持仓期最高收盘价，处于盈利且从峰值回撤达到 trail 时次日开盘卖出，
    #   切换到策略指定的防御端，并在 cooldown 个交易日内禁止买回，防止刚止盈即接回。
    #   min_gap：只在「涨高后见顶回落」时止盈——要求现价高于牛熊均线 min_gap 以上，
    #   避免在牛市中途的年线附近急跌（如 2020-03 疫情暴跌）被洗出、错过后续主升浪。
    #   0 = 关闭该门槛（任意高度回撤都止盈）。
    "take_profit_trail": 0.15,     # 从持仓峰值回撤 15% 止盈；0 = 关闭
    "take_profit_cooldown": 40,    # 止盈后冷却 40 个交易日不买回
    "take_profit_min_gap": 0.15,   # 现价高于牛熊均线 15% 以上才启用移动止盈；0 = 不限制
    # 不设「最多持仓数」（由策略目标权重决定）与「组合回撤熔断」；
    # 主动风控为个股止损（按策略启用）与移动止盈（仅轮动策略）。
    "min_rebalance_diff": 0.02,  # 目标权重偏离小于 2% 不交易（避免成本侵蚀）
}

# ---------------------------------------------------------------------------
# 策略默认参数
# ---------------------------------------------------------------------------
STRATEGY_PARAMS: dict[str, dict] = {
    "cycle_rotation": {
        "ma_window": 260,       # 牛熊分界均线（260=约一年交易日，牛熊分界线）
        "buffer": 0.0,          # 缓冲带：跌破年线(1-buffer)才确认转熊，减少摇摆
        "bull_code": "159915",  # 牛市标的：创业板ETF
        "bear_code": "512800",  # 熊市标的：银行ETF
        "rebalance_days": 5,    # 每 5 个交易日检查一次状态
        # 入场质量过滤（仅新建仓时生效，已持仓不干预，避免洗出大牛股）：
        #   slope_min：年线 20 日斜率下限。-1.0 表示关闭（斜率不可能低于 -100%）。
        #   gap_max：价格高于年线的最大幅度。10.0 表示关闭（不可能高于 1000%）。
        # 默认已启用 0.0 / 0.10：过滤掉「年线下行 + 暴涨追高」的入场。
        # 关闭时手动设为 -1.0 / 10.0（Web 页面取消勾选「入场质量过滤」即可）。
        "slope_min": 0.0,
        "gap_max": 0.10,
    },
    "monthly_rebalance": {
        # 月末再平衡：每月最后一个交易日把两只 ETF 调回固定目标权重。
        "bull_code": "159915",      # 成长端：创业板ETF
        "bear_code": "512800",      # 防御端：银行ETF
        "weight_bull": 0.5,         # 创业板目标权重（默认 50%）
        "weight_bear": 0.5,         # 银行目标权重（默认 50%）
    },
    "dividend_swing": {
        # 红利低波100基金 高抛低吸：以净值相对年线的偏离度分档调仓。
        # 低位加至满仓、高位减到底仓（保留底仓吃分红），按 step 量化档位避免频繁微调。
        # 016128 样本 4.4 年（2022-08 起），240 日线 + 40% 底仓在样本内外均优于 260 日 + 60% 底仓。
        "code": "016128",       # 操作标的：红利低波100基金（景顺长城联接A）
        "ma_window": 240,       # 锚定约一年均线（240 交易日，接近牛熊年线）
        "low_bias": -0.03,      # 低于均线 3% → 加至 max_weight（满仓）
        "high_bias": 0.10,      # 高于均线 10% → 减至 min_weight（底仓）
        "min_weight": 0.4,      # 高位底仓 40%（不空仓，保留分红与长期收益，回撤更低）
        "max_weight": 1.0,      # 低位最高仓位 100%
        "step": 0.2,            # 仓位档位步长 20%
        "hysteresis": 0.02,     # 档位切换滞回：偏离度需越过档位边界 ±2% 才换档，抑制边界反复
        "rebalance_days": 1,    # 每日收盘评估，靠滞回档位与 2% 偏离阈值抑制交易
    },
}

# ---------------------------------------------------------------------------
# 策略参数展示元信息（中文名 + 解释）
# ---------------------------------------------------------------------------
# 仅用于前端/报告展示，不参与回测计算。键必须与 STRATEGY_PARAMS 中的参数名一致。
# label：中文参数名；desc：用途解释；hint：取值提示/推荐值。
# 内部参数 key 保持英文，避免破坏 API、序列化与策略代码。
# ---------------------------------------------------------------------------
STRATEGY_PARAM_META: dict[str, dict[str, dict]] = {
    "cycle_rotation": {
        "ma_window": {
            "label": "牛熊分界均线（日）",
            "desc": "判断牛熊用的均线周期。价格站上均线算牛市、跌破算熊市；数值越大信号越慢但越稳。",
            "hint": f"{STRATEGY_PARAMS['cycle_rotation']['ma_window']} = 牛熊分界年线（约一年交易日）",
        },
        "buffer": {
            "label": "转熊缓冲带",
            "desc": "价格需跌破均线的这个比例才确认转熊，减少在均线附近来回摇摆导致的频繁换仓。",
            "hint": "0 = 跌破即转熊；0.02 = 跌破 2% 才确认",
        },
        "bull_code": {
            "label": "牛市标的",
            "desc": "判定为牛市时满仓持有的标的（场内 ETF / 场外基金均可）。",
            "hint": "可填任意场内 ETF / 场外基金代码",
        },
        "bear_code": {
            "label": "熊市标的",
            "desc": "判定为熊市时切换持有的标的（场内 ETF / 场外基金均可）。",
            "hint": "可填任意场内 ETF / 场外基金代码",
        },
        "rebalance_days": {
            "label": "状态检查频率（交易日）",
            "desc": "每隔多少个交易日检查一次牛熊状态并决定是否调仓；越小越灵敏、交易越频繁。",
            "hint": "5 = 每周检查一次",
        },
        "slope_min": {
            "label": "年线斜率下限（入场过滤）",
            "desc": "新建仓位时要求近 20 日年线斜率不低于此值，避免在上行趋势未确立时买入。已持有仓位不受影响。默认已启用。",
            "hint": "默认 0 = 要求年线走平或向上；-1 = 关闭过滤",
        },
        "gap_max": {
            "label": "追高上限（高于年线比例）",
            "desc": "新建仓位时价格高于年线的幅度不得超过此值，避免在暴涨顶部追高买入。已持有仓位不受影响。默认已启用。",
            "hint": "默认 0.10 = 不超过年线 10%；10 = 关闭过滤",
        },
    },
    "monthly_rebalance": {
        "bull_code": {
            "label": "成长端标的",
            "desc": "再平衡组合中的成长风格标的（场内 ETF / 场外基金均可）。",
            "hint": "可填任意场内 ETF / 场外基金代码",
        },
        "bear_code": {
            "label": "防御端标的",
            "desc": "再平衡组合中的防御风格标的（场内 ETF / 场外基金均可）。",
            "hint": "可填任意场内 ETF / 场外基金代码",
        },
        "weight_bull": {
            "label": "成长端目标权重",
            "desc": "每次再平衡时成长端 ETF 的目标持仓比例；与防御端权重之和建议为 1。",
            "hint": "0.5 = 50%",
        },
        "weight_bear": {
            "label": "防御端目标权重",
            "desc": "每次再平衡时防御端 ETF 的目标持仓比例；与成长端权重之和建议为 1。",
            "hint": "0.5 = 50%",
        },
    },
    "dividend_swing": {
        "code": {
            "label": "操作标的",
            "desc": "高抛低吸操作的标的代码；场外基金按日净值申赎。",
            "hint": "可填任意场内 ETF / 场外基金代码",
        },
        "ma_window": {
            "label": "锚定均线（日）",
            "desc": "判断价格偏高/偏低的参考均线周期，偏离度 = 收盘价 / 均线 - 1。",
            "hint": "240 = 约一年交易日；越大信号越平滑、换手越少",
        },
        "low_bias": {
            "label": "低位满仓偏离度",
            "desc": "价格低于均线达到该比例时加至最高仓位（低于均线越多越便宜）。",
            "hint": "-0.03 = 低于均线 3% 即满仓",
        },
        "high_bias": {
            "label": "高位减仓偏离度",
            "desc": "价格高于均线达到该比例时减至最低仓位（高抛锁利，但保留底仓吃分红）。",
            "hint": "0.10 = 高于均线 10% 减到底仓",
        },
        "min_weight": {
            "label": "高位底仓比例",
            "desc": "高位减仓后的最低持仓比例；保留底仓可避免单边上涨行情踏空并持续领取分红。",
            "hint": "0.4 = 最多减到 40% 仓位；0 = 可空仓",
        },
        "max_weight": {
            "label": "低位最高仓位",
            "desc": "低位加仓后的最高持仓比例，无杠杆上限 1。",
            "hint": "1.0 = 满仓",
        },
        "step": {
            "label": "仓位档位步长",
            "desc": "目标仓位按该步长离散化（如 0.2 = 20%/40%/60%/80%/100%），避免每日小幅买卖被手续费侵蚀。",
            "hint": "0.2 = 每次加减 20% 仓位",
        },
        "hysteresis": {
            "label": "档位切换滞回（偏离度）",
            "desc": "换档需让偏离度越过相邻档位边界达到该幅度，避免在均线附近来回加减仓；越大换手越少，但信号越慢。0 = 关闭滞回。",
            "hint": "0.02 = 越过档位边界 2 个百分点才换档（场外基金推荐 0.015~0.025）",
        },
        "rebalance_days": {
            "label": "评估频率（交易日）",
            "desc": "每隔多少个交易日重新计算一次偏离度并调整档位；越小越灵敏。",
            "hint": "1 = 每日收盘评估",
        },
    },
}

# ---------------------------------------------------------------------------
# 回测基准（多基准对照）
# 说明：基准由 benchmarks.py 独立运行，不注册到策略注册表，不出现在策略选择列表。
#       weights 中的代码须在回测标的池内，否则该基准会因缺少行情数据被自动跳过。
#       基准关闭止损/熔断，与策略共用同一引擎与交易成本，口径可比。
#       rebalance_days=60 表示季度再平衡；单标的基准目标恒定，几乎不产生额外交易。
# ---------------------------------------------------------------------------
_DEFENSIVE_CODE = STRATEGY_PARAMS["cycle_rotation"]["bear_code"]

BENCHMARKS: list[dict] = [
    {
        "key": "equal_weight",
        "label": "等权买入持有(50/50)",
        "weights": {"159915": 0.5, _DEFENSIVE_CODE: 0.5},
        "rebalance_days": 60,
    },
    {
        "key": "all_growth",
        "label": "满仓创业板",
        "weights": {"159915": 1.0},
        "rebalance_days": 60,
    },
    {
        "key": "all_defensive",
        "label": f"满仓{etf_short(_DEFENSIVE_CODE)}",
        "weights": {_DEFENSIVE_CODE: 1.0},
        "rebalance_days": 60,
    },
    {
        "key": "all_dividend_swing",
        "label": "满仓红利低波100",
        "weights": {STRATEGY_PARAMS["dividend_swing"]["code"]: 1.0},
        # 每日评估以便在标的上市后首个交易日立即建仓，建仓后目标恒定不再换手
        "rebalance_days": 1,
    },
]

# 主基准：KPI「超额(vs基准)」与报告基准对比段落以此为参照
PRIMARY_BENCHMARK = "equal_weight"

# 默认基准：牛熊轮动、月末再平衡与 CLI/报告使用；红利低波100高抛低吸不在此列
DEFAULT_BENCHMARK_KEYS = ("equal_weight", "all_growth", "all_defensive")

# 策略专属基准：按所选策略决定基准集合（并集），首条作为「超额(vs基准)」的参照
# 轮动/再平衡只对照创业板和银行相关的三条基准，不引入红利低波；
# 红利低波100高抛低吸只对照自身的满仓持有。
STRATEGY_BENCHMARKS: dict[str, tuple[str, ...]] = {
    "cycle_rotation": DEFAULT_BENCHMARK_KEYS,
    "monthly_rebalance": DEFAULT_BENCHMARK_KEYS,
    "dividend_swing": ("all_dividend_swing",),
}


# ---------------------------------------------------------------------------
# ETF 分红事件表（用于未复权行情回测时还原现金分红）
# ---------------------------------------------------------------------------
# 关键：新浪源缓存是**未复权价格**，除息日价格会自然跳空（不是真实亏损）。
# 引擎在除息日按持仓份额把现金分红计入现金，并同步下调持仓成本价，
# 使权益曲线连续、止损不误触发。数据来源：交易所分红公告（权威）。
#
# 结构：{code: [{ex_date: 除息日, per_share: 每份现金分红(元)}, ...]}
# 除息日 = 价格跳空当天（权益登记日的下一交易日）。
# 159915 创业板ETF、512800 银行ETF 均无「现金分红」记录。
# 016128 为场外基金，分红已通过「分红再投复权净值」逐日自动 reinvest，
# 不在此表登记现金分红，避免与净值增长重复计算；A 类管理费/托管费已含在净值中。
# 注意：512800 在 2025-07-07 有份额折算（约 1 拆 2，价格腰斩），
# 这属于份额拆分而非现金分红，回测统一用前复权价处理，不在此表登记。
# ---------------------------------------------------------------------------
ETF_DIVIDENDS: dict[str, list[dict]] = {
    "159915": [],  # 创业板ETF（易方达）成立以来 0 次现金分红
    "512800": [],  # 银行ETF（华宝）0 次现金分红
    "016128": [],  # 红利低波100基金（景顺长城联接A）分红再投已计入复权净值
}


# ---------------------------------------------------------------------------
# ETF 份额拆分事件表（用于未复权行情还原份额拆分跳空）
# ---------------------------------------------------------------------------
# 份额拆分（如 1:2）不同于现金分红：持有人份额翻倍、总资产不变，价格按比例下降。
# 现金分红入账机制无法还原拆分；回测采用「真实份额口径」：引擎在拆分日按本表
# 把持仓份额 ÷ratio、成本与峰值 ×ratio，未复权价腰斩时市值连续且成交价/份额为真实值；
# K 线展示则按本表对拆分日之前的价格前复权（data.apply_splits）。
#
# 结构：{code: [{ex_date: 除权日, ratio: 拆分后/拆分前价格比}, ...]}
#   ratio = 拆分后净值 / 拆分前净值（1:2 拆分即 0.5）。
# 512800 银行ETF：2025-07-04 权益登记、1:2 拆分，净值 1.7779 → 0.8889，
#   2025-07-07 除权（来源：华宝基金公告）。
# ---------------------------------------------------------------------------
ETF_SPLITS: dict[str, list[dict]] = {
    "512800": [{"ex_date": "2025-07-07", "ratio": 0.8889 / 1.7779}],
}


def split_adjust_lot(code, buy_date, until_date, shares, price, fee_per=0.0):
    """把买入 lot 按 (buy_date, until_date] 之间的份额拆分换算为拆分后口径。

    供 FIFO 已实现盈亏配对使用：拆分后份额 ÷ratio、成本与每份费用 ×ratio，
    使跨拆分日的卖出按真实份额与真实成本计算，买入总费用保持不变。
    返回 (shares, price, fee_per, eff_date)，eff_date 为已处理到的拆分日，
    调用方写回 lot 的换算进度可避免重复换算（原始买入日期应另存不动）。
    """
    eff, until = str(buy_date)[:10], str(until_date)[:10]
    for ev in sorted(ETF_SPLITS.get(str(code), []), key=lambda x: str(x["ex_date"])[:10]):
        ex = str(ev["ex_date"])[:10]
        if eff < ex <= until:
            ratio = float(ev["ratio"])
            shares /= ratio
            price *= ratio
            fee_per *= ratio
            eff = ex
    return shares, price, fee_per, eff


def validate_codes(codes):
    """规范化标的代码并去重；返回 (代码列表, 被拒绝列表)。

    系统不设强制白名单，任何场内 ETF / 场外开放式基金代码均放行，
    rejected 恒为空列表（保留返回结构以兼容调用方）。
    """
    valid, seen = [], set()
    for code in codes:
        code = normalize_code(code)
        if code and code not in seen:
            seen.add(code)
            valid.append(code)
    return valid, []
