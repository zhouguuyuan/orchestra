"""CliWeave supplies official Codex authentication; native credentials are not copied."""
import sys
from .native_plugin import module, MissingAuth

try:
    sys.modules[__name__] = module("codex_auth")
except ValueError:
    CodexAuth = MissingAuth
