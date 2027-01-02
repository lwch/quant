"""quant.core.strategies - 策略框架与内置策略

包结构
--------
base.py               Strategy 基类与通用工具（目标权重接口、风控开关钩子）
cycle_rotation.py     牛熊风格轮动（创业板 ↔ 银行ETF）
monthly_rebalance.py  月末固定权重再平衡（创业板 + 银行ETF）
dividend_swing.py     红利低波100基金（016128）年线偏离高抛低吸

如何新增策略
------------
1. 在本包内新建文件（如 my_strategy.py），继承 Strategy 基类，设置唯一的 name，
   实现 generate(date, data, current_weights)。
2. 如需默认参数，在 quant/core/config.py 的 STRATEGY_PARAMS 中增加同名键。
3. 在下方 STRATEGY_REGISTRY 中注册：{"name": YourClass}。
注册后 Web 界面与命令行会自动识别该策略，无需改动其他模块。
"""

from __future__ import annotations

from quant.core.strategies.base import Strategy
from quant.core.strategies.cycle_rotation import CycleRotation
from quant.core.strategies.dividend_swing import DividendSwing
from quant.core.strategies.monthly_rebalance import MonthlyRebalance

# ---------------------------------------------------------------------------
# 策略注册表
# 新增策略后在此注册，例如：{"my_strategy": MyStrategy}
# ---------------------------------------------------------------------------
STRATEGY_REGISTRY: dict[str, type[Strategy]] = {
    "cycle_rotation": CycleRotation,
    "monthly_rebalance": MonthlyRebalance,
    "dividend_swing": DividendSwing,
}


def build_strategy(name: str, params: dict | None = None) -> Strategy:
    """按名称构造策略。"""
    if name not in STRATEGY_REGISTRY:
        raise ValueError(
            f"未知策略 {name}。当前已注册策略：{list(STRATEGY_REGISTRY) or '（空）'}。"
            "请先实现策略类并注册到 STRATEGY_REGISTRY。"
        )
    return STRATEGY_REGISTRY[name](params)


__all__ = [
    "Strategy",
    "CycleRotation",
    "MonthlyRebalance",
    "DividendSwing",
    "STRATEGY_REGISTRY",
    "build_strategy",
]
