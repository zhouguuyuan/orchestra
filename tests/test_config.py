"""Configuration tests: credential-file loading and three-state per-provider proxy parsing.

Both behaviors address requirements observed in real deployments:
  - Credential files make the no-keys-in-config invariant practical for users.
  - On one host, OpenAI requires a proxy while DeepSeek and local mock upstreams require direct access.
"""
from __future__ import annotations

import pytest

from orchestra.config import (
    ConfigError,
    GatewayConfig,
    _parse_headers,
    _resolve_proxy,
    load_env_file,
)


# ────────────────────────────────────────────────────────── provider tier

def test_provider_tier_is_loaded_and_must_be_positive(tmp_path):
    config = tmp_path / "tiers.yaml"
    config.write_text(
        "providers:\n"
        "  p:\n"
        "    adapter: openai_compatible\n"
        "    base_url: http://example.invalid\n"
        "    api_key_env: TEST_KEY\n"
        "    cache_domain: p\n"
        "    billing: plan\n"
        "    tier: 2\n"
        "    models:\n"
        "      m: {capabilities: [], context: 1000}\n"
        "model_aliases:\n"
        "  test: [p/m]\n",
        encoding="utf-8",
    )
    cfg = GatewayConfig.load(config)
    assert cfg.providers["p"].tier == 2

    config.write_text(config.read_text(encoding="utf-8").replace("tier: 2", "tier: 0"), encoding="utf-8")
    with pytest.raises(ConfigError, match="tier must be a positive integer"):
        GatewayConfig.load(config)


# ────────────────────────────────────────────────────────── load_env_file

def test_env_file_loads_and_strips_export_and_quotes(tmp_path, monkeypatch):
    monkeypatch.delenv("LG_T_A", raising=False)
    monkeypatch.delenv("LG_T_B", raising=False)
    monkeypatch.delenv("LG_T_C", raising=False)
    f = tmp_path / "creds.env"
    f.write_text(
        "# Comment line\n"
        "\n"
        "export LG_T_A=plain\n"
        "LG_T_B='single quoted'\n"
        'LG_T_C="double quoted"\n',
        encoding="utf-8",
    )
    assert load_env_file(f) == 3
    assert __import__("os").environ["LG_T_A"] == "plain"
    assert __import__("os").environ["LG_T_B"] == "single quoted"
    assert __import__("os").environ["LG_T_C"] == "double quoted"


def test_env_file_does_not_override_real_environment(tmp_path, monkeypatch):
    """The environment takes precedence over the file, following dotenv semantics and supporting `K=v cmd`."""
    monkeypatch.setenv("LG_T_KEEP", "from_shell")
    f = tmp_path / "creds.env"
    f.write_text("LG_T_KEEP=from_file\n", encoding="utf-8")
    assert load_env_file(f) == 0                      # No variables were loaded.
    assert __import__("os").environ["LG_T_KEEP"] == "from_shell"


def test_env_file_missing_path_raises_instead_of_silently_skipping(tmp_path):
    """A missing file must raise an error; silently skipping it delays missing-key errors until an HTTP 401,
    which is much harder to diagnose."""
    with pytest.raises(ConfigError, match="does not exist"):
        load_env_file(tmp_path / "nope.env")


def test_env_file_none_is_a_noop():
    assert load_env_file(None) == 0


