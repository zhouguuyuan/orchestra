"""Command-line entry point.

    python -m orchestra.cli check     --config config/providers.yaml
    python -m orchestra.cli probe     --config config/providers.yaml   # Initial quota probe.
    orchestra on --config /path/to/providers.yaml  # Read the address with orchestra url.
    python -m orchestra.cli dashboard --config config/providers.yaml
    python -m orchestra.cli import-accounts --md GITHUB_ACCOUNTS.md   # Register -> account pool.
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
        print(f"Configuration error: {exc}", file=sys.stderr)
        raise SystemExit(2)


# --------------------------------------------------------------------------- check

def cmd_check(args) -> int:
    cfg = _load(args)
    print(f"Configuration: {cfg.source_path}")
    print(f"providers: {len(cfg.providers)}  aliases: {len(cfg.aliases)}")
    if cfg.pool_file:
        # Include the account count: provider counts alone do not reveal the number of underlying accounts.
        skipped = f", plus {cfg.pool_skipped} non-active accounts skipped" if cfg.pool_skipped else ""
        print(
            f"Account pool: {cfg.pool_file} => {len(cfg.pool_accounts)} accounts"
            f" ({', '.join(a.slug for a in cfg.pool_accounts)}){skipped}"
        )
    print()
    print(f"{'provider':<18}{'adapter':<18}{'billing':<8}{'tier':<6}"
          f"{'cache_domain':<20}{'windows':<28}{'expires':<13}key")
    print("-" * 115)
    for pid, spec in cfg.providers.items():
        wins = ",".join(f"{w.name}({w.mode})" for w in spec.windows) or "-"
        key = "OK" if cfg.api_key(spec) else f"missing {spec.api_key_env}"
        # Display expiry dates for scheduling; decisions use epoch timestamps (see status).
        exp = (
            time.strftime("%Y-%m-%d", time.localtime(spec.expires_at))
            if spec.expires_at else "-"
        )
        print(f"{pid:<18}{spec.adapter:<18}{spec.billing:<8}{spec.tier:<6}"
              f"{spec.cache_domain:<20}{wins:<28}{exp:<13}{key}")
        for mname, m in spec.models.items():
            caps = ",".join(sorted(m.capabilities)) or "No capability matrix declared; capability-requiring requests will be rejected"
            print(f"    └─ {mname}  ctx={m.context}  caps={caps}")
    print()
    for alias, a in cfg.aliases.items():
        print(f"alias {alias}:")
        for p, m in cfg.candidates(alias):
            print(f"    → {p.id}/{m.name}  [{p.billing}]")
    c = cfg.control
    print()
    print("Control plane (control:)")
    print(f"  drain={c.drain_headroom:.3f}  recover={c.recover_headroom:.3f}"
          f"  => headroom < drain stops new sessions; resume above recover")
    print(f"  expiring_soon={c.expiring_soon_s / 3600:.0f}h  expiry warning bands="
          f"{[f'{t / 3600:.0f}h' for t in sorted(c.expiry_warn_s, reverse=True)]}")
    print(f"  pool_capacity_low={c.pool_capacity_low}  tick={c.tick_s}s"
          f"  forecast_horizon={c.forecast_horizon_s / 3600:.0f}h")
    pl = c.payg
    print(f"  payg: mode={pl.mode}  soft={pl.daily_soft_limit_usd}  hard={pl.daily_hard_limit_usd}"
          + (" (availability_first: both limits only alert, never reject requests)"
             if pl.mode == "availability_first" else " (cost_first: reject at the hard limit)"))
    # A configured true value does not prove a notifier works; check actual availability (see events.build_notifiers).
    notifiers, skipped = build_notifiers(c, cfg.settings.get("proxy") or None)
    rows = notifier_report(notifiers, skipped)
    print(f"  Notifications: {'; '.join(rows)}")
    missing = cfg.missing_keys()
    if missing:
        print()
        print(f"Warning: unset environment variables: {', '.join(missing)}")
        print("   (check needs no keys; probe and serve do)")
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
        row["note"] = f"Unset {spec.api_key_env}"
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
    # CPA accepts only declared account prefix/model combinations; public model and provider identities stay unchanged.
    wire_models = (
        [f"{prefix}/{model}" for prefix in spec.cliproxy.accounts]
        if spec.cliproxy else [model]
    )
    if spec.cliproxy:
        row["account_attempts"] = []
    t0 = time.monotonic()
    deadline = t0 + timeout
    # Use the same per-provider proxy as the engine and one shared deadline, not N times the timeout.
    async with httpx.AsyncClient(
        timeout=timeout,
        trust_env=bool(cfg.settings.get("trust_env", False)),
        proxy=spec.proxy or None,
    ) as client:
        for wire_model in wire_models:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                row.update(status=None, error_class="timeout", note="Account probe deadline reached")
                break
            row["wire_model"] = wire_model
            attempt = {"wire_model": wire_model, "status": None, "error_class": None}
            if spec.cliproxy:
                row["account_attempts"].append(attempt)
            try:
                # Keep a stable session identity so probes do not create a new upstream session each time.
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
                row.update(status=None, error_class="timeout", note="Account probe deadline reached")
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
                    row.update(error_class="empty_text", note="HTTP 200, but no visible text")
                else:
                    try:
                        usage = adapter.parse_usage(payload)
                    except (TypeError, ValueError, OverflowError):
                        row["note"] = "200 (invalid usage counters; cost unknown)"
                    else:
                        row["note"] = (
                            f"usage in={usage.input_tokens} out={usage.output_tokens} "
                            f"cache_read={usage.cache_read_tokens}"
                            if usage else "200 (no usage in response; cost unknown)"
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
    """Initial quota probe.

    Response headers expose rate limits, such as tokens or requests per minute. Most providers
    do not expose subscription 5h/weekly/monthly quotas in headers; those require local accounting
    and inference from 429 responses. Label the source rather than presenting estimates as official values.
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
          f"{'ratelimit remaining':<41}{'latency':<9}note")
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
    print("Local ledger readings (source=local_ledger, confidence=0.6):")
    dash = qm.dashboard()
    for pid, d in dash.items():
        if not d["windows"]:
            print(f"  {pid}: no windows configured (PAYG-style, no quota gate)")
            continue
        parts = [
            # Avoid fixed-point formatting: window units come from the channel's meter, USD when prices are configured.
            # Values often fall below 1e-3; :.0f would display even $0.4 of usage as 0.
            # Use .6g significant digits to preserve information at any scale.
            f"{w['window']}: {w['remaining']:.6g}/{w['limit']:.6g}"
            f" ({w['headroom'] * 100:.0f}%, "
            # An empty rolling window has no reset point: print rolling, never fabricate 0s.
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
        print(f"Warning: these environment variables are unset; affected providers will fail on use: {', '.join(missing)}",
              file=sys.stderr)
    app = create_app(cfg, args.ledger, execution_policy_path=getattr(args, 'policy', None))
    if args.fd is not None:
        # systemd owns the socket: the port stays open during restarts and new connections await the new process.
        print(f"Gateway listening on inherited fd={args.fd} (systemd socket activation)")
        uvicorn.run(app, fd=args.fd, log_level=args.log_level)
    else:
        print(f"Gateway listening at http://{args.host}:{args.port}/v1 (use this as the agent base_url)")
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
    """Official quota comparison: verify that official readings take precedence over the local ledger.

    Print both columns side by side. Local USD divided by a configured limit once classified
    go2/go3 with 86% monthly quota remaining as draining and sent traffic to a paid fallback.
    One column alone cannot expose that mismatch: official-only hides the defect, while local-only looks authoritative.

    This command contacts upstream GET /v1/usage, an account-state read without inference quota use.
    It never writes the ledger or changes state: Gateway is constructed but not started, so control and refresh loops do not run.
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
            continue          # One account with two protocol legs: show one row, matching collection deduplication.
        snaps = {s.window: s for s in gw.quota.snapshots(spec, now)}
        for w in spec.windows:
            s = snaps.get(w.name)
            if s is None:
                continue
            # Diagnostic column: local spend during the same official window. Use its upstream reset time,
            # not the project's calendar-week/month boundary, so both columns cover the same interval.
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

    print("Official quota read results: " + ("; ".join(f"{k}={v}" for k, v in status.items()) or "(no providers declare usage:)"))
    print()
    print(f"{'account':<15}{'window':<7}{'off.%':>7}{'local%':>10}{'ratio':>7}  "
          f"{'off. reset':<12}{'local $':>12}  source")
    print("-" * 108)
    for r in rows:
        op = "-" if r["official_percent"] is None else f"{r['official_percent']:.0f}%"
        ratio = "-" if r["ratio"] is None else f"{r['ratio']:.2f}x"
        src = r["source"] + ("·stale" if r["stale"] else "")
        print(f"{r['account']:<15}{r['window']:<7}{op:>7}{r['local_percent']:>9.1f}%{ratio:>7}  "
              f"{_fmt_reset(r['official_reset_at'], now):<12}{r['local_amount']:>12.4f}  {src}")
    print()
    print("Reading guide: off.% is the raw upstream value used for admission and lifecycle; local% is")
    print("      ledger USD divided by the configured limit, for diagnostics only. Disagreement is known:")
    print("      the numerators and denominators have different sources. official_unavailable means no official reading now.")
    return 0


# --------------------------------------------------------------------------- status

def cmd_status(args) -> int:
    """Offline lifecycle dashboard: read the local ledger without contacting upstream or starting a service.

    This reproduces subscription-expiry handling offline with the same Lifecycle implementation
    and ledger as serve, so the relevant behavior can be checked without running the service.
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
          f"{'new':<8}{'existing':<8}{'expires':<12}reason")
    print("-" * 118)
    for st in order_states(life.snapshot(specs, now)):
        exp = "-"
        if st["expires_in_s"] is not None:
            secs = st["expires_in_s"]
            exp = (f"{secs / 3600:.1f}h" if secs < 86400 else f"{secs / 86400:.1f}d")
            if secs < 0:
                exp = "expired"
        print(f"{st['provider']:<20}{st['billing']:<8}{st['status']:<15}"
              # Headroom is a ratio, not money; fixed-point formatting is appropriate.
              f"{st['headroom'] * 100:>7.2f}%  "
              f"{('yes' if st['accepts_new_session'] else 'no'):<8}"
              f"{('yes' if st['continuable'] else 'no'):<8}{exp:<12}{st['reason']}")
    print()
    print(f"Plan pool: {cap.usable_plans}/{cap.total_plans} accept new sessions"
          f" ({cap.continuable_plans} can continue existing sessions); usable fallback: {cap.payg_usable}")
    if cap.by_status:
        print("  " + "  ".join(f"{k}={v}" for k, v in sorted(cap.by_status.items())))
    for spec in specs:
        if not spec.is_plan:
            continue
        fc = life.forecast(spec, now)
        if fc.eta_s is not None:
            print(f"  Forecast {spec.id}: at the recent {fc.lookback_s / 3600:.0f}h rate"
                  f" ({fc.burn_per_s * 86400:.4g}/day), exhaustion in about {fc.eta_s / 86400:.1f} days")
        elif fc.note:
            print(f"  Forecast {spec.id}: {fc.note}")
    print()
    # This warning is required: breakers live in process memory, and status is a new process.
    # Its breakers always start CLOSED; that is not an observation that no live provider is cooling down.
    print("Warning: breaker state is newly initialized in this process; status does not reflect the serve process's"
          " COOLDOWN state. Read /admin/lifecycle for live breakers.")
    # Official readings also live in serve memory. This command is offline,
    # so providers declaring usage always show official_unavailable here (100% headroom).
    # Without a warning, missing data could be mistaken for full remaining quota.
    official = sorted({s.ledger_key for s in specs if s.usage is not None})
    if official:
        print(f"Warning: quota for {', '.join(official)} comes from official /v1/usage, but this command is offline"
              "; these rows mean no reading (no constraint), not full quota.")
        print("    Read real values with: python -m orchestra.cli quota-refresh (upstream account-state read, no inference quota use)")
    return 0


