"""官方登录实现由 CliWeave 插件提供；不安装插件也可运行 HTTP 网关。"""
import sys
from .native_plugin import module, MissingAuth, MissingAuthError

try:
    sys.modules[__name__] = module("official_auth")
except ValueError:
    OfficialAuth = MissingAuth
    AuthFlowError = MissingAuthError
