#!/usr/bin/env python3
"""Isolated transport verifier for a fixed CPA provider/model.

Purpose: replace the legacy probes in `stage.sh verify` that could PASS through aggregate aliases or fallback.
This tool uses only the public Gateway HTTP surface (`/v1/messages`、`/v1/chat/completions`)
to verify every provider/model in the candidate configuration:

  1. ``build_probe_config`` Clone the candidate YAML into a temporary configuration and append a
     unique, single-leg internal test alias for each provider/model. The candidate remains byte-for-byte unchanged.
  2. The caller starts an isolated Gateway with this temporary configuration; this tool never starts services or touches production.
  3. ``run_probes`` Enumerate ALL required plan cases from the original candidate providers/models
     (one non-streaming request and one SSE request per model), call deterministic single-leg aliases, and strictly validate
     HTTP 200、``x-gateway-provider`` / ``x-gateway-model`` identity, visible text and
     stream termination markers.

Scope boundaries:

* Never read real keys: use only ``yaml.safe_load`` to parse the candidate; never load ``settings.env_files``.
* Do not import evolving runtime modules; depend only on the standard library and ``httpx`` + ``PyYAML``.
* Do not run inference, start services or promote. The parent process/owner supplies the runtime connection.
* Never treat ``GET /v1/models``、``/healthz``, aggregate aliases or fallback as PASS.
* Mark payg/paid legs as ``excluded_by_policy``by default; only explicit ``--with-paid`` includes them in
  required. Aggregate aliases never authorize automatic spending.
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

# --------------------------------------------------------------------------- Constants

ALIAS_PREFIX = "cpa-probe-"
PROMPT = "reply with exactly OK"
# Per-leg acceptance needs visible text, but a budget of 64 is unsafe even for supposedly non-reasoning models:
# always-reasoning models such as HY4 can spend the entire budget on reasoning and return HTTP 200 without text.
# This produced false no_visible_text failures in the 2026-11-09 measurement. A budget of 1024 leaves room for visible output
# without turning acceptance into a long generation.
MAX_TOKENS = 1024

#: Maximum response bytes, including the entire SSE stream.
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
#: Maximum SSE line bytes, including bytes before the trailing newline.
MAX_SSE_LINE_BYTES = 256 * 1024
#: Total deadline shared by all cases.
DEFAULT_TOTAL_DEADLINE_S = 240.0

#: Only isolated gateways are allowed; these ports are the production gateway, Antigravity and legacy CPA entrypoints.
FORBIDDEN_PORTS = frozenset({8000, 8080, 8317})
#: Accept only literal loopback addresses to prevent DNS/proxy egress.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})

#: Adapter name to inbound protocol. Only same-protocol passthrough is supported, as in providers/base.py.
ADAPTER_PROTOCOLS = {
    "openai": "openai",
    "openai_compatible": "openai",
    "anthropic": "anthropic",
}

PROTOCOL_PATHS = {
    "anthropic": "/v1/messages",
    "openai": "/v1/chat/completions",
}

#: Only these identity fields are exposed in the manifest; one binary/config/runtime nesting level is allowed.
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
# Upstream quota/capacity exhaustion is not a gateway protocol defect and cannot be repaired in this repository.
# Record these required cases as degraded, preserving the failure readings, without blocking same-version promotion.
# HTTP 400, identity mismatch, truncated SSE, timeout and other failures remain FAIL.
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
    """Base class for expected verifier errors."""


class VerifyUsageError(VerifyError):
    """Invalid arguments/configuration shape: CLI exit code 2."""


class _ProbeError(Exception):
    """Single-case transport/parser failure with a stable machine code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# --------------------------------------------------------------------------- Helpers


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_token(value: Any, limit: int = 160) -> str:
    """Trim network/file values to short strings safe for persistence."""

    if value is None:
        return ""
    text = str(value)
    text = text.replace("\r", " ").replace("\n", " ").replace("\x00", "")
    # Remove other control characters too, preventing log injection or terminal escapes in JSON.
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    return text[:limit]


def _safe_text(value: str, limit: int = 200) -> str:
    return _safe_token(value, limit)


