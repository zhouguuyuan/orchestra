"""Orchestra —— 原生 Harness 的执行策略、协作派工与资源调度层。

Gateway、原生会话、SeatMux 可选后端与 PraxisMesh 集成各有独立边界。

转发路径不修改 Agent 的 settings.json；显式 CLI 切换由 switcher 独立处理，
源码开发不代表获得修改宿主设置或切换运行服务的授权。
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

__version__ = "0.1.13"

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