# --------------------------------------------------------------------------- notify-test

def cmd_notify_test(args) -> int:
    """Positive liveness control for notification delivery.

    Notification failures are silent: no alert arrives whether everything is healthy or delivery is broken.
    Create a deliberate test event and send it through the actual notifier list
    (including desktop and Telegram), reporting availability and exceptions for each channel.
    """
    cfg = _load(args)
    notifiers, skipped = build_notifiers(cfg.control, cfg.settings.get("proxy") or None)
    print("Locally available notification channels:")
    for row in notifier_report(notifiers, skipped):
        print(f"  {row}")
    if not notifiers:
        print("No channels are available; alerts would have no destination")
        return 2

    bus = EventBus(notifiers, async_dispatch=False)
    ev = Event(
        "notify_test",
        args.level,
        args.message or f"Test notification from orchestra at {time.strftime('%H:%M:%S')}",
        provider=args.provider,
        detail={"source": "cli notify-test"},
    )
    landed = bus.emit(ev)
    print()
    print(f"emit returned {landed} (False means deduplication suppressed it, not a send failure)")
    if bus.errors:
        print("Delivery failures:")
        for e in bus.errors:
            print(f"  ⛔ {e}")
        return 1
    print(f"No available channel raised an exception; level {args.level}; "
          f"channels with a higher min_level were skipped (the log channel receives every level)")
    return 0


