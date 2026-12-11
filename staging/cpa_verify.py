#!/usr/bin/env python3
"""CPA 固定 provider/model 的隔离传输验证器。

用途：替代 `stage.sh verify` 里「只打聚合别名、回退也能 PASS」的旧探测方式。
本工具**只**通过公开 Gateway HTTP 面（`/v1/messages`、`/v1/chat/completions`）
验证候选配置里的每一个 provider/model：

  1. ``build_probe_config`` 从候选 YAML 克隆一份临时配置，为每个
     provider/model 追加**唯一、单腿**的内部测试 alias。原候选文件一个字节都不改。
  2. 调用方用这份临时配置启动隔离 Gateway（本工具不启动服务、不碰生产）。
  3. ``run_probes`` 按候选原始 provider/models 枚举**全部**必需 plan 用例
     （每个模型非流式 + SSE 各一次），逐个调用确定性的单腿 alias，并严格校验
     HTTP 200、``x-gateway-provider`` / ``x-gateway-model`` 身份、可见文本与
     流式终止标记。

设计边界（刻意不做的事）：

* 不读取真实 key：只用 ``yaml.safe_load`` 解析候选，**不加载** ``settings.env_files``。
* 不导入任何仍在演进的 runtime 模块；只依赖标准库 + ``httpx`` + ``PyYAML``。
* 不执行推理、不启动服务、不 promote。真实运行由父进程/owner 接线。
* 不把 ``GET /v1/models``、``/healthz``、聚合 alias 或 fallback 当作 PASS。
* payg/付费腿默认标记 ``excluded_by_policy``，只有显式 ``--with-paid`` 才加入
  required；不会借聚合 alias 自动付费。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator
from urllib.parse import quote, urlsplit

import httpx
import yaml

from orchestra.quota.ledger import read_disabled_providers

# --------------------------------------------------------------------------- 常量

ALIAS_PREFIX = "cpa-probe-"
PROMPT = "reply with exactly OK"
# 逐腿验收只要一条可见文本，但**不能**按「非推理模型」给 64：HY4 这类
# always-reasoning 模型会把预算全花在思考上，64 下返回 200 却没有 text，
# 被误判成 no_visible_text（实测 2026-11-09）。1024 足够思考后给出正文，
# 又不会把验收变成一次长生成。
MAX_TOKENS = 1024

#: 单次响应体上限（含 SSE 整流）。
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
#: 单行 SSE 上限（含行尾换行前）。
MAX_SSE_LINE_BYTES = 256 * 1024
#: 全部用例共享的总 deadline。
DEFAULT_TOTAL_DEADLINE_S = 240.0

#: 验证只允许打隔离网关；这三个端口分别是生产网关 / Antigravity / CPA 旧入口。
FORBIDDEN_PORTS = frozenset({8000, 8080, 8317})
#: 只接受字面 loopback，避免 DNS/代理把请求带到别处。
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})

#: adapter 名 → 入站协议。只支持同协议直通（与 providers/base.py 一致）。
ADAPTER_PROTOCOLS = {
    "openai": "openai",
    "openai_compatible": "openai",
    "anthropic": "anthropic",
}

PROTOCOL_PATHS = {
    "anthropic": "/v1/messages",
    "openai": "/v1/chat/completions",
}

#: manifest 只暴露这些「身份」字段（允许一层 binary/config/runtime 嵌套）。
MANIFEST_FIELDS = (
    "schema_version",
    "candidate_sha256",
    "binary_sha256",
    "runtime_config_sha256",
    "config_sha256",
    "manifest_sha256",
    "binary_path",
    "config_path",
    "runtime_config_path",
    "port",
    "created_at",
)
MANIFEST_CONTAINERS = ("binary", "config", "runtime")

OUTPUT_KEYS = frozenset(
    {"candidate_sha256", "required", "excluded_by_policy", "cases", "result",
     "cpa_manifest", "degraded"}
)
# 上游额度/容量耗尽导致的失败：不是网关协议缺陷，也不能由本仓修复。
# 这类 required 用例记为 degraded（失败读数原样保留），不阻塞同版本晋升；
# 400/身份不符/SSE 截断/超时等仍按 FAIL 处理。
DEGRADABLE_ERRORS = frozenset({"http_429", "http_502", "http_503"})
PASS_RESULTS = frozenset({"PASS", "PASS_WITH_DEGRADED"})
CASE_KEYS = frozenset(
    {
        "provider",
        "model",
        "protocol",
        "stream",
        "status",
        "observed_provider",
        "observed_model",
        "visible_text",
        "terminated",
        "ok",
        "error",
    }
)


class VerifyError(Exception):
    """验证器的可预期错误基类。"""


class VerifyUsageError(VerifyError):
    """参数/配置形状错误 → CLI 退出码 2。"""


class _ProbeError(Exception):
    """单个用例的传输/解析失败，携带稳定的机器码。"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# --------------------------------------------------------------------------- 小工具


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_token(value: Any, limit: int = 160) -> str:
    """把来自网络/文件的值裁成可安全落盘的短字符串。"""

    if value is None:
        return ""
    text = str(value)
    text = text.replace("\r", " ").replace("\n", " ").replace("\x00", "")
    # 其余控制字符也压掉，避免日志注入/JSON 里夹带终端转义。
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    return text[:limit]


