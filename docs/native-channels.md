# Native connections and execution policy

Orchestra coordinates execution, collaboration and resources. HTTP Gateway, SeatMux and PraxisMesh are independent optional integrations. Native clients retain authentication, rules, tool loops and permissions.

## Start with native clients

```bash
orchestra super --channel claude-native --cwd /path/to/project
orchestra super --channel codex-native --cwd /path/to/project
orchestra super --channel gemini-native --cwd /path/to/project
```

These commands hand off to local native clients, preserving their connection, authentication, permissions and project configuration. Omit the model to retain the native default. Connections may use official or third-party services; `--status` reports configuration, not verified authentication or model execution.

The existing default remains `gateway`; CPA/API routing is unchanged. Native Codex uses Responses. `codex-gateway` connects through local `/v1/responses` to configured API upstreams; official Codex subscriptions cannot masquerade as HTTP providers. `codex-native` preserves user configuration without proving Orchestra proxies that connection.

The `/channels#launcher` console selects native entries or running targets and generates project-specific terminal commands. `orchestra targets` works without configuration; `targets --config PATH` and read-only `/v1/execution-targets` share one catalog producer. Discovery proves neither authentication, quota nor tool permissions. See [Execution catalog](execution-catalog.md).

[Standalone native tasks](native-tasks.md) also need no gateway YAML. `orchestra task --channel claude-native --cwd /path/to/project` reads stdin and preserves native model defaults; `--plan` inspects only the entry. Choose `claude-official` explicitly for official tasks. Codex Sub remains unavailable.

Gemini CLI supports `task --channel gemini-native`, canonical Sub and pure-native console candidates. It retains native authentication/permissions without a browser-auth proxy. Actual Gemini client/model execution remains unverified; see [Gemini CLI support matrix](gemini-native.md).

## Official Claude Code and Codex

```bash
orchestra super --channel claude-official --login --cwd /path/to/project
orchestra super --channel claude-official --status --cwd /path/to/project
orchestra super --channel codex-official --login --cwd /path/to/project
orchestra super --channel codex-official --status --cwd /path/to/project
orchestra super --channel codex-official --cwd /path/to/project
```

- Claude uses unchanged `claude auth login --claudeai`. The browser console relays the official callback code to a native PTY without saving input.
- Codex CLI uses `codex login --device-auth`; the console also supports official app-server browser/device authorization. Enter device codes only on official pages. Orchestra receives no passwords, API keys or external access tokens.
- Official clients own credential storage/refresh. Orchestra neither reads/copies authentication files, implements another OAuth flow nor proxies subscription tokens as a generic API.
- Official mode overrides provider, endpoint and authentication type only for the current subprocess. It preserves HOME, CODEX_HOME, CLAUDECODE, proxies, native permissions, hooks, rules and managed policies. No ignore-rules, ignore-user-config or permission-bypass arguments are added. Organization policies may deny connections.
- Codex app-server account reads explicitly set `refreshToken=false`. Only whether authentication is native ChatGPT is exposed, not email, account ID, plan or raw errors. After a successful login notification, account state is reread; notifications, exit codes and silence are insufficient.
- Login is user initiated. Opening a page does not log in, refresh accounts, submit tasks or consume model quota. Cancellation/timeout/service shutdown reclaims only invocation-owned process groups, never existing clients.
- App-server managed authentication supports local open-source integration, not a hosted commercial authentication service. Browser APIs require loopback, same-origin Origin and JSON, without direct public exposure.

Authentication success proves authentication state only, not later network destination, actual model, quota or task completion.

## Model pools within one main session

After explicit approval enables `settings.native_claude_bridge: true`, the official Claude CLI can act as an internal backend for the current Messages session. SSE remains incremental, MCP tools return to the original frontend, and explicit rate limits allow later pool members only before output from that model turn. This uses native execution rather than extracted subscription tokens or another user-operated terminal. The bridge is disabled by default. See [Main-session model pools](main-session-pool.md) for integration, rollback and acceptance scope.

## Shared targets and collaboration

