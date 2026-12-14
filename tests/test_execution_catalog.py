"""Public catalogs must share runtime-configuration provenance; discovery is not authentication/execution proof."""
import asyncio
import io
import json
import subprocess

import httpx
import pytest
import yaml
from test_official_channels import config_file

from orchestra import cli
from orchestra.app import create_app
from orchestra.config import GatewayConfig
from orchestra.execution_catalog import SCHEMA, execution_catalog
from orchestra.external_sub import MODEL


def catalog_config(tmp_path):
    path = config_file(tmp_path)
    raw = yaml.safe_load(path.read_text())
    raw['external_sub'] = {'executable': str(tmp_path / 'seatmux'),
                           'home': str(tmp_path / 'private-accounts'), 'model': MODEL, 'timeout': 60}
    raw['providers']['responses'] = {'adapter': 'responses', 'base_url': 'https://private.example.invalid',
                                    'api_key_env': 'SYNTHETIC_SECRET', 'cache_domain': 'test',
                                    'models': {'test-codex': {'context': 1000}}}
    raw['execution_targets'].update({
        'seatmux': {'agent': 'agy', 'gateway': 'seatmux', 'model': MODEL,
                    'account': {'mode': 'auto', 'ref': 'antigravity'}, 'provider': None},
        'codex': {'agent': 'codex', 'gateway': 'codex-official', 'model': 'test-codex',
                  'account': {'mode': 'configured', 'ref': 'codex'}, 'provider': None},
        'codex-api': {'agent': 'codex', 'gateway': 'api', 'model': 'test-codex',
                      'account': {'mode': 'configured', 'ref': 'responses'}, 'provider': 'responses'},
    })
    raw['model_pools']['agentos-subordinate'] = ['seatmux', 'official', 'cpa']
    raw['model_pools']['agentos-superior'] += ['codex', 'codex-api']
    path.write_text(yaml.safe_dump(raw))
    return path


def install_fake_client(tmp_path, monkeypatch):
    executable = tmp_path / 'client'
    executable.write_text('#!/bin/sh\nexit 97\n')
    executable.chmod(0o700)
    monkeypatch.setattr('orchestra.execution_catalog.shutil.which', lambda _: str(executable))
    return executable


def test_catalog_uses_configured_id_not_model_or_account_and_never_executes(tmp_path, monkeypatch):
    path = catalog_config(tmp_path)
    install_fake_client(tmp_path, monkeypatch)
    (tmp_path / 'seatmux').write_text('not executable')
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **k: pytest.fail('discovery must not execute'))
    monkeypatch.setenv('SYNTHETIC_SECRET', 'PRIVATE-TOKEN')
    cfg = GatewayConfig.load(path)
    result = execution_catalog(cfg)
    targets = {row['id']: row for row in result['targets']}
    assert result['schema'] == SCHEMA and result['source'] == 'configuration' and not result['executed']
    assert targets['official']['task_supported'] and targets['official']['available']
    assert targets['cpa']['task_supported'] and targets['cpa']['available']
    assert targets['cpa']['capabilities'] == ['messages']
    for name in ('codex', 'codex-api'):
        assert targets[name]['super_supported'] and not targets[name]['task_supported']
        assert not targets[name]['available'] and targets[name]['reason_code'] == 'executor_unavailable'
    assert targets['seatmux']['reason_code'] == 'cli_unavailable'
    assert result['default_pool'] == {'id': 'agentos-subordinate', 'selection': None,
                                     'targets': ['seatmux', 'official', 'cpa'], 'available': True}
    for target in targets.values():
        assert target['served_model'] is None and target['selected_account'] is None
        assert target['authentication_verified'] is False and target['generation_verified'] is False
        assert target['pool_memberships']
        assert 'account' not in target and 'provider' not in target and 'alias' not in target
    public = json.dumps(result)
    for private in ('private.example.invalid', 'PRIVATE-TOKEN', 'SYNTHETIC_SECRET', 'private-accounts', str(path)):
        assert private not in public


