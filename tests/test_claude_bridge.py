"""Main-session native bridge: synthetic CLI streams, tool round trips, quota propagation and non-replayable boundaries."""
import asyncio
import json
from pathlib import Path
import sys
import time

import httpx
import pytest
import yaml

from orchestra.app import create_app
from orchestra.config import GatewayConfig


WORKER = r'''#!PYTHON
import json,os,socket,sys
from pathlib import Path
args=sys.argv[1:]
assert args[args.index('--tools')+1]==''
assert '--strict-mcp-config' in args and '--no-session-persistence' in args
assert '--bare' not in args and '--dangerously-skip-permissions' not in args
assert os.environ.get('ANTHROPIC_API_KEY')==''
assert os.environ.get('ANTHROPIC_AUTH_TOKEN')==''
assert os.environ.get('ANTHROPIC_BASE_URL')=='https://api.anthropic.com'
body=json.load(sys.stdin)
mode=os.environ.get('BRIDGE_TEST_MODE','tool')
Path(os.environ['BRIDGE_TEST_RECORD']).write_text(json.dumps(body))
def emit(v): print(json.dumps(v),flush=True)
def delta(text): emit({'type':'stream_event','event':{'type':'content_block_delta','delta':{'type':'text_delta','text':text}}})
emit({'type':'system','subtype':'init','model':'claude-opus-5-5'})
emit({'type':'stream_event','event':{'type':'message_start','message':{'model':'claude-opus-5-5'}}})
if mode in ('quota','partial_quota','auth'):
 if mode=='partial_quota': delta('Already emitted')
 emit({'type':'assistant','error':'authentication_failed' if mode=='auth' else 'rate_limit','message':{'content':[{'type':'text','text':'Must not be treated as a normal response'}]}})
 sys.exit(1)
if mode.startswith('error_'):
 emit({'type':'assistant','error':mode[6:],'message':{'content':[{'type':'text','text':'private account detail'}]}}); sys.exit(1)
if mode=='bad_json':
 print('not json',flush=True); sys.exit(1)
if mode=='permission':
 emit({'type':'system','subtype':'permission_denied'}); sys.exit(1)
if mode=='empty': sys.exit(0)
delta('Preparing '); delta('to read')
if mode!='text':
 cfg=json.loads(args[args.index('--mcp-config')+1])
 path=cfg['mcpServers']['cliweave']['args'][-1]
 def rpc(method,params):
  s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM); s.connect(path)
  s.sendall(json.dumps({'jsonrpc':'2.0','id':1,'method':method,'params':params}).encode()+b'\n')
  with s.makefile('rb') as f: response=json.loads(f.readline())
  s.close(); return response
 tools=rpc('tools/list',{})['result']['tools']
 assert tools[0]['name']=='t0'
 if mode=='disconnect':
  s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM); s.connect(path)
  s.sendall(json.dumps({'jsonrpc':'2.0','id':2,'method':'tools/call','params':{'name':'t0','arguments':{'file_path':'input.txt'}}}).encode()+b'\n')
  s.shutdown(socket.SHUT_RDWR); s.close()
  import time; time.sleep(2)
  sys.exit(0)
 result=rpc('tools/call',{'name':'t0','arguments':{'file_path':'input.txt'}})
 if mode=='tool_quota':
  emit({'type':'assistant','error':'rate_limit','message':{'content':[]}}); sys.exit(1)
 delta(json.dumps(result['result'],ensure_ascii=False))
emit({'type':'result','subtype':'success','is_error':False,'permission_denials':[], 'stop_reason':'end_turn','usage':{'input_tokens':10,'output_tokens':5}})
'''


def make_app(tmp_path, monkeypatch, *, enabled=True, native_only=False, mode='tool'):
    worker = tmp_path / 'claude'
    worker.write_text(WORKER.replace('#!PYTHON', '#!' + sys.executable))
    worker.chmod(0o700)
    monkeypatch.setenv('PATH', str(tmp_path) + ':' + __import__('os').environ['PATH'])
    monkeypatch.setenv('BRIDGE_TEST_MODE', mode)
    monkeypatch.setenv('BRIDGE_TEST_RECORD', str(tmp_path / 'request.json'))
    monkeypatch.setenv('BRIDGE_KEY', 'synthetic')
    monkeypatch.setattr('orchestra.super_session.session_status', lambda _: ({'status': 'authenticated'}, 0))
    data = {
        'settings': {'native_claude_bridge': enabled},
        'providers': {} if native_only else {'api': {'adapter': 'anthropic', 'base_url': 'http://127.0.0.1:9',
            'api_key_env': 'BRIDGE_KEY', 'cache_domain': 'synthetic', 'billing': 'plan',
            'models': {'backup': {'capabilities': ['text', 'tool_calling']}}}},
        'execution_targets': {'official': {'agent': 'claude_code', 'gateway': 'claude-official',
            'model': 'claude-opus-5-5', 'account': {'mode': 'configured', 'ref': 'claude-code'}, 'provider': None}},
        'model_pools': {'agentos-superior': ['official']},
    }
    if not native_only:
        data['execution_targets']['backup'] = {'agent': 'claude_code', 'gateway': 'api', 'model': 'backup',
            'account': {'mode': 'configured', 'ref': 'api'}, 'provider': 'api'}
        data['model_pools']['agentos-superior'].append('backup')
    config = tmp_path / 'providers.yaml'
    config.write_text(yaml.safe_dump(data))
    app = create_app(GatewayConfig.load(config), tmp_path / 'ledger.sqlite3')
    return app


