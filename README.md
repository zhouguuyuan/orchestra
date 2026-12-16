# ![Orchestra](docs/images/wordmark.svg)

**Bring your agent sessions, delegation, and resource policies into concert.**

An execution and routing workspace for native AI clients, with configurable Super/Sub pools and an optional local API gateway.

[![CI](https://github.com/zhouguuyuan/orchestra/actions/workflows/ci.yml/badge.svg)](https://github.com/zhouguuyuan/orchestra/actions/workflows/ci.yml)
[![MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

[Quick start](#quick-start) · [Delegate a task](#delegate-a-task) · [Deployment](docs/local-entry.md) · [Usage guide](docs/usage.md) · [Contributing](CONTRIBUTING.md)

Orchestra helps developers run a primary agent session and delegate bounded work through an explicitly configured set of execution targets. Native clients keep their authentication and permission systems; Orchestra owns its instance configuration, routing policies, and local ledger.

## Why Orchestra?

- **One place to describe execution.** Define targets and ordered Super/Sub pools instead of duplicating provider selection in every script.
- **Native sessions and API targets, clearly separated.** Select an official CLI channel directly, or configure an API-backed target where appropriate.
- **Inspect before you run.** Read-only status, dispatch plans, and a local channel console help distinguish configured, authenticated, and actually executed states.
- **Publish configuration deliberately.** Edit a candidate, validate it, and publish with private rollback backups and concurrency checks.
- **Connect complementary tools.** Optional [CliWeave backends](docs/cliweave-bridge.md), [SeatMux](docs/seatmux-plugin.md), and [PraxisMesh](docs/praxismesh.md) integrations retain their own deployment and authorization boundaries.

## Console preview

Each pool lists its targets in dispatch order, starting at 01. Select a target to highlight where it appears in both pools. Switch between **Running** and **Candidate** to compare Super and Sub priorities without publishing changes. The quota table adds a meter for fresh official percentages.

![Running Super and Sub pools with ordered targets and a separate candidate preview](docs/images/console.png)

*Preview with synthetic data. [View the light theme](docs/images/console-alternate.png) · [Mobile layout](docs/images/console-mobile.png)*

<details>
<summary>Terminal lettering</summary>

Run `orchestra --help` in a wide UTF-8 terminal to see the wordmark. Redirected help stays plain.

```text
  ┌─●───────○──┐   O R C H E S T R A
  ├───○───●────┤   execution routing
  └─○───────●──┘
```

</details>

## Quick start

**Rust is required for incremental SSE splitting.** A compatible wheel includes the [native extension](native/README.md). To build from source, put stable [Rust and Cargo](https://rustup.rs/) and a C linker on `PATH` before installing. There is no separate kernel install or Python fallback.

Requires **Python 3.10+ and [uv](https://docs.astral.sh/uv/)**. The managed local service currently requires **Linux with user-level systemd**. Install official CLIs separately for native execution.

```bash
git clone https://github.com/zhouguuyuan/orchestra.git
cd orchestra
uv tool install .
orchestra deploy --mode service-only
orchestra doctor
orchestra url
```

Open the printed URL followed by **`/channels`**. The service-only path starts the console without wiring a coding client to it.

1. Register the execution targets you intend to use.
2. Create your Super/Sub pools and review their order and resource policies.
3. Follow the console's deployment instructions to publish the candidate configuration. Enable an optional native bridge only when needed.

The first empty console does not mean an account or model is ready to run. `doctor` checks deployment state without calling a model. The instance registry supplies the actual URL; no fixed port is assumed.

For desktop client wiring, `orchestra deploy --mode local` merges connection fields into the selected client settings, preserving unrelated preferences and saving a private backup. Read the [local deployment guide](docs/local-entry.md) before choosing this mode or upgrading a running instance.

## Delegate a task

After configuring an authorized Sub pool, inspect its dispatch plan:

```bash
orchestra sub --cwd /path/to/project --dispatch-plan
```

To execute, provide a concrete task and an explicit file boundary:

```bash
orchestra sub --cwd /path/to/project <<'TASK'
Improve the setup example in docs/getting-started.md.
Only edit that file. Check its commands against the current CLI help.
Return the changed path and the checks you actually ran.
TASK
```

Replace the project and document paths with real ones. Execution can consume native allowance or incur API charges according to the configured target. A plan is not task acceptance; inspect the actual result, errors, and artifacts.

For the primary session:

```bash
orchestra super --cwd /path/to/project --status
orchestra super --cwd /path/to/project
```

Pool behavior depends on the enabled bridge and target type. See the [main-session pool guide](docs/main-session-pool.md) rather than treating every target as an HTTP model.

## How the pieces fit

```text
Primary session (Super) ── Bounded task ── Sub pool
            │                                 │
            └──── Execution policy + routing ─┘
                              │
                   Native CLI or API target
                              │
                  Result + usage/error evidence
```

Each instance owns its registry, configuration, candidate, ledger, and backups. The console edits a candidate; `orchestra publish` validates and applies it. Active native sessions block unsafe restarts. External CPA, SeatMux, and official-client services remain separately managed.

| Explore | Documentation |
| --- | --- |
| Install, upgrade, recover, or roll back | [Local entry](docs/local-entry.md) |
| Understand targets and channels | [Execution catalog](docs/execution-catalog.md) · [Native channels](docs/native-channels.md) |
| Bound resource use and concurrency | [Resource admission](docs/resource-admission.md) · [Native concurrency](docs/native-concurrency.md) |
| Understand dispatch permissions | [Sub permissions](docs/sub-permissions.md) |
| Inspect failure and fallback behavior | [Failover state machine](docs/failover-state-machine.md) |
| Publish configuration and read quota semantics | [Usage guide](docs/usage.md) |

## Trust and verification

Official clients retain their login, hooks, sandbox, and approval systems. Native subscription credentials are not converted into HTTP-provider credentials. Existing vendor terms and spending approvals continue to apply.

Quota displays distinguish official readings, local estimates, stale data, and unavailable values. Configuration validity, authentication, HTTP health, and task completion are separate facts. Model IDs identify requests unless the backend supplies evidence of the served model.

The [usage guide](docs/usage.md) covers configuration publication, ledger migration, and historical migration notes. Archived scripts are historical references, not current release gates.

## Contribute

Help with a reproducible execution case, a clearer configuration example, or a synthetic native-event fixture. [Contributing](CONTRIBUTING.md) gives a local setup and targeted checks; the [community guide](docs/community.md) lists small starting points. [Open an issue](https://github.com/zhouguuyuan/orchestra/issues/new/choose) with sanitized versions, steps, and actual errors. Never include provider configuration secrets or private ledgers.

## License

[MIT](LICENSE). Third-party components retain their licenses; see [third-party notices](THIRD_PARTY_NOTICES.md).
