# CPA account routing

## 同账号并发与额度方向（2026-11-23，撤销占位）

账号不是单槽缓存。已删除账号归属占位、`flock` 调用互斥、30 秒等锁、共享降级和最近角色分离偏好；super/sub、不同会话及不同网关实例可以同时调用同一账号。不再因账号正在被使用而拒绝、排队或换号。

请求路径：会话识别 → 既有路由与额度/费用准入 → CPA 选账号 → 实际 HTTP/SSE → 既有预算结算与流关闭。

`local_account_cooldown` 表示本次没有发出上游请求。普通 `account_unavailable` 不证明整池额度耗尽；只有账号层明确证明所有结构上可用账号都是 `quota_exhausted` 时，才允许既有 PAYG 兜底。临时容量/限流/未知状态不能打开付费闸门；混合失败出现 `capacity_shed` 时按 `Retry-After` 退避。已经输出内容的流不自动重放；`native_http_stream_failed` 的 `stage` 区分传输中断、缺失终态、上游错误帧和工具校验失败。

- **会话粘滞保留**：绑定使用入口 alias × session；不同绑定可以指向同一个账号，不表示账号独占。健康绑定优先，不因角色变化搬家。
- **额度方向保留**：新绑定或必要换号时，super/未指定角色取最高可用 5% 额度档，sub 取最低可用档；同档按活跃绑定数、最近使用时间及配置顺序选择。角色来自 `x-agentos-role`（支持 super/superior、sub/subordinate），缺失时从 superior/subordinate 别名后缀推断。额度未知仍是未知，不冒充满额。
- **真实限制保留**：已耗尽、禁用、认证失败和真实冷却仍参与准入及换号；短冷却仍在请求截止内等待。上游 429、真实额度不足或费用预算限制不能被“允许并发”绕过。
- **预算预留不是账号占位**：`QuotaManager` / `Ledger` 的 token/费用 reservation、取消释放、SSE 关闭结算继续生效。

### 共享账本的 Sub 账号选择

同一 `quota_key`、同一 `cliproxy.group` 的 Codex 模型共用一次 `auth-files` 采集，分别读取自己的 `model_quotas` 与账号 `quota`，同轮主动额度查询按凭据去重。可用 `GET /admin/quota` 的 `account_pools` 对比各模型：账号被明确标为不可用时，Sub 不应显示为 `unknown`。选中账号在首包前收到 CPA 包装的明确 `last upstream error: unauthorized:` 时按账号认证失败处理；只有 `no auth available` 不足以作此判断。已输出的流不重放。

