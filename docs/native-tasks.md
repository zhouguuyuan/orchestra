# Standalone native tasks

`orchestra task` sends one task to an existing Claude Code or Gemini CLI without requiring Gateway YAML, an HTTP service, model pools, SeatMux or PraxisMesh. It reuses existing timeout and owned-process-group cleanup rather than implementing another tool loop. Version 0.1.5 added `--channel gemini-native`; see [Gemini CLI](gemini-native.md) for authentication, JSON terminal states, usage and history boundaries.

## Start from a project terminal

```bash
# Inspect local entry, project path and limits without reading a task,
# querying authentication or starting a client.
orchestra task --channel claude-native --cwd /path/to/project --plan

# Preserve native configuration and default model when --model is omitted.
orchestra task --channel claude-native --cwd /path/to/project <<'TASK'
Explain this project's test entry points without modifying files.
TASK

# Explicitly choose a known available native model, not a canonical target ID.
orchestra task --channel claude-native --model your-native-model \
  --cwd /path/to/project --timeout 300 --policy /path/to/policy.yaml <<'TASK'
Complete this task within existing permissions. Stop on permission denial;
do not switch tools to bypass it.
TASK
```

Both `--channel` and `--cwd` are required. The CLI neither guesses its host nor selects a pool automatically. It reads a nonempty UTF-8 task of at most 2 MiB from stdin. Timeout is 1–3600 seconds, further restrictable by explicit policy. Filesystem root, HOME and nonexistent project directories are rejected. Invalid requests, policy denials and `--plan` start no authentication or model task.

`claude-native` preserves the client environment, endpoint, authentication, model default, permissions, hooks, managed policies, nesting protection and native behavior. Configuration may point to official, CPA, API or other services; Orchestra does not infer an official connection or guarantee internal provider routing. Missing clients fail explicitly. Discovery through `--plan` proves executable presence only, not trusted installation or task health.

## Choose an official connection explicitly

```bash
# Login and task execution are separate; the user initiates login when needed.
orchestra super --channel claude-official --login --cwd /path/to/project
orchestra task --channel claude-official --cwd /path/to/project <<'TASK'
Explain one specific project issue without modifying files.
TASK
```

Official mode reuses the `super` connection preparer, overriding only this process’s official connection and checking native subscription authentication before execution. It copies no authentication files. When omitted, the official model defaults to `claude-opus-5-5`, with `model_selection=channel_default`. Choose `claude-native` to preserve the client’s own default instead. Explicit models use `explicit`; unspecified native models use `native_default` with a null requested model.

No `--allowedTools`, `--permission-mode`, permission bypass or ignore-configuration flags are added, and `CLAUDECODE` is retained. Native nesting, organization rules or tool permissions may deny execution. Preserve that error without expanding permissions, changing model/account/channel or replaying the task. Execution policy is not an OS sandbox and does not constrain clients launched outside this CLI.

Codex Sub result adaptation remains permission-blocked by the user’s decision. `task` accepts no Codex channel and never silently substitutes Claude. Codex Super uses `super --channel codex-native/codex-official/codex-gateway`. Shared-catalog and SeatMux tasks retain `sub --config PATH` rather than a duplicate catalog.

## Console and receipts

At `/channels#launcher`, select the one-shot Sub task option and Claude Code or Gemini CLI under configuration-free launch. Supply an optional model to generate an `orchestra task` command without a configuration path. The console runs no shell, authentication or task.

`channels[].native_task_supported` is a boolean declaration: native Claude, official Claude and native Gemini report true. Older services without the field do not advertise this entry. Existing target fields and `orchestra.execution-targets.v1` remain compatible, but platforms must explicitly adapt new channels rather than infer support from schema version alone.

stdout contains a JSON receipt; native diagnostics remain on stderr for optional caller-owned redirection. Receipts set `source=explicit_native_request`, `target_id=null` and `pool=null`, distinguishing execution from canonical target creation/publication.

- `status=success` requires process exit 0, successful nonerror JSON terminal state, a nonempty result and no reported permission denial. Record native exit code, response, usage and session ID.
- A successful native turn is not business-goal acceptance. `task_completion_verified=false` remains explicit; callers inspect actual deliverables or accept the task. Empty `permission_denials` cannot prove complete reporting across every client version.
- Missing actual model/account remain null, never inferred from configuration, environment, names or aliases. Unspecified native models have `requested_model=null`.
- Timeout/interruption reuses cleanup of this invocation’s owned process group only. Errors remain intact and Orchestra does not replay tasks. Native clients retain their own configured policies and permissions.
- Preparation errors return 2, native task failures normally 1, timeout 124 and interruption 130. Argument errors retain standard CLI stderr/exit 2 behavior.

## Verification and references

```bash
python -m pytest tests/test_native_task.py tests/test_sub_executor.py tests/test_official_channels.py -q
node --test tests/test_channel_console.mjs
```

Tests use actual local synthetic subprocesses to verify environment/model preservation, official endpoint binding, prelaunch policy denial, single-attempt permission denial, UTF-8 byte limits, timeout cleanup and configuration-free console commands. They call no real models/accounts. Package rollback changes no configuration/ledger; older CLIs can use `super --print` or configured-target `sub`. Never relax permissions just to make a command pass.

Uses the [official CLI reference](https://code.claude.com/docs/en/cli-reference) and [headless mode](https://code.claude.com/docs/en/headless) flags `--print --output-format json --no-session-persistence`. The [permission-denial/terminal-success discussion](https://github.com/anthropics/claude-code/issues/76867) and [reporting-scope issue](https://github.com/anthropics/claude-code/issues/90578) motivate retaining denial checks and explicit unverified deliverables, rather than accepting exit 0 or guessed text as user acceptance. Automatic tool-approval examples were not adopted.
