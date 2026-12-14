"""CliWeave supplies official login; HTTP gateway operation does not require that plugin."""
import sys
from .native_plugin import module, MissingAuth, MissingAuthError

try:
    sys.modules[__name__] = module("official_auth")
except ValueError:
    OfficialAuth = MissingAuth
    AuthFlowError = MissingAuthError