`execution_targets` retains the five-field contract `agent/gateway/model/account/provider`. Codex examples are in `config/providers.codex.example.yaml`: CLI type `codex`, account `configured/codex`, `provider: null`.

```bash
orchestra super --config config/providers.codex.example.yaml --list-targets
orchestra super --config config/providers.codex.example.yaml --target codex-personal --cwd /path/to/project
orchestra sub --config /path/to/providers.yaml --harness claude-code \
  --host-channel claude-official --dispatch-plan
```

Native Claude targets declare `native_session/native_task`. When the same harness explicitly declares the same connection, plans prefer host Agent/teammate tools, which the host must actually supply and invoke. Plans return `executed=false` and `host_capability_verified=false`. Standalone CLI tasks record `execution_method=headless_cli`; SeatMux retains its ACP contract.

During original implementation, native `write_file` permission denied the Codex Sub result-parser subtask. The user chose to preserve that block without expanding permissions or replaying it. Codex targets therefore declare `native_session` only and cannot join Sub pools. Direct task execution returns `executor_unavailable` without launch/model substitution. Super `--print` may forward Codex JSONL unchanged, but this is not an accepted Orchestra Sub receipt.

Dispatch preferences alter current selection order only, never canonical configuration. HTTP successors still require the running gateway’s actual pool identity. Permission denial, started execution or unknown launch state forbid cross-channel/account/model replay. Missing actual model/account remain unknown/null.

## Codex through an API gateway

```bash
orchestra serve --config config/providers.responses.example.yaml
# In another project terminal, first configure actual API credentials,
# upstream models and spending policy.
orchestra super --channel codex-gateway --cwd /path/to/project
orchestra super --config config/providers.responses.example.yaml --target codex-api --cwd /path/to/project
```

- `adapter: responses` declares a native Responses upstream. Multiprotocol providers may add `protocols.responses: https://YOUR_HOST`, sharing account, quota and routing. Base URLs omit `/v1`; adapters append `/v1/responses`.
- `codex-gateway` binds only to explicit credential-free local HTTP(S). It selects a separate Responses provider for this Codex process without changing global configuration, native rules or permissions. The gateway owns upstream API keys; this provider requires no native OpenAI login and consumes no ChatGPT subscription authentication.
- Requests must explicitly set `store:false` and supply complete `input` history. Server-side `previous_response_id`, `conversation`, background tasks, retrieval, WebSocket and compact endpoints are unsupported. Persistence requests are never silently rewritten as stateless. Use `codex-native` for direct access to services offering those capabilities.
- Function calls/results, encrypted reasoning, images and vendor extensions preserve their original shapes. Response SSE bytes pass through without implicit Chat Completions/Messages conversion, even with `translate:true`. Only explicitly native Responses upstreams receive them.
- SSE requires a shape-valid terminal `response.completed` or `response.incomplete`. Incomplete results reach clients unchanged, without claiming task completion. Failure events, malformed JSON, missing terminals and post-terminal content remain failures. Failures inside HTTP 200 do not count as success or trigger replay. Providers never switch after streaming starts.
- Existing ledgers account for usage, subtracting cached input from total input before counting it separately. Missing/invalid usage remains unknown, never zero-filled. Post-start errors still settle observed usage. API spending gates remain authoritative; selecting Codex does not enable paid fallback.
- The console’s existing-gateway entry can register Codex Super candidates from API models. Running/candidate catalogs declare `responses/native_session`, without Codex Sub. Saving does not publish or authenticate.

Historical local verification with Codex 0.162.1, temporary HOME/CODEX_HOME, an unusable proxy and no API key accepted the provider override. `account/read` returned account=null and requiresOpenaiAuth=false. No model request was sent; actual upstream eligibility, all Codex features and real task acceptance remain unverified.

## Validate execution limits before dispatch

```bash
orchestra policy --file config/execution-policy.example.yaml
orchestra super --channel claude-official --policy config/execution-policy.example.yaml --cwd /path/to/project
orchestra sub --config /path/to/providers.yaml --policy config/execution-policy.example.yaml --cwd /path/to/project
```

