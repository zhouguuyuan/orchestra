"""stage.sh 的统一 Sub 范围校验：旧迁移与严格同配置的原生桥接发布。

一次性迁移完成后拒绝重复；原生桥接仅允许同配置、完整池及真实工具证据。
未变渠道的故障不允许借机改动 provider、账号、Super 或控制策略。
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
        raise ValueError("配置必须是 mapping")
    return raw


def _aliases(raw: dict) -> dict:
    aliases = raw.get("model_aliases")
    if not isinstance(aliases, dict):
        raise ValueError("缺少 model_aliases")
    result = {}
    for name, targets in aliases.items():
        if not isinstance(targets, list):
            raise ValueError("alias 必须是列表")
        normalized = []
        for item in targets:
            if isinstance(item, str) and "/" in item:
                normalized.append(tuple(item.split("/", 1)))
            elif isinstance(item, dict) and set(item) == {"provider", "model"}:
                normalized.append((item["provider"], item["model"]))
            else:
                raise ValueError("alias 成员格式无效")
        result[name] = normalized
    return result


def assert_scope(candidate: Path, live: Path) -> None:
    before, after = _read(live), _read(candidate)
    if before.get("execution_targets") is not None or before.get("model_pools") is not None:
        raise ValueError("此范围只允许从旧配置迁移一次；已迁移配置走正常发布")
    providers = before.get("providers")
    if not isinstance(providers, dict) or OLD_PROVIDER not in providers:
        raise ValueError("旧配置没有待退役 Gemini provider")
    if set(providers[OLD_PROVIDER].get("models", {})) != {OLD_MODEL}:
        raise ValueError("退役 provider 含其他模型；不得一起删除")
    expected_providers = {key: value for key, value in providers.items() if key != OLD_PROVIDER}
    if after.get("providers") != expected_providers:
        raise ValueError("迁移不允许修改保留 provider、模型、账号或凭据引用")
    old_aliases = _aliases(before)
    expected_order = [("workbuddy_hy4", "hy4-preview-f"), (OLD_PROVIDER, OLD_MODEL),
                      ("cliproxy_codex_luna", "gpt-5.6-luna")]
    if old_aliases.get(POOL) != expected_order:
        raise ValueError("旧 Sub 池槽位与批准的迁移基线不一致")
    if old_aliases.get("gemini-cc") != [(OLD_PROVIDER, OLD_MODEL)]:
        raise ValueError("旧 Gemini alias 含其他路由；不得整体删除")
    expected_aliases = {}
    for name, targets in old_aliases.items():
        if name in {POOL, "gemini-cc"}:
            continue
        kept = [item for item in targets if item != (OLD_PROVIDER, OLD_MODEL)]
        if not kept:
            raise ValueError("迁移会删除其他 alias；超出批准范围")
        expected_aliases[name] = kept
    if _aliases(after) != expected_aliases:
        raise ValueError("保留 alias 或 Super 路由发生了额外变化")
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
        raise ValueError("统一目录四属性或相对顺序不符合批准的迁移")
    ignored = {"providers", "model_aliases", "execution_targets", "model_pools"}
    if {key: value for key, value in before.items() if key not in ignored} != {
        key: value for key, value in after.items() if key not in ignored
    }:
        raise ValueError("settings/control/external_sub 或其他配置被改变")
    GatewayConfig.load(candidate)


def assert_workbuddy_removal(candidate: Path, live: Path) -> None:
    """stage.sh 持有的一次性移除范围；只删除既有 WK，完成后此入口失效。"""
    before, after = _read(live), _read(candidate)
    expected = deepcopy(before)
    if before.get("model_pools", {}).get(POOL) != ["wk-hy4", "hydrogen4", "cpa-luna"]:
        raise ValueError("WorkBuddy 移除基线不匹配；不能重复或用于其他发布")
    try:
        retired = expected["execution_targets"].pop("wk-hy4")
        if retired["gateway"] != "workbuddy" or retired["provider"] != "workbuddy_hy4":
            raise ValueError("待退役执行目标不是既有 WorkBuddy")
        for provider, model in (("workbuddy_hy4", "hy4-preview-f"),
                                ("workbuddy_ds_sg", "deepseek-v4.1-flash-sg")):
            spec = expected["providers"].pop(provider)
            if set(spec["models"]) != {model} or spec["base_url"] != "http://127.0.0.1:8788":
                raise ValueError("待退役 provider 包含其他模型或网关")
        expected["model_pools"][POOL].remove("wk-hy4")
        retired_env = [value for value in expected["settings"]["env_files"]
                       if Path(value).name == "gateway.env"
                       and Path(value).parent.name == "workbuddy2api-hub"]
        if len(retired_env) != 1:
            raise ValueError("既有 WorkBuddy 环境文件缺失或不唯一")
        expected["settings"]["env_files"].remove(retired_env[0])
        aliases = expected["model_aliases"]
        if aliases.pop("workbuddy-hy4") != ["workbuddy_hy4/hy4-preview-f"]:
            raise ValueError("WorkBuddy alias 含其他消费者")
        if aliases.pop("workbuddy-ds") != ["workbuddy_ds_sg/deepseek-v4.1-flash-sg"]:
            raise ValueError("WorkBuddy alias 含其他消费者")
        aliases["agentos-superior"].remove("workbuddy_ds_sg/deepseek-v4.1-flash-sg")
    except (KeyError, TypeError) as exc:
        raise ValueError("缺少完整 WorkBuddy 移除基线") from exc
    if after != expected:
        raise ValueError("超出 WorkBuddy 完整移除范围：保留 provider/账号/Super/控制参数必须逐项不变")
    GatewayConfig.load(candidate)


def assert_native_messages(candidate: Path, live: Path) -> None:
    """严格同配置的原生桥接发布；不授权采用新账号或改动路由。"""
    if candidate.read_bytes() != live.read_bytes():
        raise ValueError("原生桥接代码发布要求候选与生产逐字一致")
    cfg = GatewayConfig.load(candidate)
    pool = cfg.model_pools.get(POOL, ())
    if tuple(pool) != ("hydrogen4", "cpa-luna"):
        raise ValueError("原生桥接发布必须保持 Hydrogen→CPA 完整池")
    native, http = (cfg.execution_targets[key] for key in pool)
    if (native.gateway != "seatmux" or native.agent != "agy" or native.provider is not None
            or http.gateway != "cpa" or http.agent != "claude_code" or not http.provider):
        raise ValueError("原生桥接发布缺少 SeatMux/CPA 依赖")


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
                raise ValueError("缺少真实完整任务证据")
            check_tasks(args.candidate, args.evidence, require_pool=args.remove_workbuddy or args.native_messages)
    except (ValueError, OSError) as exc:
        print(f"统一迁移拒绝：{exc}", file=sys.stderr)
        return 1
    print("native_messages_scope=PASS" if args.native_messages else
          "workbuddy_removal=PASS" if args.remove_workbuddy else "unified_sub_migration=PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
