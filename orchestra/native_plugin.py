"""Optional native-plugin loading; absence does not affect the ordinary HTTP gateway."""
from importlib import import_module

INSTALL = "CliWeave native plugin is missing or cannot be loaded; install the CliWeave wheel or orchestra-harness[native], then restart this instance"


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
