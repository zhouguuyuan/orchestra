"""CPA auth-files → 网关账号池的镜像与手工层。

代理平台（CPA）是账号的**唯一事实来源**：平台上新增一个可用账号 ⇒ 网关下一轮
同步后使用它；平台上删除/禁用 ⇒ 网关同步移除，绝不把旧账号留在池子里。

三条硬约束：

1. **可寻址才算可用**。网关出站发 `prefix/model`。新登录 Codex 缺少前缀时，
   通过 CPA 原生 credentials/fields API 登记与 materialize 同规则派生的 prefix，
   成功持久化后再入池。网关不自行改写 OAuth 文件，不依赖重启或文件 watcher。
2. **手工层也要受资格约束**。配置 ``cliproxy.accounts`` 与手工 overlay 不能复活
   平台已删除/禁用、provider 不匹配或已排除该模型的账号。
   CPA 管理接口不可达时沿用上一次成功同步的缓存，并明确标注 stale。
3. **失败关闭，但不清空**。一次同步失败的组保留上一轮镜像；按组记录状态词，
   由 ``/admin/cpa-accounts`` 显示，⛔ 不把网络错误当成「账号被删了」。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

# 与 config.py 的 cliproxy prefix 约束保持一致；这里独立一份，避免循环导入。
_PREFIX_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
CACHE_VERSION = 1
MANUAL_VERSION = 1


class CpaAccountsError(ValueError):
    """镜像/手工层输入不合法。消息要能直接告诉用户改哪。"""


@dataclass(frozen=True)
class CpaAuthFile:
    """管理接口 ``files[]`` 里的一个认证文件。"""

    filename: str
    provider: str
    disabled: bool
    unavailable: bool = False


@dataclass(frozen=True)
class AuthMeta:
    """从 runtime auth JSON 读到的路由元数据。"""

    prefix: str
    excluded_models: frozenset[str]


def _basename(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if value in (".", "..") or "/" in value or "\\" in value:
        return None
    return value


def parse_inventory(payload: Any) -> list[CpaAuthFile]:
    """把 ``/v0/management/auth-files`` 的响应变成文件清单。

    只接受普通文件条目；``runtime_only`` 没有落盘文件，无法作为稳定映射的键，
    直接跳过。形状不对就失败关闭：宁可这一轮不同步，也不要按半份清单删账号。
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("files"), list):
        raise CpaAccountsError("CPA auth-files 响应缺少 files 列表")
    out: list[CpaAuthFile] = []
    seen: set[str] = set()
    for index, item in enumerate(payload["files"]):
        if not isinstance(item, dict):
            raise CpaAccountsError(f"CPA auth-files[{index}] 不是 mapping")
        if item.get("runtime_only") is True:
            continue
        filename = _basename(item.get("name") if item.get("name") is not None
                             else item.get("id"))
        if filename is None:
            raise CpaAccountsError(f"CPA auth-files[{index}] 缺少合法文件名")
        if filename in seen:
            raise CpaAccountsError(f"CPA auth-files 重复文件 {filename!r}")
        seen.add(filename)
        provider = item.get("provider") if item.get("provider") is not None else item.get("type")
        if not isinstance(provider, str) or not provider:
            provider = ""
        out.append(CpaAuthFile(
            filename=filename,
            provider=provider,
            disabled=item.get("disabled") is True,
            unavailable=(item.get("unavailable") is True
                         or item.get("status") == "error"),
        ))
    return out


