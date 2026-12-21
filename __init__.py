"""
quant - ETF 量化交易系统

严格限定标的池为白名单 ETF（当前为创业板ETF + 银行ETF），提供数据获取、回测引擎、模拟盘与绩效报告。
内置策略见 strategies.py 的 STRATEGY_REGISTRY，可按需注册自定义策略扩展。
"""

import analysis, config, data, engine, report, strategies

__all__ = ["config", "data", "strategies", "engine", "analysis", "report"]
__version__ = "1.0.0"
