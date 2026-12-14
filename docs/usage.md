# Orchestra usage guide

[Project home](../README.md) · [Contributing](../CONTRIBUTING.md)

This reference covers detailed operations, compatibility, and verification. For a first run, start with the project home. Run the commands below from the source root or an environment with the CLI installed.

## Configuration candidates and publication

Instance-owned data layout:

```text
orchestra/
  service.json
  providers.yaml
  providers.candidate.yaml
  ledger.sqlite3
  .cpa-affinity.sqlite3
  backups/
```

The console only saves `providers.candidate.yaml` next to the running configuration and uses a revision/CAS check so it never overwrites a concurrent edit. After reviewing the candidate diff, publish it from a terminal:

```bash
orchestra publish
```

Publishing reuses the configuration loader for validation, saves a private rollback copy, atomically replaces the running configuration, and restarts only the selected owned instance. A failure keeps its evidence; publishing never replays model tasks, refreshes accounts, or starts CPA. It refuses to publish to a legacy configuration outside the instance root. Run the relevant tests before changing configuration; the publish command is not a substitute for code tests.

A ledger migration must first stop writes and use SQLite backup, so data already committed in the WAL is included, while preserving provider controls, reservations, and CPA affinity. A stopped instance can then be rebound explicitly, keeping its original unit and port:

```bash
orchestra off
# Use SQLite backup to migrate the old ledger into the instance directory; back up and validate the effective configuration
orchestra configure --config /absolute/orchestra/providers.yaml \
  --ledger /absolute/orchestra/ledger.sqlite3
orchestra on
```

`configure` does not copy credentials or implicitly create a new ledger; a running instance or unit drift is rejected. For configuration and code rollback, consumer wiring, and local migration, see [Local entry](local-entry.md).

## What quota values mean

- `official_api`: an official reading supplied by the upstream.
- `local_ledger`: a local estimate, clearly labeled and never presented as official data.
- `official_unavailable`: unknown; it is never displayed as full even when the internal default is 100.
- Stale readings keep a "stale" label and their age; an unknown reset time never produces a fabricated time.
- Native targets such as Claude Pro that have no supported balance source show "Remaining quota unavailable" instead of borrowing another HTTP provider's quota.

Refreshing the quota view only GETs state already known locally; it never triggers an upstream refresh, login, or inference.

## Verification

Run only one heavy batch at a time, with no more than three Python test files per batch:

```bash
python -m pytest -o addopts= -q tests/test_service_commands.py tests/test_super_session.py tests/test_model_management.py
npm ci --ignore-scripts --no-audit --no-fund
node --test tests/test_channel_console.mjs
```

Browser regression tests use a synthetic API and never access real accounts or models. They cover unknown quota, stale readings, local estimates, failure retry, the dark mobile layout, and existing login/candidate actions.

## Retired legacy gateway

Running from the old directory, guessing fixed ports, old/new switching, overwrite-style migration of the old ledger, and the old `staging/stage.sh` release entry point are no longer used. `gw.sh` only forwards to the installed Orchestra; retired commands fail explicitly and never restore the old service.

The [legacy gateway notes](archive/legacy-gateway.md), [legacy staging protocol](archive/legacy-staging.md), and archived scripts serve only as offline evidence and historical regression references. **They are not the current architecture, an operational entry point, or a release gate.** Account-owned CPA, SeatMux, and native CLIs are independent upstreams and are not removed because the legacy gateway was retired.

The console research referenced how [CC Switch](https://github.com/farion1231/cc-switch) and [CLI Proxy API Management Center](https://github.com/josephcy95/Cli-Proxy-API-Management-Center) organize quota sources, resets, and management information; it does not copy their branding or authentication handling.