def body(stream=False):
    return {'model': 'agentos-superior', 'stream': stream, 'max_tokens': 256,
            'system': [{'type': 'text', 'text': 'Caller system rules'}],
            'messages': [{'role': 'user', 'content': 'Remember the earlier marker. Read input.txt and answer.'}],
            'tools': [{'name': 'Read', 'description': 'Caller read tool', 'input_schema': {
                'type': 'object', 'properties': {'file_path': {'type': 'string'}},
                'required': ['file_path'], 'additionalProperties': False}}]}


def client_for(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1')


def test_native_history_omits_old_tool_images_before_cli_launch(tmp_path, monkeypatch):
    async def scenario():
        app = make_app(tmp_path, monkeypatch, mode='text')
        try:
            request = body()
            old_call = {'type': 'tool_use', 'id': 'old-read', 'name': 'Read', 'input': {'file_path': 'old.png'}}
            image = {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png',
                                                 'data': 'aGVsbG8h' * 140_000}}
            old_result = {'type': 'tool_result', 'tool_use_id': old_call['id'], 'is_error': False,
                          'content': [image, {'type': 'text', 'text': 'Original caption'}]}
            new_call = {**old_call, 'id': 'current-read', 'input': {'file_path': 'current.txt'}}
            latest = [{'role': 'assistant', 'content': [new_call]},
                      {'role': 'user', 'content': [
                          {'type': 'tool_result', 'tool_use_id': new_call['id'], 'content': 'Current result'},
                          {'type': 'text', 'text': 'Continue here.'}]}]
            request['messages'] += [
                {'role': 'assistant', 'content': [
                    {'type': 'thinking', 'thinking': '', 'signature': 'old signature'}, old_call]},
                {'role': 'user', 'content': [old_result]},
                *latest,
            ]
            async with client_for(app) as client:
                response = await client.post('/v1/messages', json=request)
            assert response.status_code == 200, response.text
            sent = json.loads((tmp_path / 'request.json').read_text())['messages']
            assert sent[1]['content'] == [old_call]
            block = sent[2]['content'][0]
            assert block['tool_use_id'] == old_call['id'] and block['is_error'] is False
            assert block['content'][0]['type'] == 'text' and 'Images from earlier tool results remain in client history' in block['content'][0]['text']
            assert block['content'][1] == old_result['content'][1]
            assert sent[-2:] == latest
        finally:
            await app.state.gateway.aclose()
    asyncio.run(scenario())


def install_backup(app):
    calls = []
    async def response(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={'id': 'msg_backup', 'type': 'message', 'role': 'assistant',
            'model': 'backup', 'content': [{'type': 'text', 'text': 'Successor retains context'}],
            'stop_reason': 'end_turn', 'usage': {'input_tokens': 4, 'output_tokens': 3}})
    app.state.gateway._clients[None] = httpx.AsyncClient(transport=httpx.MockTransport(response))
    return calls


@pytest.mark.parametrize('native_only', [False, True])
def test_same_frontend_tool_round_trip(tmp_path, monkeypatch, native_only):
    async def scenario():
        app = make_app(tmp_path, monkeypatch, native_only=native_only)
        gw = app.state.gateway
        try:
            async with client_for(app) as client:
                request = body()
                first = await client.post('/v1/messages', json=request)
                assert first.status_code == 200, first.text
                assert first.headers['x-gateway-provider'] == 'claude-official'
                payload = first.json()
                assert payload['stop_reason'] == 'tool_use'
                assert payload['content'][0]['text'] == 'Preparing to read'
                call = next(b for b in payload['content'] if b['type'] == 'tool_use')
                assert call['name'] == 'Read' and call['input'] == {'file_path': 'input.txt'}
                session = next(iter(gw.native_messages.sessions.values()))
                process = session.process
                request['messages'] += [{'role': 'assistant', 'content': payload['content']},
                    {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': call['id'],
                        'content': 'Actual result executed by caller', 'is_error': False}]},
                    {'role': 'system', 'content': 'Retain the new system reminder too'}]
                last = await client.post('/v1/messages', json=request)
                assert last.status_code == 200, last.text
                assert last.json()['stop_reason'] == 'end_turn'
                text = json.dumps(last.json(), ensure_ascii=False)
                assert 'Actual result executed by caller' in text and 'Retain the new system reminder too' in text
                assert not gw.native_messages.sessions
                assert process.returncode == 0
                assert session._closed
                assert not Path(session._tmp.name).exists()
                recorded = json.loads((tmp_path / 'request.json').read_text())
                assert recorded['messages'] == body()['messages']
        finally:
            await gw.aclose()
    asyncio.run(scenario())


