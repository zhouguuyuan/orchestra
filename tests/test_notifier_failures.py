"""Notification failures remain observable; Telegram errors must not leak credential-bearing URLs."""
from __future__ import annotations

import json
import subprocess
import urllib.error
from http.client import InvalidURL
from types import SimpleNamespace

import pytest

from orchestra import cli
from orchestra.events import DesktopNotifier, Event, EventBus, TelegramNotifier, WARNING


_TOKEN = "123456:synthetic-secret"
_URL = f"https://api.telegram.org/bot{_TOKEN}/sendMessage"
_EVENT = Event("synthetic", WARNING, "Synthetic notification", "synthetic", ts=1000.0)


class Recorder:
    name = "recorder"

    def __init__(self):
        self.events = []

    def send(self, event):
        self.events.append(event)


@pytest.fixture
def desktop(monkeypatch):
    monkeypatch.setattr("orchestra.events.shutil.which", lambda _: "/synthetic/notify-send")
    return DesktopNotifier()


def _desktop_exit(monkeypatch, code):
    def run(command, **kwargs):
        result = subprocess.CompletedProcess(command, code)
        if kwargs.get("check"):
            result.check_returncode()
        return result

    monkeypatch.setattr("orchestra.events.subprocess.run", run)


@pytest.mark.parametrize("async_dispatch", [False, True])
@pytest.mark.parametrize("code", [0, 1, 7])
def test_desktop_exit_is_reported_without_blocking_other_notifiers(
    monkeypatch, desktop, async_dispatch, code,
):
    _desktop_exit(monkeypatch, code)
    good = Recorder()
    bus = EventBus([desktop, good], async_dispatch=async_dispatch)
    try:
        assert bus.emit(_EVENT)
        assert bus.flush()
        assert good.events == [_EVENT]
        assert bool(bus.errors) == bool(code)
        if code:
            assert "desktop" in bus.errors[0] and str(code) in bus.errors[0]
    finally:
        bus.close()


@pytest.mark.parametrize("async_dispatch", [False, True])
@pytest.mark.parametrize("failure", ["url", "invalid-url", "http"])
def test_telegram_errors_keep_category_not_secret_url(monkeypatch, caplog, async_dispatch, failure):
    def fail(*args, **kwargs):
        if failure == "http":
            raise urllib.error.HTTPError(_URL, 401, f"refused {_URL}", {}, None)
        if failure == "invalid-url":
            raise InvalidURL(f"invalid URL {_URL}")
        raise urllib.error.URLError(f"could not connect to {_URL}")

    monkeypatch.setattr("orchestra.events.urllib.request.build_opener",
                        lambda *args: SimpleNamespace(open=fail))
    good = Recorder()
    bus = EventBus([TelegramNotifier(_TOKEN, "synthetic-chat", "http://unused.invalid"), good],
                   async_dispatch=async_dispatch)
    try:
        assert bus.emit(_EVENT)
        assert bus.flush()
        assert good.events == [_EVENT]
        assert len(bus.errors) == 1
        visible = " ".join(bus.errors) + caplog.text
        assert _TOKEN not in visible and _URL not in visible
        assert {"url": "URLError", "invalid-url": "InvalidURL", "http": "HTTPError"}[failure] in visible
        if failure == "http":
            assert "401" in visible
    finally:
        bus.close()


def test_telegram_request_construction_error_is_also_private(monkeypatch, caplog):
    def fail(*args, **kwargs):
        raise ValueError(f"invalid request {_URL}")

    monkeypatch.setattr("orchestra.events.urllib.request.Request", fail)
    bus = EventBus([TelegramNotifier(_TOKEN, "synthetic-chat", None)], async_dispatch=False)
    assert bus.emit(_EVENT)
    assert bus.errors
    assert _TOKEN not in " ".join(bus.errors) + caplog.text
    assert "ValueError" in bus.errors[0]


def test_telegram_success_retains_request_and_closes_response(monkeypatch):
    calls = []
    closed = []

    class Response:
        def __enter__(self):
            return self

        def read(self):
            return b"{}"

        def __exit__(self, *args):
            closed.append(True)

    def open_request(request, **kwargs):
        calls.append((request, kwargs))
        return Response()

    monkeypatch.setattr("orchestra.events.urllib.request.build_opener",
                        lambda *args: SimpleNamespace(open=open_request))
    bus = EventBus([TelegramNotifier(_TOKEN, "synthetic-chat", "http://unused.invalid")],
                   async_dispatch=False)
    assert bus.emit(_EVENT)
    assert not bus.errors
    request, kwargs = calls[0]
    assert len(calls) == 1 and kwargs["timeout"] == 10
    assert request.full_url == _URL
    assert json.loads(request.data)["text"] == _EVENT.render()
    assert closed == [True]


def test_notify_test_returns_failure_for_desktop_nonzero(monkeypatch, desktop, capsys):
    _desktop_exit(monkeypatch, 7)
    monkeypatch.setattr(cli, "_load", lambda _: SimpleNamespace(control=None, settings={}))
    monkeypatch.setattr(cli, "build_notifiers", lambda *args: ([desktop], []))
    args = SimpleNamespace(level=WARNING, message="Synthetic notification", provider="synthetic")
    assert cli.cmd_notify_test(args) == 1
    assert "Delivery failed" in capsys.readouterr().out