def _transport_base(base_url: str) -> str:
    """Validate base_url and normalize its host for path construction."""

    if not isinstance(base_url, str) or not base_url.strip():
        raise VerifyUsageError("--base-url must be a nonempty string")
    raw = base_url.strip()
    parts = urlsplit(raw)
    if parts.scheme.lower() != "http":
        raise VerifyUsageError("--base-url allows only http; TLS and other schemes are unsupported")
    if parts.username or parts.password:
        raise VerifyUsageError("--base-url must not contain userinfo")
    host = (parts.hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        raise VerifyUsageError(
            f"--base-url allows only literal loopback ({sorted(LOOPBACK_HOSTS)}); received {host!r}"
        )
    try:
        port = parts.port
    except ValueError as exc:
        raise VerifyUsageError(f"--base-url has an invalid port: {exc}") from exc
    if port is None:
        port = 80
    if port in FORBIDDEN_PORTS:
        raise VerifyUsageError(
            f"--base-url port {port} is a production/legacy entrypoint (forbidden {sorted(FORBIDDEN_PORTS)})"
        )
    if parts.path not in ("", "/"):
        raise VerifyUsageError("--base-url must be an origin without a path")
    if parts.query or parts.fragment:
        raise VerifyUsageError("--base-url must not contain a query or fragment")
    shown_host = f"[{host}]" if ":" in host else host
    return f"http://{shown_host}:{port}"


def probe_alias(provider: str, model: str) -> str:
    """Deterministic single-leg internal alias: sha256(provider/model)."""

    digest = hashlib.sha256(f"{provider}/{model}".encode("utf-8")).hexdigest()
    return f"{ALIAS_PREFIX}{digest}"


def _repo_root() -> Path:
    # staging/cpa_verify.py → orchestra/
    return Path(__file__).resolve().parents[1]


def production_config_path() -> Path:
    return _repo_root() / "config" / "providers.live.yaml"


def _refuse_unsafe_output(output: Path, *, candidate: Path) -> None:
    """Refuse to overwrite the candidate source or production configuration."""

    out = output.expanduser().resolve()
    if out == candidate.resolve():
        raise VerifyUsageError("--output must not overwrite the --candidate source")
    if out.name == "providers.live.yaml":
        raise VerifyUsageError("--output must not point to production configuration providers.live.yaml")
    if out == production_config_path().resolve():
        raise VerifyUsageError("--output must not overwrite production configuration")


def _atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Write atomically with a same-directory temporary file, fsync and os.replace."""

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


# --------------------------------------------------------------------------- Candidate parsing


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
        raise VerifyUsageError(f"Candidate configuration not found: {path}")
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise VerifyUsageError(f"Candidate configuration is unreadable: {path}") from exc
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VerifyUsageError(f"Candidate configuration is not UTF-8: {path}") from exc
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise VerifyUsageError(f"Candidate configuration YAML parsing failed: {exc.__class__.__name__}") from exc
    if not isinstance(raw, dict):
        raise VerifyUsageError("Candidate configuration must be a top-level mapping")
    providers = raw.get("providers")
    if not isinstance(providers, dict) or not providers:
        raise VerifyUsageError("Candidate configuration requires nonempty providers")
    for pid, spec in providers.items():
        if not isinstance(pid, str) or not pid:
            raise VerifyUsageError("provider id must be a nonempty string")
        if not isinstance(spec, dict):
            raise VerifyUsageError(f"provider {pid}: must be a mapping")
    aliases = raw.get("model_aliases", {})
    if aliases is not None and not isinstance(aliases, dict):
        raise VerifyUsageError("model_aliases must be a mapping")
    return path, raw_bytes, raw


def _targets(raw: dict[str, Any]) -> list[ProbeTarget]:
    """Enumerate all provider/models in original candidate order, without a first-N limit."""

    out: list[ProbeTarget] = []
    for pid, spec in raw["providers"].items():
        adapter = spec.get("adapter")
        protocol = ADAPTER_PROTOCOLS.get(adapter) if isinstance(adapter, str) else None
        if protocol is None:
            raise VerifyUsageError(
                f"provider {pid}: unsupported adapter {adapter!r};"
                f"supports only {sorted(ADAPTER_PROTOCOLS)}"
            )
        billing = spec.get("billing", "plan")
        if not isinstance(billing, str) or not billing.strip():
            raise VerifyUsageError(f"provider {pid}: billing must be a nonempty string")
        models = spec.get("models")
        if not isinstance(models, dict) or not models:
            raise VerifyUsageError(f"provider {pid}: models must be a nonempty mapping")
        for model in models:
            if not isinstance(model, str) or not model:
                raise VerifyUsageError(f"provider {pid}: model name must be a nonempty string")
            out.append(ProbeTarget(pid, model, protocol, billing))
    return out


# --------------------------------------------------------------------------- 1. Probe configuration


def build_probe_config(candidate_path: str | Path, output_path: str | Path) -> Path:
    """Clone the candidate and append a unique single-leg alias for each provider/model.

    Read the candidate only; write mode 0600 output and refuse candidate/production overwrites. Return the written path.
    """

    candidate, _raw_bytes, raw = _load_candidate(candidate_path)
    output = Path(output_path).expanduser().resolve()
    _refuse_unsafe_output(output, candidate=candidate)

    # Semantic clone only: retain every provider/model, original alias and setting.
    import copy

    cloned = copy.deepcopy(raw)
    aliases = cloned.get("model_aliases")
    if aliases is None:
        aliases = {}
        cloned["model_aliases"] = aliases
    if not isinstance(aliases, dict):  # Already validated by _load_candidate; check again defensively.
        raise VerifyUsageError("model_aliases must be a mapping")

    for target in _targets(raw):
        alias = target.alias
        expected = [f"{target.provider}/{target.model}"]
        existing = aliases.get(alias)
        if existing is not None and not _alias_is_single_leg(existing, target):
            raise VerifyUsageError(
                f"Internal alias {alias} already exists and is not single-leg {target.provider}/{target.model}"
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
        raise VerifyUsageError(f"Failed to write probe configuration: {output}") from exc
    return output


def _alias_is_single_leg(value: Any, target: ProbeTarget) -> bool:
    """Check whether an existing alias is exactly this provider/model leg."""

    if not isinstance(value, list) or len(value) != 1:
        return False
    item = value[0]
    if isinstance(item, str):
        return item == f"{target.provider}/{target.model}"
    if isinstance(item, dict):
        return item.get("provider") == target.provider and item.get("model") == target.model
    return False


# --------------------------------------------------------------------------- Response parsing


def _text_of(value: Any) -> str:
    """Extract visible text from content, ignoring thinking/reasoning."""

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
        # Accept string content too, as returned by some compatible implementations.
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
            # Support the legacy completions response shape.
            text = _text_of(first.get("text"))
            if text.strip():
                return text.strip()
    return ""


def _iter_sse_lines(
    response: httpx.Response, deadline: float
) -> Iterator[bytes]:
    """Read SSE lines incrementally, enforcing total-byte, line-byte and deadline limits.

    # Never treat an incomplete line left at EOF as a complete event; the caller checks whether
    # message_stop / [DONE] was actually received.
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
    # EOF leftovers still obey the line limit; termination markers determine success.
    if len(buf) > MAX_SSE_LINE_BYTES:
        raise _ProbeError("sse_line_too_large")
    if buf:
        yield bytes(buf)


def _iter_sse_events(lines: Iterable[bytes]) -> Iterator[tuple[str | None, str]]:
    """Split SSE lines into (event_name, data), ignoring comments and empty blocks without data."""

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
    # Never dispatch an event block without a final blank-line delimiter: SSE frames complete only after a blank line.
    # Otherwise EOF could silently turn disconnected message_stop data into success.
    # _iter_sse_lines yields EOF leftovers; deliberately discard them here.


def _sse_result(lines: Iterable[bytes], protocol: str) -> tuple[str, bool]:
    """Return (visible text, whether a protocol termination marker was observed)."""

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
            # Ignore empty data blocks; nonempty invalid JSON means an untrustworthy transport.
            if data.strip():
                raise _ProbeError("invalid_sse_json") from None
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("type") == "error" or payload.get("error") is not None:
            # Text and termination frames cannot cancel an explicit error; never persist the upstream error body.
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


# --------------------------------------------------------------------------- 2. Single case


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
    """Execute one case and write its result to ``plan``without raising expected exceptions."""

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
        # Give every case a fresh session so sticky/account bindings cannot join unrelated cases into one chain.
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
                # Non-streaming responses terminate only after the entire body is read and identity/JSON validated.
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
    except Exception as exc:  # noqa: BLE001 - Never leak exception text; retain only a stable error code.
        plan.status = "fail"
        plan.error = f"unexpected_{exc.__class__.__name__.lower()}"


# --------------------------------------------------------------------------- 3. Run


def _manifest_info(manifest_path: str | Path) -> dict[str, Any]:
    path = Path(manifest_path).expanduser().resolve()
    if not path.is_file():
        raise VerifyUsageError(f"CPA manifest not found: {path}")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise VerifyUsageError(f"CPA manifest is unreadable: {path}") from exc
    try:
        raw = json.loads(data)
    except (TypeError, ValueError):
        try:
            raw = yaml.safe_load(data.decode("utf-8"))
        except (UnicodeDecodeError, yaml.YAMLError) as exc:
            raise VerifyUsageError("CPA manifest is neither JSON nor YAML") from exc
    if not isinstance(raw, dict):
        raise VerifyUsageError("CPA manifest must be a top-level mapping")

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
    """Derive isolated-instance channel controls from the production native ledger and verify HTTP consumption."""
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
                    raise VerifyUsageError(f"Isolated instance did not consume channel controls: {pid}")
    except (ValueError, httpx.HTTPError) as exc:
        raise VerifyUsageError("Channel control synchronization failed; check the production ledger and isolated management API") from exc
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
    """Run the full required matrix against an isolated Gateway already started with the probe configuration.

    ``base_url`` Require literal loopback http and reject production/legacy ports.
    Any required case failure produces ``result="FAIL"``(CLI exit code 1).
    """

    candidate, raw_bytes, raw = _load_candidate(candidate_path)
    output = Path(output_path).expanduser().resolve()
    _refuse_unsafe_output(output, candidate=candidate)
    base = _transport_base(base_url)
    if total_deadline_s is None:
        # Read constants at runtime so callers/tests can tighten limits; the default remains 240s.
        total_deadline_s = DEFAULT_TOTAL_DEADLINE_S
    if not isinstance(total_deadline_s, (int, float)) or total_deadline_s <= 0:
        raise VerifyUsageError("total_deadline_s must be positive")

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
            "Candidate has no plan billing cases; explicitly use --with-paid if paid-leg verification is intended"
        )

    manifest_info = _manifest_info(cpa_manifest) if cpa_manifest else None
    deadline = time.monotonic() + float(total_deadline_s)

    # trust_env=False ignores HTTP(S)_PROXY/netrc, preventing environment proxies from forwarding loopback requests.
    with httpx.Client(trust_env=False, follow_redirects=False) as client:
        for plan in required:
            if time.monotonic() >= deadline:
                # Preserve timed-out, unrun cases in the output; never silently omit them.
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

    # Output only allowlisted fields; assert this to prevent later additions of sensitive keys.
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
        raise VerifyUsageError(f"Failed to write verification results: {output}") from exc
    return result


