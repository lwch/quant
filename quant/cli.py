"""
cli.py - 命令行入口

用法示例（在本文件所在目录执行）
--------
python3 cli.py data                          # 检查数据源与标的池
python3 cli.py compare                       # 跑全部已注册策略对比并生成报告
python3 cli.py backtest --strategy <key>     # 跑单个策略
python3 cli.py sim --strategy <key>          # 生成模拟盘信号

回测与报告默认附带三条基准对照（等权买入持有 / 满仓创业板 / 满仓防御端），
由 benchmarks.py 独立运行，不注册为策略。
"""

from __future__ import annotations

import argparse
from pathlib import Path

from quant.core import analysis, benchmarks, config, data, engine, strategies
from quant.reports import report


def _load(codes, start, end, allow_synthetic):
    code_list = [c.strip() for c in codes.split(",")] if codes else None
    return data.load_universe(code_list, start, end, allow_synthetic=allow_synthetic)


def cmd_data(args):
    universe, meta = _load(args.codes, args.start, args.end, True)
    data.save_meta(meta)
    print(f"数据源: {meta['source']}  区间: {meta['start']} ~ {meta['end']}  交易日: {meta['trading_days']}")
    print(f"标的池: {len(meta['codes'])} 只 ETF")
    for c in meta["codes"]:
        n = len(universe[c])
        print(f"  {c} {config.SECTOR_ETFS[c]:<12} {n} 条")
    if meta["errors"]:
        print("获取失败（已降级）:", meta["errors"])
    if meta["is_synthetic"]:
        print("注意：含合成演示数据，不可用于投资决策。")
    return universe, meta


def _run_one(universe, name, params=None):
    strategy = strategies.build_strategy(name, params)
    bt = engine.BacktestEngine(universe, strategy)
    return bt.run()


def _require_strategies():
    if not strategies.STRATEGY_REGISTRY:
        raise SystemExit(
            "当前无已注册策略（内置策略已全部删除）。请先在 quant/core/strategies/ 中实现策略类，"
            "并注册到 STRATEGY_REGISTRY 后重试。"
        )


def cmd_backtest(args):
    _require_strategies()
    universe, meta = _load(args.codes, args.start, args.end, not args.no_synthetic)
    result = _run_one(universe, args.strategy)
    m = analysis.compute_metrics(result)
    ts = analysis.trade_stats(result["trades"])
    print(f"\n=== {args.strategy} ===")
    print(analysis.format_summary(m))
    print(f"索提诺 {m['sortino']:.2f} ｜ 日胜率 {m['daily_win_rate'] * 100:.2f}% ｜ "
          f"交易 {ts['trade_count']} 笔 ｜ 已实现胜率 {ts['trade_win_rate'] * 100:.2f}% ｜ 费用 ¥{ts['total_fees']:,.0f}")
    bench = benchmarks.run_benchmarks(universe)
    out = report.generate_report({args.strategy: result}, meta, bench_results=bench,
                                 output_path=Path(args.output) if args.output else None)
    print(f"报告已生成: {out}")
    return result


def cmd_compare(args):
    _require_strategies()
    universe, meta = _load(args.codes, args.start, args.end, not args.no_synthetic)
    names = args.strategies.split(",") if args.strategies else list(strategies.STRATEGY_REGISTRY)
    results = {n: _run_one(universe, n) for n in names}
    bench = benchmarks.run_benchmarks(universe)
    cmp = analysis.compare(results)
    print("\n=== 策略对比 ===")
    print(cmp[["total_return", "annual_return", "sharpe", "max_drawdown", "calmar", "trade_count"]].to_string(
        formatters={
            "total_return": lambda x: f"{x*100:.2f}%",
            "annual_return": lambda x: f"{x*100:.2f}%",
            "max_drawdown": lambda x: f"{x*100:.2f}%",
            "sharpe": lambda x: f"{x:.2f}",
            "calmar": lambda x: f"{x:.2f}",
        }
    ))
    signals = {}
    if args.with_sim:
        for n in names:
            sim = engine.SimAccount(universe, strategies.build_strategy(n))
            signals[n] = sim.get_signal()
    print("\n=== 基准对照（固定权重买入持有，关闭主动风控）===")
    for r in benchmarks.metric_rows(bench):
        print(f"  {r['strategy']:<22} 累计 {r['total_return']*100:8.2f}% ｜ "
              f"年化 {r['annual_return']*100:7.2f}% ｜ 最大回撤 {r['max_drawdown']*100:7.2f}% ｜ "
              f"夏普 {r['sharpe']:.2f}")
    out = report.generate_report(results, meta, signals=signals or None, bench_results=bench,
                                 output_path=Path(args.output) if args.output else None)
    print(f"\n报告已生成: {out}")
    return results


def cmd_sim(args):
    _require_strategies()
    universe, meta = _load(args.codes, args.start, args.end, not args.no_synthetic)
    strategy = strategies.build_strategy(args.strategy)
    sim = engine.SimAccount(universe, strategy, state_file=args.state)
    signal = sim.get_signal()
    path = sim.save_signal(signal)
    print(f"\n=== 模拟盘信号 · {args.strategy} ===")
    print(f"截至 {signal['as_of']} ｜ 权益 ¥{signal['final_equity']:,.2f} ｜ 现金 ¥{signal['cash']:,.2f}")
    print("当前持仓:", signal["current_positions"] or "空仓")
    print("次日目标权重:", signal["target_weights_next_day"])
    print("待执行订单:", signal["orders"])
    print(f"状态已保存: {path}")
    return signal


def main(argv=None):
    parser = argparse.ArgumentParser(description="ETF 量化交易系统（白名单标的，支持回测与模拟盘）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--codes", help="逗号分隔的 ETF 代码，默认使用全部标的池")
        p.add_argument("--start", help="起始日期 YYYY-MM-DD")
        p.add_argument("--end", help="结束日期 YYYY-MM-DD")
        p.add_argument("--no-synthetic", action="store_true", help="禁止合成数据降级（数据源失败则报错）")

    p_data = sub.add_parser("data", help="检查数据源与标的池")
    common(p_data)
    p_data.set_defaults(func=cmd_data)

    p_bt = sub.add_parser("backtest", help="回测单个策略")
    common(p_bt)
    p_bt.add_argument("--strategy", required=True, choices=list(strategies.STRATEGY_REGISTRY),
                      help="策略名（当前可用：" + (", ".join(strategies.STRATEGY_REGISTRY) or "无，请先注册策略") + "）")
    p_bt.add_argument("--output", help="报告输出路径")
    p_bt.set_defaults(func=cmd_backtest)

    p_cmp = sub.add_parser("compare", help="多策略对比并生成报告")
    common(p_cmp)
    p_cmp.add_argument("--strategies", help="逗号分隔的策略名，默认全部")
    p_cmp.add_argument("--with-sim", action="store_true", help="同时生成模拟盘信号")
    p_cmp.add_argument("--output", help="报告输出路径")
    p_cmp.set_defaults(func=cmd_compare)

    p_sim = sub.add_parser("sim", help="生成模拟盘信号")
    common(p_sim)
    p_sim.add_argument("--strategy", required=True, choices=list(strategies.STRATEGY_REGISTRY),
                       help="策略名（当前可用：" + (", ".join(strategies.STRATEGY_REGISTRY) or "无，请先注册策略") + "）")
    p_sim.add_argument("--state", help="状态文件路径")
    p_sim.set_defaults(func=cmd_sim)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