def test_missing_plugin_is_actionable_and_never_falls_back(tmp_path, monkeypatch):
    async def scenario():
        app = make_app(tmp_path, monkeypatch)
        import orchestra.claude_bridge as bridge
        monkeypatch.setattr(bridge, '_Base', object)
        calls = install_backup(app)
        try:
            async with client_for(app) as client:
                response = await client.post('/v1/messages', json=body())
                assert response.status_code == 503
                assert 'native_plugin_unavailable' in response.text and 'CliWeave' in response.text
                assert not calls
        finally:
            await app.state.gateway.aclose()
    asyncio.run(scenario())


def test_text_stream_is_incremental_not_result_copy(tmp_path, monkeypatch):
    async def scenario():
        app = make_app(tmp_path, monkeypatch)
        gw = app.state.gateway
        try:
            async with asyncio.timeout(10):
                result = await gw.handle('anthropic', body(True), {'x-session-id': 'one-frontend'})
                frames = []
                async for chunk in result.stream:
                    frames.append(chunk.decode() if isinstance(chunk, bytes) else chunk)
            text = ''.join(frames)
            assert 'text_delta' in text and 'Preparing ' in text and 'to read' in text
            assert 'tool_use' in text and 'Read' in text
            session = next(iter(gw.native_messages.sessions.values()))
            assert session.process.returncode is None, 'Caller has not returned the tool result; do not complete first and copy output afterward'
            await result.stream.aclose()
        finally:
            await gw.aclose()
        assert session._closed and session.process.returncode is not None
    asyncio.run(scenario())


def test_explicit_limit_before_output_continues_http_pool_with_history(tmp_path, monkeypatch):
    async def scenario():
        app = make_app(tmp_path, monkeypatch, mode='quota')
        gw = app.state.gateway
        calls = install_backup(app)
        try:
            async with client_for(app) as client:
                request = body()
                response = await client.post('/v1/messages', json=request)
                assert response.status_code == 200, response.text
                assert response.headers['x-gateway-provider'] == 'api'
                assert 'Successor retains context' in response.text
                assert calls[0]['messages'] == request['messages']
                assert calls[0]['system'] == request['system']
                assert calls[0]['tools'] == request['tools']
                assert calls[0]['model'] == 'backup'
                assert gw.native_messages.cooldowns['official'] > time.time()
                assert not gw.native_messages.sessions
                (tmp_path / 'request.json').unlink()
                second = await client.post('/v1/messages', json=request)
                assert second.status_code == 200
                assert not (tmp_path / 'request.json').exists(), 'Do not resubmit a rejected native quota request during cooldown'
                assert len(calls) == 2
        finally:
            await gw.aclose()
    asyncio.run(scenario())


def test_limit_on_next_model_round_preserves_executed_tool_history(tmp_path, monkeypatch):
    async def scenario():
        app = make_app(tmp_path, monkeypatch, mode='tool_quota')
        gw = app.state.gateway
        calls = install_backup(app)
        try:
            async with client_for(app) as client:
                request = body()
                first = await client.post('/v1/messages', json=request)
                assert first.status_code == 200 and first.json()['stop_reason'] == 'tool_use'
                call = next(b for b in first.json()['content'] if b['type'] == 'tool_use')
                original = next(iter(gw.native_messages.sessions.values()))
                request['messages'] += [{'role': 'assistant', 'content': first.json()['content']},
                    {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': call['id'],
                        'content': 'Already executed; consume the result without reexecution'}]}]
                second = await client.post('/v1/messages', json=request)
                assert second.status_code == 200, second.text
                assert second.headers['x-gateway-provider'] == 'api'
                assert calls[0]['messages'] == request['messages']
                assert len(calls) == 1 and not gw.native_messages.sessions
                assert original._closed and original.process.returncode is not None
        finally:
            await gw.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize('mode,code,status', [('auth', 'authentication_failed', 401), ('permission', 'permission_denied', 403),
                                      ('bad_json', 'native_protocol_error', 502), ('empty', 'native_output_closed', 502),
                                      ('error_overloaded', 'overloaded', 529), ('error_billing_error', 'billing_error', 402),
                                      ('error_invalid_request', 'invalid_request', 400), ('error_model_not_found', 'model_not_found', 404),
                                      ('error_server_error', 'server_error', 502)])
