"""通知面（Notification Plane）：事件 → 去重 → 多个 Notifier。

为什么要单独一层
----------------
告警的失败模式和路由完全不同：路由错了是「请求走错渠道」，告警错了是
「没人知道系统快挂了」。混在一起写，第一次网络抖动就能把请求路径拖住 ——
一个推 Telegram 的 HTTP 调用在请求线程里跑 3 秒超时，等于给每个请求加了 3 秒。

所以本模块的硬约束：**emit() 绝不阻塞请求路径**。
默认走一条后台线程 + 队列（`async_dispatch=True`），emit 只做去重和入队。
测试要确定性时用 `flush()` 把队列排空再断言。

去重
----
两类，都在 **emit 时**判定（不是投递时）：入队前就把重复的丢掉，
否则两次快速 emit 会双双通过检查、双双入队。

  once="expiry_7d"     —— 同一个 (kind, provider, once) 只发一次（进程生命周期内）
  cooldown_s=1800      —— 同一个 (kind, provider, once) 距上次至少隔 30 分钟

严重级别四档（INFO/NOTICE/WARNING/CRITICAL）里，只有 >= min_level 的才会
落到「会打扰人」的通道（桌面 / Telegram）；日志通道收全部。
"""
from __future__ import annotations

import json
import logging
import queue
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Iterable, Protocol

from .types import ControlConfig

log = logging.getLogger("orchestra.events")

INFO = "info"
NOTICE = "notice"
WARNING = "warning"
CRITICAL = "critical"

_LEVELS = {INFO: 10, NOTICE: 20, WARNING: 30, CRITICAL: 40}

# 事件名。字符串常量集中在这里，避免各处手写导致拼错后静默不匹配。
PLAN_EXPIRING = "plan_expiring"
PLAN_EXPIRED = "plan_expired"
QUOTA_LOW = "quota_low"
QUOTA_EXHAUSTED = "quota_exhausted"
PAYG_ENTERED = "payg_entered"
PAYG_COST_HIGH = "payg_cost_high"
POOL_CAPACITY_LOW = "pool_capacity_low"
LAST_PROVIDER = "last_provider"
PROVIDER_RECOVERED = "provider_recovered"
AUTH_FAILED = "auth_failed"
FORECAST_LOW = "forecast_low"

_URGENCY = {INFO: "low", NOTICE: "normal", WARNING: "normal", CRITICAL: "critical"}


def level_value(level: str) -> int:
    return _LEVELS.get(level, 0)


@dataclass(frozen=True)
class Event:
    kind: str
    level: str
    message: str
    provider: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    ts: float = 0.0

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.provider or '-'}"

    def render(self) -> str:
        head = f"[{self.level.upper()}] {self.kind}"
        if self.provider:
            head += f" ({self.provider})"
        return f"{head}: {self.message}"


class Notifier(Protocol):
    name: str

    def available(self) -> tuple[bool, str]:
        """能不能用 + 不能用的原因。`notify-test` 靠它印真实读数。"""
        ...

    def send(self, ev: Event) -> None: ...


class LogNotifier:
    """日志通道：收**全部**级别。其余通道按级别过滤。"""

    name = "log"
    min_level = INFO

    def __init__(self) -> None:
        self._logger = logging.getLogger("orchestra.alert")

    def available(self) -> tuple[bool, str]:
        return True, "ok"

    def send(self, ev: Event) -> None:
        self._logger.log(
            {INFO: logging.INFO, NOTICE: logging.INFO, WARNING: logging.WARNING}.get(
                ev.level, logging.ERROR
            ),
            ev.render(),
        )


