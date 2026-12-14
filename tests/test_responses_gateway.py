"""Same-protocol Responses uses synthetic HTTP upstreams without accounts, production or real models."""
import asyncio
import json
from dataclasses import replace

import httpx
import pytest
import yaml

from orchestra.app import create_app
from orchestra.config import GatewayConfig
from orchestra.core.candidates import outbound_for
from orchestra.core.sessions import derive
from orchestra.providers.responses import (
    ResponsesAdapter,
    ResponsesStreamState,
    response_usage,
    validate_request,
)
from orchestra.types import ProviderSpec


def config(tmp_path, *, adapter='responses', protocols=None):
    raw = {'settings': {'env_file': None}, 'providers': {'api': {
        'adapter': adapter, 'base_url': 'https://upstream.invalid', 'api_key_env': 'SYNTHETIC_RESPONSES_KEY',
        'cache_domain': 'synthetic', 'billing': 'plan', 'protocols': protocols or {},
        'windows': [{'name': 'w', 'seconds': 3600, 'limit': 1000000, 'mode': 'rolling'}],
        'models': {'test-model': {'context': 200000, 'capabilities': ['tool_calling', 'reasoning', 'vision']}},
    }}, 'model_aliases': {'test': ['api/test-model']}}
    path = tmp_path / 'config.yaml'
    path.write_text(yaml.safe_dump(raw))
    return GatewayConfig.load(path)


def response(status='completed'):
    return {'id': 'resp_synthetic', 'object': 'response', 'status': status, 'error': None,
            'model': 'test-model', 'output': [{'type': 'function_call', 'call_id': 'call_test',
                'name': 'read_file', 'arguments': '{"path":"a"}'}],
            'usage': {'input_tokens': 20, 'output_tokens': 4, 'input_tokens_details': {'cached_tokens': 8}}}


def frame(kind, **fields):
    return ('event: ' + kind + '\ndata: ' + json.dumps({'type': kind, **fields}, ensure_ascii=False) + '\n\n').encode()


def test_adapter_preserves_tools_reasoning_and_uses_responses_path():
    spec = ProviderSpec('api', 'responses', 'https://upstream.invalid', 'KEY', 'cache')
    adapter = ResponsesAdapter(spec, 'synthetic-key')
    body = {'model': 'alias', 'input': [{'type': 'reasoning', 'encrypted_content': 'opaque'},
        {'type': 'function_call_output', 'call_id': 'a', 'output': 'Result'}], 'store': False,
        'tools': [{'type': 'function', 'name': 'read_file', 'parameters': {'type': 'object'}}]}
    call = adapter.prepare(body, 'test-model', True, query='feature=test')
    assert call.url == 'https://upstream.invalid/v1/responses?feature=test'
    assert json.loads(call.body) == {**body, 'model': 'test-model', 'stream': True}
    assert call.headers['authorization'] == 'Bearer synthetic-key'
    assert 'stream_options' not in json.loads(call.body)
    assert response_usage(response()).input_tokens == 12
    assert response_usage(response()).cache_read_tokens == 8
    collector = adapter.stream_usage_collector()
    collector.add(json.dumps({'type': 'response.completed', 'response': response()}))
    assert collector.usage == response_usage(response())
    bad = response(); bad['usage']['input_tokens'] = True
    collector.add(json.dumps({'type': 'response.completed', 'response': bad}))
    assert collector.usage is None
    assert outbound_for(replace(spec, translate=True), 'anthropic') is None
    assert outbound_for(replace(spec, adapter='openai', translate=True), 'responses') is None


@pytest.mark.parametrize('patch', [{'store': True}, {'store': None}, {'previous_response_id': 'resp_x'},
    {'conversation': 'conv_x'}, {'background': True}, {'background': 0}, {'stream': 'true'},
    {'max_output_tokens': True}, {'input': {}}, {'model': ['invalid']}])
def test_stateless_contract_rejects_unsupported_state(patch):
    with pytest.raises((TypeError, ValueError)):
        validate_request({'model': 'test', 'input': 'hello', 'store': False, **patch})


def test_response_session_identity_tracks_full_first_turn():
    body = {'input': [{'role': 'user', 'content': [{'type': 'input_text', 'text': 'hello'}]}], 'instructions': 'policy'}
    first = derive(body, 'responses')
    assert derive({**body, 'input': body['input'] + [{'role': 'assistant', 'content': 'reply'}]}, 'responses') == first
    assert derive({**body, 'instructions': 'other'}, 'responses') != first
    assert derive(body, 'responses', {'X-Session-ID': 'explicit'}) == 'explicit'
    assert derive({'input': 'different'}, 'responses') != derive({'input': 'hello'}, 'responses')


