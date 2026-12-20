"""
quant - ETF 量化交易系统

严格限定标的池为白名单 ETF（当前为创业板ETF + 能源ETF），提供数据获取、回测引擎、模拟盘与绩效报告。
内置策略已全部清空，strategies.py 仅保留可扩展的策略框架，按需注册自定义策略后即可回测。
"""

from . import analysis, config, data, engine, report, strategies

__all__ = ["config", "data", "strategies", "engine", "analysis", "report"]
__version__ = "1.0.0"
