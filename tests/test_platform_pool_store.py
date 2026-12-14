"""Real platform HTTP -> Gateway HTTP -> single candidate store, using temporary files."""
import threading
from socket import socket

import pytest
from fastapi.testclient import TestClient

from praxismesh.server import create_app


@pytest.mark.parametrize('legacy_super', [False, True])
def test_platform_pool_edit_persists_only_real_gateway_candidate(tmp_path, monkeypatch, legacy_super):
    # Explicitly install the platform for cross-repository tests; never import user runtime-root configuration.
    yaml = pytest.importorskip('yaml')
    import uvicorn
    from orchestra.app import create_app as gateway_app

    from orchestra.config import GatewayConfig

    target = {'agent': 'claude_code', 'gateway': 'cpa', 'provider': 'fixture',
              'account': {'mode': 'configured', 'ref': 'fixture'}}
    source = tmp_path / 'source.yaml'
    candidate = tmp_path / 'candidate.yaml'
    config = {
        'settings': {'env_file': str(tmp_path / 'absent.env')},
        'providers': {'fixture': {'adapter': 'anthropic', 'base_url': 'http://127.0.0.1:9',
                                 'api_key_env': 'PRAXISMESH_TEST_NO_KEY', 'cache_domain': 'fixture',
                                 'models': {'first-model': {}, 'second-model': {}}}},
        'execution_targets': {'first': target | {'model': 'first-model'},
                              'second': target | {'model': 'second-model'}},
        'model_pools': {'agentos-superior': ['first'], 'agentos-subordinate': ['first', 'second']},
    }
    if legacy_super:
        del config['model_pools']['agentos-superior']
        config['model_aliases'] = {'agentos-superior': ['fixture/first-model', 'fixture/second-model']}
    (tmp_path / 'absent.env').write_text('', encoding='utf-8')
    source.write_text(yaml.safe_dump(config), encoding='utf-8')
    original = source.read_bytes()
    cfg = GatewayConfig.load(source)
    gateway = gateway_app(cfg, str(tmp_path / 'ledger.sqlite3'), model_candidate_path=candidate)
    listener = socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(16)  # Queue the first startup connection instead of racing asynchronous startup.
    port = listener.getsockname()[1]
    # No quota polling/background tasks/model requests; consume actual HTTP handlers and persistence producer.
    server = uvicorn.Server(uvicorn.Config(gateway, log_level='critical', lifespan='off'))
    worker = threading.Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)
    worker.start()
    try:
        platform = create_app(tmp_path / 'platform', token='fixture-token', gateway_url=f'http://127.0.0.1:{port}')
        with TestClient(platform, base_url='http://127.0.0.1:8766', headers={'Authorization': 'Bearer fixture-token'}) as client:
            before = client.get('/api/gateway/pools')
            assert before.status_code == 200, before.text
            assert not candidate.exists()  # Reading must not silently create a candidate.
            revision = before.json()['revision']
            response = client.put('/api/gateway/pools', json={
                'pool': 'sub', 'targets': ['second', 'first'], 'revision': revision,
            })
            assert response.status_code == 200, response.text
            result = response.json()
            assert result['saved'] is True and result['published'] is False
            assert result['pools'][1]['candidate'] == ['second', 'first']
            assert result['pools'][1]['running'] == ['first', 'second']
            assert candidate.exists()
            assert GatewayConfig.load(candidate).model_pools['agentos-subordinate'] == ('second', 'first')
            assert source.read_bytes() == original
            assert cfg.model_pools['agentos-subordinate'] == ('first', 'second')
            saved = candidate.read_bytes()
            conflict = client.put('/api/gateway/pools', json={
                'pool': 'sub', 'targets': ['first'], 'revision': revision,
            })
            assert conflict.status_code == 409
            assert candidate.read_bytes() == saved
            if legacy_super:
                super_pool = result['pools'][0]
                assert super_pool['target_format'] == 'provider_models'
                legacy_id = super_pool['candidate'][1]
                rejected = client.put('/api/gateway/pools', json={
                    'pool': 'sub', 'targets': [legacy_id], 'revision': result['revision'],
                })
                assert rejected.status_code == 422
                assert candidate.read_bytes() == saved
                response = client.put('/api/gateway/pools', json={
                    'pool': 'super', 'targets': [legacy_id], 'revision': result['revision'],
                })
                assert response.status_code == 200, response.text
                loaded = GatewayConfig.load(candidate)
                assert loaded.aliases['agentos-superior'].targets == (('fixture', 'second-model'),)
                assert 'agentos-superior' not in loaded.model_pools
                assert cfg.aliases['agentos-superior'].targets == (('fixture', 'first-model'), ('fixture', 'second-model'))
                assert source.read_bytes() == original
    finally:
        server.should_exit = True
        worker.join(timeout=5)
        listener.close()
        assert not worker.is_alive()
