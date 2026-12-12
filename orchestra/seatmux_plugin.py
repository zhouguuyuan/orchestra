"""SeatMux 可选进程内协议插件的发现与加载；仅 external_sub.transport=plugin 时使用。

认证、账号、ACP 与原生 AGY 进程仍归 SeatMux SDK；这里只校验 API 契约，
不读取凭据，也不在插件缺失或不兼容时静默改用 subprocess 包装进程。
"""
from __future__ import annotations

from importlib import metadata

GROUP = "orchestra.backends"
NAME = "seatmux"
API_VERSION = 1
PROTOCOL_VERSION = 1
CAPABILITY = "model_session"

_loaded = None  # 只缓存已通过契约校验的插件；失败不缓存，安装后无需重启即可重试。


class PluginUnavailable(RuntimeError):
    """插件未安装、无法导入或契约不兼容；任务尚未启动。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _entry_point():
    found = list(metadata.entry_points(group=GROUP, name=NAME))
    return found[0] if found else None


def load():
    global _loaded
    if _loaded is not None:
        return _loaded
    entry = _entry_point()
    if entry is None:
        raise PluginUnavailable("seatmux_plugin_not_installed",
            f"external_sub.transport=plugin，但未找到入口点 {GROUP}:{NAME}；"
            "请在 Orchestra 同一环境安装分发 seatmux，或改回 transport: subprocess。未启动任务")
    try:
        plugin = entry.load()
    except Exception as exc:  # 第三方导入失败须结构化报告，而不是冒充原生失败
        raise PluginUnavailable("seatmux_plugin_load_failed",
            f"加载 {entry.value} 失败：{type(exc).__name__}: {exc}；未启动任务") from exc
    version = getattr(plugin, "api_version", None)
    capabilities = getattr(plugin, "capabilities", ())
    if (type(version) is not int or version != API_VERSION
            or not isinstance(capabilities, (list, tuple, set, frozenset)) or CAPABILITY not in capabilities
            or not callable(getattr(plugin, "open_model_session", None))):
        raise PluginUnavailable("seatmux_plugin_incompatible",
            f"SeatMux 插件 {entry.value} api_version={version!r} capabilities={list(capabilities) if isinstance(capabilities, (list, tuple, set, frozenset)) else capabilities!r}；"
            f"需要 api_version={API_VERSION} 且提供 {CAPABILITY}。请升级 seatmux 或改回 transport: subprocess。未启动任务")
    _loaded = plugin
    return plugin


def describe() -> dict:
    """只读元数据，不导入插件代码；已加载时附带实际校验过的契约。"""
    entry = _entry_point()
    dist = getattr(entry, "dist", None) if entry is not None else None
    return {"entry_point": f"{GROUP}:{NAME}", "discovered": entry is not None,
            "value": entry.value if entry is not None else None,
            "distribution": f"{dist.name} {dist.version}" if dist is not None else None,
            "verified": _loaded is not None,
            "api_version": getattr(_loaded, "api_version", None),
            "capabilities": sorted(_loaded.capabilities) if _loaded is not None else None}
