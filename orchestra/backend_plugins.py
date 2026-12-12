"""可选执行后端目录；SeatMux 独立部署，认证与账号池仍归外部系统。"""
from __future__ import annotations

import os
import shutil
from pathlib import Path


def parse_backend_plugins(raw) -> dict[str, bool]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or set(raw) - {"seatmux"}:
        raise ValueError("backend_plugins 当前只支持 seatmux；不动态导入任意第三方代码")
    result = {}
    for name, spec in raw.items():
        if not isinstance(spec, dict) or set(spec) != {"enabled"} or type(spec['enabled']) is not bool:
            raise ValueError("backend_plugins.seatmux 须恰好包含布尔 enabled")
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
             "note": "启停仅控制 Orchestra 新派工；不启停 SeatMux 服务，不改账号或在途任务。"
                     "登记需显式配置 external_sub 的独立安装路径，不导入凭据或 vendor 源码。"}
    if spec is not None and getattr(spec, "transport", "subprocess") == "plugin":
        from .seatmux_plugin import describe

        # 只读入口点元数据，不导入第三方代码；契约在首个模型会话加载时校验。
        plugin = describe()
        row.update(discovered=plugin["discovered"], available=plugin["discovered"] and seatmux_enabled(cfg),
                   transport="plugin", execution_method="seatmux_plugin", plugin=plugin,
                   executable_discovered=installed,
                   capabilities=["native_task", "model_session"] if plugin["discovered"] else ["native_task"])
    return [row]