def test_failures_do_not_cross_targets(tmp_path, monkeypatch, mode, code, status):
    async def scenario():
        app = make_app(tmp_path, monkeypatch, mode=mode)
        gw = app.state.gateway
        calls = install_backup(app)
        try:
            async with client_for(app) as client:
                response = await client.post('/v1/messages', json=body())
                assert response.status_code == status, response.text
                assert response.json()['error']['type'] == code
                assert 'private account detail' not in response.text
                assert not calls and not gw.native_messages.sessions
        finally:
            await gw.aclose()
    asyncio.run(scenario())


def test_partial_output_limit_is_stream_error_not_replayed(tmp_path, monkeypatch):
    async def scenario():
        app = make_app(tmp_path, monkeypatch, mode='partial_quota')
        calls = install_backup(app)
        try:
            async with client_for(app) as client:
                response = await client.post('/v1/messages', json=body(True))
                assert response.status_code == 200
                assert 'Already emitted' in response.text and 'event: error' in response.text
                assert 'rate_limit' in response.text
                assert not calls
                assert not app.state.gateway.native_messages.sessions
        finally:
            await app.state.gateway.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize('mode,choice,expected', [('disconnect', {'type': 'auto'}, 'native_continuation_failed'),
                                               ('tool', {'type': 'any'}, 'native_failed')])
def test_disconnected_tool_and_forced_next_round_cannot_report_success(tmp_path, monkeypatch, mode, choice, expected):
    async def scenario():
        app = make_app(tmp_path, monkeypatch, mode=mode)
        calls = install_backup(app)
        gw = app.state.gateway
        try:
            async with client_for(app) as client:
                request = body()
                request['tool_choice'] = choice
                first = await client.post('/v1/messages', json=request)
                assert first.status_code == 200, first.text
                call = next(b for b in first.json()['content'] if b['type'] == 'tool_use')
                session = next(iter(gw.native_messages.sessions.values()))
                request['messages'] += [{'role': 'assistant', 'content': first.json()['content']},
                    {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': call['id'], 'content': 'Frontend already executed successfully'}]}]
                second = await client.post('/v1/messages', json=request)
                assert second.status_code == 502, second.text
                assert second.json()['error']['type'] == expected
                assert not calls and not gw.native_messages.sessions
                assert session._closed and session.process.returncode is not None
        finally:
            await gw.aclose()
    asyncio.run(scenario())


def test_opt_in_off_preserves_native_boundary(tmp_path, monkeypatch):
    async def scenario():
        app = make_app(tmp_path, monkeypatch, enabled=False, native_only=True)
        try:
            async with client_for(app) as client:
                response = await client.post('/v1/messages', json=body())
                assert response.status_code == 409
                assert response.json()['error']['type'] == 'native_session_required'
                assert not (tmp_path / 'request.json').exists()
        finally:
            await app.state.gateway.aclose()
    asyncio.run(scenario())


def test_existing_frontend_tool_results_import_as_completed_history(tmp_path, monkeypatch):
    async def scenario():
        app = make_app(tmp_path, monkeypatch, mode='text')
        try:
            async with client_for(app) as client:
                request = body()
                request['messages'] += [{'role': 'assistant', 'content': [{'type': 'tool_use',
                    'id': 'toolu_previous_backend', 'name': 'Read', 'input': {'file_path': 'old.txt'}}]},
                    {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'toolu_previous_backend',
                        'content': 'Old-model tool already completed; never reexecute'}]}]
                response = await client.post('/v1/messages', json=request)
                assert response.status_code == 200, response.text
                assert response.headers['x-gateway-provider'] == 'claude-official'
                assert response.json()['stop_reason'] == 'end_turn'
                recorded = json.loads((tmp_path / 'request.json').read_text())
                assert recorded['messages'] == request['messages']
                assert not app.state.gateway.native_messages.sessions
        finally:
            await app.state.gateway.aclose()
    asyncio.run(scenario())


def test_foreign_result_does_not_start_native_process(tmp_path, monkeypatch):
    async def scenario():
        app = make_app(tmp_path, monkeypatch)
        try:
            async with client_for(app) as client:
                request = body()
                request['messages'] += [{'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 'toolu_cw_foreign', 'name': 'Read', 'input': {}}]},
                    {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'toolu_cw_foreign', 'content': 'data'}]}]
                response = await client.post('/v1/messages', json=request)
                assert response.status_code == 400
                assert not (tmp_path / 'request.json').exists()
        finally:
            await app.state.gateway.aclose()
    asyncio.run(scenario())
