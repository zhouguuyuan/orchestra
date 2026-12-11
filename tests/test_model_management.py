"""前端手动增删模型：候选配置的安全读写 + HTTP 契约。

⛔ 这些用例永不触碰真实 `staging/` 或 `config/` 候选：每个用例都在 `tmp_path`
里造小型假配置，并把候选路径注入 `create_app`。发布链（stage.sh）不在测试范围内，
测试只证明「候选被安全改写、运行中配置与生产 YAML 一个字节都没动」。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import multiprocessing
import os
import stat
from pathlib import Path

import httpx
import pytest
import yaml

from orchestra import model_management
from orchestra.app import create_app
from orchestra.config import GatewayConfig

BASE_YAML = """\
providers:
  alpha:
    adapter: openai_compatible
    base_url: http://127.0.0.1:9
    api_key_env: ALPHA_KEY
    cache_domain: alpha
    models:
      m1: {}
      shared: {}
  beta:
    adapter: anthropic
    base_url: http://127.0.0.1:9
    api_key_env: BETA_KEY
    cache_domain: beta
    models:
      b1: {}
      shared: {}
model_aliases:
  smart: [alpha/m1]
  shared-alpha: [alpha/shared]
  shared-beta: [beta/shared]
"""

SOLO_YAML = """\
providers:
  solo:
    adapter: openai_compatible
    base_url: http://127.0.0.1:9
    api_key_env: SOLO_KEY
    cache_domain: solo
    models:
      only: {}
model_aliases:
  solo-alias: [solo/only]
"""

CPA_YAML = """\
providers:
  cpa:
    adapter: openai_compatible
    base_url: http://127.0.0.1:9
    api_key_env: CPA_KEY
    cache_domain: cpa
    cliproxy:
      group: cpa
      accounts:
        acc: auth.json
    usage:
      path: /v1/usage
      format: cpa_antigravity
      auth: bearer
      auth_env: CPA_ADMIN_KEY
      window_map: {quota: quota}
    models:
      gpt-6.1-sol: {}
model_aliases:
  gpt: [cpa/gpt-6.1-sol]
"""


# YAML 锚点负控：safe_load 会让锚点两侧**共享同一个对象**。写入一个分支时，
# 未经 copy-on-write 的实现会把改动泄漏到另一个分支。
SHARED_ALIAS_YAML = BASE_YAML.replace(
    "model_aliases:\n"
    "  smart: [alpha/m1]\n",
    "model_aliases:\n"
    "  smart: &pool\n"
    "    - alpha/m1\n"
    "  backup: *pool\n",
)

SHARED_PROVIDER_SPEC_YAML = """\
providers:
  alpha: &alpha_spec
    adapter: openai_compatible
    base_url: http://127.0.0.1:9
    api_key_env: ALPHA_KEY
    cache_domain: alpha
    models:
      m1: {}
      shared: {}
  beta: *alpha_spec
model_aliases:
  smart: [alpha/m1]
  beta-alias: [beta/m1]
"""

SHARED_PROVIDER_MODELS_YAML = """\
providers:
  alpha:
    adapter: openai_compatible
    base_url: http://127.0.0.1:9
    api_key_env: ALPHA_KEY
    cache_domain: alpha
    models: &shared_models
      m1: {}
  beta:
    adapter: anthropic
    base_url: http://127.0.0.1:9
    api_key_env: BETA_KEY
    cache_domain: beta
    models: *shared_models
model_aliases:
  smart: [alpha/m1]
  beta-alias: [beta/m1]