def test_discovery_refreshes_local_prerequisites_but_never_changes_pool(tmp_path, monkeypatch):
    path = catalog_config(tmp_path)
    cfg = GatewayConfig.load(path)
    original = path.read_bytes()
    monkeypatch.setattr('orchestra.execution_catalog.shutil.which', lambda _: None)
    before = execution_catalog(cfg)
    assert not before['default_pool']['available']
    assert all(not row['available'] for row in before['targets'])
    executable = tmp_path / 'seatmux'
    executable.write_text('#!/bin/sh\nexit 97\n')
    executable.chmod(0o700)
    after = execution_catalog(cfg)
    seatmux = next(row for row in after['targets'] if row['id'] == 'seatmux')
    assert seatmux['available'] and seatmux['execution_method'] == 'seatmux_acp'
    assert after['default_pool']['available']
    assert path.read_bytes() == original
    raw = yaml.safe_load(path.read_text())
    raw['backend_plugins'] = {'seatmux': {'enabled': False}}
    path.write_text(yaml.safe_dump(raw))
    disabled = execution_catalog(GatewayConfig.load(path))
    assert next(row for row in disabled['targets'] if row['id'] == 'seatmux')['reason_code'] == 'backend_plugin_disabled'
    assert not disabled['default_pool']['available']


def test_cli_without_configuration_needs_no_gateway_or_credentials(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr('orchestra.execution_catalog.shutil.which', lambda _: None)
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **k: pytest.fail('discovery must not execute'))
    assert cli.main(['targets']) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['source'] == 'unconfigured' and result['targets'] == [] and result['default_pool'] is None
    assert {row['id'] for row in result['channels']} == {
        'gateway', 'codex-gateway', 'claude-native', 'codex-native', 'claude-official', 'codex-official', 'gemini-native'}
    assert all(not row['cli_available'] for row in result['channels'])
    assert {row['id'] for row in result['channels'] if row['native_task_supported']} == {'claude-native', 'claude-official', 'gemini-native'}
    assert list(tmp_path.iterdir()) == []


def test_selected_catalog_id_enters_exactly_one_executor_even_when_permission_denied(tmp_path, monkeypatch, capsys):
    path = catalog_config(tmp_path)
    raw = yaml.safe_load(path.read_text())
    raw['execution_targets']['same-model-other-id'] = raw['execution_targets']['cpa'].copy()
    path.write_text(yaml.safe_dump(raw))
    install_fake_client(tmp_path, monkeypatch)
    cfg = GatewayConfig.load(path)
    selected = next(row for row in execution_catalog(cfg)['targets'] if row['id'] == 'same-model-other-id')
    assert selected['available'] and selected['model'] == cfg.execution_targets['cpa'].model
    invoked = []
    def deny(target, external, prompt, cwd, timeout, gateway_url):
        invoked.append((target.id, prompt, gateway_url))
        return {'status': 'error', 'target_id': target.id, 'error': {'code': 'permission_denied'}}, 1, ''
    monkeypatch.setattr('orchestra.sub_executor.run_target', deny)
    monkeypatch.setattr('sys.stdin', io.StringIO('synthetic task'))
    assert cli.main(['sub', '--config', str(path), '--model', selected['id'], '--cwd', str(tmp_path),
                     '--gateway-url', 'http://127.0.0.1:8013']) == 1
    assert invoked == [(selected['id'], 'synthetic task', 'http://127.0.0.1:8013')]
    assert json.loads(capsys.readouterr().out)['error']['code'] == 'permission_denied'
    # Raw model names are not target IDs; never default to the first same-model target.
    assert cli.main(['sub', '--config', str(path), '--model', selected['model'], '--cwd', str(tmp_path)]) == 2
    assert len(invoked) == 1


def test_http_and_cli_are_same_running_projection_not_candidate(tmp_path, monkeypatch, capsys):
    path = catalog_config(tmp_path)
    install_fake_client(tmp_path, monkeypatch)
    cfg = GatewayConfig.load(path)
    candidate = tmp_path / 'candidate.yaml'
    candidate.write_text('this: is-not-a-valid-candidate')
    assert cli.main(['targets', '--config', str(path)]) == 0
    expected = json.loads(capsys.readouterr().out)
    assert expected['source'] == 'configuration'
    expected['source'] = 'running'
    async def scenario():
        app = create_app(cfg, tmp_path / 'ledger.db', model_candidate_path=candidate)
        before = path.read_bytes(), candidate.read_bytes()
        monkeypatch.setattr(subprocess, 'Popen', lambda *a, **k: pytest.fail('GET must not execute'))
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1') as client:
                response = await client.get('/v1/execution-targets')
                assert response.status_code == 200
                assert response.headers['cache-control'] == 'no-store'
                assert response.json() == expected
                assert (await client.post('/v1/execution-targets', json={})).status_code == 405
            assert (path.read_bytes(), candidate.read_bytes()) == before
            assert app.state.gateway.ledger.request_records() == []
        finally:
            await app.state.official_auth.close()
            await app.state.codex_auth.close()
            app.state.gateway.events.close()
            await app.state.gateway.aclose()
    asyncio.run(scenario())
