"""Offline verification of the native Claude Code sub-model priority; connects only to a local fake upstream and consumes no quota."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def verify(force: bool) -> dict:
    requests: list[dict] = []

    class Mock(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"data":[]}')

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if "count_tokens" in self.path:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"input_tokens":10}')
                return
            child = "OFFLINE_CHILD_MARKER" in json.dumps(body.get("system", ""))
            requests.append({"child": child, "model": body["model"]})
            has_result = any(
                b.get("type") == "tool_result"
                for m in body.get("messages", [])
                if isinstance(m.get("content"), list)
                for b in m["content"]
            )
            tools = body.get("tools", [])
            agent_tool = next((t["name"] for t in tools if t["name"] in ("Agent", "Task")), None)
            invoke = not child and not has_result and agent_tool is not None
            content = (
                {"type": "tool_use", "id": "toolu_offline_worker", "name": agent_tool,
                 "input": {"description": "offline model verification", "subagent_type": "offline-worker",
                           "prompt": "Reply OK without tools."}}
                if invoke else {"type": "text", "text": "OK"}
            )
            stop = "tool_use" if invoke else "end_turn"
            message = {"id": "msg_offline", "type": "message", "role": "assistant",
                       "model": body["model"], "content": [content], "stop_reason": stop,
                       "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 1}}
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if body.get("stream") else "application/json")
            self.end_headers()
            if not body.get("stream"):
                self.wfile.write(json.dumps(message).encode())
                return
            events = [
                {"type": "message_start", "message": {**message, "content": [], "stop_reason": None}},
                {"type": "content_block_start", "index": 0,
                 "content_block": {**content, "input": {}} if invoke else {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": 0,
                 "delta": {"type": "input_json_delta", "partial_json": json.dumps(content["input"])}
                 if invoke else {"type": "text_delta", "text": "OK"}},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                 "usage": {"output_tokens": 1}},
                {"type": "message_stop"},
            ]
            for event in events:
                self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
            self.wfile.flush()

    cli = shutil.which("claude")
    if not cli:
        raise RuntimeError("the claude CLI must be installed")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Mock)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with tempfile.TemporaryDirectory(prefix="gw-subagent-offline-") as temp:
            config = Path(temp) / ".claude"
            config.mkdir()
            model_env = {
                "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                "ANTHROPIC_API_KEY": "offline-test-key",
                "ANTHROPIC_DEFAULT_SONNET_MODEL": "agentos-superior",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "agentos-subordinate",
                "CLAUDE_CODE_SUBAGENT_MODEL": "agentos-subordinate",
                "CLAUDE_CODE_SUBAGENT_MODEL_FORCE": "1" if force else "0",
            }
            (config / "settings.json").write_text(json.dumps({"env": model_env}))
            # Isolating the model binding is not the same as bypassing the host nesting protection; the native CLI may refuse to start because of it.
            env = {k: v for k, v in os.environ.items()
                   if (k == "CLAUDECODE" or not k.startswith(("ANTHROPIC_", "CLAUDE", "OMC_")))
                   and k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
            env.update(model_env, HOME=temp, CLAUDE_CONFIG_DIR=str(config),
                       CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", DISABLE_AUTOUPDATER="1",
                       NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
            agents = {"offline-worker": {"description": "Offline model probe", "model": "sonnet",
                                          "prompt": "OFFLINE_CHILD_MARKER. Reply OK without tools."}}
            command = [cli, "-p", "Delegate to offline-worker, then reply OK.", "--model", "sonnet",
                       "--agents", json.dumps(agents), "--tools", "Agent", "--allowedTools", "Agent",
                       "--output-format", "json", "--no-session-persistence"]
            proc = subprocess.run(
                command, cwd=temp, env=env, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=60,
            )
            result = json.loads(proc.stdout) if proc.stdout.strip() else {}
            evidence = {"force": force, "exit_code": proc.returncode, "requests": requests,
                        "subtype": result.get("subtype"), "is_error": result.get("is_error"),
                        "stderr": proc.stderr[-1500:]}
            print(json.dumps(evidence, ensure_ascii=False), flush=True)
            assert proc.returncode == 0 and result.get("is_error") is False, evidence
            children = [r["model"] for r in requests if r["child"]]
            assert children, "no actual child request; sub-model verification must not be declared passed"
            assert set(children) == {"agentos-subordinate" if force else "agentos-superior"}, evidence
            assert {r["model"] for r in requests if not r["child"]} == {"agentos-superior"}, evidence
            return evidence
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    verify(False)
    verify(True)