# --------------------------------------------------------------------------- import-accounts

def cmd_import_accounts(args) -> int:
    """Import an account register into the account pool.

    Print only slugs and identity fields (username/email), never keys: a key in a transcript is a leak.
    Troubleshooting does not need plaintext keys; use probe to verify them through the real egress path.
    """
    try:
        rep = import_accounts(args.md, args.accounts, dry_run=args.dry_run)
    except AccountsMdError as exc:
        print(f"Cannot read accounts from the register: {exc}", file=sys.stderr)
        return 2
    except PoolError as exc:
        print(f"Invalid account-pool file; refusing to overwrite an unreadable file: {exc}", file=sys.stderr)
        return 2

    print(f"Register: {rep.md_path}")
    print(f"  Tables: {rep.tables}; tables with an API key column: {rep.key_tables}")
    print(f"  Rows with keys: {rep.md_rows}; rows without keys: {rep.keyless} "
          "(a key may not have been obtained yet; this does not prove none exists)")
    print(f"Account pool: {rep.accounts_path} => {rep.before} existing entries")
    if rep.added:
        print(f"Added {len(rep.added)} entries:")
        for a in rep.added:
            print(f"  {a['slug']}  ← {a['label']}")
    else:
        print("Added 0 entries")
    if rep.already:
        print(f"Already in the pool (identical key, skipped): {len(rep.already)} entries, register lines "
              f"{', '.join(str(r.line_no) for r in rep.already)}")
    if rep.written:
        print(f"Wrote {rep.accounts_path} ({rep.before} -> {rep.after} entries); "
              f"previous file backed up at {rep.backup}")
        print("  Next: use check to inspect the recognized account count; "
              "probe --provider <new-id> verifies that the key actually works")
    elif rep.added:
        print(f"--dry-run: left {rep.accounts_path} unchanged (would contain {rep.after} entries)")
    else:
        print(f"Left {rep.accounts_path} unchanged ({rep.before} entries)")
    return 0


