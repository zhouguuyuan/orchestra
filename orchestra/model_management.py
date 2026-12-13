"""候选模型配置的安全增删（前端「手动增删模型」的唯一后端实现）。

候选与发布保持独立边界：

  · 写只落到运行配置旁的 `providers.candidate.yaml`（或显式注入的测试路径）。
    实例运行配置与本进程已加载的 `GatewayConfig` 都**不会**
    被改 ⇒ 保存候选**不会热生效**；
  · 每次写前先写同目录临时文件，再在**独立子进程**里用当前仓库的
    `GatewayConfig.load` 校验（复用现有 schema，⛔ 不复制解析规则，也⛔不在
    父进程加载候选 —— loader 会改 `os.environ`）；校验通过才 `os.replace`
    原子替换候选。任何异常（校验失败、磁盘错误）都不会碰原候选；
  · 客户端必须回传 GET 拿到的 sha256 revision（CAS）。旧 revision ⇒ 409；
    进程内线程锁 + 同一候选路径的跨进程 flock（`candidate_lock`）串行化
    「读-改-写」，防止并发写丢更新；
  · 对外只暴露 provider id / 模型名 / alias 目标，⛔ 不返回 raw YAML、base_url、
    环境变量内容或账号。

发布由 `orchestra publish` 校验、备份并重启本实例。本模块只保存候选，
不重启服务、不写账本、不碰任何 secret。
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

import yaml

from .config import ConfigError, GatewayConfig, _parse_provider
from .core.candidates import outbound_for
from .providers import PROTOCOL_ANTHROPIC
from .targets import NATIVE_CHANNELS, ExecutionTarget, target_alias

# 只有这两个角色池允许按「有序成员」整体改写。它们是客户端入口 alias，
# 不是 provider/model 注册表；接口不会因此新增/删除模型，也不会动别的 alias。
ROLE_POOL_ALIASES = ("agentos-superior", "agentos-subordinate")

# 候选跟随所选实例，不依赖源码目录、安装目录或旧网关 staging。
from .service import default_home

DEFAULT_CANDIDATE_PATH = default_home() / "providers.candidate.yaml"

_LIMITS = {"provider": 128, "model": 256, "alias": 128, "target": 64}
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")

# 校验必须复用仓库当前的 loader，但**不能**在本进程里跑：`GatewayConfig.load`
# 会把候选 `settings.env_file` 写进 `os.environ`，污染正在运行的网关。
# 这里用 `-I -B` 起一个有界子进程，并把仓库根显式放进 sys.path —— 不依赖
# venv 里可能过期的 editable 映射。子进程只回白名单 code，不回异常原文。
_GATEWAY_ROOT = Path(__file__).resolve().parents[1]
_VALIDATION_TIMEOUT_S = 30.0

_VALIDATION_SCRIPT = r"""
import json
import sys

repo_root, candidate = sys.argv[1], sys.argv[2]
sys.path.insert(0, repo_root)


def emit(payload):
    sys.stdout.write(json.dumps(payload, separators=(",", ":")))
    sys.stdout.flush()


try:
    from orchestra.config import ConfigError, GatewayConfig
except Exception:
    emit({"ok": False, "code": "loader_unavailable"})
    raise SystemExit(0)

try:
    # ⛔ 只构造 GatewayConfig（复用 schema），不构造 Gateway、不发起任何 IO。
    GatewayConfig.load(candidate)
except ConfigError as exc:
    # 只在子进程内做分类；异常原文绝不跨进程返回。
    message = str(exc)
    if "cpa_antigravity" in message and "恰好 1 个 model" in message:
        code = "cpa_single_model"
    elif "未声明任何模型" in message:
        code = "no_models"
    elif "至少需要一个 model_aliases 条目" in message:
        code = "no_aliases"
    else:
        code = "invalid"
    emit({"ok": False, "code": code})
except Exception:
    emit({"ok": False, "code": "invalid"})
else:
    emit({"ok": True})
