# PraxisMesh Optional Deployment Mode

Orchestra runs standalone and does not need PraxisMesh. The manifest, deployment descriptor and Python adapter described here are the project's own optional integration; they do not reduce the product to a gateway for one platform.

## One-Click Deployment from the Plugin Marketplace

In the PraxisMesh workbench under "Extensions", select Orchestra, check the pinned source, version and four permissions, then choose "Deploy and enable". This differs from the earlier "Install and keep disabled": the former explicitly authorizes installing software over the network and registering an executable Runtime, while the latter still only copies a plugin snapshot and runs no downloaded script.

The platform downloads a pinned Git commit according to the index shipped with itself, checks the manifest, creates a plugin-specific Python environment, installs this project's dependencies, keeps a private install log, then enables the plugin and connects it to the same Task/Run/Events and native receipts. It never imports third-party packages inside the platform interpreter and never copies accounts or installed instances.

Deployment also starts a user-level resident service owned by the plugin and runs a local health check. The usual commands are `praxismesh orchestra on / off / status`, and the workbench has matching buttons. Standalone mode uses `orchestra on / off / status` without entering the source directory; both entry points reuse the same service module. The first deployment generates a separate blank `providers.yaml` and ends in `installed_unconfigured`: **the software and platform wiring are installed; Provider authentication and model targets are not yet configured.** It does not claim the models are usable, does not scan existing accounts and does not automatically take over a running gateway. Afterwards, explicitly choose your own authentication and targets in this private configuration; native permissions, cost and real-task acceptance are still performed separately.

Equivalent CLI entry (from the PraxisMesh source root):

```bash
python -m praxismesh plugin deploy-index orchestra \\
  --index praxismesh/plugins/index.json \\
  --grant network --grant process.execute --grant workspace.read --grant workspace.write
```

After deployment, a plain `praxismesh run TASK --runtime orchestra` and the platform API can discover and consume the deployed Runtime without manually registering a Python callback. After the plugin is disabled, switched to another version or uninstalled, later executions are rejected; tasks already running are still cancelled through their native Run lifecycle. Uninstalling keeps the private environment, configuration and logs to avoid deleting user authentication or results, and it does not clean up user data automatically.

## Optional Gateway-Free Native Task Mode

The 0.1.5 deployment descriptor adds `[runtime.native]`: the same `orchestra` Runtime can be explicitly selected in native mode by an adapted platform, using `task --channel {channel} --cwd {cwd} --timeout {timeout}` and discovering clients through the config-free `targets`. It does not read the Gateway config/url and does not require starting a service. The existing managed `sub` wiring is kept.

This metadata only opens `claude-native/claude-official`. The platform consumer's source adaptation, pinned-index upgrade and user-instance deployment must each still be accepted separately; the metadata existing does not mean an older platform has implemented it. The standalone Gemini entry works but is not on this platform allowlist, so end-to-end support is not claimed. The two modes differ in model-parameter semantics: managed selects a canonical target ID, while native may optionally pass a native model ID; they must not be mixed. For the concrete native contract and boundaries see [Gemini CLI and Native Wiring Matrix](gemini-native.md).

## Explicit SDK Adapter in a Standalone Environment

If a trusted host installs Orchestra and PraxisMesh itself, it can use `orchestra.praxismesh_plugin.register()` or the explicit entry `orchestra-praxismesh`. The host must first register and enable the matching version of the marketplace plugin in the same data-home. This approach does not automatically discover or import marketplace-downloaded code.

An existing gateway workbench still reads and writes candidates through the public HTTP contract; Orchestra remains the only configuration producer, and the platform does not duplicate pool selection, accounts, authentication or candidate-publishing logic. By default it does not connect to an existing production service; connecting, publishing and restarting use their own explicitly authorized entry points.

## Research Basis

- https://packaging.python.org/en/latest/guides/creating-and-discovering-plugins/ : reuses the independent Python distribution principle; automatic entry-point import is not adopted, to preserve PraxisMesh's explicit host trust boundary.
- https://packaging.python.org/en/latest/specifications/entry-points/ : standard console scripts, avoiding a self-built command lifecycle wrapper.
- https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/licensing-a-repository : a standalone repository keeps the MIT text at its root, and external dependency licenses are handled separately.
