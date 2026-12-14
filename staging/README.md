# Legacy release entry point retired

The configuration and ledger of the current standalone Orchestra are owned by the selected instance, and the candidate and the runtime configuration live in the same directory. Use `orchestra publish` to reuse configuration validation, backup and instance-only restart; the legacy gateway check/accept/verify/promote protocol is no longer executed.

The legacy scripts, historical results and migration tools in this directory are not the current release gate. `stage.sh` explicitly refuses to operate and cannot restore the old service or modify the old production configuration.

The original legacy protocol and scripts are kept in [Legacy release protocol](../docs/archive/legacy-staging.md) and `docs/archive/legacy-stage.sh.txt` as offline evidence only; historical regressions use temporary configurations and fake services and do not constitute real production acceptance.

Current usage: [README](../README.md), [Local unified entry](../docs/local-entry.md).
