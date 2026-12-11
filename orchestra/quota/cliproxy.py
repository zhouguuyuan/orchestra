"""CLIProxyAPI（CPA）管理接口上的 Antigravity 逐账号逐模型额度采集。

为什么单独一层：CPA 的 `/v8/management/credentials` 只列出**凭据文件**，不直接给
额度；额度要针对某个 `auth_index` 调 `/v8/management/requests/api-call`，让 CPA
替我们把该账号的 OAuth 凭据注入到一次上游 `fetchAvailableModels` 请求里。
⇒ 这里既不读密钥，也不在本机持有 token：请求头里的 `$TOKEN$` 是 CPA 的占位符。

本模块只做**采集**：
  · 一次只查调用方指定的一个 `model`；
  · 一个账号一次有界调用（daily → prod → sandbox，最多三次，不循环重试）；
  · 只把真实解析出的 `remainingFraction` 变成读数；缺失/非法一律记 errors，
    ⛔ 不把「没读到」当成 100% 剩余，也不伪造 reset 时刻；
  · 账号之间彼此隔离，部分失败不影响其他账号的真实读数。

聚合语义与 `official.parse_antigravity_limits` 一致：`windows` 只有 `quota`
一窗，取**有效账号中最高的真实剩余比例**（账号池里至少一个账号还有这么多），
不是把多个账号的额度相加。
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any, Mapping

import httpx

from ..types import parse_moment
from .official import OfficialUsageError, OfficialWindow

CREDENTIALS_PATH = "/v8/management/credentials"
API_CALL_PATH = "/v8/management/requests/api-call"

# CPA 的 `api-call` 代发请求的固定形状。UA 与 Antigravity 客户端保持一致；
# `$TOKEN$` 必须原样传给 CPA，由它在转发时代入该 auth_index 的真实凭据。
_TOKEN_PLACEHOLDER = "Bearer $TOKEN$"
_UPSTREAM_HEADER = {
    "Authorization": _TOKEN_PLACEHOLDER,
    "Content-Type": "application/json",
    "User-Agent": "antigravity/1.110.0",
}

# daily 失败后允许的有界兜底顺序；⛔ 这不是重试循环，每个账号最多试完这三项。
_UPSTREAM_HOSTS = (
    "https://daily-cloudcode-pa.googleapis.com",
    "https://cloudcode-pa.googleapis.com",
    "https://daily-cloudcode-pa.sandbox.googleapis.com",
)
_FETCH_MODELS_PATH = "/v1internal:fetchAvailableModels"

_DEFAULT_TIMEOUT_S = 20.0
_WINDOW_NAME = "quota"


@dataclass
class CpaAntigravityRead:
    """一次逐账号采集的结果。

    · `fetched_at` / `observed_at` 用同一次传入的 `now`（不随网络耗时漂移）；
    · `accounts` 只放**真实可读**的账号，prefix -> 该账号的 quota 窗；
    · `errors` 放没读到的 prefix 与不含机密的原因；
    · `disabled` 是显式无效的 prefix 集合（CPA 标 disabled / 缺凭据 / 重名 /
      非 Antigravity），调用方据此不再把该 prefix 当可用账号。
    """

    fetched_at: float
    windows: dict[str, OfficialWindow] = field(default_factory=dict)
    accounts: dict[str, OfficialWindow] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    disabled: set[str] = field(default_factory=set)


def _url(base_url: str, path: str) -> str:
    return base_url.rstrip("/") + path


def _management_headers(management_key: str) -> dict[str, str]:
    return {
        "accept": "application/json",
        "authorization": f"Bearer {management_key}",
    }


def _looks_like_antigravity(entry: Mapping[str, Any]) -> bool:
    """`provider` 或 `type` 任一**精确**等于 antigravity 才算（仅 strip/lower 规范化）。

    ⛔ 不做子串匹配：`not-antigravity` / `x-antigravity-test` 之类是别的产品，
    误认就会拿它们的凭据去调 Antigravity 上游。
    ⛔ 不根据 prefix/文件名猜。
    """
    for key in ("provider", "type"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip().lower() == "antigravity":
            return True
    return False


def _is_disabled(entry: Mapping[str, Any]) -> bool:
    if entry.get("disabled"):
        return True
    status = entry.get("status")
    return isinstance(status, str) and status.strip().lower() in {
        "disabled", "invalid", "inactive",
    }


def _match_credential(
    files: list[Any], filename: str
) -> tuple[Mapping[str, Any] | None, str | None]:
    """按 name/id **精确**匹配入参 filename；返回 (凭据, 失败原因)。"""
    matches = [
        item for item in files
        if isinstance(item, Mapping)
        and (item.get("name") == filename or item.get("id") == filename)
    ]
    # 同一对象可能同时 name/id 命中，先去重再判「重复」。
    unique: list[Mapping[str, Any]] = []
    for item in matches:
        if not any(item is seen for seen in unique):
            unique.append(item)
    if not unique:
        return None, "凭据缺失（按 name/id 精确匹配不到该文件名）"
    if len(unique) > 1:
        return None, f"凭据重复（{len(unique)} 条记录同名/同 id，拒绝猜测账号）"
    entry = unique[0]
    if _is_disabled(entry):
        return None, "凭据已 disabled"
    if not _looks_like_antigravity(entry):
        provider = entry.get("provider")
        kind = entry.get("type")
        return None, f"非 Antigravity 凭据（provider={provider!r}, type={kind!r}）"
    auth_index = entry.get("auth_index")
    if auth_index is None or (isinstance(auth_index, str) and not auth_index.strip()):
        return None, "凭据缺少 auth_index，无法定位账号"
    return entry, None


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _checked_fraction(value: Any) -> tuple[float | None, str | None]:
    """剩余比例必须是真数、有限、落在 [0, 1]；bool 不算数字。"""
    if isinstance(value, bool):
        return None, "remainingFraction 非法（bool 不是数字）"
    if not isinstance(value, (int, float)):
        return None, f"remainingFraction 非法（类型 {type(value).__name__}）"
    try:
        fraction = float(value)
    except OverflowError:
        return None, "remainingFraction 非法（数值超出有限浮点范围）"
    if not math.isfinite(fraction):
        return None, "remainingFraction 非法（非有限数：NaN/inf）"
    if fraction < 0.0 or fraction > 1.0:
        return None, f"remainingFraction 越界（{fraction!r}，应在 0..1）"
    return fraction, None


def _parse_inner(
    outer: Any, *, model: str, now: float
) -> tuple[OfficialWindow | None, str | None]:
    """解析 CPA 外层 `{status_code, body}` 与内层 `models[model].quotaInfo`。"""
    if not isinstance(outer, Mapping):
        return None, f"CPA 外层不是对象（{type(outer).__name__}）"

    status = _as_int(outer.get("status_code"))
    if status is None:
        return None, "CPA 外层缺少可解析的 status_code"
    if status == 401:
        return None, "CPA 外层 401（管理鉴权被拒）"
    if status >= 500:
        return None, f"CPA 外层 {status}（CPA/上游出错）"
    if status < 200 or status >= 300:
        return None, f"CPA 外层 HTTP {status}"

    body = outer.get("body")
    if isinstance(body, Mapping):
        inner: Any = body
    elif isinstance(body, str):
        try:
            inner = json.loads(body)
        except (json.JSONDecodeError, ValueError):
            return None, "内层 JSON 畸形"
    else:
        return None, f"CPA 外层 body 缺失或类型非法（{type(body).__name__}）"

    if not isinstance(inner, Mapping):
        return None, f"内层不是对象（{type(inner).__name__}）"

    # 内层错误优先判：否则 `models` 缺失只会被误报成「缺模型」。
    error = inner.get("error")
    if error is not None:
        code: Any = None
        if isinstance(error, Mapping):
            code = error.get("code", error.get("status"))
        elif isinstance(error, (int, str)) and not isinstance(error, bool):
            code = error
        code_int = _as_int(code)
        if code_int == 401:
            return None, "内层 401（上游鉴权被拒）"
        if code_int is not None and code_int >= 500:
            return None, f"内层 {code_int}（上游出错）"
        if code_int is not None:
            return None, f"内层错误 {code_int}"
        return None, "内层返回 error"

    models = inner.get("models")
    if not isinstance(models, Mapping):
        # 有的上游把错误直接放在内层顶层（没有 error 包装），仍要能分 401/5xx。
        code_int = _as_int(inner.get("code", inner.get("status_code")))
        if code_int == 401:
            return None, "内层 401（上游鉴权被拒）"
        if code_int is not None and code_int >= 500:
            return None, f"内层 {code_int}（上游出错）"
        return None, "内层缺 models"
    entry = models.get(model)
    if not isinstance(entry, Mapping):
        return None, f"上游响应缺模型 {model!r}"
    quota = entry.get("quotaInfo")
    if not isinstance(quota, Mapping):
        return None, f"模型 {model!r} 缺少 quotaInfo"

    if "remainingFraction" not in quota:
        # 只有 resetTime 的形状是「不知道余量」，⛔ 不是 100% 剩余。
        reset_raw = quota.get("resetTime")
        detail = f"（仅 resetTime={reset_raw!r}）" if reset_raw is not None else ""
        return None, f"缺 remainingFraction{detail}，不能当作满额"

    fraction, why = _checked_fraction(quota.get("remainingFraction"))
    if fraction is None:
        return None, why or "remainingFraction 非法"

    reset_at: float | None = None
    reset_raw = quota.get("resetTime")
    if reset_raw is not None:
        try:
            reset_at = parse_moment(reset_raw)
        except (TypeError, ValueError):
            # 上游给了个解析不了的 resetTime：保留「没有真实归零点」，不造假。
            reset_at = None

    return OfficialWindow(
        name=_WINDOW_NAME,
        status="ok",
        percent=(1.0 - fraction) * 100.0,
        reset_at=reset_at,
        observed_at=now,
    ), None


async def _call_once(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    management_key: str,
    auth_index: Any,
    project_id: Any,
    upstream_host: str,
    model: str,
    now: float,
    timeout_s: float,
) -> OfficialWindow:
    data = {"project": project_id} if project_id not in (None, "") else {}
    payload = {
        "auth_index": auth_index,
        "method": "POST",
        "url": upstream_host + _FETCH_MODELS_PATH,
        "header": dict(_UPSTREAM_HEADER),
        "data": json.dumps(data),
    }
    try:
        resp = await client.post(
            _url(base_url, API_CALL_PATH),
            headers=_management_headers(management_key),
            json=payload,
            timeout=timeout_s,
        )
    except httpx.HTTPError as exc:
        raise OfficialUsageError("network", f"{type(exc).__name__}: {exc}") from exc

    if resp.status_code == 401:
        raise OfficialUsageError(
            "outer_auth", "CPA 外层 HTTP 401（管理鉴权被拒）", resp.status_code
        )
    if resp.status_code >= 500:
        raise OfficialUsageError(
            "outer_upstream", f"CPA 外层 HTTP {resp.status_code}", resp.status_code
        )
    if resp.status_code != 200:
        raise OfficialUsageError(
            "outer_http", f"CPA 外层 HTTP {resp.status_code}", resp.status_code
        )
    try:
        outer = resp.json()
    except (json.JSONDecodeError, ValueError) as exc:
        raise OfficialUsageError("shape", "CPA 外层响应不是 JSON") from exc

    window, why = _parse_inner(outer, model=model, now=now)
    if window is None:
        # 不发散：原因只带状态/模型等非机密信息，绝不回显 credentials 或 token。
        raise OfficialUsageError("shape", why or "CPA 返回中没有可用额度")
    return window


async def _fetch_one_account(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    management_key: str,
    entry: Mapping[str, Any],
    model: str,
    now: float,
    timeout_s: float,
) -> tuple[OfficialWindow | None, str | None]:
    """单账号有界采集：daily → prod → sandbox，成功即停。"""
    last_reason: str | None = None
    for host in _UPSTREAM_HOSTS:
        try:
            window = await _call_once(
                client,
                base_url=base_url,
                management_key=management_key,
                auth_index=entry.get("auth_index"),
                project_id=entry.get("project_id"),
                upstream_host=host,
                model=model,
                now=now,
                timeout_s=timeout_s,
            )
            return window, None
        except OfficialUsageError as exc:
            last_reason = exc.message
    return None, last_reason or "上游没有返回额度"


async def fetch_antigravity_usage(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    management_key: str,
    accounts: Mapping[str, str],
    model: str,
    now: float | None = None,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
) -> CpaAntigravityRead:
    """采集指定 `model` 在 `accounts`（prefix -> 认证文件名）上的真实额度。

    一次一个账号、一个有界的上游兜底序列；单个账号失败只写 `errors`。
    ⛔ 全都没有有效读数时抛 `OfficialUsageError`（调用方不能把「没读到」当额度）。
    """
    if not management_key:
        raise OfficialUsageError("no_key", "缺少 CPA management key")
    if not accounts:
        raise OfficialUsageError("no_accounts", "accounts 为空，没有可查询的账号")

    # 一次采集只取一个时刻：observation 与 fetched_at 都用它，不随网络耗时漂移。
    import time

    moment = time.time() if now is None else float(now)

    try:
        cred_resp = await client.get(
            _url(base_url, CREDENTIALS_PATH),
            headers=_management_headers(management_key),
            timeout=timeout_s,
        )
    except httpx.HTTPError as exc:
        raise OfficialUsageError("network", f"{type(exc).__name__}: {exc}") from exc

    if cred_resp.status_code == 401:
        raise OfficialUsageError(
            "management_auth", "credentials 401（管理鉴权被拒）", cred_resp.status_code
        )
    if cred_resp.status_code >= 500:
        raise OfficialUsageError(
            "management_upstream",
            f"credentials {cred_resp.status_code}",
            cred_resp.status_code,
        )
    if cred_resp.status_code != 200:
        raise OfficialUsageError(
            "management_http",
            f"credentials HTTP {cred_resp.status_code}",
            cred_resp.status_code,
        )
    try:
        cred_payload = cred_resp.json()
    except (json.JSONDecodeError, ValueError) as exc:
        raise OfficialUsageError("management_shape", "credentials 响应不是 JSON") from exc
    if not isinstance(cred_payload, Mapping) or not isinstance(
        cred_payload.get("files"), list
    ):
        raise OfficialUsageError("management_shape", "credentials 响应缺少 files 列表")
    files = cred_payload["files"]

    read = CpaAntigravityRead(fetched_at=moment)

    for prefix, filename in accounts.items():
        if not isinstance(filename, str) or not filename:
            read.errors[str(prefix)] = "入参文件名为空"
            read.disabled.add(str(prefix))
            continue

        entry, why = _match_credential(files, filename)
        if entry is None:
            read.errors[str(prefix)] = why or "凭据无效"
            # 「显式无效」：缺凭据/重名/非 Antigravity/disabled 都不再当可用账号。
            read.disabled.add(str(prefix))
            continue

        # 顺序采集：一个账号一个账号来，不并发堆无界请求。
        window, reason = await _fetch_one_account(
            client,
            base_url=base_url,
            management_key=management_key,
            entry=entry,
            model=model,
            now=moment,
            timeout_s=timeout_s,
        )
        if window is None:
            read.errors[str(prefix)] = reason or "未取到额度"
            continue
        read.accounts[str(prefix)] = window

    if not read.accounts:
        detail = "；".join(
            f"{prefix}: {reason}" for prefix, reason in list(read.errors.items())[:5]
        )
        raise OfficialUsageError(
            "unavailable",
            f"所有账号都没有模型 {model!r} 的有效额度读数" + (f"（{detail}）" if detail else ""),
        )

    # 仅 quota 一窗：取有效账号中最高的真实剩余比例（不是池总额，也不求和）。
    best = max(read.accounts.values(), key=lambda window: window.headroom)
    read.windows[_WINDOW_NAME] = OfficialWindow(
        name=_WINDOW_NAME,
        status="ok",
        percent=best.percent,
        reset_at=best.reset_at,
        observed_at=moment,
    )
    return read
