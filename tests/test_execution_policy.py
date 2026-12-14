"""Execution policy narrows managed entry points; validate before launch without changing native permissions."""
import json
from types import SimpleNamespace

import pytest
import yaml
from orchestra import cli, sub_pool
from orchestra.execution_policy import ExecutionPolicy, load_policy
from orchestra.targets import ExecutionTarget


def test_policy_roundtrip_and_explicit_limit(tmp_path):
    path = tmp_path / 'policy.yaml'
    path.write_text(yaml.safe_dump({'allowed_channels': ['claude-official'], 'allowed_methods': ['headless_cli'],
                                   'max_task_seconds': 30, 'prefer_same_harness': False}))
    policy = load_policy(path)
    policy.check('claude-official', 'headless_cli', 30)
    for values in [('gateway', 'headless_cli', 30), ('claude-official', 'native_agent', 30),
                   ('claude-official', 'headless_cli', 31), ('claude-official', 'headless_cli', True)]:
        with pytest.raises(ValueError):
            policy.check(*values)
    assert policy.public()['host_bypass_enforced'] is False
    assert policy.public()['grants_tools'] is False


@pytest.mark.parametrize('raw', [None, [], {'grant_tools': ['*']}, {'allowed_channels': ['*']},
    {'allowed_methods': []}, {'allowed_channels': ['gateway', 'gateway']},
    {'max_task_seconds': float('inf')}, {'max_task_seconds': False}, {'max_task_seconds': 0},
    {'prefer_same_harness': 'yes'}])
def test_invalid_policies_fail_closed(tmp_path, raw):
    path = tmp_path / 'policy.yaml'
    path.write_text(yaml.safe_dump(raw))
    with pytest.raises(ValueError):
        load_policy(path)


def test_cli_policy_can_be_viewed_without_runtime_config_or_credentials(capsys):
    assert cli.main(['policy']) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload['policy']['replay_after_start'] is False


def test_policy_rejects_super_before_authentication_or_exec(tmp_path, monkeypatch):
    policy = tmp_path / 'policy.yaml'
    policy.write_text('allowed_channels: [codex-official]\n')
    from orchestra import super_session
    monkeypatch.setattr(super_session.shutil, 'which', lambda _: '/synthetic/claude')
    monkeypatch.setattr(super_session, 'session_status', lambda _: pytest.fail('policy must run before authentication'))
    monkeypatch.setattr(super_session, 'replace_with_native', lambda *a, **k: pytest.fail('must not execute'))
    assert cli.main(['super', '--channel', 'claude-official', '--cwd', str(tmp_path), '--policy', str(policy)]) == 2


def test_legacy_policy_checks_actual_external_timeout_before_read_or_start(tmp_path, monkeypatch):
    policy = tmp_path / 'policy.yaml'
    policy.write_text('max_task_seconds: 30\n')
    cfg = SimpleNamespace(model_pools={}, execution_targets={}, external_sub=SimpleNamespace(timeout=90))
    monkeypatch.setattr(cli, '_load', lambda _: cfg)
    monkeypatch.setattr('orchestra.external_sub.run_external_sub', lambda *a: pytest.fail('must not execute'))
    monkeypatch.setattr(cli.sys, 'stdin', SimpleNamespace(read=lambda: pytest.fail('must not read task')))
    args = SimpleNamespace(policy=str(policy), status=False, model=None, timeout=10, cwd=str(tmp_path))
    assert cli.cmd_sub(args) == 2


def test_pool_preference_does_not_corrupt_runtime_admission_identity(tmp_path, monkeypatch):
    native = ExecutionTarget('native', 'claude_code', 'claude-official', 'opus', 'configured', 'claude-code', None,
                             ('native_session', 'native_task'), None)
    http = ExecutionTarget('http', 'claude_code', 'cpa', 'model', 'configured', 'cpa', 'cpa', ('messages',), 'test')
    cfg = SimpleNamespace(model_pools={sub_pool.POOL: ('http', 'native')}, execution_targets={'native': native, 'http': http},
                          external_sub=None)
    calls = []
    monkeypatch.setattr(sub_pool, 'fetch_admission', lambda _: {'pool': ['http', 'native'], 'targets': {
        'http': {'target': http.to_dict(), 'eligible': True, 'reason': 'eligible'}}})
    monkeypatch.setattr(sub_pool, 'run_target', lambda target, *args: (calls.append(target.id) or {'status': 'success'}, 0, ''))
    policy = ExecutionPolicy(allowed_channels=frozenset({'gateway'}))
    result, code, _ = sub_pool.run_pool(cfg, 'synthetic', str(tmp_path), 10,
                                       order=['native', 'http'], policy=policy)
    assert code == 0 and calls == ['http']
    assert result['selection']['skipped'][0]['reason'] == 'policy_denied'
    assert cfg.model_pools[sub_pool.POOL] == ('http', 'native')
    invalid, code, _ = sub_pool.run_pool(cfg, 'synthetic', str(tmp_path), 10, order=['http'])
    assert code == 2 and invalid['error']['code'] == 'invalid_order'
