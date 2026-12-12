"""可选原生插件加载；未安装时不影响普通 HTTP 网关。"""
from importlib import import_module

INSTALL = "缺少或无法加载 CliWeave 原生插件；安装 CliWeave wheel 或 orchestra-harness[native] 后重启本实例"


def module(name):
    try:
        return import_module("cliweave." + name)
    except ImportError as exc:
        raise ValueError(INSTALL) from exc


class MissingAuthError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class MissingAuth:
    def __init__(self, *args, **kwargs):
        pass

    async def close(self):
        pass

    def __getattr__(self, name):
        raise MissingAuthError(503, INSTALL)
