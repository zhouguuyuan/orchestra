"""Installed resident-command entry, independent of checkout/current directory."""
from __future__ import annotations

import sys


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] in {"on", "off", "status", "url", "restart", "configure", "publish", "deploy", "doctor"}:
        # Existing ledger dashboards remain explicitly available through orchestra status --config PATH.
        if arguments[0] != "status" or "--config" not in arguments:
            from .service import main as service_main
            return service_main(arguments)
    from .cli import main as gateway_main
    if arguments and arguments[0] in {"-h", "--help"}:
        print("Orchestra commands: deploy / doctor / on / off / status / url / restart / configure / publish [--home PATH]; no checkout required.")
        print("Detailed Gateway, native Harness and collaboration entry points follow:")
    return gateway_main(arguments)


if __name__ == "__main__":
    raise SystemExit(main())