@pytest.mark.parametrize('kind', ['response.completed', 'response.incomplete'])
def test_response_stream_requires_matching_explicit_terminal(kind):
    state = ResponsesStreamState()
    assert state.observe(json.dumps({'type': kind, 'response': response(kind.split('.')[1])})) is None
    assert state.terminal
    assert state.observe(json.dumps({'type': 'response.output_text.delta', 'delta': 'late'})).kind == 'error'
    assert ResponsesStreamState().observe('[DONE]').kind == 'error'
    assert ResponsesStreamState().observe(json.dumps({'type': 'response.failed', 'response': response('failed')})).kind == 'error'


@pytest.mark.parametrize('adapter,protocols', [('responses', None), ('openai', {'responses': 'https://other.invalid'})])
def test_responses_http_ingress_uses_existing_router_and_keeps_native_body(tmp_path, monkeypatch, adapter, protocols):
    monkeypatch.setenv('SYNTHETIC_RESPONSES_KEY', 'synthetic-key')
    cfg = config(tmp_path, adapter=adapter, protocols=protocols)
    calls = []
    def upstream(request):
        calls.append(request)
        return httpx.Response(200, json=response())
    async def check():
        app = create_app(cfg, tmp_path / 'ledger.db')
        gw = app.state.gateway
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as native:
            async def client_for(_): return native
            monkeypatch.setattr(gw, '_client_for', client_for)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://127.0.0.1') as client:
                body = {'model': 'test', 'input': [{'role': 'user', 'content': 'hello'},
                    {'type': 'function_call_output', 'call_id': 'a', 'output': 'safe'}], 'store': False}
                reply = await client.post('/v1/responses?test=1', json=body, headers={'authorization': 'Bearer client-not-upstream'})
                assert reply.status_code == 200, reply.text
                assert reply.json() == response()
                assert reply.headers['x-gateway-provider'] == 'api'
                assert len(calls) == 1
                sent = json.loads(calls[0].content)
                assert sent == {**body, 'model': 'test-model', 'stream': False}
                assert calls[0].headers['authorization'] == 'Bearer synthetic-key'
                expected = 'other.invalid' if protocols else 'upstream.invalid'
                assert str(calls[0].url) == f'https://{expected}/v1/responses?test=1'
                rejected = await client.post('/v1/responses', json={**body, 'store': True})
                assert rejected.status_code == 400 and len(calls) == 1
                assert rejected.json()['error']['code'] == 'invalid_request'
        await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize('terminal', ['completed', 'incomplete', 'failed', 'missing', 'malformed'])
def test_responses_stream_preserves_bytes_and_never_accepts_missing_terminal(tmp_path, monkeypatch, terminal):
    monkeypatch.setenv('SYNTHETIC_RESPONSES_KEY', 'synthetic-key')
    cfg = config(tmp_path)
    chunks = [frame('response.created', response={'id': 'resp_synthetic', 'status': 'in_progress'}),
              frame('response.output_text.delta', delta='Test text')]
    if terminal not in {'missing', 'malformed'}:
        chunks.append(frame('response.' + terminal, response=response(terminal)))
    elif terminal == 'malformed': chunks.append(b'data: invalid\n\n')
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for chunk in chunks:
                # Split across UTF-8 and SSE boundaries; retain the multibyte fixture above.
                yield chunk[:11]; yield chunk[11:]
    calls = []
    def upstream(request):
        calls.append(request)
        return httpx.Response(200, stream=Stream())
    async def check():
        from orchestra.engine import Gateway
        gw = Gateway(cfg, tmp_path / 'ledger.db')
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as native:
            async def client_for(_): return native
            monkeypatch.setattr(gw, '_client_for', client_for)
            result = await gw.handle('responses', {'model': 'test', 'input': 'hello', 'store': False, 'stream': True})
            received = []
            async def consume():
                async for chunk in result.stream: received.append(chunk)
            if terminal in {'completed', 'incomplete'}:
                await consume()
                assert b''.join(received) == b''.join(chunks)
            else:
                with pytest.raises(RuntimeError): await consume()
            assert len(calls) == 1
            assert gw.ledger.stats()['open_reservations'] == 0
        await gw.aclose()
    asyncio.run(check())


@pytest.mark.parametrize('stream', [False, True])
def test_failed_response_is_not_replayed_and_keeps_observed_usage(tmp_path, monkeypatch, stream):
    monkeypatch.setenv('SYNTHETIC_RESPONSES_KEY', 'synthetic-key')
    calls = []
    def upstream(request):
        calls.append(request)
        if stream:
            return httpx.Response(200, content=frame('response.failed', response=response('failed')))
        return httpx.Response(200, json=response('failed'))
    async def check():
        from orchestra.engine import Gateway, GatewayError
        gw = Gateway(config(tmp_path), tmp_path / 'ledger.db')
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as native:
            async def client_for(_): return native
            monkeypatch.setattr(gw, '_client_for', client_for)
            with pytest.raises(GatewayError) as error:
                await gw.handle('responses', {'model': 'test', 'input': 'hello', 'store': False, 'stream': stream})
            assert error.value.status == 502 and len(calls) == 1
            assert gw.ledger.stats()['open_reservations'] == 0
            assert gw.ledger.stats()['charges'] == 1
        await gw.aclose()
    asyncio.run(check())
