"""Optional backend catalog; SeatMux is independently deployed and external systems own authentication/accounts."""
from __future__ import annotations

import os
import shutil
from pathlib import Path


def parse_backend_plugins(raw) -> dict[str, bool]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or set(raw) - {"seatmux"}:
        raise ValueError("backend_plugins currently supports seatmux only, without arbitrary dynamic third-party imports")
    result = {}
    for name, spec in raw.items():
        if not isinstance(spec, dict) or set(spec) != {"enabled"} or type(spec['enabled']) is not bool:
            raise ValueError("backend_plugins.seatmux must contain exactly a boolean enabled")
        result[name] = spec['enabled']
    return result


def seatmux_enabled(cfg) -> bool:
    return getattr(cfg, "backend_plugins", {}).get("seatmux", True)


def backend_catalog(cfg) -> list[dict]:
    spec = cfg.external_sub if cfg is not None else None
    executable = spec.executable if spec is not None else shutil.which("seatmux")
    installed = bool(executable and Path(executable).is_file() and os.access(executable, os.X_OK))
    row = {"id": "seatmux", "label": "SeatMux", "optional": True,
             "configured": spec is not None, "discovered": installed,
             "enabled": seatmux_enabled(cfg), "available": installed and spec is not None and seatmux_enabled(cfg),
             "capabilities": ["native_task"], "transport": "acp", "execution_method": "seatmux_acp",
             "authentication_owner": "seatmux", "accounts_owner": "seatmux", "quota_owner": "seatmux",
             "generation_verified": False, "manages_external_service": False,
             "note": "Enable/disable controls only new Orchestra dispatch, not SeatMux services, accounts or in-flight tasks."
                     "Registration requires an explicit independent external_sub installation path, never credential/vendor imports."}
    if spec is not None and getattr(spec, "transport", "subprocess") == "plugin":
        from .seatmux_plugin import describe

        # Read entry-point metadata only; validate the contract when the first model session loads.
        plugin = describe()
        row.update(discovered=plugin["discovered"], available=plugin["discovered"] and seatmux_enabled(cfg),
                   transport="plugin", execution_method="seatmux_plugin", plugin=plugin,
                   executable_discovered=installed,
                   capabilities=["native_task", "model_session"] if plugin["discovered"] else ["native_task"])
    return [row]