def _safe_text(value: str, limit: int = 200) -> str:
    return _safe_token(value, limit)


def _transport_base(base_url: str) -> str:
    """校验 base_url 并把 host 规范成可拼路径的形式。"""

    if not isinstance(base_url, str) or not base_url.strip():
        raise VerifyUsageError("--base-url 必须是非空字符串")
    raw = base_url.strip()
    parts = urlsplit(raw)
    if parts.scheme.lower() != "http":
        raise VerifyUsageError("--base-url 只允许 http（验证器不接受 TLS/其它 scheme）")
    if parts.username or parts.password:
        raise VerifyUsageError("--base-url 不允许携带 userinfo")
    host = (parts.hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        raise VerifyUsageError(
            f"--base-url 只允许字面 loopback（{sorted(LOOPBACK_HOSTS)}），收到 {host!r}"
        )
    try:
        port = parts.port
    except ValueError as exc:
        raise VerifyUsageError(f"--base-url 端口非法：{exc}") from exc
    if port is None:
        port = 80
    if port in FORBIDDEN_PORTS:
        raise VerifyUsageError(
            f"--base-url 端口 {port} 属于生产/旧入口（禁止 {sorted(FORBIDDEN_PORTS)}）"
        )
    if parts.path not in ("", "/"):
        raise VerifyUsageError("--base-url 只能是 origin，不能带路径")
    if parts.query or parts.fragment:
        raise VerifyUsageError("--base-url 不能带 query/fragment")
    shown_host = f"[{host}]" if ":" in host else host
    return f"http://{shown_host}:{port}"


def probe_alias(provider: str, model: str) -> str:
    """确定性的单腿内部 alias：sha256(provider/model)。"""

    digest = hashlib.sha256(f"{provider}/{model}".encode("utf-8")).hexdigest()
    return f"{ALIAS_PREFIX}{digest}"


def _repo_root() -> Path:
    # staging/cpa_verify.py → orchestra/
    return Path(__file__).resolve().parents[1]


def production_config_path() -> Path:
    return _repo_root() / "config" / "providers.live.yaml"


def _refuse_unsafe_output(output: Path, *, candidate: Path) -> None:
    """拒绝把生成物写到候选源或生产配置上。"""

    out = output.expanduser().resolve()
    if out == candidate.resolve():
        raise VerifyUsageError("--output 不能覆盖 --candidate 源文件")
    if out.name == "providers.live.yaml":
        raise VerifyUsageError("--output 不能指向生产配置 providers.live.yaml")
    if out == production_config_path().resolve():
        raise VerifyUsageError("--output 不能覆盖生产配置")


def _atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    """同目录临时文件 + fsync + os.replace，避免半截文件。"""

    path = path.expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    os.chmod(path, mode)


# --------------------------------------------------------------------------- 候选解析


@dataclass(frozen=True)
class ProbeTarget:
    provider: str
    model: str
    protocol: str
    billing: str

    @property
    def is_plan(self) -> bool:
        return self.billing.strip().lower() == "plan"

    @property
    def alias(self) -> str:
        return probe_alias(self.provider, self.model)


def _load_candidate(candidate_path: str | Path) -> tuple[Path, bytes, dict[str, Any]]:
    path = Path(candidate_path).expanduser().resolve()
    if not path.is_file():
        raise VerifyUsageError(f"候选配置不存在：{path}")
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise VerifyUsageError(f"候选配置不可读：{path}") from exc
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VerifyUsageError(f"候选配置不是 UTF-8：{path}") from exc
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise VerifyUsageError(f"候选配置 YAML 解析失败：{exc.__class__.__name__}") from exc
    if not isinstance(raw, dict):
        raise VerifyUsageError("候选配置顶层必须是 mapping")
    providers = raw.get("providers")
    if not isinstance(providers, dict) or not providers:
        raise VerifyUsageError("候选配置缺少非空 providers")
    for pid, spec in providers.items():
        if not isinstance(pid, str) or not pid:
            raise VerifyUsageError("provider id 必须是非空字符串")
        if not isinstance(spec, dict):
            raise VerifyUsageError(f"provider {pid}: 必须是 mapping")
    aliases = raw.get("model_aliases", {})
    if aliases is not None and not isinstance(aliases, dict):
        raise VerifyUsageError("model_aliases 必须是 mapping")
    return path, raw_bytes, raw


def _targets(raw: dict[str, Any]) -> list[ProbeTarget]:
    """按候选原始顺序枚举全部 provider/model（不做前 N 截断）。"""

    out: list[ProbeTarget] = []
    for pid, spec in raw["providers"].items():
        adapter = spec.get("adapter")
        protocol = ADAPTER_PROTOCOLS.get(adapter) if isinstance(adapter, str) else None
        if protocol is None:
            raise VerifyUsageError(
                f"provider {pid}: 不支持的 adapter {adapter!r}；"
                f"仅支持 {sorted(ADAPTER_PROTOCOLS)}"
            )
        billing = spec.get("billing", "plan")
        if not isinstance(billing, str) or not billing.strip():
            raise VerifyUsageError(f"provider {pid}: billing 必须是非空字符串")
        models = spec.get("models")
        if not isinstance(models, dict) or not models:
            raise VerifyUsageError(f"provider {pid}: models 必须是非空 mapping")
        for model in models:
            if not isinstance(model, str) or not model:
                raise VerifyUsageError(f"provider {pid}: model 名必须是非空字符串")
            out.append(ProbeTarget(pid, model, protocol, billing))
    return out


# --------------------------------------------------------------------------- 1. probe 配置


def build_probe_config(candidate_path: str | Path, output_path: str | Path) -> Path:
    """克隆候选并追加每个 provider/model 的唯一单腿 alias。

    原候选只读；输出文件 0600；拒绝覆盖候选源/生产配置。返回实际写出的路径。
    """

    candidate, _raw_bytes, raw = _load_candidate(candidate_path)
    output = Path(output_path).expanduser().resolve()
    _refuse_unsafe_output(output, candidate=candidate)

    # 只做语义克隆：保留所有 providers/models/原始 alias 与 settings。
    import copy

    cloned = copy.deepcopy(raw)
    aliases = cloned.get("model_aliases")
    if aliases is None:
        aliases = {}
        cloned["model_aliases"] = aliases
    if not isinstance(aliases, dict):  # _load_candidate 已校验，这里防御性再查
        raise VerifyUsageError("model_aliases 必须是 mapping")

    for target in _targets(raw):
        alias = target.alias
        expected = [f"{target.provider}/{target.model}"]
        existing = aliases.get(alias)
        if existing is not None and not _alias_is_single_leg(existing, target):
            raise VerifyUsageError(
                f"内部 alias {alias} 已存在且不是单腿 {target.provider}/{target.model}"
            )
        aliases[alias] = expected

    text = yaml.safe_dump(
        cloned,
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=False,
    )
    try:
        _atomic_write(output, text.encode("utf-8"), mode=0o600)
    except OSError as exc:
        raise VerifyUsageError(f"probe 配置写入失败：{output}") from exc
    return output


def _alias_is_single_leg(value: Any, target: ProbeTarget) -> bool:
    """判断已有 alias 是否恰好就是这一条 provider/model。"""

    if not isinstance(value, list) or len(value) != 1:
        return False
    item = value[0]
    if isinstance(item, str):
        return item == f"{target.provider}/{target.model}"
    if isinstance(item, dict):
        return item.get("provider") == target.provider and item.get("model") == target.model
    return False


# --------------------------------------------------------------------------- 响应解析


def _text_of(value: Any) -> str:
    """从 content 字段抽取可见文本；忽略 thinking/reasoning。"""

    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                kind = item.get("type")
                if kind in ("text", "output_text", "text_delta"):
                    text = item.get("text")
                    if isinstance(text, str):
                        parts.append(text)
        return "".join(parts)
    return ""


def _nonstream_visible_text(payload: Any, protocol: str) -> str:
    if not isinstance(payload, dict):
        raise _ProbeError("invalid_json")
    if protocol == "anthropic":
        content = payload.get("content")
        # content 是字符串也接受（部分兼容实现会这样返回）。
        return _text_of(content).strip()
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            message = first.get("message")
            if isinstance(message, dict):
                text = _text_of(message.get("content"))
                if text.strip():
                    return text.strip()
            # 兼容旧 completions 形状。
            text = _text_of(first.get("text"))
            if text.strip():
                return text.strip()
    return ""


def _iter_sse_lines(
    response: httpx.Response, deadline: float
) -> Iterator[bytes]:
    """流式读取 SSE 行，并强制执行总量/单行/deadline 上限。

    ⚠️ 这里刻意不把「EOF 时残留的半行」当成完整事件 —— 由调用方判断是否
    真的收到了 message_stop / [DONE]。
    """

    buf = bytearray()
    total = 0
    for chunk in response.iter_bytes():
        if time.monotonic() > deadline:
            raise _ProbeError("deadline_exceeded")
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise _ProbeError("response_too_large")
        buf.extend(chunk)
        while True:
            idx = buf.find(b"\n")
            if idx < 0:
                if len(buf) > MAX_SSE_LINE_BYTES:
                    raise _ProbeError("sse_line_too_large")
                break
            if idx > MAX_SSE_LINE_BYTES:
                raise _ProbeError("sse_line_too_large")
            line = bytes(buf[:idx])
            del buf[: idx + 1]
            if line.endswith(b"\r"):
                line = line[:-1]
            yield line
    # EOF：残留行仍受单行上限约束；是否算成功由终止标记决定。
    if len(buf) > MAX_SSE_LINE_BYTES:
        raise _ProbeError("sse_line_too_large")
    if buf:
        yield bytes(buf)


def _iter_sse_events(lines: Iterable[bytes]) -> Iterator[tuple[str | None, str]]:
    """把 SSE 行切成 (event_name, data)。忽略注释行与无 data 的空块。"""

    event: str | None = None
    data_lines: list[str] = []
    for raw_line in lines:
        if raw_line == b"":
            if data_lines:
                yield event, "\n".join(data_lines)
            event = None
            data_lines = []
            continue
        if raw_line.startswith(b":"):
            continue
        if raw_line.startswith(b"event:"):
            event = raw_line[6:].strip().decode("utf-8", "replace")
            continue
        if raw_line.startswith(b"data:"):
            data_lines.append(raw_line[5:].lstrip().decode("utf-8", "replace"))
    # ⛔ 末尾没有空行分隔的事件块**不派发**：SSE 只有在空行后才算完整帧。
    # 否则「上游写完 message_stop 数据就断」会被 EOF 悄悄补成成功。
    # （_iter_sse_lines 会产出 EOF 残留行，这里刻意丢弃。）


def _sse_result(lines: Iterable[bytes], protocol: str) -> tuple[str, bool]:
    """返回 (可见文本, 是否看到协议终止标记)。"""

    parts: list[str] = []
    terminated = False
    for event, data in _iter_sse_events(lines):
        if event == "error":
            raise _ProbeError("upstream_sse_error")
        if protocol == "openai" and data.strip() == "[DONE]":
            terminated = True
            continue
        try:
            payload = json.loads(data)
        except (TypeError, ValueError):
            # 空 data 块忽略；非空但坏 JSON = 传输不可信。
            if data.strip():
                raise _ProbeError("invalid_sse_json") from None
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("type") == "error" or payload.get("error") is not None:
            # 已有文本和终止帧也不能抵消显式错误；不把上游错误正文落盘。
            raise _ProbeError("upstream_sse_error")
        kind = payload.get("type") or event
        if kind == "message_stop":
            terminated = True
            continue
        if protocol == "anthropic":
            if kind == "content_block_start":
                block = payload.get("content_block")
                if isinstance(block, dict) and block.get("type") == "text":
                    text = block.get("text")
                    if isinstance(text, str):
                        parts.append(text)
            elif kind == "content_block_delta":
                delta = payload.get("delta")
                if isinstance(delta, dict) and delta.get("type") == "text_delta":
                    text = delta.get("text")
                    if isinstance(text, str):
                        parts.append(text)
        else:
            choices = payload.get("choices")
            if isinstance(choices, list):
                for choice in choices:
                    if not isinstance(choice, dict):
                        continue
                    delta = choice.get("delta")
                    if isinstance(delta, dict):
                        text = _text_of(delta.get("content"))
                        if text:
                            parts.append(text)
                    message = choice.get("message")
                    if isinstance(message, dict):
                        text = _text_of(message.get("content"))
                        if text:
                            parts.append(text)
    return "".join(parts).strip(), terminated


def _read_bounded(response: httpx.Response, deadline: float) -> bytes:
    total = bytearray()
    for chunk in response.iter_bytes():
        if time.monotonic() > deadline:
            raise _ProbeError("deadline_exceeded")
        total.extend(chunk)
        if len(total) > MAX_RESPONSE_BYTES:
            raise _ProbeError("response_too_large")
    return bytes(total)


# --------------------------------------------------------------------------- 2. 单用例


@dataclass
class CasePlan:
    target: ProbeTarget
    stream: bool
    required: bool
    status: str = "not_run"
    observed_provider: str | None = None
    observed_model: str | None = None
    visible_text: str = ""
    terminated: bool = False
    ok: bool = False
    error: str = ""

    def descriptor(self) -> dict[str, Any]:
        return {
            "provider": self.target.provider,
            "model": self.target.model,
            "protocol": self.target.protocol,
            "stream": self.stream,
        }

    def as_output(self) -> dict[str, Any]:
        out = self.descriptor()
        out.update(
            {
                "status": self.status,
                "observed_provider": self.observed_provider,
                "observed_model": self.observed_model,
                "visible_text": self.visible_text,
                "terminated": self.terminated,
                "ok": self.ok,
                "error": self.error,
            }
        )
        return out


def _probe_case(
    client: httpx.Client,
    base: str,
    plan: CasePlan,
    *,
    deadline: float,
) -> None:
    """执行单个用例并把结果写回 ``plan``（不抛可预期异常）。"""

    target = plan.target
    path = PROTOCOL_PATHS[target.protocol]
    url = f"{base}{path}"
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        plan.status = "not_run"
        plan.error = "deadline_exceeded"
        return

    body: dict[str, Any] = {
        "model": target.alias,
        "max_tokens": MAX_TOKENS,
        "messages": [{"role": "user", "content": PROMPT}],
        "stream": plan.stream,
    }
    headers = {
        "content-type": "application/json",
        "accept": "text/event-stream" if plan.stream else "application/json",
        # 每个 case 一个全新会话：避免粘滞/账号绑定把不同用例串成同一条链。
        "x-session-id": f"cpa-verify-{uuid.uuid4().hex}",
    }
    timeout = httpx.Timeout(remaining)

    try:
        with client.stream(
            "POST", url, json=body, headers=headers, timeout=timeout
        ) as response:
            plan.observed_provider = _safe_token(response.headers.get("x-gateway-provider"))
            plan.observed_model = _safe_token(response.headers.get("x-gateway-model"))
            if response.status_code != 200:
                plan.error = f"http_{response.status_code}"
                plan.status = "fail"
                return
            if plan.observed_provider != target.provider:
                plan.error = "provider_identity_mismatch"
                plan.status = "fail"
                return
            if plan.observed_model != target.model:
                plan.error = "model_identity_mismatch"
                plan.status = "fail"
                return

            if plan.stream:
                lines = _iter_sse_lines(response, deadline)
                text, terminated = _sse_result(lines, target.protocol)
                plan.visible_text = _safe_text(text)
                plan.terminated = terminated
                if not terminated:
                    plan.error = "sse_not_terminated"
                    plan.status = "fail"
                    return
                if not text:
                    plan.error = "no_visible_text"
                    plan.status = "fail"
                    return
            else:
                payload_bytes = _read_bounded(response, deadline)
                try:
                    payload = json.loads(payload_bytes)
                except (TypeError, ValueError):
                    plan.error = "invalid_json"
                    plan.status = "fail"
                    return
                text = _nonstream_visible_text(payload, target.protocol)
                plan.visible_text = _safe_text(text)
                # 非流式：只有整段 body 读完且身份/JSON 都正确才算 terminated。
                plan.terminated = True
                if not text:
                    plan.error = "no_visible_text"
                    plan.status = "fail"
                    return

            plan.ok = True
            plan.status = "pass"
            plan.error = ""
    except _ProbeError as exc:
        plan.status = "fail"
        plan.error = exc.code
    except httpx.TimeoutException:
        plan.status = "fail"
        plan.error = "timeout"
    except httpx.HTTPError as exc:
        plan.status = "fail"
        plan.error = f"transport_{exc.__class__.__name__.lower()}"
    except OSError as exc:
        plan.status = "fail"
        plan.error = f"os_{exc.__class__.__name__.lower()}"
    except Exception as exc:  # noqa: BLE001 - 不泄漏异常文本，只留稳定错误码
        plan.status = "fail"
        plan.error = f"unexpected_{exc.__class__.__name__.lower()}"


# --------------------------------------------------------------------------- 3. 运行


def _manifest_info(manifest_path: str | Path) -> dict[str, Any]:
    path = Path(manifest_path).expanduser().resolve()
    if not path.is_file():
        raise VerifyUsageError(f"CPA manifest 不存在：{path}")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise VerifyUsageError(f"CPA manifest 不可读：{path}") from exc
    try:
        raw = json.loads(data)
    except (TypeError, ValueError):
        try:
            raw = yaml.safe_load(data.decode("utf-8"))
        except (UnicodeDecodeError, yaml.YAMLError) as exc:
            raise VerifyUsageError("CPA manifest 既不是 JSON 也不是 YAML") from exc
    if not isinstance(raw, dict):
        raise VerifyUsageError("CPA manifest 顶层必须是 mapping")

    info: dict[str, Any] = {"sha256": _sha256(data)}
    for name in MANIFEST_FIELDS:
        value = raw.get(name)
        if isinstance(value, (str, int, float, bool)):
            info[name] = _safe_scalar(value)
    for container in MANIFEST_CONTAINERS:
        nested = raw.get(container)
        if not isinstance(nested, dict):
            continue
        for name in MANIFEST_FIELDS:
            value = nested.get(name)
            if isinstance(value, (str, int, float, bool)):
                info[f"{container}.{name}"] = _safe_scalar(value)
    return info


def _safe_scalar(value: str | int | float | bool) -> Any:
    if isinstance(value, str):
        return _safe_token(value)
    return value


def sync_provider_controls(
    candidate_path: str | Path, base_url: str, control_ledger: str | Path,
) -> frozenset[str]:
    """从生产原生账本派生隔离实例的启停状态，并核对 HTTP 消费结果。"""
    _, _, raw = _load_candidate(candidate_path)
    base = _transport_base(base_url)
    try:
        disabled = read_disabled_providers(control_ledger)
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=10) as client:
            for pid in raw["providers"]:
                response = client.put(
                    f"{base}/admin/providers/{quote(pid, safe='')}",
                    json={"disabled": pid in disabled},
                )
                response.raise_for_status()
                if response.json().get("disabled") is not (pid in disabled):
                    raise VerifyUsageError(f"隔离实例未消费渠道启停状态：{pid}")
    except (ValueError, httpx.HTTPError) as exc:
        raise VerifyUsageError("渠道启停同步失败；检查生产账本和隔离实例管理接口") from exc
    return disabled


