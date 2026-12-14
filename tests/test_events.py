"""Notification plane: deduplication, severity filtering, isolated delivery, and channel availability.

The focus is preventing silent failures, not merely attractive message text:
  - Suppressed events return False, so every fallback entry is not mistaken for the first one.
  - One channel's failure must not block others, but must be recorded to distinguish failure from delivery.
  - Configured true is not proof of availability: check notify-send and Telegram environment variables.
"""
from __future__ import annotations

import threading
import time

import pytest

from orchestra.events import (
    CRITICAL,
    INFO,
    NOTICE,
    WARNING,
    DesktopNotifier,
    Event,
    EventBus,
    LogNotifier,
    TelegramNotifier,
    build_notifiers,
    notifier_report,
)
from orchestra.types import ControlConfig


class Recorder:
    min_level = INFO

    def __init__(self, name="rec", fail=False, delay=0.0):
        self.name = name
        self.fail = fail
        self.delay = delay
        self.events: list[Event] = []

    def available(self):
        return True, "fake"

    def send(self, ev):
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise RuntimeError("This channel is broken")
        self.events.append(ev)


def ev(kind="k", level=WARNING, provider="p"):
    return Event(kind, level, "msg", provider, {})


# --------------------------------------------------------------------------- Deduplication

def test_once_fires_exactly_once():
    bus = EventBus([Recorder()], async_dispatch=False)
    assert bus.emit(ev(), once="expiry_7d") is True
    assert bus.emit(ev(), once="expiry_7d") is False
    assert bus.emit(ev(), once="expiry_3d") is True      # Another warning band is still sent.
    assert len(bus.notifiers[0].events) == 2


def test_cooldown_is_time_based():
    bus = EventBus([Recorder()], async_dispatch=False)
    now = time.time()
    assert bus.emit(ev(), cooldown_s=3600) is True
    assert bus.emit(ev(), cooldown_s=3600) is False
    # Move the last-delivery timestamp backward to simulate cooldown expiry without sleeping for an hour.
    bus._sent["k:p:"] = now - 3601
    assert bus.emit(ev(), cooldown_s=3600) is True


def test_no_dedup_args_means_every_emit_lands():
    """No deduplication by default: silently suppressing events without the caller requesting it would lose them."""
    bus = EventBus([Recorder()], async_dispatch=False)
    for _ in range(3):
        assert bus.emit(ev()) is True
    assert len(bus.notifiers[0].events) == 3


def test_different_providers_do_not_share_dedup():
    bus = EventBus([Recorder()], async_dispatch=False)
    assert bus.emit(ev(provider="a"), once="x") is True
    assert bus.emit(ev(provider="b"), once="x") is True


def test_forget_reopens_dedup_for_that_provider_only():
    """Clear memory on recovery, or the one-time marker would permanently silence a second exhaustion event."""
    bus = EventBus([Recorder()], async_dispatch=False)
    assert bus.emit(ev(provider="a"), once="exhausted") is True
    assert bus.emit(ev(provider="a"), once="exhausted") is False
    assert bus.emit(ev(provider="b"), once="exhausted") is True
    assert bus.forget("a") == 1
    assert bus.emit(ev(provider="a"), once="exhausted") is True
    assert bus.emit(ev(provider="b"), once="exhausted") is False, "Clearing a must not also clear b"


# --------------------------------------------------------------------------- Severity

def test_level_filtering_per_notifier():
    loud = Recorder("loud")
    quiet = Recorder("quiet")
    quiet.min_level = CRITICAL
    bus = EventBus([loud, quiet], async_dispatch=False)
    bus.emit(ev(level=NOTICE))
    bus.emit(ev(level=CRITICAL))
    assert len(loud.events) == 2
    assert [e.level for e in quiet.events] == [CRITICAL]


def test_default_notifiers_have_the_documented_floors():
    assert LogNotifier.min_level == INFO        # Logs receive every severity level.
    assert DesktopNotifier.min_level == NOTICE
    assert TelegramNotifier.min_level == NOTICE


# --------------------------------------------------------------------------- Isolation

def test_one_broken_notifier_does_not_block_the_others():
    bad = Recorder("bad", fail=True)
    good = Recorder("good")
    bus = EventBus([bad, good], async_dispatch=False)
    assert bus.emit(ev()) is True               # The event itself was dispatched.
    assert len(good.events) == 1
    assert bus.errors and "bad" in bus.errors[0]


def test_log_notifier_never_raises_on_any_level():
    n = LogNotifier()
    assert n.available()[0] is True
    for lvl in (INFO, NOTICE, WARNING, CRITICAL, "not-a-level"):
        n.send(ev(level=lvl))


