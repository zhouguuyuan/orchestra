"""Trusted host entry for the optional PraxisMesh plugin, never automatically imported by Platform."""
from __future__ import annotations

import argparse
from importlib.metadata import version
from pathlib import Path
from urllib.parse import urlsplit

PLUGIN_ID = "orchestra"
PERMISSIONS = ("network", "process.execute", "workspace.read", "workspace.write")


def _runtime_class():
    from praxismesh.runtime.process import ProcessRuntime, RuntimeEvent

    class GatewayRuntime(ProcessRuntime):
        name = "orchestra"
        executable = "orchestra"

        def __init__(self, home, *, config, gateway_url=None, executable=None):
            from .service import gateway_url as resolve_gateway_url

            super().__init__(home, executable=executable)
            gateway_url = resolve_gateway_url(gateway_url)
            self.config = Path(config).expanduser().resolve(strict=True)
            if not self.config.is_file():
                raise ValueError("An explicit external gateway configuration file is required; production configuration is neither copied nor created")
            parts = urlsplit(gateway_url)
            if (parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "localhost", "::1"}
                    or parts.username or parts.password or parts.path not in ("", "/") or parts.query or parts.fragment):
                raise ValueError("Gateway must be an explicit local HTTP endpoint without credentials/path")
            self.gateway_url = gateway_url

        def command(self, request):
            command = [self.executable, "sub", "--config", str(self.config), "--cwd", str(Path(request.cwd).resolve()),
                       "--timeout", str(request.timeout), "--gateway-url", self.gateway_url]
            if request.model:
                if (not isinstance(request.model, str) or request.model.startswith("-")
                        or any(ord(c) < 32 for c in request.model)):
                    raise ValueError("execution_target must be explicit without options/control characters")
                command += ["--model", request.model]
            return command

        def session(self, record):
            value = record.get("session_id")
            return value if isinstance(value, str) and value else None

        def normalize(self, record):
            events = [RuntimeEvent("agent.turn_ended", record)]
            if isinstance(record.get("response"), str):
                events.append(RuntimeEvent("agent.message", {"text": record["response"]}))
            if record.get("usage") is not None:
                events.append(RuntimeEvent("usage.updated", {"usage": record["usage"]}))
            return events

        def capabilities(self):
            return {**super().capabilities(), "accounts": "external_owner", "model_selection": "external_owner",
                    "automatic_replay": False, "permission_requests": False,
                    "detail": "External plugin executor owns authentication/pool selection; no automatic replay, resume or read-only guarantee"}

    return GatewayRuntime


def register(*, home=None, registry=None):
    """Explicit trusted host calls only; every Runtime creation rechecks plugin state and grants."""
    from praxismesh.plugins import PluginManager
    from praxismesh.plugins.manifest import PluginError
    from praxismesh.runtime import register_runtime

    def factory(state_home, **options):
        plugin = PluginManager(home or state_home).get(PLUGIN_ID)
        if not plugin["enabled"]:
            raise PluginError("disabled", "orchestra plugin is disabled")
        if not plugin["compatible"] or plugin["version"] != version("orchestra-harness"):
            raise PluginError("incompatible", "Install an orchestra distribution matching the selected marketplace snapshot")
        if not set(PERMISSIONS) <= set(plugin["granted_permissions"]):
            raise PluginError("permission_required", "Gateway Runtime lacks explicitly granted plugin permissions")
        return _runtime_class()(state_home, **options)

    registrar = registry.register if registry is not None else register_runtime
    registrar("orchestra", factory, requires_configuration=True)


def main(argv=None):
    """Explicit plugin CLI delegates to native Platform CLI after registration; Platform itself has no dependency here."""
    import sys
    from praxismesh.cli import main as platform_main

    arguments = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--data-home", type=Path)
    selected, _ = parser.parse_known_args(arguments)
    register(home=selected.data_home)
    return platform_main(arguments)
