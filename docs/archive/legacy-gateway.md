# Orchestra

**原生 Agent Harness 的执行策略、协作派工与资源调度层。**

Orchestra 是独立的 MIT 开源项目，不是 PraxisMesh 的内置组件，也不是新的推理循环。它连接已有 Harness，组合 Super/Sub 执行入口、原生会话与认证、模型和账号资源池，以及协议中立的本地 Gateway。**Gateway 是其中一个模块，不是整个产品。**

| 能力 | 已有入口与边界 |
| --- | --- |
| 本机资源准入 | 显式 `--policy` 限制参与任务的并发、可用内存与负载；跨终端共享计数，不自动排队或重放 |
| 资源路由 | `serve`：统一协议、模型池、会话粘滞与额度；不静默降级模型 |
| 协作执行 | `sub`：显式派工到已配置目标；`task`：免网关配置的 Claude / Gemini 原生单次任务；保留真实权限、退出、用量与错误证据 |
| 原生 Harness | `super` 与渠道控制台：原生会话、认证与进程生命周期；不绕过客户端权限 |
| 执行目录 | `targets` 与 `/v1/execution-targets`：运行中目标、任务支持与本地前提；控制台生成精确启动命令，不代执行 |
| PraxisMesh 可选集成 | 本仓提供 `praxismesh-plugin.toml`、适配模块与 `orchestra-praxismesh`；安装平台不是独立网关运行的前提 |

原生直连、Codex 官方认证、Responses API 网关、托管执行策略与 SeatMux 可选插件的用法见[原生连接与后端](docs/native-channels.md)。SeatMux 仍独立部署并持有认证/账号/配额；Orchestra 的插件适配只接入统一目录、派工和真实收据，无 SeatMux 时其他后端仍可使用。当前 Codex 提供原生 Super 会话，**Codex Sub 结果适配因原生权限拒绝保留阻塞**，不假装已完成。

Gemini CLI 原生 Super、独立任务与 canonical Sub 已接通；控制台可发现客户端、登记原生候选并生成启动命令，认证与历史仍由原生 CLI 持有。用法、真实客户端未验证范围及可选平台 Claude-only 原生模式见 [Gemini CLI 与接线矩阵](docs/gemini-native.md)。

执行策略中的“应委派 Sub”与原生工具权限是两回事：CLI 可以验证派工与收据，skill/提示词中的行为要求不等于覆盖所有 Harness 路径的强制执行。当前版本不宣称已实现全路径强制委派，也不把轮次结束当作用户任务完成。

0.1.6 新增可选 Linux 本机资源准入，覆盖 CLI `task` 与所有 `sub` 分支；默认关闭，不改生产配置。用法、共享域及所有者生命周期边界见 [本机资源准入](docs/resource-admission.md)。

## 安装与可选平台集成

用 `pipx` 将可信的项目版本安装为 PATH 上的常驻命令；不需要每次进入源码目录：

```bash
pipx install git+https://github.com/zhouguuyuan/orchestra.git
orchestra --help
orchestra on
orchestra status
orchestra off
```

`on/off/status` 管理 Orchestra 自己创建的用户级 systemd 服务；默认数据根为 `ORCHESTRA_HOME` 或 XDG 的 `orchestra/`，服务只监听本机，不接管旧网关。`on` 不改客户端 settings、不导入认证；空白配置启动后软件可就绪但 Provider 仍未配置。使用 `--home` 可显式选择独立实例，`on --config PATH` 选择自己的配置。没有可用用户级 systemd 时明确失败，不退化成无人管理的后台进程。旧账本看板仍可使用 `orchestra status --config PATH`。

`orchestra url` 输出所选实例的实际地址，前端位于该地址的 `/channels`。Super/Sub 的默认网关端点、默认配置与账本均消费同一实例登记，不再隐式使用旧的 `8000`。没有登记时明确失败；官方订阅与沿用原生配置的渠道不依赖该登记。显式复用既有配置和账本可用 `orchestra on --config PATH --ledger PATH`，不复制凭据、不重置额度。参见[本机统一入口与迁移](docs/local-entry.md)。

源码开发可使用隔离 venv 安装 `.[dev]`；`gw.sh` 的日常命令转交已安装的 Orchestra，不再启动旧网关或改全局客户端设置；历史生产维护命令不作为日常入口。

产品名 **Orchestra**；Python 发行包为 **`orchestra-harness`**，导入包和主 CLI 为 **`orchestra`**。原 `llm_gateway` 源码不再由 PraxisMesh 捆绑；新发行不自动修改旧服务、生产配置、账本或客户端设置。历史协议和生产模型池 alias 不是包名，不因改名重写。

需要平台任务与工作台时，优先从 PraxisMesh 工作台“扩展”的市场中选择“部署并启用”，完成隔离安装和自动接线，不需要手工安装 extra。CLI 等价入口为 `praxismesh plugin deploy-index orchestra --index praxismesh/plugins/index.json --grant network --grant process.execute --grant workspace.read --grant workspace.write`（从 PraxisMesh 源码根执行）；随后可直接使用 `praxismesh orchestra on / off / status` 和 `praxismesh run TASK --runtime orchestra`。普通 `install-index` 仅登记快照并保持禁用，不等于部署。

如果可信宿主自行组合 Python 环境，则另行安装可信 PraxisMesh 与本项目的可选 extra `.[praxismesh]`，登记并显式启用相同版本的插件后，可使用下面的专用入口：

```bash
orchestra-praxismesh --data-home /explicit/platform-state run task_ID \\
  --runtime orchestra --gateway-config /explicit/providers.yaml
```

可信 Python 宿主也可显式调用 `orchestra.praxismesh_plugin.register(home=..., registry=...)`。平台不自动 import 市场包；安装快照、安装 Python 发行包、启用插件和执行任务是不同动作。每次创建 Runtime 都检查插件启用状态、版本一致和权限；停用/卸载阻止新执行，不伪称取消在途进程。既有平台 HTTP 工作台适配继续消费独立服务，不复制配置 producer。具体步骤见 [PraxisMesh 集成](docs/praxismesh.md)。

## 本地 Gateway

把**多个渠道的 API 聚合成一个本地端点**，Agent 只认 `http://127.0.0.1:8000/v1`。

解决的问题不是「怎么轮询 key」，而是：多个 plan 额度（5h / 周 / 月）用完了怎么办、
什么时候该切、切了之后 prompt 缓存会不会全部失效、以及**绝不能**因为切渠道而
悄悄把模型降级。**网关不修改 Agent 的任何配置文件** —— 聚合发生在服务端。

> **基础层（2026-11-08）**：协议中立 IR、Anthropic ⇄ OpenAI codec、候选/路由组、
> Rest、会话身份、中间件已按 magpie 的分层重建，见
> [`docs/magpie-refactor.md`](docs/magpie-refactor.md)。新字段全部可选，
> 不写时行为与重构前逐位一致。

---

## 30 秒跑起来（不需要任何真实 key）

三个终端：

```bash
# ① 假上游 ×3：模拟真实渠道的 429 / 500 / 限流头 / SSE
python -m orchestra.cli mock --port 9101 --name plan_a --exhaust-after 3 &
python -m orchestra.cli mock --port 9102 --name plan_b --exhaust-after 3 &
python -m orchestra.cli mock --port 9103 --name payg &

# ② 看配置解析结果（不需要 key）
python -m orchestra.cli check --config config/providers.mock.yaml

# ③ 起网关
export MOCK_KEY_A=sk-x MOCK_KEY_B=sk-x MOCK_KEY_PAYG=sk-x
python -m orchestra.cli serve --config config/providers.mock.yaml
```

然后打它：

```bash
curl -s localhost:8000/v1/messages -H 'content-type: application/json' \
  -d '{"model":"smart","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}' \
  -D- | grep -i x-gateway
# x-gateway-provider: plan_a
# x-gateway-reason: plan-select score=...
```

同一个 session 连打 7 次，读到的 `x-gateway-*` 是（实测）：

```
req1  plan_a        plan-select score=26.04    新会话，两个 plan 同分 → 取前者
req2  plan_a        sticky:mock_workspace_a    老会话不搬家（搬家 = 一次全额 cache miss）
req3  plan_a        sticky:mock_workspace_a
req4  plan_b        plan-select score=26.04    plan_a 第 4 次返 429 ⇒ 本窗口标记不可用、切走
req5  plan_b        sticky:mock_workspace_b
req6  plan_b        sticky:mock_workspace_b
req7  paid_backup   payg-fallback              这一发先撞上 plan_b 的 429，两个 plan 至此全不可用
```

⚠️ 头里的 `reason` 报的是**最终**那次决策，不是整条尝试链 —— req7 其实先在 plan_b 上
撞了一次 429。完整尝试链在 `/admin/health` 的 `stats.recent` 里（每条带
`provider / error_class / status`），排查「为什么这次切了」看那里。

模型名一直在 `x-gateway-model` 里 —— 客户端发的是别名 `smart`，真名只有这里知道。

真实渠道上同一套机制（2026-10-06 实测，`config/providers.live.yaml`）：

```
发一个 alias=smart 的请求（首选 openai_official，而该账户 API 余额为 0）
  尝试链   openai_official  gpt-5.5          429  quota_exhausted  plan-select score=21.00
           deepseek         deepseek-v4-pro  200  ok               payg-fallback
  响应头   x-gateway-provider: deepseek / x-gateway-model: deepseek-v4-pro
再发一次   x-gateway-reason: sticky:deepseek_payg       老会话不搬家
```

注意 `reason` 头只报**最终**那次决策。`plan-select score=21.00` 这一步为什么失败、
失败成哪一类，只有 `/admin/health` 的 `stats.recent` 里有。

⚠️ **上面这段是 2026-10-06 的读数，其中「首选 openai_official」已不再成立**：
2026-10-07 把 `smart` 改成**四格聚合入口**（GPT/Plus + Go×2 + DeepSeek 兜底）时，
把 `openai_official` 从该别名里移出了 —— 它的 API 钱包是空的（429），而它的 score
恰好比 luna 高 0.1 ⇒ 一旦 Go 不可用它会**先被选中再 429**，白跑一个往返。

聚合后的实测（2026-10-07，真起实例 + 真上游）：

```
① chat 侧 smart，四个新会话（换 x-session-id，避开粘滞）
   h1  go_deepseek_flash__opencode-go2  plan-select score=28.44  200
   h2  go_deepseek_flash__opencode-go   plan-select score=28.44  200
   h3  go_deepseek_flash__opencode-go   plan-select score=27.04  200
   h4  go_deepseek_flash__opencode-go2  plan-select score=26.85  200
   ⇒ 两个 Go 账号在**轮流接**（pacing_debt 给用得少的那格更高分）；luna 一次没被选中
② anthropic 侧 smart-cc（给 Claude Code）
   /v1/messages → cliproxy_codex_anthropic / gpt-5.6-luna  200  标准 anthropic 形状
③ 兜底链打实弹（副本：把 go 与两个 CPA 的 base_url 改成 http://127.0.0.1:9 连接即拒）
   smart    → 200  deepseek/deepseek-v4-pro            reason=payg-fallback
   smart-cc → 200  deepseek_anthropic/deepseek-v4-pro  reason=payg-fallback
   熔断器可核对谁真被尝试过：go1/go2/luna 各 error_rate=1.0、ds 为 0.0
```

⚠️ 别名有多长，**尝试预算**就得多长：`engine.handle` 的预算原来是 3，而聚合别名
展开后是 4 条腿 ⇒ 前 3 条各失败一次就把预算吃光，**兜底那一格一次都没被调用过**，
请求以 500/502 结束而账上还有一条能用的路（负控实测：预算 3 → 500 且 provider 头为空；
预算 4 → 200 落在 payg）。当前实现每轮让每个 provider 至多尝试一次，不再以 8 次截断长链；`max_attempts <= 1` 关闭额外救援轮，但不截断本轮后继。其余配置最多两轮瞬时故障救援，每轮重查准入；鉴权、真实额度与本请求削峰不作为救援重撞对象。

### 聚合入口：两个别名（2026-10-07）

| 入口 | 协议 | 覆盖的腿 |
|---|---|---|
| `smart` | OpenAI `/v1/chat/completions` | GPT-6.1 Terra → DeepSeek Flash（PAYG）；此协议入口不接 Google |
| `smart-cc` | Anthropic `/v1/messages` | tier 1 GPT-6.1 Terra → tier 2 Gemini 3.8 Flash High → tier 3 Antigravity Claude Opus 4.6 → tier 4 DeepSeek Flash（PAYG） |
| `gemini-cc` | Anthropic `/v1/messages` | 只走 Gemini 3.8 Flash High；没有 2.5 Flash 或 OpenCode Go 后备 |
| `opus-cc` | Anthropic `/v1/messages` | 只走 Antigravity Claude Opus 4.6，用于定向测试 |

⭐ `smart-cc` 按上述**四级**尝试；Opus 和 Gemini 分别以各自模型 ID 读取额度，不能据此推断 Google 内部计费或配额池完全独立。OpenCode Go 不在聚合候选里，只保留显式 `go` 别名。
`smart` 使用 OpenAI Chat Completions，而 Antigravity Claude Proxy 只提供 Anthropic Messages，所以 `smart` 不接 Google。
路由先尝试最低数字 tier；只有当前一档不可用时才下沉。GPT 档强制使用 `gpt-6.1-terra`，Google 档强制使用 `gemini-3.8-flash-high`；不在同一档放替代型号。
`priority` 只影响同一 tier 内候选排序；已有会话仍按 sticky 规则保留上游，避免无谓冷缓存。

**tier 4 是付费兜底，不是免费。** DeepSeek 官方按量计费，配置为 `billing: payg` + `last_resort: true`：
前者让成本记账与兜底告警照常生效，后者只解除路由准入——Plan 只要**因任何原因**不可用（额度耗尽或临时 cooldown），这一格都能接上，理由头为 `last-resort`。Plan 健康时它一步都不会上（有反向判据覆盖）。旧配置里那两个「free」是 OpenCode 的历史免费模型，一个已下线、一个对外部客户端 403，2026-10-24 已全部改指 DeepSeek 官方 `deepseek-flash`。

### 失败阶梯：一条请求最多会被救几次

客户端只有**本网关一个** `base_url`，所以这里任何一次 5xx 都等于整个会话卡死。按顺序：

