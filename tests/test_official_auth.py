"""Official login frontend/backend contract: synthetic CLI URL/input/cancel/timeout/exit only."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest
from orchestra.official_auth import _URL, AuthFlowError, OfficialAuth

from orchestra import super_session


def fake_cli(tmp_path, monkeypatch, mode="success"):
    executable = tmp_path / "native-claude"
    marker = tmp_path / "logged-in"
    monkeypatch.setenv("SYNTHETIC_AUTH_MARKER", str(marker))
    monkeypatch.setenv("SYNTHETIC_AUTH_MODE", mode)
    executable.write_text(f"#!{sys.executable}\n" + '''import json,os,sys
from pathlib import Path
args=sys.argv[1:]
assert 'skip-permissions' not in ' '.join(args)
assert os.environ['CLAUDECODE']=='PRESERVE_NATIVE_GUARD'
settings=json.loads(args[args.index('--settings')+1])
assert settings['env']['ANTHROPIC_BASE_URL']=='https://api.anthropic.com'
marker=Path(os.environ['SYNTHETIC_AUTH_MARKER'])
if args[-2:]==['auth','status']:
    print(json.dumps({'loggedIn':marker.exists(),'authMethod':'claude.ai' if marker.exists() else 'none','token':'PRIVATE_TOKEN','email':'PRIVATE_EMAIL'}))
    sys.exit(0 if marker.exists() else 1)
assert args[-3:]==['auth','login','--claudeai']
if os.environ['SYNTHETIC_AUTH_MODE']=='descendant':
    import subprocess,time
    child_code="import signal,os,time;from pathlib import Path;signal.signal(signal.SIGTERM,signal.SIG_IGN);Path(os.environ['SYNTHETIC_AUTH_MARKER']+'.child').write_text(str(os.getpid()));time.sleep(60)"
    subprocess.Popen([sys.executable,'-c',child_code])
    deadline=time.monotonic()+3
    while not Path(str(marker)+'.child').exists() and time.monotonic()<deadline:
        time.sleep(0.01)
print('PRIVATE_TOKEN and PRIVATE_EMAIL never leave this terminal',flush=True)
print('https://outside.invalid/oauth/authorize?state=evil',flush=True)
print('https://claude.ai.evil.invalid/oauth/authorize?state=evil',flush=True)
print('https://claude.ai/oauth/authorize?state=SYNTHETIC',flush=True)
value=input()
if os.environ['SYNTHETIC_AUTH_MODE']=='fail':
    sys.exit(3)
if os.environ['SYNTHETIC_AUTH_MODE']=='false-success':
    sys.exit(0)
marker.write_text('synthetic login completed')
''')
    executable.chmod(0o700)
    monkeypatch.setattr(super_session.shutil, "which", lambda _: str(executable))
    monkeypatch.setenv("CLAUDECODE", "PRESERVE_NATIVE_GUARD")
    return marker


async def wait_until(manager, session_id, predicate):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        result = manager.get(session_id)
        if predicate(result):
            return result
        await asyncio.sleep(0.02)
    raise AssertionError(manager.get(session_id))


def test_auth_api_consumes_real_pty_flow_without_exposing_raw_output(tmp_path, monkeypatch):
    import httpx
    from orchestra.app import create_app

    from orchestra.config import GatewayConfig

    fake_cli(tmp_path, monkeypatch)
    source = tmp_path / 'native.json'
    source.write_text(json.dumps({'settings': {'env_file': None}, 'execution_targets': {
        'official': {'agent': 'claude_code', 'gateway': 'claude-official', 'model': 'opus',
                     'provider': None, 'account': {'mode': 'configured', 'ref': 'claude-code'}}},
        'model_pools': {}}))
    async def scenario():
        app = create_app(GatewayConfig.load(source), tmp_path / 'ledger.db')
        manager = app.state.official_auth
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1',
                                         headers={'Origin': 'http://127.0.0.1'}) as client:
                initial = await client.post('/admin/official-auth/login', json={})
                assert initial.status_code == 200, initial.text
                session_id = initial.json()['id']
                await wait_until(manager, session_id, lambda row: row['authorization_url'] is not None)
                waiting = await client.get('/admin/official-auth/sessions/' + session_id)
                assert waiting.json()['authorization_url'].startswith('https://claude.ai/oauth/')
                reply = await client.post('/admin/official-auth/sessions/' + session_id + '/reply',
                                          json={'reply': 'SYNTHETIC_CALLBACK'})
                assert reply.status_code == 200
                await manager.sessions[session_id].task
                result = await client.get('/admin/official-auth/sessions/' + session_id)
                assert result.json()['phase'] == 'authenticated'
                status = await client.post('/admin/official-auth/status', json={})
                assert status.json()['status'] == 'authenticated'
                assert status.json()['generation_verified'] is False
                assert 'PRIVATE' not in result.text + status.text + waiting.text
        finally:
            await manager.close()
            app.state.gateway.events.close()
            await app.state.gateway.aclose()
    asyncio.run(scenario())


def test_native_login_url_reply_and_verified_status_never_expose_output(tmp_path, monkeypatch):
    marker = fake_cli(tmp_path, monkeypatch)
    async def scenario():
        manager = OfficialAuth()
        try:
            initial = await manager.start()
            session_id = initial["id"]
            waiting = await wait_until(manager, session_id, lambda row: row["authorization_url"] is not None)
            assert waiting["authorization_url"] == "https://claude.ai/oauth/authorize?state=SYNTHETIC"
            assert "PRIVATE" not in json.dumps(waiting)
            with pytest.raises(AuthFlowError, match="An official sign-in is already in progress"):
                await manager.start()
            assert not marker.exists()
            manager.reply(session_id, "SYNTHETIC_CALLBACK_CODE")
            result = await wait_until(manager, session_id, lambda row: row["phase"] != "waiting")
            # Wait for cleanup; process exit alone cannot establish authentication success.
            await manager.sessions[session_id].task
            assert result["phase"] == "authenticated", result
            assert marker.exists() and result["native_exit_code"] == 0
            assert result["authentication_status"] == {"logged_in": True, "method": "claude.ai"}
            assert result["generation_verified"] is False
            assert manager.get(session_id)["authorization_url"] is None
            assert "SYNTHETIC_CALLBACK_CODE" not in repr(manager.sessions[session_id])
            assert "PRIVATE" not in json.dumps(result)
            assert not Path(manager.sessions[session_id].directory.name).exists()
        finally:
            await manager.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["fail", "false-success"])
def test_exit_zero_alone_does_not_prove_authentication(tmp_path, monkeypatch, mode):
    fake_cli(tmp_path, monkeypatch, mode)
    async def scenario():
        manager = OfficialAuth()
        try:
            row = await manager.start()
            manager.reply(row["id"], "SYNTHETIC_CALLBACK_CODE")
            await manager.sessions[row["id"]].task
            result = manager.get(row["id"])
            assert result["phase"] == "failed"
            assert result["native_exit_code"] == (3 if mode == "fail" else 0)
        finally:
            await manager.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("reply", ["", "line\nsecond", "line\rsecond", "sk-ant-secret", "Bearer token", 1, "x" * 4097])
def test_input_validation_does_not_forward_password_or_multiline(tmp_path, monkeypatch, reply):
    marker = fake_cli(tmp_path, monkeypatch)
    async def scenario():
        manager = OfficialAuth()
        try:
            row = await manager.start()
            with pytest.raises(AuthFlowError):
                manager.reply(row["id"], reply)
            assert not marker.exists()
            cancelled = await manager.cancel(row["id"])
            assert cancelled["phase"] == "cancelled" and cancelled["native_exit_code"] != 0
            with pytest.raises(AuthFlowError):
                manager.reply(row["id"], "late reply")
        finally:
            await manager.close()
    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform != 'linux', reason='Inspect only this run’s active descendants through Linux /proc')
def test_login_cleanup_kills_descendant_even_after_native_leader_exits(tmp_path, monkeypatch):
    marker = fake_cli(tmp_path, monkeypatch, 'descendant')
    async def scenario():
        manager = OfficialAuth()
        try:
            row = await manager.start()
            await wait_until(manager, row['id'], lambda result: result['authorization_url'] is not None)
            pid = int(Path(str(marker) + '.child').read_text())
            manager.reply(row['id'], 'SYNTHETIC_CALLBACK')
            await manager.sessions[row['id']].task
            assert manager.get(row['id'])['phase'] == 'authenticated'
            for _ in range(50):
                stat = Path(f'/proc/{pid}/stat')
                try:
                    state = stat.read_text().rsplit(')', 1)[1].split()[0]
                except FileNotFoundError:
                    break
                if state == 'Z':
                    break
                await asyncio.sleep(0.02)
            else:
                pytest.fail('Active owned descendants remain after login leader exit')
        finally:
            await manager.close()
    asyncio.run(scenario())


def test_authorization_url_is_not_published_until_complete_terminal_line():
    prefix = 'https://claude.ai/oauth/authorize?state=PART'
    assert _URL.findall(prefix) == []
    assert _URL.findall(prefix + 'IAL\r\n') == [prefix + 'IAL']


def test_timeout_and_close_reap_native_processes(tmp_path, monkeypatch):
    fake_cli(tmp_path, monkeypatch)
    async def scenario():
        manager = OfficialAuth(timeout=0.1)
        row = await manager.start()
        await manager.sessions[row["id"]].task
        assert manager.get(row["id"])["phase"] == "expired"
        assert manager.get(row["id"])["native_exit_code"] is not None
        row = await manager.start()
        await manager.close()
        assert manager.get(row["id"])["phase"] == "cancelled"
        assert manager.get(row["id"])["native_exit_code"] is not None
    asyncio.run(scenario())
