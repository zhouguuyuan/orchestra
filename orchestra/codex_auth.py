"""Codex 官方认证协议由 CliWeave 插件提供，不复制原生凭据。"""
import sys
from .native_plugin import module, MissingAuth

try:
    sys.modules[__name__] = module("codex_auth")
except ValueError:
    CodexAuth = MissingAuth
