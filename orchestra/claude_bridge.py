"""CliWeave 模型桥插件适配；池、费用和工具执行权限仍归 Orchestra/前端。"""
from .native_plugin import INSTALL, module

try:
    _plugin = module("orchestra")
    _Base = _plugin.ClaudeBridgeSession
    _history = module("bridge").importable_history
except ValueError:
    _Base = object
    _history = None


def bridge_enabled(cfg) -> bool:
    return cfg.settings.get("native_claude_bridge") is True


def bridges(cfg, target) -> bool:
    return bridge_enabled(cfg) and target.channel == "claude-official"


def importable_history(body, results):
    return _history is not None and _history(body, results)


class ClaudeBridgeSession(_Base):
    def __init__(self, target, timeout=600):
        if _Base is object:
            raise ValueError(INSTALL)
        from . import super_session
        from .server_search import relay_tool

        super().__init__(target, timeout, connection=super_session,
            tool_adapter=lambda tool: tool if tool.get("type", "custom") == "custom" else relay_tool(tool))
