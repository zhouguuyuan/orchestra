"""本机 Codex app-server 托管认证；只使用官方账户协议，不接收外部令牌。"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
import tempfile
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .codex_session import prepare_codex_session
from .official_auth import AuthFlowError


def _public_status(result: dict) -> dict:
    account = result.get("account")
    authenticated = (isinstance(account, dict) and account.get("type") == "chatgpt"
                     and result.get("requiresOpenaiAuth") is True)
    return {"channel": "codex-official", "status": "authenticated" if authenticated else "error",
            "authentication_status": {"logged_in": authenticated,
                                      "method": "chatgpt" if authenticated else "unknown"},
            "generation_verified": False,
            **({} if authenticated else {"error": {"code": "official_login_required",
                "message": "未确认 Codex ChatGPT 原生认证；请显式登录，不会改用 API key"}})}


class CodexRPC:
    """私有 stdio 连接，只消费本进程协议；不会开放任意 RPC/命令给 HTTP 调用者。"""
    def __init__(self, session):
        self.session = session
        self.process = None
        self.reader = None
        self.pending: dict[int, asyncio.Future] = {}
        self.notifications = asyncio.Queue(maxsize=64)
        self.sequence = 0

    async def connect(self):
        self.process = await asyncio.create_subprocess_exec(
            *self.session.command("app-server", "--listen", "stdio://"),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=self.session.environment,
            cwd=self.session.cwd, start_new_session=True, limit=1024 * 1024,
        )
        self.reader = asyncio.create_task(self._read())
        await self.request("initialize", {"clientInfo": {"name": "orchestra", "version": "0.1.0"}})
        await self.send({"method": "initialized", "params": {}})
        return self

    async def send(self, row):
        self.process.stdin.write((json.dumps(row) + "\n").encode())
        await self.process.stdin.drain()

    async def request(self, method, params, timeout=15):
        self.sequence += 1
        request_id = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            await self.send({"id": request_id, "method": method, "params": params})
            return await asyncio.wait_for(future, timeout)
        finally:
            self.pending.pop(request_id, None)

    async def _read(self):
        try:
            while line := await self.process.stdout.readline():
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise TypeError("无效协议对象")
                request_id = row.get("id")
                if "method" in row and request_id is not None:
                    # 认证连接绝不代答执行/权限请求，未知服务端请求明确拒绝。
                    await self.send({"id": request_id, "error": {"code": -32601,
                        "message": "Authentication connection does not execute tools"}})
                elif type(request_id) is int and request_id in self.pending:
                    future = self.pending[request_id]
                    if not future.done():
                        result = row.get("result")
                        if "error" in row or not isinstance(result, dict):
                            future.set_exception(ValueError("官方客户端拒绝认证请求"))
                        else:
                            future.set_result(result)
                elif row.get("method") == "account/login/completed":
                    self.notifications.put_nowait(row.get("params"))
        except (OSError, ValueError, TypeError, asyncio.QueueFull):
            pass
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(ValueError("官方客户端连接已关闭"))
            with contextlib.suppress(asyncio.QueueFull):
                self.notifications.put_nowait(None)

    async def close(self):
        if self.process is not None:
            if os.name == "posix":
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.process.pid, signal.SIGTERM)
            elif self.process.returncode is None:
                self.process.terminate()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.process.wait(), 2)
            if os.name == "posix":
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.process.pid, signal.SIGKILL)
            elif self.process.returncode is None:
                self.process.kill()
            await self.process.wait()
            if self.process.stdin:
                self.process.stdin.close()
        if self.reader:
            self.reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.reader


@dataclass
class _Login:
    id: str
    login_id: str = field(repr=False)
    rpc: CodexRPC = field(repr=False)
    directory: object = field(repr=False)
    authorization_url: str | None = None
    user_code: str | None = field(default=None, repr=False)
    phase: str = "waiting"
    error: str | None = None
    authentication_status: dict | None = None
    task: asyncio.Task | None = field(default=None, repr=False)

    def public(self):
        return {"id": self.id, "channel": "codex-official", "phase": self.phase,
                "authorization_url": self.authorization_url, "user_code": self.user_code,
                "authentication_status": self.authentication_status, "error": self.error,
                "generation_verified": False}


class CodexAuth:
    def __init__(self, timeout=300):
        self.timeout = timeout
        self.sessions: dict[str, _Login] = {}
        self.lock = asyncio.Lock()

    async def status(self):
        with tempfile.TemporaryDirectory(prefix="orchestra-codex-status-") as directory:
            rpc = None
            try:
                rpc = CodexRPC(prepare_codex_session("codex-official", directory))
                await rpc.connect()
                return _public_status(await rpc.request("account/read", {"refreshToken": False}))
            except (OSError, ValueError, asyncio.TimeoutError) as exc:
                raise AuthFlowError(409, "无法确认 Codex 认证；请检查官方客户端安装、版本及原生策略") from exc
            finally:
                if rpc:
                    await rpc.close()

    async def start(self, *, device=False):
        async with self.lock:
            if any(row.phase == "waiting" for row in self.sessions.values()):
                raise AuthFlowError(409, "已有 Codex 登录正在进行；请完成或取消")
            for old in self.sessions.values():
                if old.task:
                    await old.task
            self.sessions.clear()
            directory = tempfile.TemporaryDirectory(prefix="orchestra-codex-login-")
            rpc = None
            try:
                rpc = CodexRPC(prepare_codex_session("codex-official", directory.name))
                await rpc.connect()
                kind = "chatgptDeviceCode" if device else "chatgpt"
                result = await rpc.request("account/login/start", {"type": kind}, timeout=30)
                url = result.get("verificationUrl" if device else "authUrl")
                parsed = urlsplit(url) if isinstance(url, str) else None
                login_id, code = result.get("loginId"), result.get("userCode")
                if (result.get("type") != kind or not isinstance(login_id, str) or not login_id
                        or parsed is None or parsed.scheme != "https"
                        or parsed.hostname not in {"auth.openai.com", "chatgpt.com", "auth0.openai.com"}
                        or parsed.username or parsed.password or parsed.port not in {None, 443}
                        or (device and (not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9-]{4,64}", code)))):
                    raise ValueError("官方客户端未提供有效授权信息")
                row = _Login(uuid.uuid4().hex, login_id, rpc, directory, url, code if device else None)
                self.sessions[row.id] = row
                row.task = asyncio.create_task(self._watch(row))
                return row.public()
            except asyncio.CancelledError:
                if rpc:
                    await rpc.close()
                directory.cleanup()
                raise
            except (OSError, ValueError, asyncio.TimeoutError) as exc:
                if rpc:
                    await rpc.close()
                directory.cleanup()
                raise AuthFlowError(409, "Codex 登录启动失败；请检查客户端版本和组织策略，不会自动换渠道") from exc

    def _get(self, session_id):
        if session_id not in self.sessions:
            raise AuthFlowError(404, "Codex 登录会话不存在或已清理")
        return self.sessions[session_id]

    def get(self, session_id):
        return self._get(session_id).public()

    async def _wait_login(self, row):
        while True:
            notice = await row.rpc.notifications.get()
            if notice is None:
                raise ValueError("认证连接意外结束")
            if isinstance(notice, dict) and notice.get("loginId") == row.login_id:
                if notice.get("success") is not True or notice.get("error") is not None:
                    raise ValueError("官方认证未成功")
                status = _public_status(await row.rpc.request("account/read", {"refreshToken": False}))
                row.authentication_status = status["authentication_status"]
                row.phase = "authenticated" if status["status"] == "authenticated" else "failed"
                if row.phase == "failed":
                    row.error = "官方客户端未确认 ChatGPT 原生认证"
                return

    async def _watch(self, row):
        try:
            await asyncio.wait_for(self._wait_login(row), self.timeout)
        except asyncio.TimeoutError:
            row.phase, row.error = "expired", "Codex 登录已超时，不会自动重试"
        except asyncio.CancelledError:
            row.phase = "cancelled"
        except (OSError, ValueError):
            row.phase, row.error = "failed", "Codex 登录未确认成功，不会改用其他认证渠道"
        finally:
            await row.rpc.close()
            row.directory.cleanup()
            row.authorization_url = row.user_code = None

    async def cancel(self, session_id):
        row = self._get(session_id)
        if row.phase == "waiting":
            row.phase = "cancelled"
            with contextlib.suppress(OSError, ValueError, asyncio.TimeoutError):
                await row.rpc.request("account/login/cancel", {"loginId": row.login_id}, timeout=2)
            row.task.cancel()
        if row.task:
            await row.task
        return row.public()

    async def close(self):
        for row in tuple(self.sessions.values()):
            await self.cancel(row.id)
