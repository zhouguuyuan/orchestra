"""命令行入口。

    python -m orchestra.cli check     --config config/providers.yaml
    python -m orchestra.cli probe     --config config/providers.yaml   # 额度初步检测
    orchestra on --config /path/to/providers.yaml  # 地址见 orchestra url
    python -m orchestra.cli dashboard --config config/providers.yaml
    python -m orchestra.cli import-accounts --md GITHUB_ACCOUNTS.md   # 台账 → 账号池
    python -m orchestra.cli migrate-ledger --config config/providers.live.yaml
    python -m orchestra.cli mock      --port 9101 --name plan_a --exhaust-after 3
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from contextlib import closing
from pathlib import Path

import httpx

from .accounts_md import DEFAULT_ACCOUNTS, DEFAULT_MD, AccountsMdError, import_accounts
from .config import ConfigError, GatewayConfig
from .control import order_states
from .core.protocols import codec_for
from .cpa_accounts import (
    CpaAccountsError,
    derive_codex_prefix,
    eligible_accounts,
    fetch_inventory,
    load_manual,
    read_auth_meta,
    resolve_accounts,
    save_manual,
)
from .events import WARNING, Event, EventBus, build_notifiers, notifier_report
from .lifecycle import Lifecycle
from .pool import PoolError
from .providers import build as build_adapter
from .quota.collectors import OK, classify_error, parse_duration, parse_rate_limit_headers
from .quota.ledger import Ledger
from .quota.manager import QuotaManager
from .router.breaker import Breaker


def _load(args) -> GatewayConfig:
    try:
        from .service import configuration_path, ledger_path

        if hasattr(args, "ledger") and args.ledger is None:
            args.ledger = ledger_path()
        return GatewayConfig.load(configuration_path(args.config))
    except (ValueError, FileNotFoundError) as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        raise SystemExit(2)


# --------------------------------------------------------------------------- check

def cmd_check(args) -> int:
    cfg = _load(args)
    print(f"配置：{cfg.source_path}")
    print(f"providers：{len(cfg.providers)}  aliases：{len(cfg.aliases)}")
    if cfg.pool_file:
        # 池子的读数要和「账号数」一起报：只报 provider 数看不出背后是几个账号。
        skipped = f"，另有 {cfg.pool_skipped} 条非 active 被跳过" if cfg.pool_skipped else ""
        print(
            f"账号池：{cfg.pool_file}  ⇒ {len(cfg.pool_accounts)} 个账号"
            f"（{', '.join(a.slug for a in cfg.pool_accounts)}）{skipped}"
        )
    print()
    print(f"{'provider':<18}{'adapter':<18}{'billing':<8}{'tier':<6}"
          f"{'cache_domain':<20}{'窗口':<28}{'到期':<13}key")
    print("-" * 115)
    for pid, spec in cfg.providers.items():
        wins = ",".join(f"{w.name}({w.mode})" for w in spec.windows) or "-"
        key = "OK" if cfg.api_key(spec) else f"缺 {spec.api_key_env}"
        # 到期只印到「日」：这是给人看的排期，不是判据；判据用 epoch（见 status）
        exp = (
            time.strftime("%Y-%m-%d", time.localtime(spec.expires_at))
            if spec.expires_at else "-"
        )
        print(f"{pid:<18}{spec.adapter:<18}{spec.billing:<8}{spec.tier:<6}"
              f"{spec.cache_domain:<20}{wins:<28}{exp:<13}{key}")
        for mname, m in spec.models.items():
            caps = ",".join(sorted(m.capabilities)) or "⛔ 未声明能力矩阵（任何需能力的请求都会被拒）"
            print(f"    └─ {mname}  ctx={m.context}  caps={caps}")
    print()
    for alias, a in cfg.aliases.items():
        print(f"alias {alias}:")
        for p, m in cfg.candidates(alias):
            print(f"    → {p.id}/{m.name}  [{p.billing}]")
    c = cfg.control
    print()
    print("控制面（control:）")
    print(f"  drain={c.drain_headroom:.3f}  recover={c.recover_headroom:.3f}"
          f"  ⇒ headroom < drain 停接新会话，回到 recover 之上才恢复")
    print(f"  expiring_soon={c.expiring_soon_s / 3600:.0f}h  到期预警档="
          f"{[f'{t / 3600:.0f}h' for t in sorted(c.expiry_warn_s, reverse=True)]}")
    print(f"  pool_capacity_low={c.pool_capacity_low}  tick={c.tick_s}s"
          f"  forecast_horizon={c.forecast_horizon_s / 3600:.0f}h")
    pl = c.payg
    print(f"  payg: mode={pl.mode}  soft={pl.daily_soft_limit_usd}  hard={pl.daily_hard_limit_usd}"
          + ("（availability_first ⇒ 两个上限都只告警，不拒绝请求）"
             if pl.mode == "availability_first" else "（cost_first ⇒ 超硬上限即拒绝）"))
    # 「配置里写着 true」≠「这条腿在工作」：能不能用要现查（见 events.build_notifiers）
    notifiers, skipped = build_notifiers(c, cfg.settings.get("proxy") or None)
    rows = notifier_report(notifiers, skipped)
    print(f"  通知：{'；'.join(rows)}")
    missing = cfg.missing_keys()
    if missing:
        print()
        print(f"⚠️  未设置的环境变量：{', '.join(missing)}")
        print("   （check 不需要 key；probe / serve 需要）")
    return 0


# --------------------------------------------------------------------------- probe

PROBE_BODY = {
    "max_tokens": 1024,
    "messages": [{"role": "user", "content": "Reply with exactly OK"}],
}


async def _probe_one(cfg: GatewayConfig, spec, timeout: float) -> dict:
    row: dict = {
        "provider": spec.id,
        "adapter": spec.adapter,
        "billing": spec.billing,
        "key": bool(cfg.api_key(spec)),
        "status": None,
        "error_class": None,
        "visible_text": False,
        "rate_limits": [],
        "declared_windows": [
            {"window": w.name, "mode": w.mode, "limit": w.limit} for w in spec.windows
        ],
        "note": "",
    }
    if not row["key"]:
        row["note"] = f"未设置 {spec.api_key_env}"
        row["error_class"] = "no_key"
        return row

    model = spec.probe_model or next(iter(spec.models))
    try:
        adapter = build_adapter(spec, cfg.api_key(spec))
    except Exception as exc:
        row["error_class"] = "adapter_error"
        row["note"] = str(exc)
        return row

    row["model"] = model
    # CPA 只接受已声明账号的 prefix/model；公开 model 和 provider 身份不变。
    wire_models = (
        [f"{prefix}/{model}" for prefix in spec.cliproxy.accounts]
        if spec.cliproxy else [model]
    )
    if spec.cliproxy:
        row["account_attempts"] = []
    t0 = time.monotonic()
    deadline = t0 + timeout
    # 与 engine 保持同一渠道代理；所有账号共用一个期限，不变成 N × timeout。
    async with httpx.AsyncClient(
        timeout=timeout,
        trust_env=bool(cfg.settings.get("trust_env", False)),
        proxy=spec.proxy or None,
    ) as client:
        for wire_model in wire_models:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                row.update(status=None, error_class="timeout", note="账号探测总期限已到")
                break
            row["wire_model"] = wire_model
            attempt = {"wire_model": wire_model, "status": None, "error_class": None}
            if spec.cliproxy:
                row["account_attempts"].append(attempt)
            try:
                # 固定会话身份，避免探测每次制造新的上游会话。
                call = adapter.prepare(
                    dict(PROBE_BODY), wire_model, stream=False,
                    session_id="orchestra-probe",
                )
            except Exception as exc:
                row.update(error_class="prepare_error", note=str(exc))
                attempt["error_class"] = "prepare_error"
                return row
            try:
                resp = await asyncio.wait_for(
                    client.post(call.url, headers=call.headers, content=call.body,
                                timeout=remaining),
                    timeout=remaining,
                )
            except asyncio.TimeoutError:
                row.update(status=None, error_class="timeout", note="账号探测总期限已到")
                attempt["error_class"] = "timeout"
                break
            except httpx.HTTPError as exc:
                row.update(status=None, error_class="connect_error", note=str(exc)[:160])
                attempt["error_class"] = "connect_error"
                break

            row["status"] = resp.status_code
            row.pop("retry_after_s", None)
            try:
                payload = resp.json()
            except ValueError:
                payload = None
            row["error_class"] = classify_error(resp.status_code, payload, resp.text[:500])
            row["rate_limits"] = [
                {"bucket": r.bucket, "limit": r.limit, "remaining": r.remaining,
                 "reset_after_s": r.reset_after_s}
                for r in parse_rate_limit_headers(dict(resp.headers))
            ]
            if row["error_class"] == OK:
                try:
                    result = codec_for(adapter.protocol).read_response(payload)
                    row["visible_text"] = any(
                        part.kind == "text" and bool(part.text.strip())
                        for part in result.parts
                    )
                except (TypeError, ValueError, AttributeError):
                    row["visible_text"] = False
                if not row["visible_text"]:
                    row.update(error_class="empty_text", note="HTTP 200，但没有可见文本")
                else:
                    try:
                        usage = adapter.parse_usage(payload)
                    except (TypeError, ValueError, OverflowError):
                        row["note"] = "200（usage 计数无效，费用未知）"
                    else:
                        row["note"] = (
                            f"usage in={usage.input_tokens} out={usage.output_tokens} "
                            f"cache_read={usage.cache_read_tokens}"
                            if usage else "200（响应无 usage，费用未知）"
                        )
            else:
                row["note"] = resp.text[:160]
                if resp.headers.get("retry-after"):
                    row["retry_after_s"] = parse_duration(resp.headers["retry-after"])
            attempt.update(status=row["status"], error_class=row["error_class"])
            if row["error_class"] == OK:
                break
    row["latency_s"] = round(time.monotonic() - t0, 3)
    return row


def cmd_probe(args) -> int:
    """额度初步检测。

    ⚠️ 能读到的是 **rate limit**（每分钟 token/请求）。订阅制的 5h/周/月额度
    大多数渠道**不通过响应头暴露**，那部分只能靠本地账本累计 + 429 反推，
    所以这一列必须标明来源，不能和官方精值混在一起看。
    """
    cfg = _load(args)
    targets = [cfg.providers[p] for p in args.provider] if args.provider \
        else list(cfg.providers.values())
    rows = asyncio.run(_gather(cfg, targets, args.timeout))
    exit_code = 0 if all(row["error_class"] == OK for row in rows) else 1

    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return exit_code

    ledger = Ledger(args.ledger)
    qm = QuotaManager(
        ledger,
        admit_max_percent=cfg.control.admit_max_percent,
        stale_after_s=cfg.control.official_stale_s,
    )
    for spec in cfg.providers.values():
        qm.register(spec)

    print(f"{'provider':<18}{'billing':<9}{'status':<8}{'error_class':<17}"
          f"{'ratelimit remaining':<41}{'延迟':<9}note")
    print("-" * 133)
    for row in rows:
        rl = row["rate_limits"]
        rl_s = (
            " ".join(f"{r['bucket']}={int(r['remaining'])}/{int(r['limit'])}" for r in rl)
            or "-"
        )
        status = row["status"] if row["status"] is not None else "-"
        print(f"{row['provider']:<18}{row['billing']:<9}{str(status):<8}"
              f"{str(row['error_class']):<17}{rl_s:<41}"
              f"{str(row.get('latency_s', '-')):<9}{row['note'][:44]}")
    print()
    print("本地账本读数（source=local_ledger，confidence=0.6）：")
    dash = qm.dashboard()
    for pid, d in dash.items():
        if not d["windows"]:
            print(f"  {pid}: 未配置窗口（PAYG 类，不设额度闸）")
            continue
        parts = [
            # ⛔ 不用定点：窗口单位由渠道的 meter 决定，配了真实单价时是美元，
            #    而这些数往往是 1e-3 以下的量级 ⇒ `:.0f` 会把「用了 0.4 美元」
            #    印成「0」。`.6g` 按有效位走，大小量级都不丢信息。
            f"{w['window']}: {w['remaining']:.6g}/{w['limit']:.6g}"
            f" ({w['headroom'] * 100:.0f}%, "
            # 空滚动窗没有归零点 —— 印 rolling，⛔ 不要编一个 0s 出来
            f"reset_in={'rolling' if w['reset_in_s'] is None else str(w['reset_in_s']) + 's'}, "
            f"{w['source']})"
            for w in d["windows"]
        ]
        print(f"  {pid}: headroom={d['headroom'] * 100:.0f}%  " + " | ".join(parts))
    return exit_code


async def _gather(cfg: GatewayConfig, targets: list, timeout: float) -> list[dict]:
    return list(await asyncio.gather(*[_probe_one(cfg, s, timeout) for s in targets]))


# --------------------------------------------------------------------------- serve / dashboard

def cmd_serve(args) -> int:
    import uvicorn

    from .app import create_app

    cfg = _load(args)
    missing = cfg.missing_keys()
    if missing:
        print(f"⚠️  以下环境变量未设置，对应 provider 会在调用时报错：{', '.join(missing)}",
              file=sys.stderr)
    app = create_app(cfg, args.ledger, execution_policy_path=getattr(args, 'policy', None))
    if args.fd is not None:
        # socket 由 systemd 持有：重启期间端口不关闭，新连接排队等新进程。
        print(f"网关监听继承的 fd={args.fd}（systemd socket 激活）")
        uvicorn.run(app, fd=args.fd, log_level=args.log_level)
    else:
        print(f"网关监听 http://{args.host}:{args.port}/v1  （Agent 的 base_url 指这里）")
        uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    return 0


def cmd_dashboard(args) -> int:
    cfg = _load(args)
    ledger = Ledger(args.ledger)
    qm = QuotaManager(
        ledger,
        admit_max_percent=cfg.control.admit_max_percent,
        stale_after_s=cfg.control.official_stale_s,
    )
    for spec in cfg.providers.values():
        qm.register(spec)
    print(json.dumps(qm.dashboard(), ensure_ascii=False, indent=2))
    return 0


# --------------------------------------------------------------------------- quota-refresh

async def _refresh_once(gw) -> dict:
    try:
        return await gw.refresh_official_quota()
    finally:
        await gw.aclose()


def _fmt_reset(ts, now: float) -> str:
    if ts is None:
        return "-"
    return time.strftime("%m-%d %H:%M", time.localtime(ts))


def cmd_quota_refresh(args) -> int:
    """官方额度对照表 —— 本仓「官方 > 本地账本」这条优先级的**验收仪器**。

    为什么必须打印**两列并排**：本地那列（`美元 ÷ 自填 limit`）曾经把 go2/go3 的
    「月窗还剩 86%」判成 `draining`、把流量推去付费兜底。只印官方一列，就没有东西
    能证明这件事被修好了；只印本地一列，读的人会以为那就是额度。

    ⚠️ 本命令**会打上游**（GET `/v1/usage`，纯账户态读取、不耗额度），
    但**不写账本、不改状态**（`Gateway` 只构造不启动，控制循环与后台刷新都不跑）。
    """
    from .engine import Gateway

    cfg = _load(args)
    gw = Gateway(cfg, args.ledger)
    status = asyncio.run(_refresh_once(gw))

    now = time.time()
    ledger = gw.ledger
    rows = []
    for spec in cfg.providers.values():
        if spec.usage is None:
            continue
        key = spec.ledger_key
        if any(r["account"] == key for r in rows):
            continue          # 一个账号两条腿：只印一行（与采集侧同一条去重规则）
        snaps = {s.window: s for s in gw.quota.snapshots(spec, now)}
        for w in spec.windows:
            s = snaps.get(w.name)
            if s is None:
                continue
            # 诊断列：**同一段窗**里本地账本记了多少钱。窗口边界取官方给的那个
            # 归零时刻（而不是本仓按自然周/月推的），这样两列看的是同一段时间。
            end = s.reset_at if s.reset_at is not None else now
            local = ledger.usage(key, end - w.seconds, end, now)
            rows.append({
                "account": key,
                "window": w.name,
                "official_percent": s.official_percent,
                "official_reset_at": s.reset_at,
                "source": s.source,
                "stale": s.stale,
                "limit": w.limit,
                "local_amount": local,
                "local_percent": (local / w.limit * 100.0) if w.limit else 0.0,
                "ratio": (local / w.limit * 100.0 / s.official_percent)
                         if s.official_percent else None,
            })

    if args.json:
        print(json.dumps({"refresh": status, "rows": rows}, ensure_ascii=False, indent=2))
        return 0

    print("官方额度读取结果：" + ("; ".join(f"{k}={v}" for k, v in status.items()) or "（没有声明 usage: 的渠道）"))
    print()
    print(f"{'账号':<15}{'窗口':<7}{'官方%':>7}{'本地折算%':>10}{'倍数':>7}  "
          f"{'官方归零':<12}{'本地(同窗)$':>12}  来源")
    print("-" * 108)
    for r in rows:
        op = "-" if r["official_percent"] is None else f"{r['official_percent']:.0f}%"
        ratio = "-" if r["ratio"] is None else f"{r['ratio']:.2f}x"
        src = r["source"] + ("·stale" if r["stale"] else "")
        print(f"{r['account']:<15}{r['window']:<7}{op:>7}{r['local_percent']:>9.1f}%{ratio:>7}  "
              f"{_fmt_reset(r['official_reset_at'], now):<12}{r['local_amount']:>12.4f}  {src}")
    print()
    print("读法：`官方%` 是上游原样给的数（准入与生命周期看它）；`本地折算%` 是本仓")
    print("      「账本美元 ÷ 配置 limit」，⛔ 只在诊断时看 —— 它与官方不一致是**已知**的，")
    print("      因为两边分子分母都不同源。源词 `official_unavailable` = 此刻没有官方读数。")
    return 0


# --------------------------------------------------------------------------- status

def cmd_status(args) -> int:
    """生命周期看板（离线：只读本地账本，不连上游、不起服务）。

    这是「到期了服务会不会停」这条链上唯一能**离线复现**的仪器：
    它跑的就是 serve 里那个 Lifecycle，读的就是同一个账本。
    """
    cfg = _load(args)
    ledger = Ledger(args.ledger)
    qm = QuotaManager(
        ledger,
        admit_max_percent=cfg.control.admit_max_percent,
        stale_after_s=cfg.control.official_stale_s,
    )
    for spec in cfg.providers.values():
        qm.register(spec)
    breaker = Breaker()
    life = Lifecycle(qm, breaker, cfg.control)
    now = time.time()
    specs = list(cfg.providers.values())
    cap = life.pool(specs, now)

    if args.json:
        print(json.dumps(
            {"providers": order_states(life.snapshot(specs, now)), "pool": {
                "total_plans": cap.total_plans, "usable_plans": cap.usable_plans,
                "continuable_plans": cap.continuable_plans, "payg_usable": cap.payg_usable,
                "by_status": cap.by_status}},
            ensure_ascii=False, indent=2))
        return 0

    print(f"{'provider':<20}{'billing':<8}{'status':<15}{'headroom':<11}"
          f"{'新会话':<8}{'老会话':<8}{'到期':<12}reason")
    print("-" * 118)
    for st in order_states(life.snapshot(specs, now)):
        exp = "-"
        if st["expires_in_s"] is not None:
            secs = st["expires_in_s"]
            exp = (f"{secs / 3600:.1f}h" if secs < 86400 else f"{secs / 86400:.1f}d")
            if secs < 0:
                exp = "已过期"
        print(f"{st['provider']:<20}{st['billing']:<8}{st['status']:<15}"
              # headroom 是比值不是金额，定点无妨
              f"{st['headroom'] * 100:>7.2f}%  "
              f"{('是' if st['accepts_new_session'] else '否'):<8}"
              f"{('是' if st['continuable'] else '否'):<8}{exp:<12}{st['reason']}")
    print()
    print(f"Plan 池：{cap.usable_plans}/{cap.total_plans} 个能接新会话"
          f"（能续老会话 {cap.continuable_plans}），兜底可用 {cap.payg_usable}")
    if cap.by_status:
        print("  " + "  ".join(f"{k}={v}" for k, v in sorted(cap.by_status.items())))
    for spec in specs:
        if not spec.is_plan:
            continue
        fc = life.forecast(spec, now)
        if fc.eta_s is not None:
            print(f"  预测 {spec.id}：按最近 {fc.lookback_s / 3600:.0f}h 速度"
                  f"（{fc.burn_per_s * 86400:.4g}/天）约 {fc.eta_s / 86400:.1f} 天后耗尽")
        elif fc.note:
            print(f"  预测 {spec.id}：{fc.note}")
    print()
    # ⚠️ 这一行是**必须**的：breaker 的状态活在进程内存里，status 是一个新进程，
    # 所以这里恒 CLOSED —— 不写出来，读的人会以为「没有渠道在冷却」是实测结果。
    print("⚠️  熔断状态是本进程内新建的 ⇒ 上面的 status ⛔ 不反映 serve 进程里的"
          " COOLDOWN；要看真实的熔断请查 /admin/lifecycle")
    # ⚠️ 同理，而且更要紧：官方读数存在 serve 进程的内存里，本命令**离线不联网**
    # ⇒ 声明了 usage: 的渠道在这里恒是 `official_unavailable`（headroom 印 100%）。
    # 不写出来，读的人会把「没有读数」读成「额度满」—— 正是这次事故的读法。
    official = sorted({s.ledger_key for s in specs if s.usage is not None})
    if official:
        print(f"⚠️  {'、'.join(official)} 的额度由官方 /v1/usage 决定，而本命令**离线不联网**"
              " ⇒ 上面这几行是「无读数」（= 不约束），⛔ 不是「额度满」。")
        print("    真数用：python -m orchestra.cli quota-refresh（打上游，纯读取不耗额度）")
    return 0


# --------------------------------------------------------------------------- notify-test

def cmd_notify_test(args) -> int:
    """通知链路的活性正控。

    为什么必须有这条命令：通知失败是**静默**的 —— 没人收到告警，和「一切正常
    所以没有告警」在外部完全同形。所以这里主动造一个事件、走**真实**的
    notifier 列表（含桌面/Telegram），然后逐条报「可用性 + 有没有抛异常」。
    """
    cfg = _load(args)
    notifiers, skipped = build_notifiers(cfg.control, cfg.settings.get("proxy") or None)
    print("本机可用的通知通道：")
    for row in notifier_report(notifiers, skipped):
        print(f"  {row}")
    if not notifiers:
        print("⛔ 一个可用通道都没有 —— 告警会全部落进空处")
        return 2

    bus = EventBus(notifiers, async_dispatch=False)
    ev = Event(
        "notify_test",
        args.level,
        args.message or f"这是一条测试通知（来自 orchestra {time.strftime('%H:%M:%S')}）",
        provider=args.provider,
        detail={"source": "cli notify-test"},
    )
    landed = bus.emit(ev)
    print()
    print(f"emit 返回 {landed}（False = 被去重挡掉，不是没发）")
    if bus.errors:
        print("投递失败：")
        for e in bus.errors:
            print(f"  ⛔ {e}")
        return 1
    print(f"✅ 每条可用通道都没抛异常 —— 级别 {args.level}；"
          f"低于该通道 min_level 的会被跳过（日志通道收全部）")
    return 0


# --------------------------------------------------------------------------- import-accounts

def cmd_import_accounts(args) -> int:
    """台账 → 账号池。

    ⛔ 这里的输出只有 slug 与身份（用户名/邮箱）：key 一旦进了转录就等于泄漏，
    而排查根本不需要看见它 —— 要验它好不好用，跑 `probe`（走真实出网路径）。
    """
    try:
        rep = import_accounts(args.md, args.accounts, dry_run=args.dry_run)
    except AccountsMdError as exc:
        print(f"台账读不出账号：{exc}", file=sys.stderr)
        return 2
    except PoolError as exc:
        print(f"账号池文件不合法（⛔ 不覆盖一个读不懂的文件）：{exc}", file=sys.stderr)
        return 2

    print(f"台账：{rep.md_path}")
    print(f"  表 {rep.tables} 张，其中带 API key 列 {rep.key_tables} 张")
    print(f"  带 key 的行 {rep.md_rows} 条；没有 key 的行 {rep.keyless} 条"
          "（还没走到取 key 那一步，不是「没有」）")
    print(f"账号池：{rep.accounts_path}  ⇒ 原有 {rep.before} 条")
    if rep.added:
        print(f"新增 {len(rep.added)} 条：")
        for a in rep.added:
            print(f"  {a['slug']}  ← {a['label']}")
    else:
        print("新增 0 条")
    if rep.already:
        print(f"已在池中（key 逐字符相同，跳过）{len(rep.already)} 条 —— 台账第 "
              f"{', '.join(str(r.line_no) for r in rep.already)} 行")
    if rep.written:
        print(f"→ 已写回 {rep.accounts_path}（{rep.before} → {rep.after} 条），"
              f"旧文件备份在 {rep.backup}")
        print("  下一步：check 看池子认了几个账号；"
              "probe --provider <新 id> 验这把 key 真的能用")
    elif rep.added:
        print(f"→ --dry-run：没有动 {rep.accounts_path}（会写成 {rep.after} 条）")
    else:
        print(f"→ 没有改动 {rep.accounts_path}（仍是 {rep.before} 条）")
    return 0


# --------------------------------------------------------------------------- 账本迁移

def ledger_key_migration(cfg: GatewayConfig, keys: list[str]) -> dict[str, str]:
    """账本里现存的 provider 名 ⇒ 它该记在哪个**额度主体**上。

    两个来源，都要：
      ① 现役渠道 `spec.id ⇒ spec.ledger_key` —— 取自配置，这是唯一真源；
      ② **退役模板** `<任意前缀>__<slug>`，而 slug 是**现在的**账号：模板换了、
         账号没换，那些历史账记的仍是这个账号花的（实测账上有一条
         `go_glm_5_3__opencode-go`，而 go_glm_5_3 已从 pool.providers 里移除）。
    只返回账本里**真的存在**的名字 ⇒ 报告里不会出现「迁了一个不存在的东西」。
    """
    live = {s.id: s.ledger_key for s in cfg.providers.values() if s.id != s.ledger_key}
    slugs = {s.quota_key for s in cfg.providers.values() if s.quota_key}
    out: dict[str, str] = {}
    for k in keys:
        if k in live:
            out[k] = live[k]
        elif "__" in k and k.rsplit("__", 1)[1] in slugs:
            out[k] = k.rsplit("__", 1)[1]
    return out


def cmd_migrate_ledger(args) -> int:
    """把账本键从 provider id 迁到**额度主体**（`ProviderSpec.ledger_key`）。

    一个账号可能有多条协议腿（Go 的 openai 腿 + anthropic 腿），而上游只给
    **一份**额度。分开记账时每条腿只看得见自己那一半用量，两边都以为还剩不少，
    闸门迟迟不关，最后靠上游 402 兜底（见 pool.py 模块 docstring）。

    ⛔ 跑之前**先停服务**：并发写者会在迁移中间往旧键上插新行，迁完留下一本两半的账。
    """
    cfg = _load(args)
    db = Path(args.ledger).expanduser()
    if not db.exists():
        print(f"账本不存在：{db} —— 没有可迁的东西", file=sys.stderr)
        return 2

    with closing(Ledger(db, read_only=args.dry_run)) as ledger:
        now = time.time()
        mapping = ledger_key_migration(cfg, ledger.providers())
        if not mapping:
            print(f"{db}：{len(ledger.providers())} 个账本键，已经全按额度主体记 —— 不用迁")
            return 0

        # 按目标主体核对：既有主体消费／冻结也必须保留，不能只加待迁的旧腿。
        before = {old: ledger.usage(old, 0.0, now, now) for old in mapping}
        targets = set(mapping.values())
        existing = {new: ledger.usage(new, 0.0, now, now) for new in targets}

        print(f"{db}：{len(mapping)} 个 provider 名要并到额度主体上")
        for old, new in sorted(mapping.items()):
            print(f"  {old:<48} → {new:<14} 迁前 {before[old]:.6g}")
        if args.dry_run:
            print("→ --dry-run：没有动账本")
            return 0

        backup = ledger.backup_to(db.with_name(f"{db.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}"))
        ch, rv = ledger.migrate_keys(mapping)

        bad = 0
        for new in sorted(targets):
            olds = [o for o, n in mapping.items() if n == new]
            got = ledger.usage(new, 0.0, now, now)
            exp = existing[new] + sum(before[o] for o in olds)
            ok = abs(got - exp) <= 1e-12 * max(1.0, abs(exp))
            bad += 0 if ok else 1
            print(f"  {'✅' if ok else '⛔'} {new}: 账本 {got:.6g} == "
                  f"原主体 {existing[new]:.6g} + Σ腿 {'+'.join(f'{before[o]:.6g}' for o in olds)}")
        print(f"→ 改动 charges {ch} 行 / reservations {rv} 行；备份 {backup}")
        if bad:
            print(f"⛔ {bad} 个额度主体对不上 —— 用上面那个备份恢复，别继续用这个账本",
                  file=sys.stderr)
            return 1
        print("   回退 = 恢复代码 + 把上面那个备份拷回原路径"
              "（⛔ 不是把这个命令反着跑：合并之后分不回哪条腿花了多少）")
        return 0


# --------------------------------------------------------------------------- cpa-accounts

def _cpa_groups(cfg: GatewayConfig) -> dict[str, object]:
    groups: dict[str, object] = {}
    for spec in cfg.providers.values():
        if spec.cliproxy is not None:
            groups.setdefault(spec.cliproxy.group, spec)
    return groups


def _group_model(cfg: GatewayConfig, group: str) -> str | None:
    models = {
        model
        for spec in cfg.providers.values()
        if spec.cliproxy is not None and spec.cliproxy.group == group
        for model in spec.models
    }
    return next(iter(models)) if len(models) == 1 else None


def _cpa_auth_dir(spec) -> Path:
    return Path(spec.usage.auth_file).expanduser().parent / "auth"


def _live_cpa_rows(cfg: GatewayConfig) -> dict[str, dict]:
    """只读一次 CPA 管理接口，按组算出镜像/生效集合（不建 Gateway）。"""
    async def run():
        out: dict[str, dict] = {}
        async with httpx.AsyncClient(
            timeout=20.0,
            trust_env=bool(cfg.settings.get("trust_env", False)),
        ) as client:
            for group, spec in _cpa_groups(cfg).items():
                cp = spec.cliproxy
                if cp is None or cp.discover is None or spec.usage is None:
                    continue
                key = Path(spec.usage.auth_file).expanduser().read_text(
                    encoding="utf-8").strip()
                files = await fetch_inventory(
                    client, base_url=spec.base_url, path=spec.usage.path,
                    management_key=key,
                )
                model = cp.discover.model or _group_model(cfg, group)
                discovered = eligible_accounts(
                    files, auth_dir=_cpa_auth_dir(spec),
                    provider=cp.discover.provider, model=model,
                )
                effective, dropped = resolve_accounts(
                    cp.accounts, discovered, set(discovered.values())
                )
                out[group] = {
                    "status": f"ok({len(discovered)})",
                    "discovered": sorted(discovered),
                    "effective": sorted(effective),
                    "dropped": sorted(dropped),
                }
        return out
    return asyncio.run(run())


def cmd_cpa_accounts(args) -> int:
    """CPA 账号镜像查看 + 手工 overlay 增删。

    镜像本身由网关运行期自动完成；这个命令用于核对「平台上有谁、网关用谁」，
    以及把「平台清单之外还要显式补上」的账号写入手工 overlay。
    """
    cfg = _load(args)
    groups = _cpa_groups(cfg)
    action = args.action or "list"

    if action == "list":
        live: dict[str, dict] = {}
        if args.live:
            try:
                live = _live_cpa_rows(cfg)
            except (CpaAccountsError, OSError, httpx.HTTPError) as exc:
                print(f"读取 CPA 失败：{exc}", file=sys.stderr)
                return 1
        rows = []
        for group, spec in groups.items():
            cp = spec.cliproxy
            row = {
                "group": group,
                "discover": (cp.discover.provider if cp.discover else None),
                "declared": sorted(cp.accounts),
            }
            row.update(live.get(group, {}))
            rows.append(row)
        if args.json:
            print(json.dumps({"manual_file": cfg.cpa_accounts_file,
                              "groups": rows}, ensure_ascii=False, indent=2))
            return 0
        print(f"手工 overlay：{cfg.cpa_accounts_file or '（无）'}")
        for row in rows:
            print(f"\n[{row['group']}] discover={row['discover'] or '-'}")
            print(f"  配置声明：{', '.join(row['declared']) or '（空）'}")
            if args.live:
                print(f"  CPA 镜像：{', '.join(row.get('discovered', [])) or '（空）'}"
                      f"  status={row.get('status')}")
                print(f"  实际生效：{', '.join(row.get('effective', [])) or '（空）'}")
                if row.get("dropped"):
                    print(f"  ⚠ 已从 CPA 删除/禁用，手工项被剔除："
                          f"{', '.join(row['dropped'])}")
        return 0

    path = cfg.cpa_accounts_file
    if not path:
        print("配置未启用 CPA 账号管理（settings.cpa_accounts_file 或 cliproxy.discover）",
              file=sys.stderr)
        return 2
    group = args.group
    if not group or group not in groups:
        print(f"--group 必须是已有组：{sorted(groups)}", file=sys.stderr)
        return 2
    spec = groups[group]
    try:
        overlay = load_manual(path)
    except CpaAccountsError as exc:
        print(f"手工账号文件错误：{exc}", file=sys.stderr)
        return 2
    mapping = dict(overlay.get(group, {}))

    if action == "add":
        filename = args.file
        if not filename:
            print("add 需要 --file <CPA auth 文件名>", file=sys.stderr)
            return 2
        prefix = args.prefix
        meta = None
        try:
            meta = read_auth_meta(_cpa_auth_dir(spec), filename)
        except CpaAccountsError as exc:
            print(f"读取 auth 文件失败：{exc}", file=sys.stderr)
            return 2
        if meta is None:
            print(f"⚠ {filename} 不在 {_cpa_auth_dir(spec)}；"
                  "CPA 清单里没有它时，该手工项不会生效", file=sys.stderr)
        if prefix is None and meta is not None and meta.prefix:
            prefix = meta.prefix
        if prefix is None and spec.cliproxy.discover is not None \
                and spec.cliproxy.discover.provider.casefold() == "codex":
            prefix = derive_codex_prefix(filename)
        if not prefix:
            print("无法从 auth 文件读取 prefix；请显式给 --prefix", file=sys.stderr)
            return 2
        declared = dict(spec.cliproxy.accounts)
        if prefix in declared and declared[prefix] != filename:
            print(f"prefix {prefix} 在配置里已指向 {declared[prefix]}", file=sys.stderr)
            return 2
        if filename in declared.values() and declared.get(prefix) != filename:
            print(f"{filename} 在配置里已挂在另一个 prefix 上", file=sys.stderr)
            return 2
        mapping[prefix] = filename
        overlay[group] = mapping
        try:
            save_manual(path, overlay)
        except OSError as exc:
            print(f"写手工账号文件失败：{exc}", file=sys.stderr)
            return 1
        print(f"已写入 {path}：{group} / {prefix} -> {filename}")
        print("下一轮网关启动（或候选晋升）后生效；运行中进程不热加载 YAML。")
        return 0

    if action == "remove":
        if args.prefix:
            if args.prefix not in mapping:
                print(f"{args.prefix} 不在手工 overlay 中（可能是配置声明的，请改配置）",
                      file=sys.stderr)
                return 2
            del mapping[args.prefix]
        elif args.file:
            matches = [p for p, f in mapping.items() if f == args.file]
            if not matches:
                print(f"{args.file} 不在手工 overlay 中", file=sys.stderr)
                return 2
            for prefix in matches:
                del mapping[prefix]
        else:
            print("remove 需要 --prefix 或 --file", file=sys.stderr)
            return 2
        if mapping:
            overlay[group] = mapping
        else:
            overlay.pop(group, None)
        try:
            save_manual(path, overlay)
        except OSError as exc:
            print(f"写手工账号文件失败：{exc}", file=sys.stderr)
            return 1
        print(f"已从 {path} 移除 {group} 的手工账号")
        print("重启网关后生效。")
        return 0

    print(f"未知操作：{action}", file=sys.stderr)
    return 2


def cmd_sub(args) -> int:
    from dataclasses import replace

    from .external_sub import external_status, run_external_sub, validate_allowed_tools
    from .resource_admission import run_admitted
    from .sub_executor import run_target

    cfg = _load(args)
    from .backend_plugins import seatmux_enabled
    from .dispatch import dispatch_plan, ordered_targets

    harness, host_channel = getattr(args, "harness", None), getattr(args, "host_channel", None)
    order = ordered_targets(cfg, harness=harness, host_channel=host_channel)
    from .execution_policy import load_policy

    try:
        policy = load_policy(getattr(args, "policy", None))
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if not policy.prefer_same_harness:
        order = list(cfg.model_pools.get("agentos-subordinate", ()))
    if getattr(args, "dispatch_plan", False):
        ids = [args.model] if args.model else order
        if any(target_id not in cfg.execution_targets for target_id in ids):
            print("派工声明引用了未知执行目标", file=sys.stderr)
            return 2
        print(json.dumps({"pool": "agentos-subordinate", "order": ids, "executed": False,
                          "policy": policy.public(),
                          "targets": [dispatch_plan(cfg.execution_targets[target_id], harness=harness,
                                                    host_channel=host_channel, policy=policy) for target_id in ids]},
                         ensure_ascii=False))
        return 0
    try:
        allowed_tools = validate_allowed_tools(getattr(args, "allow_tool", []))
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if allowed_tools:
        if args.status:
            print("--allow-tool 不能与 --status 一起使用", file=sys.stderr)
            return 2
        if cfg.external_sub is None:
            print("--allow-tool 需要已配置的 SeatMux；不会忽略授权参数或修改其他运行时权限", file=sys.stderr)
            return 2
        cfg = replace(cfg, external_sub=replace(cfg.external_sub, allowed_tools=allowed_tools))
    pool = cfg.model_pools.get("agentos-subordinate")
    if not pool:
        pool = next(iter(cfg.model_pools.values()), ())
    if args.status:
        if not cfg.execution_targets:
            result = external_status(cfg.external_sub)
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["ready"] else 1
        result = {
            "pool": list(pool),
            "targets": [t.to_dict() for t in cfg.execution_targets.values()],
            "external": external_status(cfg.external_sub),
        }
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if not cfg.execution_targets and args.model is None:
        # 旧配置仍保留原 SeatMux 入口；迁移后才由统一池选择。
        if not seatmux_enabled(cfg):
            print("SeatMux 后端插件已停用；未执行或重放任务", file=sys.stderr)
            return 2
        try:
            policy.check("seatmux", "seatmux_acp", getattr(cfg.external_sub, "timeout", None))
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        prompt = sys.stdin.read()
        result, code, diagnostic = run_admitted(policy, lambda: run_external_sub(cfg.external_sub, prompt, args.cwd))
        if diagnostic:
            print(diagnostic, file=sys.stderr)
        print(json.dumps(result, ensure_ascii=False))
        return code
    if args.model is None:
        from .sub_pool import run_pool
        options = {}
        if order != list(cfg.model_pools.get("agentos-subordinate", ())):
            options["order"] = order
        if getattr(args, "policy", None):
            options["policy"] = policy
        prompt = sys.stdin.read()
        result, code, diagnostic = run_admitted(policy, lambda: run_pool(
            cfg, prompt, args.cwd, args.timeout, args.gateway_url, **options,
        ))
    else:
        target = cfg.execution_targets.get(args.model)
        if target is None:
            print(
                f"未知 Sub 目标：{args.model}；可用：{sorted(cfg.execution_targets)}",
                file=sys.stderr,
            )
            return 2
        if allowed_tools and (target.agent != "agy" or target.gateway != "seatmux"):
            print("--allow-tool 仅适用于 SeatMux/agy 目标；不会忽略授权参数启动其他运行时", file=sys.stderr)
            return 2
        if target.agent == "agy" and not seatmux_enabled(cfg):
            print("SeatMux 后端插件已停用；未执行或重放任务", file=sys.stderr)
            return 2
        try:
            policy.check(target.channel, "seatmux_acp" if target.agent == "agy" else "headless_cli", args.timeout)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        prompt = sys.stdin.read()
        result, code, diagnostic = run_admitted(policy, lambda: run_target(
            target, cfg.external_sub, prompt, args.cwd, args.timeout, args.gateway_url,
        ))
    if diagnostic:
        print(diagnostic, file=sys.stderr, end="" if diagnostic.endswith("\n") else "\n")
    print(json.dumps(result, ensure_ascii=False))
    return code


def cmd_backend_catalog(args) -> int:
    from .backend_plugins import backend_catalog

    cfg = _load(args) if args.config else None
    enabled = getattr(args, 'set_seatmux', None)
    if enabled is None:
        print(json.dumps({'backends': backend_catalog(cfg)}, ensure_ascii=False))
        return 0
    if cfg is None:
        print('登记启停候选需要 --config；不会猜测外部 SeatMux 安装或凭据目录', file=sys.stderr)
        return 2
    from .model_management import (
        ModelCandidateStore,
        ModelConfigError,
        running_snapshot,
    )

    store = ModelCandidateStore(args.candidate, cfg.source_path)
    running = running_snapshot(cfg)
    try:
        result = store.set_backend_plugin(running, 'seatmux', enabled == 'enabled', store.describe(running)['revision'])
    except ModelConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps({**result, 'saved': True, 'published': False}, ensure_ascii=False))
    return 0


def cmd_task(args) -> int:
    from .execution_policy import load_policy
    from .native_task import prepare_native_task
    from .resource_admission import run_admitted

    try:
        policy = load_policy(args.policy)
        task = prepare_native_task(args.channel, args.cwd, args.model, args.timeout, policy)
        if args.plan:
            print(json.dumps({**task.describe(), 'status': 'planned', 'executed': False,
                              'resource_policy': policy.resource_limits(), 'resource_admission': 'not_checked'},
                             ensure_ascii=False))
            return 0
        prompt = sys.stdin.read(2 * 1024 * 1024 + 1)
    except (ValueError, OSError) as exc:
        print(json.dumps({'status': 'error', 'source': 'explicit_native_request', 'executed': False,
                          'error': {'code': 'native_task_preflight_failed', 'message': str(exc)}}, ensure_ascii=False))
        return 2
    except KeyboardInterrupt:
        print(json.dumps({'status': 'error', 'executed': False,
                          'error': {'code': 'cancelled', 'message': '读取任务已取消；未启动或重放'}}, ensure_ascii=False))
        return 130
    result, code, diagnostic = run_admitted(policy, lambda: task.run(prompt))
    if diagnostic:
        print(diagnostic, file=sys.stderr, end='' if diagnostic.endswith('\n') else '\n')
    print(json.dumps(result, ensure_ascii=False))
    return code


def cmd_targets(args) -> int:
    from .execution_catalog import execution_catalog

    cfg = _load(args) if args.config else None
    print(json.dumps(execution_catalog(cfg), ensure_ascii=False))
    return 0


def cmd_policy(args) -> int:
    from .execution_policy import load_policy

    try:
        print(json.dumps({'policy': load_policy(args.file).public()}, ensure_ascii=False))
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


def cmd_super(args) -> int:
    from .super_session import (
        CHANNELS,
        prepare_session,
        prepare_target_session,
        replace_with_native,
        session_status,
        target_catalog,
    )

    if args.list_channels:
        print(json.dumps({"default_channel": None, "default_pool": "agentos-superior", "channels": CHANNELS}, ensure_ascii=False))
        return 0
    if (args.status or args.login) and (args.print_mode or args.prompt is not None or args.resume):
        print("--status/--login 不能与会话执行参数一起使用", file=sys.stderr)
        return 2
    try:
        if args.list_targets:
            print(json.dumps({"targets": target_catalog(_load(args))}, ensure_ascii=False))
            return 0
        if args.target and args.model:
            raise ValueError("--target 的模型由 canonical 目录决定，不能同时覆盖 --model")
        if args.target and args.channel:
            raise ValueError("--target 与 --channel 只能选择一个")
        if args.target:
            session = prepare_target_session(_load(args), args.target, args.cwd, args.gateway_url)
        elif args.channel:
            session = prepare_session(args.channel, args.cwd, args.model, args.gateway_url)
        else:
            cfg = _load(args)
            pool = cfg.model_pools.get("agentos-superior", ())
            if pool:
                if args.model:
                    raise ValueError("默认 Super 池的模型由 canonical 目录决定；覆盖模型须显式指定 --channel")
                from .claude_bridge import bridge_enabled, bridges

                if bridge_enabled(cfg) and any(bridges(cfg, cfg.execution_targets[item]) for item in pool):
                    # 交互主会话连接同一池，不再在启动时 exec 首位而丢失后继。
                    session = prepare_session("gateway", args.cwd, "agentos-superior", args.gateway_url)
                else:
                    session = prepare_target_session(cfg, pool[0], args.cwd, args.gateway_url)
            else:
                # 仅有 HTTP alias 的兼容配置仍可使用，但不会覆盖已配置的原生首选。
                session = prepare_session("gateway", args.cwd, args.model, args.gateway_url)
        from .execution_policy import load_policy

        policy = load_policy(getattr(args, "policy", None))
        policy.check(session.channel, "headless_cli" if args.print_mode else "interactive_cli")
        if args.status or (session.channel in {"claude-official", "codex-official"} and not args.login):
            status, code = session_status(session)
            if args.status:
                print(json.dumps(status, ensure_ascii=False))
            elif code:
                print(json.dumps(status, ensure_ascii=False), file=sys.stderr)
            if args.status or code:
                return code
        switching = "池内切换由运行中网关策略决定。" if session.channel == "gateway" else "不自动切换渠道。"
        print(f"Super 渠道：{session.channel}；仅本进程绑定，不更改全局配置；{switching}",
              file=sys.stderr)
        replace_with_native(session, login=args.login, print_mode=args.print_mode,
                            prompt=args.prompt, resume=args.resume)
    except (ValueError, OSError) as exc:
        print(f"Super 启动失败：{exc}", file=sys.stderr)
        return 2
    return 0


# --------------------------------------------------------------------------- main

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="orchestra", description="原生 Harness 执行、协作派工与可选 API 网关")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, *, need_cfg=True):
        if need_cfg:
            p.add_argument("--config", help="显式配置；省略时使用所选 Orchestra 实例配置")
        p.add_argument("--ledger", help="显式账本；省略时使用所选实例的账本")

    p = sub.add_parser('task', help='无需网关配置的原生单次任务；沿用客户端权限，不自动重放')
    p.add_argument('--channel', choices=['claude-native', 'claude-official', 'gemini-native'], required=True,
                   help='明确选择已有 Claude/Gemini 原生连接或 Claude 官方连接；Codex Sub 仍未开放')
    p.add_argument('--cwd', required=True, help='具体项目目录；不能使用 HOME 或根目录')
    p.add_argument('--model', help='本次模型；原生模式省略时保留客户端默认，官方模式沿用官方入口默认')
    p.add_argument('--timeout', type=float, default=600.0, help='任务时限秒数；默认600，上限3600')
    p.add_argument('--policy', help='显式执行限制 YAML；只收窄，不授予工具权限')
    p.add_argument('--plan', action='store_true', help='只检查入口与限制，不读取任务、查询认证或启动客户端')
    p.set_defaults(func=cmd_task)

    p = sub.add_parser('targets', help='只读执行目录：本地接线不等于认证、额度或任务已验证')
    p.add_argument('--config', help='可选 canonical 配置；省略时只发现本机原生入口，不猜测生产配置')
    p.set_defaults(func=cmd_targets)

    p = sub.add_parser('policy', help='检查执行限制：不授予权限、不执行模型任务')
    p.add_argument('--file', help='可选执行策略 YAML；省略时查看内置限制与范围')
    p.set_defaults(func=cmd_policy)

    p = sub.add_parser('backends', help='发现可选后端，登记启停候选；不管理外部服务')
    p.add_argument('--config', help='可选目录配置；仅发现时不需要配置文件')
    p.add_argument('--candidate', help='候选输出路径；省略时使用既有候选 producer')
    p.add_argument('--set-seatmux', choices=['enabled', 'disabled'], help='只保存启停候选，不发布或停止在途任务')
    p.set_defaults(func=cmd_backend_catalog)

    p = sub.add_parser("super", help="启动 Super：默认选择运行配置的 Super 池首位，不自动跨渠道重放")
    p.add_argument("--channel", choices=["gateway", "claude-official", "codex-official", "claude-native", "codex-native", "codex-gateway", "gemini-native"], help="显式渠道；省略时消费 canonical Super 池")
    p.add_argument("--config", help="默认选择或 --target/--list-targets 使用；省略时读取所选实例配置")
    p.add_argument("--target", help="从 canonical execution_targets 显式选择 Super 目标")
    p.add_argument("--policy", help="可选执行限制 YAML；不修改客户端权限")
    p.add_argument("--cwd", default=str(Path.cwd()), help="本次原生会话的项目目录")
    p.add_argument("--model", help="网关 alias 或官方 Claude 模型；随所选渠道解释")
    p.add_argument("--gateway-url", help="显式本机端点；省略时从所选 Orchestra 实例登记解析")
    actions = p.add_mutually_exclusive_group()
    actions.add_argument("--status", action="store_true", help="查询配置/原生认证状态，不调用模型")
    actions.add_argument("--login", action="store_true", help="交给官方客户端完成登录，不读取令牌")
    actions.add_argument("--list-channels", action="store_true", help="列出接入类型与认证归属，不加载实例配置")
    actions.add_argument("--list-targets", action="store_true", help="读取 canonical 渠道目录，不执行认证或模型任务")
    p.add_argument("--print", dest="print_mode", action="store_true", help="使用原生无头 JSON 输出；否则交互终端")
    p.add_argument("--prompt", help="可选初始任务；无头模式省略时沿用原生 stdin")
    p.add_argument("--resume", metavar="SESSION_ID", help="显式恢复原生会话；不自动迁移上下文或账号")
    p.set_defaults(func=cmd_super)

    p = sub.add_parser(
        "sub",
        help="统一 Sub 任务：按 execution_targets 选择目标；Hydrogen 走 SeatMux/agy，"
        "WK/CPA 走官方 Claude Code CLI 的完整工具循环",
    )
    common(p)
    p.add_argument("--cwd", default=str(Path.cwd()), help="具体项目目录，不能是整个HOME")
    p.add_argument("--model", default=None, help="固定 execution_targets 目标 id；省略时按完整 Sub 池做启动前选择")
    p.add_argument("--timeout", type=float, default=600.0, help="任务超时秒数（默认 600）")
    p.add_argument("--harness", choices=["claude-code", "codex", "gemini", "other"], help="显式声明当前宿主，不从模型名猜测")
    p.add_argument("--host-channel", choices=["claude-official", "codex-official", "claude-native", "codex-native", "codex-gateway", "gemini-native", "gateway", "other"], help="宿主当前连接方式")
    p.add_argument("--policy", help="可选执行限制 YAML；在准入和派工之前检查")
    p.add_argument("--dispatch-plan", action="store_true", help="返回宿主原生/无头/SeatMux 派工方式声明，不执行任务")
    p.add_argument("--gateway-url",
                   help="默认使用所选 Orchestra 实例；隔离验证可显式指定本机端点")
    p.add_argument("--status", action="store_true", help="只读入口状态，不提交任务")
    p.add_argument("--allow-tool", action="append", default=[], metavar="NAME",
                   help="仅本次 SeatMux/agy 任务的工具授权，可重复；'*' 允许全部原生工具，显式传入会替换配置策略")
    p.set_defaults(func=cmd_sub)

    p = sub.add_parser("check", help="校验配置（不需要 key）")
    common(p)
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("probe", help="额度初步检测：对每个渠道发最小请求读响应头与错误码")
    common(p)
    p.add_argument("--provider", nargs="*", help="只探测指定 provider")
    p.add_argument("--timeout", type=float, default=20.0)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("serve", help="启动控制台与可选网关模块")
    common(p)
    p.add_argument('--policy', help='控制台计划使用的执行策略 YAML；不替代独立 CLI 的 --policy')
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=0, help="监听端口；默认由系统分配，不占用旧网关端口")
    # systemd socket 激活：监听 socket 由 systemd 持有（`orchestra.socket`），
    # 进程只继承 fd。这样重启进程时端口**不关闭**，新连接在队列里等到新进程起来，
    # 客户端不会看到「connection refused → 502 空 body」。
    p.add_argument("--fd", type=int, default=None,
                   help="继承的监听 fd（systemd socket 激活时传 3）")
    p.add_argument("--log-level", default="info")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("dashboard", help="仅凭本地账本打印额度看板")
    common(p)
    p.set_defaults(func=cmd_dashboard)

    p = sub.add_parser(
        "quota-refresh",
        help="拉一轮**官方**额度并打印对照表（官方 percent vs 本地账本）",
    )
    common(p)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_quota_refresh)

    p = sub.add_parser("status", help="生命周期看板（离线，只读本地账本）")
    common(p)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("notify-test",
                       help="通知链路活性正控：造一条事件走真实的 notifier 列表")
    common(p)
    p.add_argument("--level", default=WARNING, choices=["info", "notice", "warning", "critical"])
    p.add_argument("--message", default=None)
    p.add_argument("--provider", default=None)
    p.set_defaults(func=cmd_notify_test)

    p = sub.add_parser("import-accounts",
                       help="把人工台账（GITHUB_ACCOUNTS.md）里的账号并进账号池文件")
    # 刻意不挂 --config：这一步只碰两个文件，不认识渠道配置；挂上去反而会让人
    # 以为「池文件是从配置推出来的」，而真正的池文件路径写在 pool.accounts_file。
    p.add_argument("--md", default=DEFAULT_MD, help=f"台账路径（默认 {DEFAULT_MD}）")
    p.add_argument("--accounts", default=DEFAULT_ACCOUNTS,
                   help=f"账号池文件（默认 {DEFAULT_ACCOUNTS}）")
    p.add_argument("--dry-run", action="store_true", help="只算不写")
    p.set_defaults(func=cmd_import_accounts)

    p = sub.add_parser("cpa-accounts",
                       help="查看 CPA 账号镜像；增删手工账号 overlay")
    common(p)
    p.add_argument("action", nargs="?", default="list",
                   choices=["list", "add", "remove"])
    p.add_argument("--group", help="cliproxy.group（add/remove 必填）")
    p.add_argument("--file", help="CPA auth 文件名（basename）")
    p.add_argument("--prefix", help="CPA 路由 prefix；缺省从 auth 文件读取")
    p.add_argument("--live", action="store_true",
                   help="list 时实际查询 CPA 管理接口（只读）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_cpa_accounts)

    p = sub.add_parser("migrate-ledger",
                       help="把账本键从 provider id 迁到额度主体"
                            "（一个账号的多条协议腿共用一本账）")
    common(p)
    p.add_argument("--dry-run", action="store_true", help="只打印映射，不动账本")
    p.set_defaults(func=cmd_migrate_ledger)

    from .mock_upstream import FAIL_MODES

    p = sub.add_parser("mock", help="启动本地假上游（无需真实 key）")
    p.add_argument("--port", type=int, default=9101)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--name", default="mock")
    p.add_argument("--exhaust-after", type=int, default=None)
    p.add_argument("--fail-mode", default="none", choices=FAIL_MODES)
    p.add_argument("--delay", type=float, default=0.0)
    p.add_argument("--token-limit", type=int, default=1_000_000)
    p.set_defaults(func=lambda a: __import__(
        "orchestra.mock_upstream", fromlist=["main"]).main([
            "--port", str(a.port), "--host", a.host, "--name", a.name,
            "--fail-mode", a.fail_mode, "--delay", str(a.delay),
            "--token-limit", str(a.token_limit),
        ] + (["--exhaust-after", str(a.exhaust_after)] if a.exhaust_after else [])))

    p = sub.add_parser("switch", help="一键切换网关 (new|old|status)")
    p.add_argument("target", nargs="?", default="status", choices=["new", "old", "status", "rollback"])
    p.set_defaults(func=lambda a: (print("新旧网关切换已退役；使用 orchestra on / url / super。", file=sys.stderr) or 2))
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
