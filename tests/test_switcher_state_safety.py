"""退役入口不能恢复旧服务、客户端设置或伪称健康。"""
import subprocess

import pytest

from orchestra import cli, switcher


@pytest.mark.parametrize('action', ['new', 'old', 'status', 'rollback'])
def test_retired_switch_never_runs_service_or_writes_settings(tmp_path, monkeypatch, capsys, action):
    monkeypatch.setenv('HOME', str(tmp_path))
    settings = tmp_path / 'settings.json'
    settings.write_text('{"env":{"ANTHROPIC_BASE_URL":"preserve"}}')
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: pytest.fail('不得操作服务或网络'))
    assert switcher.main([action]) == 2
    assert settings.read_text() == '{"env":{"ANTHROPIC_BASE_URL":"preserve"}}'
    assert list(tmp_path.iterdir()) == [settings]
    assert '已退役' in capsys.readouterr().err


def test_installed_cli_rejects_legacy_switch(capsys):
    assert cli.main(['switch', 'old']) == 2
    assert '已退役' in capsys.readouterr().err
