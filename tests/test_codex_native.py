"""Synthetic Codex protocol only; no host login reads or real models."""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from orchestra import codex_session, super_session
from orchestra.codex_auth import CodexAuth
from orchestra.codex_session import codex_arguments, prepare_codex_session
from orchestra.official_auth import AuthFlowError


def fake_codex(tmp_path, monkeypatch, mode="success"):
    script = tmp_path / "codex"
    script.write_text(f"#!{sys.executable}\n" + '''import json,os,sys
mode=os.environ['SYNTHETIC_MODE']
assert 'OPENAI_API_KEY' not in os.environ
assert 'CODEX_ACCESS_TOKEN' not in os.environ
args=sys.argv[1:]
assert 'app-server' in args
assert not any('bypass' in item or 'ignore-rules' in item or 'ignore-user-config' in item for item in args)
assert 'model_provider="openai"' in args
assert 'forced_login_method="chatgpt"' in args
assert 'openai_base_url="https://chatgpt.com/backend-api/codex"' in args
assert os.environ['PRESERVE_NATIVE_CONTEXT']=='yes'
def emit(row):print(json.dumps(row),flush=True)
for line in sys.stdin:
    row=json.loads(line);method=row.get('method');rid=row.get('id')
    if method=='initialize':emit({'id':rid,'result':{'userAgent':'synthetic'}})
    elif method=='account/read':
        assert row['params']=={'refreshToken':False}
        account={'type':'apiKey' if mode=='false-success' else 'chatgpt','email':'PRIVATE_EMAIL','token':'PRIVATE_TOKEN','planType':'plus'}
        emit({'id':rid,'result':{'account':account,'requiresOpenaiAuth':True}})
    elif method=='account/login/start':
        device=row['params']['type']=='chatgptDeviceCode'
        result={'type':'chatgptDeviceCode' if device else 'chatgpt','loginId':'synthetic-login'}
        if device:result.update(verificationUrl='https://auth.openai.com/codex/device',userCode='TEST-1234')
        else:result['authUrl']='https://auth.openai.com/oauth/authorize?state=SYNTHETIC'
        if mode=='badurl':result['authUrl']='https://auth.openai.com.evil.invalid/oauth/authorize'
        emit({'id':rid,'result':result})
        if mode!='hold':emit({'method':'account/login/completed','params':{'loginId':'synthetic-login','success':mode!='error','error':'PRIVATE_TOKEN' if mode=='error' else None}})
    elif method=='account/login/cancel':emit({'id':rid,'result':{'status':'canceled'}})
''')
    script.chmod(0o700)
    monkeypatch.setattr(codex_session.shutil, "which", lambda _: str(script))
    monkeypatch.setenv("SYNTHETIC_MODE", mode)
    monkeypatch.setenv("PRESERVE_NATIVE_CONTEXT", "yes")
    monkeypatch.setenv("OPENAI_API_KEY", "PRIVATE_KEY")
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "PRIVATE_ACCESS_TOKEN")


def test_codex_official_binding_and_native_passthrough_keep_parent_unchanged(tmp_path, monkeypatch):
    fake_codex(tmp_path, monkeypatch)
    before = dict(os.environ)
    official = prepare_codex_session("codex-official", str(tmp_path), "gpt-test")
    assert "OPENAI_API_KEY" not in official.environment
    assert official.environment['PRESERVE_NATIVE_CONTEXT'] == 'yes'
    native = prepare_codex_session("codex-native", str(tmp_path))
    assert native.environment == before and not native.overrides and native.model is None
    assert dict(os.environ) == before
    assert codex_arguments(native, print_mode=True, prompt='--not-a-flag') == ['exec', '--json', '--ephemeral', '--', '--not-a-flag']
    assert codex_arguments(official, login=True) == ['login', '--device-auth']
    with pytest.raises(ValueError):
        codex_arguments(official, resume='--last')
    with pytest.raises(ValueError):
        codex_arguments(native, login=True)


def test_codex_native_and_claude_native_do_not_require_gateway(tmp_path, monkeypatch):
    fake_codex(tmp_path, monkeypatch)
    codex = super_session.prepare_session('codex-native', str(tmp_path))
    status, code = super_session.session_status(codex)
    assert code == 0 and status['status'] == 'configured' and status['authentication_verified'] is False
    claude = super_session.prepare_session('claude-native', str(tmp_path))
    assert claude.command('--help') == [claude.executable, '--help']
    assert claude.environment == dict(os.environ)


