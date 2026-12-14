"""Retired entrypoints cannot restore old services/client settings or claim false health."""
import subprocess

import pytest

from orchestra import cli, switcher


@pytest.mark.parametrize('action', ['new', 'old', 'status', 'rollback'])
def test_retired_switch_never_runs_service_or_writes_settings(tmp_path, monkeypatch, capsys, action):
    monkeypatch.setenv('HOME', str(tmp_path))
    settings = tmp_path / 'settings.json'
    settings.write_text('{"env":{"ANTHROPIC_BASE_URL":"preserve"}}')
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: pytest.fail('Must not operate on services or network'))
    assert switcher.main([action]) == 2
    assert settings.read_text() == '{"env":{"ANTHROPIC_BASE_URL":"preserve"}}'
    assert list(tmp_path.iterdir()) == [settings]
    assert 'retired' in capsys.readouterr().err


def test_installed_cli_rejects_legacy_switch(capsys):
    assert cli.main(['switch', 'old']) == 2
    assert 'retired' in capsys.readouterr().err