复现：`python -m pytest -q tests/test_codex_account_gateway.py tests/test_cliproxy_gateway.py tests/test_cpa_live_recovery.py -k 'shared_ledger or wrapped_invalid_refresh or short_server_error'`。回退时排空会话并恢复上一版 wheel，不回滚账号、凭据或账本。参考 [CPA 额度观测](https://github.com/router-for-me/CLIProxyAPI/pull/5211)及[临时故障也可能返回 auth_unavailable](https://github.com/router-for-me/CLIProxyAPI/issues/6851)，仅对照接口行为，复用本仓 MIT 采集器与选路，不移植上游调度代码。

### 缓存依据与责任纠正

[Anthropic prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching) 和 [OpenAI prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching) 均按匹配的 prompt 前缀复用缓存。同账号并发不等于缓存相互覆盖。Anthropic 冷缓存的首次写入需等首个响应开始才能被后续请求读取，不要求整条 SSE 结束后才允许下一次调用。第三方代理的额外路由行为需要独立实测，不能推导成账号独占要求。

此前未核实“并发必然击穿缓存”的前提便实现占位，是设计错误；锁测试、HTTP 200、账号分离或空错误日志都不证明缓存收益。真实缓存命中应由上游 usage 的 cache-read 字段验证，本轮仅做无付费的并发与路由回归，不宣称真实缓存命中率提升。

### CPA Codex 的 Claude Code 缓存身份

仅当进出均为 Anthropic 且 `cliproxy.discover.provider` 为 `codex` 时，网关才向 CPA 传递客户端的 `X-Claude-Code-Session-Id` 与 `X-Claude-Code-Agent-Id`。两个值分别校验，只接受 1–128 位 ASCII 字母、数字、点、下划线或连字符。显式配置的同名出站头优先。无需修改客户端；仅有手工账号映射或组名为 `codex` 不会启用透传。

[CPA v8.1.27](https://github.com/router-for-me/CLIProxyAPI/blob/v8.1.27/internal/runtime/executor/helps/claude_code_session.go) 按模型、会话和代理生成键。缺少有效头时仍由 CPA 尝试从 `metadata.user_id` 解析会话，代理默认 `main`。这些头不选择账号，也不写入请求账本。排查时先用 `python -m pytest -o addopts='' -q tests/test_cpa_prompt_cache.py` 验证出站范围，再按相同上游和模型比较自然流量的缓存读取 Token 占比。代理分键不保证缓存命中，尤其是只有一次调用的代理。回退代码即可恢复原有的头过滤行为，无需清空账本或更换账号。

### 使用、发布与回退

客户端无需取号、释放或占位 API。旧 `settings.account_reservations_path` 和 `LLM_GATEWAY_ACCOUNT_RESERVATIONS_PATH` 不再被运行代码消费；旧用户级占位库及锁文件不读取、不迁移、不删除，保留为历史证据。无需通过增加账号来解除本地串行限制。

本地验证入口（每批最多三个测试文件）：

```bash
.venv/bin/python -m pytest -o addopts='' -q tests/test_account_concurrency.py tests/test_cliproxy_gateway.py tests/test_codex_account_gateway.py
.venv/bin/python -m pytest -o addopts='' -q tests/test_cliproxy_affinity.py tests/test_affinity_scope.py tests/test_stream_response_close.py
```

并发测试使用假凭据与 MockTransport，通过屏障证明两条同账号请求同时进入上游，并证明第一条 SSE 未关闭时第二条请求能完成；另验证 super/sub 额度方向、真实冷却拒绝和旧占位文件不变。测试不验证真实供应商缓存。

本轮仅修改及验证本地代码，不自动重启生产或发真实推理。发布需本轮明确授权后使用 `./gw.sh restart --gateway-only`，确认健康、PID、CPA 与配置未变。回退时排空请求并恢复匹配的此前源码；不要通过删除旧状态或恢复数据库/token 快照回退。恢复含占位的旧源码会重新引入错误限制，不建议作为常规方案。

### 历史证据（非现行保证）

2026-11-22 首版以 6 小时归属硬闸门引入了 `account_occupied` 拒绝；历史观察窗口有 401 个 HTTP 429，但其中并非每条都能归因于本地占位。之后的“硬锁 + 偏好 + 超时共享”仍基于错误前提，本次一并删除。

原始日志保留于 `tmp/account-reservations/prod-after-restart.log`；`acceptance.json` 与 `acceptance-v2.json` 已标记 `SUPERSEDED_INVALID_CACHE_PREMISE`，仅记录当时的机械测试与操作，不代表缓存收益或当前生产状态。本轮证据见 `tmp/account-reservations/removal-20261123/progress.json`。

## Decision (2026-11-11)

The gateway owns model routing and, for explicitly configured CPA pools, account routing. Reuse `CpaAccountAffinity`; do not introduce another selector. CPA executes a unique `prefix/model` target. Its runtime must retain zero internal retries and unique account prefixes. A missing prefix must fail, not fall back to an unprefixed pool.

The account observation consumed by selection and the admin view must be the same snapshot. Unknown or stale observations are not full quota. A confirmed exhausted or invalid account cannot retain traffic merely because a session is sticky. Healthy sessions remain sticky; short transient throttles may wait within the request deadline. Confirmed cooldowns are not shortened by that deadline. Never replay a stream after output starts.

### Alternatives rejected

- CPA-native session affinity alone: smaller gateway surface, but the deployed round-robin runtime does not consume the gateway's official account quota observations; reactive failure isolation alone cannot avoid an already-known exhausted credential.
- One provider per account: duplicates model routing and abandons the existing account-affinity implementation.
- Invented auth-index inference header: upstream SDK pinning is not a public HTTP header contract. Use the existing prefix transport instead.

### Data boundary

`UsageRead` retains account windows and metadata, in addition to its backward-compatible coherent aggregate. Configured pools key accounts by their existing opaque prefix. Only configured accounts contribute to pool admission. The admin API exposes opaque IDs, per-window observations, freshness, eligibility and cooldown; never credentials or raw management responses.

Codex runtime prefixes and gateway account maps are derived by the existing materialize/candidate generators. Do not hand-edit generated manifests or live YAML. Legacy runtimes without prefixes remain visibly unmanaged until regenerated; do not pretend to pin accounts.

### Acceptance

1. With A exhausted and B healthy, both new sessions and a session previously bound to A send only `B/model` after refresh; repeated requests do not probe A.
2. Authentication and confirmed long quota cooldowns do not receive one probe per request. Short transient throttling still preserves bounded waiting.
3. A request does not retry the same failed account while an untried account is available. Account failure does not prematurely poison the whole model pool.
4. Account windows remain coherent; unknown, stale, disabled and exhausted states stay distinguishable in the API and UI.
5. Codex and Google use one account-selection implementation and truthful per-account UI. The two Codex protocol legs share observations and bindings.
6. Runtime/candidate generation, bounded unit/integration batches, and a local browser rendering are checked. Production restart and private-runtime regeneration require explicit approval; offline tests are not production acceptance.

### Accepted deviations

- Extend `UsageRead.complete_accounts` to distinguish a fully observed week-only Pro account from a partial/unknown snapshot. CPA's primary/secondary slots are normalized by their declared duration, not position.
- Short transient rate-limit/server failures are the deliberate exception to per-request failed-account exclusion: a bounded wait preserves the existing binding and avoids unnecessary cache loss.
- A newly adopted official login without its runtime prefix is persisted but excluded from `manifest.codex.accounts` until materialize has produced the prefix. `pending_codex_prefixes` reports this honestly; checkpoint never becomes another credential writer.

## Operation

Keep using `staging/cpa_ops.py serve` for checkpoint + materialize and `staging/cpa_ops.py candidate --manifest ... --candidate ... --expected-sha ...` for the matched gateway configuration. Publish through `staging/stage.sh accept`, `verify --cpa-manifest ...`, then `promote`. Regeneration changes the CPA target namespace, so drain/coordinate the two services; never leave a legacy unprefixed gateway pointed at a prefixed runtime. Account quota refresh is read-only; ordinary dashboard polling must not trigger inference probes.

New official logins are backed up by checkpoint but report `pending_codex_prefixes` until the managed materialize/release flow activates their prefixes. This deliberately avoids writing OAuth files from a second process.

Reversal: set `CPA_CODEX_ACCOUNT_ROUTING=0` on the managed CPA service and restart it to regenerate the legacy unprefixed Codex runtime, then restore the matching prior gateway configuration through `stage.sh rollback`. The default is `1`. Never restore an old raw token snapshot: checkpoint preserves the newest refresh tokens. Remove the temporary environment override before retrying the account-routing release; persistent session bindings need not be deleted.

## Verification

Local verification on 2026-11-11 (before production application): 378 Python tests passed in four sequential batches of at most three files; all 63 dashboard Node tests passed. The real FastAPI app was launched on an isolated local port with a fake CPA transport and inspected in Chromium at 1440px and 390px: exhausted A was ineligible, healthy B showed all windows, no JavaScript errors and no mobile page overflow. Screenshots: `/tmp/cpa-account-desktop.png`, `/tmp/cpa-account-mobile.png`; batch evidence: `/tmp/cpa-account-verification.json`.

An additional 101-test runtime/operations/release batch passed after adding the rollback-mode test.

Production application on 2026-11-12, with explicit user approval: the managed CPA runtime and gateway configuration were regenerated through `cpa_ops candidate`, then real per-leg verification passed (`staging/results/verify-20261112-202329.txt`, `RESULT=PASS`) and `stage.sh promote` completed with `/healthz` 200. Production checks recorded in `staging/results/account-routing-deployment-20261112.txt`:

- `smart-cc` via Anthropic and `gpt6` via OpenAI each returned visible `OK` with `x-gateway-account: c-c0d45b02061bfa6e`.
- A repeat `gpt6` request for the same session returned `sticky` on the same account.
- The account pool rendered in the real production dashboard with no JavaScript errors and no horizontal overflow at 390px.

Two earlier apply attempts were rejected and automatically restored the legacy runtime; production configuration was not modified by either. The first used a nonexistent `gpt` verification alias. The second exposed a verification-start race: the isolated probe reached CPA before its model registry was warm, producing Google `unknown provider for model` errors. Pre-warming the registry before verification made the real check pass. The historical promotion receipt `promotion-20261112-202425.txt` carries the `--approved-degraded` label even though its referenced verify result is `PASS`; a later normal promote succeeded, and this note keeps the label from being misread as a failed verification.

One Codex account (`c-8dcd27ff571db6b4`) has no quota observation after the CPA restart. It is displayed as `额度未知`, never as full quota; selection prefers the known healthy account. The gateway learns that account's real state on first use or refresh and then isolates it if exhausted.
