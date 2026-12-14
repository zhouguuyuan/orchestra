# SeatMux In-Process Plugin (Optional)

Model sessions (the SeatMux targets in the `/v1/messages` full pool) can run inside the Orchestra process, instead of starting a `seatmux model-session` wrapper process for every session. Authentication, accounts, ACP and the native AGY process remain owned by the SeatMux SDK.

## Enabling

1. Install the `seatmux` distribution in the same Python environment as Orchestra. After installation the entry point `orchestra.backends:seatmux` should point to `seatmux.orchestra_plugin:plugin`.
2. Explicitly set `transport: plugin` in `external_sub`:

```yaml
external_sub:
  executable: /abs/path/seatmux   # still required: the `orchestra sub` task path uses it as before
  home: /abs/seatmux-home
  model: gemini-4-hydrogen-medium
  timeout: 300
  transport: plugin               # default is subprocess; leave it out to keep the original behavior
```

3. Check with `orchestra backends`. It only reads entry-point metadata and does not import plugin code: `discovered` means the entry point was found, `model_session` in `capabilities` means the plugin was discovered, and `plugin.verified` only becomes `true` after the first session loads successfully and passes contract validation.

## Contract and Behavior

- The plugin is lazily discovered and imported only when `transport: plugin` is set. Neither the default `subprocess` path nor `backend_plugins.seatmux.enabled: false` touches the entry point.
- On load it validates `api_version == 1`, that `capabilities` contains `model_session`, and that `open_model_session` is callable. If the plugin is not installed it returns 503 `seatmux_plugin_not_installed`, if the import fails it returns 503 `seatmux_plugin_load_failed`, and if it is incompatible it returns 503 `seatmux_plugin_incompatible`. None of these three cases falls back to subprocess or flows on to other targets in the pool.
- Sessions reuse NativeMessages' existing prompt construction, tool declaration and validation, client tool round trips, server-side search, timeout, cancellation and cleanup logic. The start command additionally carries `protocol_version: 1`, and a `ready.protocol_version` other than 1 is treated as incompatible.
- Successful acceptance requires two conditions at once: the `done` event passes `native_task_completed` (real `native_exit_code`, `stop_reason`, `process_cleanup`, `auth_method`), and `completion_success is True` after `wait()`. In plugin mode there is no wrapper process, so `seatmux_exit_code` is recorded as unknown (`None`) and is never faked as 0.
- On a start failure, the next candidate is tried only when `error.native_started is False` (a real boolean) and the `_prestart_unavailable` condition holds. Whenever it has started or whether it started cannot be determined, it fails as is and never replays on another target.
- On stream close, cancellation or error, `Session.close()` is called (idempotent, waits for runner cleanup to finish) and the session mapping is removed.

## Rollback

Remove `transport: plugin`, or change it to `transport: subprocess`, then publish the configuration to restore the per-session wrapper-process path.

## Tests

```bash
/home/andy/.local/share/uv/tools/orchestra-harness/bin/python -m pytest -o addopts= -q \
  tests/test_seatmux_plugin.py tests/test_backend_plugins.py tests/test_native_messages.py
```

The tests use a controlled fake entry point and an in-memory Session; they do not touch real accounts and produce no model calls.
