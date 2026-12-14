"""Native Gemini CLI wiring: synthetic processes, real CLI dispatch and candidate API; no real auth/models."""
import asyncio
import io
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
import yaml

from orchestra import cli, sub_pool, super_session
from orchestra.app import create_app
from orchestra.config import ConfigError, GatewayConfig
from orchestra.dispatch import dispatch_plan
from orchestra.execution_catalog import execution_catalog
from orchestra.gemini_executor import GeminiAgentExecutor
from orchestra.gemini_session import gemini_arguments, prepare_gemini_session
from orchestra.native_task import prepare_native_task
from orchestra.sub_executor import run_target

GEMINI = {'agent': 'gemini_cli', 'gateway': 'gemini-native', 'model': 'native-gemini-model',
          'account': {'mode': 'configured', 'ref': 'gemini-cli'}, 'provider': None}


def configuration(tmp_path):
    path = tmp_path / 'providers.yaml'
    path.write_text(yaml.safe_dump({'settings': {'env_file': ''}, 'providers': {},
                                   'execution_targets': {'gemini-local': GEMINI},
                                   'model_pools': {'agentos-superior': ['gemini-local'],
                                                   'agentos-subordinate': ['gemini-local']}}))
    return path


def fake_gemini(tmp_path, monkeypatch, body):
    path = tmp_path / 'fake-gemini'
    path.write_text('#!/usr/bin/env python3\n' + body)
    path.chmod(0o700)
    original = __import__('shutil').which
    monkeypatch.setattr('shutil.which', lambda name: str(path) if name == 'gemini' else original(name))
    return path


def test_session_and_super_preserve_native_configuration_without_claiming_auth(tmp_path, monkeypatch):
    path = fake_gemini(tmp_path, monkeypatch, '')
    monkeypatch.setenv('GEMINI_MODEL', 'native-default')
    monkeypatch.setenv('GEMINI_API_KEY', 'synthetic-not-a-real-key')
    monkeypatch.setenv('CLAUDECODE', '1')
    session = prepare_gemini_session(str(tmp_path))
    assert session.model == '' and session.command('--output-format', 'json') == [str(path), '--output-format', 'json']
    assert session.environment['GEMINI_MODEL'] == 'native-default' and session.environment['CLAUDECODE'] == '1'
    assert session.environment['GEMINI_API_KEY'] == 'synthetic-not-a-real-key'
    assert '--settings' not in session.command() and not session.settings
    assert gemini_arguments(session, prompt='--unsafe-looking text') == ['--prompt-interactive=--unsafe-looking text']
    assert gemini_arguments(session, print_mode=True, prompt='hello', resume='latest') == [
        '--resume=latest', '--output-format', 'json', '--prompt=hello']
    with pytest.raises(ValueError, match='authentication'):
        gemini_arguments(session, login=True)
    with pytest.raises(ValueError, match='resume'):
        gemini_arguments(session, resume='x\n--yolo')
    monkeypatch.setattr('subprocess.Popen', lambda *a, **k: pytest.fail('status must not query authentication'))
    status, code = super_session.session_status(session)
    assert code == 0 and status['status'] == 'configured' and not status['authentication_verified']
    captured = []
    monkeypatch.setattr('os.chdir', lambda cwd: captured.append(cwd))
    monkeypatch.setattr('os.execvpe', lambda *args: captured.append(args))
    super_session.replace_with_native(session, print_mode=True, prompt='initial task')
    assert captured[0] == str(tmp_path)
    assert captured[1][1] == [str(path), '--output-format', 'json', '--prompt=initial task']


