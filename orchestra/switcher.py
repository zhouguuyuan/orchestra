"""Retired compatibility entry: old gateway switching no longer creates services, restores settings or starts old processes."""
from __future__ import annotations

import sys


def main(argv=None) -> int:
    print("Legacy gateway switching is retired; use orchestra on / url / super.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