# --------------------------------------------------------------------------- Ledger migration

def ledger_key_migration(cfg: GatewayConfig, keys: list[str]) -> dict[str, str]:
    """Map existing provider names in the ledger to their quota-account identities.

    Use both sources:
      1. Active provider spec.id -> spec.ledger_key, from configuration as the source of truth.
      2. Retired templates <any-prefix>__<slug> where slug is a current account: a template
         can change without changing the account, so historical usage still belongs to that account.
         For example, go_glm_5_3__opencode-go remains in the ledger after go_glm_5_3 leaves pool.providers.
    Return only names actually present in the ledger, never report a nonexistent item as migrated.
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
    """Migrate ledger keys from provider ID to quota-account identity (ProviderSpec.ledger_key).

    One account can have multiple protocol legs (Go's OpenAI and Anthropic legs), but upstream
    grants one quota. Separate ledgers show each leg only part of the usage, overestimating remaining quota
    and delaying admission closure until upstream rejects a request with 402 (see pool.py's module docstring).

    Stop the service first: concurrent writers could insert rows under old keys mid-migration, leaving a split ledger.
    """
    cfg = _load(args)
    db = Path(args.ledger).expanduser()
    if not db.exists():
        print(f"Ledger does not exist: {db}; nothing to migrate", file=sys.stderr)
        return 2

    with closing(Ledger(db, read_only=args.dry_run)) as ledger:
        now = time.time()
        mapping = ledger_key_migration(cfg, ledger.providers())
        if not mapping:
            print(f"{db}: {len(ledger.providers())} ledger keys already use quota-account identity; no migration needed")
            return 0

        # Check each destination identity, retaining its existing spend/reservations as well as the old legs being merged.
        before = {old: ledger.usage(old, 0.0, now, now) for old in mapping}
        targets = set(mapping.values())
        existing = {new: ledger.usage(new, 0.0, now, now) for new in targets}

        print(f"{db}: merging {len(mapping)} provider names into quota-account identities")
        for old, new in sorted(mapping.items()):
            print(f"  {old:<48} -> {new:<14} before migration {before[old]:.6g}")
        if args.dry_run:
            print("--dry-run: ledger unchanged")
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
            print(f"  {'OK' if ok else 'ERROR'} {new}: ledger {got:.6g} == "
                  f"existing identity {existing[new]:.6g} + sum of legs {'+'.join(f'{before[o]:.6g}' for o in olds)}")
        print(f"Changed {ch} charges rows / {rv} reservations rows; backup: {backup}")
        if bad:
            print(f"ERROR: {bad} quota-account identities do not reconcile; restore the backup above and stop using this ledger",
                  file=sys.stderr)
            return 1
        print("   Rollback: restore the code and copy that backup to the original path "
              "(do not reverse this command; merged usage cannot be separated back into its original legs)")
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
    """Read the CPA management API once and derive mirrored/effective sets per group, without creating a Gateway."""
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
    """Inspect CPA account mirroring and add/remove manual overlay entries.

    The gateway mirrors accounts automatically at runtime. This command compares the platform's
    account list with the gateway's effective list, and records explicit supplements in the manual overlay.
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
                print(f"Cannot read CPA: {exc}", file=sys.stderr)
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
        print(f"Manual overlay: {cfg.cpa_accounts_file or '(none)'}")
        for row in rows:
            print(f"\n[{row['group']}] discover={row['discover'] or '-'}")
            print(f"  Declared: {', '.join(row['declared']) or '(empty)'}")
            if args.live:
                print(f"  CPA mirror: {', '.join(row.get('discovered', [])) or '(empty)'}"
                      f"  status={row.get('status')}")
                print(f"  Effective: {', '.join(row.get('effective', [])) or '(empty)'}")
                if row.get("dropped"):
                    print(f"  Warning: deleted or disabled in CPA; manual entries removed: "
                          f"{', '.join(row['dropped'])}")
        return 0

    path = cfg.cpa_accounts_file
    if not path:
        print("CPA account management is not enabled (settings.cpa_accounts_file or cliproxy.discover)",
              file=sys.stderr)
        return 2
    group = args.group
    if not group or group not in groups:
        print(f"--group must name an existing group: {sorted(groups)}", file=sys.stderr)
        return 2
    spec = groups[group]
    try:
        overlay = load_manual(path)
    except CpaAccountsError as exc:
        print(f"Manual account file error: {exc}", file=sys.stderr)
        return 2
    mapping = dict(overlay.get(group, {}))

    if action == "add":
        filename = args.file
        if not filename:
            print("add requires --file <CPA-auth-filename>", file=sys.stderr)
            return 2
        prefix = args.prefix
        meta = None
        try:
            meta = read_auth_meta(_cpa_auth_dir(spec), filename)
        except CpaAccountsError as exc:
            print(f"Cannot read auth file: {exc}", file=sys.stderr)
            return 2
        if meta is None:
            print(f"Warning: {filename} is not in {_cpa_auth_dir(spec)}; "
                  "this manual entry has no effect unless it appears in CPA's list", file=sys.stderr)
        if prefix is None and meta is not None and meta.prefix:
            prefix = meta.prefix
        if prefix is None and spec.cliproxy.discover is not None \
                and spec.cliproxy.discover.provider.casefold() == "codex":
            prefix = derive_codex_prefix(filename)
        if not prefix:
            print("Cannot read prefix from the auth file; supply --prefix explicitly", file=sys.stderr)
            return 2
        declared = dict(spec.cliproxy.accounts)
        if prefix in declared and declared[prefix] != filename:
            print(f"prefix {prefix} already points to {declared[prefix]} in configuration", file=sys.stderr)
            return 2
        if filename in declared.values() and declared.get(prefix) != filename:
            print(f"{filename} is already assigned to another prefix in configuration", file=sys.stderr)
            return 2
        mapping[prefix] = filename
        overlay[group] = mapping
        try:
            save_manual(path, overlay)
        except OSError as exc:
            print(f"Cannot write manual account file: {exc}", file=sys.stderr)
            return 1
        print(f"Wrote {path}: {group} / {prefix} -> {filename}")
        print("Effective after the next gateway start or candidate promotion; running processes do not hot-reload YAML.")
        return 0

    if action == "remove":
        if args.prefix:
            if args.prefix not in mapping:
                print(f"{args.prefix} is not in the manual overlay (it may be declared in configuration; edit that instead)",
                      file=sys.stderr)
                return 2
            del mapping[args.prefix]
        elif args.file:
            matches = [p for p, f in mapping.items() if f == args.file]
            if not matches:
                print(f"{args.file} is not in the manual overlay", file=sys.stderr)
                return 2
            for prefix in matches:
                del mapping[prefix]
        else:
            print("remove requires --prefix or --file", file=sys.stderr)
            return 2
        if mapping:
            overlay[group] = mapping
        else:
            overlay.pop(group, None)
        try:
            save_manual(path, overlay)
        except OSError as exc:
            print(f"Cannot write manual account file: {exc}", file=sys.stderr)
            return 1
        print(f"Removed from {path}: manual accounts for {group}")
        print("Effective after restarting the gateway.")
        return 0

    print(f"Unknown action: {action}", file=sys.stderr)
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
            print("The dispatch declaration references an unknown execution target", file=sys.stderr)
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
            print("--allow-tool cannot be combined with --status", file=sys.stderr)
            return 2
        if cfg.external_sub is None:
            print("--allow-tool requires configured SeatMux; authorization arguments will not be ignored or other runtime permissions changed", file=sys.stderr)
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
        # Legacy configurations retain the original SeatMux entry; the unified pool selects it only after migration.
        if not seatmux_enabled(cfg):
            print("The SeatMux backend plugin is disabled; no task was executed or replayed", file=sys.stderr)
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
                f"Unknown Sub target: {args.model}; available: {sorted(cfg.execution_targets)}",
                file=sys.stderr,
            )
            return 2
        if allowed_tools and (target.agent != "agy" or target.gateway != "seatmux"):
            print("--allow-tool applies only to SeatMux/agy targets; other runtimes will not be launched by ignoring authorization arguments", file=sys.stderr)
            return 2
        if target.agent == "agy" and not seatmux_enabled(cfg):
            print("The SeatMux backend plugin is disabled; no task was executed or replayed", file=sys.stderr)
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
        print('Registering an enable/disable candidate requires --config; external SeatMux installations and credential directories are never guessed', file=sys.stderr)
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
                          'error': {'code': 'cancelled', 'message': 'Task input cancelled; nothing started or replayed'}}, ensure_ascii=False))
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
        print("--status/--login cannot be combined with session execution arguments", file=sys.stderr)
        return 2
    try:
        if args.list_targets:
            print(json.dumps({"targets": target_catalog(_load(args))}, ensure_ascii=False))
            return 0
        if args.target and args.model:
            raise ValueError("--target uses the model from the canonical catalog; --model cannot override it")
        if args.target and args.channel:
            raise ValueError("Choose only one of --target and --channel")
        if args.target:
            session = prepare_target_session(_load(args), args.target, args.cwd, args.gateway_url)
        elif args.channel:
            session = prepare_session(args.channel, args.cwd, args.model, args.gateway_url)
        else:
            cfg = _load(args)
            pool = cfg.model_pools.get("agentos-superior", ())
            if pool:
                if args.model:
                    raise ValueError("The default Super pool uses models from the canonical catalog; specify --channel explicitly to override a model")
                from .claude_bridge import bridge_enabled, bridges

                if bridge_enabled(cfg) and any(bridges(cfg, cfg.execution_targets[item]) for item in pool):
                    # Connect interactive main sessions to the same pool; do not exec only its first member and lose successors.
                    session = prepare_session("gateway", args.cwd, "agentos-superior", args.gateway_url)
                else:
                    session = prepare_target_session(cfg, pool[0], args.cwd, args.gateway_url)
            else:
                # Legacy HTTP-alias-only configuration remains usable but does not override a configured native first choice.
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
        switching = "The running gateway policy governs switching within the pool." if session.channel == "gateway" else "Channels are not switched automatically."
        print(f"Super channel: {session.channel}; process-local binding only, global configuration unchanged; {switching}",
              file=sys.stderr)
        replace_with_native(session, login=args.login, print_mode=args.print_mode,
                            prompt=args.prompt, resume=args.resume)
    except (ValueError, OSError) as exc:
        print(f"Super launch failed: {exc}", file=sys.stderr)
        return 2
    return 0


