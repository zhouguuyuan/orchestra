"""Prelaunch complete-pool selection; preserve heterogeneous agents and never replay started work."""
from __future__ import annotations

import shutil

import httpx

from .sub_executor import NativeAgentExecutor, run_target, validate_task

POOL = "agentos-subordinate"


def fetch_admission(gateway_url: str) -> dict:
    # Share executor local-URL restrictions; send no authentication, task body or working directory.
    base = NativeAgentExecutor(gateway_url).gateway_url.removesuffix("/v1")
    try:
        response = httpx.get(base + "/admin/sub-admission", timeout=5, trust_env=False)
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ValueError("Cannot read runtime gateway Sub admission; confirm a deployment supporting complete-pool dispatch") from exc
    if not isinstance(data, dict):
        raise ValueError("Runtime gateway Sub admission is not a JSON object")
    return data


def _http_eligible(cfg, target, gateway_url: str) -> tuple[bool, str]:
    data = fetch_admission(gateway_url)
    if data.get("pool") != list(cfg.model_pools[POOL]):
        raise ValueError("Runtime gateway and dispatch complete-pool order differ; task not started")
    rows = data.get("targets")
    if not isinstance(rows, dict):
        raise ValueError("Runtime gateway lacks a Sub admission target")
    row = rows.get(target.id)
    if (not isinstance(row, dict) or row.get("target") != target.to_dict()
            or type(row.get("eligible")) is not bool or not isinstance(row.get("reason"), str)):
        raise ValueError("Runtime gateway target identity/admission readings mismatch; task not started")
    return row["eligible"], row["reason"]


def _prestart_unavailable(result: dict) -> bool:
    """Unavailable not-started targets may advance downstream; unavailable does not mean quota exhausted."""
    error = result.get("error")
    if (not isinstance(error, dict) or result.get("response") or result.get("permission_denials")
            or result.get("native_exit_code") is not None):
        return False
    code = error.get("code")
    if code not in {"no_eligible_account", "no_available_account", "seatmux_unavailable",
                    "not_configured", "agent_not_installed"}:
        return False
    started = result.get("native_started")
    if started is False:
        return True
    # legacy run lacks native_started on atomic selection failure; only that specific error proves non-start.
    return (started is None and code == "no_eligible_account"
            and type(result.get("seatmux_exit_code")) is int and result["seatmux_exit_code"] != 0
            and result.get("selected_account") is None)


def run_pool(cfg, prompt: str, cwd: str, timeout: float,
             gateway_url: str | None = None, *, order=None, policy=None) -> tuple[dict, int, str]:
    """Select one real task through complete canonical order; explicit targets remain run_target-owned."""
    canonical = cfg.model_pools.get(POOL, ())
    order = canonical if order is None else tuple(order)
    if len(order) != len(canonical) or set(order) != set(canonical):
        return {"status": "error", "error": {"code": "invalid_order", "message": "Dispatch order must preserve the complete canonical pool"}}, 2, ""
    selection = {"pool": POOL, "order": list(order), "skipped": [], "admission": "preflight_only"}
    diagnostics: list[str] = []

    def failed(code: str, message: str, exit_code: int = 1):
        return ({"status": "error", "error": {"code": code, "message": message},
                 "selection": selection}, exit_code, "\n".join(diagnostics))

    invalid = validate_task(prompt, cwd, timeout, cfg.external_sub)
    if invalid is not None:
        return failed(*invalid, 2)
    if not order:
        return failed("pool_missing", "Missing model_pools.agentos-subordinate; task not started", 2)
    for target_id in order:
        target = cfg.execution_targets[target_id]
        from .backend_plugins import seatmux_enabled

        if target.agent == "agy" and not seatmux_enabled(cfg):
            selection["skipped"].append({"target_id": target_id, "reason": "backend_plugin_disabled"})
            continue
        if policy is not None:
            try:
                policy.check(target.channel, "seatmux_acp" if target.agent == "agy" else "headless_cli", timeout)
            except ValueError as exc:
                selection["skipped"].append({"target_id": target_id, "reason": "policy_denied", "message": str(exc)})
                continue
        if target.agent == "gemini_cli" and shutil.which("gemini") is None:
            selection["skipped"].append({"target_id": target_id, "reason": "cli_unavailable"})
            continue
        if target.provider is not None:
            try:
                eligible, reason = _http_eligible(cfg, target, gateway_url)
            except ValueError as exc:
                return failed("admission_unavailable", str(exc))
            if not eligible:
                selection["skipped"].append({"target_id": target_id, "reason": reason})
                continue
        # SeatMux run --account auto refreshes stale official snapshots and selects atomically itself.
        # Do not refresh again, duplicate leases or prematurely label stale readings exhausted.
        result, code, diagnostic = run_target(
            target, cfg.external_sub, prompt, cwd, timeout, gateway_url,
        )
        if diagnostic:
            diagnostics.append(diagnostic)
        if target.agent == "agy" and code != 0 and _prestart_unavailable(result):
            selection["skipped"].append({"target_id": target_id, "reason": result["error"]["code"],
                                         "error": result["error"],
                                         "seatmux_exit_code": result.get("seatmux_exit_code")})
            continue
        # Preserve all failures including uncertain startup; never run a successor after possible execution.
        return {**result, "selection": selection}, code, "\n".join(diagnostics)
    return failed("no_target_available", "No admissible target in the complete Sub pool; task not started")
