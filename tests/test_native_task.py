"""Gateway-free native tasks: actual synthetic children, no official models or real authentication reads."""
import io
import json

import pytest
from test_sub_executor import fake_cli

from orchestra import cli
from orchestra.native_task import prepare_native_task


def invoke(tmp_path, monkeypatch, args=(), prompt='synthetic task'):
    monkeypatch.setattr('sys.stdin', io.StringIO(prompt))
    monkeypatch.setattr(cli, '_load', lambda _: pytest.fail('native tasks must not load Gateway YAML'))
    return cli.main(['task', '--channel', 'claude-native', '--cwd', str(tmp_path), *args])


def test_native_default_uses_existing_connection_model_permissions_and_real_terminal(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('CLAUDECODE', '1')
    monkeypatch.setenv('ANTHROPIC_MODEL', 'configured-native-default')
    monkeypatch.setenv('ANTHROPIC_BASE_URL', 'https://configured.invalid')
    monkeypatch.setenv('CLAUDE_CODE_SUBAGENT_MODEL_FORCE', '1')
    fake_cli(tmp_path, monkeypatch, '''import json,os,sys
assert '--model' not in sys.argv and '--settings' not in sys.argv
assert '--print' in sys.argv and '--no-session-persistence' in sys.argv
assert os.environ['CLAUDECODE']=='1'
assert os.environ['CLAUDE_CODE_SUBAGENT_MODEL_FORCE']=='1'
assert os.environ['ANTHROPIC_MODEL']=='configured-native-default'
assert os.environ['ANTHROPIC_BASE_URL']=='https://configured.invalid'
assert not any('skip-permissions' in arg or 'permission-mode' in arg or 'allowedTools' in arg for arg in sys.argv)
assert sys.stdin.read()=='synthetic task'
print(json.dumps({'result':'synthetic response','subtype':'success','is_error':False,'permission_denials':[],'usage':{'input_tokens':7}}))
''')
    assert invoke(tmp_path, monkeypatch) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['status'] == 'success' and result['response'] == 'synthetic response'
    assert result['source'] == 'explicit_native_request' and result['target_id'] is None and result['pool'] is None
    assert result['model'] is None and result['requested_model'] is None and result['model_selection'] == 'native_default'
    assert result['served_model'] is None and result['selected_account'] is None
    assert result['authentication_verified'] is False and result['generation_verified'] is False
    assert result['task_completion_verified'] is False and result['automatic_replay'] is False
    assert result['native_exit_code'] == 0 and result['execution_method'] == 'headless_cli'
    assert result['usage'] == {'input_tokens': 7}


def test_explicit_native_model_and_permission_denial_preserve_single_attempt(tmp_path, monkeypatch, capsys):
    fake_cli(tmp_path, monkeypatch, '''import json,pathlib,sys
assert sys.argv[sys.argv.index('--model')+1]=='native-test-model'
marker=pathlib.Path('attempts'); marker.write_text(marker.read_text()+'x' if marker.exists() else 'x')
print(json.dumps({'result':'could not write','subtype':'success','is_error':False,'permission_denials':[{'tool_name':'Write'}]}))
''')
    assert invoke(tmp_path, monkeypatch, ['--model', 'native-test-model']) == 1
    result = json.loads(capsys.readouterr().out)
    assert result['error']['code'] == 'permission_denied'
    assert result['requested_model'] == 'native-test-model' and result['model_selection'] == 'explicit'
    assert result['permission_denials'] == [{'tool_name': 'Write'}]
    assert (tmp_path / 'attempts').read_text() == 'x'


def test_plan_never_reads_task_or_authenticates_and_does_not_require_config(tmp_path, monkeypatch, capsys):
    fake_cli(tmp_path, monkeypatch, 'raise RuntimeError("must not execute")\n')
    class NoRead:
        def read(self, *args):
            pytest.fail('plan must not consume task input')
    monkeypatch.setattr('sys.stdin', NoRead())
    monkeypatch.setattr('subprocess.Popen', lambda *a, **k: pytest.fail('plan must not query authentication'))
    assert cli.main(['task', '--channel', 'claude-official', '--cwd', str(tmp_path), '--plan']) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['status'] == 'planned' and result['executed'] is False
    assert result['requested_model'] == 'claude-opus-5-5' and result['model_selection'] == 'channel_default'
    assert result['authentication_verified'] is False and result['task_completion_verified'] is False


@pytest.mark.parametrize('args', [['--timeout', '0'], ['--timeout', 'nan'], ['--timeout', '3601'],
                                 ['--model=--bad'], ['--model', 'model with spaces'], ['--model=']])
def test_invalid_request_rejected_before_stdin_or_process(tmp_path, monkeypatch, capsys, args):
    class NoRead:
        def read(self, *args):
            pytest.fail('invalid request must not consume input')
    monkeypatch.setattr('sys.stdin', NoRead())
    monkeypatch.setattr('subprocess.Popen', lambda *a, **k: pytest.fail('must not execute'))
    fake_cli(tmp_path, monkeypatch, '')
    assert cli.main(['task', '--channel', 'claude-native', '--cwd', str(tmp_path), *args]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result['executed'] is False and result['error']['code'] == 'native_task_preflight_failed'


def test_policy_denied_before_cli_discovery_or_task_read(tmp_path, monkeypatch, capsys):
    policy = tmp_path / 'policy.yaml'
    policy.write_text('allowed_channels: [claude-official]\nmax_task_seconds: 10\n')
    monkeypatch.setattr('orchestra.super_session.shutil.which', lambda _: pytest.fail('policy must be checked first'))
    assert invoke(tmp_path, monkeypatch, ['--policy', str(policy)]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result['executed'] is False and 'Execution policy forbids channel claude-native' in result['error']['message']


@pytest.mark.parametrize('prompt', ['', ' ', 'é' * (1024 * 1024 + 1), 'x' * (2 * 1024 * 1024 + 20)])
def test_invalid_prompt_rejected_without_native_auth_or_execution(tmp_path, monkeypatch, capsys, prompt):
    fake_cli(tmp_path, monkeypatch, '')
    monkeypatch.setattr('subprocess.Popen', lambda *a, **k: pytest.fail('invalid prompt must not execute'))
    assert invoke(tmp_path, monkeypatch, prompt=prompt) == 2
    assert json.loads(capsys.readouterr().out)['error']['code'] == 'invalid_prompt'


def test_official_task_checks_native_auth_and_keeps_failure_without_fallback(tmp_path, monkeypatch, capsys):
    fake_cli(tmp_path, monkeypatch, '''import json,pathlib,sys
assert 'auth' in sys.argv and 'status' in sys.argv and '--print' not in sys.argv
pathlib.Path('auth-check').write_text('only check')
print(json.dumps({'loggedIn':False,'authMethod':'api_key'}))
''')
    monkeypatch.setattr('sys.stdin', io.StringIO('synthetic task'))
    assert cli.main(['task', '--channel', 'claude-official', '--cwd', str(tmp_path)]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result['error']['code'] == 'official_login_required' and result['automatic_replay'] is False
    assert (tmp_path / 'auth-check').read_text() == 'only check'


def test_official_task_binds_official_endpoint_without_permission_changes(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('ANTHROPIC_BASE_URL', 'https://other.invalid')
    monkeypatch.setenv('CLAUDECODE', '1')
    fake_cli(tmp_path, monkeypatch, '''import json,os,sys
assert os.environ['ANTHROPIC_BASE_URL']=='https://api.anthropic.com'
assert os.environ['CLAUDECODE']=='1'
if 'auth' in sys.argv:
 print(json.dumps({'loggedIn':True,'authMethod':'claude.ai'}))
else:
 assert sys.argv[sys.argv.index('--model')+1]=='claude-opus-5-5'
 assert '--no-session-persistence' in sys.argv
 assert 'permission-mode' not in ' '.join(sys.argv) and 'skip-permissions' not in ' '.join(sys.argv)
 print(json.dumps({'result':'synthetic official response','subtype':'success','is_error':False,'permission_denials':[]}))
''')
    monkeypatch.setattr('sys.stdin', io.StringIO('synthetic task'))
    assert cli.main(['task', '--channel', 'claude-official', '--cwd', str(tmp_path)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['channel'] == 'claude-official' and result['model_selection'] == 'channel_default'
    assert result['served_model'] is None and result['task_completion_verified'] is False


def test_native_task_timeout_uses_existing_cleanup_and_does_not_replay(tmp_path, monkeypatch, capsys):
    fake_cli(tmp_path, monkeypatch, 'import time\ntime.sleep(60)\n')
    assert invoke(tmp_path, monkeypatch, ['--timeout', '1']) == 124
    result = json.loads(capsys.readouterr().out)
    assert result['error']['code'] == 'timeout' and result['native_exit_code'] == -15
    assert result['automatic_replay'] is False


@pytest.mark.parametrize('channel', ['codex-native', 'codex-official', 'codex-gateway', 'gateway', 'seatmux'])
def test_unsupported_task_channel_never_falls_back(tmp_path, monkeypatch, channel):
    monkeypatch.setattr('subprocess.Popen', lambda *a, **k: pytest.fail('must not execute'))
    with pytest.raises(ValueError, match='Codex Sub'):
        prepare_native_task(channel, str(tmp_path))
