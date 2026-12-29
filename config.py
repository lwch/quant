"""
config.py - 全局配置与 ETF 标的池

核心约束
--------
本系统 **只能交易白名单内的 ETF**。所有标的必须通过下方 SECTOR_ETFS 白名单校验，
数据层、策略层、回测层均会重复校验，从源头杜绝个股、债券、商品、跨境以及池外 ETF 进入。

当前标的池：创业板ETF（159915）+ 银行ETF（512800）+ 红利低波100基金（008115，高抛低吸策略专用）。
008115 为天弘中证红利低波动100ETF联接C（场外指数基金，按日净值申赎），与场内 515100
跟踪同一指数；数据层按「分红再投复权净值」加载，引擎按 T+1 日净值成交、零申购费、
持有满 7 天零赎回费。如需调整标的池，只修改 SECTOR_ETFS 与 STRATEGY_PARAMS 中的
bear_code / code 即可；策略展示标签、卖出原因文案、参数提示等会依据白名单动态生成。
"""

from pathlib import Path

# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
CACHE_DIR = BASE_DIR / "data" / "cache"
OUTPUT_DIR = BASE_DIR / "output"
CACHE_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# 标的池（唯一白名单）
# 键：6 位代码；值：简称
# 说明：创业板ETF + 银行ETF 为成长/防御轮动搭配；红利低波100基金（008115，场外）
#       用于「均线偏离高抛低吸」策略，按分红再投复权净值成交。
# 白名单校验机制仍然保留：数据层/策略层/回测层均拒绝池外代码。
# ---------------------------------------------------------------------------
SECTOR_ETFS = {
    "159915": "创业板ETF",       # 易方达创业板ETF，2011-12 上市
    "512800": "银行ETF",         # 华宝中证银行ETF，2017-08 上市（金融/银行板块）
    "008115": "红利低波100基金", # 天弘中证红利低波动100ETF联接C，2019-12-10 成立（场外）
}

# 场外开放式基金（按日净值成交，无盘中 K 线/佣金/滑点）
# C 类份额：0 申购费、0 销售服务费以外的赎回费（持有 ≥7 天免赎回费，<7 天 1.5%）；
# 管理费 0.50% + 托管费 0.10% + 销售服务费 0.20%/年已逐日计入基金净值。
OFF_EXCHANGE_FUNDS = {
    "008115": {
        "name": "天弘中证红利低波动100ETF联接C",
        "inception": "2019-12-10",
        "short_redemption_days": 7,
        "short_redemption_fee": 0.015,
    },
}


def is_fund(code) -> bool:
    """判断标的是否为场外开放式基金（按日净值成交）。"""
    return str(code) in OFF_EXCHANGE_FUNDS


def etf_name(code) -> str:
    """按白名单返回标的简称；未知代码回退为代码本身。

    展示文案（策略标签、卖出原因、参数提示）统一走这里，
    这样调整防御标的时只需改白名单与 bear_code，不会残留旧标的名。
    """
    code = str(code)
    return SECTOR_ETFS.get(code, code)


def etf_short(code) -> str:
    """返回去掉「ETF」「基金」后缀的简称，用于紧凑标签，如「创业板ETF」→「创业板」。"""
    return etf_name(code).replace("ETF", "").replace("基金", "")


# 策略参数中标的代码字段：前端数字输入可能丢掉前导零（008115 → 8115），需统一归一化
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
    "end": "2026-12-31",          # 回测数据结束日（默认到当年末；实际数据截止到数据源最新交易日）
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
    "initial_capital": 1_000_000.0,  # 初始资金（元）
    "commission_rate": 0.00025,      # 佣金费率：万分之 2.5（买卖双向）
    "min_commission": 5.0,           # 单笔最低佣金（元）
    "stamp_duty": 0.0,               # 印花税：ETF 免征印花税，故为 0
    "slippage": 0.0005,              # 单边滑点：万分之 5
    "lots": 100,                     # 最小交易单位（份），ETF 为 100 份/手
    "execute_price": "open",         # 成交价：t+1 日开盘价（信号在 t 日收盘后生成，无未来函数）
    "signal_price": "close",         # 信号计算价：t 日收盘价
}