# --------------------------------------------------------------------------- CLI


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cpa_verify.py",
        description="Isolated HTTP transport verifier for a fixed provider/model; never starts services or promotes",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    cfg = sub.add_parser("config", help="Clone a probe configuration from the candidate: single-leg aliases, mode 0600")
    cfg.add_argument("--candidate", required=True)
    cfg.add_argument("--output", required=True)

    run = sub.add_parser("run", help="Run all required cases against the isolated Gateway")
    run.add_argument("--candidate", required=True)
    run.add_argument("--base-url", required=True)
    run.add_argument("--output", required=True)
    run.add_argument("--control-ledger", default=None, help="Read production native channel controls and synchronize the isolated instance")
    controls = sub.add_parser("sync-controls", help="Synchronize and verify production channel controls on the isolated instance")
    controls.add_argument("--candidate", required=True)
    controls.add_argument("--base-url", required=True)
    controls.add_argument("--control-ledger", required=True)
    run.add_argument(
        "--with-paid",
        action="store_true",
        help="Include payg/paid legs in required; default: excluded_by_policy",
    )
    run.add_argument(
        "--cpa-manifest",
        default=None,
        help="Optional: bind the manifest file SHA and its declared binary/config identity fields",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # Normalize argparse usage errors to exit code 2.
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