class DesktopNotifier:
    """`notify-send` 即时提醒。没有这个命令就**静默跳过**（不是报错）。

    ⚠️ 这条腿在无桌面会话的机器上结构性不可用 —— 报「桌面通知已启用」
    之前必须现查 `shutil.which`，不能按配置项的字面值宣布。
    """

    name = "desktop"
    min_level = NOTICE

    def __init__(self, timeout_ms: int = 0) -> None:
        self.timeout_ms = timeout_ms
        self._exe = shutil.which("notify-send")

    def available(self) -> tuple[bool, str]:
        if not self._exe:
            return False, "notify-send 不在 PATH（无桌面会话？）"
        return True, self._exe

    def send(self, ev: Event) -> None:
        if not self._exe:
            return
        result = subprocess.run(
            [
                self._exe,
                "-a", "orchestra",
                "-u", _URGENCY.get(ev.level, "normal"),
                "-t", str(self.timeout_ms),
                "orchestra",
                ev.render(),
            ],
            check=False,
            timeout=5,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if result.returncode != 0:
            raise RuntimeError(f"notify-send 退出码 {result.returncode}")


class TelegramNotifier:
    """Telegram Bot 推送。**默认关闭**，且必须显式给代理。

    ⛔ 这会把系统状态发到第三方站点 —— 包括 provider 名、额度、费用。
    所以：① 默认 off；② 没配 token / chat_id 就不构造（不是构造了再静默失败）；
    ③ 必须显式配 `notify_proxy`，因为本机直连不通，靠环境变量碰运气的结果
    是「配置看起来是对的、消息永远发不出去」。
    ④ 任何日志里都不出现 token。
    """

    name = "telegram"
    min_level = NOTICE

    def __init__(self, token: str, chat_id: str, proxy: str | None) -> None:
        self._token = token
        self._chat_id = chat_id
        self._proxy = proxy

    def available(self) -> tuple[bool, str]:
        if not self._proxy:
            return False, "未配置 notify_proxy（本机直连不通，必须显式给代理）"
        return True, f"chat_id={self._chat_id} via {self._proxy}"

    def send(self, ev: Event) -> None:
        url = f"https://api.telegram.org/bot{self._token}/sendMessage"
        payload = json.dumps(
            {"chat_id": self._chat_id, "text": ev.render(), "disable_notification": False}
        ).encode()
        try:
            req = urllib.request.Request(
                url, data=payload, headers={"Content-Type": "application/json"}
            )
            handlers: list[urllib.request.BaseHandler] = []
            if self._proxy:
                handlers.append(urllib.request.ProxyHandler({"http": self._proxy, "https": self._proxy}))
            opener = urllib.request.build_opener(*handlers)
            with opener.open(req, timeout=10) as resp:
                resp.read()
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"Telegram HTTPError: HTTP {exc.code}") from None
        except Exception as exc:  # noqa: BLE001 —— 原异常文本可能包含 token／代理凭据
            raise RuntimeError(f"Telegram {type(exc).__name__}") from None
        # ⛔ 不打印 url 或原异常文本：它们可能内嵌 token。


def build_notifiers(control: ControlConfig, proxy: str | None = None) -> list[Notifier]:
    """按配置造出**真的可用**的 notifier 列表，并记下每条腿没被造出来的原因。

    返回 (可用列表, 跳过说明)。跳过说明是给 `notify-test` / `/admin/lifecycle`
    印的 —— 只有「配置里写着 true」不构成「这条腿在工作」。
    """
    import os

    out: list[Notifier] = [LogNotifier()]
    skipped: list[str] = []
    if control.notify_desktop:
        d = DesktopNotifier()
        ok, why = d.available()
        (out.append(d) if ok else skipped.append(f"desktop: {why}"))
    if control.notify_telegram:
        token = os.environ.get(control.telegram_token_env, "").strip()
        chat = os.environ.get(control.telegram_chat_id_env, "").strip()
        px = control.notify_proxy or proxy
        if not token or not chat:
            # ⛔ 只说缺哪个变量名，不说值
            skipped.append(
                f"telegram: 缺环境变量 "
                f"{control.telegram_token_env if not token else control.telegram_chat_id_env}"
            )
        else:
            t = TelegramNotifier(token, chat, px)
            ok, why = t.available()
            (out.append(t) if ok else skipped.append(f"telegram: {why}"))
    return out, skipped


