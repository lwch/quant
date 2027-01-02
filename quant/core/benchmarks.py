"""
benchmarks.py - 回测基准集合

基准与策略的区别
----------------
1. 基准是「固定权重买入持有」，**不叠加止损/熔断等主动风控**，保证参照系干净；
   否则基准会被风控干扰，无法作为「不主动操作」的对照。
2. 基准**不注册到 STRATEGY_REGISTRY**，因此不会出现在 Web 的策略选择列表里，
   也不会被 analysis.compare 计入「最优策略」排名。
3. 基准与策略共用同一套回测引擎、交易成本（佣金/滑点/T+1）、初始资金与数据区间，口径可比。

当前四条基准（定义在 config.BENCHMARKS）
----------------------------------------
  1. 等权买入持有：创业板与防御端各 50%，季度再平衡（默认主基准）
  2. 满仓创业板：单押成长风格
  3. 满仓防御端：单押防御风格（标的由 STRATEGY_PARAMS 的 bear_code 决定，默认银行ETF）
  4. 满仓红利低波100：单押 016128（dividend_swing 的专属基准）

部分策略只需与自身的满仓持有对照（见 config.STRATEGY_BENCHMARKS），
此时基准集合与「主基准」会随所选策略自动收敛，避免无关标的干扰。

point-in-time 口径
------------------
某标的尚未上市时自动排除，并在**当日已上市标的之间归一化**权重；
若某基准的所有标的都未上市，则当日空仓（净值持平）。
防御端 ETF 上市前，含它的基准自动跳过未上市段；
创业板 ETF 于 2011-12 上市，早于回测起点 2012-01，故含创业板的基准全程有效。
"""

from __future__ import annotations

from quant.core import analysis, config, engine, strategies


class FixedWeightStrategy(strategies.Strategy):
    """固定目标权重的买入持有基准策略（仅供基准模块内部使用）。"""

    name = "fixed_weight_benchmark"

    def generate(self, date, data, current_weights=None):
        w = {}
        for code, target in self.params["weights"].items():
            if code in data and data[code]["close"].notna().any():
                w[code] = float(target)
        return self._normalize(w, 1.0)


def benchmark_specs() -> list[dict]:
    """返回有效基准配置（过滤掉权重为 0 或缺失的标的）。"""
    out = []
    for spec in config.BENCHMARKS:
        weights = {c: w for c, w in spec["weights"].items() if float(w) > 0}
        if weights:
            out.append({**spec, "weights": weights})
    return out


def label_map() -> dict[str, str]:
    return {s["key"]: s["label"] for s in benchmark_specs()}


def is_dedicated(strategy_names) -> bool:
    """所选策略是否全部声明了专属基准（非空选择）。"""
    names = list(strategy_names or [])
    return bool(names) and all(n in config.STRATEGY_BENCHMARKS for n in names)


def select_benchmark_keys(strategy_names=None) -> list[str]:
    """按所选策略决定基准集合；无策略信息时用默认三条基准（不含红利低波）。"""
    all_keys = [s["key"] for s in benchmark_specs()]
    if is_dedicated(strategy_names):
        wanted: set[str] = set()
        for name in strategy_names:
            wanted.update(config.STRATEGY_BENCHMARKS[name])
        return [k for k in all_keys if k in wanted]
    default = set(config.DEFAULT_BENCHMARK_KEYS)
    return [k for k in all_keys if k in default]


def primary_benchmark_key(strategy_names=None) -> str:
    """KPI「超额(vs基准)」的参照：专属基准取第一条，否则用默认主基准。"""
    keys = select_benchmark_keys(strategy_names)
    if is_dedicated(strategy_names) and keys:
        return keys[0]
    return config.PRIMARY_BENCHMARK if config.PRIMARY_BENCHMARK in keys else (keys[0] if keys else config.PRIMARY_BENCHMARK)


def run_benchmarks(universe: dict, trade_config: dict | None = None,
                   risk_config: dict | None = None, keys=None) -> dict[str, dict]:
    """跑指定基准（默认只跑默认基准集合），返回 {key: 回测结果}，结果与策略回测同构。"""
    allow = set(select_benchmark_keys() if keys is None else keys)
    specs = [s for s in benchmark_specs() if s["key"] in allow]
    return run_specs(universe, specs, trade_config, risk_config)


def used_codes(results: dict, universe_codes=None) -> list[str]:
    """提取回测中实际成交或持仓过的标的，按 universe_codes 顺序排列。"""
    used: set[str] = set()
    for res in (results or {}).values():
        trades = res.get("trades")
        if trades is not None and not trades.empty and "code" in trades.columns:
            used.update(str(c) for c in trades["code"].dropna().unique())
        mh = res.get("monthly_holdings") or {}
        codes = mh.get("codes") or []
        weights = mh.get("weights") or []
        for ci, c in enumerate(codes):
            if any(len(row) > ci and float(row[ci]) > 0 for row in weights):
                used.add(str(c))
    if not used:
        return [str(c) for c in (universe_codes or [])]
    order = {str(c): i for i, c in enumerate(universe_codes or [])}
    return sorted(used, key=lambda c: order.get(c, 999))


def dynamic_specs(codes) -> list[dict]:
    """按回测实际用到的标的生成基准：等权买入持有 + 各标的满仓持有。"""
    codes = [str(c) for c in (codes or []) if c]
    if not codes:
        return []
    specs: list[dict] = []
    if len(codes) >= 2:
        w = 1.0 / len(codes)
        specs.append({
            "key": "used_equal_weight",
            "label": "等权买入持有(" + "+".join(config.etf_short(c) for c in codes) + ")",
            "weights": {c: w for c in codes},
            "rebalance_days": 60,
        })
    for c in codes:
        specs.append({
            "key": f"hold_{c}",
            "label": f"满仓{config.etf_short(c)}",
            "weights": {c: 1.0},
            # 每日评估以便在标的上市后首个交易日立即建仓，建仓后目标恒定不再换手
            "rebalance_days": 1,
        })
    return specs


def run_specs(universe: dict, specs: list[dict], trade_config: dict | None = None,
              risk_config: dict | None = None) -> dict[str, dict]:
    """跑一组显式基准规格，与策略回测共用引擎、成本与区间，但不叠加主动风控。"""
    tc = {**config.trade_config(), **(trade_config or {})}
    rc = {
        **config.RISK_CONFIG,
        "stop_loss": 99.0,
        "take_profit_trail": 0.0,
        "max_single_weight": 1.0,
        **(risk_config or {}),
    }
    results = {}
    for spec in specs:
        strat = FixedWeightStrategy({
            "weights": spec["weights"],
            "rebalance_days": spec.get("rebalance_days", 60),
        })
        results[spec["key"]] = engine.BacktestEngine(universe, strat, tc, rc).run()
    return results


def metric_rows(bench_results: dict[str, dict], labels: dict[str, str] | None = None) -> list[dict]:
    """生成与 analysis.compare 列兼容的基准指标行（供对比表 / 柱状图使用）。"""
    labels = label_map() if labels is None else labels
    rows = []
    for key, res in bench_results.items():
        m = analysis.compute_metrics(res)
        s = analysis.trade_stats(res.get("trades"))
        m.update({k: s[k] for k in ("trade_count", "trade_win_rate", "profit_factor", "total_fees")})
        m["strategy"] = labels.get(key, key)
        m["key"] = key
        m["is_benchmark"] = True
        rows.append(m)
    return rows
