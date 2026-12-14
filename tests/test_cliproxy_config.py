"""Optional CPA routing configuration contract tests.

Synthetic keys and filenames only; never read production or candidate YAML.
"""
from __future__ import annotations

import pytest
import yaml

from orchestra.config import ConfigError, GatewayConfig


def _provider(**overrides):
    spec = {
        "adapter": "anthropic",
        "base_url": "http://127.0.0.1:9",
        "api_key_env": "FAKE_INFERENCE_KEY",
        "cache_domain": "fake",
        "models": {"m1": {}},
    }
    spec.update(overrides)
    return spec


def _load(tmp_path, providers):
    raw = {
        "providers": providers,
        "model_aliases": {
            "smart": [f"{pid}/m1" for pid in providers],
        },
    }
    path = tmp_path / "providers.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return GatewayConfig.load(path)


def _accounts():
    return {"g1": "cpa-g1.json", "g_2-x": "cpa-g2.json"}


def _cpa_usage(**overrides):
    usage = {
        "format": "cpa_antigravity",
        "auth_env": "FAKE_MANAGEMENT_TOKEN",
        "window_map": {"5h": "5h"},
    }
    usage.update(overrides)
    return usage


def test_absent_cliproxy_keeps_old_behavior(tmp_path):
    cfg = _load(tmp_path, {"legacy": _provider()})
    spec = cfg.providers["legacy"]
    assert spec.cliproxy is None
    assert spec.usage is None


def test_parses_valid_cliproxy_mapping(tmp_path):
    cfg = _load(
        tmp_path,
        {"gemini": _provider(cliproxy={"group": "google", "accounts": _accounts()})},
    )
    spec = cfg.providers["gemini"].cliproxy
    assert spec.group == "google"
    assert spec.accounts == _accounts()


@pytest.mark.parametrize("fmt", ["usage", "cpa_management", "antigravity_limits"])
def test_existing_usage_formats_still_accepted(tmp_path, fmt):
    usage = {"format": fmt, "window_map": {"5h": "5h"}}
    if fmt == "cpa_management":
        usage["auth_file"] = "fake-management.json"
    cfg = _load(tmp_path, {"legacy": _provider(usage=usage)})
    assert cfg.providers["legacy"].usage.format == fmt


def test_cpa_antigravity_accepts_auth_env(tmp_path):
    cfg = _load(
        tmp_path,
        {
            "gemini": _provider(
                cliproxy={"group": "google", "accounts": _accounts()},
                usage=_cpa_usage(),
            )
        },
    )
    spec = cfg.providers["gemini"]
    assert spec.usage.format == "cpa_antigravity"
    assert spec.usage.auth_env == "FAKE_MANAGEMENT_TOKEN"
    assert spec.cliproxy.group == "google"


def test_cpa_antigravity_accepts_auth_file_only(tmp_path):
    usage = {
        "format": "cpa_antigravity",
        "auth_file": "fake-management.json",
        "window_map": {"5h": "5h"},
    }
    cfg = _load(
        tmp_path,
        {
            "gemini": _provider(
                cliproxy={"group": "google", "accounts": _accounts()},
                usage=usage,
            )
        },
    )
    assert cfg.providers["gemini"].usage.auth_file == "fake-management.json"


def test_cpa_antigravity_requires_cliproxy(tmp_path):
    with pytest.raises(ConfigError, match="provider.cliproxy"):
        _load(tmp_path, {"gemini": _provider(usage=_cpa_usage())})


def test_cpa_antigravity_requires_management_credential_ref(tmp_path):
    usage = {
        "format": "cpa_antigravity",
        "window_map": {"5h": "5h"},
    }
    with pytest.raises(ConfigError, match="auth_env"):
        _load(
            tmp_path,
            {
                "gemini": _provider(
                    cliproxy={"group": "google", "accounts": _accounts()},
                    usage=usage,
                )
            },
        )


def test_cpa_antigravity_requires_exactly_one_model(tmp_path):
    """usage is recorded by provider ledger_key, not by model.

    With multiple models, refresh samples only next(iter(models)), and another model would silently
    reuse its remaining quota. Reject this during loading and require separate single-model providers in the same group.
    """
    with pytest.raises(ConfigError, match="exactly 1 model"):
        _load(
            tmp_path,
            {
                "gemini": _provider(
                    cliproxy={"group": "google", "accounts": _accounts()},
                    usage=_cpa_usage(),
                    models={"m1": {}, "m2": {}},
                )
            },
        )


