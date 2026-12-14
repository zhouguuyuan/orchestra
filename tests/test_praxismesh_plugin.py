"""Independent plugin installation/authorization/explicit registration and actual synthetic CLI connection."""
import json
from pathlib import Path
import sys
import tomllib

import pytest

pytest.importorskip("praxismesh")
from praxismesh.plugins import PluginManager
from praxismesh.plugins.manifest import PluginError
from praxismesh.runtime import RuntimeRegistry, runtime_names
from praxismesh.sdk import Platform

from orchestra.praxismesh_plugin import PERMISSIONS, PLUGIN_ID, register

pytestmark = pytest.mark.usefixtures("registered_service")


def test_plugin_snapshot_version_matches_distribution():
    root = Path(__file__).resolve().parents[1]
    manifest = tomllib.loads((root / "praxismesh-plugin.toml").read_text())
    project = tomllib.loads((root / "pyproject.toml").read_text())
    assert manifest["version"] == project["project"]["version"]


@pytest.fixture
def installed(tmp_path):
    package = tmp_path / "manifest"
    package.mkdir()
    source = Path(__file__).resolve().parents[1] / "praxismesh-plugin.toml"
    (package / source.name).write_bytes(source.read_bytes())
    manager = PluginManager(tmp_path / "state")
    manager.install_directory(package)
    registry = RuntimeRegistry()
    register(home=tmp_path / "state", registry=registry)
    config = tmp_path / "providers.yaml"
    config.write_text("# synthetic configuration")
    return manager, registry, config


def test_installation_does_not_register_or_enable(installed, tmp_path):
    manager, registry, config = installed
    assert "orchestra" not in runtime_names()
    assert manager.get(PLUGIN_ID)["enabled"] is False
    with pytest.raises(PluginError, match="plugin is disabled"):
        registry.create("orchestra", tmp_path / "state", config=config)
    with pytest.raises(PluginError, match="permission"):
        manager.enable(PLUGIN_ID)


def test_registered_factory_rechecks_disable_and_uninstall(installed, tmp_path):
    manager, registry, config = installed
    manager.enable(PLUGIN_ID, granted_permissions=PERMISSIONS)
    with registry.create("orchestra", tmp_path / "state", config=config) as runtime:
        assert runtime.capabilities()["automatic_replay"] is False
    manager.disable(PLUGIN_ID)
    with pytest.raises(PluginError, match="plugin is disabled"):
        registry.create("orchestra", tmp_path / "state", config=config)
    manager.uninstall(PLUGIN_ID)
    with pytest.raises(PluginError, match="not installed"):
        registry.create("orchestra", tmp_path / "state", config=config)


@pytest.mark.parametrize("url", ["https://remote.example", "http://127.0.0.1@remote.example", "http://localhost/path"])
def test_only_explicit_local_endpoint(installed, tmp_path, url):
    manager, registry, config = installed
    manager.enable(PLUGIN_ID, granted_permissions=PERMISSIONS)
    with pytest.raises(ValueError):
        registry.create("orchestra", tmp_path / "state", config=config, gateway_url=url)


def test_real_plugin_runtime_consumes_synthetic_cli_and_preserves_task_acceptance(installed, tmp_path):
    manager, registry, config = installed
    manager.enable(PLUGIN_ID, granted_permissions=PERMISSIONS)
    project = tmp_path / "project"
    project.mkdir()
    executable = tmp_path / "synthetic-gateway"
    executable.write_text('#!' + sys.executable + '\n'
        'import sys,json,pathlib\n'
        'text=sys.stdin.read()\n'
        'pathlib.Path("actual-argv.json").write_text(json.dumps(sys.argv[1:]))\n'
        'pathlib.Path("actual-prompt.txt").write_text(text)\n'
        'print(json.dumps({"status":"success","protocol":"acp","auth_method":"oauth-personal","stop_reason":"end_turn","process_cleanup":"terminated","native_exit_code":-15,"response":"fixture result","usage":{"input_tokens":9},"served_model":None,"target_id":"external-owned"}))\n')
    executable.chmod(0o700)
    def factory(home, **options):
        return registry.create("orchestra", home, config=config, executable=str(executable), **options)
    configured = RuntimeRegistry()
    configured.register("orchestra", factory, requires_configuration=True)
    with Platform(tmp_path / "state", runtime_registry=configured) as platform:
        workspace = platform.workspaces.attach(project)
        task = platform.tasks.create(workspace.id, "fixture", acceptance=["Inspect results"])
        run = platform.run(task.id, "orchestra")
        assert run.status == "succeeded"
        assert platform.tasks.get(task.id).status == "awaiting_acceptance"
        assert run.result["receipt"]["served_model"] is None
        assert run.result["receipt"]["usage"] == {"input_tokens": 9}
    argv = json.loads((project / "actual-argv.json").read_text())
    assert argv[:3] == ["sub", "--config", str(config)]
    assert "--model" not in argv
    assert "--allow-tool" not in argv
