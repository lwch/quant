"""quant - ETF 量化交易系统

包结构
--------
quant.core     数据、配置、内置策略与回测引擎
quant.reports  回测研报、区间市场报告与牛市雷达
quant.service  Web 服务、微信推送与每日定时任务
"""

from pathlib import Path

# 仓库根目录（data/、output/ 与 web/ 静态资源所在处）
PROJECT_ROOT = Path(__file__).resolve().parent.parent

__version__ = "1.0.0"

__all__ = ["PROJECT_ROOT", "__version__"]
