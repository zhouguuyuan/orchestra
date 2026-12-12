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
    return (cfg.settings.get("native_claude_bridge") is True
            or cfg.settings.get("native_cliweave_bridge") is True)


def bridges(cfg, target) -> bool:
    if cfg.settings.get("native_cliweave_bridge") is True:
        return target.channel in {"claude-official", "codex-official"}
    return cfg.settings.get("native_claude_bridge") is True and target.channel == "claude-official"


def session_for(target, timeout=600):
    # 旧开关和旧插件仍可使用 Claude；Codex 必须由新插件显式提供工厂。
    if target.channel == "claude-official":
        return ClaudeBridgeSession(target, timeout)
    from types import SimpleNamespace
    from . import codex_session
    from .server_search import relay_tool

    factory = getattr(module("orchestra"), "session_for", None)
    if factory is None:
        raise ValueError("Codex 模型桥需要 CliWeave >= 0.3.0；旧 Claude 开关仍可使用")
    connection = SimpleNamespace(prepare_session=codex_session.prepare_codex_session)
    return factory(target, timeout=timeout, connection=connection,
                   tool_adapter=lambda tool: tool if tool.get("type", "custom") == "custom" else relay_tool(tool))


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
