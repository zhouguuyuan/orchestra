# Contributing to Orchestra

Help developers delegate bounded work with clear execution policies and truthful results. A focused configuration example, native-event fixture, or reproducible failure case is a useful place to start.

## Discuss the outcome

Report bugs with OS, Python and native CLI versions, a minimal sanitized configuration, reproduction steps, and the actual error. Remove credentials, account identifiers, private prompts, and ledger data. For routing or permission changes, explain which decision changes and which existing boundary must remain intact.

The [community guide](docs/community.md) contains suggested starting points, not assigned issues or promised releases. Discuss substantial backend or policy changes before building them.

## Local setup

Requires Python 3.10+, stable Rust with Cargo, a C linker and [uv](https://docs.astral.sh/uv/):

```bash
git clone https://github.com/zhouguuyuan/orchestra.git
cd orchestra
uv venv .venv
uv pip install --python .venv/bin/python -e '.[dev]'
.venv/bin/orchestra --help
```

Only console development requires the repository's Node dependencies. Managed service deployment additionally requires Linux user-level systemd; unit tests should not modify a running instance.

## Verify a bounded change

Choose relevant tests, at most three files per batch:

```bash
.venv/bin/python -m pytest -o addopts= -q tests/test_service_commands.py tests/test_super_session.py tests/test_model_management.py
```

For console work, use the committed lockfile:

```bash
npm ci --ignore-scripts --no-audit --no-fund
node --test tests/test_channel_console.mjs
```

Fixtures and synthetic APIs demonstrate local contracts, not live account or model success. Do not call real models, publish runtime configuration, alter client settings, or restart a user's service as part of an ordinary unit test. Live verification requires an explicitly authorized target and budget.

For changes to Claude Code request classification or native concurrency, also exercise the real installed CLI against the local synthetic backend:

```bash
.venv/bin/python scripts/verify_btw.py
.venv/bin/python scripts/verify_compaction.py
```

This probe binds its own loopback port, lets the official frontend execute `Read` on a generated fixture, and verifies that `/btw` answers while the main tool continuation is still running. It then checks that the main request finishes and its native session is removed. It does not contact a real model, change stored client settings, or restart the deployed service. Existing native hooks and permissions remain in effect. The printed private artifact directory contains the result and frontend logs; review and sanitize those logs before sharing. A missing CLI, hook denial, protocol error, or timeout is a failed probe, not a skipped acceptance. Use this alongside the synthetic regressions: a hand-written fixture alone does not establish compatibility with a new client version.

## Preserve the execution boundary

- Native clients own authentication, hooks, approvals, and sandbox policy.
- Requested model IDs are not proof of the served model.
- Unknown, stale, failed, and exhausted quota states remain distinct.
- Started work must not be silently replayed through another account or paid target.
- Instance configuration is published through the established candidate workflow, not hand-written into a live installation.

See [local deployment](docs/local-entry.md), [resource admission](docs/resource-admission.md), and [Sub permissions](docs/sub-permissions.md).

## Submit a focused pull request

Describe the user outcome, the changed contract, the exact tests and results, and any unverified live behavior. Include regression coverage when behavior changes. Project documentation is maintained in English: keep the [overview](README.md) current and maintain detailed configuration and migration instructions in the [usage guide](docs/usage.md). `README.zh-CN.md` and `docs/usage.zh-CN.md` are compatibility pointers only. Keep generated credentials, real ledgers, and private configurations out of commits.

Contributions use the [MIT license](LICENSE); preserve [third-party notices](THIRD_PARTY_NOTICES.md).
