"""部署生命周期只消费临时实例，不操作宿主用户服务。"""
import json
import subprocess
from pathlib import Path

import pytest

from orchestra import command, deployment, service, service_runner


def test_foreground_without_manager(tmp_path, monkeypatch):
    config = tmp_path / 'providers.yaml'
    config.write_text("settings:\n  env_file: ''\nproviders: {}\nmodel_aliases: {}\n")
    calls = []
    monkeypatch.setattr(service_runner, 'main', lambda argv: calls.append(argv) or 0)
    monkeypatch.setattr(service, '_systemctl', lambda *a: pytest.fail('前台不应调用 systemd'))
    home = tmp_path / 'instance'
    assert command.main(['run', '--home', str(home), '--config', str(config), '--port', '18988']) == 0
    assert '--setup-mode' in calls[0] and str(config) in calls[0]
    assert not home.exists()


def test_health_exit_status_without_instance(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(service, 'probe_health', lambda port: port == 18988)
    for port, expected in [(18988, 0), (18989, 1)]:
        assert command.main(['health', '--home', str(tmp_path), '--port', str(port)]) == expected
        assert json.loads(capsys.readouterr().out)['generation_verified'] is False


def test_uninstall_preserves_data_and_refuses_bound_client(registered_service, monkeypatch, tmp_path):
    home = Path(registered_service['home'])
    settings = tmp_path / 'claude/settings.json'
    settings.parent.mkdir()
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(settings.parent))
    settings.write_text(json.dumps({'env': {'ANTHROPIC_BASE_URL': 'http://127.0.0.1:18931'}}))
    monkeypatch.setattr(service, '_systemctl', lambda *a: pytest.fail('绑定客户端时不得停服务'))
    assert command.main(['uninstall', '--home', str(home)]) == 2
    assert (home / 'service.json').exists()
    settings.write_text('{}')
    marker = home / 'ledger.sqlite3'
    marker.write_text('keep')
    monkeypatch.setattr(service, 'off', lambda home: {'status': 'off'})
    monkeypatch.setattr(deployment, 'ensure_restart_safe', lambda home: None)
    monkeypatch.setattr(service, '_systemctl', lambda *a: subprocess.CompletedProcess(a, 0, '', ''))
    assert command.main(['uninstall', '--home', str(home)]) == 0
    assert marker.read_text() == 'keep' and settings.read_text() == '{}'
    assert not (home / 'service.json').exists()
    assert not Path(registered_service['unit_path']).exists()


def test_linger_is_explicit_and_run_does_not_allow_it(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(service, 'enable_linger', lambda: calls.append(True))
    assert command.main(['run', '--home', str(tmp_path), '--port', '18988', '--enable-linger']) == 2
    assert calls == []


def test_systemd_exec_quotes_dollar_and_rejects_control_chars():
    assert '$$HOME' in service._quote('/tmp/$HOME')
    with pytest.raises(ValueError):
        service._quote('/tmp/\nExecStart=bad')


def test_missing_user_bus_is_unknown_not_stopped(registered_service, monkeypatch):
    home = Path(registered_service['home'])
    monkeypatch.setattr(service, '_systemctl', lambda *a: subprocess.CompletedProcess(a, 1, '', 'bus unavailable'))
    result = service.status(home)
    assert result['status'] == 'unknown' and result['running'] is None
    assert result['service_manager'] == 'unavailable'


def test_foreground_snapshot_reports_loaded_config_and_actual_endpoint(tmp_path, monkeypatch):
    from orchestra.config import GatewayConfig
    monkeypatch.setattr(service, 'user_manager', lambda: False)
    cfg = GatewayConfig(source_path=str(tmp_path/'providers.yaml'))
    result = deployment.describe(tmp_path, cfg=cfg, runtime_url='http://127.0.0.1:18988')
    assert result['instance']['status'] == 'foreground' and result['instance']['registered'] is False
    assert result['configuration']['status'] == 'setup'
    assert result['instance']['listen'] == '127.0.0.1:18988'
    assert '--port 18988' in result['commands']['health']
