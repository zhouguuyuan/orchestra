"""Orchestra —— 原生 Harness 的执行策略、协作派工与资源调度层。

Gateway、原生会话、SeatMux 可选后端与 PraxisMesh 集成各有独立边界。

转发路径不修改 Agent 的 settings.json；部署命令在服务就绪后合并客户端接线，
不修改原生登录、权限、hooks 或接管其他网关。
"""
from .config import GatewayConfig
from .engine import Gateway, GatewayError
from .types import (
    Decision,
    GatewayRequest,
    ModelSpec,
    ProviderSpec,
    QuotaSnapshot,
    Usage,
    WindowSpec,
)

__version__ = "0.1.6"

__all__ = [
    "GatewayConfig",
    "Gateway",
    "GatewayError",
    "ProviderSpec",
    "ModelSpec",
    "WindowSpec",
    "Usage",
    "QuotaSnapshot",
    "GatewayRequest",
    "Decision",
]
