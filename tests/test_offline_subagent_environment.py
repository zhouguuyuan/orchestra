"""Offline verifier entrypoints must retain host nesting protections; no official CLI startup."""
from __future__ import annotations

import http.client
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

PATH = Path(__file__).resolve().parents[1] / "staging" / "verify_subagent_models.py"
SPEC = importlib.util.spec_from_file_location("offline_subagent_environment_test", PATH)
PROBE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PROBE)


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("nested", [False, True])
def test_offline_probe_preserves_native_nesting_marker(monkeypatch, force, nested):
    marker = "synthetic-native-nesting-guard"
    if nested:
        monkeypatch.setenv("CLAUDECODE", marker)
    else:
        monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "SYNTHETIC_SECRET_NOT_IN_CHILD")
    observed = []
    monkeypatch.setattr(PROBE.shutil, "which", lambda _name: "/synthetic/claude-not-executed")

    def fake_cli(command, **kwargs):
        env = kwargs["env"]
        observed.append(dict(env))
        assert command[0] == "/synthetic/claude-not-executed"
        assert "ANTHROPIC_AUTH_TOKEN" not in env
        assert env["CLAUDE_CONFIG_DIR"] == str(Path(env["HOME"]) / ".claude")
        assert kwargs["cwd"] == env["HOME"]
        endpoint = urlsplit(env["ANTHROPIC_BASE_URL"])
        assert endpoint.hostname == "127.0.0.1"
        # Substitute sends synthetic requests only to this entrypoint’s temporary fake server, without host environment/user data.
        for child in [False, True]:
            model = ("agentos-subordinate" if force else "agentos-superior") if child else "agentos-superior"
            payload = {"model": model, "system": "OFFLINE_CHILD_MARKER" if child else "parent",
                       "messages": [], "tools": [], "stream": False}
            connection = http.client.HTTPConnection("127.0.0.1", endpoint.port, timeout=2)
            try:
                connection.request("POST", "/v1/messages", body=json.dumps(payload),
                                   headers={"Content-Type": "application/json"})
                response = connection.getresponse()
                assert response.status == 200
                response.read()
            finally:
                connection.close()
        return SimpleNamespace(returncode=0, stdout=json.dumps({"is_error": False, "subtype": "success"}), stderr="")

    monkeypatch.setattr(PROBE.subprocess, "run", fake_cli)
    result = PROBE.verify(force)
    assert result["exit_code"] == 0
    assert len(observed) == 1
    if nested:
        assert observed[0].get("CLAUDECODE") == marker
    else:
        assert "CLAUDECODE" not in observed[0]
