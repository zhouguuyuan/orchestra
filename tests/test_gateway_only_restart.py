"""代码晋升只重启网关，不牵连 CPA。全部 systemctl/curl 均为本地假命令。"""
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("gateway_only", [True, False])
def test_restart_target_selection(tmp_path, gateway_only):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "systemctl.log"
    for name, body in {
        "systemctl": '#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS"\nexit 0\n',
        "curl": '#!/bin/sh\nprintf \'{"ok":true}\'\nexit 0\n',
    }.items():
        path = bin_dir / name
        path.write_text(body)
        path.chmod(0o700)
    config = tmp_path / "providers.yaml"
    config.write_text('providers:\n  p:\n    base_url: http://127.0.0.1:18317\n    cliproxy:\n      group: codex\n')
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}",
               CALLS=str(log), GW_CONFIG=str(config))
    args = [str(ROOT / "gw.sh"), "restart"]
    if gateway_only:
        args.append("--gateway-only")
    result = subprocess.run(args, env=env, text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr + result.stdout
    calls = log.read_text().splitlines()
    assert "--user restart orchestra" in calls
    if gateway_only:
        assert calls == ["--user restart orchestra"]
    else:
        assert "--user restart cpa-v8" in calls


def test_promotion_and_rollback_use_gateway_only_restart():
    script = (ROOT / "staging/stage.sh").read_text()
    calls = [line for line in script.splitlines() if '"$REPO/gw.sh" restart' in line]
    assert calls
    assert all("--gateway-only" in line for line in calls)
