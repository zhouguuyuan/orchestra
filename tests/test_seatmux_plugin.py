"""Actual NativeMessages consumption through the in-process SeatMux plugin; controlled fake entrypoint, no real accounts/models."""
# ruff: noqa: F811  # native_app is a pytest fixture reused from test_native_messages.
import asyncio
import dataclasses
import json
from types import SimpleNamespace

import pytest
from test_native_messages import native_app, request  # noqa: F401

from orchestra import seatmux_plugin
from orchestra.backend_plugins import backend_catalog
from orchestra.engine import GatewayError
from orchestra.external_sub import MODEL, parse_external_sub

DONE = {"type": "done", "status": "success", "protocol": "acp", "auth_method": "oauth-personal", "stop_reason": "end_turn",
        "process_cleanup": "exited", "native_exit_code": 0, "usage": {"inputTokens": 3, "outputTokens": 2}}


class FakeSession:
    """In-memory Session emits events per received command; wait/close record actual cleanup."""

    def __init__(self, script, success=True):
        self.script, self.success = script, success
        self.sent, self.queue = [], asyncio.Queue()
        self.finished = self.terminated = self.cleaned = False
        self.completion_success = False
        self.closes = 0

    async def send(self, command):
        assert not self.terminated, "Must not send after termination"
        self.sent.append(command)
        for event in self.script(command):
            if event.get("type") in {"done", "error"}:
                self.finished = True
            self.queue.put_nowait(event)

    async def receive(self):
        if self.terminated and self.queue.empty():
            return None
        return await self.queue.get()

    async def wait(self):
        self.cleaned = True
        self.completion_success = self.success and self.finished

    async def close(self):
        self.closes += 1
        self.terminated = self.cleaned = True
        self.queue.put_nowait(None)


def tool_loop(command):
    if command["type"] == "start":
        return [{"type": "ready", "protocol_version": 1, "account": "plugin-account"},
                {"type": "text", "text": "Execute read"},
                {"type": "tool", "id": "toolu_p", "name": "Read", "input": {"file_path": "input.txt"}}]
    assert command == {"type": "tool_result", "id": "toolu_p",
                       "content": [{"type": "text", "text": "Actual contents"}], "is_error": False}
    return [{"type": "text", "text": "Read result: actual contents"}, DONE]


def install(monkeypatch, *, api_version=1, capabilities=("model_session",), script=tool_loop, success=True,
            missing=False, load_fails=False):
    sessions, homes = [], []

    def open_model_session(home):
        homes.append(home)
        sessions.append(FakeSession(script, success))
        return sessions[-1]

    plugin = SimpleNamespace(api_version=api_version, capabilities=capabilities, open_model_session=open_model_session)

    def load():
        if load_fails:
            pytest.fail("Catalog reads must not import the plugin")
        return plugin

    entry = SimpleNamespace(value="seatmux.orchestra_plugin:plugin", load=load,
                            dist=SimpleNamespace(name="seatmux", version="9.9"))
    monkeypatch.setattr(seatmux_plugin, "_loaded", None)
    monkeypatch.setattr(seatmux_plugin.metadata, "entry_points",
        lambda group, name: [] if missing else ([entry] if (group, name) == ("orchestra.backends", "seatmux") else []))
    return sessions, homes


def use_plugin(app, monkeypatch, pool=("hydrogen4",)):
    cfg = app.state.gateway.cfg
    cfg.external_sub = dataclasses.replace(cfg.external_sub, transport="plugin")
    cfg.model_pools["agentos-subordinate"] = pool

    async def no_spawn(*args, **kwargs):
        raise AssertionError("Plugin path must not start a SeatMux wrapper process")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_spawn)
    return app.state.gateway


def run(gw, scenario):
    async def wrapped():
        try:
            await scenario()
        finally:
            await gw.aclose()
    asyncio.run(wrapped())


