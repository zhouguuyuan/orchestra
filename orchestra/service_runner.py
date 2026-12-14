"""Explicit resident-service first-configuration mode; a blank console is not executable model configuration."""
from __future__ import annotations

import argparse
from pathlib import Path

import yaml

from .config import ConfigError, GatewayConfig


EMPTY_CONFIGURATION = {"settings": {"env_file": ""}, "providers": {}, "model_aliases": {}}


def load_configuration(path, *, setup_mode=False):
    try:
        return GatewayConfig.load(path), False
    except ConfigError:
        # Serve setup only for the exact deployer-generated blank config; preserve all other configuration errors.
        raw = yaml.safe_load(Path(path).read_text())
        if not setup_mode or raw != EMPTY_CONFIGURATION:
            raise
        return GatewayConfig(settings={"env_file": ""}, source_path=str(path)), True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--host", choices=["127.0.0.1"], default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--setup-mode", action="store_true", help="Only the exact blank configuration may start the first-setup console; no models enabled")
    args = parser.parse_args(argv)
    cfg, setup_only = load_configuration(args.config, setup_mode=args.setup_mode)
    from .app import create_app
    import uvicorn
    app = create_app(cfg, str(args.ledger))
    if setup_only:
        from fastapi.routing import APIRoute
        def setup_health():
            return {"ok": True, "configured": False, "mode": "setup", "model_runtime": "unconfigured"}
        app.router.routes.insert(0, APIRoute("/healthz", setup_health, methods=["GET"]))
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