Base policy constrains `allowed_channels`, `allowed_methods`, `max_task_seconds` and `prefer_same_harness`. Version 0.1.6 adds optional local concurrency, available-memory and load admission, disabled by default; see [Local resource admission](resource-admission.md). Policies accept no tool grants, wildcards, dynamic code or provider credentials. CLI checks precede authentication/admission/task launch. Excluded pool targets receive explicit `policy_denied` selection records, never false exhaustion claims.

Existing channels remain unchanged by default. Sub retains its 3600-second maximum; explicit policies can narrow it without modifying user-global settings. Timeouts apply to Orchestra-managed Sub processes; interactive Super execs the native client without promising forced session closure. Host bypass paths are outside this policy’s complete coverage.

`serve --policy PATH` loads console planning policy. Independent CLIs must explicitly choose their own `--policy PATH`. The console identifies this scope rather than claiming the file governs whole business tasks inside HTTP model proxying.

## Optional SeatMux backend

```bash
orchestra backends
orchestra backends --config /path/to/providers.yaml
orchestra backends --config /path/to/providers.yaml --candidate /path/to/candidate.yaml --set-seatmux disabled
```

Discovery starts no external services and queries no real accounts. Official/direct and HTTP Gateway modes work without SeatMux. Registration uses existing `external_sub` with an explicitly supplied independent executable, state directory, model and timeout. It reuses ACP execution without vendoring source or rebuilding accounts/permissions. The adapter targets existing agy integration, not every arbitrary ACP client.

Candidate enablement:

```yaml
backend_plugins:
  seatmux:
    enabled: false
```

CLI/console share `ModelCandidateStore` locks, revisions and isolated validation. They save candidates only, without publishing, restarting or changing runtime configuration. Enabling requires existing `external_sub`; credentials are never guessed and SeatMux is not installed. Older configurations retain existing wiring. Runtime disablement blocks new SeatMux dispatch and permits eligible successors, without cancelling in-flight tasks or stopping independent SeatMux services.

Authentication, account selection, quota snapshots, native events and terminal states consume SeatMux’s existing contract. Installation discovery is not health, and process completion is not task success. `run_target` is an internal executor; managed entry points enforce configuration/policy. Direct internal calls are not an unbypassable OS sandbox.

## Optional PraxisMesh integration

`orchestra.praxismesh_plugin` and its independent manifest/deployment descriptor own the platform adapter; see [PraxisMesh](praxismesh.md). Platform installation is unnecessary for native authentication/direct execution/dispatch. Plugin installation, enablement, runtime permissions and task execution are separate actions. Tasks consume actual terminal states and deliverables; neither gateway startup nor model-turn completion proves acceptance. The same canonical producer owns targets/capabilities; the platform keeps no second authentication/model catalog.

## References and verification scope

Reuse selected native interfaces:

- [Official Codex app-server](https://learn.chatgpt.com/docs/app-server): stdio `initialize`, `account/read`, `account/login/start` and `account/login/cancel`, managed ChatGPT mode only, without external-token APIs.
- [Codex authentication](https://learn.chatgpt.com/docs/auth): browser/device and API-key modes have different permission/billing ownership.
- [Codex noninteractive mode](https://learn.chatgpt.com/docs/non-interactive-mode) and [event source](https://github.com/openai/codex/blob/main/codex-rs/exec/src/exec_events.rs): events omit actual model/account, which remain unknown.
- [Codex provider source](https://github.com/openai/codex/blob/main/codex-rs/model-provider-info/src/lib.rs): native OpenAI/ChatGPT authentication differs from custom providers.
- [Claude Code native subagents](https://code.claude.com/docs/en/sub-agents) and [authentication boundaries](https://code.claude.com/docs/en/legal-and-compliance): retain native permissions/authentication rather than forcing subscriptions into generic gateways.

Historical Codex 0.162.1 verification also accepted official connection overrides under isolated HOME/CODEX_HOME, an unusable proxy and no real credentials; `account/read` reported signed out with requiresOpenaiAuth=true. Synthetic clients, PTYs, app-server, candidate APIs and browsers do not establish actual subscription login, model inference, production publication or compatibility with every client version.
