"""Optional SeatMux adapter: registration/enablement never manages external services; preserve existing wiring."""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
import yaml
from orchestra import cli, sub_pool
from orchestra.app import create_app
from orchestra.backend_plugins import (
    backend_catalog,
    parse_backend_plugins,
    seatmux_enabled,
)
from orchestra.config import GatewayConfig
from orchestra.external_sub import MODEL
from orchestra.targets import ExecutionTarget
from test_official_channels import config_file


@pytest.mark.parametrize('raw', [{'other': {'enabled': True}}, {'seatmux': True},
    {'seatmux': {'enabled': 'yes'}}, {'seatmux': {'enabled': True, 'grant': '*'}}])
def test_backend_registration_rejects_unknown_code_or_permission_fields(raw):
    with pytest.raises(ValueError):
        parse_backend_plugins(raw)


def test_optional_catalog_without_external_installation_is_usable(monkeypatch, capsys):
    monkeypatch.setattr('orchestra.backend_plugins.shutil.which', lambda _: None)
    row = backend_catalog(None)[0]
    assert row['optional'] is True and row['available'] is False
    assert row['authentication_owner'] == 'seatmux' and row['manages_external_service'] is False
    assert cli.main(['backends']) == 0
    assert json.loads(capsys.readouterr().out)['backends'][0]['configured'] is False


def test_disabled_seatmux_is_skipped_without_contacting_accounts_or_spawning(tmp_path, monkeypatch):
    target = ExecutionTarget('agy', 'agy', 'seatmux', MODEL, 'auto', 'antigravity', None, ('native_task',), None)
    cfg = SimpleNamespace(external_sub=None, model_pools={sub_pool.POOL: ('agy',)},
                          execution_targets={'agy': target}, backend_plugins={'seatmux': False})
    monkeypatch.setattr(sub_pool, 'run_target', lambda *a, **k: pytest.fail('disabled backend must not execute'))
    result, code, _ = sub_pool.run_pool(cfg, 'synthetic', str(tmp_path), 10)
    assert code != 0 and result['selection']['skipped'] == [{'target_id': 'agy', 'reason': 'backend_plugin_disabled'}]
    assert not seatmux_enabled(cfg)


def test_plugin_state_is_validated_and_candidate_changes_do_not_enable_live_backend(tmp_path):
    source = config_file(tmp_path)
    raw = yaml.safe_load(source.read_text())
    raw['external_sub'] = {'executable': '/synthetic/seatmux', 'home': '/synthetic/seatmux-home', 'model': MODEL, 'timeout': 60}
    raw['backend_plugins'] = {'seatmux': {'enabled': False}}
    source.write_text(yaml.safe_dump(raw))
    original = source.read_bytes()
    async def scenario():
        cfg = GatewayConfig.load(source)
        app = create_app(cfg, tmp_path / 'ledger.db', model_candidate_path=tmp_path / 'candidate.yaml')
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1') as client:
                state = (await client.get('/admin/backends')).json()
                assert state['backends'][0]['enabled'] is False
                config = (await client.get('/admin/model-config')).json()
                response = await client.put('/admin/model-config/backend-plugins', json={
                    'plugin': 'seatmux', 'enabled': True, 'revision': config['revision']},
                    headers={'Origin': 'http://127.0.0.1'})
                assert response.status_code == 200, response.text
                assert response.json()['published'] is False
                assert response.json()['candidate']['backend_plugins']['seatmux']['enabled'] is True
                assert not seatmux_enabled(cfg) and source.read_bytes() == original
                stale = await client.put('/admin/model-config/backend-plugins', json={
                    'plugin': 'seatmux', 'enabled': False, 'revision': config['revision']},
                    headers={'Origin': 'http://127.0.0.1'})
                assert stale.status_code == 409
                policy = (await client.get('/admin/execution-policy')).json()
                assert policy['policy']['host_bypass_enforced'] is False
        finally:
            await app.state.official_auth.close()
            await app.state.codex_auth.close()
            app.state.gateway.events.close()
            await app.state.gateway.aclose()
    asyncio.run(scenario())