@pytest.mark.parametrize('device', [False, True])
def test_appserver_login_redacts_identity_and_confirms_native_account(tmp_path, monkeypatch, device):
    fake_codex(tmp_path, monkeypatch)
    async def scenario():
        manager = CodexAuth()
        try:
            row = await manager.start(device=device)
            assert row['phase'] == 'waiting'
            assert row['user_code'] == ('TEST-1234' if device else None)
            await manager.sessions[row['id']].task
            result = manager.get(row['id'])
            assert result['phase'] == 'authenticated'
            assert result['user_code'] is None and result['authorization_url'] is None
            assert result['authentication_status'] == {'logged_in': True, 'method': 'chatgpt'}
            assert not Path(manager.sessions[row['id']].directory.name).exists()
            status = await manager.status()
            assert status['status'] == 'authenticated' and status['generation_verified'] is False
            assert 'PRIVATE' not in json.dumps(result) + json.dumps(status) + repr(manager.sessions[row['id']])
        finally:
            await manager.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('mode', ['false-success', 'error'])
def test_notification_alone_is_not_authentication_success(tmp_path, monkeypatch, mode):
    fake_codex(tmp_path, monkeypatch, mode)
    async def scenario():
        manager = CodexAuth()
        try:
            row = await manager.start()
            await manager.sessions[row['id']].task
            result = manager.get(row['id'])
            assert result['phase'] == 'failed'
            assert 'PRIVATE' not in json.dumps(result)
        finally:
            await manager.close()
    asyncio.run(scenario())


def test_concurrent_login_cancel_and_timeout_reap_owned_process(tmp_path, monkeypatch):
    fake_codex(tmp_path, monkeypatch, 'hold')
    async def scenario():
        manager = CodexAuth(timeout=.1)
        try:
            row = await manager.start()
            with pytest.raises(AuthFlowError):
                await manager.start()
            cancelled = await manager.cancel(row['id'])
            assert cancelled['phase'] == 'cancelled'
            assert manager.sessions[row['id']].rpc.process.returncode is not None
            row = await manager.start()
            await manager.sessions[row['id']].task
            assert manager.get(row['id'])['phase'] == 'expired'
            assert manager.sessions[row['id']].rpc.process.returncode is not None
        finally:
            await manager.close()
    asyncio.run(scenario())


def test_codex_target_capabilities_and_local_auth_api_consumption(tmp_path, monkeypatch):
    import httpx
    import yaml
    from orchestra.app import create_app
    from orchestra.config import ConfigError, GatewayConfig
    from orchestra.sub_executor import run_target

    fake_codex(tmp_path, monkeypatch)
    path = tmp_path / 'source.yaml'
    raw = {'settings': {'env_file': None}, 'execution_targets': {'codex': {
        'agent': 'codex', 'gateway': 'codex-official', 'model': 'gpt-test',
        'account': {'mode': 'configured', 'ref': 'codex'}, 'provider': None}},
        'model_pools': {'agentos-superior': ['codex']}}
    path.write_text(yaml.safe_dump(raw))
    cfg = GatewayConfig.load(path)
    target = cfg.execution_targets['codex']
    assert target.channel == 'codex-official' and target.capabilities == ('native_session',)
    session = super_session.prepare_target_session(cfg, 'codex', str(tmp_path))
    assert session.target_id == 'codex' and session.channel == 'codex-official'
    result, code, _ = run_target(target, None, 'synthetic task', str(tmp_path), 10)
    assert code != 0 and result['error']['code'] == 'executor_unavailable'
    raw['model_pools']['agentos-subordinate'] = ['codex']
    path.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError):
        GatewayConfig.load(path)
    async def scenario():
        app = create_app(cfg, tmp_path / 'ledger.db')
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1') as client:
                denied = await client.post('/admin/codex-auth/login', json={'mode': 'browser'})
                assert denied.status_code == 403
                headers = {'Origin': 'http://127.0.0.1'}
                invalid = await client.post('/admin/codex-auth/login', json={'mode': 'tokens'}, headers=headers)
                assert invalid.status_code == 422
                invalid = await client.post('/admin/codex-auth/login', json={'mode': []}, headers=headers)
                assert invalid.status_code == 422
                row = await client.post('/admin/codex-auth/login', json={'mode': 'device'}, headers=headers)
                assert row.status_code == 200, row.text
                session_id = row.json()['id']
                await app.state.codex_auth.sessions[session_id].task
                done = await client.get('/admin/codex-auth/sessions/' + session_id)
                assert done.json()['phase'] == 'authenticated' and 'PRIVATE' not in done.text
                status = await client.post('/admin/codex-auth/status', json={}, headers=headers)
                assert status.json()['status'] == 'authenticated' and 'PRIVATE' not in status.text
        finally:
            await app.state.official_auth.close()
            await app.state.codex_auth.close()
            app.state.gateway.events.close()
            await app.state.gateway.aclose()
    asyncio.run(scenario())


def test_untrusted_authorization_url_is_not_returned(tmp_path, monkeypatch):
    fake_codex(tmp_path, monkeypatch, 'badurl')
    async def scenario():
        manager = CodexAuth()
        with pytest.raises(AuthFlowError):
            await manager.start()
        assert manager.sessions == {}
        await manager.close()
    asyncio.run(scenario())
