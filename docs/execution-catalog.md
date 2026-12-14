# Execution Catalog and Launcher

Orchestra 0.1.3 adds a read-only execution catalog from a single source. The console, the CLI and the optional platform integration derive their choices from the runtime configuration, and no second source of truth for models, accounts or availability is maintained.

## Standalone Use

```bash
# No gateway configuration needed: only discovers native clients on PATH, without starting them.
orchestra targets
# Use an explicitly specified canonical configuration; do not guess at an existing production instance.
orchestra targets --config /path/to/providers.yaml
```

The console started with `orchestra serve --config /path/to/providers.yaml --port 8013` provides a "Launcher" at `/channels#launcher`:

1. Choose a Super native session or a Sub one-shot task.
2. Choose a native channel, a published target or the full Sub pool. Codex Sub and disabled backends cannot be selected, and the reason is shown.
3. Fill in the project directory; when choosing a canonical target, also fill in **the configuration file path actually used by that running instance**.
4. Copy the command and run it in the project terminal. Sub reads the task from standard input; the command does not fill in the business task or grant tool permissions.

No YAML is needed when reusing the native configuration. Gateway commands use the actual origin of the current console and do not silently point at the old production `8000`. After a configuration candidate is saved it does not become an executable target ahead of time; it must take effect through the existing release process. The page does not start a local shell from the browser, and does not log in automatically, call models or store commands/paths.

## HTTP Contract

`GET /v1/execution-targets` returns `Cache-Control: no-store` and does not support POST. The endpoint follows the deployment boundary of the existing local service and adds no account authentication system; do not expose the local console directly to the public internet.

```json
{
  "schema": "orchestra.execution-targets.v1",
  "source": "running",
  "executed": false,
  "availability_scope": "local_prerequisites_only",
  "targets": [{
    "id": "claude-personal",
    "agent": "claude_code",
    "model": "claude-opus-5-5",
    "channel": "claude-official",
    "capabilities": ["native_session", "native_task"],
    "task_supported": true,
    "available": true,
    "reason_code": null,
    "reason": null,
    "execution_method": "headless_cli",
    "super_supported": true,
    "pool_memberships": ["agentos-subordinate"],
    "authentication_verified": false,
    "generation_verified": false,
    "served_model": null,
    "selected_account": null
  }],
  "default_pool": {
    "id": "agentos-subordinate",
    "selection": null,
    "targets": ["claude-personal"],
    "available": true
  },
  "channels": []
}
```

The example omits the actual contents of `channels`: at runtime 0.1.5 lists seven Super channels (including `gemini-native`), and each has `id/transport/authentication/description/cli_available/authentication_verified/generation_verified`. 0.1.4 added `native_task_supported`, and 0.1.5 extends it so that Claude native, Claude official and Gemini native support the config-free `task`; when absent it is treated as unsupported and does not change the task capability of existing canonical targets. The CLI and HTTP use the same producer. For HTTP, `source=running` means the non-hot-reloadable configuration held by the current service; when the CLI explicitly loads a file, `source=configuration`, which does not claim the file has been published to the service. When the CLI is given no configuration, `source=unconfigured`, `targets=[]`, `default_pool=null`, and local channel discovery is still returned.

- `id` is the canonical execution target ID and is **not** the model name; `model` is only the requested configuration. The endpoint does not output account references, authentication information, URLs, executable/configuration paths or vendor-private extensions.
- `task_supported` means Orchestra has wired up a task executor for that type. An HTTP Claude target can still run through the native Claude CLI tool loop even if its capability is `messages`; do not judge by `native_task` alone.
- `available` only checks the local executable and the SeatMux backend configuration and enablement. It does **not** check account files, login, quota, network, upstream enablement, native permissions, execution policy, model entitlement or artifacts, and it does not start or initialize ACP or the official CLI. It does not equal health, admission or task success.
- `super_supported` only means Super session handoff is supported. Its local client discovery result is in `channels[].cli_available` and does not reuse `available`, which is specific to Sub.
- Codex has `task_supported=false`, `available=false`, `reason_code=executor_unavailable`, and can still have `super_supported=true`; the existing Sub permission blocking is unchanged.
- A SeatMux backend that is unconfigured, disabled or whose executable was not found is reported as `backend_unconfigured`, `backend_plugin_disabled` and `cli_unavailable` respectively; a missing Claude/Gemini CLI is `cli_unavailable`. The reason is not quota exhaustion.
- `default_pool=null` means no canonical Sub pool is configured. When a pool exists, its full order and members are kept and are not edited or removed because something is found unavailable. Its `available` means at least one member meets the local prerequisites, and `selection=null` means the CLI is called without `--model`; a pool name must not be passed in place of a target ID.
- All verification flags are false, and the actual served model and account are null. Unknowns cannot be inferred from the model name, configuration or client installation.

## Connecting Platform Consumption to Real Execution

The platform should read the URL of **that deployed plugin's own service**; the catalog service and the CLI's `--config/--gateway-url` must be bound to the same instance. Project only fixed public fields, limit HTTP time and size, and reject redirects; an old service's 404, an unknown schema, a timeout or missing fields should raise a clear error and must not fall back to reading candidates, credentials or the production configuration. The user may be required to explicitly choose a single target with `task_supported && available`; whether to expose the default pool in the UI is up to the platform.

```bash
# Explicit single target; no lookup by raw model name, no replay across targets.
orchestra sub --config /path/to/providers.yaml --model claude-personal \
  --cwd /path/to/project --gateway-url http://127.0.0.1:8013
# Without --model: keeps the existing pre-start selection of the full canonical pool.
orchestra sub --config /path/to/providers.yaml \
  --cwd /path/to/project --gateway-url http://127.0.0.1:8013
```

A standalone CLI policy must be given explicitly with `--policy PATH`; a service-planned policy does not automatically become another CLI's policy. The launcher form can take an optional policy file and generates the exactly quoted `--policy=PATH`; local resource limits are requested only when task/sub actually executes, see [Resource Admission](resource-admission.md). A specified target still goes through input, policy, backend switch and native executor checks. The catalog is not an authorization ticket, and the CLI cannot skip checks based solely on `available` in the catalog. When a task has started, its start state is unknown or permission is denied, it is not replayed; accounts, execution permission and the actual terminal state are the responsibility of the native runtime.

## Research, Acceptance and Rollback

The existing canonical configuration and existing executors are adopted, instead of building another model registry or ACP client. The reference is the distinction in [ACP official capability negotiation](https://agentclientprotocol.com/protocol/v2/initialization) that "declared capability is not the same as initialized/authenticated", and the model selection implementation of the [official Claude ACP reference implementation](https://github.com/agentclientprotocol/claude-agent-acp/blob/b8df8e0e5460fd782214f4dde488f7476c80c454/src/acp-agent.ts). This catalog is Orchestra's own HTTP projection; it does not claim to be the ACP protocol and does not upgrade the existing SeatMux protocol. The behavior of a third-party client that silently keeps the default model after a model switch fails is not adopted.

```bash
python -m pytest tests/test_execution_catalog.py tests/test_official_channels.py tests/test_sub_executor.py -q
node --test tests/test_channel_console.mjs
```

The tests use synthetic clients/configurations and do not call real models. The browser tests cover the exact target ID, native config-free use, shell quotes/spaces/command-substitution characters, old-service failure, candidates not taking effect early, disabled targets and the mobile layout. Rolling back to an old release changes no configuration or ledger; an old service without the new endpoint reports an explicit error, and the original `super/sub` CLI can still be used. Upgrading the platform index and upgrading a user instance remain different operations, and accounts or data are not migrated automatically.