def read_auth_meta(auth_dir: str | Path, filename: str) -> AuthMeta | None:
    """读取 runtime auth JSON 的 ``prefix`` / ``excluded_models``。

    文件不存在 ⇒ ``None``（已被删除，正是删除同步要观察到的状态）。
    文件损坏或 prefix 不合法 ⇒ ``CpaAccountsError``：该账号无法被安全路由。
    """
    safe = _basename(filename)
    if safe is None:
        raise CpaAccountsError(f"auth 文件名不合法：{filename!r}")
    path = Path(auth_dir) / safe
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CpaAccountsError(f"auth 文件不可读：{safe}（{type(exc).__name__}）") from exc
    if not isinstance(doc, dict):
        raise CpaAccountsError(f"auth 文件不是 mapping：{safe}")
    prefix = doc.get("prefix")
    if prefix is not None and (not isinstance(prefix, str) or not _PREFIX_RE.fullmatch(prefix)):
        raise CpaAccountsError(f"auth 文件 prefix 不合法：{safe}")
    excluded = doc.get("excluded_models") or []
    if not isinstance(excluded, list) or any(not isinstance(m, str) for m in excluded):
        raise CpaAccountsError(f"auth 文件 excluded_models 不合法：{safe}")
    return AuthMeta(prefix=prefix or "", excluded_models=frozenset(excluded))


async def ensure_codex_prefix(
    client: Any, *, base_url: str, management_key: str,
    auth_dir: str | Path, filename: str,
) -> str:
    """通过 CPA 原生管理 API 登记新登录账号的 prefix，不直接改写 OAuth 文件。

    由 CPA 自己更新内存与持久化，避免网关 read-modify-write 覆盖刚刷新的 token。
    派生规则与 runtime materialize 相同；平台更新失败则拒绝声称账号可寻址。
    """
    import httpx

    from .quota.official import build_url

    safe = _basename(filename)
    if safe is None:
        raise CpaAccountsError("auth 文件名不合法")
    if (Path(auth_dir) / safe).is_symlink():
        raise CpaAccountsError("auth 文件是符号链接，拒绝登记 prefix")
    meta = read_auth_meta(auth_dir, safe)
    if meta is None:
        raise CpaAccountsError("auth 文件不存在")
    if meta.prefix:
        return meta.prefix
    prefix = derive_codex_prefix(safe)
    try:
        response = await client.patch(
            build_url(base_url, "/v8/management/credentials/fields"),
            headers={"authorization": f"Bearer {management_key}"},
            json={"name": safe, "prefix": prefix}, timeout=20.0,
        )
    except httpx.HTTPError as exc:
        raise CpaAccountsError(f"CPA 前缀登记失败：{type(exc).__name__}") from exc
    if response.status_code != 200:
        raise CpaAccountsError(f"CPA 前缀登记 HTTP {response.status_code}")
    observed = read_auth_meta(auth_dir, safe)
    if observed is None or observed.prefix != prefix:
        raise CpaAccountsError("CPA 前缀登记尚未持久化，本轮不接入")
    return prefix


def eligible_accounts(
    files: Iterable[CpaAuthFile],
    *,
    auth_dir: str | Path,
    provider: str,
    model: str | None = None,
) -> dict[str, str]:
    """按 provider/模型资格筛选出 ``prefix -> filename``。

    资格与网关实际出站一致：文件未禁用、provider 匹配、auth JSON 带合法 prefix、
    且该模型不在账号的 ``excluded_models`` 里。多个文件撞同一 prefix 属真实歧义，
    失败关闭而不是任选一个。此函数只读，不修改平台文件。
    """
    wanted = provider.casefold()
    accounts: dict[str, str] = {}
    for item in files:
        if item.disabled or item.unavailable:
            continue
        if item.provider.casefold() != wanted:
            continue
        meta = read_auth_meta(auth_dir, item.filename)
        if meta is None or not meta.prefix:
            continue
        if model is not None and model in meta.excluded_models:
            continue
        previous = accounts.get(meta.prefix)
        if previous is not None and previous != item.filename:
            raise CpaAccountsError(
                f"prefix {meta.prefix!r} 同时指向 {previous!r} 与 {item.filename!r}"
            )
        accounts[meta.prefix] = item.filename
    return accounts


def usable_filenames(files: Iterable[CpaAuthFile]) -> set[str]:
    """CPA 仍然持有且未禁用的文件名集合（手工层的准入依据）。"""
    return {item.filename for item in files if not item.disabled and not item.unavailable}


