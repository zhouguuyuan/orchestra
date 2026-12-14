"""Independent CLI must consume platform-native metadata without hidden Gateway configuration dependencies."""
import json
from pathlib import Path

import pytest

from orchestra import __version__, cli


def test_native_manifest_contract_consumes_cli_plan_and_unconfigured_discovery(tmp_path, monkeypatch, capsys):
    tomllib = pytest.importorskip('tomllib')
    root = Path(__file__).resolve().parents[1]
    raw = tomllib.loads((root / 'praxismesh-deployment.toml').read_text())
    assert raw['version'] == __version__
    native = raw['runtime']['native']
    assert raw['runtime']['arguments'][0] == 'sub'
    assert native['module'] == raw['runtime']['module'] == 'orchestra.cli'
    assert native['channels'] == ['claude-native', 'claude-official']
    assert 'gemini-native' not in native['channels']  # Platform has no adapter for this channel; additive schema does not prove compatibility.
    assert native['discovery_arguments'] == ['targets']
    assert not any('config' in arg or 'gateway' in arg for arg in native['arguments'])
    monkeypatch.setattr('shutil.which', lambda _: '/bin/true')
    monkeypatch.setattr('subprocess.Popen', lambda *a, **k: pytest.fail('plan/discovery must not execute'))
    class NoRead:
        def read(self, *args):
            pytest.fail('plan must not consume a task')
    monkeypatch.setattr('sys.stdin', NoRead())
    for channel in native['channels']:
        arguments = [arg.format(channel=channel, cwd=str(tmp_path), timeout=10) for arg in native['arguments']]
        assert cli.main([*arguments, '--plan']) == 0
        result = json.loads(capsys.readouterr().out)
        assert result['channel'] == channel and result['status'] == 'planned' and result['executed'] is False
        assert result['pool'] is None and result['target_id'] is None
    assert cli.main(native['discovery_arguments']) == 0
    discovery = json.loads(capsys.readouterr().out)
    assert discovery['source'] == 'unconfigured' and discovery['targets'] == []
    assert all(any(row['id'] == channel and row['native_task_supported'] for row in discovery['channels'])
               for channel in native['channels'])