def test_transport_parsing_defaults_to_subprocess_and_rejects_unknown():
    raw = {"executable": "/x/seatmux", "home": "/x/home", "model": MODEL, "timeout": 30}
    assert parse_external_sub(raw).transport == "subprocess"
    assert parse_external_sub({**raw, "transport": "plugin"}).transport == "plugin"
    with pytest.raises(ValueError, match="transport"):
        parse_external_sub({**raw, "transport": "auto"})


def test_escaped_request_limit_rejects_before_plugin_start(native_app, monkeypatch):
    sessions, _ = install(monkeypatch)
    gw = use_plugin(native_app, monkeypatch)

    async def scenario():
        body = request()
        body["messages"][0]["content"] = "中" * 1_400_000
        with pytest.raises(GatewayError, match="8MiB"):
            await gw.handle("anthropic", body)
        assert not sessions

    run(gw, scenario)


def test_plugin_session_tool_loop_and_acceptance(native_app, monkeypatch):
    sessions, homes = install(monkeypatch)
    gw = use_plugin(native_app, monkeypatch)

    async def scenario():
        body = request()
        first = await gw.handle("anthropic", body)
        assert first.account == "plugin-account" and first.provider_id == "seatmux"
        call = next(block for block in first.body["content"] if block["type"] == "tool_use")
        assert first.body["stop_reason"] == "tool_use" and call["input"] == {"file_path": "input.txt"}
        fake = sessions[0]
        start = fake.sent[0]
        assert start["type"] == "start" and start["protocol_version"] == 1 and start["model"] == MODEL
        assert start["timeout"] == 15 and "Read input.txt" in start["prompt"] and start["tools"][0]["name"] == "Read"
        history = start["prompt"].split("\n", 1)[1]
        expected = {"system": [], "messages": body["messages"], "tool_choice": {"type": "auto"}}
        assert json.loads(history) == expected
        assert len(history) < len(json.dumps(expected, ensure_ascii=False))
        assert homes == [gw.cfg.external_sub.home] and fake.closes == 0
        body["messages"] += [{"role": "assistant", "content": first.body["content"]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "Actual contents"}]}]
        last = await gw.handle("anthropic", body)
        assert last.body["stop_reason"] == "end_turn"
        assert "Read result: actual contents" in json.dumps(last.body, ensure_ascii=False)
        assert fake.completion_success and fake.cleaned and fake.closes >= 1
        assert len(sessions) == 1 and not gw.native_messages.sessions
        assert seatmux_plugin.describe()["verified"] is True
    run(gw, scenario)


@pytest.mark.parametrize("done, success", [({**DONE, "native_exit_code": 1}, True),
                                           ({**DONE, "process_cleanup": "unknown"}, True),
                                           (DONE, False)])
def test_nonzero_or_unclean_completion_is_not_success(native_app, monkeypatch, done, success):
    def script(command):
        return [{"type": "ready", "protocol_version": 1}, {"type": "text", "text": "Appears complete"}, done]
    sessions, _ = install(monkeypatch, script=script, success=success)
    gw = use_plugin(native_app, monkeypatch)

    async def scenario():
        with pytest.raises(GatewayError, match="success contract"):
            await gw.handle("anthropic", request())
        assert sessions[0].closes >= 1 and not gw.native_messages.sessions
    run(gw, scenario)


def test_stream_close_cancels_and_cleans_plugin_session(native_app, monkeypatch):
    def script(command):
        return [{"type": "ready", "protocol_version": 1}, {"type": "text", "text": "In progress"}]
    sessions, _ = install(monkeypatch, script=script)
    gw = use_plugin(native_app, monkeypatch)

    async def scenario():
        result = await gw.handle("anthropic", request(True))
        frames = []
        async for frame in result.stream:
            frames.append(frame)
            if "In progress" in (frame.decode() if isinstance(frame, bytes) else frame):
                break
        session = next(iter(gw.native_messages.sessions.values()))
        await result.stream.aclose()
        assert sessions[0].closes >= 1 and sessions[0].terminated
        assert not gw.native_messages.sessions and not session.lock.locked() and session.read_task is None
    run(gw, scenario)


