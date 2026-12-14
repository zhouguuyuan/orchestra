# Gemini CLI and Native Wiring Matrix

Orchestra 0.1.5 adds a standalone Gemini CLI Harness: native Super, config-free one-shot tasks, canonical targets/Sub pool, a candidate catalog and the console. It is not an alias of SeatMux/agy, does not use the latter's accounts, and is not a way to replay the Codex Sub development task that was previously rejected.

## Direct Use

First install the trusted official Gemini CLI independently, and make sure `gemini` is on the PATH of the process that starts Orchestra; choose authentication and an available model through the client's own flow. Orchestra does not install the client or log in automatically, does not read or copy its authentication files, and does not rebuild OAuth.

```bash
orchestra targets
orchestra super --channel gemini-native --cwd /path/to/project
orchestra super --channel gemini-native --cwd /path/to/project --print --prompt 'Explain the test entry point without modifying files'
orchestra task --channel gemini-native --cwd /path/to/project --plan
orchestra task --channel gemini-native --cwd /path/to/project <<'TASK'
Explain the project within the current native permission scope; stop when something is denied and do not work around it with another tool.
TASK
```

When no model is specified, the native default is kept; when specified, `--model` is a model identifier, not a target ID. Super uses `--prompt-interactive` to hand over the initial interactive message and `--output-format json` to hand over headless output; an explicit `--resume SESSION_ID` or `latest` is handed to the native client, and sessions are not migrated automatically. The task body goes through stdin and does not enter the argv of a headless task.

The native connection may be OAuth, API or an organization configuration; Orchestra does not infer the authentication type, the actual model or the account from installation or configuration. No `--login`/browser OAuth API has been added for Gemini, and trying that argument is explicitly rejected; the user should complete authentication in the native CLI's login interface. The environment, permissions, hooks, managed policies and nesting protection are kept as they are, and no `--yolo`, `--approval-mode`, ignore-config or permission-bypass arguments are appended. Gemini's session history follows the client's behavior; this adapter does not claim to have turned off its persistence.

## Canonical Targets and Candidates

`config/providers.gemini.example.yaml` shows a pure native configuration with no HTTP provider; replace the placeholder model first, then run:

```bash
orchestra targets --config config/providers.gemini.example.yaml
orchestra super --config config/providers.gemini.example.yaml --target gemini-local --cwd /path/to/project
orchestra sub --config config/providers.gemini.example.yaml --model gemini-local --cwd /path/to/project
```

A target still has five fields: `agent=gemini_cli`, `gateway=gemini-native`, `model=the model the user explicitly chose`, `account={mode: configured, ref: gemini-cli}`, `provider=null`. Binding an HTTP provider with Gemini CLI is not accepted, and it is not disguised as a Messages/Responses proxy. A pure native configuration does not need the Gateway to be started.

A Gemini target has `native_session/native_task` and can enter the Super and Sub pools. The headless process follows the existing execution lifecycle, and a timeout or interrupt only reclaims the process group owned by this run. Gemini connections on the same host currently only declare `headless_cli`, and no host Agent/teammate capability is invented. When `gemini` is not found, `cli_unavailable` is recorded before the task starts and the full pool may consider a legal successor; errors after start, unknown states, permission denials and warnings are not replayed.

The console's "Use native configuration" can register a candidate for Claude Code, Codex or Gemini CLI, using the same CAS revision and the existing producer. Gemini can be selected into Sub, while Codex can still only be selected into Super. The running catalog and candidates are separate, and saving does not publish; discovering a client does not mean authentication, quota or the model has been verified. The launcher discovers Gemini from `/v1/execution-targets`, and when it is not installed the corresponding entry is disabled with the reason explained.

## JSON Terminal State and Usage

A non-TTY stdin triggers Gemini's native headless mode, and the final stdout must be a single JSON object. Success requires: native exit 0, a non-empty string `response`, no `error`, no native warnings, no reported tool denials or failures, and no leftover process owned by the run.

