"""One channel’s invalid usage must not consume an entire probe batch or replay already successful output."""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from orchestra import cli
from orchestra.config import GatewayConfig
from orchestra.types import CliproxySpec, ModelSpec, ProviderSpec


@pytest.mark.parametrize("adapter", ["anthropic", "openai_compatible"])
@pytest.mark.parametrize("bad", ["Infinity", "not-a-number", {"invalid": "counter"}])
@pytest.mark.parametrize("cpa", [False, True])
def test_json_probe_keeps_healthy_rows_and_unknown_usage_without_replay(
    tmp_path, monkeypatch, capsys, adapter, bad, cpa,
):
    monkeypatch.setenv("GW_INVALID_PROBE_TEST_KEY", "synthetic-key")
    specs = [ProviderSpec(
        id=name, adapter=adapter, base_url=f"http://{name}.invalid",
        api_key_env="GW_INVALID_PROBE_TEST_KEY", cache_domain=name,
        models={"m": ModelSpec(name="m")},
        cliproxy=(CliproxySpec("synthetic", {"alpha": "a.json", "beta": "b.json"})
                  if name == "bad" and cpa else None),
    ) for name in ("bad", "good")]
    cfg = GatewayConfig(providers={spec.id: spec for spec in specs})
    monkeypatch.setattr(cli, "_load", lambda _: cfg)
    calls = []

    def handler(request):
        calls.append(request)
        count = bad if request.url.host == "bad.invalid" else 1
        if adapter == "anthropic":
            payload = {"content": [{"type": "text", "text": "OK"}], "stop_reason": "end_turn",
                       "usage": {"input_tokens": 4, "output_tokens": count}}
        else:
            payload = {"choices": [{"message": {"role": "assistant", "content": "OK"},
                                    "finish_reason": "stop"}],
                       "usage": {"prompt_tokens": 4, "completion_tokens": count}}
        return httpx.Response(200, json=payload)

    original = httpx.AsyncClient

    def client(**kwargs):
        assert kwargs["trust_env"] is False
        return original(**kwargs, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(cli.httpx, "AsyncClient", client)
    ledger = tmp_path / "must-not-be-created.db"
    args = SimpleNamespace(provider=None, timeout=1, json=True, ledger=str(ledger))
    assert cli.cmd_probe(args) == 0, "Probe acceptance checks visible text; usage metadata is not a connection failure"
    rows = {row["provider"]: row for row in json.loads(capsys.readouterr().out)}
    assert set(rows) == {"bad", "good"}
    assert all(row["visible_text"] and row["status"] == 200 and row["error_class"] == "ok"
               for row in rows.values())
    assert "Cost unknown" in rows["bad"]["note"]
    assert "usage in=4 out=1" in rows["good"]["note"]
    assert len(calls) == 2 and not ledger.exists()
    if cpa:
        assert len(rows["bad"]["account_attempts"]) == 1
        assert rows["bad"]["wire_model"] == "alpha/m"
    bad_calls = [call for call in calls if call.url.host == "bad.invalid"]
    assert len(bad_calls) == 1
    assert json.loads(bad_calls[0].content)["model"] == ("alpha/m" if cpa else "m")