# --------------------------------------------------------------------------- Asynchronous delivery

def test_async_dispatch_is_off_the_caller_thread_and_flush_is_a_barrier():
    rec = Recorder()
    bus = EventBus([rec], async_dispatch=True)
    bus.emit(ev())
    assert bus.flush(timeout=5.0) is True
    assert len(rec.events) == 1
    bus.close()


def test_emit_does_not_block_on_a_slow_notifier():
    """emit runs on the request path (PAYG_ENTERED), so slow notification delivery must not block it."""
    rec = Recorder(delay=0.3)
    bus = EventBus([rec], async_dispatch=True)
    t0 = time.time()
    bus.emit(ev())
    elapsed = time.time() - t0
    assert elapsed < 0.1, f"emit blocked for {elapsed:.3f}s"
    bus.flush(timeout=5.0)
    assert len(rec.events) == 1
    bus.close()


def test_concurrent_emits_are_deduped_exactly_once():
    """Deduplicate before enqueueing: when two threads emit concurrently, only one can return True."""
    bus = EventBus([Recorder(delay=0.05)], async_dispatch=True)
    results: list[bool] = []
    lock = threading.Lock()

    def go():
        r = bus.emit(ev(kind="payg_entered"), once="first")
        with lock:
            results.append(r)

    threads = [threading.Thread(target=go) for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert sum(results) == 1, results
    bus.flush(timeout=5.0)
    assert len(bus.notifiers[0].events) == 1
    bus.close()


# --------------------------------------------------------------------------- Channel availability

def test_desktop_notifier_reports_unavailable_when_notify_send_is_missing(monkeypatch):
    monkeypatch.setattr("orchestra.events.shutil.which", lambda _: None)
    d = DesktopNotifier()
    ok, why = d.available()
    assert ok is False and "notify-send" in why
    d.send(ev())        # Must not raise: having no desktop session is normal, not an error.


def test_telegram_not_built_without_config():
    c = ControlConfig(notify_telegram=True)
    notifiers, skipped = build_notifiers(c, proxy=None)
    names = [n.name for n in notifiers]
    assert "telegram" not in names
    assert any("telegram" in s for s in skipped), skipped
    # The log channel is always present.
    assert "log" in names


def test_telegram_needs_proxy_even_with_token(monkeypatch):
    """Direct access fails on this host: without a proxy, do not construct a notifier that silently cannot deliver."""
    monkeypatch.setenv("LLM_GATEWAY_TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("LLM_GATEWAY_TELEGRAM_CHAT_ID", "1")
    c = ControlConfig(notify_telegram=True, notify_proxy=None)
    notifiers, skipped = build_notifiers(c, proxy=None)
    assert "telegram" not in [n.name for n in notifiers]
    assert any("notify_proxy" in s for s in skipped), skipped

    c2 = ControlConfig(notify_telegram=True, notify_proxy="http://127.0.0.1:7890")
    notifiers2, skipped2 = build_notifiers(c2, proxy=None)
    assert "telegram" in [n.name for n in notifiers2], skipped2


def test_skip_reason_names_the_missing_variable_not_its_value(monkeypatch):
    monkeypatch.delenv("LLM_GATEWAY_TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("LLM_GATEWAY_TELEGRAM_CHAT_ID", "1")
    c = ControlConfig(notify_telegram=True, notify_proxy="http://127.0.0.1:7890")
    _n, skipped = build_notifiers(c, proxy=None)
    row = " ".join(skipped)
    assert "LLM_GATEWAY_TELEGRAM_BOT_TOKEN" in row
    assert "1" not in row.replace("LLM_GATEWAY_TELEGRAM_CHAT_ID", ""), row


def test_notifier_report_prints_real_availability(monkeypatch):
    monkeypatch.setattr("orchestra.events.shutil.which", lambda _: None)
    rows = notifier_report([LogNotifier(), DesktopNotifier()], ["telegram: missing X"])
    assert any(r.startswith("log: available") for r in rows)
    assert any(r.startswith("desktop: unavailable") for r in rows)
    assert any(r.startswith("Not constructed") for r in rows)


# --------------------------------------------------------------------------- History

def test_history_is_bounded_and_readable():
    bus = EventBus([], async_dispatch=False, history=3)
    for i in range(5):
        bus.emit(ev(kind=f"k{i}"))
    kinds = [e["kind"] for e in bus.recent(10)]
    assert kinds == ["k2", "k3", "k4"], kinds
