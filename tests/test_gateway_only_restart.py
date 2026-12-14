"""Current entrypoint delegates only to the independent instance; retired release commands cannot touch CPA/configuration."""
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_restart_delegates_to_installed_instance_only(tmp_path):
    launcher = tmp_path / 'orchestra'
    launcher.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    launcher.chmod(0o700)
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}")
    env.pop('GW_PYTHON', None)
    result = subprocess.run(['bash', str(ROOT / 'gw.sh'), 'restart'], env=env,
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 0 and result.stdout.splitlines() == ['restart']


def test_retired_stage_does_not_publish_or_restart(tmp_path):
    live = tmp_path / 'providers.yaml'
    live.write_text('preserve')
    result = subprocess.run(['bash', str(ROOT / 'staging/stage.sh'), 'promote'],
                            cwd=tmp_path, capture_output=True, text=True, timeout=5)
    assert result.returncode == 2 and 'retired' in result.stderr
    assert live.read_text() == 'preserve' and list(tmp_path.iterdir()) == [live]