"""


class Harness:
    """临时 live 配置 + 临时候选 + 注入路径的 app。"""

    def __init__(
        self,
        tmp_path: Path,
        *,
        source_text: str = BASE_YAML,
        candidate_text: str | None = None,
        candidate_exists: bool = True,
    ) -> None:
        self.tmp = Path(tmp_path)
        self.live = self.tmp / "config" / "providers.live.yaml"
        self.live.parent.mkdir(parents=True, exist_ok=True)
        self.live.write_text(source_text, encoding="utf-8")

        self.candidate = self.tmp / "staging" / "providers.candidate.yaml"
        self.candidate.parent.mkdir(parents=True, exist_ok=True)
        if candidate_exists:
            text = source_text if candidate_text is None else candidate_text
            self.candidate.write_text(text, encoding="utf-8")

        self.cfg = GatewayConfig.load(self.live)
        self.app = create_app(
            self.cfg,
            str(self.tmp / "ledger.db"),
            model_candidate_path=self.candidate,
        )

    @property
    def live_bytes(self) -> bytes:
        return self.live.read_bytes()

    @property
    def candidate_bytes(self) -> bytes:
        return self.candidate.read_bytes()

    def revision(self, data: bytes | None = None) -> str:
        payload = self.candidate.read_bytes() if data is None else data
        return hashlib.sha256(payload).hexdigest()

    async def request(
        self,
        method: str,
        *,
        body: dict | list | None = None,
        content: bytes | None = None,
        headers: dict | None = None,
        raise_app_exceptions: bool = True,
    ) -> httpx.Response:
        transport = httpx.ASGITransport(
            app=self.app, raise_app_exceptions=raise_app_exceptions
        )
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            kwargs: dict = {}
            if body is not None:
                kwargs["json"] = body
            if content is not None:
                kwargs["content"] = content
            if headers is not None:
                kwargs["headers"] = headers
            return await client.request(method, "/admin/model-config", **kwargs)


def run(coro):
    return asyncio.run(coro)


def _concurrent_add_worker(
    path, source_path, revision, model, alias, barrier, queue
):
    """真实多进程写者：只走本地候选文件与本地校验子进程，不碰任何 API。"""
    store = model_management.ModelCandidateStore(path, source_path)
    running = {"providers": [], "aliases": {}}
    try:
        barrier.wait(timeout=30)
        data = store.add(running, "alpha", model, alias, revision)
    except model_management.ModelConfigError as exc:
        queue.put({"ok": False, "status": exc.status})
    except Exception as exc:  # noqa: BLE001 —— 负控要把真实失败原样报出来
        queue.put({"ok": False, "status": -1, "type": type(exc).__name__})
    else:
        queue.put({"ok": True, "status": 200, "revision": data["revision"]})


def add_body(provider: str, model: str, alias: str, revision: str) -> dict:
    return {
        "provider": provider,
        "model": model,
        "alias": alias,
        "revision": revision,
    }


# --------------------------------------------------------------------------- GET


def test_get_reports_running_and_candidate_without_config_or_secrets(tmp_path):
    h = Harness(tmp_path)
    res = run(h.request("GET"))

    assert res.status_code == 200
    data = res.json()
    assert data["revision"] == h.revision()
    assert data["candidate_error"] is None
    assert data["candidate_initialized_from_live"] is False

    running_providers = {row["id"]: row["models"] for row in data["running"]["providers"]}
    assert running_providers == {
        "alpha": ["m1", "shared"],
        "beta": ["b1", "shared"],
    }
    candidate_providers = {row["id"]: row["models"] for row in data["candidate"]["providers"]}
    assert candidate_providers == running_providers
    assert data["candidate"]["aliases"]["smart"] == [
        {"provider": "alpha", "model": "m1"}
    ]
    assert data["diff"] == {"providers": [], "aliases": [], "changed": False}

    text = res.text
    for forbidden in (
        "ALPHA_KEY",
        "BETA_KEY",
        "api_key_env",
        "base_url",
        "http://127.0.0.1:9",
        "model_aliases",
    ):
        assert forbidden not in text


def test_get_and_polling_never_write_candidate_or_live(tmp_path):
    h = Harness(tmp_path)
    before_candidate = h.candidate_bytes
    before_live = h.live_bytes

    for _ in range(3):
        res = run(h.request("GET"))
        assert res.status_code == 200

    assert h.candidate_bytes == before_candidate
    assert h.live_bytes == before_live


# --------------------------------------------------------------------------- 增


def test_add_persists_only_to_candidate_and_keeps_running_config_unchanged(tmp_path):
    h = Harness(tmp_path)
    before_live = h.live_bytes
    old_revision = h.revision()

    res = run(
        h.request(
            "POST",
            body=add_body("alpha", "m2", "smart", old_revision),
        )
    )

    assert res.status_code == 200
    data = res.json()
    assert data["saved"] is True
    assert data["published"] is False
    assert data["notice"] == "候选已保存，运行中未变"
    assert data["revision"] == h.revision()
    assert data["revision"] != old_revision

    # 候选：新增模型用空 ModelSpec（不擅自声明 capabilities），alias 追加且不重复。
    candidate_cfg = GatewayConfig.load(h.candidate)
    assert set(candidate_cfg.providers["alpha"].models) == {"m1", "m2", "shared"}
    model = candidate_cfg.providers["alpha"].models["m2"]
    assert model.capabilities == frozenset()
    assert model.context == 0
    assert candidate_cfg.aliases["smart"].targets == (
        ("alpha", "m1"),
        ("alpha", "m2"),
    )
    # 其他 provider / alias 不被动。
    assert set(candidate_cfg.providers["beta"].models) == {"b1", "shared"}
    assert candidate_cfg.aliases["shared-alpha"].targets == (("alpha", "shared"),)

    # 运行中的 cfg 与生产 YAML 均未改变。
    assert set(h.cfg.providers["alpha"].models) == {"m1", "shared"}
    assert h.cfg.aliases["smart"].targets == (("alpha", "m1"),)
    assert h.live_bytes == before_live

    # 响应报告未发布差异，但运行中快照保持旧值。
    assert data["diff"]["changed"] is True
    assert {"id": "alpha", "added": ["m2"], "removed": []} in data["diff"]["providers"]
    running_alpha = next(
        row for row in data["running"]["providers"] if row["id"] == "alpha"
    )
    assert running_alpha["models"] == ["m1", "shared"]


def test_new_alias_is_explicit_and_does_not_touch_existing_pools(tmp_path):
    h = Harness(tmp_path)
    before_alias = GatewayConfig.load(h.candidate).aliases["smart"].targets

    res = run(
        h.request(
            "POST",
            body=add_body("beta", "b2", "manual-entry", h.revision()),
        )
    )

    assert res.status_code == 200
    candidate_cfg = GatewayConfig.load(h.candidate)
    assert candidate_cfg.aliases["manual-entry"].targets == (("beta", "b2"),)
    # ⛔ 不自动加入 smart / Superior / Subordinate 等现有池。
    assert candidate_cfg.aliases["smart"].targets == before_alias
    assert "manual-entry" not in h.cfg.aliases  # 运行中的 cfg 不变
    assert "manual-entry" in candidate_cfg.aliases


def test_add_model_to_other_provider_does_not_touch_same_named_model(tmp_path):
    h = Harness(tmp_path)

    res = run(
        h.request(
            "POST",
            body=add_body("alpha", "beta-only", "shared-alpha", h.revision()),
        )
    )

    assert res.status_code == 200
    candidate_cfg = GatewayConfig.load(h.candidate)
    assert "beta-only" in candidate_cfg.providers["alpha"].models
    assert "beta-only" not in candidate_cfg.providers["beta"].models
    assert candidate_cfg.aliases["shared-beta"].targets == (("beta", "shared"),)


def test_add_copies_shared_alias_list_before_appending(tmp_path):
    """alias 锚点共享 list：只改 smart，不能把 backup 一起 append。"""
    h = Harness(tmp_path, source_text=SHARED_ALIAS_YAML)
    raw_before = yaml.safe_load(h.candidate.read_text(encoding="utf-8"))
    assert (
        raw_before["model_aliases"]["smart"]
        is raw_before["model_aliases"]["backup"]
    )

    res = run(
        h.request(
            "POST",
            body=add_body("alpha", "m2", "smart", h.revision()),
        )
    )

    assert res.status_code == 200
    candidate_cfg = GatewayConfig.load(h.candidate)
    assert candidate_cfg.aliases["smart"].targets == (
        ("alpha", "m1"),
        ("alpha", "m2"),
    )
    # 未选中的池保持原值（共享对象不得被 append 污染）。
    assert candidate_cfg.aliases["backup"].targets == (("alpha", "m1"),)
    raw = yaml.safe_load(h.candidate.read_text(encoding="utf-8"))
    assert raw["model_aliases"]["backup"] == ["alpha/m1"]


@pytest.mark.parametrize(
    ("source_text", "untouched_models"),
    [
        (SHARED_PROVIDER_SPEC_YAML, {"m1", "shared"}),
        (SHARED_PROVIDER_MODELS_YAML, {"m1"}),
    ],
    ids=["shared-provider-spec", "shared-provider-models"],
)
def test_add_copies_shared_provider_nodes_before_mutating(
    tmp_path, source_text, untouched_models
):
    """provider 共享 spec 或 models：只改 alpha，beta 的渠道与模型必须不变。"""
    h = Harness(tmp_path, source_text=source_text)

    res = run(
        h.request(
            "POST",
            body=add_body("alpha", "m2", "smart", h.revision()),
        )
    )

    assert res.status_code == 200
    candidate_cfg = GatewayConfig.load(h.candidate)
    assert set(candidate_cfg.providers["alpha"].models) == untouched_models | {"m2"}
    assert set(candidate_cfg.providers["beta"].models) == untouched_models
    assert candidate_cfg.aliases["beta-alias"].targets == (("beta", "m1"),)


# --------------------------------------------------------------------------- 删


def test_delete_cleans_alias_references_and_only_the_target_provider(tmp_path):
    h = Harness(tmp_path)
    before_live = h.live_bytes

    res = run(
        h.request(
            "DELETE",
            body={
                "provider": "alpha",
                "model": "shared",
                "revision": h.revision(),
            },
        )
    )

    assert res.status_code == 200
    data = res.json()
    assert data["notice"] == "候选已保存，运行中未变"

    candidate_cfg = GatewayConfig.load(h.candidate)
    assert set(candidate_cfg.providers["alpha"].models) == {"m1"}
    # 同名模型在另一个 provider 上必须原样保留。
    assert "shared" in candidate_cfg.providers["beta"].models
    assert candidate_cfg.aliases["shared-beta"].targets == (("beta", "shared"),)
    # 指向被删模型的 alias 清空后删除；仍有目标的 alias 不动。
    assert "shared-alpha" not in candidate_cfg.aliases
    assert candidate_cfg.aliases["smart"].targets == (("alpha", "m1"),)
    assert h.live_bytes == before_live


def test_delete_keeps_alias_when_other_targets_remain(tmp_path):
    multi = BASE_YAML.replace(
        "model_aliases:\n"
        "  smart: [alpha/m1]\n",
        "model_aliases:\n"
        "  smart: [alpha/m1, beta/b1]\n",
    )
    h = Harness(tmp_path, candidate_text=multi)
    GatewayConfig.load(h.candidate)  # 基线自检

    res = run(
        h.request(
            "DELETE",
            body={"provider": "alpha", "model": "m1", "revision": h.revision()},
        )
    )

    assert res.status_code == 200
    candidate_cfg = GatewayConfig.load(h.candidate)
    assert candidate_cfg.aliases["smart"].targets == (("beta", "b1"),)


def test_delete_last_model_is_422_and_bytes_are_unchanged(tmp_path):
    h = Harness(tmp_path, source_text=SOLO_YAML)
    before_candidate = h.candidate_bytes
    before_live = h.live_bytes

    res = run(
        h.request(
            "DELETE",
            body={"provider": "solo", "model": "only", "revision": h.revision()},
        )
    )

    assert res.status_code == 422
    assert "未声明任何模型" in res.json()["detail"]
    assert h.candidate_bytes == before_candidate
    assert h.live_bytes == before_live


def test_delete_that_would_leave_no_alias_is_422_and_bytes_unchanged(tmp_path):
    two_models = SOLO_YAML.replace(
        "    models:\n      only: {}\n",
        "    models:\n      only: {}\n      spare: {}\n",
    )
    h = Harness(tmp_path, source_text=two_models)
    before_candidate = h.candidate_bytes

    res = run(
        h.request(
            "DELETE",
            body={"provider": "solo", "model": "only", "revision": h.revision()},
        )
    )

    assert res.status_code == 422
    assert "至少需要一个 model_aliases 条目" in res.json()["detail"]
    assert h.candidate_bytes == before_candidate


# --------------------------------------------------------------------------- 冲突 / 校验


def test_duplicate_model_is_409_and_candidate_unchanged(tmp_path):
    h = Harness(tmp_path)
    before = h.candidate_bytes

    res = run(
        h.request(
            "POST",
            body=add_body("alpha", "m1", "smart", h.revision()),
        )
    )

    assert res.status_code == 409
    assert "模型已存在" in res.json()["detail"]
    assert h.candidate_bytes == before


def test_duplicate_alias_target_is_409_before_any_mutation(tmp_path):
    # 人为造一个「alias 已指向 m2、但 m2 不在 provider.models 里」的候选：
    # 写入前的 alias 去重必须拦住它，不能先改结构再靠校验失败回滚。
    inconsistent = BASE_YAML.replace(
        "  smart: [alpha/m1]\n",
        "  smart: [alpha/m1, alpha/m2]\n",
    )
    h = Harness(tmp_path, candidate_text=inconsistent)
    before = h.candidate_bytes

    res = run(
        h.request(
            "POST",
            body=add_body("alpha", "m2", "smart", h.revision()),
        )
    )

    assert res.status_code == 409
    assert "已指向" in res.json()["detail"]
    assert h.candidate_bytes == before


def test_stale_revision_is_409_and_does_not_overwrite(tmp_path):
    h = Harness(tmp_path)
    stale = h.revision()
    before_live = h.live_bytes
    # 模拟另一次已成功的候选修改。
    h.candidate.write_text(
        h.candidate.read_text(encoding="utf-8") + "\n# 另一个写者\n",
        encoding="utf-8",
    )
    after_other_writer = h.candidate_bytes

    res = run(
        h.request(
            "POST",
            body=add_body("alpha", "m2", "smart", stale),
        )
    )

    assert res.status_code == 409
    assert "revision 冲突" in res.json()["detail"]
    assert h.candidate_bytes == after_other_writer
    assert h.live_bytes == before_live


def test_candidate_lock_is_reusable_and_private(tmp_path):
    h = Harness(tmp_path)
    before = h.candidate_bytes
    lock_path = h.candidate.with_name(h.candidate.name + ".lock")
    # 未知文件（例如运维手工放置的标记）不得被锁逻辑删除。
    marker = h.candidate.with_name("keep-me.txt")
    marker.write_text("keep", encoding="utf-8")

    with model_management.candidate_lock(h.candidate):
        assert lock_path.is_file()
        assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600

    assert h.candidate_bytes == before
    assert marker.read_text(encoding="utf-8") == "keep"


def test_two_processes_with_same_revision_leave_one_winner(tmp_path):
    """真实本地多进程并发：同一 revision 只能一成功一 409，且不丢更新。"""
    h = Harness(tmp_path)
    revision = h.revision()
    ctx = multiprocessing.get_context("fork")
    barrier = ctx.Barrier(2)
    queue = ctx.Queue()
    specs = [("m2", "smart"), ("m3", "smart")]
    procs = [
        ctx.Process(
            target=_concurrent_add_worker,
            args=(
                str(h.candidate),
                str(h.live),
                revision,
                model,
                alias,
                barrier,
                queue,
            ),
        )
        for model, alias in specs
    ]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(timeout=60)
    assert [proc.exitcode for proc in procs] == [0, 0]

    results = [queue.get(timeout=10) for _ in procs]
    assert sorted(result["status"] for result in results) == [200, 409]

    winner = next(result for result in results if result["status"] == 200)
    assert h.revision() == winner["revision"]

    candidate_cfg = GatewayConfig.load(h.candidate)
    models = set(candidate_cfg.providers["alpha"].models)
    assert models in ({"m1", "m2", "shared"}, {"m1", "m3", "shared"})
    winner_model = "m2" if "m2" in models else "m3"
    loser_model = "m3" if winner_model == "m2" else "m2"
    assert loser_model not in models
    assert candidate_cfg.aliases["smart"].targets == (
        ("alpha", "m1"),
        ("alpha", winner_model),
    )


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"provider": "", "model": "m", "alias": "a", "revision": "x" * 64}, "provider 必须是非空字符串"),
        ({"provider": "alpha", "model": "m 2", "alias": "a", "revision": "x" * 64}, "model 不能包含空白"),
        ({"provider": "alpha", "model": "m\n2", "alias": "a", "revision": "x" * 64}, "model 不能包含控制字符"),
        ({"provider": "alpha", "model": "m", "alias": "a/b", "revision": "x" * 64}, "alias 不能包含 /"),
        ({"provider": "alpha", "model": "m" * 257, "alias": "a", "revision": "x" * 64}, "model 长度不能超过 256"),
    ],
)
def test_name_validation_is_422_and_never_writes(tmp_path, body, expected):
    h = Harness(tmp_path)
    before = h.candidate_bytes

    res = run(h.request("POST", body=body))

    assert res.status_code == 422
    assert expected in res.json()["detail"]
    assert h.candidate_bytes == before


def test_unknown_provider_and_model_return_404(tmp_path):
    h = Harness(tmp_path)
    revision = h.revision()

    res = run(h.request("POST", body=add_body("nope", "m", "smart", revision)))
    assert res.status_code == 404
    assert "未知 provider" in res.json()["detail"]

    res = run(h.request("DELETE", body={"provider": "nope", "model": "m", "revision": revision}))
    assert res.status_code == 404

    res = run(h.request("DELETE", body={"provider": "alpha", "model": "nope", "revision": revision}))
    assert res.status_code == 404
    assert "模型不存在" in res.json()["detail"]


def test_cross_origin_and_non_json_writes_are_rejected(tmp_path):
    h = Harness(tmp_path)
    body = add_body("alpha", "m2", "smart", h.revision())

    res = run(h.request("POST", body=body, headers={"Origin": "http://evil.example"}))
    assert res.status_code == 403
    assert "跨源" in res.json()["detail"]

    res = run(
        h.request(
            "POST",
            content=json.dumps(body).encode(),
            headers={"Content-Type": "text/plain"},
        )
    )
    assert res.status_code == 415
    assert "application/json" in res.json()["detail"]

    # 同源请求正常放行（证明上面的 403 不是「有 Origin 就拒」的假保护）。
    res = run(h.request("POST", body=body, headers={"Origin": "http://testserver"}))
    assert res.status_code == 200


@pytest.mark.parametrize(
    "kwargs",
    [
        {"content": b"{not json", "headers": {"Content-Type": "application/json"}},
        {"body": {"provider": "alpha", "model": "m2", "alias": "smart"}},
        {
            "body": {
                "provider": "alpha",
                "model": "m2",
                "alias": "smart",
                "revision": "x" * 64,
                "path": "/tmp/evil.yaml",
            }
        },
        {"body": {"provider": 1, "model": "m2", "alias": "smart", "revision": "x" * 64}},
    ],
)
def test_strict_json_body_is_422_without_writing(tmp_path, kwargs):
    h = Harness(tmp_path)
    before = h.candidate_bytes

    res = run(h.request("POST", **kwargs))

    assert res.status_code == 422
    assert h.candidate_bytes == before


def test_cpa_single_model_constraint_returns_readable_422_and_keeps_bytes(tmp_path):
    h = Harness(tmp_path, source_text=CPA_YAML)
    before_candidate = h.candidate_bytes
    before_live = h.live_bytes

    res = run(
        h.request(
            "POST",
            body=add_body("cpa", "gpt-6.1-max", "gpt", h.revision()),
        )
    )

    assert res.status_code == 422
    detail = res.json()["detail"]
    assert "cpa_antigravity" in detail
    assert "拆成同 cliproxy.group 的独立模型 provider" in detail
    assert h.candidate_bytes == before_candidate
    assert h.live_bytes == before_live


def test_validation_is_isolated_and_does_not_pollute_parent_env(tmp_path, monkeypatch):
    """候选里的 env_file 只能在校验子进程生效，父进程环境/cfg/候选字节全不变。"""
    probe_name = "LLM_GATEWAY_VALIDATION_ISOLATION_PROBE"
    probe_value = "PROBE-VALUE-MUST-NOT-LEAK-20261107"
    monkeypatch.delenv(probe_name, raising=False)
    probe_env = tmp_path / "probe.env"
    probe_env.write_text(f"{probe_name}={probe_value}\n", encoding="utf-8")

    # ⛔ 探针只放进**候选**；live 配置保持干净，否则 Harness 自己就会载入它。
    candidate = CPA_YAML.replace(
        "providers:\n",
        f'settings:\n  env_file: "{probe_env}"\nproviders:\n',
        1,
    )
    h = Harness(tmp_path, source_text=CPA_YAML, candidate_text=candidate)
    before_candidate = h.candidate_bytes
    before_live = h.live_bytes
    before_running = model_management.running_snapshot(h.cfg)

    res = run(
        h.request(
            "POST",
            body=add_body("cpa", "gpt-6.1-max", "gpt", h.revision()),
        )
    )

    assert res.status_code == 422
    detail = res.json()["detail"]
    assert "cpa_antigravity" in detail
    assert "拆成同 cliproxy.group 的独立模型 provider" in detail
    assert probe_name not in os.environ
    assert probe_value not in res.text
    assert "127.0.0.1:9" not in res.text
    assert h.candidate_bytes == before_candidate
    assert h.live_bytes == before_live
    assert model_management.running_snapshot(h.cfg) == before_running


def test_parse_errors_never_echo_raw_exception_secret_or_base_url(tmp_path, monkeypatch):
    """PyYAML 原文可能带源码行；GET/POST 都只能返回白名单消息。"""
    h = Harness(tmp_path)
    secret = "sk-LEAK-MARKER-20261107-UNIQUE"
    raw_exception = (
        f"line 1, column 1: {secret} base_url: http://127.0.0.1:9"
    )

    def boom(_text):
        raise yaml.YAMLError(raw_exception)

    monkeypatch.setattr(model_management.yaml, "safe_load", boom)

    res = run(h.request("GET"))
    assert res.status_code == 200
    data = res.json()
    assert data["candidate"] is None
    assert "YAML" in data["candidate_error"]
    assert secret not in res.text
    assert "127.0.0.1:9" not in res.text

    res = run(
        h.request(
            "POST",
            body=add_body("alpha", "m2", "smart", h.revision()),
        )
    )
    assert res.status_code == 422
    assert "YAML" in res.json()["detail"]
    assert secret not in res.text
    assert "127.0.0.1:9" not in res.text


def test_write_failure_keeps_bytes_and_cleans_own_temp_file(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    before = h.candidate_bytes

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(model_management.os, "replace", boom)

    res = run(
        h.request(
            "POST",
            body=add_body("alpha", "m2", "smart", h.revision()),
        )
    )

    assert res.status_code == 500
    assert "候选写入失败" in res.json()["detail"]
    assert h.candidate_bytes == before
    assert list((tmp_path / "staging").glob(".providers-candidate-*")) == []
    assert h.live_bytes == h.live.read_bytes()


# --------------------------------------------------------------------------- 缺失 / 坏候选


def test_missing_candidate_is_initialized_from_live_read_only(tmp_path):
    h = Harness(tmp_path, candidate_exists=False)
    assert not h.candidate.exists()
    before_live = h.live_bytes

    res = run(h.request("GET"))
    assert res.status_code == 200
    data = res.json()
    assert data["candidate_initialized_from_live"] is True
    assert data["revision"] == h.revision(before_live)
    assert data["candidate"]["providers"] == data["running"]["providers"]
    # 只读初始化：GET 不得创建候选文件。
    assert not h.candidate.exists()
    assert h.live_bytes == before_live

    res = run(
        h.request(
            "POST",
            body=add_body("alpha", "m2", "smart", data["revision"]),
        )
    )
    assert res.status_code == 200
    assert h.candidate.exists()
    assert h.live_bytes == before_live
    candidate_cfg = GatewayConfig.load(h.candidate)
    assert "m2" in candidate_cfg.providers["alpha"].models


def test_unreadable_candidate_is_reported_and_writes_are_refused(tmp_path):
    broken = "providers: [unclosed\n"
    h = Harness(tmp_path, candidate_text=broken)
    before = h.candidate_bytes

    res = run(h.request("GET"))
    assert res.status_code == 200
    data = res.json()
    assert data["candidate"] is None
    assert "YAML" in data["candidate_error"]
    assert data["revision"] == h.revision()

    res = run(
        h.request(
            "POST",
            body=add_body("alpha", "m2", "smart", data["revision"]),
        )
    )
    assert res.status_code == 422
    assert h.candidate_bytes == before