- `stats.tools.totalDecisions.reject > 0` is an actual native denial record and returns `permission_denied`; `totalFail > 0` and non-empty `warnings` are both conservatively treated as unconfirmed success. Even if the client's response says "success", it does not override these facts.
- Invalid JSON, illegal count types/negative values, an error terminal state, a non-zero exit and leftover processes all stay as failures and are not replayed across models or channels.
- The native `stats`, `warnings` and `error` are kept as `native_stats/native_warnings/native_error`. When `stats.models` exists it is returned unchanged as `usage={models: ...}` with the format marker `usage_format=gemini_session_metrics`; when missing it stays null, and no zeros or billing are synthesized and the actual served model is not inferred from model statistics keys.
- When denial statistics are missing, `permission_denials=null`, which is not "proven to have no denials". `served_model/selected_account` stay unknown. `task_completion_verified=false`, and business artifacts are still accepted by the caller.

## Support Scope, Not Equivalent to Everything Implemented

| Wiring | Super | Standalone task / canonical Sub | Authentication and actual verification boundary |
| --- | --- | --- | --- |
| Claude native / official | Wired | Wired | Native permissions; official authentication is confirmed by the client |
| Claude via existing API/CPA | Wired | canonical Sub wired | Does not change production routing or cost policy |
| Codex native / official / Responses gateway | Wired | Still blocked | The user explicitly kept the Codex Sub permission denial; no parser is added |
| Gemini CLI native | Wired this round | Wired this round | No fake standalone browser authentication; the real CLI/model has not been tested |
| SeatMux / agy | Owned by the external client | Existing ACP entry | Only the wired agy backend is declared; arbitrary ACP executors are not advertised |
| Host Agent / teammate | Provided by the host | Dispatch declaration only | `executed=false`; without host call evidence it is not called executed |

Arbitrary Harnesses/arbitrary ACP, Gemini browser authentication, Responses persistence and WebSocket are not implemented in this adapter. Adding a Harness does not mean these capabilities are complete, nor that real account entitlement, a production switch or upstream inference has been accepted.

## Optional Platform Native Mode

The release deployment descriptor adds an optional `[runtime.native]` that declares `orchestra.cli task --channel {channel} --cwd {cwd} --timeout {timeout}` and config-free `targets` discovery; the managed Sub wiring in the original `[runtime]` is unchanged. A platform may choose to install only the executor without starting a service, and a standalone native task does not read the Gateway config/url.

**The platform declaration temporarily opens only `claude-native/claude-official`.** Gemini is not on its allowlist; you cannot claim end-to-end support for Gemini on an old platform merely because `execution-targets.v1` is unchanged. In managed mode `--model` is a target ID, while in native mode `--model` is an optional native model; consumers must clearly distinguish them and verify this run's arguments and defaults. Platform upgrades, index selection and user-instance upgrades remain the responsibility of the platform's existing processes, and nothing is deployed automatically or changed on existing instances.

## Research and Verification

On 2026-12-12 the external search service hit its quota limit, and no retry was made with another account or service; known official addresses were consulted directly:

- [Official headless mode](https://geminicli.com/docs/cli/headless/)
- [CLI argument definitions](https://github.com/google-gemini/gemini-cli/blob/main/packages/cli/src/config/config.ts)
- [stdin reading](https://github.com/google-gemini/gemini-cli/blob/main/packages/cli/src/gemini.tsx) and [non-TTY detection](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/utils/headless.ts)
- [JSON formatter](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/output/json-formatter.ts), [output types](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/output/types.ts), [tool statistics](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/telemetry/uiTelemetry.ts) and [denial enumeration](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/telemetry/tool-call-decision.ts)

The native CLI is reused rather than introducing a new vendor SDK or tool loop. The tests use local synthetic subprocesses, the candidate API and a browser, and cover native model/environment preservation, no replay on failure, skipping on a missing client before start, process cleanup, capability projection and the platform's native argv consumption. `gemini` is not installed on this machine, so real official client compatibility, account login and model inference remain unverified. Rolling back a release changes no authentication, configuration or ledger, and does not trade expanded permissions for passing acceptance.
