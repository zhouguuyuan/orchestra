"""Installed resident-command entry, independent of checkout/current directory."""
from __future__ import annotations

import sys


_WORDMARK = r"""       ╭╮                                     ╭───╮
  ────╱─│──────────  O r c h e s t r a  ──────│───│────
  ───╱──╯───────────────────────────────────●─╯───│────
  ──(───╮───────────♪───────────────────────────●─╯────
  ───╲╭─┼─╮──────────────────────♫──────────────────────
  ────╰─┼─╯─────────────────────────────────────────────
       ╰╯"""


def _show_wordmark():
    """Decorate interactive help only. Pipes and narrow terminals keep plain help."""
    import os
    import shutil

    if not sys.stdout.isatty() or shutil.get_terminal_size().columns < 58:
        return
    try:
        _WORDMARK.encode(sys.stdout.encoding or "ascii")
    except UnicodeEncodeError:
        return
    term = os.environ.get("TERM", "")
    if "NO_COLOR" not in os.environ and "256color" in term:
        print("\033[38;5;222m" + _WORDMARK + "\033[0m\n")
    else:
        print(_WORDMARK + "\n")


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] in {"on", "off", "status", "url", "restart", "configure", "publish", "deploy", "doctor"}:
        # Existing ledger dashboards remain explicitly available through orchestra status --config PATH.
        if arguments[0] != "status" or "--config" not in arguments:
            from .service import main as service_main
            return service_main(arguments)
    from .cli import main as gateway_main
    if arguments and arguments[0] in {"-h", "--help"}:
        _show_wordmark()
        print("Orchestra commands: deploy / doctor / on / off / status / url / restart / configure / publish [--home PATH]; no checkout required.")
        print("Detailed Gateway, native Harness and collaboration entry points follow:")
    return gateway_main(arguments)


if __name__ == "__main__":
    raise SystemExit(main())