async def fetch_inventory(
    client: Any, *, base_url: str, path: str, management_key: str
) -> list[CpaAuthFile]:
    """GET CPA 管理接口并解析清单。供 engine 与 CLI 共用同一形状。"""
    import httpx

    from .quota.official import build_url

    if not management_key:
        raise CpaAccountsError("缺少 CPA Management API key")
    try:
        resp = await client.get(
            build_url(base_url, path),
            headers={"accept": "application/json",
                     "authorization": f"Bearer {management_key}"},
            timeout=20.0,
        )
    except httpx.HTTPError as exc:
        raise CpaAccountsError(f"CPA 管理接口不可达：{type(exc).__name__}") from exc
    if resp.status_code != 200:
        raise CpaAccountsError(f"CPA 管理接口 HTTP {resp.status_code}")
    try:
        return parse_inventory(resp.json())
    except ValueError as exc:
        raise CpaAccountsError("CPA 管理响应不是 JSON") from exc


def resolve_accounts(
    declared: Mapping[str, str],
    mirror: Mapping[str, str],
    usable: set[str] | None,
) -> tuple[dict[str, str], dict[str, str]]:
    """合并手工层与镜像。

    返回 ``(生效映射, 被删除的手工项)``。``usable is None`` 表示从未成功同步过：
    此时保留全部手工项（CPA 不可达也要能跑），镜像为空；成功同步后，调用方传入
    本组已通过 provider、禁用状态和模型排除检查的文件集合，手工项不得绕过资格。

    同一文件既被手工声明、又出现在镜像里时，**镜像派生的 prefix 优先**：那才是
    CPA 能寻址的身份；手工前缀只在镜像没覆盖该文件时生效，且同一文件只算一次。
    """
    mirror_by_file = {filename: prefix for prefix, filename in mirror.items()}
    effective: dict[str, str] = {}
    filenames: set[str] = set()
    dropped: dict[str, str] = {}
    for prefix, filename in declared.items():
        if usable is not None and filename not in usable:
            dropped[prefix] = filename
            continue
        # 平台已经给这个文件派生了路由 prefix 时，手工前缀不能覆盖它 ——
        # 否则同一个文件会被算成两个账号，且手工前缀在 CPA 里很可能不可寻址。
        if filename in mirror_by_file:
            continue
        if filename in filenames:
            continue
        effective[prefix] = filename
        filenames.add(filename)
    for prefix, filename in sorted(mirror.items()):
        if prefix in effective or filename in filenames:
            continue
        effective[prefix] = filename
        filenames.add(filename)
    return effective, dropped


# --------------------------------------------------------------------------- 缓存

def load_cache(
    path: str | Path | None,
) -> tuple[dict[str, dict[str, str]], dict[str, set[str]]]:
    """读上一次成功同步的镜像。坏文件按「没有缓存」处理，不阻止网关启动。"""
    if path is None:
        return {}, {}
    p = Path(path)
    if not p.is_file():
        return {}, {}
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}, {}
    if not isinstance(doc, dict) or doc.get("version") != CACHE_VERSION:
        return {}, {}
    groups_raw = doc.get("groups")
    usable_raw = doc.get("usable")
    if not isinstance(groups_raw, dict) or not isinstance(usable_raw, dict):
        return {}, {}
    groups: dict[str, dict[str, str]] = {}
    for group, mapping in groups_raw.items():
        if not isinstance(group, str) or not isinstance(mapping, dict):
            return {}, {}
        clean: dict[str, str] = {}
        for prefix, filename in mapping.items():
            if (not isinstance(prefix, str) or not _PREFIX_RE.fullmatch(prefix)
                    or _basename(filename) is None):
                return {}, {}
            clean[prefix] = filename
        groups[group] = clean
    usable: dict[str, set[str]] = {}
    for group, names in usable_raw.items():
        if not isinstance(group, str) or not isinstance(names, list):
            return {}, {}
        usable[group] = {name for name in names if _basename(name) is not None}
    return groups, usable


