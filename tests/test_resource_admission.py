"""Optional resource admission: actual interprocess competition/entrypoint behavior without models/authentication."""
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestra import cli
from orchestra import resource_admission as resources
from orchestra.execution_policy import ExecutionPolicy, load_policy
from orchestra.targets import ExecutionTarget


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv('ORCHESTRA_HOME', str(tmp_path / 'state'))
    monkeypatch.setattr(resources, 'measure_resources', lambda: {
        'measured_at': 123, 'available_memory_mb': 4096, 'load_per_cpu': 0.5})


def test_disabled_policy_leaves_state_and_result_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(resources, 'measure_resources', lambda: pytest.fail('disabled must not measure'))
    result = ({'status': 'success'}, 0, 'diagnostic')
    assert resources.run_admitted(ExecutionPolicy(), lambda: result) == result
    assert not (tmp_path / 'state').exists()


@pytest.mark.parametrize('field,value', [
    ('max_concurrent_tasks', 0), ('max_concurrent_tasks', 65), ('max_concurrent_tasks', True),
    ('max_concurrent_tasks', 1.5), ('max_concurrent_tasks', None),
    ('min_available_memory_mb', -1), ('min_available_memory_mb', '1024'),
    ('min_available_memory_mb', False), ('max_load_per_cpu', 0), ('max_load_per_cpu', True),
    ('max_load_per_cpu', float('nan')), ('max_load_per_cpu', float('inf')),
])
def test_invalid_resource_policies_fail_closed(tmp_path, field, value):
    import yaml
    path = tmp_path / 'policy.yaml'
    path.write_text(yaml.safe_dump({field: value}))
    with pytest.raises(ValueError):
        load_policy(path)


@pytest.mark.parametrize('policy,measurement,code', [
    ({'min_available_memory_mb': 8192}, {'available_memory_mb': 4096, 'load_per_cpu': 0}, 'memory_pressure'),
    ({'min_available_memory_mb': 1}, {'available_memory_mb': None, 'load_per_cpu': 0}, 'resource_unavailable'),
    ({'max_load_per_cpu': .25}, {'available_memory_mb': 4096, 'load_per_cpu': .5}, 'load_pressure'),
    ({'max_load_per_cpu': 1}, {'available_memory_mb': 4096, 'load_per_cpu': None}, 'resource_unavailable'),
])
def test_pressure_and_unknown_deny_before_callback(policy, measurement, code, monkeypatch):
    monkeypatch.setattr(resources, 'measure_resources', lambda: measurement)
    result, status, _ = resources.run_admitted(ExecutionPolicy(**policy), lambda: pytest.fail('must not execute'))
    assert status == 2 and result['executed'] is False and result['error']['code'] == code
    assert result['resource_admission']['status'] == 'denied'


def test_same_process_limits_use_strictest_active_policy_and_release():
    with resources.resource_admission(ExecutionPolicy(max_concurrent_tasks=2)):
        with resources.resource_admission(ExecutionPolicy(max_concurrent_tasks=64)) as evidence:
            assert evidence['effective_max_concurrent_tasks'] == 2
            assert evidence['active_tasks_before'] == 1
            with pytest.raises(resources.ResourceDenied, match='concurrency limit'), resources.resource_admission(ExecutionPolicy(max_concurrent_tasks=64)):
                pytest.fail('must not admit')
        with pytest.raises(resources.ResourceDenied), resources.resource_admission(ExecutionPolicy(max_concurrent_tasks=1)):
            pytest.fail('caller cannot tighten below active count')
    with resources.resource_admission(ExecutionPolicy(max_concurrent_tasks=1)) as evidence:
        assert evidence['active_tasks_before'] == 0
    assert not list((resources.default_home() / 'admission').glob('*.lease'))


def test_real_process_exclusion_and_owner_crash_recovery(tmp_path):
    script = '''from orchestra.execution_policy import ExecutionPolicy
from orchestra.resource_admission import resource_admission
import sys
with resource_admission(ExecutionPolicy(max_concurrent_tasks=1)):
 print("ready",flush=True)
 sys.stdin.read()
'''
    env = {**os.environ, 'PYTHONPATH': str(Path(resources.__file__).resolve().parents[1])}
    proc = subprocess.Popen([sys.executable, '-c', script], env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == 'ready'
        denied, code, _ = resources.run_admitted(ExecutionPolicy(max_concurrent_tasks=64), lambda: pytest.fail('must not start'))
        assert code == 2 and denied['error']['code'] == 'concurrency_limit'
        assert denied['resource_admission']['active_tasks_before'] == 1
        proc.kill()
        proc.communicate(timeout=5)
        with resources.resource_admission(ExecutionPolicy(max_concurrent_tasks=1)) as admitted:
            assert admitted['active_tasks_before'] == 0
        assert not list((tmp_path / 'state/admission').glob('*.lease'))
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=5)