def test_multi_model_still_allowed_without_cpa_usage(tmp_path):
    """Multi-model configuration remains unrestricted without CPA official readings.

    Like cpa_antigravity, cpa_management samples one reading per provider and cannot independently
    account for its second model, so it too requires separate single-model providers in the same group.
    """
    cfg = _load(
        tmp_path,
        {
            "legacy": _provider(
                cliproxy={"group": "google", "accounts": _accounts()},
                models={"m1": {}, "m2": {}},
            ),
        },
    )
    assert set(cfg.providers["legacy"].models) == {"m1", "m2"}

    with pytest.raises(ConfigError, match="exactly 1 model"):
        _load(
            tmp_path,
            {
                "codex": _provider(
                    usage={
                        "format": "cpa_management",
                        "auth_file": "fake-management.json",
                        "window_map": {"primary": "5h"},
                    },
                    models={"m1": {}, "m2": {}},
                ),
            },
        )


def test_same_group_same_accounts_ok(tmp_path):
    accounts = _accounts()
    cfg = _load(
        tmp_path,
        {
            "gemini": _provider(cliproxy={"group": "google", "accounts": dict(accounts)}),
            "opus": _provider(cliproxy={"group": "google", "accounts": dict(accounts)}),
        },
    )
    assert cfg.providers["gemini"].cliproxy.accounts == accounts
    assert cfg.providers["opus"].cliproxy.accounts == accounts


def test_same_group_different_accounts_rejected(tmp_path):
    with pytest.raises(ConfigError, match="differ"):
        _load(
            tmp_path,
            {
                "gemini": _provider(
                    cliproxy={"group": "google", "accounts": {"g1": "a.json"}}
                ),
                "opus": _provider(
                    cliproxy={"group": "google", "accounts": {"g1": "b.json"}}
                ),
            },
        )


def test_different_group_same_accounts_ok(tmp_path):
    cfg = _load(
        tmp_path,
        {
            "gemini": _provider(
                cliproxy={"group": "google", "accounts": {"g1": "a.json"}}
            ),
            "other": _provider(
                cliproxy={"group": "other", "accounts": {"g1": "b.json"}}
            ),
        },
    )
    assert cfg.providers["gemini"].cliproxy.group == "google"
    assert cfg.providers["other"].cliproxy.group == "other"


@pytest.mark.parametrize(
    ("cliproxy", "match"),
    [
        (["not-a-mapping"], "must be a mapping"),
        ({"accounts": {"g1": "a.json"}}, "group"),
        ({"group": "", "accounts": {"g1": "a.json"}}, "group"),
        ({"group": 1, "accounts": {"g1": "a.json"}}, "group"),
        ({"group": "google"}, "accounts"),
        ({"group": "google", "accounts": {}}, "accounts"),
        ({"group": "google", "accounts": []}, "accounts"),
        (
            {"group": "google", "accounts": {"g1": "a.json"}, "extra": 1},
            "unknown keys",
        ),
        ({"group": "google", "accounts": {"": "a.json"}}, "prefix"),
        ({"group": "google", "accounts": {"-bad": "a.json"}}, "prefix"),
        ({"group": "google", "accounts": {"a/b": "a.json"}}, "prefix"),
        ({"group": "google", "accounts": {"..": "a.json"}}, "prefix"),
        ({"group": "google", "accounts": {"g1": ""}}, "nonempty"),
        ({"group": "google", "accounts": {"g1": 1}}, "nonempty"),
        ({"group": "google", "accounts": {"g1": "dir/a.json"}}, "basename"),
        ({"group": "google", "accounts": {"g1": "dir\\a.json"}}, "basename"),
        ({"group": "google", "accounts": {"g1": "."}}, "basename"),
        ({"group": "google", "accounts": {"g1": ".."}}, "basename"),
        (
            {"group": "google", "accounts": {"g1": "same.json", "g2": "same.json"}},
            "same file",
        ),
    ],
)
def test_invalid_cliproxy_rejected(tmp_path, cliproxy, match):
    with pytest.raises(ConfigError, match=match):
        _load(tmp_path, {"gemini": _provider(cliproxy=cliproxy)})