def _build_plan(
    targets: list[ProbeTarget], *, include_paid: bool,
    disabled: frozenset[str] = frozenset(),
) -> list[CasePlan]:
    plans: list[CasePlan] = []
    for target in targets:
        required = (target.is_plan or include_paid) and target.provider not in disabled
        for stream in (False, True):
            plan = CasePlan(target=target, stream=stream, required=required)
            if not required:
                plan.status = "excluded_by_policy"
                if target.provider in disabled:
                    plan.error = "provider_disabled"
            plans.append(plan)
    return plans


def run_probes(
    candidate_path: str | Path,
    base_url: str,
    output_path: str | Path,
    include_paid: bool = False,
    *,
    cpa_manifest: str | Path | None = None,
    total_deadline_s: float | None = None,
    control_ledger: str | Path | None = None,
) -> dict[str, Any]:
    """对已用 probe 配置启动的隔离 Gateway 跑完整必需用例矩阵。

    ``base_url`` 必须是字面 loopback http，且不能是生产/旧入口端口。
    任何 required 用例失败 → ``result="FAIL"``（CLI 退出码 1）。
    """

    candidate, raw_bytes, raw = _load_candidate(candidate_path)
    output = Path(output_path).expanduser().resolve()
    _refuse_unsafe_output(output, candidate=candidate)
    base = _transport_base(base_url)
    if total_deadline_s is None:
        # 运行时读取常量，便于调用方/测试按需收紧；默认仍为 240s。
        total_deadline_s = DEFAULT_TOTAL_DEADLINE_S
    if not isinstance(total_deadline_s, (int, float)) or total_deadline_s <= 0:
        raise VerifyUsageError("total_deadline_s 必须是正数")

    disabled = (
        sync_provider_controls(candidate, base, control_ledger)
        if control_ledger is not None else frozenset()
    )
    targets = _targets(raw)
    plans = _build_plan(targets, include_paid=include_paid, disabled=disabled)
    required = [p for p in plans if p.required]
    excluded = [p for p in plans if not p.required]
    if not required:
        raise VerifyUsageError(
            "候选没有 plan billing 用例；如确需验证付费腿请显式 --with-paid"
        )

    manifest_info = _manifest_info(cpa_manifest) if cpa_manifest else None
    deadline = time.monotonic() + float(total_deadline_s)

    # trust_env=False：不读 HTTP(S)_PROXY / netrc，避免请求被环境代理带出 loopback。
    with httpx.Client(trust_env=False, follow_redirects=False) as client:
        for plan in required:
            if time.monotonic() >= deadline:
                # 超时未跑项保留在输出里，绝不静默省略。
                plan.status = "not_run"
                plan.ok = False
                plan.error = "deadline_exceeded"
                continue
            _probe_case(client, base, plan, deadline=deadline)

    degraded = [
        plan for plan in required
        if not plan.ok and plan.error in DEGRADABLE_ERRORS
    ]
    for plan in degraded:
        plan.status = "degraded"
    hard_fail = [
        plan for plan in required
        if not plan.ok and plan.error not in DEGRADABLE_ERRORS
    ]
    if hard_fail:
        verdict = "FAIL"
    elif degraded:
        verdict = "PASS_WITH_DEGRADED"
    else:
        verdict = "PASS"
    result: dict[str, Any] = {
        "candidate_sha256": _sha256(raw_bytes),
        "required": [p.descriptor() for p in required],
        "excluded_by_policy": [p.descriptor() for p in excluded],
        "cases": [p.as_output() for p in plans],
        "result": verdict,
        "degraded": [
            {**p.descriptor(), "error": p.error} for p in degraded
        ],
    }
    if manifest_info is not None:
        result["cpa_manifest"] = manifest_info

    # 输出只含白名单字段；先断言一次，防止后续维护误加敏感键。
    assert set(result) <= OUTPUT_KEYS, set(result) - OUTPUT_KEYS
    for case in result["cases"]:
        assert set(case) == CASE_KEYS, set(case) ^ CASE_KEYS

    try:
        _atomic_write(
            output,
            json.dumps(result, ensure_ascii=False, indent=2, sort_keys=False).encode("utf-8"),
            mode=0o600,
        )
    except OSError as exc:
        raise VerifyUsageError(f"验证结果写入失败：{output}") from exc
    return result


