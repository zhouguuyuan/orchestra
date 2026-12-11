"""切换失败的恢复状态和角色偏好不得被报告成已验证权限／服务状态。"""
from __future__ import annotations

import json
import subprocess

import pytest

from orchestra import switcher


@pytest.fixture
def isolated_switch(tmp_path, monkeypatch):
    service, backup = tmp_path / "service", tmp_path / "backup"
    monkeypatch.setattr(switcher, "SERVICE_FILE", str(service))
    monkeypatch.setattr(switcher, "SERVICE_BACKUP", str(backup))
    monkeypatch.setattr(switcher, "ACTIVE_GATEWAY_STATE", str(tmp_path / "active.json"))
    monkeypatch.setattr(switcher, "NEW_GATEWAY_DIR", str(tmp_path / "new"))
    monkeypatch.setattr(switcher, "OLD_GATEWAY_DIR", str(tmp_path / "old"))
    monkeypatch.setattr(switcher, "get_active_gateway_mode", lambda: ("unknown", ""))
    monkeypatch.setattr(switcher, "preflight_check", lambda _: (True, "synthetic"))
    monkeypatch.setattr(switcher, "health_check", lambda **kwargs: False)
    calls, settings = [], []

    def systemctl(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="inactive\n", stderr="")

    monkeypatch.setattr(switcher.subprocess, "run", systemctl)
    monkeypatch.setattr(switcher, "update_claude_settings", lambda mode: settings.append(mode) or True)
    return service, backup, calls, settings


def test_service_backup_failure_stops_before_unit_write(isolated_switch, monkeypatch, capsys):
    service, _, calls, settings = isolated_switch
    service.write_text("previous-unit")

    def fail(*args, **kwargs):
        raise PermissionError("synthetic backup denied")

    monkeypatch.setattr(switcher.shutil, "copy2", fail)
    assert switcher.switch_gateway("new") == 6
    assert service.read_text() == "previous-unit"
    assert not calls and not settings
    assert "停止切换" in capsys.readouterr().err


def test_stale_backup_is_not_used_for_this_attempt(isolated_switch, capsys):
    service, backup, calls, settings = isolated_switch
    backup.write_text("stale-unit-from-another-attempt")
    assert switcher.switch_gateway("new") == 3
    assert service.read_text() != backup.read_text()
    assert backup.read_text() == "stale-unit-from-another-attempt"
    assert len(calls) == 2 and not settings
    error = capsys.readouterr().err
    assert "未自动回退" in error and "已安全回退" not in error


def test_fresh_unit_restore_does_not_claim_service_health(isolated_switch, capsys):
    service, backup, calls, settings = isolated_switch
    service.write_text("previous-unit")
    assert switcher.switch_gateway("new") == 3
    assert service.read_text() == backup.read_text() == "previous-unit"
    assert len(calls) == 4 and not settings
    error = capsys.readouterr().err
    assert "恢复健康未验证" in error
    assert "已安全回退" not in error


@pytest.mark.parametrize("main,sub", [("agentos-superior", "agentos-subordinate"), ("smart-cc", "smart-cc")])
def test_status_model_labels_do_not_assert_permission_isolation(
    tmp_path, monkeypatch, isolated_switch, capsys, main, sub,
):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"env": {"ANTHROPIC_DEFAULT_SONNET_MODEL": main,
                                            "ANTHROPIC_DEFAULT_HAIKU_MODEL": sub}}))
    monkeypatch.setattr(switcher, "SETTINGS_FILE", str(settings))
    assert switcher.print_status() == 0
    text = capsys.readouterr().out
    assert "角色隔离" not in text and "严格强制" not in text
    assert "原生权限" in text