class EventBus:
    """事件的唯一入口。去重在这里、投递隔离也在这里。"""

    def __init__(
        self,
        notifiers: Iterable[Notifier] = (),
        *,
        async_dispatch: bool = True,
        history: int = 200,
    ) -> None:
        self.notifiers = list(notifiers)
        self.async_dispatch = async_dispatch
        self.history: queue.Queue[Event] = queue.Queue(maxsize=history)
        # 去重表：(kind, provider, once) -> 上次投递时刻
        self._sent: dict[str, float] = {}
        self._lock = threading.Lock()
        self._q: queue.Queue[Event | None] = queue.Queue()
        self._worker: threading.Thread | None = None
        self.errors: list[str] = []

    # ------------------------------------------------------------------ 投递

    def emit(
        self, ev: Event, *, once: str | None = None, cooldown_s: float | None = None
    ) -> bool:
        """返回**本次是否真的投递了**（去重挡掉时返回 False）。

        返回值必须是准的：调用方（如 PAYG_ENTERED）会用它决定「是不是第一次」，
        一个恒真的返回值会把「首次进入兜底」印成「每次都首次」。
        """
        if not ev.ts:
            ev = Event(ev.kind, ev.level, ev.message, ev.provider, ev.detail, time.time())
        now = time.time()
        key = f"{ev.key}:{once or ''}"
        with self._lock:
            last = self._sent.get(key)
            if last is not None and (once is not None or (cooldown_s or 0) > 0):
                if once is not None or (cooldown_s and now - last < cooldown_s):
                    return False
            self._sent[key] = now
        self._remember(ev)
        if self.async_dispatch:
            self._ensure_worker()
            self._q.put(ev)
        else:
            self._deliver(ev)
        return True

    def _remember(self, ev: Event) -> None:
        try:
            self.history.put_nowait(ev)
        except queue.Full:  # 环形覆盖：把最老的挤掉
            try:
                self.history.get_nowait()
                self.history.put_nowait(ev)
            except (queue.Empty, queue.Full):  # pragma: no cover
                pass

    def _ensure_worker(self) -> None:
        if self._worker is not None:
            return
        with self._lock:
            if self._worker is not None:
                return
            self._worker = threading.Thread(
                target=self._run, name="orchestra-events", daemon=True
            )
            self._worker.start()

    def _run(self) -> None:
        while True:
            ev = self._q.get()
            try:
                if ev is None:
                    return
                self._deliver(ev)
            finally:
                self._q.task_done()

    def _deliver(self, ev: Event) -> None:
        """逐个 notifier 投递，**互相隔离**：一条腿抛异常不影响其余腿。

        隔离的代价是「失败会被吞掉」，所以失败要留痕（self.errors），
        否则「没人收到告警」和「发过了」在外部完全同形。
        """
        lv = level_value(ev.level)
        for n in self.notifiers:
            try:
                if lv < level_value(getattr(n, "min_level", INFO)):
                    continue
                n.send(ev)
            except Exception as exc:  # noqa: BLE001 —— 故意的：一条腿坏了不能拖垮其余
                msg = f"notifier {n.name} 投递失败: {type(exc).__name__}: {exc}"
                self.errors.append(msg)
                del self.errors[:-20]
                log.warning(msg)

    # ------------------------------------------------------------------ 测试/收尾

    def forget(self, provider: str) -> int:
        """清掉某个 provider 的去重记忆，返回清掉的条数。

        恢复时必须调：`once` 是**一次性的**，不清就会把「第二次耗尽」
        永久静音 —— 那正是最该被通知的一次。
        """
        with self._lock:
            # 去重键的形态是 `kind:provider:once`（见 emit），provider 居中段
            keys = [k for k in self._sent if f":{provider}:" in k]
            for k in keys:
                del self._sent[k]
            return len(keys)

    def flush(self, timeout: float = 5.0) -> bool:
        """把队列排空。异步投递下断言前必须调它，否则读到的是「还没发」。"""
        if self._q.unfinished_tasks:
            done = threading.Event()

            def _wait() -> None:
                self._q.join()
                done.set()

            threading.Thread(target=_wait, daemon=True).start()
            return done.wait(timeout)
        return True

    def close(self) -> None:
        if self._worker is not None:
            self._q.put(None)
            self._worker.join(timeout=2.0)
            self._worker = None

    def recent(self, n: int = 50) -> list[dict[str, Any]]:
        items = list(self.history.queue)[-n:]
        return [
            {
                "kind": e.kind,
                "level": e.level,
                "provider": e.provider,
                "message": e.message,
                "ts": e.ts,
                "detail": e.detail,
            }
            for e in items
        ]


def notifier_report(notifiers: Iterable[Notifier], skipped: Iterable[str] = ()) -> list[str]:
    """把每条通道的**真实**可用性印成行。供 CLI / 看板用。"""
    rows = []
    for n in notifiers:
        ok, why = n.available()
        rows.append(f"{n.name}: {'可用' if ok else '不可用'}（{why}）")
    rows.extend(f"未构造 —— {s}" for s in skipped)
    return rows