# ---------------------------------------------------------------------------
# 风控参数
# ---------------------------------------------------------------------------
RISK_CONFIG = {
    # 标的池现为 2 只（创业板/银行），单标的上限放宽到 100%（允许满仓单只），
    # 否则 25% 上限会使二选一轮动最多只有 50% 仓位，失去轮动意义。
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
    # 已移除「最多持仓数」与「组合回撤熔断」：
    # - 最多持仓数由策略目标权重自然决定，无需单独限制；
    # - 组合熔断线（原 20%）与个股止损线（原 12%）在满仓单只时几乎同时触发，
    #   熔断总先于止损，导致止损参数形同虚设。现只保留个股止损作为唯一风控。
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
        # 红利低波100基金 高抛低吸：以净值相对中期均线的偏离度分档调仓。
        # 低位加至满仓、高位减到底仓（保留底仓吃分红），按 step 量化档位避免频繁微调。
        "code": "008115",       # 操作标的：红利低波100基金（天弘联接C）
        "ma_window": 120,       # 锚定均线（120=约半年交易日）
        "low_bias": -0.03,      # 低于均线 3% → 加至 max_weight（满仓）
        "high_bias": 0.10,      # 高于均线 10% → 减至 min_weight（底仓）
        "min_weight": 0.6,      # 高位底仓 60%（不空仓，保留分红与长期收益）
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
            "desc": "判定为牛市时满仓持有的 ETF 代码。",
            "hint": f"{STRATEGY_PARAMS['cycle_rotation']['bull_code']} = {etf_name(STRATEGY_PARAMS['cycle_rotation']['bull_code'])}",
        },
        "bear_code": {
            "label": "熊市标的",
            "desc": "判定为熊市时切换持有的 ETF 代码。",
            "hint": f"{STRATEGY_PARAMS['cycle_rotation']['bear_code']} = {etf_name(STRATEGY_PARAMS['cycle_rotation']['bear_code'])}",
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
            "desc": "再平衡组合中的成长风格 ETF 代码。",
            "hint": f"{STRATEGY_PARAMS['monthly_rebalance']['bull_code']} = {etf_name(STRATEGY_PARAMS['monthly_rebalance']['bull_code'])}",
        },
        "bear_code": {
            "label": "防御端标的",
            "desc": "再平衡组合中的防御风格 ETF 代码。",
            "hint": f"{STRATEGY_PARAMS['monthly_rebalance']['bear_code']} = {etf_name(STRATEGY_PARAMS['monthly_rebalance']['bear_code'])}",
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
            "desc": "高抛低吸操作的标的代码，需处于白名单内；场外基金按日净值申赎。",
            "hint": f"{STRATEGY_PARAMS['dividend_swing']['code']} = "
                    f"{etf_name(STRATEGY_PARAMS['dividend_swing']['code'])}",
        },
        "ma_window": {
            "label": "锚定均线（日）",
            "desc": "判断价格偏高/偏低的参考均线周期，偏离度 = 收盘价 / 均线 - 1。",
            "hint": "120 = 约半年交易日；越大信号越平滑",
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
            "hint": "0.6 = 最多减到 60% 仓位；0 = 可空仓",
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
#       weights 中的代码必须在 SECTOR_ETFS 白名单内，否则该基准会被自动跳过。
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
# 008115 为场外基金，分红已通过「分红再投复权净值」逐日自动 reinvest，
# 不在此表登记现金分红，避免与净值增长重复计算；C 类销售服务费已含在净值中。
# 注意：512800 在 2025-07-07 有份额折算（约 1 拆 2，价格腰斩），
# 这属于份额拆分而非现金分红，回测统一用前复权价处理，不在此表登记。
# ---------------------------------------------------------------------------
ETF_DIVIDENDS: dict[str, list[dict]] = {
    "159915": [],  # 创业板ETF（易方达）成立以来 0 次现金分红
    "512800": [],  # 银行ETF（华宝）0 次现金分红
    "008115": [],  # 红利低波100基金（天弘联接C）分红再投已计入复权净值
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
    """校验标的代码全部属于 ETF 白名单；返回 (合法代码列表, 被拒绝列表)。"""
    valid, rejected = [], []
    for code in codes:
        code = normalize_code(code)
        if code in SECTOR_ETFS:
            valid.append(code)
        else:
            rejected.append(code)
    return valid, rejected
