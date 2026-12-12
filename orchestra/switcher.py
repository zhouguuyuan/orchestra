"""退役兼容入口：旧网关切换不再创建服务、恢复设置或启动旧进程。"""
from __future__ import annotations

import sys


def main(argv=None) -> int:
    print("旧网关切换已退役；使用 orchestra on / url / super。", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
