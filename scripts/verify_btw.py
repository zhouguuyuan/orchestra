"""用真实官方 CLI 和纯本机合成后端验证 /btw，不请求真实模型或读取原生凭据。"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import uvicorn
import yaml

from orchestra.app import create_app
from orchestra.config import GatewayConfig
from orchestra.super_session import prepare_session

WORKER = r'''
import json, sys, time
from pathlib import Path
root = Path(__file__).parent
command = json.loads(sys.stdin.readline())
def emit(event): print(json.dumps(event), flush=True)
emit({'type': 'ready', 'account': 'synthetic-account', 'auth_method': 'oauth-personal'})
if not command['tools']:
    assert json.loads(command['prompt'].split('\n', 1)[1])['tool_choice'] == {'type': 'none'}
    (root / 'side-started').touch()
    emit({'type': 'text', 'text': 'side answer'})
else:
    assert any(t['name'] == 'Read' for t in command['tools'])
    emit({'type': 'tool', 'id': 'toolu_probe', 'name': 'Read', 'input': {'file_path': str(root / 'input.txt')}})
    result = json.loads(sys.stdin.readline())
    assert result['id'] == 'toolu_probe'
    assert not result.get('is_error') and 'synthetic fixture' in json.dumps(result)
    (root / 'main-waiting').touch()
    deadline = time.monotonic() + 60
    while not (root / 'release-main').exists():
        if time.monotonic() > deadline: raise RuntimeError('主请求等待侧问超时')
        time.sleep(.02)
    emit({'type': 'text', 'text': 'main answer'})
emit({'type': 'done', 'status': 'success', 'protocol': 'acp', 'auth_method': 'oauth-personal', 'stop_reason': 'end_turn', 'process_cleanup': 'exited', 'native_exit_code': 0})
'''


def run_probe(root: Path) -> dict:
    """root 必须是本次新建的私有目录；所有服务和子进程均由本次验证拥有。"""
    (root / "input.txt").write_text("synthetic fixture\n")
    worker = root / "synthetic-native"
    worker.write_text("#!" + sys.executable + "\n" + WORKER)
    worker.chmod(0o700)
    config = root / "providers.yaml"
    config.write_text(yaml.safe_dump({
        "settings": {"env_file": str(root / "missing.env")},
        "providers": {},
        "external_sub": {"executable": str(worker), "home": str(root / "state"),
                         "model": "gemini-4-hydrogen-medium", "timeout": 60},
        "execution_targets": {"synthetic": {"agent": "agy", "gateway": "seatmux",
            "model": "gemini-4-hydrogen-medium", "account": {"mode": "auto", "ref": "antigravity"},
            "provider": None}},
        "model_pools": {"agentos-superior": ["synthetic"]},
    }))
    (root / "missing.env").touch()
    app = create_app(GatewayConfig.load(config), root / "ledger.sqlite3")
    # 端口 0 由本次监听者绑定，避免探测空闲端口与实际监听之间的竞争。
    import socket

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    process = None
    reader = None
    side_done = threading.Event()
    controls, results, read_errors = [], [], []

    def read_stdout(pipe):
        try:
            with (root / "frontend.jsonl").open("w") as output:
                for line in pipe:
                    output.write(line)
                    output.flush()
                    event = json.loads(line)
                    if event.get("type") == "control_response":
                        controls.append(event["response"])
                        side_done.set()
                    elif event.get("type") == "result":
                        results.append(event)
        except (OSError, ValueError, KeyError) as exc:
            read_errors.append(type(exc).__name__)
            side_done.set()

    try:
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("合成 Orchestra 实例未就绪；查看本次输出目录")
            side_done.wait(.02)
        session = prepare_session("gateway", str(root), gateway_url=url)
        command = session.command(
            "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--no-session-persistence", "--model", "agentos-superior", "--tools", "Read",
            "--allowedTools", "Read", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        )
        with (root / "frontend.stderr").open("w") as stderr:
            process = subprocess.Popen(command, cwd=root,
                env={**session.environment, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, text=True, start_new_session=True)
            reader = threading.Thread(target=read_stdout, args=(process.stdout,), daemon=True)
            reader.start()
            process.stdin.write(json.dumps({"type": "user", "message": {
                "role": "user", "content": "Read input.txt and answer.",
            }}) + "\n")
            process.stdin.flush()
            deadline = time.monotonic() + 30
            while not (root / "main-waiting").exists():
                if process.poll() is not None or read_errors or time.monotonic() > deadline:
                    raise RuntimeError("主请求未进入工具续接；检查 frontend.stderr 与 frontend.jsonl")
                side_done.wait(.02)
            process.stdin.write(json.dumps({"type": "control_request", "request_id": "btw-probe", "request": {
                "subtype": "side_question", "question": "Answer this side question from the existing context.", "history": [],
            }}) + "\n")
            process.stdin.flush()
            if not side_done.wait(25) or read_errors or not controls:
                raise RuntimeError("主请求仍在运行时，侧问没有完成或流损坏")
            answer = controls[-1]
            if answer.get("subtype") != "success" or answer.get("response", {}).get("response") != "side answer":
                raise RuntimeError("侧问未返回合成答案；检查本次 frontend.jsonl，不能把控制帧 success 当作答案成功")
            sessions = list(app.state.gateway.native_messages.sessions.values())
            if (len(sessions) != 1 or not sessions[0].lock.locked()
                    or sessions[0].process.returncode is not None or not (root / "side-started").exists()):
                raise RuntimeError("侧问破坏了主请求的进程或锁")
            (root / "release-main").touch()
            process.stdin.close()
            process.wait(timeout=25)
            reader.join(timeout=5)
            if (process.returncode != 0 or read_errors or not results or results[-1].get("is_error")
                    or results[-1].get("result") != "main answer" or results[-1].get("permission_denials")):
                raise RuntimeError("主请求未正常完成；检查本次 frontend.jsonl 与退出状态")
            if app.state.gateway.native_messages.sessions:
                raise RuntimeError("请求结束后仍遗留原生会话")
        version = subprocess.run([session.executable, "--version"], capture_output=True, text=True, check=True, timeout=10)
        return {"status": "success", "official_frontend": version.stdout.strip(),
                "transport": "real HTTP/SSE", "backend": "synthetic native, no real model",
                "side_finished_while_main_in_flight": True, "main_lock_and_process_preserved": True,
                "active_sessions_after_completion": 0, "frontend_exit_code": process.returncode,
                "artifacts": str(root)}
    finally:
        (root / "release-main").touch()
        if process is not None and process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
        if reader is not None:
            reader.join(timeout=5)
        server.should_exit = True
        thread.join(timeout=15)
        listener.close()
        if thread.is_alive():
            raise RuntimeError("合成服务尚未退出，不能把清理记为成功")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, help="新建的私有证据目录；必须尚不存在")
    args = parser.parse_args()
    if args.output_dir is None:
        root = Path(tempfile.mkdtemp(prefix="orchestra-btw-"))
    else:
        root = args.output_dir.resolve()
        root.mkdir(mode=0o700, parents=False, exist_ok=False)
    try:
        result = run_probe(root)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        result = {"status": "error", "error": str(exc), "artifacts": str(root)}
    (root / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
