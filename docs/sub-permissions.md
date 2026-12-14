# Sub Native Tool Permissions

The default dispatch is still `gw.sh sub --cwd /explicit/project`; no tool-authorization argument is needed for each task. When the user has authorized agy to complete a full task, use this in the existing `external_sub` configuration:

```yaml
external_sub:
  executable: /absolute/path/to/seatmux
  home: /absolute/path/to/seatmux-state
  model: gemini-4-hydrogen-medium
  timeout: 300
  allowed_tools: ['*']
```

Keep the real values in the other fields. `'*'` means all of agy's native tools for this task; it is not a new tool registry, and there is no need to request authorization again whenever names such as `read_file`, `edit_file`, `write_file` or `run_command` change. An exact name list is kept for deliberately narrowing a task; an empty list or an omitted field still grants no permission. Only the literal `'*'` is supported, not fuzzy patterns such as `read_*`.

The configuration is consumed through `GatewayConfig → ExternalSub → run_external_sub → seatmux run --allow-tool '*' → ACP allow_once`. The default full pool, the fixed SeatMux targets and the legacy-compatible entry use the same policy; the pool order and other backends' permissions are unchanged. Each request only selects the `allow_once` option agy actually offers, never treats `reject_once/allow_always` as allowing, writes no permanent vendor permission, does not modify Claude's global settings and does not use a dangerous skip-permissions switch. Explicit native denials, OAuth/account isolation, system permissions and the user's task scope still apply. The model API's MCP relay does not consume this full-task authorization.

`--allow-tool NAME` is compatible with explicitly replacing the configured list for a single run (it does not add to it). Pass it only when narrowing is needed; for example, passing only `run_command` deliberately drops the default whole-task authorization, so do not do that for normal dispatch. `run_command` is itself a general command-execution permission, not a read-only sandbox.

When a permission denial happened on an old task, the original evidence is kept. The policy fix does not automatically replay a task that has started or failed, and it does not allow switching account, model or channel to get around a native denial. Only when the user explicitly asks to continue the original task is it resumed as one with side effects already applied, rather than blindly rerun from the start.

## Release and Rollback

The configuration is still released through the existing staging `verify --external-sub` / `promote --external-sub`; HTTP providers, model pools, accounts and cost policy must not change along with it. Before release, the full accept and the real default-entry file loop must pass; you cannot claim default dispatch is fixed by running only a probe that carries extra manual authorization.

To roll back, restore `allowed_tools` to its previous list or `[]` through the same process. This only affects new tasks and does not promise to undo operations already executed. Keep the code and configuration backups.

## Verification

```bash
python -m pytest -o addopts= -q tests/test_external_sub.py tests/test_sub_permissions.py tests/test_sub_pool.py
```

This covers configuration to argv, the default/fixed/compatible entries, explicit narrowing not polluting the configuration, an illegal pattern failing before start, and denials not being replayed. SeatMux's `tests/test_native_tool_policy.py` verifies the one-time authorization of arbitrary native names, that deny/permanent options are not allowed through, and that it does not spread to the model relay or to unauthorized tasks. Real acceptance runs in an independent synthetic working directory: through the default entry it reads content not given in the prompt, writes and edits files, runs assertions, and checks the real terminal state and artifacts.

References: [Antigravity official ACP docs](https://antigravity.google/docs/ide/extensions/acp/), [native permission precedence](https://antigravity.google/docs/permissions.md). The one-time permission option already in the official ACP is adopted; no separate tool-name approval table is maintained.
