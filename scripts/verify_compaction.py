"""用官方 CLI 的真实自动压缩请求验证快照隔离；只连接本机合成后端。"""
from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import uvicorn
import yaml

from orchestra.app import create_app
from orchestra.config import GatewayConfig
from orchestra.super_session import prepare_session

WORKER = r'''
import json, sys
from pathlib import Path
root = Path(__file__).parent
command = json.loads(sys.stdin.readline())
history = json.loads(command['prompt'].split('\n', 1)[1])
def emit(event): print(json.dumps(event), flush=True)
emit({'type': 'ready', 'account': 'synthetic-account', 'auth_method': 'oauth-personal'})
if not command['tools']:
    assert history['tool_choice'] == {'type': 'none'}
    (root / 'summary-started').touch()
    emit({'type': 'text', 'text': '<summary>synthetic compaction summary</summary>'})
elif 'synthetic compaction summary' in str(history):
    emit({'type': 'text', 'text': 'main answer after compaction'})
else:
    assert not (root / 'tool-issued').exists(), '不得重放已执行工具'
    (root / 'tool-issued').touch()
    # 只为合成测试制造上下文压力，不是实际模型用量或费用。
    emit({'type': 'usage', 'usage': {'input_tokens': 950000, 'output_tokens': 10}})
    emit({'type': 'tool', 'id': 'toolu_compact_probe', 'name': 'Read',
          'input': {'file_path': str(root / 'input.txt')}})
    result = json.loads(sys.stdin.readline())
    assert result['id'] == 'toolu_compact_probe'
    assert not result.get('is_error') and 'synthetic fixture' in str(result)
    (root / 'main-resumed').touch()
    emit({'type': 'text', 'text': 'unexpected main continuation'})
emit({'type': 'done', 'status': 'success', 'protocol': 'acp', 'auth_method': 'oauth-personal',
      'stop_reason': 'end_turn', 'process_cleanup': 'exited', 'native_exit_code': 0,
      'usage': {'input_tokens': 10, 'output_tokens': 10}})
'''


def run_probe(root: Path) -> dict:
    (root / "input.txt").write_text("synthetic fixture\n")
    worker = root / "synthetic-native"
    worker.write_text("#!" + sys.executable + "\n" + WORKER)
    worker.chmod(0o700)
    (root / "missing.env").touch()
    config = root / "providers.yaml"
    config.write_text(yaml.safe_dump({
        "settings": {"env_file": str(root / "missing.env")}, "providers": {},
        "external_sub": {"executable": str(worker), "home": str(root / "state"),
                         "model": "gemini-4-hydrogen-medium", "timeout": 90},
        "execution_targets": {"synthetic": {"agent": "agy", "gateway": "seatmux",
            "model": "gemini-4-hydrogen-medium", "account": {"mode": "auto", "ref": "antigravity"},
            "provider": None}}, "model_pools": {"agentos-superior": ["synthetic"]},
    }))
    app = create_app(GatewayConfig.load(config), root / "ledger.sqlite3")
    native = app.state.gateway.native_messages
    handle = native.handle
    snapshots = []

    async def inspect(protocol, body, *args, **kwargs):
        last = next((m for m in reversed(body["messages"]) if m["role"] != "system"), {})
        is_compact = "Your task is to create a detailed summary" in str(last.get("content"))
        if not is_compact:
            return await handle(protocol, body, *args, **kwargs)
        (root / "compaction-request.json").write_text(json.dumps(body, ensure_ascii=False))
        before = dict(native.sessions)
        assert len(before) == 1, "压缩前必须有待处理的主会话"
        main = next(iter(before.values()))
        pending, process, timer = set(main.pending), main.process, main.timer
        assert pending == {"toolu_compact_probe"} and process.returncode is None
        result = await handle(protocol, body, *args, **kwargs)
        # SSE 会话完成后才检查快照释放与主会话状态。
        upstream = result.stream

        async def stream():
            try:
                async for chunk in upstream:
                    yield chunk
            finally:
                await upstream.aclose()
            assert native.sessions == before
            assert main.pending == pending and main.process is process and main.timer is timer
            assert process.returncode is None and not main.lock.locked()
            snapshots.append(True)
        result.stream = stream()
        return result

    native.handle = inspect
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    process = None
    try:
        session = prepare_session("gateway", str(root), gateway_url=f"http://127.0.0.1:{listener.getsockname()[1]}")
        command = session.command(
            "-p", "Read input.txt and answer.", "--output-format", "stream-json", "--verbose",
            "--no-session-persistence", "--model", "agentos-superior", "--tools", "Read",
            "--allowedTools", "Read", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        )
        with (root / "frontend.jsonl").open("w") as stdout, (root / "frontend.stderr").open("w") as stderr:
            process = subprocess.Popen(command, cwd=root, env={**session.environment,
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "1"},
                stdout=stdout, stderr=stderr, start_new_session=True)
            process.wait(timeout=75)
        events = [json.loads(line) for line in (root / "frontend.jsonl").read_text().splitlines()]
        results = [event for event in events if event.get("type") == "result"]
        if (process.returncode != 0 or not snapshots or not results or results[-1].get("is_error")
                or results[-1].get("result") != "main answer after compaction"
                or results[-1].get("permission_denials") or (root / "main-resumed").exists()):
            raise RuntimeError("官方 CLI 自动压缩未完成或误消费主会话；检查本次 frontend 日志")
        if not (root / "summary-started").exists():
            raise RuntimeError("未实际进入独立摘要后端")
        # 必须确认官方前端确实执行了 Read，而不是只有工具错误结果。
        tool_results = [block for message in json.loads((root / "compaction-request.json").read_text())["messages"]
                        if message["role"] == "user" and isinstance(message.get("content"), list)
                        for block in message["content"] if block.get("type") == "tool_result"]
        if not any(not block.get("is_error") and "synthetic fixture" in str(block) for block in tool_results):
            raise RuntimeError("Read 没有实际成功执行")
        version = subprocess.run([session.executable, "--version"], capture_output=True, text=True, check=True, timeout=10)
        return {"status": "success", "official_frontend": version.stdout.strip(),
                "backend": "synthetic native, no real model; usage is synthetic",
                "transport": "real HTTP/SSE", "automatic_compaction_completed": True,
                "main_pending_process_preserved": True, "tool_not_replayed": True,
                "frontend_exit_code": process.returncode, "artifacts": str(root)}
    finally:
        if process is not None and process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
        server.should_exit = True
        thread.join(timeout=15)
        listener.close()
        if thread.is_alive() or native.sessions:
            raise RuntimeError("合成服务或原生会话未清理")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, help="新建的私有证据目录，必须尚不存在")
    args = parser.parse_args()
    root = args.output_dir.resolve() if args.output_dir else Path(tempfile.mkdtemp(prefix="orchestra-compact-"))
    if args.output_dir:
        root.mkdir(mode=0o700, parents=False, exist_ok=False)
    try:
        result = run_probe(root)
    except (OSError, ValueError, RuntimeError, AssertionError, subprocess.SubprocessError) as exc:
        result = {"status": "error", "error": str(exc), "artifacts": str(root)}
    (root / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
