"""orchestra —— 多 API 聚合网关。

Agent → 本网关（一个稳定地址） → 路由/额度/缓存亲和 → 多个上游渠道。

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

__version__ = "0.1.0"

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