def test_env_file_rejects_malformed_line(tmp_path):
    f = tmp_path / "bad.env"
    f.write_text("GOOD=1\nTHIS_IS_NOT_KEY_VALUE\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="bad.env:2"):
        load_env_file(f)


# ────────────────────────────────────────────────────────── _resolve_proxy

def test_proxy_unset_falls_back_to_global():
    assert _resolve_proxy(None, "http://global:1") == "http://global:1"
    assert _resolve_proxy(None, None) is None


@pytest.mark.parametrize("raw", ["none", "NONE", "off", "direct", "false", "", "  "])
def test_proxy_can_be_explicitly_forced_direct(raw):
    """When a global proxy is configured, local mock upstreams and domestic providers must be able
    to choose direct access explicitly, rather than having local requests sent through the proxy."""
    assert _resolve_proxy(raw, "http://global:1") is None


def test_proxy_false_bool_means_direct():
    assert _resolve_proxy(False, "http://global:1") is None


def test_proxy_explicit_string_wins_over_global():
    assert _resolve_proxy("http://mine:2", "http://global:1") == "http://mine:2"


# ────────────────────────────────────────────────────────── _parse_headers

def test_headers_absent_is_empty_mapping():
    assert _parse_headers("p", None) == {}


def test_headers_accepts_scalars_and_stringifies_them():
    """YAML reads `x-retry: 3` as an int. Convert values to strings during loading,
    rather than letting httpx reject non-string headers at outbound send time."""
    assert _parse_headers("p", {"x-a": "v", "x-b": 3, "x-c": 1.5}) == {
        "x-a": "v",
        "x-b": "3",
        "x-c": "1.5",
    }


def test_headers_rejects_non_mapping():
    with pytest.raises(ConfigError, match="p: headers"):
        _parse_headers("p", ["x-a", "v"])


@pytest.mark.parametrize("bad", [True, None, ["v"], {"k": "v"}])
def test_headers_rejects_non_scalar_values(bad):
    """Mapping/list header values are configuration errors, not supported alternatives.
    Reject bool separately: it subclasses int, but `x-flag: true` usually indicates a mistyped key."""
    with pytest.raises(ConfigError, match="scalar"):
        _parse_headers("p", {"x-a": bad})


# ---------------------------------------------------------- End to end: parse per-provider proxies from one config.

CONFIG_TMPL = """
settings:
  proxy: {global_proxy}
  env_file: {env_file}

providers:
  needs_proxy:
    adapter: openai_compatible
    base_url: https://api.openai.com
    api_key_env: LG_T_KEY
    cache_domain: a
    proxy: http://127.0.0.1:7890
    billing: plan
    models:
      m1: {{capabilities: [tool_calling], context: 1000}}

  forced_direct:
    adapter: openai_compatible
    base_url: https://api.deepseek.com
    api_key_env: LG_T_KEY
    cache_domain: b
    proxy: none
    billing: payg
    models:
      m2: {{capabilities: [tool_calling], context: 1000}}

  inherits_global:
    adapter: openai_compatible
    base_url: https://example.invalid
    api_key_env: LG_T_KEY
    cache_domain: c
    billing: payg
    models:
      m3: {{capabilities: [], context: 1000}}

model_aliases:
  smart:
    - needs_proxy/m1
    - forced_direct/m2
"""


def test_per_provider_proxy_resolution_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("LG_T_KEY", "sk-test")
    cfg_path = tmp_path / "p.yaml"
    cfg_path.write_text(
        CONFIG_TMPL.format(global_proxy="http://global:1", env_file="null"),
        encoding="utf-8",
    )
    cfg = GatewayConfig.load(cfg_path)
    assert cfg.providers["needs_proxy"].proxy == "http://127.0.0.1:7890"   # Provider-specific value.
    assert cfg.providers["forced_direct"].proxy is None                    # Explicit direct access overrides global.
    assert cfg.providers["inherits_global"].proxy == "http://global:1"     # Inherited global value.


def test_base_url_keeps_host_root_without_trailing_slash(tmp_path, monkeypatch):
    """Adapters concatenate base_url + '/v1/chat/completions', so base_url must stop at the host root.
    A trailing slash creates a double slash; a trailing /v1 creates /v1/v1/... ."""
    monkeypatch.setenv("LG_T_KEY", "sk-test")
    cfg_path = tmp_path / "p.yaml"
    cfg_path.write_text(
        CONFIG_TMPL.format(global_proxy="null", env_file="null").replace(
            "https://api.openai.com\n", "https://api.openai.com/\n"
        ),
        encoding="utf-8",
    )
    cfg = GatewayConfig.load(cfg_path)
    assert cfg.providers["needs_proxy"].base_url == "https://api.openai.com"


def test_env_file_is_wired_through_settings(tmp_path, monkeypatch):
    """settings.env_file must actually populate os.environ; otherwise check reports keys as present
    while serve/probe reports them missing, producing inconsistent and misleading green checks."""
    monkeypatch.delenv("LG_T_FROMFILE", raising=False)
    creds = tmp_path / "creds.env"
    creds.write_text("LG_T_FROMFILE=sk-from-file\n", encoding="utf-8")
    cfg_path = tmp_path / "p.yaml"
    cfg_path.write_text(
        CONFIG_TMPL.format(global_proxy="null", env_file=str(creds)).replace(
            "api_key_env: LG_T_KEY", "api_key_env: LG_T_FROMFILE"
        ),
        encoding="utf-8",
    )
    cfg = GatewayConfig.load(cfg_path)
    assert cfg.extra_env_loaded == 1
    assert cfg.missing_keys() == []
    assert cfg.api_key(cfg.providers["needs_proxy"]) == "sk-from-file"


def test_env_files_loads_multiple_service_files(tmp_path, monkeypatch):
    monkeypatch.delenv("LG_T_FROM_OPENAI", raising=False)
    monkeypatch.delenv("LG_T_FROM_GO", raising=False)
    openai = tmp_path / "openai.env"
    opencodego = tmp_path / "opencodego.env"
    openai.write_text("LG_T_FROM_OPENAI=sk-openai\n", encoding="utf-8")
    opencodego.write_text("LG_T_FROM_GO=sk-opencodego\n", encoding="utf-8")
    cfg_path = tmp_path / "p.yaml"
    text = CONFIG_TMPL.format(global_proxy="null", env_file="null").replace(
        "  env_file: null", f"  env_files:\n    - {openai}\n    - {opencodego}"
    ).replace("api_key_env: LG_T_KEY", "api_key_env: LG_T_FROM_GO")
    cfg_path.write_text(text, encoding="utf-8")

    cfg = GatewayConfig.load(cfg_path)

    assert cfg.extra_env_loaded == 2
    assert cfg.api_key(cfg.providers["needs_proxy"]) == "sk-opencodego"


# ---------------------------------------------------------- Control plane: quantized scheduling and expiry.

MIN_TMPL = """
providers:
  a:
    adapter: anthropic
    base_url: https://example.invalid
    api_key_env: LG_T_KEY
    cache_domain: a
{a_extra}    models:
      m: {{capabilities: [], context: 1000}}

model_aliases:
  smart:
    - a/m
{control}"""


def load_min(tmp_path, monkeypatch, *, a_extra="", control=""):
    monkeypatch.setenv("LG_T_KEY", "sk-test")
    cfg_path = tmp_path / "p.yaml"
    cfg_path.write_text(
        MIN_TMPL.format(a_extra=a_extra, control=control), encoding="utf-8"
    )
    return GatewayConfig.load(cfg_path)


def test_control_block_parses_the_quantization_knobs(tmp_path, monkeypatch):
    """Control-level quantization settings and provider-level overrides.

    Defaults must disable quantization (0.0). Nonzero defaults would change routing for every
    existing deployment on upgrade without producing any error.
    """
    cfg = load_min(
        tmp_path, monkeypatch,
        a_extra="    activation_quantum: 0.25\n    fragment_floor: 0.4\n",
        control="\ncontrol:\n  activation_quantum: 0.2\n  fragment_floor: 0.5\n",
    )
    assert (cfg.control.activation_quantum, cfg.control.fragment_floor) == (0.2, 0.5)
    # Provider-specific values override global settings.
    assert cfg.providers["a"].activation_quantum == 0.25
    assert cfg.providers["a"].fragment_floor == 0.4

    bare = load_min(tmp_path, monkeypatch)
    assert (bare.control.activation_quantum, bare.control.fragment_floor) == (0.0, 0.5)
    assert bare.providers["a"].activation_quantum is None


@pytest.mark.parametrize(
    "control, a_extra, match",
    [
        # A quantum > 1 exceeds the largest window: no account can supply a full block, silently disabling the pool.
        ("\ncontrol:\n  activation_quantum: 1.5\n", "", "activation_quantum"),
        ("\ncontrol:\n  activation_quantum: -0.1\n", "", "activation_quantum"),
        ("\ncontrol:\n  fragment_floor: 0\n", "", "fragment_floor"),
        ("\ncontrol:\n  fragment_floor: 1.5\n", "", "fragment_floor"),
        # Provider-level settings use the same two predicates, not separate implementations.
        ("", "    activation_quantum: 2\n", "provider a: activation_quantum"),
        ("", "    fragment_floor: 0\n", "provider a: fragment_floor"),
    ],
)
def test_out_of_range_quantization_knobs_are_rejected(tmp_path, monkeypatch, control, a_extra, match):
    """Reject out-of-range values during loading, not after every request falls through to a fallback."""
    with pytest.raises(ConfigError, match=match):
        load_min(tmp_path, monkeypatch, a_extra=a_extra, control=control)


def test_a_typo_in_a_quantization_key_is_not_silently_dropped(tmp_path, monkeypatch):
    """Silently dropping activation_quantium would make behavior inconsistent with configuration."""
    with pytest.raises(ConfigError, match="unknown keys"):
        load_min(tmp_path, monkeypatch, control="\ncontrol:\n  activation_quantium: 0.2\n")


def test_provider_expires_at_accepts_iso_and_epoch(tmp_path, monkeypatch):
    """Expiry uses one parser, types.parse_moment; both formats must resolve to the same instant.

    Handle "Z" explicitly: datetime.fromisoformat supports it only from 3.11, but this project
    supports >= 3.10. A value working on the development host's 3.14 must also work on a user's 3.10.
    Assert that both representations match so this compatibility gap cannot return.
    """
    iso = load_min(tmp_path, monkeypatch, a_extra="    expires_at: 2026-11-01T00:00:00Z\n")
    epoch = load_min(tmp_path, monkeypatch, a_extra="    expires_at: 1793491200\n")
    assert iso.providers["a"].expires_at == 1793491200.0
    assert epoch.providers["a"].expires_at == 1793491200.0

    none = load_min(tmp_path, monkeypatch, a_extra="    expires_at: null\n")
    assert none.providers["a"].expires_at is None


def test_provider_expires_at_rejects_a_non_moment(tmp_path, monkeypatch):
    with pytest.raises(ConfigError, match="expires_at"):
        load_min(tmp_path, monkeypatch, a_extra="    expires_at: next-month\n")
