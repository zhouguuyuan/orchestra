"""配置层测试：凭据文件载入 + 按渠道代理的三态解析。

这两件都是被真实环境逼出来的，不是设计出来的：
  - 凭据文件：为了让「key 不进配置文件」这条不变量在**使用上**也成立。
  - 按渠道代理：同一台机器上 OpenAI 必须走代理、DeepSeek 和本地假上游必须直连。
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
    with pytest.raises(ConfigError, match="tier 必须是正整数"):
        GatewayConfig.load(config)


# ────────────────────────────────────────────────────────── load_env_file

def test_env_file_loads_and_strips_export_and_quotes(tmp_path, monkeypatch):
    monkeypatch.delenv("LG_T_A", raising=False)
    monkeypatch.delenv("LG_T_B", raising=False)
    monkeypatch.delenv("LG_T_C", raising=False)
    f = tmp_path / "creds.env"
    f.write_text(
        "# 注释行\n"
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
    """真实环境优先于文件 —— dotenv 的标准语义，也是 `K=v cmd` 临时覆盖的前提。"""
    monkeypatch.setenv("LG_T_KEEP", "from_shell")
    f = tmp_path / "creds.env"
    f.write_text("LG_T_KEEP=from_file\n", encoding="utf-8")
    assert load_env_file(f) == 0                      # 一个都没载入
    assert __import__("os").environ["LG_T_KEEP"] == "from_shell"


def test_env_file_missing_path_raises_instead_of_silently_skipping(tmp_path):
    """文件不存在必须报错。静默跳过会让「key 全都没载入」表现成「调用时才 401」，
    那是排查成本最高的一种失败。"""
    with pytest.raises(ConfigError, match="不存在"):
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
    """中间这一档不能省：全局配了代理时，本地假上游和国内渠道必须能明确说
    「我不要代理」，否则调本地 mock 会被推去撞代理。"""
    assert _resolve_proxy(raw, "http://global:1") is None


def test_proxy_false_bool_means_direct():
    assert _resolve_proxy(False, "http://global:1") is None


def test_proxy_explicit_string_wins_over_global():
    assert _resolve_proxy("http://mine:2", "http://global:1") == "http://mine:2"


# ────────────────────────────────────────────────────────── _parse_headers

def test_headers_absent_is_empty_mapping():
    assert _parse_headers("p", None) == {}


def test_headers_accepts_scalars_and_stringifies_them():
    """YAML 里 `x-retry: 3` 会读成 int。载入时统一成字符串，
    免得出站才炸 —— httpx 对非字符串头是直接抛的。"""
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
    """值写成 mapping/list 是**配置写错了**，不是「顺便支持一下」。
    bool 要单独拦：它虽是 int 的子类，但 `x-flag: true` 几乎总是写错了键。"""
    with pytest.raises(ConfigError, match="标量"):
        _parse_headers("p", {"x-a": bad})


# ────────────────────────────────────────────────────────── 端到端：一份配置解析出按渠道的代理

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
    assert cfg.providers["needs_proxy"].proxy == "http://127.0.0.1:7890"   # 自己声明
    assert cfg.providers["forced_direct"].proxy is None                    # 显式直连，压过全局
    assert cfg.providers["inherits_global"].proxy == "http://global:1"     # 继承全局


def test_base_url_keeps_host_root_without_trailing_slash(tmp_path, monkeypatch):
    """适配器用 base_url + '/v1/chat/completions' 拼 URL ⇒ base_url 必须停在主机根。
    写成 'https://api.openai.com/' 会拼出双斜杠；写成 '.../v1' 会拼出 /v1/v1/...。"""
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
    """settings.env_file 必须真的把变量载进 os.environ，否则 check 会报「key OK」
    而 serve/probe 报未设置 —— 两边读数不一致是最难查的一类假绿。"""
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


# ────────────────────────────────────────────────────────── 控制面：量化调度与到期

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
    """control 段的量化旋钮 + provider 级覆盖。

    ⛔ 缺省必须是**关**（0.0）：这两条一旦有非零默认值，所有既有部署的选择行为
    会在升级那一刻整体换掉，而且没有任何一处会报错。
    """
    cfg = load_min(
        tmp_path, monkeypatch,
        a_extra="    activation_quantum: 0.25\n    fragment_floor: 0.4\n",
        control="\ncontrol:\n  activation_quantum: 0.2\n  fragment_floor: 0.5\n",
    )
    assert (cfg.control.activation_quantum, cfg.control.fragment_floor) == (0.2, 0.5)
    # 渠道自己声明的压过全局
    assert cfg.providers["a"].activation_quantum == 0.25
    assert cfg.providers["a"].fragment_floor == 0.4

    bare = load_min(tmp_path, monkeypatch)
    assert (bare.control.activation_quantum, bare.control.fragment_floor) == (0.0, 0.5)
    assert bare.providers["a"].activation_quantum is None


@pytest.mark.parametrize(
    "control, a_extra, match",
    [
        # 量子 > 1 ⇒ 一个块比最大窗口还大 ⇒ 谁都凑不出完整块 ⇒ 池子静默全废
        ("\ncontrol:\n  activation_quantum: 1.5\n", "", "activation_quantum"),
        ("\ncontrol:\n  activation_quantum: -0.1\n", "", "activation_quantum"),
        ("\ncontrol:\n  fragment_floor: 0\n", "", "fragment_floor"),
        ("\ncontrol:\n  fragment_floor: 1.5\n", "", "fragment_floor"),
        # 渠道级走的是**同一对**谓词，不是各写一份
        ("", "    activation_quantum: 2\n", "provider a: activation_quantum"),
        ("", "    fragment_floor: 0\n", "provider a: fragment_floor"),
    ],
)
def test_out_of_range_quantization_knobs_are_rejected(tmp_path, monkeypatch, control, a_extra, match):
    """越界值必须在**载入时**炸，不能等到「为什么一直在用兜底」。"""
    with pytest.raises(ConfigError, match=match):
        load_min(tmp_path, monkeypatch, a_extra=a_extra, control=control)


def test_a_typo_in_a_quantization_key_is_not_silently_dropped(tmp_path, monkeypatch):
    """`activation_quantium` 被静默丢掉 ⇒ 行为与配置看起来不一致，最难查的那一类。"""
    with pytest.raises(ConfigError, match="未知键"):
        load_min(tmp_path, monkeypatch, control="\ncontrol:\n  activation_quantium: 0.2\n")


def test_provider_expires_at_accepts_iso_and_epoch(tmp_path, monkeypatch):
    """到期时刻只认一个解析器（types.parse_moment），两种写法都要落到同一刻。

    ⚠️ "Z" 是手写处理的：`datetime.fromisoformat` 要到 3.11 才认它，而本仓
    requires-python >= 3.10 ⇒ 在开发机的 3.14 上恰好能跑，只在别人的 3.10 上炸。
    这里把两种写法钉在同一刻上，正是为了让那个洞无法再溜过去。
    """
    iso = load_min(tmp_path, monkeypatch, a_extra="    expires_at: 2026-11-01T00:00:00Z\n")
    epoch = load_min(tmp_path, monkeypatch, a_extra="    expires_at: 1793491200\n")
    assert iso.providers["a"].expires_at == 1793491200.0
    assert epoch.providers["a"].expires_at == 1793491200.0

    none = load_min(tmp_path, monkeypatch, a_extra="    expires_at: null\n")
    assert none.providers["a"].expires_at is None


def test_provider_expires_at_rejects_a_non_moment(tmp_path, monkeypatch):
    with pytest.raises(ConfigError, match="expires_at"):
        load_min(tmp_path, monkeypatch, a_extra="    expires_at: 下个月\n")
