"""CliWeave 多后端开关与真实 stdio 子进程集成；不使用真实账号或额度。"""
import asyncio
import json
import os
import sys
from types import SimpleNamespace

import httpx
import pytest
import yaml

from orchestra.app import create_app
from orchestra.claude_bridge import bridges
from orchestra.config import ConfigError, GatewayConfig

WORKER = r'''
import json,sys

def send(value): print(json.dumps(value), flush=True)
def reply(i, value): send({'id':i,'jsonrpc':'2.0','result':value})
def done():
 send({'method':'item/agentMessage/delta','params':{'delta':'外部结果已收到'}})
 send({'method':'turn/completed','params':{'turn':{'status':'completed'}}})
for line in sys.stdin:
 row=json.loads(line); method=row.get('method'); i=row.get('id'); p=row.get('params',{})
 if method=='initialize': reply(i,{})
 elif method=='account/read': reply(i,{'account':{'type':'chatgpt'},'requiresOpenaiAuth':True})
 elif method=='config/read': reply(i,{'config':{'mcp_servers':{}}})
 elif method=='thread/start':
  assert p['ephemeral'] and p['sandbox']=='workspace-write' and p['approvalPolicy']=='never'
  assert p['environments'] == [] and p['dynamicTools'][0]['type'] == 'function'
  assert p['dynamicTools'][0]['name']=='t0'
  reply(i,{'thread':{'id':'fixture-thread'},'model':'served-fixture'})
 elif method=='turn/start':
  reply(i,{'turn':{'id':'fixture-turn'}})
  send({'id':'fixture-call','method':'item/tool/call','params':{'tool':'t0','arguments':{'path':'fixture'}}})
 elif i=='fixture-call':
  assert row['result']['success'] is True
  assert '外部结果' in row['result']['contentItems'][0]['text']
  done()
'''


def configuration(tmp_path, flag=True):
    data = {'settings': {'native_cliweave_bridge': flag}, 'providers': {},
            'execution_targets': {'codex': {'agent': 'codex', 'gateway': 'codex-official',
                'model': 'fixture', 'account': {'mode': 'configured', 'ref': 'codex'}, 'provider': None}},
            'model_pools': {'agentos-superior': ['codex']}}
    path = tmp_path / 'config.yaml'
    path.write_text(yaml.safe_dump(data))
    return GatewayConfig.load(path)


def test_switch_is_opt_in_and_keeps_seatmux_ownership(tmp_path):
    cfg = configuration(tmp_path)
    assert cfg.uses_native_backend('agentos-superior')
    assert bridges(cfg, SimpleNamespace(channel='codex-official'))
    assert bridges(cfg, SimpleNamespace(channel='claude-official'))
    assert not bridges(cfg, SimpleNamespace(channel='seatmux'))
    assert not bridges(cfg, SimpleNamespace(channel='agy'))
    cfg.settings = {'native_claude_bridge': True}
    assert bridges(cfg, SimpleNamespace(channel='claude-official'))
    assert not bridges(cfg, SimpleNamespace(channel='codex-official'))
    assert not configuration(tmp_path, False).uses_native_backend('agentos-superior')
    with pytest.raises(ConfigError, match='native_cliweave_bridge'):
        configuration(tmp_path, 'yes')


def test_codex_host_injection_tool_roundtrip_and_provider_identity(tmp_path, monkeypatch):
    from cliweave.codex_session import CodexSession
    script = tmp_path / 'worker.py'
    script.write_text(WORKER)
    prepared = []
    class Session(CodexSession):
        def command(self, *args):
            assert args == ('app-server', '--listen', 'stdio://')
            restrictions = dict(option.split('=', 1) for option in self.overrides)
            for key in ('features.shell_tool', 'features.unified_exec', 'features.apply_patch_freeform',
                        'features.multi_agent', 'sandbox_workspace_write.network_access'):
                assert restrictions[key] == 'false'
            assert restrictions['sandbox_workspace_write.writable_roots'] == '[]'
            return [sys.executable, str(script)]
    def prepare(channel, cwd, model):
        prepared.append((channel, model))
        return Session(channel, cwd, model, sys.executable, dict(os.environ))
    monkeypatch.setattr('orchestra.codex_session.prepare_codex_session', prepare)
    async def scenario():
        app = create_app(configuration(tmp_path), tmp_path / 'ledger.sqlite3')
        gateway = app.state.gateway
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1') as client:
                body = {'model':'agentos-superior', 'max_tokens':64,
                        'messages':[{'role':'user','content':'执行声明的工具'}],
                        'tools':[{'name':'Read','input_schema':{'type':'object','properties':{'path':{'type':'string'}},'required':['path']}}]}
                first = await client.post('/v1/messages', json=body)
                assert first.status_code == 200, first.text
                assert first.headers['x-gateway-provider'] == 'codex-official'
                assert first.json()['stop_reason'] == 'tool_use'
                session = next(iter(gateway.native_messages.sessions.values()))
                pid = session.process.pid
                content = first.json()['content']
                call = next(b for b in content if b['type'] == 'tool_use')
                body['messages'] += [{'role':'assistant','content':content},
                                     {'role':'user','content':[{'type':'tool_result','tool_use_id':call['id'],'content':'外部结果'}]}]
                last = await client.post('/v1/messages', json=body)
                assert last.status_code == 200, last.text
                assert last.headers['x-gateway-provider'] == 'codex-official'
                assert last.json()['stop_reason'] == 'end_turn'
                assert '外部结果已收到' in json.dumps(last.json(), ensure_ascii=False)
                assert session.process.pid == pid and session.process.returncode is not None
                assert not gateway.native_messages.sessions
                assert prepared == [('codex-official', 'fixture')]
        finally:
            await gateway.aclose()
    asyncio.run(scenario())
