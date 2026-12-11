#!/usr/bin/env python3
"""CPA 发布链的**绑定判据**：让 `stage.sh verify` 与 `stage.sh promote` 消费同一份证据。

本模块只回答一个问题：*这份 `cpa_verify.py run` 的 JSON 证据，是否仍然绑定
当前候选配置、当前 CPA binary/config、当前 manifest，且每个必需用例都真实
PASS？* 它不启动服务、不连 CPA/账号、不读 `settings.env_files`、不输出配置
正文或 key，也不复制 `cpa_verify.py` 的协议解析。

判据来源（全部是本地 owner 产物）：

* verify receipt（`staging/results/verify-*.txt`）里的
  `cpa_manifest` / `cpa_manifest_sha256` / `cpa_evidence` / `cpa_evidence_sha256`；
* `cpa_verify.py run --cpa-manifest` 生成的 JSON 证据（`result` / `required` /
  `cases` / `cpa_manifest`）；
* runtime 公开 manifest（`binary_path`、`binary_sha256`、`config_path`、
  `config_sha256`、`port`、`google.accounts`、`auth_identity_sha256`、`created_at`）；
* 当前候选 YAML 的 `provider.cliproxy` 段。

异常只携带**稳定机器类别**与下一步，不携带文件内容。CLI 退出码：0 = 通过，
1 = 绑定/读取不成立，2 = 参数错误；`needs-cpa` 用 0 = 需要 CPA 证据，
3 = 普通候选（无 cliproxy）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from orchestra.quota.ledger import read_disabled_providers

try:
    from staging import cpa_ops as _cpa_ops
except ImportError:  # pragma: no cover - direct staging/ import fallback
    import cpa_ops as _cpa_ops  # type: ignore[no-redef]

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
#: 生产网关 / Antigravity / 旧 CPA 入口：manifest 不允许声明这些端口。
FORBIDDEN_PORTS = frozenset({8000, 8080, 8317})

#: 默认下一步：只给类别与动作，不复述任何文件内容。
_NEXT = {
    "candidate_missing": "确认 --candidate 路径存在后重跑。",
    "candidate_unreadable": "检查候选文件读取权限后重跑。",
    "candidate_invalid": "修正候选 YAML（providers/cliproxy 形状）后重跑 verify。",
    "manifest_missing": "用 runtime checkpoint 生成的公开 manifest 绝对路径重跑 verify --cpa-manifest。",
    "manifest_unreadable": "检查 manifest 读取权限后重跑 verify --cpa-manifest。",
    "manifest_invalid": "manifest 必须是 JSON mapping；重跑 runtime checkpoint。",
    "manifest_field_missing": "manifest 缺少 binary_path/binary_sha256/config_path/config_sha256/port；重跑 runtime checkpoint。",
    "manifest_field_invalid": "manifest 字段类型/格式不合法；重跑 runtime checkpoint。",
    "manifest_port_invalid": "manifest.port 必须是 1-65535 的普通端口。",
    "manifest_port_forbidden": "manifest.port 指向生产/旧入口；使用隔离 runtime 端口并重跑 checkpoint。",
    "manifest_google_missing": "候选含 google cliproxy，但 manifest 缺少 google.accounts；重跑 checkpoint。",
    "manifest_codex_missing": "候选含 codex cliproxy，但 manifest 缺少 codex.accounts；重跑 checkpoint。",
    "binary_missing": "manifest.binary_path 不存在；先 materialize runtime 再重跑 verify。",
    "binary_unreadable": "检查 CPA binary 读取权限后重跑。",
    "binary_sha_mismatch": "CPA binary 已被替换；重跑 runtime checkpoint 与 verify。",
    "config_missing": "manifest.config_path 不存在；先 materialize runtime 再重跑 verify。",
    "config_unreadable": "检查 runtime config 读取权限后重跑。",
    "config_sha_mismatch": "runtime config 已被启动改写/替换；先 checkpoint 固定新 hash，再重跑 verify。",
    "evidence_missing": "先跑 verify --cpa-manifest 生成 JSON 证据。",
    "evidence_unreadable": "检查证据文件读取权限后重跑 verify。",
    "evidence_invalid": "证据不是合法 JSON mapping / 含重复用例；重跑 cpa_verify run。",
    "evidence_sha_mismatch": "证据文件与 receipt 记录的 SHA 不一致；重跑 verify。",
    "evidence_result_not_pass": "cpa_verify 结果为 FAIL；修复失败腿后重跑 verify。",
    "evidence_candidate_mismatch": "证据属于旧候选；对当前候选重跑 verify --cpa-manifest。",
    "evidence_manifest_missing": "证据未绑定 manifest；重跑 verify --cpa-manifest。",
    "evidence_manifest_mismatch": "证据绑定的 manifest/binary/config/port 与当前不一致；重跑 verify。",
    "evidence_required_missing": "证据 required 缺少当前候选的 plan 腿；重跑完整 cpa_verify run。",
    "evidence_required_not_pass": "必需用例未 PASS（或身份不符）；修复后重跑 verify。",
    "evidence_not_run": "必需用例 not_run（deadline/未执行）；重跑 verify。",
    "evidence_identity_mismatch": "用例观测 provider/model 与目标不符；修复路由后重跑 verify。",
    "receipt_missing": "先跑 verify --cpa-manifest。",
    "receipt_unreadable": "检查 receipt 读取权限。",
    "receipt_invalid": "receipt 格式损坏；重跑 verify。",
    "receipt_result_not_pass": "最近 verify 未 PASS；修复后重跑 verify。",
    "receipt_legacy": "最近 verify 是旧聚合 receipt，不能用于 CPA 迁移；重跑 verify --cpa-manifest。",
    "receipt_path_not_absolute": "receipt 必须记录 manifest/evidence 绝对路径；重跑 verify。",
    "receipt_sha_mismatch": "receipt 记录的 manifest/evidence SHA 与文件不符；重跑 verify。",
    "receipt_candidate_mismatch": "receipt 属于旧候选；对当前候选重跑 verify。",
    "receipt_ambiguous": "receipt 含重复绑定字段；重跑 verify 生成干净 receipt。",
    "cliproxy_base_url_mismatch": "cliproxy provider 的 base_url 必须指向 manifest 的 loopback 端口；修正候选后重跑 verify。",
    "cliproxy_accounts_mismatch": "候选 google cliproxy.accounts 必须等于 manifest enabled accounts 中未排除该腿模型的账号；修正后重跑 verify。",
    "usage": "按 --help 给出 --candidate 与 --receipt 或 --manifest/--evidence。",
}


class BindingError(Exception):
    """绑定判据不成立；只暴露稳定类别与下一步。"""

    def __init__(self, category: str, next_step: str | None = None) -> None:
        self.category = category
        self.next_step = next_step or _NEXT.get(category, "重跑 verify --cpa-manifest。")
        super().__init__(category)

    def __str__(self) -> str:  # noqa: D105 - 固定格式，绝不夹带文件正文
        return f"category={self.category} next={self.next_step}"


class UsageError(BindingError):
    def __init__(self, detail: str = "") -> None:
        super().__init__("usage", _NEXT["usage"] + (f" {detail}" if detail else ""))


# --------------------------------------------------------------------------- 读取


def _sha256_file(path: Path, *, missing: str, unreadable: str) -> str:
    if not path.is_file():
        raise BindingError(missing)
    digest = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        raise BindingError(unreadable) from None
    return digest.hexdigest()


def _load_candidate(path: str | Path) -> tuple[bytes, dict[str, Any]]:
    candidate = Path(path).expanduser()
    if not candidate.is_file():
        raise BindingError("candidate_missing")
    try:
        raw_bytes = candidate.read_bytes()
    except OSError:
        raise BindingError("candidate_unreadable") from None
    try:
        raw = yaml.safe_load(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError):
        raise BindingError("candidate_invalid") from None
    if not isinstance(raw, dict):
        raise BindingError("candidate_invalid")
    providers = raw.get("providers")
    if not isinstance(providers, dict) or not providers:
        raise BindingError("candidate_invalid")
    return raw_bytes, raw


def _load_json_mapping(path: Path, *, missing: str, unreadable: str, invalid: str) -> tuple[bytes, dict[str, Any]]:
    if not path.is_file():
        raise BindingError(missing)
    try:
        data = path.read_bytes()
    except OSError:
        raise BindingError(unreadable) from None
    try:
        raw = json.loads(data)
    except (TypeError, ValueError):
        raise BindingError(invalid) from None
    if not isinstance(raw, dict):
        raise BindingError(invalid)
    return data, raw


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in "0123456789abcdefABCDEF" for ch in value)


# --------------------------------------------------------------------------- manifest


def _nested(manifest: dict[str, Any], container: str, name: str) -> Any:
    nested = manifest.get(container)
    if isinstance(nested, dict):
        for key in (name, name.split("_", 1)[1] if "_" in name else name):
            if key in nested:
                return nested[key]
    return None


def _manifest_field(manifest: dict[str, Any], name: str) -> Any:
    if name in manifest:
        return manifest[name]
    container = "binary" if name.startswith("binary") else "config"
    return _nested(manifest, container, name)


def _coerce_port(value: Any) -> int | None:
    """manifest/e证据里的 port 允许 JSON 数字或纯数字字符串。"""

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _manifest_port(manifest: dict[str, Any]) -> int:
    port = _coerce_port(manifest.get("port"))
    if port is None:
        raise BindingError("manifest_field_invalid")
    if not 1 <= port <= 65535:
        raise BindingError("manifest_port_invalid")
    if port in FORBIDDEN_PORTS:
        raise BindingError("manifest_port_forbidden")
    return port


def _manifest_path(manifest: dict[str, Any], field: str, manifest_dir: Path) -> Path:
    value = _manifest_field(manifest, field)
    if not isinstance(value, str) or not value.strip():
        raise BindingError("manifest_field_missing")
    path = Path(value).expanduser()
    if not path.is_absolute():
        runtime_dir = manifest.get("runtime_dir")
        base = Path(runtime_dir).expanduser() if isinstance(runtime_dir, str) and runtime_dir else manifest_dir
        path = base / path
    return path


def _manifest_google_eligibility(
    manifest: dict[str, Any],
) -> tuple[dict[str, str], dict[str, list[str]]] | None:
    """返回 (enabled accounts, model_exclusions)；manifest 无 google 时为 None。

    ``model_exclusions`` 必须显式存在且与 enabled accounts 同键；缺失或形状
    不符一律 ``manifest_field_invalid``，绝不把「没写」当成「没有排除」。
    """
    google = manifest.get("google")
    if isinstance(google, dict):
        accounts = google.get("accounts")
        exclusions = google.get("model_exclusions")
    else:
        accounts = manifest.get("google.accounts")
        exclusions = manifest.get("google.model_exclusions")
    if accounts is None and exclusions is None:
        return None
    if not isinstance(accounts, dict) or not accounts:
        raise BindingError("manifest_field_invalid")
    for key, value in accounts.items():
        if not isinstance(key, str) or not key or not isinstance(value, str) or not value:
            raise BindingError("manifest_field_invalid")
    if not isinstance(exclusions, dict) or set(exclusions) != set(accounts):
        raise BindingError("manifest_field_invalid")
    clean: dict[str, list[str]] = {}
    for prefix, models in exclusions.items():
        if not isinstance(models, list) or any(
            not isinstance(model, str) or not model for model in models
        ):
            raise BindingError("manifest_field_invalid")
        clean[prefix] = list(models)
    return dict(accounts), clean


def _is_google_group(group: str) -> bool:
    """Google 腿的组：``google`` 或按模型拆分的 ``google:<model>``。

    group 只是网关本地的 affinity/额度读数命名空间，不发给上游；按模型拆组
    是为了在两条腿可用账号集合不同时仍满足「同组映射必须一致」的 schema。
    """
    return group.split(":", 1)[0].strip().lower() == "google"


def _is_codex_group(group: str) -> bool:
    return group.strip() == _cpa_ops.CODEX_GROUP


def _manifest_codex_accounts(
    manifest: dict[str, Any], *, allow_empty: bool = False
) -> dict[str, str] | None:
    if "codex" not in manifest:
        return None
    try:
        codex = _cpa_ops._manifest_codex(manifest, allow_empty=allow_empty)
    except _cpa_ops.OpsError:
        raise BindingError("manifest_field_invalid") from None
    return dict(codex["accounts"]) if codex is not None else None


def _single_google_model(spec: dict[str, Any], pid: str) -> str:
    """Google 腿必须声明唯一模型，才能确定性重算它应绑定的账号。"""
    models = spec.get("models")
    if not isinstance(models, dict) or len(models) != 1:
        raise BindingError(
            "candidate_invalid",
            _NEXT["candidate_invalid"] + f" provider={pid} Google 腿必须声明唯一模型",
        )
    model = next(iter(models))
    if not isinstance(model, str) or not model:
        raise BindingError("candidate_invalid")
    return model


# --------------------------------------------------------------------------- 候选


def _cliproxy_providers(raw: dict[str, Any]) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """返回 (provider_id, provider_spec, cliproxy_spec)；cliproxy 缺省/None 不算。"""

    out: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    providers = raw.get("providers")
    if not isinstance(providers, dict):
        raise BindingError("candidate_invalid")
    for pid, spec in providers.items():
        if not isinstance(pid, str) or not isinstance(spec, dict):
            raise BindingError("candidate_invalid")
        cliproxy = spec.get("cliproxy")
        if cliproxy is None:
            continue
        if not isinstance(cliproxy, dict):
            raise BindingError("candidate_invalid")
        out.append((pid, spec, cliproxy))
    return out


def needs_cpa(candidate: str | Path) -> bool:
    """候选是否有任一 provider 声明 `cliproxy`（与 config.py 的“整段可缺”一致）。"""

    _raw_bytes, raw = _load_candidate(candidate)
    return bool(_cliproxy_providers(raw))


def _expected_required(
    raw: dict[str, Any], disabled: frozenset[str] = frozenset(),
) -> set[tuple[str, str, bool]]:
    """必需矩阵：生产实际启用的 plan 腿 × (非流式, SSE)。"""

    expected: set[tuple[str, str, bool]] = set()
    for pid, spec in raw["providers"].items():
        if pid in disabled:
            continue
        billing = spec.get("billing", "plan")
        if not isinstance(billing, str):
            raise BindingError("candidate_invalid")
        if billing.strip().lower() != "plan":
            continue
        models = spec.get("models")
        if not isinstance(models, dict) or not models:
            raise BindingError("candidate_invalid")
        for model in models:
            if not isinstance(model, str) or not model:
                raise BindingError("candidate_invalid")
            expected.add((pid, model, False))
            expected.add((pid, model, True))
    return expected


def _check_cliproxy_binding(raw: dict[str, Any], manifest: dict[str, Any], port: int,
                           binding_scope: str = "all") -> None:
    providers = _cliproxy_providers(raw)
    if binding_scope == "codex":
        providers = [row for row in providers if _is_codex_group(str(row[2].get("group", "")))]
        if not providers:
            raise BindingError("candidate_invalid", "Codex 依赖范围不能为空")
    elif binding_scope != "all":
        raise BindingError("candidate_invalid", "未知 CPA 绑定范围")
    if not providers:
        return
    # 仅消费实际依赖的资格；全渠道范围仍完整校验 Google，不能用空资格冒充健康。
    google = (_manifest_google_eligibility(manifest)
              if any(_is_google_group(str(row[2].get("group", ""))) for row in providers) else None)
    codex = _manifest_codex_accounts(manifest, allow_empty=True)
    for pid, spec, cliproxy in providers:
        base_url = spec.get("base_url")
        if not isinstance(base_url, str) or not base_url.strip():
            raise BindingError("cliproxy_base_url_mismatch", _NEXT["cliproxy_base_url_mismatch"] + f" provider={pid}")
        parts = urlsplit(base_url.strip())
        if parts.scheme.lower() != "http" or parts.username or parts.password:
            raise BindingError("cliproxy_base_url_mismatch", _NEXT["cliproxy_base_url_mismatch"] + f" provider={pid}")
        host = (parts.hostname or "").lower()
        try:
            actual_port = parts.port
        except ValueError:
            actual_port = None
        if host not in LOOPBACK_HOSTS or actual_port != port:
            raise BindingError("cliproxy_base_url_mismatch", _NEXT["cliproxy_base_url_mismatch"] + f" provider={pid}")

        group = cliproxy.get("group")
        if not isinstance(group, str) or not group.strip():
            raise BindingError("candidate_invalid")
        if _is_google_group(group):
            accounts = cliproxy.get("accounts")
            if not isinstance(accounts, dict) or not accounts:
                raise BindingError("candidate_invalid")
            if google is None:
                raise BindingError("manifest_google_missing")
            manifest_accounts, exclusions = google
            model = _single_google_model(spec, pid)
            expected = {
                prefix: filename
                for prefix, filename in manifest_accounts.items()
                if model not in exclusions[prefix]
            }
            if not expected:
                raise BindingError(
                    "cliproxy_accounts_mismatch",
                    _NEXT["cliproxy_accounts_mismatch"]
                    + f" provider={pid} 没有任何 manifest 账号提供 {model}；"
                    "先补授权或换账号，再重跑 materialize/candidate/verify",
                )
            for prefix, filename in accounts.items():
                if not isinstance(prefix, str) or not prefix \
                        or not isinstance(filename, str) or not filename:
                    raise BindingError("candidate_invalid")
                if prefix not in manifest_accounts:
                    # disabled 账号已从 manifest.accounts 移除；再出现即不一致。
                    raise BindingError(
                        "cliproxy_accounts_mismatch",
                        _NEXT["cliproxy_accounts_mismatch"]
                        + f" provider={pid} 含 manifest enabled accounts 之外的 prefix={prefix}"
                        "（disabled 账号不得出现）",
                    )
                if manifest_accounts[prefix] != filename:
                    raise BindingError(
                        "cliproxy_accounts_mismatch",
                        _NEXT["cliproxy_accounts_mismatch"]
                        + f" provider={pid} prefix={prefix} 指向的 auth 文件与 manifest 不一致",
                    )
                if model in exclusions[prefix]:
                    raise BindingError(
                        "cliproxy_accounts_mismatch",
                        _NEXT["cliproxy_accounts_mismatch"]
                        + f" provider={pid} 给 prefix={prefix} 配了排除 {model} 的账号",
                    )
            if dict(accounts) != expected:
                raise BindingError("cliproxy_accounts_mismatch", _NEXT["cliproxy_accounts_mismatch"] + f" provider={pid}")
        elif _is_codex_group(group):
            try:
                checked_codex = _cpa_ops._manifest_codex({"codex": cliproxy}, allow_empty=False)
            except _cpa_ops.OpsError:
                raise BindingError("candidate_invalid") from None
            assert checked_codex is not None
            accounts = dict(checked_codex["accounts"])
            if codex is None:
                raise BindingError("manifest_codex_missing")
            if not codex:
                raise BindingError("manifest_field_invalid")
            for prefix, filename in accounts.items():
                if prefix not in codex:
                    raise BindingError(
                        "cliproxy_accounts_mismatch",
                        f"候选 codex provider={pid} 含 manifest enabled accounts 之外的 prefix={prefix}；修正后重跑 verify。",
                    )
                if codex[prefix] != filename:
                    raise BindingError(
                        "cliproxy_accounts_mismatch",
                        f"候选 codex provider={pid} prefix={prefix} 指向的 auth 文件与 manifest 不一致；修正后重跑 verify。",
                    )
            # 删除范围只消费候选实际引用的账号；上方仍逐项拒绝未知或错配。
            # 普通全渠道发布保持完整相等，不能借此自动采用新增账号。
            if binding_scope == "all" and accounts != codex:
                raise BindingError(
                    "cliproxy_accounts_mismatch",
                    f"候选 codex provider={pid} 的 cliproxy.accounts 必须与 manifest.codex.accounts 完全一致；修正后重跑 verify。",
                )


# --------------------------------------------------------------------------- 证据


# 与 cpa_verify 同源判据：上游额度/容量耗尽的腿记为 degraded，不阻塞晋升；
# 其余 required 失败仍必须让门禁变红。
PASS_RESULTS = frozenset({"PASS", "PASS_WITH_DEGRADED"})
DEGRADABLE_ERRORS = frozenset({"http_429", "http_502", "http_503"})


def _check_evidence_cases(
    raw: dict[str, Any],
    evidence: dict[str, Any],
    disabled: frozenset[str] = frozenset(),
) -> None:
    required = evidence.get("required")
    cases = evidence.get("cases")
    if not isinstance(required, list) or not required:
        raise BindingError("evidence_invalid")
    if not isinstance(cases, list):
        raise BindingError("evidence_invalid")

    required_keys: set[tuple[str, str, bool]] = set()
    for item in required:
        if not isinstance(item, dict):
            raise BindingError("evidence_invalid")
        pid, model, stream = item.get("provider"), item.get("model"), item.get("stream")
        if not isinstance(pid, str) or not isinstance(model, str) or not isinstance(stream, bool):
            raise BindingError("evidence_invalid")
        key = (pid, model, stream)
        if key in required_keys:
            raise BindingError("evidence_invalid")
        required_keys.add(key)

    case_map: dict[tuple[str, str, bool], dict[str, Any]] = {}
    for item in cases:
        if not isinstance(item, dict):
            raise BindingError("evidence_invalid")
        pid, model, stream = item.get("provider"), item.get("model"), item.get("stream")
        if not isinstance(pid, str) or not isinstance(model, str) or not isinstance(stream, bool):
            raise BindingError("evidence_invalid")
        key = (pid, model, stream)
        if key in case_map:
            raise BindingError("evidence_invalid")
        case_map[key] = item

    expected = _expected_required(raw, disabled)
    for key in _expected_required(raw) - expected:
        case = case_map.get(key)
        if (case is None or case.get("status") != "excluded_by_policy"
                or case.get("error") != "provider_disabled" or case.get("ok") is not False):
            raise BindingError("evidence_required_not_pass", "停用渠道必须保留明确排除记录；重跑 verify。")
    if expected != required_keys:
        missing = sorted(expected - required_keys)
        if missing:
            detail = f" provider={missing[0][0]} model={missing[0][1]} stream={missing[0][2]}"
            raise BindingError("evidence_required_missing", _NEXT["evidence_required_missing"] + detail)
        raise BindingError("evidence_required_missing", _NEXT["evidence_required_missing"] + " required 含候选之外的腿")

    for pid, model, stream in sorted(required_keys):
        case = case_map.get((pid, model, stream))
        if case is None:
            raise BindingError("evidence_required_missing", _NEXT["evidence_required_missing"] + f" provider={pid} model={model}")
        status = case.get("status")
        if status == "not_run":
            raise BindingError("evidence_not_run", _NEXT["evidence_not_run"] + f" provider={pid} model={model}")
        if status == "degraded":
            # 失败读数必须仍在场，且只能是上游额度/容量类错误；身份字段不适用。
            if case.get("ok") is True or case.get("error") not in DEGRADABLE_ERRORS:
                raise BindingError(
                    "evidence_required_not_pass",
                    _NEXT["evidence_required_not_pass"] + f" provider={pid} model={model}",
                )
            continue
        if status != "pass" or case.get("ok") is not True:
            raise BindingError("evidence_required_not_pass", _NEXT["evidence_required_not_pass"] + f" provider={pid} model={model}")
        if case.get("observed_provider") != pid or case.get("observed_model") != model:
            raise BindingError("evidence_identity_mismatch", _NEXT["evidence_identity_mismatch"] + f" provider={pid} model={model}")


def _check_evidence_manifest(
    evidence: dict[str, Any],
    manifest: dict[str, Any],
    manifest_sha: str,
    port: int,
) -> None:
    bound = evidence.get("cpa_manifest")
    if not isinstance(bound, dict):
        raise BindingError("evidence_manifest_missing")
    if str(bound.get("sha256", "")).lower() != manifest_sha.lower():
        raise BindingError("evidence_manifest_mismatch")
    for field, value in (
        ("binary_sha256", _manifest_field(manifest, "binary_sha256")),
        ("config_sha256", _manifest_field(manifest, "config_sha256")),
    ):
        if field in bound and str(bound[field]).lower() != str(value).lower():
            raise BindingError("evidence_manifest_mismatch")
    if "port" in bound and _coerce_port(bound["port"]) != port:
        raise BindingError("evidence_manifest_mismatch")


# --------------------------------------------------------------------------- 主判据


def check_binding(
    candidate: str | Path, manifest_path: str | Path, evidence_path: str | Path,
    *, control_ledger: str | Path | None = None, binding_scope: str = "all",
) -> None:
    """校验证据 ↔ 候选 ↔ manifest ↔ binary/config 的完整绑定；不通过即抛异常。"""

    raw_bytes, raw = _load_candidate(candidate)
    candidate_sha = hashlib.sha256(raw_bytes).hexdigest()

    manifest_file = Path(manifest_path).expanduser()
    _manifest_bytes, manifest = _load_json_mapping(
        manifest_file,
        missing="manifest_missing",
        unreadable="manifest_unreadable",
        invalid="manifest_invalid",
    )
    manifest_sha = _sha256_file(manifest_file, missing="manifest_missing", unreadable="manifest_unreadable")
    port = _manifest_port(manifest)

    binary_sha = _manifest_field(manifest, "binary_sha256")
    config_sha = _manifest_field(manifest, "config_sha256")
    if not _is_sha256(binary_sha) or not _is_sha256(config_sha):
        raise BindingError("manifest_field_invalid")
    binary_path = _manifest_path(manifest, "binary_path", manifest_file.parent)
    config_path = _manifest_path(manifest, "config_path", manifest_file.parent)
    if _sha256_file(binary_path, missing="binary_missing", unreadable="binary_unreadable") != binary_sha.lower():
        raise BindingError("binary_sha_mismatch")
    if _sha256_file(config_path, missing="config_missing", unreadable="config_unreadable") != config_sha.lower():
        raise BindingError("config_sha_mismatch")

    evidence_file = Path(evidence_path).expanduser()
    _evidence_bytes, evidence = _load_json_mapping(
        evidence_file,
        missing="evidence_missing",
        unreadable="evidence_unreadable",
        invalid="evidence_invalid",
    )
    if str(evidence.get("candidate_sha256", "")).lower() != candidate_sha.lower():
        raise BindingError("evidence_candidate_mismatch")
    if evidence.get("result") not in PASS_RESULTS:
        raise BindingError("evidence_result_not_pass")
    _check_evidence_manifest(evidence, manifest, manifest_sha, port)
    try:
        disabled = read_disabled_providers(control_ledger)
    except ValueError as exc:
        raise BindingError("controls_unavailable", str(exc)) from exc
    _check_evidence_cases(raw, evidence, disabled)
    if binding_scope == "codex":
        required_codex = {pid for pid, _spec, binding in _cliproxy_providers(raw)
                          if _is_codex_group(str(binding.get("group", ""))) and pid not in disabled}
        if any(case.get("provider") in required_codex and case.get("status") != "pass"
               for case in evidence.get("cases", [])):
            raise BindingError("evidence_result_not_pass", "本次依赖的 Codex 非流式/SSE 用例必须实际通过")
    _check_cliproxy_binding(raw, manifest, port, binding_scope)


def _parse_receipt(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise BindingError("receipt_missing")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise BindingError("receipt_unreadable") from None
    lines = text.rstrip("\n").splitlines()
    if not lines:
        raise BindingError("receipt_invalid")
    if lines[-1] != "RESULT=PASS":
        if lines[-1].startswith("RESULT="):
            raise BindingError("receipt_result_not_pass")
        raise BindingError("receipt_invalid")

    fields: dict[str, str] = {}
    binding_keys = {"cpa_manifest", "cpa_manifest_sha256", "cpa_evidence", "cpa_evidence_sha256",
                    "binding_scope", "scope"}
    for line in lines[:-1]:
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if key in binding_keys and key in fields:
            raise BindingError("receipt_ambiguous")
        fields.setdefault(key, value)
    return fields


def check_receipt(
    candidate: str | Path, receipt_path: str | Path,
    *, control_ledger: str | Path | None = None, binding_scope: str = "all",
) -> None:
    """校验 verify receipt 及其指向的 manifest/evidence。"""

    raw_bytes, _raw = _load_candidate(candidate)
    candidate_sha = hashlib.sha256(raw_bytes).hexdigest()
    fields = _parse_receipt(Path(receipt_path).expanduser())
    if (fields.get("binding_scope", "all") != binding_scope
            or (binding_scope == "codex" and fields.get("scope") not in {"workbuddy-removal", "native-messages"})):
        raise BindingError("receipt_invalid", "依赖范围证据不能冒充全渠道或其他范围")

    if not fields.get("cpa_manifest") or not fields.get("cpa_evidence"):
        raise BindingError("receipt_legacy")
    if fields.get("candidate_sha256", "").lower() != candidate_sha.lower():
        raise BindingError("receipt_candidate_mismatch")

    manifest = Path(fields["cpa_manifest"]).expanduser()
    evidence = Path(fields["cpa_evidence"]).expanduser()
    if not manifest.is_absolute() or not evidence.is_absolute():
        raise BindingError("receipt_path_not_absolute")

    manifest_sha = _sha256_file(manifest, missing="manifest_missing", unreadable="manifest_unreadable")
    evidence_sha = _sha256_file(evidence, missing="evidence_missing", unreadable="evidence_unreadable")
    if not _is_sha256(fields.get("cpa_manifest_sha256", "")) or manifest_sha != fields["cpa_manifest_sha256"].lower():
        raise BindingError("receipt_sha_mismatch", "receipt 记录的 manifest SHA 与当前文件不一致；重跑 verify。")
    if not _is_sha256(fields.get("cpa_evidence_sha256", "")) or evidence_sha != fields["cpa_evidence_sha256"].lower():
        raise BindingError("receipt_sha_mismatch", "receipt 记录的 evidence SHA 与当前文件不一致；重跑 verify。")

    check_binding(candidate, manifest, evidence, control_ledger=control_ledger, binding_scope=binding_scope)


# --------------------------------------------------------------------------- CLI


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cpa_release.py",
        description="CPA 发布链绑定判据（只读本地 manifest/receipt/evidence）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    need = sub.add_parser("needs-cpa", help="候选是否含 cliproxy（0=需要，3=不需要）")
    need.add_argument("--candidate", required=True)

    check = sub.add_parser("check", help="校验 receipt 或 manifest+evidence 的绑定")
    check.add_argument("--candidate", required=True)
    check.add_argument("--receipt", default=None, help="verify receipt（gate 使用）")
    check.add_argument("--manifest", default=None, help="公开 manifest（verify 内联使用）")
    check.add_argument("--evidence", default=None, help="cpa_verify run 的 JSON 证据")
    check.add_argument("--control-ledger", default=None, help="晋升时重新只读核对生产原生停用状态")
    check.add_argument("--binding-scope", choices=["all", "codex"], default="all",
                       help="默认全渠道；codex 仅供已验证的 WorkBuddy 移除发布范围")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse 的用法错误统一映射为 2
        return 2 if exc.code not in (0, None) else 0

    try:
        if args.command == "needs-cpa":
            required = needs_cpa(args.candidate)
            print(f"cpa_required={'yes' if required else 'no'}")
            return 0 if required else 3
        if args.receipt:
            if args.manifest or args.evidence:
                raise UsageError("--receipt 不能与 --manifest/--evidence 混用")
            check_receipt(args.candidate, args.receipt, control_ledger=args.control_ledger,
                          binding_scope=args.binding_scope)
        else:
            if not args.manifest or not args.evidence:
                raise UsageError("需要 --receipt，或同时给出 --manifest 与 --evidence")
            check_binding(args.candidate, args.manifest, args.evidence, control_ledger=args.control_ledger,
                          binding_scope=args.binding_scope)
        print(json.dumps({"result": "PASS"}, ensure_ascii=False))
        return 0
    except UsageError as exc:
        print(f"cpa_release: {exc}", file=sys.stderr)
        return 2
    except BindingError as exc:
        print(f"cpa_release: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
