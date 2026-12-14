"""Compatibility relay entry; CliWeave owns the sole protocol implementation."""
import sys
from cliweave.claude_tool_relay import main

if __name__ == "__main__":
    sys.exit(main(sys.argv))