@pytest.mark.parametrize("started, skipped", [(False, True), (None, False)])
def test_prestart_failure_uses_existing_candidate_rule(native_app, monkeypatch, started, skipped):
    def script(command):
        return [{"type": "error", "native_started": started,
                 "error": {"code": "no_available_account", "message": "zero"}}]
    sessions, _ = install(monkeypatch, script=script)
    gw = use_plugin(native_app, monkeypatch)

    async def scenario():
        with pytest.raises(GatewayError) as caught:
            await gw.handle("anthropic", request())
        # Only confirmed-not-started can try another candidate; no successor yields no_target_available. Unknown startup fails unchanged.
        assert caught.value.code == ("no_target_available" if skipped else "no_available_account")
        assert sessions[0].cleaned and sessions[0].closes >= 1 and not gw.native_messages.sessions
    run(gw, scenario)


@pytest.mark.parametrize("kwargs, code", [({"missing": True}, "seatmux_plugin_not_installed"),
                                          ({"api_version": 2}, "seatmux_plugin_incompatible"),
                                          ({"capabilities": ("native_task",)}, "seatmux_plugin_incompatible")])
def test_missing_or_incompatible_plugin_fails_without_replay(native_app, monkeypatch, kwargs, code):
    sessions, _ = install(monkeypatch, **kwargs)
    gw = use_plugin(native_app, monkeypatch, pool=("hydrogen4", "cpa-luna"))
    monkeypatch.setattr(gw.router, "message_admission", lambda *a: pytest.fail("Must not fall through across channels to an HTTP successor"))

    async def scenario():
        with pytest.raises(GatewayError) as caught:
            await gw.handle("anthropic", request())
        assert caught.value.status == 503 and caught.value.code == code
        assert "transport: subprocess" in str(caught.value)
        assert not sessions and not gw.native_messages.sessions
    run(gw, scenario)


def test_disabled_backend_and_default_transport_never_load_plugin(native_app, monkeypatch):
    monkeypatch.setattr(seatmux_plugin.metadata, "entry_points", lambda **_: pytest.fail("Must not discover plugins"))
    gw = native_app.state.gateway
    gw.cfg.model_pools["agentos-subordinate"] = ("hydrogen4",)

    async def scenario():
        # Default subprocess transport: historical wrapper still completes the initial tool round trip.
        first = await gw.handle("anthropic", request())
        assert first.body["stop_reason"] == "tool_use" and first.account == "test-account"
        await gw.native_messages.aclose()
        gw.cfg.external_sub = dataclasses.replace(gw.cfg.external_sub, transport="plugin")
        gw.cfg.backend_plugins = {"seatmux": False}
        with pytest.raises(GatewayError) as caught:
            await gw.handle("anthropic", request())
        assert caught.value.code == "no_target_available"
    run(gw, scenario)


def test_catalog_reports_plugin_discovery_without_import(monkeypatch):
    install(monkeypatch, load_fails=True)
    spec = parse_external_sub({"executable": "/nonexistent/seatmux", "home": "/x/home", "model": MODEL,
                               "timeout": 30, "transport": "plugin"})
    row = backend_catalog(SimpleNamespace(external_sub=spec, backend_plugins={}))[0]
    assert row["transport"] == "plugin" and row["discovered"] and row["available"]
    assert row["capabilities"] == ["native_task", "model_session"] and row["executable_discovered"] is False
    assert row["plugin"]["verified"] is False and row["plugin"]["distribution"] == "seatmux 9.9"
    install(monkeypatch, missing=True)
    row = backend_catalog(SimpleNamespace(external_sub=spec, backend_plugins={}))[0]
    assert not row["discovered"] and not row["available"] and "model_session" not in row["capabilities"]
    legacy = backend_catalog(SimpleNamespace(external_sub=dataclasses.replace(spec, transport="subprocess"),
                                             backend_plugins={}))[0]
    assert legacy["transport"] == "acp" and "plugin" not in legacy
