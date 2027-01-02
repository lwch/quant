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
    """返回有效基准配置（过滤掉引用白名单外代码的配置项）。"""
    out = []
    for spec in config.BENCHMARKS:
        weights = {c: w for c, w in spec["weights"].items() if c in config.SECTOR_ETFS}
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
    tc = {**config.trade_config(), **(trade_config or {})}
    rc = {
        **config.RISK_CONFIG,
        # 关闭主动风控，保证基准是纯买入持有（组合熔断已移除）
        "stop_loss": 99.0,
        "take_profit_trail": 0.0,
        "max_single_weight": 1.0,
        **(risk_config or {}),
    }
    allow = set(select_benchmark_keys() if keys is None else keys)
    results = {}
    for spec in benchmark_specs():
        if allow is not None and spec["key"] not in allow:
            continue
        strat = FixedWeightStrategy({
            "weights": spec["weights"],
            "rebalance_days": spec.get("rebalance_days", 60),
        })
        results[spec["key"]] = engine.BacktestEngine(universe, strat, tc, rc).run()
    return results


def metric_rows(bench_results: dict[str, dict]) -> list[dict]:
    """生成与 analysis.compare 列兼容的基准指标行（供对比表 / 柱状图使用）。"""
    labels = label_map()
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
