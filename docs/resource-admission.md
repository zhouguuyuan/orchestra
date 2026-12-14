# Optional local resource admission

Orchestra 0.1.6 adds prelaunch resource admission to CLI `task`, pooled/explicit-target `sub` and legacy SeatMux `sub`. Participating terminals share concurrency counts instead of considering only their own timeouts. Admission adds no queue, task replay or permission override. All resource limits are disabled by default; existing tasks then access no admission registry.

## Choose an explicit policy

Save YAML at a path you control, for example `/path/to/resource-policy.yaml`:

```yaml
max_concurrent_tasks: 2
min_available_memory_mb: 2048
max_load_per_cpu: 1.5
max_task_seconds: 600
```

These are examples, not host-capacity recommendations. Choose values from current CPU, available RAM, swap, load and other processes. They combine with `allowed_channels/allowed_methods/prefer_same_harness`.

Concurrency must be an integer from 1–64; memory an integer from 1–1048576 MiB; per-CPU load greater than zero and at most 100. Booleans, null, invalid types and nonfinite numbers are rejected. Omit unneeded fields.

```bash
orchestra policy --file /path/to/resource-policy.yaml
# Inspect entry/policy only: no resource measurement, slot, task read or authentication.
orchestra task --channel claude-native --cwd /path/to/project \
  --policy /path/to/resource-policy.yaml --plan

orchestra task --channel claude-native --cwd /path/to/project \
  --policy /path/to/resource-policy.yaml <<'TASK'
Explain this project's test entry points without modifying files.
TASK

orchestra sub --config /path/to/providers.yaml --cwd /path/to/project \
  --policy /path/to/resource-policy.yaml <<'TASK'
Work within authorized native permissions. Stop on denial; never replay through another channel.
TASK
```

Existing policy, target and path prechecks run first. A slot is requested only after complete stdin is read, so waiting for user input consumes no concurrency. Once admitted, the slot covers authentication, prelaunch pool selection, execution, timeout/interruption and owned-process cleanup. Empty tasks or later executor precheck failures can briefly hold a slot without starting a task.

The console launcher accepts an optional execution-policy path, shell-quotes spaces/quotes and generates `--policy=PATH`. Browsers neither read/save the file nor apply the service policy automatically to another CLI. The policy panel reads the same `/admin/execution-policy` producer; absent fields on older services remain explicitly unknown.

## Shared counts and limits

- Enabled admission currently supports **Linux** only. Memory is `/proc/meminfo` `MemAvailable`, converted from kB to MiB by dividing by 1024. Load is one-minute `os.getloadavg()[0] / os.cpu_count()`. These host snapshots neither recognize container cgroup limits, reserve RAM/CPU nor monitor growth in flight. Missing required metrics deny admission, never substitute zero/stale values.
- Participating tasks share `ORCHESTRA_HOME/admission`, using the existing XDG root by default. The same user/root shares counts across terminals/installations; deliberately different roots are separate domains. Admission reads no credentials, pools or task content.
- Any enabled resource field joins counting. The effective concurrency ceiling is the strictest nonempty limit among this task and all active registrations. A looser policy cannot exceed an active stricter limit. Tasks with all resource fields disabled neither count nor obey that ceiling.
- File locks coordinate; they are not an OS sandbox. `gate.lock` serializes brief checks and immediately returns `resource_busy` on contention, without a waiting queue. Each execution holds one unique `.lease` lock. Other users cannot write the directory; records contain no prompts, accounts or models. Unknown records, corrupt active data and unwritable directories remain errors, never user-file takeovers.
- Completion, timeout, interruption and execution errors release this invocation’s registration. Kernel locks release when the owner exits; the next check reclaims unlocked registrations without PID guessing/heartbeats. **Owner-lock release does not prove native descendants exited after SIGKILL.** Hard-killed owners, detached children, host Agent/teammates, manually launched clients and HTTP model requests lack complete lifecycle-counting guarantees. Use native containers/cgroups when hard isolation is needed.
- `super` execs the native client directly, so resource fields do not constrain it; existing channel/method restrictions still apply. Plans, status, dispatch declarations and policy inspection acquire no slots and prove no future availability.

This optional managed-entry precheck changes no native authentication, permissions, tool loops, account admission or spending policy. Denial must not trigger automatic changes to policy, root, account, model or channel. The CLI caller owns participation; omit resource fields when no longer needed, without changing native configuration or cancelling active tasks. Never manually delete active lock files.

## Results and denials

Denial returns CLI exit 2, `status=error`, `executed=false` and `resource_admission.status=denied`:

| Code | Meaning |
| --- | --- |
| `memory_pressure` | Available memory below the requirement |
| `load_pressure` | One-minute per-CPU load above the ceiling |
| `concurrency_limit` | Participating tasks reached the effective limit |
| `resource_busy` | Another prelaunch check holds the gate |
| `resource_unavailable` | Platform, metrics or file state cannot establish eligibility |

Receipts include requested limits, measurement time, available snapshots and necessary counts. Unmeasured fields are never fabricated. Admission adds `resource_admission.status=admitted`; subsequent native result, usage and diagnostics remain unchanged. Admission is not task success or deliverable acceptance. Exceptions after the callback starts do not become claims of prelaunch nonexecution and never trigger replay. With admission disabled, result format gains no field.

## Verification and rollback

```bash
python -m pytest tests/test_resource_admission.py tests/test_execution_policy.py tests/test_native_task.py -q
node --test tests/test_channel_console.mjs
```

Actual local subprocesses and synthetic Gemini CLI cover second-request denial while a slot is held, release after completion, owner-exit reclamation, zero default state writes, three Sub paths, policy values, unknown memory/load and no error replay. They perform no real login/model calls; synthetic responses do not prove business deliverables.

The design reuses standard-library [fcntl.flock](https://docs.python.org/3/library/fcntl.html) and the existing service root, without third-party locking dependencies or another scheduler. A candidate GitHub filelock source URL returned 404; no implementation was copied from it, and search service limits were not bypassed.

Before package rollback, finish your managed active tasks. Older versions reject unfamiliar policy fields; explicitly choose a compatible policy rather than claiming old versions enforce resource limits. Marketplace and deployed instances retain their pinned versions; this work does not automatically upgrade them.
