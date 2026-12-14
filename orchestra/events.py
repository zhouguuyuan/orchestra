"""Notification plane: events -> deduplication -> multiple notifiers.

Why this is separate
----------------
Routing failures misdirect requests; notification failures leave people unaware of an impending outage.
Combining them lets a network delay stall the request path: a Telegram HTTP call taking three seconds
on the request thread would add three seconds to every affected request.

The hard constraint here is that emit() never blocks the request path.
By default, a background thread and queue handle delivery (async_dispatch=True); emit only deduplicates and enqueues.
For deterministic tests, flush() drains the queue before assertions.

Deduplication
----
Both forms are checked at emit time, before enqueueing, not at delivery time.
Otherwise two rapid emit calls could both pass the check and enter the queue.

  once="expiry_7d" -- send each (kind, provider, once) at most once in the process lifetime.
  cooldown_s=1800 -- require at least 30 minutes between identical (kind, provider, once) events.

Of the four severity levels (INFO/NOTICE/WARNING/CRITICAL), only events at or above min_level
reach interrupting channels (desktop/Telegram); the log channel receives every level.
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

# Centralized event-name constants prevent silent mismatches caused by typos elsewhere.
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
        """Availability and the reason when unavailable; notify-test displays these actual checks."""
        ...

    def send(self, ev: Event) -> None: ...


class LogNotifier:
    """Log channel: receives every severity level; other channels filter by level."""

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
    """Immediate notify-send alerts; silently skip when the command is absent, without raising an error.

    This channel is structurally unavailable without a desktop session. Check shutil.which
    before reporting it available; a configuration flag alone is not proof.
    """

    name = "desktop"
    min_level = NOTICE

    def __init__(self, timeout_ms: int = 0) -> None:
        self.timeout_ms = timeout_ms
        self._exe = shutil.which("notify-send")

    def available(self) -> tuple[bool, str]:
        if not self._exe:
            return False, "notify-send is not in PATH (no desktop session?)"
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
            raise RuntimeError(f"notify-send exit code {result.returncode}")


class TelegramNotifier:
    """Telegram Bot notifications, disabled by default and requiring an explicit proxy.

    This sends system state, including provider names, quota, and spending, to a third-party site.
    Therefore: (1) off by default; (2) do not construct without token/chat_id, rather than silently failing later;
    (3) require notify_proxy explicitly because direct access fails on this host, and relying on inherited
    environment variables could leave apparently valid configuration unable to send messages;
    (4) never include tokens in logs.
    """

    name = "telegram"
    min_level = NOTICE

    def __init__(self, token: str, chat_id: str, proxy: str | None) -> None:
        self._token = token
        self._chat_id = chat_id
        self._proxy = proxy

    def available(self) -> tuple[bool, str]:
        if not self._proxy:
            return False, "notify_proxy is not configured (direct access fails on this host; supply a proxy explicitly)"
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
        except Exception as exc:  # noqa: BLE001 -- original exception text may contain tokens or proxy credentials.
            raise RuntimeError(f"Telegram {type(exc).__name__}") from None
        # Never print the URL or original exception text; either may contain an embedded token.


def build_notifiers(control: ControlConfig, proxy: str | None = None) -> list[Notifier]:
    """Build actually available notifiers and record why each other channel was not constructed.

    Return (available notifiers, skipped reasons). notify-test and /admin/lifecycle display these reasons;
    a configured true flag alone does not establish a working channel.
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
            # Name missing variables only, never their values.
            skipped.append(
                f"telegram: missing environment variables "
                f"{control.telegram_token_env if not token else control.telegram_chat_id_env}"
            )
        else:
            t = TelegramNotifier(token, chat, px)
            ok, why = t.available()
            (out.append(t) if ok else skipped.append(f"telegram: {why}"))
    return out, skipped


class EventBus:
    """Single event entry point, owning both deduplication and delivery isolation."""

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
        # Deduplication table: (kind, provider, once) -> last delivery time.
        self._sent: dict[str, float] = {}
        self._lock = threading.Lock()
        self._q: queue.Queue[Event | None] = queue.Queue()
        self._worker: threading.Thread | None = None
        self.errors: list[str] = []

    # ------------------------------------------------------------------ Delivery

    def emit(
        self, ev: Event, *, once: str | None = None, cooldown_s: float | None = None
    ) -> bool:
        """Return whether this event was actually dispatched; False when suppressed by deduplication.

        The result must be accurate: callers such as PAYG_ENTERED use it to detect the first event.
        Always returning True would label every fallback entry as the first one.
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
        except queue.Full:  # Ring-style overflow: evict the oldest entry.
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
        """Deliver to each notifier independently; one failure must not prevent other channels from running.

        Isolation can hide errors, so retain them in self.errors.
        Otherwise no alert received and successful delivery would look identical externally.
        """
        lv = level_value(ev.level)
        for n in self.notifiers:
            try:
                if lv < level_value(getattr(n, "min_level", INFO)):
                    continue
                n.send(ev)
            except Exception as exc:  # noqa: BLE001 -- a failed channel must not take down the others.
                msg = f"notifier {n.name} delivery failed: {type(exc).__name__}: {exc}"
                self.errors.append(msg)
                del self.errors[:-20]
                log.warning(msg)

    # ------------------------------------------------------------------ Testing and cleanup

    def forget(self, provider: str) -> int:
        """Clear a provider's deduplication memory and return the number of entries removed.

        Call on recovery: once is a one-time marker. Leaving it set would permanently
        suppress a second exhaustion event, precisely when another notification matters.
        """
        with self._lock:
            # Deduplication keys have the form kind:provider:once (see emit); provider is the middle segment.
            keys = [k for k in self._sent if f":{provider}:" in k]
            for k in keys:
                del self._sent[k]
            return len(keys)

    def flush(self, timeout: float = 5.0) -> bool:
        """Drain the queue before async-delivery assertions; otherwise they may inspect an event not yet sent."""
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
    """Format each channel's actual availability for CLI and dashboard output."""
    rows = []
    for n in notifiers:
        ok, why = n.available()
        rows.append(f"{n.name}: {'available' if ok else 'unavailable'} ({why})")
    rows.extend(f"Not constructed: {s}" for s in skipped)
    return rows
