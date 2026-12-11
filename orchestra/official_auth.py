"""浏览器托管官方 CLI 登录：只中继官方流程，不实现 OAuth 或保存凭据。"""
from __future__ import annotations

import asyncio
import errno
import os
import re
import signal
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .super_session import prepare_session, session_status

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")
_URL = re.compile(r"https://[^\s<>\x1b]+(?=[\s<>\x1b])")
_OFFICIAL_HOSTS = {"claude.ai", "claude.com", "console.anthropic.com", "platform.claude.com", "auth.anthropic.com"}


class AuthFlowError(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass
class _Login:
    id: str
    process: asyncio.subprocess.Process
    master: int
    directory: tempfile.TemporaryDirectory = field(repr=False)
    phase: str = "waiting"
    authorization_url: str | None = None
    authentication_status: dict | None = None
    error: str | None = None
    task: asyncio.Task | None = field(default=None, repr=False)
    created_at: float = field(default_factory=time.monotonic)

    def public(self) -> dict:
        # 绝不把终端输出、用户输入、个人身份或原生认证文件作为 API 数据。
        return {"id": self.id, "phase": self.phase, "authorization_url": self.authorization_url,
                "authentication_status": self.authentication_status,
                "native_exit_code": self.process.returncode, "error": self.error,
                "generation_verified": False}


class OfficialAuth:
    """每个原生凭据目录仅一个在途登录，防止同一登录文件的并发覆盖。"""
    def __init__(self, timeout: float = 300):
        self.timeout = timeout
        self.sessions: dict[str, _Login] = {}
        self.lock = asyncio.Lock()

    async def status(self) -> dict:
        with tempfile.TemporaryDirectory(prefix="gateway-auth-status-") as directory:
            try:
                session = prepare_session("claude-official", directory)
            except ValueError as exc:
                raise AuthFlowError(409, str(exc)) from exc
            result, _ = await asyncio.to_thread(session_status, session)
        return result

    async def start(self) -> dict:
        if os.name != "posix":
            raise AuthFlowError(409, "浏览器托管登录需要 POSIX PTY；请在本机终端使用官方登录入口")
        import pty
        import termios

        async with self.lock:
            if any(item.phase == "waiting" for item in self.sessions.values()):
                raise AuthFlowError(409, "已有官方登录正在进行；请完成或取消后再试")
            # 只保留本次会话；原生登录结果由 CLI 保存，网关没有第二份认证存储。
            for previous in self.sessions.values():
                if previous.task:
                    await previous.task
            self.sessions.clear()
            directory = tempfile.TemporaryDirectory(prefix="gateway-official-login-")
            master = slave = None
            try:
                session = prepare_session("claude-official", directory.name)
                master, slave = pty.openpty()
                attrs = termios.tcgetattr(slave)
                attrs[3] &= ~termios.ECHO
                termios.tcsetattr(slave, termios.TCSANOW, attrs)
                process = await asyncio.create_subprocess_exec(
                    *session.command("auth", "login", "--claudeai"),
                    stdin=slave, stdout=slave, stderr=slave,
                    env=session.environment, cwd=session.cwd, start_new_session=True,
                )
                os.set_blocking(master, False)
            except (OSError, ValueError) as exc:
                if master is not None:
                    os.close(master)
                directory.cleanup()
                raise AuthFlowError(409, "无法启动官方登录；请检查已安装客户端和原生策略") from exc
            finally:
                if slave is not None:
                    os.close(slave)
            login = _Login(uuid.uuid4().hex, process, master, directory)
            self.sessions[login.id] = login
            login.task = asyncio.create_task(self._watch(login))
            return login.public()

    def get(self, session_id: str) -> dict:
        return self._get(session_id).public()

    def _get(self, session_id: str) -> _Login:
        session = self.sessions.get(session_id)
        if session is None:
            raise AuthFlowError(404, "登录会话不存在或已清理；请重新发起官方登录")
        return session

    def reply(self, session_id: str, reply: object) -> dict:
        session = self._get(session_id)
        if session.phase != "waiting" or session.process.returncode is not None:
            raise AuthFlowError(409, "官方登录已结束；不会重放输入")
        if (not isinstance(reply, str) or not 1 <= len(reply) <= 4096
                or any(ord(c) < 32 or ord(c) == 127 for c in reply)
                or reply.startswith(("sk-", "Bearer "))):
            raise AuthFlowError(422, "只接受官方页面给出的单行回调码，不接受密码、API key 或令牌")
        try:
            os.write(session.master, (reply + "\n").encode())
        except OSError as exc:
            raise AuthFlowError(409, "官方客户端输入已关闭；请检查登录状态") from exc
        return session.public()

    async def _stop(self, session: _Login) -> None:
        # 仅操作本次 start_new_session 创建的进程组；原生退出码保留，不伪造零。
        try:
            os.killpg(session.process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(session.process.wait(), 2)
        except TimeoutError:
            pass
        # 组长退出不代表其后代退出；只清理这次登录拥有的独立进程组。
        try:
            os.killpg(session.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await session.process.wait()

    async def cancel(self, session_id: str) -> dict:
        session = self._get(session_id)
        if session.phase == "waiting":
            session.phase = "cancelled"
            await self._stop(session)
        if session.task:
            await session.task
        return session.public()

    async def _watch(self, session: _Login) -> None:
        text = ""
        try:
            while session.process.returncode is None and session.phase == "waiting":
                if time.monotonic() - session.created_at > self.timeout:
                    session.phase, session.error = "expired", "官方登录已超时；请重新发起，不会自动重试"
                    break
                try:
                    block = os.read(session.master, 8192)
                except BlockingIOError:
                    block = b""
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    block = b""
                if block:
                    text = (text + block.decode(errors="replace"))[-32768:]
                    clean = _ANSI.sub("", text)
                    for found in _URL.findall(clean):
                        url = found.rstrip(".,);\"'")
                        parsed = urlsplit(url)
                        if (parsed.hostname in _OFFICIAL_HOSTS and not parsed.username
                                and not parsed.password and parsed.port in {None, 443}
                                and ("oauth" in parsed.path or "authorize" in parsed.path)):
                            session.authorization_url = url
                await asyncio.sleep(0.05)
            await self._stop(session)
            if session.phase == "waiting":
                # exit=0 仍须由官方状态确认；终端结束不冒充认证成功。
                result, code = await asyncio.to_thread(
                    session_status, prepare_session("claude-official", session.directory.name),
                )
                session.authentication_status = result.get("authentication_status")
                session.phase = "authenticated" if session.process.returncode == 0 and code == 0 else "failed"
                if session.phase == "failed":
                    session.error = "官方登录未确认成功；请检查客户端与组织策略后重新发起"
        except (OSError, ValueError):
            session.phase, session.error = "failed", "官方登录过程异常；未改用其他认证渠道"
        finally:
            await self._stop(session)
            os.close(session.master)
            session.directory.cleanup()
            session.authorization_url = None if session.phase != "waiting" else session.authorization_url

    async def close(self) -> None:
        for session in tuple(self.sessions.values()):
            await self.cancel(session.id)
