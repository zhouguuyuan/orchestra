# Unified Local Entry

The standard entry point is the installed `orchestra`. `gw.sh` is only a thin forwarder; the old start, switch, ledger-migration and staging release entry points have been retired, and nothing falls back to the old directory or a fixed port by default.

## Deployment Scenarios and the Unified Entry

Persistent deployment uses Linux user-level systemd. Without it, use `orchestra run` in the foreground. Windows and system-level services are not supported. Updating the installed package and releasing an instance are two separate things: first upgrade the package through the existing installation channel, then reload the affected instance with `deploy --restart`; do not treat a startup health check as model acceptance.

```bash
# First install on this machine; an empty configuration only starts the settings console and does not change Claude Code
uv tool install .
orchestra deploy --mode local
orchestra url
# Open /channels: register execution targets → create Super/Sub pools → save the native bridge switch as needed
# The official bridge needs a separately installed CliWeave first; login uses the official client's native authorization
orchestra deploy --check
orchestra deploy
orchestra doctor

# SSH / remote host: deploy only the service, do not write Claude Code settings on the service host
orchestra deploy --mode service-only

# Side or second instance; separate directory, dynamic port and its own unit, without taking over the default client
orchestra deploy --home /absolute/side-instance --mode service-only
orchestra doctor --home /absolute/side-instance

# After the package was upgraded through the existing process, restart only the selected instance to load the new code
orchestra deploy --restart
```

On an existing instance, `deploy` first validates the candidate (if any) and the local settings, then publishes the candidate diff, ensures the service is ready and merges the client wiring; if validation fails it does not restart first. When a candidate publish has already restarted the service it does not restart again. With no candidate diff and a ready service it only checks the wiring. A `--config` given for the first time must pass the loader first; an existing instance does not accept a quiet change of configuration, ledger or port during deploy, and migration still uses `off / configure`. A failed publish still follows the original private backup and error handling, and business tasks are not replayed automatically.

The deployment mode and client path are saved in this instance's `service.json`. When first run over SSH without an explicit mode it defaults to `service-only`; later runs reuse the saved mode, and only an explicit `deploy --mode local` switches to local wiring. `--no-client-settings` likewise saves service-only mode, not merely skipping once; it does not quietly revoke bindings that other instances have already written. A custom client directory is chosen the first time through `CLAUDE_CONFIG_DIR=/absolute/path` and, after deployment, is pinned to the path recorded for that instance, so that later environment changes do not write to the wrong user directory.

Remote access keeps the existing loopback listener, and does not automatically open the public internet, bypass authentication or change the firewall. The actual port from `orchestra url` can be forwarded to the visitor's computer through SSH local forwarding, and the page opened locally; the remote `127.0.0.1` cannot be used directly as the visitor's model endpoint, and the service host's settings are not the visitor's settings. The web page's read-only deployment diagnostics additionally require a local origin, so an unsupported remote proxy clearly shows that diagnosis is impossible and suggests running `orchestra doctor` on the host.

`doctor`, `deploy --check` and `GET /admin/deployment` write no files, refresh no accounts and call no models. The output separately states the instance state, the runtime configuration/candidate diff, whether the client fields match, and the unknown generation acceptance; only drifted key names are output, never credential values. The running service returns the active native session count; when there are clearly active sessions, `restart/publish/deploy --restart` refuse before restarting. If an old-version endpoint is missing, unknown is reported; before upgrading an old service, check the in-flight processes, and unknown must not be treated as zero sessions.

The frontend "Deployment and Connection" page supports switching among local, remote service-only and multi-instance scenarios, copying instance commands, retrying after failures and showing the private backup location; refreshing only issues GET. The buttons for the native bridge switch, targets and pools only save candidates protected by CAS; they do not install plugins, authenticate automatically, publish or restart themselves. On first configuration the page can create a missing canonical pool; an existing legacy alias is not implicitly migrated.

## Foreground, remote access and uninstall