def test_direct_task_uses_stdin_default_model_and_native_json_without_gateway(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('ORCHESTRA_HOME', str(tmp_path / 'unregistered'))
    monkeypatch.setattr('orchestra.service.gateway_url', lambda *a: pytest.fail('Native tasks must not resolve an HTTP gateway'))
    monkeypatch.setenv('GEMINI_MODEL', 'configured-model')
    monkeypatch.setenv('CLAUDECODE', '1')
    fake_gemini(tmp_path, monkeypatch, '''import json,os,sys
assert sys.stdin.read()=='synthetic task'
assert sys.argv[1:]==['--output-format','json']
assert os.environ['GEMINI_MODEL']=='configured-model' and os.environ['CLAUDECODE']=='1'
print(json.dumps({'response':'synthetic Gemini result','session_id':'synthetic-session','stats':{'models':{'observed-key':{'tokens':{'input':7}}},'tools':{'totalFail':0,'totalDecisions':{'reject':0}}}}))
''')
    monkeypatch.setattr(cli, '_load', lambda _: pytest.fail('must not load Gateway YAML'))
    monkeypatch.setattr('sys.stdin', io.StringIO('synthetic task'))
    assert cli.main(['task', '--channel', 'gemini-native', '--cwd', str(tmp_path)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['status'] == 'success' and result['response'] == 'synthetic Gemini result'
    assert result['native_cli'] == 'gemini' and result['native_exit_code'] == 0
    assert result['requested_model'] is None and result['served_model'] is None and result['selected_account'] is None
    assert result['model_selection'] == 'native_default' and result['task_completion_verified'] is False
    assert result['usage'] == {'models': {'observed-key': {'tokens': {'input': 7}}}}
    assert result['usage_format'] == 'gemini_session_metrics' and result['permission_denials'] == []
    assert result['target_id'] is None and result['pool'] is None


@pytest.mark.parametrize('payload,returncode,error', [
    ({'response': 'partial', 'error': {'type': 'API_ERROR', 'message': 'failed'}}, 0, 'native_agent_failed'),
    ({'response': 'partial'}, 42, 'native_agent_failed'),
    ({'response': ''}, 0, 'native_agent_failed'),
    ({'response': 'partial', 'warnings': ['native execution blocked']}, 0, 'native_warning'),
    ({'response': 'partial', 'stats': {'tools': {'totalDecisions': {'reject': 1}}}}, 0, 'permission_denied'),
    ({'response': 'partial', 'stats': {'tools': {'totalFail': 1}}}, 0, 'native_tool_failed'),
    ({'response': 'partial', 'stats': {'tools': {'totalDecisions': {'reject': True}}}}, 0, 'invalid_result'),
    ({'response': 'partial', 'stats': {'tools': {'totalFail': -1}}}, 0, 'invalid_result'),
    ({'response': 'partial', 'stats': []}, 0, 'invalid_result'),
    (['invalid terminal'], 0, 'invalid_result'),
])
def test_failed_native_terminal_never_replays_to_another_target(tmp_path, monkeypatch, payload, returncode, error):
    fake_gemini(tmp_path, monkeypatch, f'''import pathlib,sys
path=pathlib.Path('attempts'); path.write_text(path.read_text()+'x' if path.exists() else 'x')
print({json.dumps(payload)!r})
sys.exit({returncode})
''')
    cfg = GatewayConfig.load(configuration(tmp_path))
    cfg.execution_targets['gemini-second'] = replace(cfg.execution_targets['gemini-local'], id='gemini-second')
    cfg.model_pools['agentos-subordinate'] = ('gemini-local', 'gemini-second')
    result, code, _ = sub_pool.run_pool(cfg, 'synthetic', str(tmp_path), 5)
    assert code == 1 and result['error']['code'] == error and (tmp_path / 'attempts').read_text() == 'x'
    assert result['selection']['skipped'] == []


def test_missing_metrics_remain_unknown_and_remaining_processes_never_succeed(tmp_path, monkeypatch):
    fake_gemini(tmp_path, monkeypatch, "import json\nprint(json.dumps({'response':'synthetic'}))\n")
    task = prepare_native_task('gemini-native', str(tmp_path))
    result, code, _ = task.run('synthetic')
    assert code == 0 and result['usage'] is None and result['permission_denials'] is None
    parsed = GeminiAgentExecutor()._parse_cli_result(task.target, b'{"response":"synthetic"}', '',
                                                   SimpleNamespace(returncode=0), True, 'gemini-native', 0)
    assert parsed.exit_code == 1 and parsed.payload['error']['code'] == 'process_group_remained'


def test_canonical_targets_candidates_and_native_plan_are_consistent(tmp_path, monkeypatch):
    fake_gemini(tmp_path, monkeypatch, '')
    path = configuration(tmp_path)
    cfg = GatewayConfig.load(path)
    target = cfg.execution_targets['gemini-local']
    assert target.native_session_only and target.capabilities == ('native_session', 'native_task')
    assert not cfg.providers and not cfg.uses_native_backend('agentos-subordinate')
    session = super_session.prepare_target_session(cfg, 'gemini-local', str(tmp_path))
    assert session.channel == 'gemini-native' and session.model == GEMINI['model']
    assert super_session.target_catalog(cfg)[0]['super_selectable']
    plan = dispatch_plan(target, harness='gemini', host_channel='gemini-native')
    assert plan['methods'] == ['headless_cli'] and plan['executed'] is False
    assert plan['host_capability_verified'] is False
    row = execution_catalog(cfg)['targets'][0]
    assert row['task_supported'] and row['available'] and row['super_supported']
    async def scenario():
        app = create_app(cfg, tmp_path / 'ledger.db', model_candidate_path=tmp_path / 'candidate.yaml')
        original = path.read_bytes()
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1') as client:
                state = (await client.get('/admin/model-config')).json()
                response = await client.post('/admin/model-config/execution-targets', json={
                    'id': 'gemini-second', 'target': GEMINI, 'revision': state['revision']},
                    headers={'Origin': 'http://127.0.0.1'})
                assert response.status_code == 200, response.text
                candidate = next(row for row in response.json()['candidate']['execution_targets'] if row['id'] == 'gemini-second')
                assert candidate['capabilities'] == list(target.capabilities) and candidate['channel'] == target.channel
                assert response.json()['published'] is False and path.read_bytes() == original
                assert len((await client.get('/v1/execution-targets')).json()['targets']) == 1
        finally:
            await app.state.official_auth.close()
            await app.state.codex_auth.close()
            app.state.gateway.events.close()
            await app.state.gateway.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize('change', [{'gateway': 'cpa'}, {'provider': 'fake'}, {'agent': 'claude_code'},
                                   {'account': {'mode': 'auto', 'ref': 'gemini-cli'}}])
def test_invalid_binding_rejected_before_execution(tmp_path, change):
    path = configuration(tmp_path)
    raw = yaml.safe_load(path.read_text())
    raw['execution_targets']['gemini-local'].update(change)
    path.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError):
        GatewayConfig.load(path)


def test_missing_gemini_is_prestart_skip_only_but_started_failures_stay_terminal(tmp_path, monkeypatch):
    cfg = GatewayConfig.load(configuration(tmp_path))
    other = replace(cfg.execution_targets['gemini-local'], id='claude-local', agent='claude_code',
                    gateway='claude-native', account_ref='claude-code')
    cfg.execution_targets[other.id] = other
    cfg.model_pools['agentos-subordinate'] = ('gemini-local', other.id)
    monkeypatch.setattr('shutil.which', lambda _: None)
    called = []
    monkeypatch.setattr(sub_pool, 'run_target', lambda target, *args: (called.append(target.id) or {'status': 'success'}, 0, ''))
    result, code, _ = sub_pool.run_pool(cfg, 'synthetic', str(tmp_path), 5)
    assert code == 0 and called == [other.id]
    assert result['selection']['skipped'] == [{'target_id': 'gemini-local', 'reason': 'cli_unavailable'}]
    assert not execution_catalog(cfg)['targets'][0]['available']
    with pytest.raises(ValueError, match='Gemini CLI'):
        prepare_gemini_session(str(tmp_path))


def test_gemini_task_timeout_uses_shared_process_cleanup(tmp_path, monkeypatch):
    fake_gemini(tmp_path, monkeypatch, 'import time\ntime.sleep(60)\n')
    cfg = GatewayConfig.load(configuration(tmp_path))
    result, code, _ = run_target(cfg.execution_targets['gemini-local'], None, 'synthetic', str(tmp_path), 1)
    assert code == 124 and result['error']['code'] == 'timeout' and result['native_exit_code'] == -15