| 情形 | 处置 | 理由头 / 日志 |
|---|---|---|
| 上游 400（额度耗尽裹在 400 里、地区封锁、模型下架、普通畸形请求） | **换下一条腿**；所有腿都 400 才把最后那条上游原话还回去 | `attempts` 里逐条带原话（客户端最终消息里也带，截 200 字） |
| 200 但只有 thinking、没有可见 text | **同一渠道加大 `max_tokens` 重试**（×4 → ×16），不换腿、不记渠道失败 | `empty_text` 且**不计熔断** |
| 最后一轮 assistant 带 tool_use、历史里却没有 thinking 块，而上游要求回传（DeepSeek `/anthropic`） | 出站前补一个**空** thinking 占位块（只补回传块，不伪造推理） | 渠道开关 `thinking_echo_required: true`，见下节 |
| 某条腿在冷却、其余腿刚好都失败过 | `last_resort` 腿即使自己熔断也放行一次 | `last-resort-forced` |
| 整条链选不出腿，但刚失败的腿是**瞬时类**（5xx/超时/限流/未知） | 界内救援：0.5 s、1.0 s 各重选一次（`RESCUE_RETRIES`），持久类（401/额度/模型下架）不救 | journal `全链不可用，…后救援 …` |
| 真的全灭 | 回 5xx，并**逐条打印落选理由** | journal `无可用渠道 alias=… session=…` |

覆盖：`test_plain_400_from_one_provider_fails_over_to_the_next` · `test_thinking_only_answer_is_retried_on_the_same_provider` · `test_last_resort_is_forced_when_every_other_candidate_is_cooling` · `test_transient_total_outage_is_rescued_instead_of_503` · `test_rescue_is_bounded_when_the_whole_chain_is_really_down`。

第一次使用前运行 `./gw.sh google-login`，在浏览器完成 Google 账号 OAuth；命令会在授权期间停代理，结束后自动重启。此代理仅监听 `127.0.0.1:8080`，API 与 Web UI 密钥保存在 `secret/antigravity/proxy.env`（权限 0600），Google OAuth 账户文件由 systemd 的 `UMask=0077` 保护。

**启用与否只看真实推理，不看模型列表。** `./gw.sh google-status` 会发一次最小 `/v1/messages`；列表 200 只证明账号读得到模型目录。

⚠️ **Gemini 系模型受出口地区约束。** 实测（2026-10-24，本机）：出口在美国机房时，`/v1/models` 正常、真实推理返回

```text
400 FAILED_PRECONDITION: User location is not supported for the API use.
```

同一账号、同一代理下 `claude-sonnet-4-6` 返回 200 ⇒ 不是 key 或代理链路故障。之后出口切到日本，真实推理与网关 `gemini-cc` 均 200，tier 2 才加回 `smart-cc`。如果节点换回不支持的地区，这条腿会再次 400；该错误已按「地区封锁、可重试」分类，请求会下沉到 tier 3，不会回给客户端。

**额度读数（2026-10-28 起不再盲）**：这条腿以前是 `windows: []`，网关对它零可见度，只能照抄上游那句 `Quota will reset after 2h0m0s` 把自己封死 2 小时。同一时刻 `GET /account-limits`（凭据是 `WEBUI_PASSWORD`，**与 `/v1/messages` 的 `API_KEY` 不是同一把**）曾显示 `gemini-3.8-flash-tiered` 剩余 100%、`isRateLimited=false`。这是旧模型的历史读数；当前配置只启用 `gemini-3.8-flash-high`，仍用 `format: antigravity_limits` + `live_readout: true` 读取该模型额度：

- `orchestra/quota/official.py::parse_antigravity_limits` 用 `limits[model].remainingFraction`（**剩余**）取反成仓内统一的 `percent`（**已用**），多账号取有读数的最高剩余比例，用于判断池中是否至少有一个账号仍有余量，不表示池总额度或当前账号余量；无效账号/缺该模型读数只算「没有读数」，不算 0%。⚠️ `modelRateLimits[model].isRateLimited` 不能当硬门禁：2026-10-28 19:57 实测同一响应报两个 Gemini 模型都被限 + reset 两小时，但逐个发真实 `/v1/messages` 都返回 200。配额缓存字段与实时推理可用性不一致；最终以真实请求结果为准。
- `router.on_error` 遇到上游说「额度耗尽」时，若实时余量仍有剩余且读数不过期 ⇒ 按瞬时容量短退避，不写成长额度封禁；额度读数与上游报错冲突时，真实请求会重新验证。
- 实时读数渠道的普通故障 breaker 冷却封顶 **120s**；但「还有余量 + 上游 400 `RESOURCE_EXHAUSTED`」不是普通故障：改判为内部 `CAPACITY_SHED`，本请求只尝试另一条模型腿、不在同一请求里重撞；两腿都失败时返回 **429 + `Retry-After: 5`**，避免 Claude Code 将次秒退避显示成 `0s` 后立刻重试。下一条新请求若正好撞上前一请求留下的 1s 短冷却，救援轮会等到冷却到期再试，⛔ 不因 `tried` 为空误报 503。读数缺失/过期或已达准入线时不作乐观改判，quota Retry-After 按上游封禁处理但最多 600s。
- **当前路由不配置第二条 Gemini 模型腿**：只使用五个账号上的 `gemini-3.8-flash-high`。额度或模型不可用时，`smart-cc` 可下沉到 tier 3 Opus；`gemini-cc` 本身没有备用模型，不会尝试 2.5 Flash。
- **Antigravity 偶发 OAuth 401**：代理返回精确文本 `Authentication failed. Make sure Antigravity is running with a valid token.` 时，识别为 token refresh 瞬态错误（≤120s cooldown，可切备份腿），不触发 900s 静态凭据 AUTH 熔断，也不发 `auth_failed` 告警。只有精确命中这句才降级；`Invalid or missing API key` 仍是 AUTH，避免把真正的配置错误伪装成容量抖动。
- `./gw.sh gemini` 只对 `antigravity_gemini`（Gemini 3.8 Flash High）检查生命周期；active 直接切换，短暂 cooldown 仍允许切换，明确耗尽/过期则拒绝并打印原因。
- 账号级会话粘滞的机制、验证和回滚见 [scripts/affinity-proxy.md](scripts/affinity-proxy.md)；会话身份沿用网关现有规则，首次启用无法恢复之前未记录的账号绑定。
- 旧可选代理的数值 `remainingFraction` 若非有限数，按未知处理，不夹成满额／零或参与分桶；
  全部未知时保留原选择器回退，已有绑定及旧版冷却语义不变。源码回归可运行
  `node --disable-warning=ExperimentalWarning --test tests/test_account_affinity_numeric.mjs tests/test_account_affinity.mjs`
  （从网关源码目录运行，仅临时 SQLite）。源码修复不会自动更新已构建或运行的代理，
  重建／部署仍遵守上述原流程及独立上线授权。

另：`gw.sh` 里所有本机探活都带 `--noproxy '*'` —— 环境变量指向的 Clash 收到指向自己 loopback 的请求会回 502，否则会把能用的通道读成坏的。