Use `orchestra deploy --mode local` for desktop client integration without changing native permissions. On SSH hosts use `orchestra deploy --mode service-only` for loopback access without modifying the remote visitor’s computer. Use distinct `--home /absolute/instance` directories, units, configurations, ledgers and ports for separate instances.

Without a user manager, prepare a configuration through the normal entry point and run:

```bash
orchestra run --config /absolute/providers.yaml --ledger /absolute/ledger.sqlite3 --port 18990
# From another terminal:
orchestra health --port 18990
```

Health uses HTTP and exits 0 or 1. A registered instance can use `--home` without a port. Foreground mode creates no unit, modifies no client settings and starts no model. Never share a ledger with a running service. Stop with SIGTERM; inspect native task records for actual results.

`doctor` and `/channels` show SSH forwarding, enablement, active state, lingering, installation source and rollback commands. Run the tunnel locally and keep the client address in sync with the local side of `-L`. Never expose the management interface publicly. `orchestra deploy --enable-linger` is explicit and does not invoke sudo automatically. Restore missing upstream environment files through the owning service, not by inventing values. Diagnostics show paths only.

Finish native sessions and stop the instance before upgrading. Back up configuration and use SQLite backup to preserve WAL data, control state and affinity. Upgrade via the original channel and use `deploy --restart`, even for a same-version reinstall. Keep the previous wheel or commit: mutable directories do not identify past code. Do not roll back quota ledgers or live routing.

`orchestra uninstall --home /absolute/instance` removes only the owned unit and registration. Configuration, ledger, candidates and backups remain. Active sessions and a client still bound to this port block removal. Use the private backup reported by doctor to undo only owned settings, retaining newer hooks and permissions. Remove the package separately via the original channel.