def test_real_task_cli_holds_slot_through_native_execution(tmp_path):
    started, release = tmp_path / 'started', tmp_path / 'release'
    binary = tmp_path / 'gemini'
    binary.write_text(f'''#!{sys.executable}
import json,sys,time
from pathlib import Path
sys.stdin.read()
Path({str(started)!r}).write_text('started')
deadline=time.monotonic()+8
while not Path({str(release)!r}).exists() and time.monotonic()<deadline:
 time.sleep(.01)
print(json.dumps({{'response':'synthetic runtime result'}}))
''')
    binary.chmod(0o700)
    policy = tmp_path / 'concurrency.yaml'
    policy.write_text('max_concurrent_tasks: 1\n')
    env = {**os.environ, 'PATH': str(tmp_path) + os.pathsep + os.environ.get('PATH', ''),
           'PYTHONPATH': str(Path(resources.__file__).resolve().parents[1])}
    command = [sys.executable, '-m', 'orchestra.cli', 'task', '--channel', 'gemini-native', '--cwd', str(tmp_path),
               '--policy', str(policy), '--timeout', '10']
    proc = subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        proc.stdin.write('synthetic task'); proc.stdin.close(); proc.stdin = None
        deadline = time.monotonic() + 5
        while not started.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(.01)
        assert started.exists(), 'synthetic native process did not start'
        denied = subprocess.run(command, input='must not start', env=env, capture_output=True, text=True, timeout=5, check=False)
        assert denied.returncode == 2
        assert json.loads(denied.stdout)['error']['code'] == 'concurrency_limit'
        release.touch()
        output, diagnostic = proc.communicate(timeout=5)
        assert proc.returncode == 0, diagnostic
        result = json.loads(output)
        assert result['status'] == 'success' and result['response'] == 'synthetic runtime result'
        assert result['resource_admission']['status'] == 'admitted'
        assert result['task_completion_verified'] is False
    finally:
        release.touch()
        if proc.poll() is None:
            proc.communicate(timeout=12)


def test_gate_contention_is_immediate_no_queue():
    root = resources.default_home() / 'admission'
    root.mkdir(parents=True, mode=0o700)
    fd = resources._open(root / 'gate.lock')
    try:
        assert resources._lock(fd)
        denied, code, _ = resources.run_admitted(ExecutionPolicy(max_concurrent_tasks=1), lambda: pytest.fail('must not start'))
        assert code == 2 and denied['error']['code'] == 'resource_busy'
    finally:
        os.close(fd)


def test_symlink_state_fails_without_touching_target(tmp_path):
    destination = tmp_path / 'other'
    destination.mkdir()
    (tmp_path / 'state').symlink_to(destination, target_is_directory=True)
    denied, code, _ = resources.run_admitted(ExecutionPolicy(max_concurrent_tasks=1), lambda: pytest.fail('must not start'))
    assert code == 2 and denied['error']['code'] == 'resource_unavailable'
    assert not list(destination.iterdir())


def test_post_start_exception_not_relabelled_and_slot_released():
    policy = ExecutionPolicy(max_concurrent_tasks=1)
    def fail():
        raise resources.ResourceDenied('after_start', 'original execution exception', {})
    with pytest.raises(resources.ResourceDenied, match='original execution exception'):
        resources.run_admitted(policy, fail)
    with resources.resource_admission(policy) as evidence:
        assert evidence['active_tasks_before'] == 0
    result, code, diagnostic = resources.run_admitted(policy, lambda: ({'status': 'error', 'usage': {'raw': 1}}, 124, 'native timeout'))
    assert result['status'] == 'error' and result['usage'] == {'raw': 1}
    assert code == 124 and diagnostic == 'native timeout'
    assert result['resource_admission']['status'] == 'admitted'


def policy_file(tmp_path):
    path = tmp_path / 'policy.yaml'
    path.write_text('min_available_memory_mb: 8192\nmax_concurrent_tasks: 1\n')
    return str(path)


def test_task_pressure_prevents_authentication_and_plan_does_not_acquire(tmp_path, monkeypatch, capsys):
    from orchestra.native_task import NativeTask
    monkeypatch.setattr('shutil.which', lambda _: '/bin/true')
    monkeypatch.setattr(NativeTask, 'run', lambda *args: pytest.fail('must not run/authenticate'))
    args = ['task', '--channel', 'claude-official', '--cwd', str(tmp_path), '--policy', policy_file(tmp_path)]
    monkeypatch.setattr(cli.sys, 'stdin', io.StringIO('synthetic task'))
    assert cli.main(args + ['--plan']) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan['resource_policy']['enabled'] and plan['resource_admission'] == 'not_checked'
    assert not (tmp_path / 'state').exists()
    assert cli.main(args) == 2
    denied = json.loads(capsys.readouterr().out)
    assert denied['executed'] is False and denied['error']['code'] == 'memory_pressure'


@pytest.mark.parametrize('branch', ['legacy', 'pool', 'target'])
def test_all_sub_execution_paths_share_admission(tmp_path, monkeypatch, capsys, branch):
    target = ExecutionTarget('native', 'claude_code', 'claude-native', 'model', 'configured', 'claude-code',
                             None, ('native_session', 'native_task'), None)
    cfg = SimpleNamespace(model_pools={} if branch == 'legacy' else {'agentos-subordinate': ('native',)}, external_sub=SimpleNamespace(timeout=10),
                          execution_targets={} if branch == 'legacy' else {'native': target})
    monkeypatch.setattr(cli, '_load', lambda _: cfg)
    monkeypatch.setattr('orchestra.backend_plugins.seatmux_enabled', lambda _: True)
    for name in ('orchestra.external_sub.run_external_sub', 'orchestra.sub_pool.run_pool', 'orchestra.sub_executor.run_target'):
        monkeypatch.setattr(name, lambda *a, **k: pytest.fail('must not start a runtime or gateway admission'))
    monkeypatch.setattr(cli.sys, 'stdin', io.StringIO('synthetic'))
    args = SimpleNamespace(policy=policy_file(tmp_path), status=False, model='native' if branch == 'target' else None,
                           timeout=10, cwd=str(tmp_path), gateway_url='http://127.0.0.1:9')
    assert cli.cmd_sub(args) == 2
    assert json.loads(capsys.readouterr().out)['error']['code'] == 'memory_pressure'
