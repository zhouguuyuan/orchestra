"""Discover/load the optional in-process SeatMux protocol plugin only for external_sub.transport=plugin.

SeatMux SDK still owns authentication, accounts, ACP and native AGY processes; validate API contracts only,
without credential reads or silent subprocess fallback when plugins are missing/incompatible.
"""
from __future__ import annotations

from importlib import metadata

GROUP = "orchestra.backends"
NAME = "seatmux"
API_VERSION = 1
PROTOCOL_VERSION = 1
CAPABILITY = "model_session"

_loaded = None  # Cache only validated plugins, never failures; installation can be retried without restart.


class PluginUnavailable(RuntimeError):
    """Plugin missing, unimportable or incompatible; task not started."""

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
            f"external_sub.transport=plugin but no entry point found {GROUP}:{NAME};"
            "Install the seatmux distribution in Orchestra’s environment or explicitly restore transport: subprocess. No task started")
    try:
        plugin = entry.load()
    except Exception as exc:  # Report third-party import failures structurally, not as native execution failures.
        raise PluginUnavailable("seatmux_plugin_load_failed",
            f"Loading {entry.value} failed:{type(exc).__name__}: {exc}; no task started") from exc
    version = getattr(plugin, "api_version", None)
    capabilities = getattr(plugin, "capabilities", ())
    if (type(version) is not int or version != API_VERSION
            or not isinstance(capabilities, (list, tuple, set, frozenset)) or CAPABILITY not in capabilities
            or not callable(getattr(plugin, "open_model_session", None))):
        raise PluginUnavailable("seatmux_plugin_incompatible",
            f"SeatMux plugin {entry.value} api_version={version!r} capabilities={list(capabilities) if isinstance(capabilities, (list, tuple, set, frozenset)) else capabilities!r};"
            f"requires api_version={API_VERSION} and provides {CAPABILITY}. Upgrade seatmux or explicitly restore transport: subprocess. No task started")
    _loaded = plugin
    return plugin


def describe() -> dict:
    """Read-only metadata without plugin imports; include actual validated contracts when already loaded."""
    entry = _entry_point()
    dist = getattr(entry, "dist", None) if entry is not None else None
    return {"entry_point": f"{GROUP}:{NAME}", "discovered": entry is not None,
            "value": entry.value if entry is not None else None,
            "distribution": f"{dist.name} {dist.version}" if dist is not None else None,
            "verified": _loaded is not None,
            "api_version": getattr(_loaded, "api_version", None),
            "capabilities": sorted(_loaded.capabilities) if _loaded is not None else None}
