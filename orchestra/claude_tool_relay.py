"""兼容旧中继入口；唯一协议实现已移入 CliWeave。"""
import sys
from cliweave.claude_tool_relay import main

if __name__ == "__main__":
    sys.exit(main(sys.argv))
