"""Codex Gateway Super catalog, process configuration and candidate consumption; no real model execution."""
import asyncio
import io

import httpx
import pytest
import yaml

from orchestra import cli, codex_session, super_session
from orchestra.app import create_app
from orchestra.config import ConfigError, GatewayConfig
from orchestra.sub_executor import run_target


def source(tmp_path, adapter='responses'):
    raw = {'settings': {'env_file': None}, 'providers': {'api': {
        'adapter': adapter, 'base_url': 'https://upstream.invalid', 'api_key_env': 'SYNTHETIC_API_KEY',
        'cache_domain': 'synthetic', 'models': {'test-model': {'context': 200000}},
    }}, 'execution_targets': {'codex-api': {'agent': 'codex', 'gateway': 'api-gateway',
        'model': 'test-model', 'account': {'mode': 'configured', 'ref': 'api'}, 'provider': 'api'}},
        'model_pools': {'agentos-superior': ['codex-api']}}
    path = tmp_path / 'providers.yaml'; path.write_text(yaml.safe_dump(raw))
    return path, raw


def test_codex_gateway_session_uses_explicit_provider_without_settings_or_login(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_session.shutil, 'which', lambda _: '/synthetic/codex')
    monkeypatch.setenv('CLAUDECODE', 'native-nesting-context')
    monkeypatch.setenv('OPENAI_API_KEY', 'native-context-do-not-copy')
    session = super_session.prepare_session('codex-gateway', str(tmp_path), gateway_url='http://127.0.0.1:8765')
    assert session.model == 'agentos-superior'
    argv = session.command(*codex_session.codex_arguments(session, print_mode=True, prompt='safe task'))
    assert argv[0] == '/synthetic/codex' and argv[-2:] == ['--', 'safe task']
    assert 'model_provider="orchestra"' in argv
    provider = next(value for value in argv if value.startswith('model_providers.orchestra='))
    assert 'base_url="http://127.0.0.1:8765/v1"' in provider
    assert 'requires_openai_auth=false' in provider and 'wire_api="responses"' in provider
    assert 'native-context-do-not-copy' not in provider
    assert '--settings' not in argv and '--ignore-rules' not in argv and '--ignore-user-config' not in argv
    assert session.environment['CLAUDECODE'] == 'native-nesting-context'
    for key in ('NO_PROXY', 'no_proxy'):
        assert {'127.0.0.1', 'localhost', '::1'} <= set(session.environment[key].split(','))
    status, code = super_session.session_status(session)
    assert code == 0 and status['status'] == 'configured'
    assert status['authentication_verified'] is False and status['generation_verified'] is False
    with pytest.raises(ValueError): codex_session.codex_arguments(session, login=True)


@pytest.mark.parametrize('url', ['https://external.invalid', 'http://user:pass@127.0.0.1',
    'http://127.0.0.1/v1', 'http://127.0.0.1?token=x', 'file:///tmp/x'])
def test_gateway_binding_is_local_only_and_has_no_embedded_credentials(tmp_path, monkeypatch, url):
    monkeypatch.setattr(codex_session.shutil, 'which', lambda _: '/synthetic/codex')
    with pytest.raises(ValueError): codex_session.prepare_codex_session('codex-gateway', str(tmp_path), gateway_url=url)


def test_codex_http_target_uses_responses_and_never_enters_sub(tmp_path, monkeypatch, registered_service):
    monkeypatch.setattr(codex_session.shutil, 'which', lambda _: '/synthetic/codex')
    path, raw = source(tmp_path)
    cfg = GatewayConfig.load(path)
    target = cfg.execution_targets['codex-api']
    assert target.capabilities == ('responses', 'native_session') and target.channel == 'codex-gateway'
    session = super_session.prepare_target_session(cfg, 'codex-api', str(tmp_path))
    assert session.channel == 'codex-gateway' and session.model == 'agentos-target-codex-api'
    assert session.target_id == 'codex-api'
    result, code, _ = run_target(target, None, 'synthetic task', str(tmp_path), 10)
    assert code == 2 and result['error']['code'] == 'executor_unavailable'
    raw['model_pools']['agentos-subordinate'] = ['codex-api']
    path.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError, match='Sub'): GatewayConfig.load(path)
    raw['model_pools'].pop('agentos-subordinate'); raw['providers']['api']['adapter'] = 'openai'
    path.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError, match='responses'): GatewayConfig.load(path)


def test_cli_codex_gateway_obeys_policy_before_auth_or_execution(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_session.shutil, 'which', lambda _: '/synthetic/codex')
    monkeypatch.setattr(super_session, 'replace_with_native', lambda *a, **k: pytest.fail('must not execute'))
    policy = tmp_path / 'policy.yaml'; policy.write_text('allowed_channels: [gateway]\n')
    assert cli.main(['super', '--channel', 'codex-gateway', '--cwd', str(tmp_path), '--policy', str(policy)]) == 2
    path, _ = source(tmp_path)
    monkeypatch.setattr(cli.sys, 'stdin', io.StringIO('task'))
    assert cli.main(['sub', '--config', str(path), '--model', 'codex-api', '--cwd', str(tmp_path)]) == 2


def test_codex_http_candidate_uses_same_capability_contract(tmp_path):
    path, _ = source(tmp_path)
    cfg = GatewayConfig.load(path)
    async def check():
        app = create_app(cfg, tmp_path / 'ledger.db', tmp_path / 'candidate.yaml')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://127.0.0.1') as client:
            before = (await client.get('/admin/model-config')).json()
            target = {'agent': 'codex', 'gateway': 'api-gateway', 'model': 'test-model',
                      'account': {'mode': 'configured', 'ref': 'api'}, 'provider': 'api'}
            saved = await client.post('/admin/model-config/execution-targets', headers={'origin': 'http://127.0.0.1'},
                json={'id': 'codex-second', 'target': target, 'revision': before['revision']})
            assert saved.status_code == 200, saved.text
            data = saved.json()
            row = next(item for item in data['candidate']['execution_targets'] if item['id'] == 'codex-second')
            assert row['capabilities'] == ['responses', 'native_session'] and row['channel'] == 'codex-gateway'
            assert 'codex-second' not in cfg.execution_targets and data['published'] is False
        await app.state.gateway.aclose()
    asyncio.run(check())