"""

# 白名单：code -> (HTTP 状态, 对外可读消息 + 可执行下一步)。消息里不含异常原文、
# 源码行、文件路径或任何配置内容。
_VALIDATION_FAILURES: dict[str, tuple[int, str]] = {
    "cpa_single_model": (
        422,
        "候选校验失败：usage.format='cpa_antigravity' 要求恰好 1 个 model；"
        "请拆成同 cliproxy.group 的独立模型 provider 后重试",
    ),
    "no_models": (
        422,
        "候选校验失败：provider 未声明任何模型；请先为该 provider 添加模型后重试",
    ),
    "no_aliases": (
        422,
        "候选校验失败：至少需要一个 model_aliases 条目或 groups 条目；"
        "请保留或新增一个 alias/group 后重试",
    ),
    "invalid": (
        422,
        "候选校验失败：候选配置不满足网关 schema；"
        "请检查 providers、models 与 model_aliases 后重试",
    ),
}
_VALIDATION_UNAVAILABLE = (
    500,
    "候选校验不可用：独立校验进程无法启动或返回异常；"
    "请检查部署环境后重试，原候选未被修改",
)
_VALIDATION_TIMEOUT = (
    503,
    "候选校验超时：请稍后重试，原候选未被修改",
)


class ModelConfigError(Exception):
    """带 HTTP 状态码的可读错误（端点直接把它翻成 JSON detail）。"""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _fail(status: int, detail: str) -> None:
    raise ModelConfigError(status, detail)


# --------------------------------------------------------------------------- 输入校验


def _validate_name(kind: str, value: object) -> None:
    """模型 / alias / provider 的名字约束。

    provider 必须已在配置里出现（未知 provider 由调用方报 404），这里只拦
    「长度、首尾/内部空白、控制字符」和 alias 里的路径分隔符 —— 不做聪明归一化：
    静默 trim 一个用户以为已经保存的名字，比直接报错更难查。
    """
    limit = _LIMITS[kind]
    if not isinstance(value, str) or not value:
        _fail(422, f"{kind} 必须是非空字符串")
    if len(value) > limit:
        _fail(422, f"{kind} 长度不能超过 {limit}")
    # 控制字符先判：换行/制表符同时满足「空白」，这里给出更精确的原因。
    if _CONTROL_CHARS.search(value):
        _fail(422, f"{kind} 不能包含控制字符")
    if value != value.strip() or any(ch.isspace() for ch in value):
        _fail(422, f"{kind} 不能包含空白")
    if kind == "alias" and ("/" in value or "\\" in value):
        _fail(422, "alias 不能包含 / 或 \\")


def _validate_revision(value: object) -> str:
    if not isinstance(value, str) or not _HEX64.fullmatch(value):
        _fail(422, "revision 必须是 64 位小写十六进制 sha256")
    return value


# --------------------------------------------------------------------------- 只读视图


def running_snapshot(cfg: GatewayConfig) -> dict:
    """把**进程启动时加载的**运行配置整理成非机密快照。

    这个快照在整个进程生命周期内不变（网关不热加载 YAML），所以调用方可以
    只算一次，之后把它传给 `describe()` 做差异对比。
    """
    snapshot: dict[str, Any] = {
        "providers": [
            {"id": pid, "models": sorted(spec.models)}
            for pid, spec in sorted(cfg.providers.items())
        ],
        "aliases": {
            name: [
                {"provider": pid, "model": model}
                for pid, model in alias.targets
            ]
            for name, alias in sorted(cfg.aliases.items())
            if name not in cfg.derived_aliases
        },
    }
    if cfg.execution_targets:
        # ExecutionTarget.to_dict() 是统一目录的公开序列化契约；按 id 排序只
        # 影响展示稳定性，不改变池成员的有序语义。
        snapshot["execution_targets"] = [
            cfg.execution_targets[target_id].to_dict()
            for target_id in sorted(cfg.execution_targets)
        ]
        snapshot["model_pools"] = {
            name: list(cfg.model_pools[name])
            for name in sorted(cfg.model_pools)
        }
    snapshot["native_claude_bridge"] = cfg.settings.get("native_claude_bridge") is True
    if cfg.backend_plugins:
        snapshot['backend_plugins'] = {name: {'enabled': enabled} for name, enabled in cfg.backend_plugins.items()}
    return snapshot


def _parse_target(raw: object) -> tuple[str, str] | None:
    """解析别名目标：既支持 config.py 的 `provider/model` 字符串，也支持 mapping。"""
    if isinstance(raw, str) and "/" in raw:
        provider, model = raw.split("/", 1)
        if provider and model:
            return provider, model
        return None
    if isinstance(raw, dict):
        provider, model = raw.get("provider"), raw.get("model")
        if isinstance(provider, str) and isinstance(model, str) and provider and model:
            return provider, model
    return None


def _target_matches(raw: object, provider: str, model: str) -> bool:
    return _parse_target(raw) == (provider, model)


def _extract_providers(raw: dict) -> list[dict]:
    providers = raw.get("providers")
    if not isinstance(providers, dict):
        return []
    out: list[dict] = []
    for pid in sorted(providers, key=str):
        spec = providers[pid]
        models = spec.get("models") if isinstance(spec, dict) else None
        names = sorted(str(name) for name in models) if isinstance(models, dict) else []
        out.append({"id": str(pid), "models": names})
    return out


def _extract_aliases(raw: dict) -> dict[str, list[dict]]:
    aliases = raw.get("model_aliases")
    if not isinstance(aliases, dict):
        return {}
    out: dict[str, list[dict]] = {}
    for name in sorted(aliases, key=str):
        targets = aliases[name]
        rows: list[dict] = []
        if isinstance(targets, list):
            for target in targets:
                parsed = _parse_target(target)
                if parsed is not None:
                    rows.append({"provider": parsed[0], "model": parsed[1]})
        out[str(name)] = rows
    return out


def _extract_execution_targets(raw: dict) -> list[dict] | None:
    """Serialize raw target identities through ``ExecutionTarget.to_dict``.

    This deliberately does not call ``GatewayConfig.load``: loading a candidate in
    the parent process would import its env file into ``os.environ``.  The isolated
    loader remains the write-time schema check; GET only needs the public target
    shape and must stay side-effect free.
    """
    targets = raw.get("execution_targets")
    if not isinstance(targets, dict):
        return None
    out: list[dict] = []
    for target_id in sorted(targets, key=str):
        spec = targets[target_id]
        if not isinstance(spec, dict):
            return None
        agent = spec.get("agent")
        gateway = spec.get("gateway")
        model = spec.get("model")
        account = spec.get("account")
        provider = spec.get("provider")
        if not (
            isinstance(target_id, str)
            and isinstance(agent, str)
            and isinstance(gateway, str)
            and isinstance(model, str)
            and isinstance(account, dict)
            and isinstance(account.get("mode"), str)
            and (account.get("ref") is None or isinstance(account.get("ref"), str))
            and (provider is None or isinstance(provider, str))
        ):
            return None
        target = ExecutionTarget(
            id=target_id,
            agent=agent,
            gateway=gateway,
            model=model,
            account_mode=account["mode"],
            account_ref=account.get("ref"),
            provider=provider,
            capabilities=((("native_session", "native_task") if agent in {"claude_code", "gemini_cli"} else ("native_session",))
                          if gateway in NATIVE_CHANNELS else
                          ("responses", "native_session") if agent == "codex" else
                          ("messages",) if agent == "claude_code" else ("native_task",)),
            alias=target_alias(target_id) if provider is not None else None,
        )
        out.append(target.to_dict())
    return out


def _extract_model_pools(raw: dict) -> dict[str, list[str]] | None:
    pools = raw.get("model_pools")
    if not isinstance(pools, dict):
        return None
    out: dict[str, list[str]] = {}
    for name in sorted(pools, key=str):
        ids = pools[name]
        if not isinstance(name, str) or not isinstance(ids, list):
            return None
        if any(not isinstance(item, str) or not item for item in ids):
            return None
        out[name] = list(ids)
    return out


def _diff(running: dict, candidate: dict) -> dict:
    """运行中 vs 候选：只报发生变化的名字，供看板显示「未发布的差异」。"""
    running_providers = {
        row["id"]: set(row["models"])
        for row in running.get("providers", [])
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    candidate_providers = {
        row["id"]: set(row["models"])
        for row in candidate.get("providers", [])
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    providers: list[dict] = []
    for pid in sorted(set(running_providers) | set(candidate_providers)):
        added = sorted(candidate_providers.get(pid, set()) - running_providers.get(pid, set()))
        removed = sorted(running_providers.get(pid, set()) - candidate_providers.get(pid, set()))
        if added or removed:
            providers.append({"id": pid, "added": added, "removed": removed})

    # alias 的**顺序是承重语义**（角色池按列表顺序选路），不能再用 set 比较：
    # 只交换两个成员时 added/removed 都为空，旧实现会把这次变更静默吞掉。
    # 保留旧消费者认识的 added/removed 字段；额外给出 reordered 与有序
    # before/after（只含 provider/model，不含任何配置正文或 secret）。
    running_aliases = {
        name: tuple((row["provider"], row["model"]) for row in rows)
        for name, rows in running.get("aliases", {}).items()
        if isinstance(rows, list)
    }
    candidate_aliases = {
        name: tuple((row["provider"], row["model"]) for row in rows)
        for name, rows in candidate.get("aliases", {}).items()
        if isinstance(rows, list)
    }
    aliases: list[dict] = []
    for name in sorted(set(running_aliases) | set(candidate_aliases)):
        before = running_aliases.get(name, ())
        after = candidate_aliases.get(name, ())
        before_set = set(before)
        after_set = set(after)
        added = sorted(after_set - before_set)
        removed = sorted(before_set - after_set)
        # 「纯顺序变化」= 成员集合与重数都不变，只是序列不同。
        reordered = sorted(before) == sorted(after) and before != after
        if before != after:
            aliases.append(
                {
                    "name": name,
                    "added": [{"provider": p, "model": m} for p, m in added],
                    "removed": [{"provider": p, "model": m} for p, m in removed],
                    "reordered": reordered,
                    "before": [{"provider": p, "model": m} for p, m in before],
                    "after": [{"provider": p, "model": m} for p, m in after],
                }
            )

    # 统一目录不是 alias：target 的 gateway/model/account 等属性变化不能依赖
    # 派生 alias 的 provider/model 比较，否则改账号或执行器会被静默吞掉。
    target_changes: list[dict] = []
    running_target_rows = running.get("execution_targets")
    candidate_target_rows = candidate.get("execution_targets")
    running_targets = {
        row["id"]: row
        for row in (running_target_rows if isinstance(running_target_rows, list) else [])
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    candidate_targets = {
        row["id"]: row
        for row in (candidate_target_rows if isinstance(candidate_target_rows, list) else [])
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    for target_id in sorted(set(running_targets) | set(candidate_targets)):
        before = running_targets.get(target_id)
        after = candidate_targets.get(target_id)
        if before == after:
            continue
        changed: dict[str, dict] = {}
        for field in sorted(set((before or {})) | set((after or {}))):
            old, new = (before or {}).get(field), (after or {}).get(field)
            if old != new:
                changed[field] = {"before": old, "after": new}
        target_changes.append(
            {"id": target_id, "before": before, "after": after, "changed": changed}
        )

    # canonical pool 的成员是 target id，保留顺序并显式报告增删/换位。
    pool_changes: list[dict] = []
    running_pools = running.get("model_pools")
    candidate_pools = candidate.get("model_pools")
    if isinstance(running_pools, dict) or isinstance(candidate_pools, dict):
        running_pools = running_pools if isinstance(running_pools, dict) else {}
        candidate_pools = candidate_pools if isinstance(candidate_pools, dict) else {}
        for name in sorted(set(running_pools) | set(candidate_pools)):
            before = tuple(running_pools.get(name, ()))
            after = tuple(candidate_pools.get(name, ()))
            if before == after:
                continue
            before_set, after_set = set(before), set(after)
            pool_changes.append(
                {
                    "name": name,
                    "added": sorted(after_set - before_set),
                    "removed": sorted(before_set - after_set),
                    "reordered": sorted(before) == sorted(after) and before != after,
                    "before": list(before),
                    "after": list(after),
                }
            )

    result = {"providers": providers, "aliases": aliases}
    # 保持旧配置的响应契约精简；canonical 字段仅在任一侧存在时出现。
    if isinstance(running.get("execution_targets"), list) or isinstance(
        candidate.get("execution_targets"), list
    ):
        result["execution_targets"] = target_changes
    if isinstance(running.get("model_pools"), dict) or isinstance(
        candidate.get("model_pools"), dict
    ):
        result["model_pools"] = pool_changes
    plugin_changes = []
    before_plugins, after_plugins = running.get('backend_plugins') or {}, candidate.get('backend_plugins') or {}
    for name in sorted(set(before_plugins) | set(after_plugins)):
        before, after = before_plugins.get(name, {}).get('enabled', True), after_plugins.get(name, {}).get('enabled', True)
        if before != after:
            plugin_changes.append({'id': name, 'before': before, 'after': after})
    if before_plugins or after_plugins:
        result['backend_plugins'] = plugin_changes
    bridge_changed = bool(running.get("native_claude_bridge")) != bool(candidate.get("native_claude_bridge"))
    if bridge_changed:
        result["native_claude_bridge"] = {"before": bool(running.get("native_claude_bridge")),
                                          "after": bool(candidate.get("native_claude_bridge"))}
    result["changed"] = bool(providers or aliases or target_changes or pool_changes or plugin_changes or bridge_changed)
    return result


# --------------------------------------------------------------------------- 隔离校验


def _validate_candidate_with_loader(path: Path) -> None:
    """在独立子进程里用当前仓库的 `GatewayConfig.load` 校验候选。

    ⛔ 父进程绝不 `GatewayConfig.load(候选)`：loader 会把 `settings.env_file`
    写进本进程的 `os.environ`，等于用「校验」污染运行中的网关。子进程只输出
    一个白名单 code，stdout 之外的 stderr/异常/配置内容一概不读取、不返回。
    """
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                _VALIDATION_SCRIPT,
                str(_GATEWAY_ROOT),
                str(path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_VALIDATION_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ModelConfigError(*_VALIDATION_TIMEOUT) from None
    except OSError:
        raise ModelConfigError(*_VALIDATION_UNAVAILABLE) from None

    if proc.returncode != 0:
        raise ModelConfigError(*_VALIDATION_UNAVAILABLE)
    try:
        result = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ModelConfigError(*_VALIDATION_UNAVAILABLE) from None
    if not isinstance(result, dict):
        raise ModelConfigError(*_VALIDATION_UNAVAILABLE)

    if result.get("ok") is True and set(result) == {"ok"}:
        return
    code = result.get("code")
    if result.get("ok") is False and isinstance(code, str) and code in _VALIDATION_FAILURES:
        raise ModelConfigError(*_VALIDATION_FAILURES[code])
    raise ModelConfigError(*_VALIDATION_UNAVAILABLE)


# --------------------------------------------------------------------------- 写锁


_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.Lock:
    """同一个候选路径在进程内共用一把锁（与跨进程 flock 组合使用）。"""
    key = str(Path(path).resolve())
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[key] = lock
    return lock


@contextlib.contextmanager
def candidate_lock(path: str | Path):
    """候选路径的跨进程事务锁（flock），覆盖 read/revision/check/validate/replace。

    锁文件固定为**同目录**的 `<candidate.name>.lock`，权限 0600；不引入任何
    额外 registry。后续 CPA prepare 可直接复用它来保护同一条候选路径。
    """
    resolved = Path(path).resolve()
    lock_path = resolved.with_name(resolved.name + ".lock")
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        raise ModelConfigError(
            500, "候选锁文件无法创建，请检查目录权限后重试"
        ) from None
    try:
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            raise ModelConfigError(
                500, "候选锁获取失败，请稍后重试"
            ) from None
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


# --------------------------------------------------------------------------- 存储


class ModelCandidateStore:
    """候选 YAML 的只读视图 + 带 CAS 的增删。

    :param path: 候选路径；默认与运行配置同目录的 `providers.candidate.yaml`
    :param source_path: `GatewayConfig.source_path`（运行配置）。候选不存在时
        以它为**只读基线**展示/修改，绝不写回它。
    """

    def __init__(
        self,
        path: str | Path | None = None,
        source_path: str | Path | None = None,
    ) -> None:
        self.source_path = Path(source_path) if source_path else None
        self.path = (Path(path) if path is not None else
                     self.source_path.with_name("providers.candidate.yaml") if self.source_path else
                     DEFAULT_CANDIDATE_PATH)

    # ---------------------------------------------------------------- 读

    def _read_bytes(self) -> tuple[bytes, bool]:
        """返回 (字节, 是否来自运行配置)。

        候选不存在时从 `source_path` 只读初始化 —— GET 与轮询**绝不**因此写盘。
        """
        try:
            return self.path.read_bytes(), False
        except FileNotFoundError:
            pass
        except OSError:
            # 白名单消息：异常原文可能带内部路径/权限细节，不对外返回。
            raise ModelConfigError(
                500, "候选配置读取失败，请检查文件权限与磁盘后重试"
            ) from None
        if self.source_path is None:
            raise ModelConfigError(
                503, "候选配置不存在，且当前进程没有可初始化的源配置"
            )
        try:
            return self.source_path.read_bytes(), True
        except OSError:
            raise ModelConfigError(
                500, "运行配置读取失败，请检查文件权限后重试"
            ) from None

    @staticmethod
    def _parse(data: bytes) -> dict:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ModelConfigError(
                422, "候选配置不是 UTF-8，请以 UTF-8 编码保存后重试"
            ) from None
        try:
            raw = yaml.safe_load(text)
        except yaml.YAMLError:
            # ⛔ 不回 PyYAML 原文：它可能带出错源码行（base_url/token）。
            raise ModelConfigError(
                422, "候选配置 YAML 无法解析，请检查缩进、锚点与引号后重试"
            ) from None
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise ModelConfigError(422, "候选配置顶层必须是 mapping")
        return raw

    def describe(self, running: dict) -> dict:
        """返回看板/写接口共用的非机密视图。"""
        data, from_live = self._read_bytes()
        revision = hashlib.sha256(data).hexdigest()
        try:
            raw = self._parse(data)
        except ModelConfigError as exc:
            return {
                "revision": revision,
                "running": running,
                "candidate": None,
                "diff": None,
                "candidate_error": exc.detail,
                "candidate_initialized_from_live": from_live,
            }
        candidate = {
            "providers": _extract_providers(raw),
            "aliases": _extract_aliases(raw),
            "native_claude_bridge": isinstance(raw.get("settings"), dict) and raw["settings"].get("native_claude_bridge") is True,
        }
        if "execution_targets" in raw:
            candidate["execution_targets"] = _extract_execution_targets(raw)
        if "model_pools" in raw:
            candidate["model_pools"] = _extract_model_pools(raw)
        if 'backend_plugins' in raw:
            candidate['backend_plugins'] = raw['backend_plugins']
        return {
            "revision": revision,
            "running": running,
            "candidate": candidate,
            "diff": _diff(running, candidate),
            "candidate_error": None,
            "candidate_initialized_from_live": from_live,
        }

    def set_native_bridge(self, running: dict, enabled: object, revision: object) -> dict:
        """只写明确的桥接开关候选；不安装插件、认证或执行模型任务。"""
        if type(enabled) is not bool:
            _fail(422, "enabled 必须是布尔值")
        with _lock_for(self.path), candidate_lock(self.path):
            raw = self._begin_write(revision)
            settings = raw.get("settings") or {}
            if not isinstance(settings, dict):
                _fail(422, "settings 必须是 mapping")
            raw["settings"] = {**settings, "native_claude_bridge": enabled}
            self._commit(raw)
        return self.describe(running)

    def set_backend_plugin(self, running: dict, plugin: object, enabled: object, revision: object) -> dict:
        """只登记受支持后端的启停候选，不管理外部服务或复制账号凭据。"""
        if plugin != "seatmux" or type(enabled) is not bool:
            _fail(422, "只支持 seatmux 和布尔 enabled")
        with _lock_for(self.path), candidate_lock(self.path):
            raw = self._begin_write(revision)
            if enabled and not isinstance(raw.get("external_sub"), dict):
                _fail(422, "请先显式配置独立 SeatMux 的 external_sub 安装路径；不会自动安装或猜测凭据目录")
            plugins = raw.get("backend_plugins") or {}
            if not isinstance(plugins, dict):
                _fail(422, "backend_plugins 必须是 mapping")
            raw["backend_plugins"] = {**plugins, "seatmux": {"enabled": enabled}}
            self._commit(raw)
        return self.describe(running)

    # ---------------------------------------------------------------- 写

    def _begin_write(self, revision: object) -> dict:
        """CAS 检查 + 解析。调用方必须已持有该路径的锁。"""
        wanted = _validate_revision(revision)
        data, _ = self._read_bytes()
        current = hashlib.sha256(data).hexdigest()
        if wanted != current:
            _fail(
                409,
                "候选 revision 冲突：候选已被其他修改，请刷新后重试",
            )
        return self._parse(data)

    def _providers(self, raw: dict) -> dict:
        providers = raw.get("providers")
        if not isinstance(providers, dict):
            _fail(422, "候选配置缺少 providers mapping")
        return providers

    def add(
        self,
        running: dict,
        provider: object,
        model: object,
        alias: object,
        revision: object,
    ) -> dict:
        """添加 {provider, model}，并把 alias 作为**显式消费者**接上。

        alias 可以是新名字，也可以是已存在的 alias（追加且去重）。
        ⛔ 不会自动把新模型塞进 Superior/Subordinate 等现有池。
        """
        _validate_name("provider", provider)
        _validate_name("model", model)
        _validate_name("alias", alias)
        assert isinstance(provider, str) and isinstance(model, str) and isinstance(alias, str)

        with _lock_for(self.path), candidate_lock(self.path):
            raw = self._begin_write(revision)
            providers_raw = self._providers(raw)
            spec_raw = providers_raw.get(provider)
            if spec_raw is None:
                _fail(404, f"未知 provider：{provider}")
            if not isinstance(spec_raw, dict):
                _fail(422, f"provider {provider} 的配置不是 mapping")

            models_raw = spec_raw.get("models")
            if models_raw is not None and not isinstance(models_raw, dict):
                _fail(422, f"provider {provider} 的 models 必须是 mapping")
            models = (
                {} if models_raw is None else dict(models_raw)
            )
            if model in models:
                _fail(409, f"模型已存在：{provider}/{model}")

            aliases_raw = raw.get("model_aliases")
            if aliases_raw is not None and not isinstance(aliases_raw, dict):
                _fail(422, "候选配置的 model_aliases 必须是 mapping")
            aliases = (
                {} if aliases_raw is None else dict(aliases_raw)
            )
            # canonical 目录会由 loader 派生 pool/target alias；手工写同名
            # alias 会让配置无法确定唯一来源，必须在 copy-on-write 前明确拒绝。
            derived_aliases: set[str] = set()
            pools_raw = raw.get("model_pools")
            if isinstance(pools_raw, dict):
                derived_aliases.update(
                    name for name in pools_raw if isinstance(name, str)
                )
            targets_declared = raw.get("execution_targets")
            if isinstance(targets_declared, dict):
                for target_id, target_spec in targets_declared.items():
                    if (
                        isinstance(target_id, str)
                        and isinstance(target_spec, dict)
                        and target_spec.get("provider") is not None
                    ):
                        derived_aliases.add(target_alias(target_id))
            if alias in derived_aliases:
                _fail(409, f"alias {alias} 由统一执行目录派生，不能手工写入")

            targets_raw = aliases.get(alias)
            if targets_raw is not None:
                if not isinstance(targets_raw, list):
                    _fail(422, f"alias {alias} 的目标必须是列表")
                if any(
                    _target_matches(item, provider, model)
                    for item in targets_raw
                ):
                    _fail(409, f"alias {alias} 已指向 {provider}/{model}")

            # 所有重复检查都已通过，才做 copy-on-write 并落结构。
            # YAML 锚点会让多个 provider/alias 共享同一个 mapping/list；只复制
            # 被选中的这一层，未选中的池与渠道保持原对象、原值不变。
            providers = dict(providers_raw)
            raw["providers"] = providers
            spec = dict(spec_raw)
            providers[provider] = spec
            spec["models"] = models
            raw["model_aliases"] = aliases

            models[model] = {}
            if targets_raw is None:
                aliases[alias] = [{"provider": provider, "model": model}]
            else:
                targets = list(targets_raw)
                targets.append({"provider": provider, "model": model})
                aliases[alias] = targets

            self._commit(raw)
        return self.describe(running)

    def delete(
        self,
        running: dict,
        provider: object,
        model: object,
        revision: object,
    ) -> dict:
        """删除指定 provider/model，并清掉所有 alias 对它的引用。

        空 alias 直接删除；如果删完候选不再有任何合法模型/alias，
        `GatewayConfig.load` 会拒绝 ⇒ 422 且候选字节不变。
        ⛔ 只按 provider id 精确定位，不影响同名模型的其他 provider。
        """
        _validate_name("provider", provider)
        _validate_name("model", model)
        assert isinstance(provider, str) and isinstance(model, str)

        with _lock_for(self.path), candidate_lock(self.path):
            raw = self._begin_write(revision)
            providers_raw = self._providers(raw)
            spec_raw = providers_raw.get(provider)
            if spec_raw is None:
                _fail(404, f"未知 provider：{provider}")
            if not isinstance(spec_raw, dict):
                _fail(422, f"provider {provider} 的配置不是 mapping")
            models_raw = spec_raw.get("models")
            if not isinstance(models_raw, dict) or model not in models_raw:
                _fail(404, f"模型不存在：{provider}/{model}")

            aliases_raw = raw.get("model_aliases")
            if aliases_raw is not None and not isinstance(aliases_raw, dict):
                _fail(422, "候选配置的 model_aliases 必须是 mapping")

            # execution_targets 是统一目录的身份引用，不像普通 alias 那样
            # 可以随删除模型一起清理；否则会留下 target 指向不存在模型的配置，
            # 并在发布时才以含糊的 schema 错误失败。
            targets_declared = raw.get("execution_targets")
            if isinstance(targets_declared, dict):
                refs = sorted(
                    target_id
                    for target_id, target_spec in targets_declared.items()
                    if isinstance(target_spec, dict)
                    and target_spec.get("provider") == provider
                    and target_spec.get("model") == model
                )
                if refs:
                    _fail(
                        409,
                        f"模型 {provider}/{model} 仍被统一执行目标引用：{', '.join(refs)}；"
                        "请先移除或改指向该 target 后重试",
                    )

            # 同 add：只复制会真正被改写的节点，共享锚点的其他引用保持不变。
            providers = dict(providers_raw)
            raw["providers"] = providers
            spec = dict(spec_raw)
            providers[provider] = spec
            models = dict(models_raw)
            spec["models"] = models
            del models[model]

            if aliases_raw is not None:
                aliases = dict(aliases_raw)
                raw["model_aliases"] = aliases
                for name in list(aliases.keys()):
                    targets = aliases[name]
                    if not isinstance(targets, list):
                        _fail(422, f"alias {name} 的目标必须是列表")
                    kept = [
                        item
                        for item in targets
                        if not _target_matches(item, provider, model)
                    ]
                    if len(kept) == len(targets):
                        continue  # 未选中：保留原共享 list，不重写
                    if kept:
                        aliases[name] = kept
                    else:
                        del aliases[name]

            self._commit(raw)
        return self.describe(running)

    def add_execution_target(self, running: dict, target_id: object,
                             target: object, revision: object) -> dict:
        """登记公开执行目标；复用原候选锁、CAS 与隔离 loader，不接收认证材料。"""
        _validate_name("target", target_id)
        if not isinstance(target, dict) or set(target) != {"agent", "gateway", "model", "account", "provider"}:
            _fail(422, "target 须恰好包含 agent/gateway/model/account/provider；不能提交凭据")
        with _lock_for(self.path), candidate_lock(self.path):
            raw = self._begin_write(revision)
            declared = raw.get("execution_targets") or {}
            if not isinstance(declared, dict):
                _fail(422, "execution_targets 必须是 mapping")
            if target_id in declared:
                _fail(409, "执行目标 ID 已存在；不会覆盖现有目标")
            raw["execution_targets"] = {**declared, target_id: target}
            raw.setdefault("model_pools", {})
            self._commit(raw)
        return self.describe(running)

    def replace_pool(
        self,
        running: dict,
        pool: object,
        targets: object,
        revision: object,
    ) -> dict:
        """整体替换一个角色池 alias 的**有序**成员序列。

        只允许 `agentos-superior` / `agentos-subordinate` 两个角色池：
          · 不新增/删除 provider 模型，只把池指向**候选里已登记**的模型；
          · 不改另一个池、其它 alias、provider 定义或运行中配置；
          · 目标必须存在且能接 Anthropic 请求：原生 adapter / protocols 入口 / 显式翻译；
            与运行时 outbound_for 共用协议判据，不绕过路由能力或付费闸门；
          · 非空、无重复；最后成员不可删由「空列表 422」保证。
        """
        if not isinstance(pool, str) or not pool:
            _fail(422, "pool 必须是非空字符串")
        if pool not in ROLE_POOL_ALIASES:
            _fail(404, f"未知模型池：{pool}")
        if not isinstance(targets, list) or not targets:
            _fail(422, "targets 必须是非空有序列表")

        with _lock_for(self.path), candidate_lock(self.path):
            raw = self._begin_write(revision)

            pools_raw = raw.get("model_pools")
            if (isinstance(pools_raw, dict) and pool in pools_raw
                    or (isinstance(raw.get("execution_targets"), dict)
                        and all(isinstance(item, str) for item in targets)
                        and pool not in (raw.get("model_aliases") or {}))):
                # 新建或编辑 canonical 池；已有 legacy alias 不隐式迁移。
                if not isinstance(targets, list) or not targets:
                    _fail(422, "targets 必须是非空有序目标 id 列表")
                for index, item in enumerate(targets):
                    if not isinstance(item, str) or not item:
                        _fail(422, f"targets[{index}] 必须是 execution_targets 的 id")
                if len(set(targets)) != len(targets):
                    _fail(422, "targets 中存在重复目标 id")
                declared = raw.get("execution_targets")
                if not isinstance(declared, dict):
                    _fail(422, "候选缺少 execution_targets，不能编辑统一池")
                for item in targets:
                    if item not in declared:
                        _fail(404, f"未知执行目标：{item}")
                pools = dict(pools_raw or {})
                pools[pool] = list(targets)
                raw["model_pools"] = pools
                self._commit(raw)
                return self.describe(running)

            providers_raw = self._providers(raw)
            normalized: list[tuple[str, str]] = []
            seen: set[tuple[str, str]] = set()
            for index, target in enumerate(targets):
                if not isinstance(target, dict) or set(target.keys()) != {"provider", "model"}:
                    _fail(422, f"targets[{index}] 必须恰好包含 provider 与 model")
                provider, model = target["provider"], target["model"]
                _validate_name("provider", provider)
                _validate_name("model", model)
                assert isinstance(provider, str) and isinstance(model, str)
                pair = (provider, model)
                if pair in seen:
                    _fail(422, f"targets 中存在重复成员：{provider}/{model}")
                seen.add(pair)
                normalized.append(pair)

            aliases_raw = raw.get("model_aliases")
            if not isinstance(aliases_raw, dict):
                if aliases_raw is None:
                    _fail(404, f"未知模型池：{pool}")
                _fail(422, "候选配置的 model_aliases 必须是 mapping")
            if pool not in aliases_raw:
                _fail(404, f"未知模型池：{pool}")
            if not isinstance(aliases_raw[pool], list):
                _fail(422, f"模型池 {pool} 的配置必须是列表")

            # 先逐目标验证「候选里确实有这个模型」，再做任何结构写入。
            for provider, model in normalized:
                spec_raw = providers_raw.get(provider)
                if spec_raw is None:
                    _fail(404, f"未知 provider：{provider}")
                if not isinstance(spec_raw, dict):
                    _fail(422, f"provider {provider} 的配置不是 mapping")
                models_raw = spec_raw.get("models")
                if not isinstance(models_raw, dict) or model not in models_raw:
                    _fail(404, f"模型不存在：{provider}/{model}")
                try:
                    spec = _parse_provider(provider, spec_raw)
                except (ConfigError, KeyError, TypeError, ValueError, OverflowError):
                    # 与独立 loader 一样只回白名单消息，异常可能带候选中的敏感值。
                    raise ModelConfigError(
                        422,
                        f"provider {provider} 的配置无效；请检查模型、用量及数值字段后重试",
                    ) from None
                if outbound_for(spec, PROTOCOL_ANTHROPIC) is None:
                    _fail(
                        422,
                        f"provider {provider} 不支持 Anthropic 协议；需要 anthropic adapter、"
                        "protocols.anthropic 原生入口或显式 translate: true",
                    )

            # copy-on-write：只替换目标池这一条 list，其它 alias 保持原对象/原值。
            # YAML 锚点可能让两个 alias 共享同一个 list；绝不能原地 append/清空。
            aliases = dict(aliases_raw)
            raw["model_aliases"] = aliases
            aliases[pool] = [
                {"provider": provider, "model": model}
                for provider, model in normalized
            ]

            self._commit(raw)
        return self.describe(running)

    # ---------------------------------------------------------------- 原子落盘

    def _commit(self, raw: dict) -> None:
        text = yaml.safe_dump(
            raw,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
            width=120,
        )
        self._validate_and_replace(text)

    def _validate_and_replace(self, text: str) -> None:
        """临时文件 → GatewayConfig.load 校验 → os.replace 原子替换。

        被校验的字节就是最终落盘的字节；失败时只删自己的临时文件，
        原候选一个字节都不动。临时文件 0600（候选里按不变量本就没有 key，
        但这层仍然加到权限上，避免以后有人往里塞凭据）。
        """
        parent = self.path.parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise ModelConfigError(
                500, "候选目录无法创建，请检查路径权限后重试"
            ) from None

        tmp: tempfile.NamedTemporaryFile | None = None
        tmp_path: Path | None = None
        try:
            tmp = tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(parent),
                prefix=".providers-candidate-",
                suffix=".yaml",
                delete=False,
            )
            tmp_path = Path(tmp.name)
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.chmod(tmp_path, 0o600)

            _validate_candidate_with_loader(tmp_path)

            os.replace(tmp_path, self.path)
            tmp_path = None
        except ModelConfigError:
            raise
        except OSError:
            raise ModelConfigError(
                500, "候选写入失败，请检查磁盘空间与目录权限后重试"
            ) from None
        finally:
            if tmp is not None and not tmp.closed:
                with contextlib.suppress(OSError):
                    tmp.close()
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()


__all__ = [
    "DEFAULT_CANDIDATE_PATH",
    "ModelCandidateStore",
    "ModelConfigError",
    "ROLE_POOL_ALIASES",
    "candidate_lock",
    "running_snapshot",
]
