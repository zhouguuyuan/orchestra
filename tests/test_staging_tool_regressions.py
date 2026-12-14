"""Temporary fixtures check accept test wiring only; never produce formal release evidence."""
import json
import subprocess
import sys
from pathlib import Path

import pytest
from test_staging_promote import staging as staging  # noqa: F401


@pytest.mark.parametrize("failed_test", [None, "test_sub_permissions.py", "test_codec_tool_search.py",
                                      "test_codex_native.py", "test_execution_policy.py", "test_backend_plugins.py",
                                      "test_responses_gateway.py", "test_codex_gateway.py", "test_execution_catalog.py", "test_native_task.py",
                                      "test_gemini_native.py", "test_native_deployment.py", "test_resource_admission.py"])
def test_accept_consumes_tool_regressions_and_keeps_batches_bounded(staging, failed_test):
    script, results, live, _, env = staging
    before = live.read_bytes()
    root = script.parent.parent
    calls = root / "pytest-calls.jsonl"
    python = root / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(f'''#!{sys.executable}
import json,sys
from pathlib import Path
with Path({str(calls)!r}).open('a') as out:
    out.write(json.dumps(sys.argv[1:])+'\\n')
raise SystemExit(1 if {failed_test!r} in [Path(arg).name for arg in sys.argv[1:]] else 0)
''')
    python.chmod(0o700)
    node = root / "bin" / "node"
    node.write_text("#!/bin/sh\nexit 0\n")
    node.chmod(0o700)
    proc = subprocess.run(["bash", str(script), "accept"], env=env, capture_output=True, text=True, timeout=15)
    batches = [json.loads(line) for line in calls.read_text().splitlines()]
    test_batches = [[Path(arg).name for arg in args if arg.endswith(".py")] for args in batches]
    assert all(1 <= len(batch) <= 3 for batch in test_batches)
    consumed = {name for batch in test_batches for name in batch}
    assert {"test_sub_permissions.py", "test_codec_tool_search.py", "test_codex_native.py",
            "test_execution_policy.py", "test_backend_plugins.py", "test_responses_gateway.py", "test_codex_gateway.py",
            "test_execution_catalog.py", "test_native_task.py", "test_gemini_native.py", "test_native_deployment.py", "test_resource_admission.py"} <= consumed
    receipt = next(path for path in sorted(results.glob("accept-*.txt"), reverse=True)
                   if path.name != "accept-20261031-000000.txt").read_text()
    expected = "FAIL" if failed_test else "PASS"
    assert proc.returncode == (1 if failed_test else 0), proc.stdout + proc.stderr
    assert f"RESULT={expected}" in receipt
    assert live.read_bytes() == before
