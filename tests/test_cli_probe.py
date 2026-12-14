"""CLI probes reuse CPA account-prefix semantics; all requests use a fake transport."""
import argparse
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from orchestra import cli
from orchestra.config import GatewayConfig
from orchestra.types import CliproxySpec, ModelSpec, ProviderSpec


def _cfg(monkeypatch, *, cpa=True, adapter="anthropic"):
    monkeypatch.setenv("PROBE_TEST_KEY", "test-key")
    spec = ProviderSpec(
        id="test", adapter=adapter, base_url="http://upstream.test",
        api_key_env="PROBE_TEST_KEY", cache_domain="test",
        models={"model": ModelSpec("model")},
        headers={"x-probe-session": "{session_id}"},
        cliproxy=CliproxySpec("google", {"alpha": "a.json", "beta": "b.json"})
        if cpa else None,
    )
    return GatewayConfig(providers={spec.id: spec}), spec


def _transport(monkeypatch, handler):
    original = httpx.AsyncClient

    def client(**kwargs):
        assert kwargs["trust_env"] is False
        return original(**kwargs, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(cli.httpx, "AsyncClient", client)


def _ok():
    return httpx.Response(200, json={
        "content": [{"type": "text", "text": "OK"}],
        "usage": {"input_tokens": 5, "output_tokens": 1},
        "stop_reason": "end_turn",
    })


def test_cpa_probe_tries_declared_prefixes_without_changing_public_model(monkeypatch):
    cfg, spec = _cfg(monkeypatch)
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body["model"])
        assert request.headers["x-probe-session"] == "orchestra-probe"
        assert body["max_tokens"] == 1024
        if body["model"] == "alpha/model":
            return httpx.Response(429, json={"error": {"message": "quota exceeded"}})
        assert body["model"] == "beta/model"
        return _ok()

    _transport(monkeypatch, handler)
    row = asyncio.run(cli._probe_one(cfg, spec, 5))
    assert seen == ["alpha/model", "beta/model"]
    assert row["model"] == "model"
    assert row["wire_model"] == "beta/model"
    assert row["error_class"] == "ok"
    assert row["visible_text"] is True
    assert len(row["account_attempts"]) == 2


@pytest.mark.parametrize("adapter", ["anthropic", "openai_compatible"])
def test_non_cpa_probe_preserves_wire_model(monkeypatch, adapter):
    cfg, spec = _cfg(monkeypatch, cpa=False, adapter=adapter)

    def handler(request):
        assert json.loads(request.content)["model"] == "model"
        if adapter == "anthropic":
            return _ok()
        return httpx.Response(200, json={
            "choices": [{"message": {"role": "assistant", "content": "OK"},
                         "finish_reason": "stop"}],
        })

    _transport(monkeypatch, handler)
    row = asyncio.run(cli._probe_one(cfg, spec, 5))
    assert row["status"] == 200
    assert row["visible_text"] is True


@pytest.mark.parametrize("response", [
    httpx.Response(200, text="<html>not inference</html>"),
    httpx.Response(200, json={"content": [{"type": "thinking", "thinking": "..."}]}),
])
def test_http_200_without_visible_text_is_not_probe_success(monkeypatch, response):
    cfg, spec = _cfg(monkeypatch, cpa=False)
    _transport(monkeypatch, lambda request: response)
    row = asyncio.run(cli._probe_one(cfg, spec, 5))
    assert row["status"] == 200
    assert row["error_class"] != "ok"
    assert row["visible_text"] is False


def test_cpa_probe_has_one_total_deadline(monkeypatch):
    cfg, spec = _cfg(monkeypatch)
    clock = [0.0]
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    seen = []

    def handler(request):
        seen.append(json.loads(request.content)["model"])
        clock[0] += 2.0
        return httpx.Response(429, json={"error": {"message": "quota exceeded"}})

    _transport(monkeypatch, handler)
    row = asyncio.run(cli._probe_one(cfg, spec, 1))
    assert seen == ["alpha/model"]
    assert row["error_class"] == "timeout"


@pytest.mark.parametrize("failure", ["connect", "timeout"])
def test_cpa_probe_records_network_failure_attempt(monkeypatch, failure):
    cfg, spec = _cfg(monkeypatch)

    def handler(request):
        if failure == "timeout":
            raise asyncio.TimeoutError()
        raise httpx.ConnectError("offline", request=request)

    _transport(monkeypatch, handler)
    row = asyncio.run(cli._probe_one(cfg, spec, 1))
    expected = "timeout" if failure == "timeout" else "connect_error"
    assert row["error_class"] == expected
    assert row["account_attempts"] == [{
        "wire_model": "alpha/model", "status": None, "error_class": expected,
    }]


@pytest.mark.parametrize("error_class, expected", [("auth", 1), ("ok", 0)])
def test_json_probe_exit_status_reflects_result(monkeypatch, capsys, error_class, expected):
    cfg, _ = _cfg(monkeypatch)
    monkeypatch.setattr(cli, "_load", lambda args: cfg)

    async def gather(*args):
        return [{"provider": "test", "error_class": error_class}]

    monkeypatch.setattr(cli, "_gather", gather)
    args = argparse.Namespace(provider=None, timeout=1, json=True)
    assert cli.cmd_probe(args) == expected
    assert json.loads(capsys.readouterr().out)[0]["error_class"] == error_class