def save_cache(
    path: str | Path | None,
    groups: Mapping[str, Mapping[str, str]],
    usable: Mapping[str, Iterable[str]],
    *,
    now: float,
) -> None:
    """原子写缓存（0600）。写失败不让同步失败反过来拖垮请求路径。"""
    if path is None:
        return
    p = Path(path)
    doc = {
        "version": CACHE_VERSION,
        "updated_at": now,
        "groups": {group: dict(mapping) for group, mapping in groups.items()},
        "usable": {group: sorted(names) for group, names in usable.items()},
    }
    temp_name: str | None = None
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".cpa-accounts-", dir=str(p.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(doc, handle, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, p)
    except OSError as exc:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
        logging.getLogger(__name__).warning(
            "CPA 账号镜像缓存写入失败（%s）；本轮内存镜像仍生效，"
            "重启后可能使用旧缓存或无缓存，请检查缓存目录权限与可用空间",
            type(exc).__name__,
        )


# --------------------------------------------------------------------------- 手工层

def derive_codex_prefix(filename: str) -> str:
    """与 CPA runtime materialize 完全一致的 Codex prefix 派生。"""
    return "c-" + hashlib.sha256(filename.encode("utf-8")).hexdigest()[:16]


def load_manual(path: str | Path | None) -> dict[str, dict[str, str]]:
    """读手工 overlay；不存在 ⇒ 空。形状错误直接拒绝（拼错不该被静默忽略）。"""
    if path is None:
        return {}
    p = Path(path).expanduser()
    if not p.is_file():
        return {}
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CpaAccountsError(f"手工账号文件不可读：{p}（{type(exc).__name__}）") from exc
    if not isinstance(doc, dict) or doc.get("version") != MANUAL_VERSION:
        raise CpaAccountsError(f"手工账号文件版本不支持：{p}")
    groups_raw = doc.get("groups", {})
    if not isinstance(groups_raw, dict):
        raise CpaAccountsError(f"手工账号文件 groups 必须是 mapping：{p}")
    out: dict[str, dict[str, str]] = {}
    for group, mapping in groups_raw.items():
        if not isinstance(group, str) or not group:
            raise CpaAccountsError(f"手工账号文件 group 名不合法：{p}")
        if not isinstance(mapping, dict):
            raise CpaAccountsError(f"手工账号文件 {group} 必须是 mapping：{p}")
        clean: dict[str, str] = {}
        for prefix, filename in mapping.items():
            if not isinstance(prefix, str) or not _PREFIX_RE.fullmatch(prefix):
                raise CpaAccountsError(
                    f"手工账号文件 {group} 的 prefix 不合法：{prefix!r}"
                )
            if _basename(filename) is None:
                raise CpaAccountsError(
                    f"手工账号文件 {group}[{prefix}] 必须是非空 basename"
                )
            clean[prefix] = filename
        out[group] = clean
    return out


def save_manual(path: str | Path, groups: Mapping[str, Mapping[str, str]]) -> None:
    """原子写手工 overlay（0600）。只由 CLI 调用。"""
    p = Path(path).expanduser()
    doc = {
        "version": MANUAL_VERSION,
        "groups": {group: dict(mapping) for group, mapping in groups.items()},
    }
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".cpa-accounts-manual-", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(doc, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, p)
    except OSError:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


__all__ = [
    "CACHE_VERSION",
    "MANUAL_VERSION",
    "AuthMeta",
    "CpaAccountsError",
    "CpaAuthFile",
    "derive_codex_prefix",
    "eligible_accounts",
    "ensure_codex_prefix",
    "fetch_inventory",
    "load_cache",
    "load_manual",
    "parse_inventory",
    "read_auth_meta",
    "resolve_accounts",
    "save_cache",
    "save_manual",
    "usable_filenames",
]
