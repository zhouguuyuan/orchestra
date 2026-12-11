"""生产网关默认不再依赖已退役的旧框架安装目录。"""
from pathlib import Path
import runpy

from orchestra import switcher


def test_default_gateway_uses_platform_data_home(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('XDG_DATA_HOME', raising=False)
    monkeypatch.delenv('PRAXISMESH_GATEWAY_HOME', raising=False)
    namespace = runpy.run_path(switcher.__file__)
    assert namespace['NEW_GATEWAY_DIR'] == str(tmp_path / '.local/share/praxismesh/gateway')


def test_gateway_honors_explicit_xdg_data_home(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path / 'data'))
    monkeypatch.delenv('PRAXISMESH_GATEWAY_HOME', raising=False)
    namespace = runpy.run_path(switcher.__file__)
    assert namespace['NEW_GATEWAY_DIR'] == str(tmp_path / 'data/praxismesh/gateway')


def test_explicit_gateway_override_expands_home_and_generates_matching_service(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('PRAXISMESH_GATEWAY_HOME', '~/dedicated-gateway')
    namespace = runpy.run_path(switcher.__file__)
    destination = tmp_path / 'dedicated-gateway'
    assert namespace['NEW_GATEWAY_DIR'] == str(destination)
    unit = namespace['generate_service_unit'](str(destination))
    assert f'WorkingDirectory={destination}' in unit
    assert str(destination / '.venv/bin/python') in unit
    assert str(Path.home() / '.claude/AgentOS') not in unit
