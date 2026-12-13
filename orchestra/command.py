"""安装后的常驻命令入口；不依赖源码目录或当前工作目录。"""
from __future__ import annotations

import sys


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] in {"on", "off", "status", "url", "restart", "configure", "publish", "deploy", "doctor", "run", "health", "uninstall"}:
        # 旧账本看板仍可显式使用 orchestra status --config PATH。
        if arguments[0] != "status" or "--config" not in arguments:
            from .service import main as service_main
            return service_main(arguments)
    from .cli import main as gateway_main
    if arguments and arguments[0] in {"-h", "--help"}:
        print("Orchestra 常驻命令：deploy / doctor / on / off / status / url / restart / configure / publish [--home PATH]；无需进入源码目录。")
        print("以下为 Gateway、原生 Harness 与协作执行的详细入口：")
    return gateway_main(arguments)


if __name__ == "__main__":
    raise SystemExit(main())
