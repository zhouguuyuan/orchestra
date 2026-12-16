"""Orchestra: execution policy, collaborative dispatch and resource scheduling for native Harnesses.

Gateway, native sessions, optional SeatMux backend and PraxisMesh integration retain independent boundaries.

Forwarding leaves Agent settings.json unchanged; deployment merges client wiring after service readiness,
without changing native login/permissions/hooks or taking over other gateways.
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

__version__ = "0.1.26"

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
