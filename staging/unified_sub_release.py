"""Unified Sub scope validation for stage.sh: legacy migration and a strictly same-config native bridge release.

After the one-time migration is complete, repeats are rejected; the native bridge allows only the same configuration, the full pool and real tool evidence.
A fault in an unchanged channel must not be used as an opportunity to change providers, accounts, Super or control policy.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from pathlib import Path
import sys

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from orchestra.config import GatewayConfig
from unified_sub_verify import check as check_tasks

OLD_PROVIDER = "antigravity_gemini"
OLD_MODEL = "gemini-3.8-flash-high"
POOL = "agentos-subordinate"


def _read(path: Path) -> dict:
    raw = yaml.safe_load(path.read_text())
    if not isinstance(raw, dict):
        raise ValueError("configuration must be a mapping")
    return raw


def _aliases(raw: dict) -> dict:
    aliases = raw.get("model_aliases")
    if not isinstance(aliases, dict):
        raise ValueError("model_aliases is missing")
    result = {}
    for name, targets in aliases.items():
        if not isinstance(targets, list):
            raise ValueError("alias must be a list")
        normalized = []
        for item in targets:
            if isinstance(item, str) and "/" in item:
                normalized.append(tuple(item.split("/", 1)))
            elif isinstance(item, dict) and set(item) == {"provider", "model"}:
                normalized.append((item["provider"], item["model"]))
            else:
                raise ValueError("alias member format is invalid")
        result[name] = normalized
    return result


def assert_scope(candidate: Path, live: Path) -> None:
    before, after = _read(live), _read(candidate)
    if before.get("execution_targets") is not None or before.get("model_pools") is not None:
        raise ValueError("this scope only allows a single migration from the legacy configuration; an already migrated configuration goes through the normal release")
    providers = before.get("providers")
    if not isinstance(providers, dict) or OLD_PROVIDER not in providers:
        raise ValueError("the legacy configuration has no Gemini provider pending retirement")
    if set(providers[OLD_PROVIDER].get("models", {})) != {OLD_MODEL}:
        raise ValueError("the retiring provider contains other models; they must not be deleted together")
    expected_providers = {key: value for key, value in providers.items() if key != OLD_PROVIDER}
    if after.get("providers") != expected_providers:
        raise ValueError("the migration must not modify retained providers, models, accounts or credential references")
    old_aliases = _aliases(before)
    expected_order = [("workbuddy_hy4", "hy4-preview-f"), (OLD_PROVIDER, OLD_MODEL),
                      ("cliproxy_codex_luna", "gpt-5.6-luna")]
    if old_aliases.get(POOL) != expected_order:
        raise ValueError("the legacy Sub pool slots do not match the approved migration baseline")
    if old_aliases.get("gemini-cc") != [(OLD_PROVIDER, OLD_MODEL)]:
        raise ValueError("the legacy Gemini alias contains other routes; it must not be deleted as a whole")
    expected_aliases = {}
    for name, targets in old_aliases.items():
        if name in {POOL, "gemini-cc"}:
            continue
        kept = [item for item in targets if item != (OLD_PROVIDER, OLD_MODEL)]
        if not kept:
            raise ValueError("the migration would delete other aliases; this exceeds the approved scope")
        expected_aliases[name] = kept
    if _aliases(after) != expected_aliases:
        raise ValueError("a retained alias or the Super route changed additionally")
    expected_targets = {
        "wk-hy4": {"agent": "claude_code", "gateway": "workbuddy", "model": "hy4-preview-f",
                   "account": {"mode": "configured", "ref": "workbuddy_hy4"}, "provider": "workbuddy_hy4"},
        "hydrogen4": {"agent": "agy", "gateway": "seatmux", "model": "gemini-4-hydrogen-medium",
                      "account": {"mode": "auto", "ref": "antigravity"}, "provider": None},
        "cpa-luna": {"agent": "claude_code", "gateway": "cpa", "model": "gpt-5.6-luna",
                     "account": {"mode": "auto", "ref": "cliproxy_codex_luna"}, "provider": "cliproxy_codex_luna"},
    }
    if after.get("execution_targets") != expected_targets or after.get("model_pools") != {
        POOL: ["wk-hy4", "hydrogen4", "cpa-luna"]
    }:
        raise ValueError("the four attributes or relative order of the unified catalog do not match the approved migration")
    ignored = {"providers", "model_aliases", "execution_targets", "model_pools"}
    if {key: value for key, value in before.items() if key not in ignored} != {
        key: value for key, value in after.items() if key not in ignored
    }:
        raise ValueError("settings/control/external_sub or other configuration was changed")
    GatewayConfig.load(candidate)


def assert_workbuddy_removal(candidate: Path, live: Path) -> None:
    """One-time removal scope owned by stage.sh; only deletes the existing WK, and this entry point becomes invalid afterwards."""
    before, after = _read(live), _read(candidate)
    expected = deepcopy(before)
    if before.get("model_pools", {}).get(POOL) != ["wk-hy4", "hydrogen4", "cpa-luna"]:
        raise ValueError("the WorkBuddy removal baseline does not match; it must not be repeated or used for other releases")
    try:
        retired = expected["execution_targets"].pop("wk-hy4")
        if retired["gateway"] != "workbuddy" or retired["provider"] != "workbuddy_hy4":
            raise ValueError("the execution target pending retirement is not the existing WorkBuddy")
        for provider, model in (("workbuddy_hy4", "hy4-preview-f"),
                                ("workbuddy_ds_sg", "deepseek-v4.1-flash-sg")):
            spec = expected["providers"].pop(provider)
            if set(spec["models"]) != {model} or spec["base_url"] != "http://127.0.0.1:8788":
                raise ValueError("the provider pending retirement contains other models or gateways")
        expected["model_pools"][POOL].remove("wk-hy4")
        retired_env = [value for value in expected["settings"]["env_files"]
                       if Path(value).name == "gateway.env"
                       and Path(value).parent.name == "workbuddy2api-hub"]
        if len(retired_env) != 1:
            raise ValueError("the existing WorkBuddy environment file is missing or not unique")
        expected["settings"]["env_files"].remove(retired_env[0])
        aliases = expected["model_aliases"]
        if aliases.pop("workbuddy-hy4") != ["workbuddy_hy4/hy4-preview-f"]:
            raise ValueError("the WorkBuddy alias has other consumers")
        if aliases.pop("workbuddy-ds") != ["workbuddy_ds_sg/deepseek-v4.1-flash-sg"]:
            raise ValueError("the WorkBuddy alias has other consumers")
        aliases["agentos-superior"].remove("workbuddy_ds_sg/deepseek-v4.1-flash-sg")
    except (KeyError, TypeError) as exc:
        raise ValueError("the complete WorkBuddy removal baseline is missing") from exc
    if after != expected:
        raise ValueError("beyond the complete WorkBuddy removal scope: retained provider/account/Super/control parameters must remain unchanged item by item")
    GatewayConfig.load(candidate)


def assert_native_messages(candidate: Path, live: Path) -> None:
    """Strictly same-config native bridge release; does not authorize adopting new accounts or changing routes."""
    if candidate.read_bytes() != live.read_bytes():
        raise ValueError("the native bridge code release requires the candidate and production to be byte-identical")
    cfg = GatewayConfig.load(candidate)
    pool = cfg.model_pools.get(POOL, ())
    if tuple(pool) != ("hydrogen4", "cpa-luna"):
        raise ValueError("the native bridge release must keep the complete Hydrogen→CPA pool")
    native, http = (cfg.execution_targets[key] for key in pool)
    if (native.gateway != "seatmux" or native.agent != "agy" or native.provider is not None
            or http.gateway != "cpa" or http.agent != "claude_code" or not http.provider):
        raise ValueError("the native bridge release lacks the SeatMux/CPA dependencies")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["scope", "check"])
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--live", type=Path, required=True)
    parser.add_argument("--evidence", type=Path)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--remove-workbuddy", action="store_true")
    modes.add_argument("--native-messages", action="store_true")
    args = parser.parse_args()
    try:
        scope = (assert_native_messages if args.native_messages else
                 assert_workbuddy_removal if args.remove_workbuddy else assert_scope)
        scope(args.candidate, args.live)
        if args.action == "check":
            if args.evidence is None:
                raise ValueError("missing real complete-task evidence")
            check_tasks(args.candidate, args.evidence, require_pool=args.remove_workbuddy or args.native_messages)
    except (ValueError, OSError) as exc:
        print(f"unified migration rejected: {exc}", file=sys.stderr)
        return 1
    print("native_messages_scope=PASS" if args.native_messages else
          "workbuddy_removal=PASS" if args.remove_workbuddy else "unified_sub_migration=PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