⚠️ 这条 Antigravity OAuth 是第三方非官方接入。Google 官方 FAQ 明确称第三方工具访问 Antigravity 违反其服务条款，并可能暂停或终止账号；代理自身也提示账号封禁风险。启用前应按此风险自行决定是否继续。参考：[Google Antigravity FAQ](https://antigravity.google/docs/faq/)。

两个名字是**协议边界**造成的，不是重复建设：路由第一关按协议过滤；Go 的 OpenAI 与 Anthropic 渠道分别接入对应别名，因此不能跨协议复用。

### 测试区与晋升（staging）—— 生产配置的唯一写者

⛔ **不要手改 `config/providers.live.yaml`，也不要为了生效随手重启网关。** 这个网关是
Claude Code 自己的上游，改错一次会话当场断。改动一律走测试区：

```bash
staging/stage.sh reset     # 从生产拉一份候选
… 改 staging/providers.candidate.yaml …
staging/stage.sh accept    # 确定性验收（mock 上游，零外网）
staging/stage.sh verify    # 8010 隔离实例 + 每个别名一次真实最小推理
staging/stage.sh promote   # 只有证据与当前配置/代码同版本才放行
```

隔离边界：候选配置、端口 8010、独立账本，与生产互不共享；`verify` 期间才存在。
晋升证据同时绑定 `candidate_sha256` 与 `code_sha256`（结论必须晚于被验证的那一版），
候选与生产一致时按**纯代码变更**处理（只做零停机重启）。详见 `staging/README.md`。

另外：网关端口由 `orchestra.socket` 持有，重启进程时端口不关闭（实测重启窗口内
400/400 请求成功）；`gw.sh on` 会写入精确的 `NO_PROXY`，避免客户端把 loopback 请求
交给本地代理（Clash 对 loopback 目标回 502 空 body）。

```bash
python -m orchestra.cli serve --config config/providers.live.yaml --port 8000
```

要真的用上它，客户端改两行 —— ⛔ 网关**不会**替任何人改 settings（这是原方案一最容易
炸的一环：一个正在跑的会话被改了配置，行为无法复现）：

```jsonc
// OpenAI 兼容客户端（opencode 一类）：base_url + 一个别名
{ "base_url": "http://127.0.0.1:8000/v1", "model": "smart" }

// Claude Code：~/.claude/settings.json 的 env 段
{ "ANTHROPIC_BASE_URL": "http://127.0.0.1:8000", "ANTHROPIC_MODEL": "smart-cc" }
```

⚠️ 两条**已经踩过的**坑：① 模型名必须是**别名**（`smart-cc` / `deepseek-flash`），
不是上游真名（`gpt-5.6-luna` 不是别名，直接发会 `400 未知 model alias`）。
② `~/.local/bin/claudex` 里有一行**硬编码** `--model gpt-5.6-luna`，它盖过 settings 的
`ANTHROPIC_MODEL` ⇒ 只改 settings 是假绿，两处得一起改。

⚠️ 代价：客户端从此**依赖这个进程还在跑**。没起网关就整条路断 —— 所以先在本来就依赖
本地守护进程的客户端（claudex 已经依赖 CPA）上切，别一上来就改全局 `~/.claude/settings.json`。

---

## 上线状态（2026-10-07）

### 两个 systemd user 单元

| 单元 | 端口 | 作用 |
|---|---|---|
| `~/.config/systemd/user/orchestra.service` | 8000 | 本网关，**enabled + active** |
| `~/.config/systemd/user/cpa.service` | 8317 | CLIProxyAPI（Plus / Codex OAuth），网关 `cliproxy_codex*` 两条腿的上游，**enabled + active**（2026-10-07 新建） |

```bash
systemctl --user status orchestra cpa     # 状态
systemctl --user restart orchestra        # 改完 providers.live.yaml 后重启
journalctl --user -u orchestra -f         # 每轮的选人理由都在这里
```

⭐ `orchestra.service` 的 `WorkingDirectory` 是**承重**的：`--ledger` 的默认值是
`$PWD/.orchestra/ledger.db`，换目录 = 换一个空账本（额度记忆 + 量化调度指针全丢）。
⚠️ 两个单元都**不写** `Requires=`：网关自己会挑渠道、自己会兜底，上游掉线时不该跟着停。

⭐⭐ **CPA 必须也常驻，否则 Plus 那几格会静默降级成付费**（2026-10-07 实测）：
`cpa.service` 起来**之前**打 `smart-cc`，200、不报错，但落点读数是
`deepseek_anthropic / payg-fallback`（账单走 DeepSeek）；`cpa.service` 起来**之后**同一请求
落在 `cliproxy_codex_anthropic / gpt-5.6-luna`。⇒ 判「Plus 那条腿活着没」只能看
`x-gateway-provider` / `/admin/health`，⛔ 不能看 HTTP 状态码。

⚠️ **兜底一旦被用过，这个 session 就粘在付费腿上了**（同批实测）：CPA 掉线时的一次
`smart-cc` 落到 `deepseek_anthropic`（`payg-fallback`），之后**同一 session** 即使 CPA 已恢复，
`x-gateway-reason` 仍是 `sticky:deepseek_anthropic` 而**不回** plan 腿；换一个新
`x-session-id` 立刻回到 luna。⇒ 排障时别拿旧 session 的读数判「上游还没好」。

### Super 多渠道会话入口：`./gw.sh super`

Super 新增**可选**的官方原生登录渠道；默认仍为 `gateway`，不替换现有 CPA/API 上游、
不调整 Super/Sub 池、优先级或费用策略。这里的 channel 是客户端接入方式，不是另建模型池。

```bash
./gw.sh super --list-channels                       # 接入类型与认证归属；不加载 live 配置
./gw.sh super --channel gateway --status             # 只报告客户端配置，不冒充网关探活
./gw.sh super --channel claude-official --status      # 原生认证状态；不调用模型，不输出身份/令牌
./gw.sh super --channel claude-official --login       # 显式运行官方 claude auth login
./gw.sh super --channel claude-official --cwd /path/to/project
./gw.sh super --cwd /path/to/project                 # 默认：继续使用网关 agentos-superior
# 指定模型、初始任务，或显式恢复原生会话：
./gw.sh super --channel claude-official --model opus --prompt '解释这个项目'
./gw.sh super --channel claude-official --resume SESSION_ID
# 无头模式保留官方 JSON 输出和真实退出码；任务是否完成仍须验收：
./gw.sh super --channel claude-official --print --prompt '解释这个项目'
```

安装后的等价入口为 `orchestra super ...` 或 `python -m orchestra.cli super ...`。
源码运行需已有网关依赖环境；若实例尚无 `.venv`，可用
`GW_PYTHON=/absolute/path/to/venv/bin/python ./gw.sh super ...`。
官方渠道不要求 `providers.live.yaml`、CPA、网关服务、jq 或 systemctl；本命令不启动服务。

- **官方原生渠道**：交接给未修改的官方 `claude`；客户端自行使用 `/login` 保存的订阅登录，
  或其原生支持的 `CLAUDE_CODE_OAUTH_TOKEN`。本网关不读取、存储或转发订阅令牌。
  普通启动前只查询 `claude auth status`，须明确为 `claude.ai` 或 `oauth_token`；
  未登录、Console/API 认证、未知/无效结果或超时均不提交任务、不自动改走 CPA/API。
  登录始终由官方流程完成；本网关不实现 OAuth 或接收账号密码。浏览器可临时把官方页面给出的
  回调码转交给官方 CLI，不保存输入，也不导出原生凭据。
- **仅本进程绑定**：通过官方 `--settings` 和子进程环境覆盖旧端点、key/helper、
  云提供商开关及模型映射；不写共享 settings、不复制凭据、不使用 `--bare` 或清空配置来源。
  原生权限、hooks、沙箱、托管策略与嵌套保护仍生效。托管策略优先，无法满足时由原生客户端拒绝；
  不保证穿透组织政策。HTTP 网络代理按宿主设置保留，它与模型 API 反代是两回事。
- **网关渠道**：仍请求本机 `agentos-superior`，CPA/API 等成员由既有配置决定；
  Haiku/fresh Sub 继续绑定 `agentos-subordinate`。已有 `on/off/switch` 行为不变。
- **官方模式的 Sub**：不继承本网关的 `agentos-subordinate` 模型别名；原生子 agent
  使用官方连接。需要异构 Sub 时显式复用 `./gw.sh sub --cwd ...`，不宣称同一进程内
  原生 Agent/Workflow 已实现父子独立认证与端点。
- **证据与恢复**：`--status` 的 `generation_verified=false` 永远不能当模型/额度验收；
  `authenticated` 只代表本次原生认证状态，不证明随后请求的实际网络落点。
  无头模式原样返回原生 JSON，退出 0 也不替代任务产物验收。没有跨渠道自动重放；
  恢复旧用法只需退出本次官方会话、重新 `./gw.sh super`，无需修改或恢复全局配置。

实现参考：[官方认证及优先级](https://code.claude.com/docs/en/authentication)、
[原生 CLI 参数](https://code.claude.com/docs/en/cli-reference)、
[会话级设置优先级](https://code.claude.com/docs/en/settings#settings-precedence)、
[订阅凭据使用边界](https://code.claude.com/docs/en/legal-and-compliance#authentication-and-credential-use)。
采用原生 CLI 与会话级覆盖，不复刻 OAuth、不添加虚构 HTTP provider，也不引入新的凭据库。
本地回归：`python -m pytest tests/test_super_session.py tests/test_sub_executor.py tests/test_offline_subagent_environment.py -q`。
这些合成客户端测试不代表真实订阅、模型调用或生产发布验收。

### 浏览器渠道与认证、统一目标及 Sub 派工

网关自身的首页 `/` 和 `/channels` 提供渠道目录、官方认证、目标登记和 Super/Sub 候选池编辑；
原运行看板保留在 `/dashboard`。页面不加载外部字体、脚本或分析服务。

- **浏览器登录**：本机访问，点击“打开官方登录”，打开官方授权页；需要时把官方回调码
  发送到正在运行的官方 CLI。无需手工启动 CLI，但服务器必须安装未修改的 Claude Code。
  浏览器托管登录当前需要 POSIX PTY；不支持时返回可操作错误，不影响其他网关入口。
  网关只中继该流程，不接收账号密码，不保存回调码、原始终端或订阅令牌。
  取消、超时、关闭服务会清理本次登录进程组；原生客户端自行保存认证结果。
- **候选与运行中分离**：登记目标、排序或保存池只更新既有候选配置，带 revision 冲突检查；
  不发布、不重启、不改现有会话。旧 alias 配置不会自动迁移。
- **统一目录入口**：`./gw.sh super --list-targets`；
  `./gw.sh super --target claude-personal --cwd /path/to/project`。
  `--target` 可配 `--config PATH`，模型和连接由目录决定，不与 `--model` 混用。
- **Sub 声明入口**：页面选择宿主及其连接后点击“查看派工声明”，或运行
  `./gw.sh sub --harness claude-code --host-channel claude-official --dispatch-plan`。
  声明只返回计划，`executed=false`，不启动任务或授予权限。
  同官方连接优先建议宿主原生 Agent / teammate；宿主负责实际调用。
  网关的 `sub` 命令实际使用独立无头 CLI 或已有 SeatMux ACP，不冒充宿主工具调用。
  Super 走 CPA 而 Sub 要官方订阅时，必须使用独立官方入口，不能仅凭同 harness 假定共用认证。

官方目标保留五字段契约；不含任何凭据，也不虚构 HTTP provider：

```yaml
execution_targets:
  claude-personal:
    agent: claude_code
    gateway: claude-official
    model: claude-opus-5-5
    account: {mode: configured, ref: claude-code}
    provider: null
```

能力为 `native_session`、`native_task`，可加入 Super 或 Sub 的 canonical 池。
HTTP `/v1/messages` 不运行官方订阅 CLI：混合池只使用 HTTP/ACP 兼容成员；
纯官方池返回 `409 native_session_required`，请用 `super --target` 或 `sub`。
原生-only 配置可以没有 HTTP providers；最小示例见
[`config/providers.native.example.yaml`](config/providers.native.example.yaml)。
Codex 已支持官方浏览器/设备码认证、原生直连与 `codex-gateway` Responses Super。网关仅接收显式 `store:false` 的完整历史请求，不代理 ChatGPT 订阅令牌，也不隐式翻译 Chat/Messages；Codex Sub 仍保留权限阻塞。示例见 [`config/providers.responses.example.yaml`](config/providers.responses.example.yaml)，完整边界见[原生连接与后端](docs/native-channels.md)。

认证 API 仅允许 loopback 客户端和本机 Host；写操作要求同源 Origin 与 JSON。
不支持将无访问控制的本机认证页面直接暴露公网。认证成功仍不等于真实模型请求验收。
页面初次打开只读取目录，不自动登录、查询凭据、执行模型或刷新其他渠道账号。

从 `orchestra/` 运行回归（每批最多三个文件）：

```bash
python -m pytest tests/test_official_channels.py tests/test_official_auth.py tests/test_super_session.py -q
node --test tests/test_channel_console.mjs
```

浏览器测试复用 `apps/web` 已安装的 Playwright 与 Chromium，使用合成 API；
PTY 测试使用合成官方 CLI。它们不代表真实订阅登录、模型推理或生产发布已完成。

### 客户端接线：`./gw.sh`（一键）

Claude Code 的接入**不走**任何第三方管理器，用本仓根目录的一个 shell 程序
`gw.sh`（2026-10-07，用户点名：「另写一个程序以能一键启动网关并让 cc 启用使用之」
「能不能弄一个一键的 sh 程序」）。

```bash
./gw.sh              # ⭐ 一键：起 cpa + orchestra → 等 /healthz 通 → 写 settings.json
./gw.sh on           # 同上（显式写出来）
./gw.sh off          # 只把 Claude Code 还原（⛔ 不动服务）
./gw.sh status       # 服务状态 / CC 现在指着哪 / 账本有没有待迁的旧键
./gw.sh restart      # 重启网关
./gw.sh ds           # 应急直连 DeepSeek 官方 API，四个模型角色一键切换
./gw.sh gemini       # 四个模型角色切到 gemini-cc（只走 Google Antigravity Gemini 3.8 Flash）
./gw.sh migrate      # 账本旧键并到额度主体上（停服务 → 备份+迁移 → 起服务）
./gw.sh log -f       # 跟日志
```

`gw.sh` 位于网关源码或部署实例根目录，操作其所在实例；不要把开发仓误当生产实例。
依赖：`bash` / `jq` / `curl` / `systemctl` / `python3`。生产配置、凭据、账本及服务单元
由实例单独管理，源码仓不包含它们。

~~写进去的就 9 个键（`ANTHROPIC_BASE_URL` + 四角色的 `*_MODEL` 与 `*_MODEL_NAME`），
haiku 走 `cc`（deepseek 快腿，小活别占 plan 额度）、其余走 `smart-cc`。~~
2026-11-12 订正：正常 `on` 管理 13 个 env 键：端点、四角色映射及名称、fresh Sub 模型及强制开关、
大小写 `NO_PROXY`。`switch new/old` 若已经在健康的目标网关，只刷新客户端绑定，不重复重启服务、
同步账本或重写单元；配置写入失败返回非零，不报告成功。

跨目录账本同步使用 SQLite 在线备份，不手工复制 WAL／SHM；覆盖前保存含已提交 WAL 内容的目标一致性备份 `ledger.db.bak-*`（新备份权限 `0600`）。数据库打开／备份失败或备份锁等待超时返回切换错误码 `5`，不继续变更服务或客户端设置；无来源账本、源目标同一本账明确跳过。备份操作的 BUSY 重试有 30 秒进度检查时限，不无限等待。此处是单个快照复制，不是两本账的合并，也不包含快照之后的新增写入；不能据此宣称活跃写入期间的切换无损。

服务单元备份失败返回 `6`，不写新单元；探活失败仅使用本次成功保存的单元备份，不误用旧尝试的残留文件。写回文件及发出重启请求不证明恢复健康，未验证时明确报告，不承诺原子回退或零 502。`switch new/old` 仍是需要单独授权的实例操作，不是源码验证步骤；本地回归不会执行真实切换。

Sonnet/Opus/Fable 走 `agentos-superior`；
Haiku 与 `CLAUDE_CODE_SUBAGENT_MODEL` 指向完整 `agentos-subordinate`。原生 Agent / Workflow
的 Messages 请求由异构入口按 canonical 顺序执行：Hydrogen 通过 SeatMux 的官方 ACP 会话连接，
客户端工具经 MCP 中继返回 `tool_use`，仍由调用方原生权限系统执行并交回 `tool_result`。
`targets.py` 的 HTTP projection 仅供 HTTP provider 连接使用，不再决定完整池的成员。
旧版一律 `409/task_dispatch_required` 的拒绝架构已从源码废弃；运行实例须经候选验证与批准晋升后生效。
同时写入 `CLAUDE_CODE_SUBAGENT_MODEL_FORCE=1`（要求 Claude Code >= 2.1.257）：
单独的 Sub 模型变量只是默认值，会被调用参数或 OMC agent 的 `model: sonnet` 等 frontmatter 覆盖，
而本机 Sonnet 映射到 Super。强制开关让 fresh 子 agent、teammate、workflow agent 使用该 HTTP 配置，
包括原本指定 Opus 的审验 agent；不修改模型池、付费兜底或工具权限。
原生 fork 和 `model: inherit` 的分叉 skill 仍使用主模型，不应把它们算成 fresh Sub。
新启动进程读取更新后的环境；既有会话是否已刷新须看实际子请求，不能仅凭文件值宣称生效。
`gemini` 旧 HTTP 档已退役，返回明确错误且不写配置；完整异构 Sub 派工（含 Hydrogen）使用统一任务入口 `./gw.sh sub --cwd "$PWD"`。`off` 逐键恢复原值（包括此前不存在的键），保留他人后续改动。
需要恢复旧的“Sub 仅为默认值”策略时，将两个配置入口的 FORCE 值恢复为 `0` 并重新应用；
保留 `CLAUDE_CODE_SUBAGENT_MODEL` 即可，不需要重启网关。

### Sub 执行：统一 `execution_targets` 目录

历史一次性迁移（已完成并拒绝再次使用）：旧 Gemini 槽位首次迁移使用 `staging/stage.sh accept` → `verify --unified-sub-migration` → `promote --unified-sub-migration`。此一次性范围严格比对所有保留 provider、Super、control、settings 与 SeatMux 连接不变，只放行既有槽位的四属性目录和 Gemini 替换；必须完成 CPA/官方 CLI 与 Hydrogen/agy 的真实文件工具任务。WK 未改动且实调受风控时只验证其 mock 映射，不重试或宣称健康，不使用降级批准。迁移完成后本范围拒绝再次使用，后续配置变更仍走普通发布门禁。

Sub 只有一个按顺序排列的统一任务池 `model_pools.agentos-subordinate`（当前生产顺序：`hydrogen4 → cpa-luna`）；每个目标由四项身份属性描述：`agent`、`gateway`、`model`、`account`（其中 `account.mode` 是选择策略，`account.ref`/`account_ref` 是稳定引用，不是本次任务实际选中的账号）。`execution_targets` 与 `model_pools` 是唯一配置来源；`targets.py` `derive_aliases` 只生成 HTTP provider 的连接投影；完整池的原生 Messages 执行直接消费 canonical 目标，不再被该投影裁剪。SeatMux 用官方 ACP + MCP 工具中继承接原生请求，不将 CLI 最终文本伪装为完整工具协议；单目标 HTTP alias 继续保留。WorkBuddy 及其网关（`workbuddy_hy4`、`workbuddy_ds_sg`、`wk-hy4`、对应 alias 与 Super 中的 WorkBuddy DS fallback）已按已批准计划移除（该删除范围仅限 WorkBuddy 及其网关，不删除 CPA、SeatMux 或其他保留模型；其独立 8788 服务与活动安装/状态目录已卸载，卸载前已保留私有离线回退备份，历史测试与失败证据保留）；Gemini（`hydrogen4`）通过 `SeatMux → agy` 完整工具执行，不是 Messages 模型，旧 Flash 别名不代表 Hydrogen。

**原生入口**：正常使用 Agent / Workflow，模型绑定仍为完整 `agentos-subordinate`，无需 Super 先遇到 409 再改走 Bash。原生桥接由网关持有，SeatMux `model-session` NDJSON 子进程持有账号租约和官方 ACP 会话；MCP 工具请求返回给客户端执行，`tool_result` 回送同一会话。桥接只挂载私有临时目录，不挂载用户项目、不自动批准业务工具。工具轮之间固定目标，正常结束、取消、空闲超时及关闭网关都会清理本次进程/租约。

客户端 custom `ToolSearch`、工具定义中的 `defer_loading` 和结果中的 `tool_reference` 在原生入口原样交给 SeatMux；引用只可展开启动时已声明的工具。工具轮之间仅改变 `cache_control`、`defer_loading` 或工具列表顺序，不会更换会话或工具身份；工具名称、schema、类型、集合和 `tool_choice` 的实际变化仍拒绝。服务端 BM25/regex ToolSearch 尚未实现，会在启动任何任务前返回 `400 unsupported_server_tool`，不静默回退。活动会话收到非法或不匹配的 `tool_use_id` 时返回 `400 invalid_tool_result`，不发送工具结果；使用原 `tool_use.id` 修正结果后，可继续同一会话而不重放任务。定向回归：`.venv/bin/python -m pytest -o addopts='' -q tests/test_native_messages.py`。

原生验收（父模型为本地 mock，子 Agent 经真实 SeatMux 使用现有 Plan）：

```bash
.venv/bin/python staging/verify_native_messages.py --output tmp/native-messages-client-receipt.json
```

要求官方客户端成功终态、没有权限拒绝、至少三轮真实 SeatMux 子请求，以及读取→写入→再读取的逐字文件一致（含末尾换行）。失败 JSON、stderr 与隔离网关日志会保留；不会自动启用付费或晋升生产。运行服务仍返回旧 `task_dispatch_required` 时，说明源码尚未部署，不能宣称生产已经修复。

**CLI 入口继续保留**：不带 `--model` 时按同一完整池做启动前选择；显式 `--model <target-id>` 仅用于固定单目标执行：

```bash
./gw.sh sub --cwd "$PWD" <<'TASK'
在这个项目中完成明确的独立任务；给出独占文件、必要背景和验收要求。
TASK

# 仅固定单目标用（不走完整池选择）
./gw.sh sub --model <target-id> --cwd "$PWD" <<'TASK'
明确指定单个目标执行独立任务。
TASK

./gw.sh sub --status   # 只读配置与既有历史，不提交任务
```

直接 CLI 开发 Sub 默认不批准 agy 原生工具。若用户已明确授权**本次新任务**所需的工具，可追加可重复的 `--allow-tool NAME`，例如 `./gw.sh sub --model hydrogen4 --cwd "$PWD" --allow-tool run_command`（任务正文仍从 stdin 输入；本机 agy 实测命令工具名为 `run_command`，不会把其他 CLI 的 `run_shell_command` 自动映射成授权）。仅按精确名称透传给本次 SeatMux/agy 的 `run`，不支持通配符、不修改配置或后续任务默认权限，也不向其他运行时授予权限。需要的工具名应以实际 `error.tool` 为准，不从命令标题猜测；已开始任务的 `permission_required` 仍保留错误，不能自动补授权后重放。未配置 SeatMux、非法名称、与 `--status` 同用或显式固定非 SeatMux/agy 目标时，在启动前明确报错。复用 SeatMux 既有 `--allow-tool` 与官方 [ACP 单次权限协议](https://agentclientprotocol.com/protocol/tool-calls)，不另建权限引擎；回归：`tests/test_sub_permissions.py`、`tests/test_external_sub.py`。

未传 `--model` 时，`gw.sh sub` 在启动前按 `hydrogen4 → cpa-luna` 顺序评估完整池，可跳过**明确未启动任务且不可用**的目标：SeatMux 原子选号返回 `no_eligible_account`，或入口未配置/无法启动时，继续尝试 `cpa-luna`，不要求所有账号都是新鲜零余额，也不因首项失败就让主会话接管。额度未知、过期或忙碌不等于耗尽，`selection.skipped` 保留实际错误而不是伪报额度耗尽；单独的只读快照也不能作为跳过依据。命中 `hydrogen4` 时由 SeatMux 现有 `run auto` 自行刷新过期官方配额并原子选号，不另新增选号器。显式 `--model <target-id>` 则直接固定该单目标。选定后按目标的 `agent`/`gateway` 进入对应完整执行器（CPA 的 HTTP 目标或 Hydrogen 的 SeatMux → `agy`）；**任务一旦开始执行，发生执行后失败、权限拒绝或超时都不跨目标重放**，也不自动付费 fallback。目标配置仍经既有候选发布流程晋升。结果 JSON 保留 `account/model/account_ref/native_exit_code/usage/error/duration_seconds` 以及 `requested_model/served_model/selected_account/seatmux_exit_code/channel/native_cli`；`served_model` 或 `selected_account` 缺失或为 `null` 时必须保持未知，不能从 `requested_model` 或配置的 `account.ref` 推断实际模型或实际账号。HTTP 原始 CLI 不提供 served/实际账号时保持 `null`。成功还须外层命令退出 0、`status=success` 和有效响应/产物。SeatMux ACP 另须 `seatmux_exit_code=0`、`protocol=acp`、`auth_method=oauth-personal`、`stop_reason=end_turn`、无 error/权限拒绝，且 `process_cleanup=exited` 配 `native_exit_code=0`，或 `process_cleanup=terminated` 配真实 `native_exit_code=-15`（受控 SIGTERM）；不能把任意负退出当成功或伪造成 0。legacy 单次 CLI 与 Claude Code 仍须原生退出 0；命令失败保留诊断。

**给 Super 的并行派工方式**：在同一轮工具调用中，为每个独立任务分别调用 `Bash`，命令仍是上面的默认 `gw.sh sub --cwd ...` heredoc，设置 `run_in_background: true`；各任务独占可写文件范围或使用各自项目目录，stdout JSON 与 stderr 分开保存。等待原生完成通知再读结果，逐项核对真实产物，不轮询后台文件，不把状态查询当任务，不另建队列或调度器。明确只用 Gemini 时固定 `--model hydrogen4`；只用 CPA/Luna 时固定 `--model cpa-luna`。agy 每账号的 `max_parallel=0` 明确表示 unlimited（不设账号级任务并发上限）；正整数是用户主动设置的限额，不设 2/4/8 硬上限。使用活动 SeatMux 的 `accounts set-parallel NAME unlimited` 设置，恢复时传正整数，降低不杀在途任务。原子租约仍保证登录/核验维护独占，每任务私有会话视图保留 OAuth-only；这不是全池或机器的总并发限制，也不能只改数据库或 UI 数字。运行时 CPU、可用内存、swap 和官方额度仍决定本轮实际并发。

派工规程的源码为本仓 `.claude/skills/agentos/SKILL.md`，用户安装投影为 `~/.claude/skills/agentos/SKILL.md`。平台入口见仓库根 README，兼容宿主见 `AgentOS/docs/USER-HOST.md`。更新本仓后部署到实例，不直接维护安装副本，不改全局 settings/hooks 来替代任务入口。

`/admin/external-sub` 与看板的外部任务区只读白名单元数据（SQLite `mode=ro`），不启动任务、不刷新厂商额度、不读取凭据、prompt 或 response。快照按 `observed_at`/TTL/重置时间区分新鲜、过期、未知；入口就绪不代表配额、认证或真实生成成功，当前原生任务活动在账号租约不含模型时仍未知。页面和状态 GET 禁缓存，失败只标未知，不回灌旧响应。

Bash 启动的 `claude -p` 是独立主会话，**不会**因
`CLAUDE_CODE_SUBAGENT_MODEL` 自动选择 Sub；原生 Agent / Workflow 通过完整池的 Messages 桥接使用 SeatMux；独立 CLI 完整任务可使用 `./gw.sh sub --cwd "$PWD"`。仅明确固定 HTTP 目标时使用其单目标 alias，不拿它替代完整池。
不要为普通任务随意附加很小的 `--max-turns`；只有明确需要硬预算时才设置。
保留退出码、stdout 的 JSON 终态、stderr；`error_max_turns` 表示预算耗尽，超时终止和上游
403/额度耗尽则是不同失败，不能吞掉退出码或无限重试。非交互任务显式用 `/dev/null` 作为 stdin，
避免等待父会话输入。若客户端拒绝嵌套启动，停止该派工并报告具体阻塞，不移除保护、扩张权限或换工具绕过。
`unrecognized_model` 对网关别名可能只是警告，不可单凭它判定失败。

复现与验收（本地假上游、临时 HOME、零真实推理费用）：

```bash
.venv/bin/python -m pytest -q tests/test_cpa_ops.py tests/test_gateway_only_restart.py
.venv/bin/python staging/verify_subagent_models.py
```

后者运行真实 CLI，分别断言默认模式子请求为 Super、FORCE 模式子请求为 Sub、主请求始终为 Super。
它不是轮数预算测试；历史日志中的 `error_max_turns`、上游配额、鉴权与真实推理质量
不在该离线验收范围内。
优先级依据：[官方子 agent 文档](https://code.claude.com/docs/en/sub-agents#choose-a-model)；
历史版本差异参考 [upstream issue #85592](https://github.com/anthropics/claude-code/issues/85592)。
采用原生 FORCE，不维护插件缓存补丁或自制模型拦截 hook。

应急直连：`./gw.sh ds` 复用 `~/.claude/schemes.json` 中已配置的 `cc` 方案，先校验
其地址为 `https://api.deepseek.com/anthropic`、四个角色均映射 `deepseek-flash` 且密钥已配置，
再由方案管理器备份并写入 `settings.json`。2026-11-10 补：方案管理器只写四个角色，
`ds` 随后用同一份 mapping 同步 `CLAUDE_CODE_SUBAGENT_MODEL` 并回读校验——
否则 fresh Sub 仍拿 `agentos-subordinate` 打官方端点，必然 400 unsupported model。
该写入是逐键合并，保留其余设置；回归见 `tests/test_cpa_ops.py` 的 `gw_ds` 用例。这会绕过网关聚合，直接使用 DeepSeek 官方接口；
恢复聚合模式运行 `./gw.sh on`。~~只对新会话生效。~~ 2026-11-10 订正：配置立即写入，
运行中的会话用 `/model sonnet`（或对应角色）重新选择即可热切换，不要求重启，也不因有活跃会话而拒绝。
该快捷操作管理全局 Claude Code 的四个角色，
不改独立的 `claudex.settings.json`。

`./gw.sh on` 管理的正常模式下，⛔ **不碰 `ANTHROPIC_API_KEY`**：网关不校入站 key
（全包无 `x-api-key`/`Authorization` 处理），碰它只会把一把真 key 无谓地搬来搬去。
其余一切（权限、主题、`autoMode`、`CLAUDE_CODE_MAX_CONTEXT_TOKENS`…）原样不动。

**热切换实测（2026-11-10，Claude Code 2.1.322）**：仅用临时 HOME/settings 与两个本地假上游，
同一个原生 CLI PID 在公开 `set_model("sonnet")` 控制请求后，实际请求由
`offline-before`/旧端口切为 `offline-after`/新端口。证据：
`staging/results/claude-hot-switch-endpoint-20261110.log`；可重跑
`python3 staging/results/verify-hot-switch-20261110.py`，不调用真实模型、不修改全局 settings。
这是“写配置 + 会话重选模型”的验证，不代表 shell 命令能代替用户操作正在运行的 `/model` UI，
也不改变已在途请求。`gw.sh` 临时 settings 往返与共享键保留的回归在 `tests/test_cpa_ops.py`。
回退实现时恢复该次 `gw.sh`/`switcher.py` 差异；不要用整份旧 settings 覆盖共享配置。

**Gemini 旧 HTTP 模式已退役。** `./gw.sh gemini` 和 `google-status` 不再生成或探测 CPA Gemini 路由；默认完整池派工使用 `./gw.sh sub --cwd "$PWD"`，仅需固定进入 SeatMux/`agy` 时才使用 `./gw.sh sub --model hydrogen4 --cwd "$PWD"`。`on`/`off` 保留原有共享键合并与逐键恢复语义，不因选择 Sub 目标改写 Super。

⭐⭐ **两条硬约束，都是 2026-10-07 实测踩出来的**：

1. **网关是「本会话自己的上游」** —— 先切 CC、再去停/重启网关，等于拿自己的通话线路
   施工（实测：为迁账本 `stop` 服务，会话当场没上游）。⇒ 顺序**只能是「服务先通 →
   再切 CC」**，所以 `on` **等到 `/healthz` 200 才写 settings.json**，起不来就一个字
   都不写 —— 切到一个连不上的端点，表现是「CC 直接不能用」，不是「变慢」。
2. **`settings.json` 是共享件** ⇒ 写前备份到 `~/.claude/backups/`，并把「写了什么 /
   原来是什么」记进 `~/.claude/.gw-launcher.json`；`off` 还原前**逐键核对现值是不是
   仍是自己写的那个**，被别人改过就跳过并告警（⛔ 不覆盖别人的改动）。
   `null` ＝ 该键**原本不存在** ⇒ `off` 要把它**删掉**，不是留一个空串。
   实测往返：`on` → `off` 之后 `settings.json` 与改前**逐键相同**（JSON 逐键 deep-equal）。

⚠️ 两条客户端都接网关、都吃同一个 `smart-cc`（2026-10-07，用户点名要的）：全局 Claude
Code 走 `./gw.sh`，`claudex` 用自己的 `~/.claude/claudex.settings.json`（⚠️ 它**不在**
`gw.sh` 管辖内，`off` 不会动它）。

| 客户端 | 指向 | 状态 |
|---|---|---|
| `~/.local/bin/claudex` + `~/.claude/claudex.settings.json` | `http://127.0.0.1:8000` / `smart-cc` | ✅ 实测（`claudex -p` → `CLAUDEXOK`） |
| 全局 Claude Code（`./gw.sh`） | `http://127.0.0.1:8000` / `smart-cc` | ✅ 实测（`claude -p` → `GOCC`，落 `go_deepseek_flash_anthropic__opencode-go3`）；`on`/`off` 往返实测 |


⭐ 应急通道是另一套：本机还有个 `scheme` 方案管理器（`~/.claude/scheme`，方案 `cc` ＝
DeepSeek 直连）。它**只管直连那一侧**，⛔ 没有、也不要往里加网关方案（2026-10-07
用户裁定：「没必要接入这个什么 scheme，只有我应急才会用这个」）。两者都写
`settings.json`，同时用会互相盖 —— 用哪个就只用哪个，别再手改那个文件。

### 历史快照：2026-10-07 的旧路由（已被上方当前路由取代）

以下表格与其后旧实测记录仅用于追溯当时配置，不代表当前候选或生产路由；当前模型约束以本 README 前面的路由表和 `providers.live.yaml` 为准。

⭐⭐ **当时的 `smart-cc` 路由 —— 5 条腿**（2026-10-07 实测订正）：

| 腿 | 协议 | 档 |
|---|---|---|
| `cliproxy_codex_anthropic` / gpt-5.6-luna | anthropic | plan（Plus/CPA） |
| `go_deepseek_flash_anthropic__opencode-go` / deepseek-v4.1-flash | anthropic | plan（Go，池展开；**当前池内只有 1 个 active 账号**） |
| `antigravity_gemini` / gemini-3.8-flash-tiered | anthropic | plan（Google/Antigravity，tier 2） |
| `deepseek_anthropic` / deepseek-flash | anthropic | **PAYG 兜底**（DeepSeek 官网，`last_resort`） |

⭐ **早先「Go 只有 OpenAI 方言、进不了 cc」是错结论**（只测了 `/v1/chat/completions`）。
实测 `POST https://opencode.ai/zen/go/v1/messages` + 头 **`x-api-key`** → **200，标准
anthropic 形状**（`type: message` + `thinking` 块）。用户原话「把 go 的网址和密钥直接接上
cc 就能用」是对的。网关的 `AnthropicAdapter` 本来就发 `x-api-key`，所以只差**加一条
anthropic 协议的渠道**（`go_deepseek_flash_anthropic`，同 base_url、独立 cache_domain）
—— **不需要 LiteLLM、不需要跨协议转换**。

⚠️ 因为 Go 有未用额度（`pacing_debt` 给 fixed 窗欠用的渠道更高分），**现在的首选是 Go**，
Plus(luna) 与 deepseek 都排在它后面 —— 这也顺带治好了早先那个分类器超时（首选从慢的
luna 变成快的 Go）。想让 cc 回到 deepseek 直连，把 `smart-cc` 换成 `cc` 别名即可。

⚠️ **已修（账本待迁）——「一个账号一份额度」**：原先同一 Go 账号的 openai 腿与 anthropic 腿
**额度账本各记一份**（账本按 provider id 组织），而上游给的是同一份额度 ⇒ 每条腿只看得见自己
那一半用量、**双双低估**，闸门迟迟不关，靠上游 402 兜底（实测：账号 opencode-go2 的 anthropic
腿记 `0.418862`、openai 腿记 `0.0005706`，真实是两者之和）。
2026-10-07 改成按**额度主体**记账（`ProviderSpec.ledger_key`，池展开时填账号 slug）：
两条腿共用一本账。**只动记账** —— 粘滞 / 熔断 / 排除集 / 协议过滤 / 响应头仍按**腿**
（那是「哪条腿」）。落点在 `types.py`（新字段+property）、`pool.py`（`quota_key=a.slug`）、
`quota/manager.py`（读写的 6 处）、`lifecycle.py`（预测/payg 日耗）、`control.py`（池级 ETA
**要按账本键去重**，否则同一账号被数两遍）、`router.py`（429 标记记到账号上）。

旧账要搬一次（**合并**，不可逆 ⇒ 命令自己先做一致性备份）：

```bash
./gw.sh status            # ⭐ 先看：它会列出账本里还剩几个旧键
./gw.sh migrate --dry-run # 只打印映射，不碰账本、不动服务
./gw.sh migrate           # 停 orchestra → 备份+迁移 → 起回来（第 3 步在 finally 语义里，失败也起）
```

⚠️ **跑之前先确认自己不在网关上**（`gw status` 会直接告诉你 CC 现在指着哪）——
在网关上做这次置换，就是拿自己的通话线路施工。顺序是「先离开网关，再迁账本」。

`migrate-ledger --dry-run` 使用 SQLite `mode=ro` 读取已有账本，不创建目录／数据库、升级 schema 或切换 journal mode；正常迁移仍先做一致性备份，命令各返回路径关闭连接。只读账本缺失时失败，不偷偷创建空库；SQLite 原生只读连接拒绝写入。

验收判据是「并完之后**从任一条腿读出来**的用量 == 目标主体原有用量 + 待迁各腿原有用量」，包括未过期冻结（命令逐主体打印
`✅ <账号>: 账本 X == 原主体 Y + Σ腿 …`）—— ⛔ 不是「总额不变」：`UPDATE` 一个文本列保住
`SUM(amount)` 是恒真的，那种核对什么也没验。回退 = **恢复迁移前的备份**（路径在输出里），
⛔ 不是把命令反着跑（合并之后分不回哪条腿花了多少）。

⭐ **早先「分类器会被 luna 拖超时」的结论是错判**：那次是刚 `start cpa` 的**冷启动**（luna
冷调用 6.5s）。稳态 luna 是 1.4–4.1s，改指网关后多个 Edit/Write 连续成功（含网关重启后）。
残留风险：CPA 重启后的**头一次**调用仍 ~4–6s，那一瞬间分类器可能超时，之后自愈。

### 回退

```bash
cp -p ~/.claude/settings.json.bak-20261007-gw          ~/.claude/settings.json
cp -p ~/.claude/claudex.settings.json.bak-20261007-gw  ~/.claude/claudex.settings.json
cp -p ~/.local/bin/claudex.bak-20261007-gw             ~/.local/bin/claudex
systemctl --user disable --now cpa.service             # 只想退回「CPA 由 claudex 按需拉起」
```

### 上线验收读数（2026-10-07）

```bash
curl -s localhost:8000/admin/health   # breakers 全 closed
curl -s localhost:8000/admin/models   # smart = go + luna + ds；smart-cc = go + luna + gemini + ds
```

| 入口 | 实测落点 |
|---|---|
| `smart` | `go_deepseek_flash__opencode-go / deepseek-v4.1-flash` 200 |
| `smart-cc`（新 session） | `cliproxy_codex_anthropic / gpt-5.6-luna` 200；SSE 流式 + `tool_use` 形状正常 |
| `gpt` / `luna` / `sol` / `gpt6` | `cliproxy_codex` 200（gpt-5.6-luna / luna / gpt-5.6-sol / gpt-6.1-sol） |
| `claudex -p "Reply with exactly: CLAUDEXOK"` | 200，落 luna |

---

## 接真实渠道

拷 `config/providers.example.yaml`，只填**环境变量名**，⛔ 永远不要把 key 写进配置：

```yaml
providers:
  plan_team:
    adapter: anthropic            # 或 openai_compatible
    base_url: https://api.anthropic.com
    api_key_env: TEAM_KEY         # ← 名字，不是值
    cache_domain: team_workspace  # ← 缓存隔离域，同一个订阅/组织填同一个值
    billing: plan                 # plan | payg
    windows:
      - {name: 5h,  seconds: 18000,  limit: 2000000, mode: rolling}
      - {name: 7d,  seconds: 604800, limit: 10000000, mode: fixed}
    models:
      claude-opus-4-6:
        capabilities: [tool_calling, vision, reasoning]
        context: 200000
```

Agent 侧只要把 base_url 改成 `http://127.0.0.1:8000`，其它什么都不用动。

### 代理是**按渠道**的，不是全局的

`config/providers.live.yaml` 里每条渠道自己声明 `proxy`，三态：

| 写法 | 含义 |
|---|---|
| 不写 | 用 `settings.proxy` |
| `proxy: http://127.0.0.1:7890` | 这条渠道走它 |
| `proxy: none`（或 `off`/`false`/`""`） | **强制直连**，压过全局 |

中间那一档不能省。实测（2026-10-06，本机）：`api.openai.com` 直连 `Errno 101`，
必须走代理；`api.deepseek.com` 直连 332ms、走代理 475ms；本地假上游更要直连。
**一个全局开关必然坑掉至少一边** —— 这是被实测逼出来的字段，不是预留的灵活性。

### `base_url` 只写到主机根

适配器自己拼 `/v1/chat/completions`。写 `https://api.openai.com/v1` 会拼成
`/v1/v1/chat/completions`，报 404 —— 而且是在**调用时**才报。

### 渠道可以自带出站头（`headers`）

有些渠道要求每个请求带自己的头，缺了直接 400。值里的 `{session_id}` 在出站时
换成网关本次的会话 id —— **Agent 侧什么都不用做**：

```yaml
    headers:
      x-opencode-session: "{session_id}"      # 缺了上游报 MissingSessionID
      User-Agent: orchestra/0.1 (coding-agent gateway)
```

规则三条：只放**协议要求**的头（⛔ key 永远走 `api_key_env`）；鉴权头在最后盖上去，
所以配置里写 `authorization` 也盖不掉真 key；替换后为空值的头**丢掉而不是发空串**
（发空串是向上游声称"这是一个会话"，会得到一个更难查的报错）。

### 要求回传 thinking 的渠道（`thinking_echo_required`）

DeepSeek 的 `/anthropic` 端点要求：**thinking 模式**下最后一轮 assistant 带
`tool_use` 时，这一轮的 `thinking` 块必须原样回传，否则

```text
400 invalid_request: The `content[].thinking` in the thinking mode must be passed back to the API.
```

会话从别的渠道切到这条腿时，那一轮的 thinking 块**本来就不在这条腿上**（那一轮不是
它答的，或客户端把签不过的块丢了）⇒ 每次切过来都吃一发 400，整条兜底链白跑。
实测（2026-10-29 journal，`alias=smart-cc`）：08:04~08:08 连续 400，客户端最后只看到
`deepseek_anthropic: invalid_request`。

开关写在渠道上（只有这类上游需要；Anthropic 官方会**校验签名**，⛔ 不能全局开）：

```yaml
  deepseek_anthropic:
    thinking_echo_required: true
```

打开后 `providers/anthropic.py::repair_thinking_history` 在**出站副本**上补齐：

- 最后一轮 assistant 含 `tool_use`、没有 `thinking` 块 ⇒ 在最前面补一个
  `{"type":"thinking","thinking":"","signature":""}`。上游只校验「有没有这一块」，
  空串照收；`thinking` 留空是**有意的** —— 原始推理拿不回来，也不伪造。
  下一轮上游给出真 thinking 后，历史自然就补回来了。
- 更早的 assistant 轮**不动**（实测上游不报错，改了只会丢 cache 前缀）；
  整条消息以 assistant 结尾（预填充续写）也不动。
- `redacted_thinking` 一并摘掉：该端点认不出这个块类型（实测 422 unknown variant）。

对照证据（同一条请求、同一上游，两个隔离实例，2026-10-29）：

| 实例配置 | HTTP | 说明 |
|---|---|---|
| 开关关（= 事故当时的配置） | 400 | `The content[].thinking … must be passed back` |
| 开关开（本次修复） | 200 | `deepseek-flash` 正常给出 thinking + 可见 text |

覆盖：`tests/test_thinking_echo.py`（出站 JSON 逐块断言）+ `test_gateway_e2e.py::test_thinking_echo_is_repaired_before_the_leg_rejects_it`（假上游按同一判据真的会拒，关掉开关即 400 —— 这是那条用例的否定判据）。

### 窗口的单位由 `meter` 决定

`meter` 是每 token 的单价。配了它就等于把窗口的单位定成**钱**（美元），
于是同一个 `limit` 字段在三窗里的含义是「5 小时最多花 $3」。

**`limit` 和 `meter` 必须一起给**：只给窗口不给单价，单位就是 token，
`limit: 3.0` 会变成"3 个 token"。

### 一个账号只有一份额度：账号池（`pool:`）

一个 provider 只声明一把 `api_key_env` —— 也就是**一个账号、一份额度**。
而 OpenCode Go 的额度是**按账号**给的（5h = 月限的 20% / 周 50% / 月 100%）
⇒ 多账号就是多份额度。声明一个 `pool:` 段，网关会把列出的模板渠道**按账号
展开成 N 份**，每份是自己的 provider id、自己的 key、自己的 `cache_domain`：

```yaml
pool:
  accounts_file: /path/to/private/accounts.json
  providers: [go_glm_5_3, go_kimi_k3]     # 要展开的**模板** provider id
```

展开后 `go_glm_5_3` 变成 `go_glm_5_3__opencode-go` / `go_glm_5_3__opencode-go2`，
别名（`smart` / `go`）自动跟着展开，模板原有的先后次序不变。

**`cache_domain` 必须随账号变，这不是洁癖**：上游的 prompt cache 是按账号隔离的，
两张账号共用一个 domain 时，粘滞会把「换到了另一个账号」读成「没换」。

⚠️ **展开是替换**：模板渠道本身从候选里删掉，所以填进池子之后那个
`GO_KEY` 环境变量**不再被读**（key 从池文件来）。要回退到单 key：删掉整个
`pool:` 段即可，行为与从前逐位相同。

⚠️ **池空了就不发车**：文件不存在、或一条 `status: active` 都没有 ⇒ **拒绝启动**。
⛔ 不静默退回模板渠道 —— 那等于拿一个池子不知道的账号去答题，
**答对了，但记在别人账上**。

同一把去除首尾空白后的凭据不能出现在两个不同 slug 的 `active` 登记中，否则拒绝加载，错误只指出冲突 slug、不输出 key。非 active 历史记录继续保留，加载器不修改账号文件；请通过原账号生产者解决登记冲突，不复制凭据来扩大容量。不同 key 本身也不证明对应不同真实账号或独立官方额度，实际身份与额度仍以上游事实为准。

池文件里有**明文 key**（按用户要求不加密，网关要直接拿它发请求），保存在 `toolbox/secret/opencodego/accounts.json`，权限 `0600`；其他服务 API key 按服务分别存于 `toolbox/secret/<service>/orchestra.env`。格式：

```json
{"version": 1, "accounts": [
  {"slug": "opencode-go", "label": "opencode-go",
   "workspace_id": "wrk_…", "api_key": "sk-…", "status": "active"}
]}
```

`slug` 会进 provider id 和 `x-gateway-provider` 响应头 ⇒ 必须纯 ASCII。
只有 `active` 的账号进池子，非 active 的条数会被计成一个**读数**（见下），
而不是悄悄消失。当前 OpenCode Go 池只启用最初通过 Google 创建的 `opencode-go`；
其他账号保留记录但标为 `deprecated_no_renewal`，不参与路由且不再续费。`import-accounts`
会保留已有账号状态，不会因重跑而重新启用这些账号。

⚠️ **模型 id 会被上游静默下架（2026-10-28 踩过）**：`deepseek-flash` 被上游改成
`deepseek-v4.1-flash`，旧 id 返回 `410 Model deepseek-flash has been deprecated. Use
deepseek-v4.1-flash instead.`。当时 410 落在 `UNKNOWN` 类里 —— 它可重试、**但计入熔断**，
于是三次命中就把这条腿打进冷却，表现就是「Go 明明有额度却直接落到第四档 PAYG」。
现在两处都改了：配置里换成新 id；`quota/collectors.py` 把 410 与
「`has been deprecated` / `has been retired` / `model has been decommissioned`」
判为 `MODEL_UNAVAILABLE`（可重试、不计入熔断，会立刻换腿）。
⛔ 提示词只认「模型」作主语的写法：裸 `deprecated` 会把「某参数已废弃」这类**请求侧** 400
也吞进来（`test_unrelated_deprecation_wording_does_not_widen_the_model_hint` 钉住这一点）。

### 往池子里加账号：`import-accounts`

账号材料由实例通过 `GW_ACCOUNTS_MD` 指定，默认读取 `$XDG_CONFIG_HOME/orchestra/accounts.md`（未设置 XDG 时使用 `~/.config`）。池文件可通过 `GW_ACCOUNTS_FILE` 指定。私有材料不进仓库，目录权限 0700、文件 0600。
它是一张 markdown 表，多一行就多一个账号：

```bash
python -m orchestra.cli import-accounts            # 台账 → 池文件（幂等，可反复跑）
python -m orchestra.cli import-accounts --dry-run  # 只算不写
```

- **按表头名读列，⛔ 不按列号**。台账是人手改的，中间插一列「付款状态」就会把后面
  所有列号推移一格 —— 按列号读会**静默**把密码那一格当成 key 写进池子。错的 key
  不报错，它只会让一个账号在轮换里被反复选中、然后反复失败。
- **去重按 key 逐字符**，所以重跑不会重复加，人工建的主账号也不会被动。
  没有新增就**不写盘**（不改 `generated_at`、不留备份）—— 否则「文件被动过」这个
  信号会被每次空跑淹没。
- **「表没找到」与「表里 0 条」分开报**：前者是台账被改名/拆走（不可估，去看那份
  文档），后者是账号还没注册到取 key 那一步（未检出，什么都不用做）。
- **导入不联网校验 key**。key 好不好用由 `probe` 报 —— 它走的是和真实调用同一条
  出网路径；在这里另造一套校验只会得到「probe 通、实际调用不通」的假绿。
  **2026-11-10 修复**：CPA 探测按已声明账号发送 `prefix/model`，公开模型名不变；
  一个账号失败后在同一总期限内尝试其余已声明账号，JSON 保留 `account_attempts`。
  单次输出预算为 1024，复用底层 IR/codec 验证可见文本；HTTP 200 但只有 thinking
  或非模型响应不算通过。有效正文的可选 usage 若有计数转换错误，只报告“费用未知”，不丢掉整批诊断、不按零实测，也不为此再探其他账号；缺失 usage 的原有未知语义保留。探测成功仅指本次物理请求有有效正文，不证明完整用量、真实业务成果或原生权限状态。任一渠道失败时，普通/JSON 输出都返回非零退出码。
  例如 `python -m orchestra.cli probe --config config/providers.live.yaml --provider antigravity_gemini --timeout 30 --json`。
  `probe` 直接验证物理渠道，不证明生产 breaker 已放行或原生 worker 已执行；后两者分别看
  `/admin/lifecycle` 与执行收据。它不修改生产路由或清除冷却；账号服务停用/风控须按上游原始原因处理，不盲目换号。
  撤销本修复时还原 CLI 探测变更及本段说明；不要删除原始测试读数。
- 导入出来的账号一把 key 一个 slug（`opencode-go2`、`opencode-go3`…），**不回收**
  用过的号：slug 进 provider id 与 cache_domain，账本按它归档。
- ⭐ 上游还有一步是**账号侧的设置**，导入和 probe 都代替不了它：OpenCode 的
  workspace 里 Privacy/Regions 不选 `Global` 时，Go 模型一律 **400**
  `This Go model requires Global regions…`。这种账号**不要留在池子里**：400 属于
  「请求本身错」，网关**不会**换渠道重试 —— 它一旦被选中，这次请求就直接失败。
  把 status 改成 `active` 以外的值（`check` 会把它报成「非 active 被跳过」）即可。

配没配池子、展开成几个账号、有几条被跳过，都在 `check` 里读得到：

```
$ python -m orchestra.cli check --config config/providers.live.yaml
配置：config/providers.live.yaml
providers：8  aliases：6
账号池：/path/to/private/accounts.json  ⇒ 当前 Go 账号池

$ # 池子里多账号（或用 --data-dir 指向一个多账号的沙箱库）时长这样：
账号池：…/gateway_accounts.json  ⇒ 2 个账号（opencode-go, opencode-go2），另有 1 条非 active 被跳过
```

### CPA 账号：以平台为准的双向镜像（2026-11-20）

代理平台（CPA）是账号的**唯一事实源**。网关不再需要人工追着账号清单改 YAML：

```yaml
cliproxy:
  group: codex
  accounts:            # 手工补充层（可空）；文件被删/禁用后同样不再生效
    c-51498e0d95d39d35: codex-9b8787a1-...-plus.json
  discover:            # 每个官方额度周期（默认 300s）同步一次
    provider: codex    # 匹配 CPA auth-files 的 provider
    # model: gpt-6.1-sol   # 可选；缺省取该组唯一模型，用于 excluded_models 过滤
```

- **新增 = 同步加入**：CPA 上出现新的、未禁用的 Codex 账号，下一轮同步会自动
  补齐与 runtime 同规则派生的路由 `prefix`，再加入可用池，**无需重启 CPA**。
  默认同步周期为 300 秒（另加本轮管理接口/额度采集耗时）；也可用下方刷新接口立即同步。
  前缀通过 CPA 原生 `PATCH /v8/management/credentials/fields` 登记，由 CPA 自己
  更新内存及持久化；网关不直接改写 token 文件，避免覆盖并发刷新的 OAuth 凭据。
  前缀登记失败时保留错误状态，不把不可寻址账号宣称为已接入。
  其他类型账号仍须由平台提供合法 `prefix`；不自动修改它们的 OAuth 元数据。
- **删除/禁用 = 同步删除**：每轮成功同步**整体替换**该组镜像；被删或被禁用的账号
  立即退出选择，手工层里指向它的旧条目也一并剔除（`dropped`）。
- **手工加账号**：`cliproxy.accounts` 或 CLI 写入手工 overlay。overlay 默认在
  配置文件同目录的 `cpa-accounts.manual.json`，可用
  `settings.cpa_accounts_file` 改路径。前缀从 auth JSON 的 `prefix` 读取
  （Codex 文件缺失时按 materialize 同一规则派生）。

```bash
python -m orchestra.cli cpa-accounts list --config config/providers.live.yaml --live
python -m orchestra.cli cpa-accounts add    --config config/providers.live.yaml \
  --group codex --file codex-xxx.json
python -m orchestra.cli cpa-accounts remove --config config/providers.live.yaml \
  --group codex --prefix c-xxxx
```

查看运行期镜像（不含文件名/邮箱，只看 prefix 与状态词）：

```bash
curl -s localhost:8000/admin/cpa-accounts
curl -s -X POST localhost:8000/admin/quota/refresh   # 立即同步账号 + 重拉额度
```

- 状态词 `ok(N)` 表示本轮成功；`cached` 表示本轮未同步、用的是最近一次成功缓存
  （`.orchestra/cpa-accounts.cache.json`）；`error: …` 表示 CPA 管理接口不可达，
  **保留上一轮镜像**，⛔ 不把网络失败当成「账号被删」。
- 手工 overlay 与配置里的 `accounts` 都必须通过该组的 provider、禁用状态与
  模型排除检查；手工声明不能恢复被平台排除的账号。同一文件以平台实际 prefix
  为准，不会重复计入池容量。
- 发布门禁（`cpa_release verify`）仍核对候选 YAML 里的**静态** `accounts`；配了
  `discover` 的运行时增量以 CPA 清单为准。两者是否一致用
  `/admin/cpa-accounts` 或 `cpa-accounts list --live` 核对，不把「候选通过」误读成
  「运行池里只有候选声明的那几个账号」。
- 改 YAML/overlay 后需重启网关（运行中进程不热加载配置）；镜像本身在运行中自动更新。
- 镜像缓存创建／写入失败会记录错误类型与权限／空间检查提示，不中断本轮内存镜像更新
  或旧额度读数失效；同步 `ok(N)` 不证明缓存已持久化，重启可能使用旧缓存或无缓存。
  原缓存保留，只清理本次未完成临时文件。手工 overlay 的写入失败仍报错，不假称保存成功。
  故障隔离可用 `python -m pytest tests/test_cpa_cache_failure.py tests/test_cpa_accounts.py`
  在网关源码目录复验；两文件只使用临时材料／替身。

---

## 决策顺序（固定，且每步都能说出理由）

`/admin/health` 的 `sessions` 与 `active_cache_domains` 共用路由查询的绑定 TTL：
读取快照或活跃域时回收过期内存项，不续期、不重置降级驻留／恢复检查时钟，
尚未过期的失败绑定保留 `reselect` 状态。恰好达到 TTL 仍有效，超过才失效；
这是绑定状态，不是正在执行任务数或真实上游缓存存活证明。浏览器按 `routing_state`
区分首选粘滞、降级粘滞、等待重选及未知，不把失效绑定画成健康保持。
健康读取失败或超过 15 秒未取得新读数时，活动／近期调用／绑定／熔断视图明确转为未知；
新鲜健康响应恢复展示。配额接口独立读取，健康接口的失败或等待不阻断配额更新，
旧响应也不能覆盖更新的读数。可用
`node --test tests/test_dashboard_activity.mjs tests/test_dashboard_accounts.mjs tests/test_dashboard_controls.mjs`
在网关源码目录复验真实页面脚本的消费逻辑。没有新增后台清理线程，
也不承诺在没有任何查询时自动回收。回滚仅恢复源码，不改运行配置或持久账号绑定库。
可从网关源码目录复验（合成时钟、临时账本，不启动服务或模型）：

```bash
python -m pytest tests/test_affinity_expiry.py tests/test_affinity_scope.py tests/test_failover_binding.py
```

```
1. 粘滞   同 session 已绑定且健康 → 直接用它，不算别人的分
2. Plan   ├ 指针：当前 active 还可用 → 用它（一个内存比较，不查账本）
          ├ 有整管的量化 plan → 按块账字典序（见「量化调度」）
          ├ 没块账的 plan → 按 score 取最大
          └ 应急碎片（≥ 半管）→ 按块账
3. PAYG   只在所有 plan 都不可用时启用
```

`score = 100·缓存域命中 + 30·pacing欠用 + 20·剩余额度 − 20·错误率 − 5·延迟 + 0.01·priority`

`activation_quantum` 没配（默认 `0.0`）时，第 2 步塌回「按 score 取最大」——
与加这个模块之前**逐位相同**。

几个**刻意**的选择：

- **不做 request-level 轮询。** 轮询会让同一 session 的请求到处飞，每次都是
  全额 cache miss，省下的那点额度远不够赔缓存钱。
- **只分流新 session，不搬老 session。** 长会话继续用同一个渠道，缓存命中率才高。
- **`cache_domain` 而不是 `api_key` 是亲和单位。** 同一个 key 轮换工作区、或者
  两个 key 属于同一组织时，缓存域不变。
- **能力矩阵先挡一道。** 请求要 `vision` 而候选模型没声明 → 直接不可用，而不是
  转过去让它「成功但行为悄悄变了」。

## 额度怎么算

三个窗口（5h 滚动 / 7d 固定 / 30d 固定），`headroom = min(各窗口)`，**每个窗口都
有余量**才允许放行。

- **两阶段记账**：先 `reserve` 冻结预估量，调用结束后按**真实 usage** `settle`。
  并发时不做冻结就会超卖 —— 10 个请求同时看到「还有额度」然后一起冲过去。
- **滚动窗不参与 pacing。** 滚动窗的「已过时间」恒为 100%，算进来会让每个 plan
  看起来都「欠用」。只有固定窗（周/月不用完就浪费）才有 use-it-or-lose-it 压力。
- **两种 429 分开**：限流（retry-after 后重试）vs 额度耗尽（本窗口内不再选它）。
  混淆会把「暂时慢」当成「已耗尽」，白白浪费一个渠道。
- **读数必须带来源**：`official_api` / `local_ledger` / `error_inference`
  / `official_unavailable`。四个词的含义见下。

### 有官方额度接口的渠道：判据是上游自己的 percent（2026-10-09）

OpenCode Go 有官方额度接口，**声明 `usage:` 段的渠道一律以它为准**：

```bash
GET https://opencode.ai/zen/go/v1/usage     # Authorization: Bearer <key> + User-Agent
→ {"usage":{"rolling":{"status","percent","resetsAt"}, "weekly":{...}, "monthly":{...}}}
```

```yaml
usage:
  path: /v1/usage
  auth: bearer          # 实测：Bearer 通；x-api-key / 尾斜杠都返 401
  window_map: {rolling: 5h, weekly: 7d, monthly: 30d}   # 必填，⛔ 不做同名兜底
```

- **准入与生命周期判的是 `1 - percent`**，与配置里的 `limit`、与 `meter` 单价**无关**
  （有负控测试：改这两个不许改变 headroom）。
- ⛔ **不拿本地账本反推官方 percent**。实测同一时刻：官方 weekly 29% / monthly 86%，
  本地 weekly 98.6% / monthly 49.3% —— **两个窗方向相反**，没有任何一组单价/limit
  能同时对上。本地那本账从此只用于「花了多少」的展示与诊断。
- 官方**只给 percent、不给美元** ⇒ 不从 percent 反推金额。
- `percent = 0` 时上游给的 `resetsAt` 是**投影**（实测 = 请求时刻 + 5h，逐次平移），
  已丢弃：存成锚点会让看板每刷一次就往后跳一格。
- 读数**过期**（默认 30 分钟）只标 `stale`，数值与准入照旧；**完全没有读数**时
  记 `official_unavailable`，此时 `headroom = 1.0` 是「**不约束**」的意思，
  ⛔ 不是「额度满」——真耗尽由上游 429/402 兜住。
  这包括注册后的初始空占位及清空读数后重新注册：`official_percent=null`、
  `confidence=0`，不能当官方实测 0%；真实零读数仍为 `official_api`。
  看板只有全部配置窗口都有有效读数时才显示整体余量；部分窗口未知时摘要明确标为未知、
  不绘制确定余量条，逐窗已知值仍保留，不改变后端准入策略。前端可用
  `node --test tests/test_dashboard_accounts.mjs tests/test_dashboard_activity.mjs` 复验。
  `python -m pytest tests/test_official_initialization.py tests/test_official.py tests/test_quota.py`
  可在网关源码目录复验初始化／HTTP 消费与准入回归，仅使用临时配置和合成读数。
- 采集跑在网关进程内的后台任务里（默认 5 分钟一轮，`/v1/usage` **不耗额度**），
  按**账号**去重（一个账号两条协议腿共用一份额度，只问一次）。
  手工仪器：`python -m orchestra.cli quota-refresh` 打官方 percent 与本地折算的**对照表**。

⚠️ **对账不许用 `used / limit` 回推**：`used` 是按本仓 limit 折出来的派生量，
回推会把自填常数带回结论里 —— 比 `snapshot.official_percent`（上游原值）。

## 控制面：生命周期、通知、量化调度

额度账本回答「还剩多少」；控制面回答「现在还该不该用它、什么时候要提醒人、
切过去值不值」。三块都在 `control:` 段配置（整段可省，省了就是默认值）。

**① 生命周期状态机**（`lifecycle.py`）。每个渠道 ACTIVE / DRAINING / EXPIRING_SOON /
EXPIRED / EXHAUSTED / COOLDOWN，两条判据分开：

| 判据 | 用在哪 | 门槛 |
|---|---|---|
| `can_accept_new_session` | 池里挑人、PAYG 兜底 | `headroom < drain_headroom` 就关门（默认 0.10） |
| `can_continue_existing_session` | 已经粘着的会话 | 更宽：DRAINING / EXPIRING_SOON 照旧放行 |

滞回：跌到 `drain_headroom` 进 DRAINING，回到 `recover_headroom`（默认 0.20）才出来 ——
两个值相等会让 DRAINING 变成出不来的死状态，配置层直接拒绝这种组合。
⛔ 到期/降级**不掐正在跑的请求**：在飞的流照常结束，被挡掉的是「还没开始」的那些
（EXPIRED 连老会话的下一个新请求也挡，这是它与 DRAINING 的区别）。

**② 事件通知**（`events.py`）。EventBus → 桌面通知 / Telegram。⛔ 默认**全关**；
Telegram 会把用量摘要发到第三方，且**必须显式配 `notify_proxy`**（本机直连不通，
靠环境变量碰运气不算配置）。事件严重级别四档（INFO/NOTICE/WARNING/CRITICAL），
下游只收 >= `min_level` 的；`POOL_CAPACITY_LOW` / `LAST_PROVIDER` / 进入 PAYG
都是高优先级。PAYG 另有软／硬日限（`control.payg`）：只有显式 `mode: cost_first` 才按硬上限拒绝新消费；默认 `availability_first` 只告警，不能把配置了金额误认为已开启硬闸。

`notify-send` 非零退出会记录到 `notifier_errors`，已有 `notify-test` 命令也返回失败；没有桌面命令仍按不可用跳过。Telegram 的请求构造／传输异常只保留错误类型，HTTP 错误另保留状态码，不将可能含 token 或代理凭据的原异常文本写入日志／状态。失败不阻断其他通知通道，也不自动重试。`emit=True` 只表示未被去重挡掉并进入投递流程，不证明收件人已收到；桌面进程零退出、HTTP 请求正常结束也不等于用户实际看到了通知。排查使用错误类型／HTTP 状态码和显式启用后的 `notify-test`，不要为诊断打印带 token 的 URL。回滚恢复 `events.py`，不更改通知开关、代理或凭据。

**③ 量化调度**（`policy.py`，Quantized Sticky Failover）。这一块解决的是
「剩得多」≠「值得切过去」：周还剩 30% 但 5h 只剩 8% 的渠道，账面上有 30%，
切过去却只能用 8% 就得再切一次 —— 一次缓存冷启动只换来 8% 的使用区间。

```text
H = min_w( share_w × headroom_w )     share_w = w.limit / max_limit（归一到「最大窗满额 = 1.0」）
full_blocks = ⌊H / Q⌋                 Q = activation_quantum（按渠道配，Go 是 0.02）
future_blocks = min over 长窗(≥1 天)  ⌊剩余/Q⌋     ← 「切过去能撑多久」
```

- **粘滞优先。** 当前 active 还能用就绝不重算（`plan-sticky-active`）；
  只有它真的不可用了才去算块账。
- **切进去要凑够一整管**（`H ≥ Q`）；都凑不齐时，碎片至少要有 `fragment_floor`
  管（默认 0.5）才值得为它冷启动一次；再往下直接 PAYG。
- **排序是字典序**（能不能整跑一管 → 之后还能跑几管 → 绝对剩余），
  不是加权求和：额度抖动不该让整体排序跟着漂，出故障时要能一眼解释。
- **零 provider 专有常数。** Go 的 20/50/100 不出现在代码里，只以
  `activation_quantum: 0.02` 的形式写在渠道上（0.02 = `drain_headroom × 5h 份额`
  = 0.10 × $6/$30，从 `windows` 与 `control:` 现算，⛔ 不是抄来的）。
  以后加订阅只改配置，Router 不动。
- **量子的刻度要跟生命周期那把尺子对齐。** 量子若取成「5h 窗的满额份额」（Go 上
  是 0.2），`H ≤ 0.2` 恒成立 ⇒ 账号**只要动过一美元都不到的用量**就不再算「有整管」，
  而生命周期那边认为「还剩 ≥10% 就可用」—— 两条闸门差 10 倍，`smart` 的档序会让
  luna 接住这份流量（花 Plus 额度）。实测：go3 掉出闸门、另两个账号各只用过 $1e-5
  时，量子 0.2 ⇒ 落 luna；量子 0.02 ⇒ `plan-activate blocks=9` 落回 Go。
  ⇒ 取 `Q = drain_headroom × 最小窗份额`，让「有整管」与「生命周期可用」是同一判据。
  ⚠️ 这同时把应急档门槛（`fragment_floor` 以块为单位）按同比例缩小。

实测（`/tmp/live_policy_e2e.py`，真配置 + 临时账本，2026-10-07）：
`smart` 连开 4 个新会话 → `plan-activate` 一次（量子 0.2 时 `blocks=1`、
0.02 时 `blocks=10`）、其余三次 `plan-sticky-active`（全钉在同一个 Go 账号上，
两种量子下**形状相同**，换的只是刻度）；同一账本状态下把量子关掉，就改选另一个
账号（`plan-select`）⇒ 「留下来」确实是量化层干的。另有一处外部算例被原样搬成单测（四账号比 runway 的
那张表），改挑选顺序会让它转红。

⚠️ 热路径不是零 IO：指针省掉的是**块账与打分**（实测 108 → 48 条 SQL/请求，
794 → 371 µs，3 个 plan 池、60 次全新会话），剩下的 48 条是准入闸门
（协议/能力/生命周期/熔断/额度）各自的窗口读数。

## 观测

```bash
curl localhost:8000/admin/quota    # 每 provider 每窗口 remaining/headroom/source
curl localhost:8000/admin/health   # 熔断器状态、活跃 session、缓存域、调用统计
curl localhost:8000/admin/models   # 别名 → 候选渠道/模型/能力
```

每个响应还带 `x-gateway-provider` / `x-gateway-model` / `x-gateway-reason`
（只放 ASCII 机器码，人话在 JSON body 和日志里）—— 排查「这次为什么切了」全靠它。

⚠️ `/admin/quota` 里的 `used`/`remaining` 是**机器读数，不取整**。窗口单位可能是
美元、一次调用只花 1e-5 量级，取整会让看板一整天显示 100%、然后突然掉下来。
给人看的格式化在 CLI 里（按有效位打印）。

## 验证

```bash
# 从网关源码目录执行；其他测试也按相关范围分批，每批至多三个文件。
python -m pytest tests/test_count_tokens.py tests/test_gateway_translation.py -q
python -m pytest tests/test_payg_limits.py tests/test_window_spec.py -q
python -m pytest tests/test_ledger_numeric.py tests/test_quota.py -q
python -m pytest tests/test_pool.py tests/test_accounts_md.py -q
python -m pytest tests/test_native_sub_cleanup.py tests/test_sub_executor.py tests/test_sub_pool.py -q
python -m pytest tests/test_payg_session_limit.py tests/test_lifecycle.py tests/test_transient_payg_safety.py -q
python -m pytest tests/test_openai_cache_accounting.py tests/test_stream_usage_memory.py tests/test_codec_openai.py -q
python -m pytest tests/test_invalid_native_usage.py tests/test_stream_usage_memory.py tests/test_openai_cache_accounting.py -q
python -m pytest tests/test_usage_statistics.py tests/test_invalid_native_usage.py tests/test_active_models.py -q
python -m pytest tests/test_official_numeric.py tests/test_official.py tests/test_config.py -q
python -m pytest tests/test_quota_header_numeric.py tests/test_cliproxy_numeric_isolation.py tests/test_quota.py -q
python -m pytest tests/test_cliproxy_quota.py -q
python -m pytest tests/test_notifier_failures.py tests/test_events.py tests/test_control.py -q
python -m pytest tests/test_control_numeric.py tests/test_config.py tests/test_control.py -q
python -m pytest tests/test_invalid_ir_usage.py tests/test_codec_anthropic.py tests/test_codec_openai.py -q
python -m pytest tests/test_group_expansion_reuse.py tests/test_groups.py tests/test_config.py -q
python -m pytest tests/test_switcher_ledger_safety.py tests/test_switcher_state_safety.py tests/test_cpa_ops.py -k switcher -q
python -m pytest tests/test_ledger_migration_cli.py tests/test_ledger_numeric.py tests/test_quota.py -q
python -m pytest tests/test_probe_invalid_usage.py tests/test_cli_probe.py -q
```

路由组的共享子组在单次配置解析中复用已完成的展开结果，不按每条引用路径递归重算；成员顺序、首次出现去重及环／非法引用检查保留。结果不跨次加载缓存，重新加载会重新解析，旧配置结果不被原地改写。回归使用深度 4／7 的有界图核对实际校验次数，不作为生产延迟或收益基准；回滚恢复 `core/groups.py`。

控制面的数值配置和 `expiry_warn_s` 各档必须有限，转换失败返回带 `control.<字段>` 上下文的 `ConfigError`。`tick_s` 必须为正数，避免无等待巡检或等待溢出；`null` 标量仍使用默认值，`recovery_min_dwell_s=0`／`recovery_check_interval_s=0` 的既有回切语义保留。这里只约束配置加载入口，不改变刷新／回切策略，也不更新 live 配置；回滚恢复 `config.py` 源码。

`count_tokens` 只做本地输入 token 近似预估，不调用模型，也不等于官方 tokenizer 或计费 usage；字段转换错误返回协议形状的 HTTP 400，不冒充网关故障。接口与协议转换两文件使用隔离 ASGI／MockTransport 回归，不启动周期额度刷新；其他端到端网络行为由真实 HTTP 测试另行覆盖。

`NativeAgentExecutor` 在正常退出后也检查并尝试回收本次自有进程组；发现遗留后代时返回 `process_group_remained`，不计成功。权限拒绝仍优先返回 `permission_denied`，真实 `native_exit_code` 与 `descendants_at_exit` 保留。进程回归使用本地合成 CLI，覆盖关闭 stdio、忽略 TERM 的后代；不启动官方 CLI 或模型，也不证明生产生效。回滚恢复此执行器源码，不修改池或权限。

账号池与台账测试默认只用临时合成材料，不读取实例的默认明文台账。可选解析检查只消费显式指定的 `GW_TEST_ACCOUNTS_MD` 路径；未指定时跳过，显式指定但文件不存在时失败。该入口不验证账号、凭据有效性或真实额度，也不授权将私有材料用于其他任务。

配置的额度窗口 `seconds`／`limit` 必须是有限正数；`control.payg.daily_soft_limit_usd`／`daily_hard_limit_usd` 只能是有限非负数或 `null`，`NaN`／无穷值／负数在加载时返回配置错误。`null` 保留未设上限的含义；`cost_first` 下硬上限 `0` 会阻止新消费，到达正数硬上限也会阻止；既有 PAYG 粘滞会话的下一请求同样检查硬上限，不取消已在途请求或释放其冻结。非流式 thinking-only 响应已结算后，提高输出预算前也重查钱闸；达到上限返回 `429/payg_hard_limit`，不再重试或换目标重放，首笔实际消耗保留。检查基于已结算及未过期冻结，不保证在途实际用量绝不超过预估。默认 `availability_first` 仍按原契约只告警，软上限不变成硬上限。这些验证不修改运行实例、预算配置或付费授权，回滚时恢复源码／候选文件，不将非法数值当作关闭钱闸的开关。

OpenAI-compatible 用量解析在流式及 IR 路径也识别 `prompt_cache_hit_tokens`，与非流式沿用同一优先／标准字段回退规则；缓存读取不能再次按普通输入全价计入。合成四路径测试核对实际临时账本结算及直通字节保留，不作为真实费用或节省收益证明。

原生直通的计数转换异常按 Unknown 处理：持久请求记录 `usage=null`／`usage_known=false`，沿用估计结算，不因用量元数据出错重放生成。流式读数一旦有转换错误，本次部分计数不能作为完整实测；原始回复字节不重写。测试使用合法 JSON 内的非法计数，不代表任意坏 JSON 或自定义整流解析器的兼容性已获验证。

显式 `translate: true` 的跨协议路径也按同一结算原则处理计数转换错误：两个 codec 输出无效读数标记，IR Collector 清掉不完整计数并在本次保持 `saw_usage=false`，有效正文继续转换，持久记录 Unknown 并沿用估计结算。缺失与实测零仍不同，错误前后的合法片段不能冒充完整实测，不因计数错误重放生成。已有协议帧的数值字段／占位值不等于账本的完整实测，已发出的流帧无法回撤；完整性应看持久记录的 `usage_known`。回归覆盖两方向、流式／非流式的 Gateway→临时账本，不自动开启翻译或部署实例；回滚恢复 `core/ir.py` 与两个 codec。

`/admin/health` 的 `stats.by_provider` 保留原 token 小计，另提供 `usage_known_requests`／`usage_unknown_requests` 和 `usage_complete`；小计及缓存命中率只覆盖已知用量请求，混合样本不能冒充完整覆盖。无有效输入分母时 `cache_hit_ratio=null`；实测有输入但没有缓存命中仍为数值 0。`stats.recent[].usage_known` 与持久流水一致，`amount` 仍保留原来的实测／估计结算语义，不表示所有费用均已实测。

官方配额百分比／剩余比例的非有限值归无读数，不钳制成满额或耗尽；坏响应不覆盖或续期上次真实观测，有效辅助字段的回退保留。共享到期时间解析只接受有限 epoch 或合法 ISO，`NaN`／无穷值不能充当“永不到期”开关；未设置、零和有限负 epoch 保持原义。这些检查不改变现有刷新／过期读数准入策略。

响应头中的非有限限额／剩余量只丢弃对应 bucket，不影响其他有效读数；非有限重试／reset 时长归 Unknown，有效限额仍保留。非法用量头可回退其他有效头，真实零用量不当缺失。CPA 单账号剩余比例的超大整数归该账号采集错误，不中断后继健康账号，也不标记凭据被停用；沿用既有三主机有界顺序，不增加重试。回归仅使用合成响应／MockTransport，不查询真实账号或额度；回滚恢复 `quota/collectors.py`／`quota/cliproxy.py` 源码，不修改运行实例。

账本的新写入在开启事务前校验金额、时刻和 TTL 的有限性，并检查到期时刻相加溢出；非法默认 TTL 不创建目录或数据库。拒绝后原冻结保持不变，连接仍可正常结算。有限负 TTL／epoch、零用量及手工对账调整保持原语义，不自动修改历史记录；`test_ledger_numeric.py` 只操作临时 SQLite。

E2E 起的是**真的 HTTP 进程**而不是内存 mock —— 「首包之前能不能切」「429 头怎么
解析」「SSE 里的 usage 有没有被结算」这几类问题，只有真打网络才暴露。

---

## 这一版**不做**什么

- ~~**不做跨协议转换。** anthropic 格式的请求只会走 anthropic 系适配器，反之亦然；
  路由阶段就把不匹配的候选挡掉，一个字节都不会发出去。需要双向转换请在前面接
  LiteLLM。~~
  **订正（2026-11-09）**：上述旧结论已被本仓 IR + codec 实现取代，保留原文供历史核对。
  网关自己支持 **Anthropic Messages ↔ OpenAI Chat Completions** 双向转换，包括普通响应、
  SSE 与工具调用；在 provider 上显式设置 `translate: true` 才允许跨协议候选。
  单个 provider 如提供同协议入口则优先直通；`protocols` 可登记上游已有的原生协议入口，走该入口不算本地转换。
  当前生产配置没有开启 `translate`，CPA 上游负责的模型原生协议适配与本网关已有的转换能力应分开看。
  转换不是无损兼容：Anthropic thinking 的预算、签名与 OpenAI reasoning 并不等价，不能据此宣称完整保真，
  也不能据此推导已支持 OpenAI Responses 或 Gemini 原生协议。
  跨到 Chat 时，`defer_loading` 转为全量函数定义，并在转换诊断中标记 `deferred_tool_loading`；
  客户端 ToolSearch 的 `tool_reference` 保留为包含工具名的 JSON 文本，不再变成空结果，也不注册额外工具。
  格式错误的引用在发送上游前明确拒绝；同协议直通仍保持原始字段。
  工具发现回归：`python -m pytest -q tests/test_codec_tool_search.py`。
  可证伪检查：`python -m pytest -q tests/test_gateway_translation.py tests/test_core_translation.py`；
  实际分支由 `orchestra/core/candidates.py` 与 `orchestra/engine.py` 决定，不依赖 CPA 才能运行。
  ⚠️ **订正（2026-10-07）**：这条**不等于**「OpenAI 系的渠道进不了 `/v1/messages` 客户端」。
  上游**自己**可能同时开两种协议入口 —— 实测 OpenCode Go 的 `/zen/go/v1/messages` 就是
  anthropic 入口（用 `x-api-key` 头）。那种情况下**不需要转换**，只要在配置里给同一个
  base_url 再加一条 `adapter: anthropic` 的渠道即可（见 `go_deepseek_flash_anthropic`）。
  早先据「Go 是 openai 协议」推断「Go 进不了 Claude Code」就是漏了这一层。
- ~~**不做余额查询 API。** 大部分渠道没有这个接口~~ ⇒ **2026-10-09 部分推翻**：
  OpenCode Go **有**官方接口（`/v1/usage`），且已接线（见上面「有官方额度接口的
  渠道」）。其余渠道（DeepSeek PAYG / CPA / OpenAI 官方）确实没有，仍靠本地账本
  与 429 反推。旧句保留在此以便回退。
- **不改 Agent 的 `settings.json`。** 那是原方案一里最容易炸的一环：一个正在跑的
  会话被改了配置，行为无法复现。

---

## 看板：渠道启用 / 停用（勾选停用）

看板新增「渠道启用 / 停用（勾选停用）」区，按 `GET /admin/providers` 返回的**真实
provider id** 逐行展示，不是额度卡片上的 `quota_key`，也不是整个共享进程。

- **勾选 = 停用**该 provider；**取消勾选 = 恢复启用**。语义不可反转。
- 只有用户改变 checkbox 才会发 `PUT /admin/providers/{encodeURIComponent(id)}`，
  `Content-Type: application/json`，body 为 `{"disabled": true|false}`；页面加载与
  5 秒自动刷新只读 `GET /admin/providers`，**绝不**自动改后端。
- 保存中该 checkbox 禁用防重复点击；轮询不覆盖 pending 选择；成功后按后端返回的
  真实 `disabled` 展示；非 2xx、网络失败或坏响应会回滚到上一次已确认状态并弹出错误 toast。
- 停用后该渠道**不再接新请求；已开始的请求自然完成**，不杀进程，也不改其它 provider。
- 状态由后端 SQLite 持久化。此次交付仅包含代码与隔离的 Node 测试，**未据此声明已重启
  承重服务**；生效仍按既有 `staging/` 晋升与重启流程执行。

测试：`node --test tests/test_dashboard_controls.mjs`。它通过 `.venv/bin/python` 从真实
`get_dashboard_html()` 提取页面脚本，用 `node:vm` + 最小 DOM/fetch stub 驱动实际
change 处理，不复制一份前端实现，也不依赖浏览器或 npm 包。

---

## 看板：手动增删模型（只写候选，不热生效）

看板新增「模型手动增删（只写 staging 候选）」区，按 provider 管理模型：

- **添加**：选择 provider、填模型名与客户端 alias。模型写入候选时使用空的
  `ModelSpec`（`{}`，不擅自声明 capabilities）；alias 必填，可以是新名字，也可以是
  已有 alias（追加且去重）。⛔ 新建 alias **不会**自动加入 Superior / Subordinate
  等现有池 —— alias 是客户端的明确入口。
- **删除**：按 `provider + model` 精确删除，并清掉所有 alias 对它的引用；空 alias
  一并删除。如果删完候选不再有任何合法模型/alias，接口返回 422，候选字节不变。
  同名模型在其它 provider 上不受影响。
- **不会热生效**：写只落到 `staging/providers.candidate.yaml`；运行中的网关继续使用
  启动时加载的配置，生产 `config/providers.live.yaml` 一个字节都不改。保存成功后页面
  明确显示「候选已保存，运行中未变」，并展示候选 vs 运行中的差异。
- **发布仍走既有链**：`cd staging && ./stage.sh check` → `accept` → `verify` →
  `promote`。只有在 promote（以及零停机重启）之后，候选才会改变承重。
- **候选会被规范化**：通过看板保存时用 PyYAML 重新序列化候选，注释与流式写法可能
  被重排（YAML 语义不变）。要保留原样，先备份候选，或用 `stage.sh reset` 从生产
  配置重新生成。
- **安全契约**：`GET /admin/model-config` 只返回 provider id / 模型名 / alias 目标 /
  候选 sha256 revision，不返回 raw YAML、`base_url`、env 内容或账号。`POST` / `DELETE`
  使用与渠道启停相同的同源 + `application/json` 保护，body 字段严格限定，不能指定
  文件路径。写入前用 `GatewayConfig.load` 在临时文件上校验（复用现有 schema），
  校验通过才原子替换候选；客户端必须回传 GET 得到的 revision（CAS），旧 revision
  返回 409，失败时原候选保持不变。`cpa_antigravity` 的「一个 provider 恰好一个
  model」约束不会被绕过，会返回带下一步说明的 422。
  模型池编辑的 provider 预校验同样不返回异常原文；坏计数或转换溢出为带检查提示的
  422，不回显误填的配置值，不改候选、运行配置或 revision。可用
  `python -m pytest tests/test_model_pool_error_privacy.py tests/test_model_pools.py`
  复验两个角色入口及候选编辑回归（只使用临时配置和 ASGI）。

测试：
`python -m pytest tests/test_model_management.py`（临时假配置，不碰真实候选/生产）
与 `node --test tests/test_dashboard_models.mjs`（从真实 `get_dashboard_html()` 抽取
脚本，用 `node:vm` 驱动 add/delete/pending/409/坏响应/转义，不复制前端实现）。

---

## 看板：统一执行目标与兼容 alias 的有序编辑（只写候选）

看板的 Sub 编辑区以 `execution_targets` / `model_pools` 为 canonical 来源：
`agentos-subordinate` 池保存目标 id 的完整有序列表，目标详情同时展示
`agent`、`gateway`、`model`、`account` 四项属性。`targets.py` `derive_aliases` 生成 HTTP 连接的单目标 alias；
完整池的 Messages 执行由异构入口消费全部 canonical 目标，SeatMux 经官方 ACP/MCP 接线，不被 HTTP projection 跳过。
旧配置没有 canonical 字段时，
保留 `agentos-superior` / `agentos-subordinate` 的 provider/model alias 编辑兼容。

- **添加/移除**：canonical 池只从已登记的 execution target id 选择，写入的是字符串 id，
  不把 provider/model 对象当作另一份来源。HTTP 兼容池沿用已登记的 provider/model 选择，
  且每个成员必须能接 Anthropic 请求：原生 adapter、`protocols.anthropic` 入口或显式
  `translate: true`（由 `tests/test_model_pools.py` 验证）。池必须非空，**最后一个成员不可删**；
  重复成员直接拒绝。账号字段展示的是选择策略，不是实际选中账号。
- **排序**：上移/下移/置顶/置底提交整条 canonical id 序列，不逐条打补丁；成功只用服务端
  返回的确认态刷新页面。保存中按钮禁用防重复写；失败不伪成功；`409` 表示候选 revision
  已变化，页面会自动重载后让用户重试。目标四项属性变化也会在顶部卡片提示候选差异。
- **接口**：`PUT /admin/model-config/pools`，canonical body 为
  `{"pool": "agentos-subordinate", "targets": ["target-id", "..."], "revision": "<sha256>"}`；
  legacy body 仍为 `targets: [{"provider": "...", "model": "..."}]`。`targets` 顺序即池顺序，
  只替换该池，不碰运行中的 `GatewayConfig` 与生产 YAML。空/重复/缺失字段 `422`，未知池或
  未登记目标 `404`，旧 revision `409`；响应仍是 `saved=true / published=false`，必须经
  `staging/stage.sh check → accept → verify → promote` 后才改变承重。
- **路由边界**：原生 `agentos-subordinate` 和 CLI 完整任务都按 canonical 顺序评估目标，
  SeatMux 目标不再被 HTTP projection 跳过；工具往返期间固定同一目标与会话。
  仅在可证明任务尚未启动且目标不可用时允许顺延；判据与错误留痕见前文 `gw.sh sub` 完整任务说明，
  未知／刷新失败不等于额度耗尽，不能仅凭只读快照跳过目标。
  单目标 HTTP alias 与 `--model <target-id>` 仅用于明确固定目标，不用于绕开完整池；
  不从 alias 推断实际账号，执行后失败、权限拒绝或超时不跨目标重放。
  以下 HTTP provider 内部恢复策略保持原样：原本首选上的健康会话保持粘滞，人工重排不强制搬家；
  **故障或额度不足时落到非首位的降级会话，在更靠前成员恢复且最小粘滞期满足后回切**。
  ~~2026-11-10：`control.recovery_min_dwell_s` 默认 `300` 秒（设 `0` 可恢复原来的立即回切）~~
  （2026-11-11：用户明确要求当前级粘滞两小时后再检查；通用默认仍为 300 秒，
  本项目候选明确配置 `recovery_min_dwell_s: 7200`、`recovery_check_interval_s: 300`。
  可证伪条件：健康的降级绑定在本级驻留 7199 秒时回切，或满 7200 秒仍不做首次恢复检查）。
  当前级健康时，未满两小时保留绑定，响应头 reason 给出 `recovery-dwell remaining=...s`；
  满期后的首个请求检查所有更靠前的 Plan，未恢复则最多每五分钟检查一次，
  恢复后在后续选路回到最靠前的可准入级。没有新请求时不会为闲置会话制造推理调用。
  当前级故障/停用/额度不足时立即重选，不为凑满驻留时间继续发往坏渠道；
  每次实际换 provider/model 后重新计算本级驻留时间，连续粘滞请求不重置计时。
  `GET /admin/lifecycle` 的 `control` 显示运行中的两个参数；
  `GET /admin/health` 的 `sessions` 显示绑定与最近恢复检查，供核对生效情况。
  回退本次时间策略：在候选中把两个参数恢复为 `300`、`0`，再经下述验收和晋升；
  不直接编辑生产配置，也不改变任何真实额度/熔断/人工停用闸门。
  已发送的流不会被中断；恢复是后续请求的选路决策，不会凭空发送后台大上下文推理。
  恢复考察复用完整 Plan 选择（含量化门槛），半开首选只在探针到期后参与，
  不占用未选中候选的探针号。绑定按 session × alias 隔离，Super/Sub 不互相覆盖。
  CPA 的被动 quota signals 在进程重启后可能为空，耗尽缓存也可能滞后于实际恢复；
  这两种情况下额度刷新复用上游自带的
  `/v8/management/requests/api-call`，按账号只读 `wham/usage`，不发送推理请求、
  不读取 OAuth token。只有官方明确 `allowed=true`、`limit_reached=false` 且有效
  已用百分比未达准入上限，才确认恢复；缺失窗口仍显示 unknown，不补成 0%。
  缺观测期间，主动查询失败/鉴权失败/响应缺字段都不能证明恢复，不会据此解除不可用；
  已有真实观测遇暂时网络失败时，仍沿用既有保留旧值并标记 stale 的规则。
  详情在 `/admin/quota` 的 `official`；下一步检查 CPA 凭据及管理接口，
  修复后刷新额度，不直接放宽准入。
  只读采集复用参考：上游 [quota observation #5211](https://github.com/router-for-me/CLIProxyAPI/pull/5211)
  与 [Management API](https://github.com/router-for-me/CLIProxyAPI/blob/main/docs/management-api-v8.md)。
  每条候选仍走完整的 `_admissible` / 熔断 / 额度 / 人工停用 / 费用闸门。套餐优先于
  付费，**把 PAYG 上移不会越权付费**；多个 PAYG 只在原有合法兜底条件满足后才按列表
  顺序选择。
- **差异视图**：候选 vs 运行中的 alias 差异现在会报告 `reordered` 与有序
  `before`/`after`；只交换顺序也会使 `changed=true`，旧消费者仍可读
  `added`/`removed`。

测试：
`python -m pytest tests/test_model_pools.py`（临时假配置：canonical/legacy 增删与排序、其他 alias
不变、纯排序 diff、CAS、跨源、锚点、路由顺序与 PAYG 闸门）与
`node --test tests/test_dashboard_pools.mjs`（从真实 `get_dashboard_html()` 抽取脚本，
驱动添加/移除/上移/下移/顶底边界/PUT body/失败回滚/409/pending/HTML 转义）。