# --------------------------------------------------------------------------- CLI


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cpa_verify.py",
        description="固定 provider/model 的隔离 HTTP 传输验证器（不启动服务、不 promote）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    cfg = sub.add_parser("config", help="从候选克隆 probe 配置（单腿 alias，0600）")
    cfg.add_argument("--candidate", required=True)
    cfg.add_argument("--output", required=True)

    run = sub.add_parser("run", help="对隔离 Gateway 跑全部必需用例")
    run.add_argument("--candidate", required=True)
    run.add_argument("--base-url", required=True)
    run.add_argument("--output", required=True)
    run.add_argument("--control-ledger", default=None, help="只读生产原生启停状态，并同步到隔离实例")
    controls = sub.add_parser("sync-controls", help="同步并核对隔离实例的生产渠道启停状态")
    controls.add_argument("--candidate", required=True)
    controls.add_argument("--base-url", required=True)
    controls.add_argument("--control-ledger", required=True)
    run.add_argument(
        "--with-paid",
        action="store_true",
        help="把 payg/付费腿加入 required（默认 excluded_by_policy）",
    )
    run.add_argument(
        "--cpa-manifest",
        default=None,
        help="可选：绑定 manifest 文件 SHA 与其声明的 binary/config 身份字段",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse 的用法错误统一映射为 2
        return 2 if exc.code not in (0, None) else 0

    try:
        if args.command == "config":
            path = build_probe_config(args.candidate, args.output)
            print(f"probe config written: {path}")
            return 0
        if args.command == "sync-controls":
            disabled = sync_provider_controls(args.candidate, args.base_url, args.control_ledger)
            print(json.dumps({"disabled": sorted(disabled)}, ensure_ascii=False))
            return 0
        result = run_probes(
            args.candidate,
            args.base_url,
            args.output,
            include_paid=args.with_paid,
            cpa_manifest=args.cpa_manifest,
            control_ledger=args.control_ledger,
        )
        print(json.dumps({"result": result["result"]}, ensure_ascii=False))
        return 0 if result["result"] in PASS_RESULTS else 1
    except VerifyUsageError as exc:
        print(f"cpa_verify: {exc}", file=sys.stderr)
        return 2
    except VerifyError as exc:
        print(f"cpa_verify: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