References: [systemd.service escaping](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html) and [user lingering](https://wiki.archlinux.org/title/Systemd/User). No additional service framework is required.

## Daily Use

```bash
orchestra on
orchestra url
orchestra super --cwd /path/to/project --status
orchestra super --cwd /path/to/project
orchestra sub --status
```

The browser address is the output of `orchestra url` plus `/channels`. The default Super uses the first entry of `model_pools.agentos-superior`; Sub uses the full Sub pool of the same runtime configuration. The official Claude target specifies `claude-opus-5-5` and runs through the unmodified local Claude Code, with authentication and requests owned by the official CLI.

The default Claude Pro CLI-only target does not become an HTTP provider that holds subscription credentials. After `settings.native_claude_bridge: true` is explicitly enabled, a CC main session connected to this instance's Super pool can, through the unmodified native CLI model backend, receive incremental replies, continue tools and, on an explicit rate limit before any output, flow on to a successor; see [Main Session Model Pool](main-session-pool.md). When not enabled, native/API separation is kept. `orchestra super` and `claudex`, which forwards to it, consume this setting; the explicit gateway entry is `orchestra super --channel gateway`.

After the health check passes, the deployment entry points `orchestra on`, `restart` and `publish` on a running instance automatically merge `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/settings.json`: the address is derived from this instance's registration, the main model and Sonnet/Opus/Fable point to `agentos-superior`, Haiku and Sub point to `agentos-subordinate`, using the same local authentication binding as `orchestra super --channel gateway`, and the old authentication/custom-header helpers are turned off. The native login file, hooks, permissions, sandbox, plugins, context and effort preferences stay unchanged. Repeated deployment also repairs drifted wiring fields; with no change there is no duplicate backup or write; a blank configuration or a missing usable canonical pool returns `skipped` and does not take over the client. A CLI-only pool can be bound as a Messages entry only after the native bridge is explicitly enabled.

Add `--no-client-settings` to deploy only the service without taking over the local client, which suits side instances. `status`, `url`, `off`, `configure` and `publish` in the stopped state do not write client settings. A new settings file has permissions `0600`; an existing file is backed up verbatim to the instance's `backups/claude-settings-*.json` before modification, and the return value gives the path. If the JSON is corrupt, the path is a link, or a concurrent modification is detected, overwriting is refused; the service may already be ready, but the command explicitly exits with a settings-sync failure. To roll back, first compare the current settings with the backup and restore only the wiring fields that need reverting, so as not to overwrite user changes made after deployment.

Running an unwrapped `claude` directly reads the persistent binding above; project/local/managed settings and explicit CLI arguments may still override it, so verify with `/status` in the actual session. An existing session on the same endpoint does not need a service restart to apply the model pool; it cannot be promised that client fields read once at startup are hot-updated. An HTTP alias must not be regarded as Pro, and nesting protection is not cleared for authentication or task verification.

## Independent Data and Service

The default root is `$ORCHESTRA_HOME`, or `${XDG_DATA_HOME:-$HOME/.local/share}/orchestra` when unset. `service.json` stores the instance's own unit, port, configuration and ledger paths, and consumers derive their defaults from it. A missing registration or a drifted unit fails; the old client address is not read to guess the service.

The local runtime configuration, candidates, quota ledger and CPA account affinity have all moved into this root and no longer reference the old gateway directory. External API secrets and the absolute paths of CPA and SeatMux are still held by their respective upstreams; native subscription credentials are not copied. The old directory is kept only as a private offline backup, and the old service and its socket are disabled and cannot be started automatically.

Other instances use `ORCHESTRA_HOME=PATH`; a one-off `on --home PATH` does not change the default instance of later commands. The HTTP address can be explicitly overridden to a local endpoint. Official/native channels do not require an HTTP service.

## Candidate Publishing and Rollback

Saving in the frontend only writes `providers.candidate.yaml` next to the runtime configuration. After testing the related changes and checking the candidate diff, run:

```bash
orchestra publish
```

This command reuses loader validation, holds the candidate lock, backs up the runtime YAML, replaces it atomically and restarts only the selected instance. It does not call models, refresh accounts or restart upstreams. A failed validation leaves the runtime configuration unchanged; a failed restart restores the original YAML, reports the error explicitly and does not restart repeatedly on its own. Handle it according to the error and logs, then run an explicit `orchestra restart`.

If the registered path needs to change, first run `orchestra off`, migrate the complete ledger and WAL with SQLite backup while preserving control state and CPA affinity, then run:

```bash
orchestra configure --config /absolute/orchestra/providers.yaml \
  --ledger /absolute/orchestra/ledger.sqlite3
orchestra on
```

`configure` validates the instance's own registration and the new configuration, requires the ledger to already exist, does not silently create an empty ledger and does not change the instance port or unit identity. On failure the original registration is kept.

Configuration rollback uses the private backup returned by publishing: after confirming the current content, take the YAML to restore as a candidate and run `orchestra publish` again. Code rollback installs the retained old wheel into the same tool environment and restarts the same instance. **It does not restore the old gateway, delete the new ledger or overwrite usage added afterwards.**

## Acceptance Boundary

The related Python tests run at most three files per batch, and browser tests use a synthetic API. Real runtime acceptance checks the instance's own paths, the pool order in the running instance, preservation of control state, consumer endpoints, that the old port is not listening, and that the new page actually renders. Health status, successful authentication, a successful plan and a missing served model must never be passed off as verified real generation.

The quota UI distinguishes official readings, local estimates, stale and unknown; for native Pro, which has no supported balance interface, it shows "temporarily unreadable" and does not read subscription tokens or fake a full quota.

Path design basis: [XDG Base Directory Specification](https://specifications.freedesktop.org/basedir/latest/). Client wiring basis: [Claude Code gateway configuration](https://code.claude.com/docs/en/llm-gateway-connect) and [environment variable precedence](https://code.claude.com/docs/en/env-vars); the existing Orchestra routing-reset keys and local authentication contract are kept. The principle of preserving user settings is borrowed from [claude-code-config-switcher](https://github.com/guyskk/claude-code-config-switcher), but its approach of only passing CLI arguments without persistent writes cannot satisfy the need to start Claude Code directly after deployment, so that dependency was not introduced. The old protocol is kept only as offline historical material under `docs/archive/` and does not constrain the current standalone release.