# --------------------------------------------------------------------------- main

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="orchestra", description="Native Harness execution, collaborative delegation, and an optional API gateway")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, *, need_cfg=True):
        if need_cfg:
            p.add_argument("--config", help="Explicit configuration; otherwise use the selected Orchestra instance's configuration")
        p.add_argument("--ledger", help="Explicit ledger; otherwise use the selected instance's ledger")

    p = sub.add_parser('task', help='One-shot native task without gateway configuration; retains client permissions and never replays automatically')
    p.add_argument('--channel', choices=['claude-native', 'claude-official', 'gemini-native'], required=True,
                   help='Explicitly select an existing native Claude/Gemini connection or official Claude connection; Codex Sub is not yet enabled')
    p.add_argument('--cwd', required=True, help='Specific project directory; HOME and the filesystem root are not allowed')
    p.add_argument('--model', help='Task model; native mode retains the client default when omitted, official mode uses the official entry default')
    p.add_argument('--timeout', type=float, default=600.0, help='Task timeout in seconds; default 600, maximum 3600')
    p.add_argument('--policy', help='Explicit execution-limit YAML; narrows limits without granting tool permissions')
    p.add_argument('--plan', action='store_true', help='Inspect the entry point and limits only; no task input, authentication queries, or client launch')
    p.set_defaults(func=cmd_task)

    p = sub.add_parser('targets', help='Read-only execution catalog; local wiring does not verify authentication, quota, or task success')
    p.add_argument('--config', help='Optional canonical configuration; omission discovers local native entry points without guessing production configuration')
    p.set_defaults(func=cmd_targets)

    p = sub.add_parser('policy', help='Inspect execution limits without granting permissions or executing model tasks')
    p.add_argument('--file', help='Optional execution-policy YAML; omission shows built-in limits and scope')
    p.set_defaults(func=cmd_policy)

    p = sub.add_parser('backends', help='Discover optional backends and register enable/disable candidates; never manage external services')
    p.add_argument('--config', help='Optional catalog configuration; discovery alone needs no configuration file')
    p.add_argument('--candidate', help='Candidate output path; omission uses the existing candidate producer')
    p.add_argument('--set-seatmux', choices=['enabled', 'disabled'], help='Save an enable/disable candidate only; do not publish or stop in-flight tasks')
    p.set_defaults(func=cmd_backend_catalog)

    p = sub.add_parser("super", help="Launch Super from the runtime Super pool's first member by default; never replay automatically across channels")
    p.add_argument("--channel", choices=["gateway", "claude-official", "codex-official", "claude-native", "codex-native", "codex-gateway", "gemini-native"], help="Explicit channel; omission consumes the canonical Super pool")
    p.add_argument("--config", help="Used for default selection or --target/--list-targets; omission reads the selected instance's configuration")
    p.add_argument("--target", help="Explicit Super target from canonical execution_targets")
    p.add_argument("--policy", help="Optional execution-limit YAML; does not change client permissions")
    p.add_argument("--cwd", default=str(Path.cwd()), help="Project directory for this native session")
    p.add_argument("--model", help="Gateway alias or official Claude model, interpreted according to the chosen channel")
    p.add_argument("--gateway-url", help="Explicit local endpoint; omission resolves the selected Orchestra instance's registered endpoint")
    actions = p.add_mutually_exclusive_group()
    actions.add_argument("--status", action="store_true", help="Read configuration/native authentication status without calling models")
    actions.add_argument("--login", action="store_true", help="Let the official client sign in without reading tokens")
    actions.add_argument("--list-channels", action="store_true", help="List connection types and authentication ownership without loading instance configuration")
    actions.add_argument("--list-targets", action="store_true", help="Read the canonical channel catalog without authentication or model tasks")
    p.add_argument("--print", dest="print_mode", action="store_true", help="Use native headless JSON output instead of an interactive terminal")
    p.add_argument("--prompt", help="Optional initial task; omission in headless mode preserves native stdin")
    p.add_argument("--resume", metavar="SESSION_ID", help="Explicitly resume a native session; never migrate context or accounts automatically")
    p.set_defaults(func=cmd_super)

    p = sub.add_parser(
        "sub",
        help="Unified Sub task: choose from execution_targets; Hydrogen uses SeatMux/agy, "
        "WK/CPA use the official Claude Code CLI's complete tool loop",
    )
    common(p)
    p.add_argument("--cwd", default=str(Path.cwd()), help="Specific project directory, not the entire HOME")
    p.add_argument("--model", default=None, help="Pin an execution_targets ID; omission makes a pre-launch selection from the complete Sub pool")
    p.add_argument("--timeout", type=float, default=600.0, help="Task timeout in seconds (default 600)")
    p.add_argument("--harness", choices=["claude-code", "codex", "gemini", "other"], help="Explicit host Harness; never inferred from a model name")
    p.add_argument("--host-channel", choices=["claude-official", "codex-official", "claude-native", "codex-native", "codex-gateway", "gemini-native", "gateway", "other"], help="Current host connection type")
    p.add_argument("--policy", help="Optional execution-limit YAML, checked before admission and delegation")
    p.add_argument("--dispatch-plan", action="store_true", help="Return the host-native/headless/SeatMux dispatch declaration without executing a task")
    p.add_argument("--gateway-url",
                   help="Use the selected Orchestra instance by default; isolated verification may specify a local endpoint explicitly")
    p.add_argument("--status", action="store_true", help="Read entry-point status without submitting a task")
    p.add_argument("--allow-tool", action="append", default=[], metavar="NAME",
                   help="Tool authorization for this SeatMux/agy task only, repeatable; '*' permits all native tools, and explicit values replace the configured policy")
    p.set_defaults(func=cmd_sub)

    p = sub.add_parser("check", help="Validate configuration without keys")
    common(p)
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("probe", help="Initial quota probe: send a minimal request per provider and read headers/error codes")
    common(p)
    p.add_argument("--provider", nargs="*", help="Probe only the specified providers")
    p.add_argument("--timeout", type=float, default=20.0)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("serve", help="Start the console and optional gateway module")
    common(p)
    p.add_argument('--policy', help='Execution-policy YAML for console plans; does not replace the standalone CLI --policy')
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=0, help="Listening port; allocated by the OS by default, never claims the retired gateway port")
    # For systemd socket activation, systemd owns the listening socket (orchestra.socket),
    # and the process inherits its fd. The port stays open during process restarts, with new connections queued
    # until the new process starts, avoiding connection-refused failures followed by empty-body 502 responses.
    p.add_argument("--fd", type=int, default=None,
                   help="Inherited listening fd; pass 3 for systemd socket activation")
    p.add_argument("--log-level", default="info")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("dashboard", help="Print a quota dashboard using only the local ledger")
    common(p)
    p.set_defaults(func=cmd_dashboard)

    p = sub.add_parser(
        "quota-refresh",
        help="Read official quota once and compare upstream percent with the local ledger",
    )
    common(p)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_quota_refresh)

    p = sub.add_parser("status", help="Offline lifecycle dashboard, reading only the local ledger")
    common(p)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("notify-test",
                       help="Notification liveness test: send a deliberate event through the real notifier list")
    common(p)
    p.add_argument("--level", default=WARNING, choices=["info", "notice", "warning", "critical"])
    p.add_argument("--message", default=None)
    p.add_argument("--provider", default=None)
    p.set_defaults(func=cmd_notify_test)

    p = sub.add_parser("import-accounts",
                       help="Merge accounts from a manually maintained register (GITHUB_ACCOUNTS.md) into the account-pool file")
    # No --config: this command touches two files only and does not know provider configuration.
    # Exposing that flag would imply the pool file is inferred, but its real path is in pool.accounts_file.
    p.add_argument("--md", default=DEFAULT_MD, help=f"Register path (default {DEFAULT_MD})")
    p.add_argument("--accounts", default=DEFAULT_ACCOUNTS,
                   help=f"Account-pool file (default {DEFAULT_ACCOUNTS})")
    p.add_argument("--dry-run", action="store_true", help="Calculate without writing")
    p.set_defaults(func=cmd_import_accounts)

    p = sub.add_parser("cpa-accounts",
                       help="Inspect CPA account mirroring and add/remove manual overlay accounts")
    common(p)
    p.add_argument("action", nargs="?", default="list",
                   choices=["list", "add", "remove"])
    p.add_argument("--group", help="cliproxy.group, required for add/remove")
    p.add_argument("--file", help="CPA auth filename, basename only")
    p.add_argument("--prefix", help="CPA routing prefix; read from the auth file when omitted")
    p.add_argument("--live", action="store_true",
                   help="Query the CPA management API during list, read-only")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_cpa_accounts)

    p = sub.add_parser("migrate-ledger",
                       help="Migrate ledger keys from provider ID to quota-account identity "
                            "(one ledger shared across an account's protocol legs)")
    common(p)
    p.add_argument("--dry-run", action="store_true", help="Print the mapping without changing the ledger")
    p.set_defaults(func=cmd_migrate_ledger)

    from .mock_upstream import FAIL_MODES

    p = sub.add_parser("mock", help="Start a local mock upstream without real keys")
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

    p = sub.add_parser("switch", help="Legacy gateway switch (new|old|status)")
    p.add_argument("target", nargs="?", default="status", choices=["new", "old", "status", "rollback"])
    p.set_defaults(func=lambda a: (print("Legacy gateway switching is retired; use orchestra on / url / super.", file=sys.stderr) or 2))
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
