# CPA vault -> 私有 runtime（prepare / materialize / checkpoint / handover-codex / adopt）

状态：**staging 最小切片**。本模块只负责把旧 OAuth 导出安全地收进独立 GPG
vault，再派生一个私有 runtime 目录，能把官方运行后刷新的 token 回收进
vault，并在旧 CPA 停掉后把 Codex 的 refresh 能力一次性交接给新 runtime。
它**不**负责 serve、systemd、promote、candidate/release，也不主动刷新
OAuth、不启动 CPA、不修改任何候选。

## 生命周期职责

| 命令 | 输入 | 输出 | 明确不做 |
| --- | --- | --- | --- |
| `prepare` | 旧 Google `accounts.json`（默认 `~/.config/antigravity-proxy/accounts.json`）与/或平面 Codex OAuth 源目录 | 独立 GPG vault（含 auth、随机 `client_key`/`management_key`） | 不读真 token 到终端，不覆盖已有 vault，不写仓库明文 |
| `materialize` | vault | `$XDG_RUNTIME_DIR/cpa-v8`（可注入）下的 auth JSON、`config.yaml`、`client.env`、`management.key`、独立 kv 路径；public manifest | 不启动服务、不改候选、不删除 runtime |
| `checkpoint` | runtime 中由 vault 拥有的 auth 文件与 `config.yaml`；可选 `--manifest` | 重新加密后的 vault（新 token + 可能的 bcrypt management hash）；显式给 `--manifest` 且归因成功时刷新其 `config_sha256` | 不读旧源、不回退 token、不递归删未知目录、不静默接受非密钥行变化 |
| `handover-codex` | 已停止的旧 CPA `auth/` 源目录中的完整 `type=codex` auth | runtime auth 覆盖 + 重新加密 vault（`codex_mode="full"`）；public 摘要 | 不做 OAuth 刷新、不启动/重启任何单元、不检测端口之外的写者 |
| `adopt` | 停机的 runtime 新 auth + 已有 auth 最新快照 | 同一个 vault 事务保存新旧账号；要求重新派生 manifest | 不与 `serve` 并发，不切换 access-only，不启动服务 |

## 依赖

* 转换只调用并行 owner 提供的 `staging/cpa_auth.py`：
  `convert_google_accounts(...)`、`codex_access_snapshot(...)`、
  `AuthBundle`。本模块**不**再实现第二套 OAuth 转换或配置 schema。
* binary 校验与 v8 形状复用 `staging/cliproxyapi.py` 的
  `DEFAULT_BINARY`（固定 v8.0.57）与 `verify_binary()`；真实 runtime 配置
  由本模块另建，**不**调用 mock-only 的 `build_mock_config()`。
* GPG 封装复用 `toolbox/secret/secretctl.py` 的
  `run_gpg` / `encrypt_roots` / `atomic_write`。每次调用都会显式覆盖该模块的
  `ROOT` / `VAULT` / `RECIPIENT` 全局量，用完恢复，绝不触碰总 vault。
* `cpa_auth.py` / `cliproxyapi.py` 通过显式文件路径从**当前网关 repo**加载，
  不依赖 venv 里的 editable 映射。

## 安全边界与权限

* vault 目录 `0700`，密文 `root-accounts.json.gpg` `0600`；runtime 目录与
  `auth/` `0700`；auth JSON、`config.yaml`、`client.env`、`management.key`、
  manifest 均 `0600`，原子替换写入。
* 明文只允许落在指定的私有 runtime 中；manifest/stdout 只给路径与计数，
  不含 email、token、client key、management key，也不对单个 token 做公开 hash。
  `config_sha256` 按任务允许对完整私有 config 取 SHA；`auth_identity_sha256`
  只覆盖 auth 文件名/账号前缀，不覆盖任何凭据值。
* token 只经 stdin 进入 GPG，绝不进入 argv、日志或异常文本。CLI 失败只输出
  安全类别与下一步，不打印原始异常/路径。
* 已有 vault 时 `prepare` 直接拒绝，避免旧 Google 源覆盖官方已刷新的 token；
  更新只能走 `checkpoint`。失败时不会覆盖已有密文。
* ~~`checkpoint` 与 `materialize` 共用同一 auth 目录判据：只拒绝**未知的
  `*.json`**（多出来的凭据）以及 vault 拥有文件的符号链接/非普通文件；官方
  v8 首启创建的 `auth/logs/` 等目录与非 JSON 条目一律忽略，不递归删除。~~
  2026-11-09 修正：默认严格拒绝未知 JSON；受管 `checkpoint --adopt-new-codex`
  只在 `full` 模式接受通过完整字段/身份去重校验的新增 Codex。反证测试：未知类型、
  重复身份、不完整 auth、symlink/目录均失败且 vault 原字节不变。非 JSON 条目仍忽略。
* `prepare/materialize/checkpoint/handover-codex` 复用 vault 目录内的
  `.transaction.lock`（0600）覆盖完整读—校验—加密事务；`adopt` 复用 checkpoint，
  不会用旧 vault 内容覆盖 runtime 中已有账号刚轮换的 refresh。
* `serve` 全生命周期与离线 `adopt` 共用 runtime 的 `.serve.lock` 非阻塞互斥锁；
  `adopt` 另读取生成配置的 `server.port`，仍在监听即拒绝；端口缺失／非法时明确拒绝，
  不猜用默认端口。所有正常启动必须走 `serve`；端口探测不是对绕开 wrapper、
  在探测后自行启动的同用户进程的安全隔离。
* `client.env` 的 client key 变量名**不是本模块自写字面量**：每次
  `materialize` 都从同目录 `cpa_ops.CPA_CLIENT_KEY_ENV` 派生。导入失败或
  常量非法时明确报 `materialize_failed`，绝不静默回退旧变量名；否则网关
  provider 的 `api_key_env` 与 runtime 入站 key 会错位（官方 CPA 回 401）。

### Access-only 快照的有效期

`cpa_auth.codex_access_snapshot` 只接受有限的数值 epoch 或可解析 ISO 有效期；`NaN`、无穷值和溢出整数都按无效快照处理，不能冒充无限有效。`now`／最小有效窗口的转换溢出同样返回不含原值的 `ValueError`。`prepare` 的 Codex 收集器沿用原有跳过规则，坏快照不会中断后继健康文件，且不改源文件、不刷新 token。恰好满足最小窗口仍合法；返回的 access token 仍是敏感数据，白名单不包括 refresh token。

从网关源码目录可离线复验：

```bash
.venv/bin/python -m pytest tests/test_cpa_auth_numeric.py tests/test_cpa_auth.py -o addopts= -q
```

该批次使用合成字典与临时 JSON，不调用真实凭据、GPG、OAuth 或运行服务；它不覆盖 full 模式交接或整个 runtime 生命周期。

## 本机 GPG key：诚实的威胁模型

机器上没有现成的 GPG 加密 secret key、也没有 `SECRETCTL_GPG_RECIPIENT` 时，
`prepare` 会自动**查询专用 key，不存在才创建**：

```text
UID: CPA Runtime Vault <cpa-runtime-vault@localhost>
gpg --batch --pinentry-mode loopback --passphrase '' \
    --quick-generate-key "<UID>" rsa2048 encr never
```

* 固定通用 UID，不上传、不要求人填表、不要求输入任何 API 值。
* 该 key 仅存于本机 GPG keyring，用于无人值守加密。
* **它只防止密文文件被单独拷走后离线解密**；不抵抗同一 Unix 用户、同用户
  进程、root、内存抓取或 keyring 被读。不要把“GPG 加密”误解为对同机攻击者
  的隔离。

## runtime 配置要点

* `server.host = 127.0.0.1`，默认 `port = 18317`；拒绝 `8000/8080/8317/18010`。
* `oauth.auth-dir` 指向私有 runtime 的 `auth/`；`server.kv-store.path` 指向
  独立 `kv.db`。
* `routing.force-model-prefix: true`（Google auth 自带 `prefix`；Codex
  access-only 快照不带 prefix/续期字段，`full` 交接后仅 auth 文件内保留
  refresh 字段，配置仍不伪造 prefix）。
* `requests.proxy-url: http://127.0.0.1:7890`（注意是 `requests` 段，不是顶层
  `proxy-url`）。
* ~~management 控制面板/自动更新、插件、pprof、request/file 日志全部关闭。~~
  2026-11-09：恢复本机管理面板，修正迁移后浏览器管理入口丢失的问题；
  `management.disable-control-panel = false`，访问
  `http://127.0.0.1:18317/management.html`，沿用现有 management key 鉴权。
  `allow-remote = false`、面板自动更新、插件、pprof、request/file 日志仍关闭。
  可证伪判据：受管服务重启后该页面必须返回 HTTP 200，未鉴权的管理 API 仍拒绝访问。
  回退：将 `build_runtime_config` 的 `disable-control-panel` 恢复为 `true`，
  按先停服务、再改生成器、最后启动服务的顺序执行，避免 checkpoint 将配置切换判为漂移。
* remote model 由后续 runner 的 `--local-model` 禁用，本切片不代做。

## Gemini Sub 原生请求兼容（2026-11-10）

现象：原生 Claude Code Sub 的完整请求（32000 输出预算、12 个工具、5900 字符系统提示、
adaptive thinking）打到 `gemini-3.8-flash-high` 时稳定 429
`Resource has been exhausted (e.g. check quota)`，而同一账号的最小请求 200。
受控对照（同一账号、同一时刻、逐项只改一处）定位到**系统提示里一句错误的模型自述**
`You are a Claude agent, built on Anthropic's Claude Agent SDK.`：
去掉它 → 200；只留它 → 429；把它改成真话 `You are an AI agent, ...` → 200（完整原生体）。
工具数量、`max_tokens` 32000、cache_control、thinking 字段均不是原因（各自单改仍 429）。

因此 `build_runtime_config` 增加一条 **CPA 官方 `requests.payload.override`** 规则：
只对 `gemini-3.8-flash-high`、`protocol: antigravity`、`from-protocol: claude`，
用精确路径 `systemInstruction.parts.#(text=="...")#.text` 把这一句替换为 AI 自述。
ℹ️ 不删提示词、不改工具、不改权限、不影响其他模型或 Claude 通道；SDK 客户端标识保留。
没有另写请求转换器——规则由 CPA 自己执行，符合「只用人家暴露出来的接口」。

* 生效路径：`systemctl --user restart cpa-v8` → `serve` 先 checkpoint 旧配置
  （缺 `payload` 的旧 runtime 被兼容放行）→ `materialize` 生成带规则的配置 → 启动。
* 回退：恢复本次 helper 差异并重启 `cpa-v8`；runtime 备份
  `/run/user/1000/cpa-v8/backups/config.yaml.before-identity-*`（0600）。
* 回归：`pytest -q tests/test_cpa_runtime.py -k 'non_claude_model_identity or pre_upgrade_runtime'`。
* 实测（2026-11-10 19:03 CST，重启后）：完整原生请求 SSE 200 / 5.45s 有可见文本，
  非流式 200 / 10.04s；`probe` Gemini 200（in=5 out=112），GPT 套餐腿仍 200。
* ⚠️ 该兼容规则的隔离验证脚本 `staging/results/verify-payload-rule-20261110.py`
  在当前隔离栈上未取到上游请求：该栈的假 auth 未加载出模型列表（基线同样 400
  `unknown provider`），因此**隔离证据不成立**；本条结论只依据真实受控 A/B 与
  CPA 官方配置语义。隔离栈的基线回归另行排查，不影响生产结论。

## 首启漂移与 manifest 刷新（一次性）

官方 v8.0.57 首启会做两件事：在 `auth/` 下创建 `logs/`；把 `config.yaml` 的
`management.secret-key` 从明文改写成 bcrypt（`$2a$`/`$2b$`/`$2y$`）。前者现在被
`materialize`/`checkpoint` 的同一 auth 判据忽略；后者由 `checkpoint` 一次性吸收：

* 若 config 与「用当前 vault 值重建的配置」逐字节相同，不做任何归因，也不改
  manifest。
* 若不同，`checkpoint` 用 vault 中的明文 `management_key` 与已存的
  `management_secret_hash` 各重建一份期望配置（同一 `build_runtime_config`），
  解析当前文件后要求**除 `management.secret-key` 外所有键值逐项相等**（含嵌套、
  列表、布尔、端口、路径），且当前 secret 必须匹配
  `$(2a|2b|2y)$<两位 cost>$<非空 digest>`。任一条不满足即抛
  `checkpoint_failed`，manifest 与 vault 均保持原字节。
* 归因成功才把 bcrypt 值写入 vault 的 `management_secret_hash`；若额外显式给了
  `--manifest`，同时把 manifest 的 `config_sha256` 更新为当前文件哈希，并加入
  `config_secret_rotated: true` 与 `config_refreshed_at`（UTC ISO）。
* ~~受管包装的周期 checkpoint 不传 `--manifest`（`cpa_ops` 要求 manifest 逐字节
  不变），首启时仍会保存 bcrypt hash。之后再次 `materialize` 会用该 hash 重建
  config，产出与当前文件**逐字节相同**的配置并使新 manifest 的哈希稳定；也可在
  停机窗口内用 `checkpoint --manifest <public-manifest.json>` 原地刷新旧 manifest
  （该 manifest 的 `runtime_dir`/`config_path` 必须与本次 runtime 一致，否则拒绝）。~~
  2026-11-09 修正：受管 checkpoint 显式传 `--manifest`；仅允许 helper 完整校验后的
  配置 SHA/轮换标记/时间戳，以及有收编摘要的新 Codex 身份 SHA 变化。固定路径、
  binary、端口、Google 资格和模式不得变化；反证测试修改这些字段时 wrapper 必须失败。
  合法 config 与 vault 一致但 manifest SHA 陈旧时，也可只对齐该 SHA，不伪称密钥轮换。

~~因此首启只会漂移一次，之后 manifest 的 `config_sha256` 保持稳定。配置变化
只允许「仅 `management.secret-key` 一行变化」；任何非密钥配置变动都会被拒绝。~~
2026-11-10 订正（同时取代本节上述“除 secret 外所有键相等”的旧判据）：CPA 官方管理界面
修改 `observability.logs.debug` / `logging-to-file` 会合法重写配置；旧判据会让 60s checkpoint
误杀整个 CPA，造成 GPT 有额度但连接失败。现在只允许这两个字段在真正的布尔值间变化，
以及既有 bcrypt secret 轮换；其余字段仍完整比较。只改日志或 YAML 排版时，刷新实际配置 SHA，
`config_secret_rotated=false`，重复 checkpoint 不重复刷新。不修改当前日志设置，也不新增日志控制接口。
`request-log`（请求正文）、绑定地址、端口、代理、管理远程访问、auth/kv 路径、API key 仍不允许漂移。
新增 Codex 只更新身份摘要，不改变配置或 Google 资格。

**使用与失败处理**：日志开关直接用现有 CPA 管理面板，正常周期 checkpoint 自动消费，
不需要手工修改 manifest 或复制哈希。`materialize` 仍按默认关闭日志重新生成配置，本次没有新增日志偏好存储。
其他配置漂移继续 fail-closed；先通过官方界面恢复不受支持的字段，再启动受管服务，禁止伪造摘要。
`materialize --output` 是 manifest JSON 的输出路径，绝不能指向私有 `config.yaml`。
**回退**：先通过 CPA 面板关闭上述两个日志开关，再恢复本次 helper 差异；保留 auth/vault，不回退 token。
**可证伪回归**：`pytest -q tests/test_cpa_runtime.py -k 'official_log_switches or config_change_outside_secret_key'`；
6 个日志正控与 9 个安全字段/类型负控。完整两文件回归见
`staging/results/cpa-runtime-launcher-regression-20261110.log`，当次 131 passed（之后另增启动器测试）。

## Codex access-only 与 full

`prepare` 阶段 Codex 源目录只接受 `type=codex` 平面快照；每个身份只保留
**最新且仍在 `300s` 有效窗内**的 access-only 快照。快照白名单由
`cpa_auth.py` 决定，绝不携带/复制 `refresh_token`。无效或已过期候选直接
跳过；没有任何有效账号时 `prepare` 失败。此时 vault `codex_mode` 为
`access_only`。

旧 CPA 是新 runtime 唯一的 refresh writer，停掉它之前必须一次性交出完整
auth。`handover-codex` 成功后 vault `codex_mode` 变为 `full`：

* `materialize` 在 `access_only` 下继续拒绝任何 `refresh_token`；在 `full`
  下接受并原样写出完整 Codex auth。
* `checkpoint` 在 `access_only` 下仍把 codex 压成只读快照；在 `full` 下
  **保留**官方 runtime 轮换后的 `refresh_token`/`access_token`，不再剥离
  refresh 能力。缺失 `access_token`/`refresh_token` 或 `expired` 不可解析时
  整个 checkpoint 失败，不覆盖 vault。

## 新 Codex 登录：正常使用无需手工收编

正常 `cpa_ops.py serve` 已在 checkpoint 自动传 `--adopt-new-codex`。完成官方 Codex
登录后无需停服务或运行 adopt：最多 60 秒内（或受控退出时）将新增账户与已有账户的
最新 access/refresh 一次加密保存。wrapper 崩溃后重启时，先 checkpoint 残留 runtime，
再 materialize，避免把旧 refresh 重写回去。全新 tmpfs 直接从 vault 恢复全部已保存账户。
**机器突然断电且登录尚未 checkpoint 的 60 秒窗口不保证恢复**，没有虚构即时持久化。

准入仍是 fail-closed：必须已经 `codex_mode=full`，新增文件必须是普通完整
`type=codex` JSON，含非空 access/refresh、可解析 expired 和 account_id/email；
身份不得与已有或同批新账户重复。未知 JSON、缺字段和链接均不写 vault。
不要求新账号的 expired 仍在未来：官方可能要刷新过期凭据，持久化不能因此丢账号。

离线恢复或新增 Google（涉及资格映射）仍用一条命令，**先停受管单元**：

```bash
python -B staging/cpa_runtime.py adopt \
  --vault-root <private-vault-dir> --runtime-root <private-runtime-dir> \
  --manifest <public-manifest.json>
```

`--manifest` 复用 checkpoint 的公开 manifest 绑定；自定义端口必须提供，默认端口仍兼容省略。
manifest 的 runtime、config 路径及端口必须匹配，不从当前配置直接放宽后续漂移校验，也不要求手改 manifest。
隔离复验：`.venv/bin/python -m pytest tests/test_cpa_runtime.py -k adopt -o addopts= -q`；使用假 vault／GPG，不操作真实凭据或服务。

若报运行中：正常 Codex 登录直接等受管 checkpoint；确需离线操作则先停 CPA。
若报重复/未知 JSON：核对来源并移出重复或外来凭据，不删除合法新账户来绕过门禁。
若报 access-only：先完成下面的 `handover-codex`，不能由新登录隐式改变 refresh writer。
离线 adopt 成功后通过 `serve` 重新派生 manifest；Google 变更还须重跑 candidate/release。
恢复旧行为可撤销 wrapper 的 `--adopt-new-codex` 参数，但将重新拒绝所有新文件；
已有已收编账户保留在 vault，不通过回滚代码删账户。

## Codex 完整交接（handover-codex）

调用顺序（不可颠倒）：

1. 停止旧 CPA 单元，确认旧端口不再可连；
2. 运行 `handover-codex`；
3. 再启动新 CPA。

前置检查与边界：

* 工具先对 `--source-port`（默认 `8317`）发起 TCP 连接；**连接成功即拒绝**
  并提示先停旧单元，且在任何写入（含目录 chmod）之前返回。连接被拒绝/超时
  视为不可连。
* 这是唯一能证伪「旧 CPA 仍是写者」的信号；工具**不检测**端口之外的其它
  写者，也不做进程扫描。
* 源目录中所有 `type=codex` 的 JSON 都必须含非空 `access_token`、
  `refresh_token`、可解析且未过期的 `expired`，并有 `account_id` 或
  `email`；任一无效即整体拒绝，不做部分交接。
* 源身份（`account_id` 优先于 `email`，大小写不敏感）必须与 runtime 中
  唯一一个 Codex 文件名/身份对应；同一身份出现多个源文件、或多个 runtime
  文件匹配时拒绝，不猜测。
* 非 JSON/无法解析类型的文件按 `prepare` 的同一口径跳过。

成功时的写入：

* runtime `auth/` 用**完整** Codex auth 原子覆盖同名 access-only 快照
  （`0600`），不触碰 Google auth、`config.yaml`、manifest 或 kv。
* vault 重新加密（`0600`），`codex_mode="full"`；Google 账号、
  `client_key`、`management_key` 原样保留。
* runtime/auth 目录 `0700`，vault 目录 `0700`。
* 若任一 runtime 快照写入失败，不写 vault，并尝试把本次已尝试写入的文件恢复为交接前字节；
  vault 加密失败也使用同一补偿恢复。恢复完整时仍保留原失败，不把回滚当成交接成功。
* 任一文件恢复失败时，错误明确提示“恢复未完成、保持停机”，不能静默继续启动或自动重放交接。
  检查磁盘／权限，并核对旧源、vault 与 runtime 后再恢复；工具没有跨多文件／vault 的原子事务，
  进程被杀或机器掉电不在这次异常补偿的保证范围内。

离线回归：`.venv/bin/python -m pytest tests/test_cpa_runtime.py -k handover -o addopts= -q`。
使用假 vault／GPG 及临时合成 auth，覆盖双文件成功、第二文件写失败、加密失败和补偿恢复失败；
不是实际 refresh writer 交接或服务启停验收。

公开摘要只含：`vault_path`、`codex_files`（vault 中 Codex 文件数）、
`codex_mode`、`manifest_regeneration_required`、`config_sha256`。交接不改
`config.yaml`，因此该文件存在时 `config_sha256` 与其原值一致；manifest 中
`codex_mode` 字段会从 `access_only` 变为 `full`，所以首次交接后需要重新
生成 manifest（`manifest_regeneration_required=true`）。

## 账号资格（disabled 与模型排除）

账号资格只在一个地方产出：`materialize` 读取 vault 中每个 Google auth 文件。

* `disabled: true` 的账号（旧源 `enabled=false` / `isInvalid=true` 的转换结果）
  仍是 vault 成员（`checkpoint` 继续刷新其 token），但**不会**进入
  `manifest.google.accounts`，也不会被任何 Google 腿引用。
* auth 的 `excluded_models`（旧源 `allowedModels` 的补集）原样进入
  `manifest.google.model_exclusions`；键与 enabled accounts 完全一致，没有
  排除的账号给空列表。
* `auth_identity_sha256` 只覆盖 enabled Google 文件名与 Codex 文件名，因此
  同一 vault 重复 `materialize` 可复现，且不把 disabled 账号算进身份。

消费方：

* `cpa_ops candidate` 为每条 Google 腿取「enabled 且未排除该腿唯一模型」的
  `prefix → filename`；过滤后为空即明确失败，绝不写空映射或退回全集。
* `cpa_release check` 按同一份 `accounts` + `model_exclusions` **确定性重算**
  每条腿应有的映射并逐项比对；出现 disabled/未知 prefix、或给腿配了排除该
  模型的账号，一律拒绝。

失败时：先确认账号是否被禁用或漏授权（`disabled` / `excluded_models`），
补授权或换账号后按 `prepare`/`checkpoint` → `materialize` → `candidate` →
`verify` 重跑。**disabled 与模型排除都只在 public manifest 里显式表达，
网关与门禁都不猜。**

## public manifest 字段

`schema_version`、`binary_path`、`binary_sha256`、`runtime_dir`、
`config_path`、`config_sha256`、`port`、
`google.{group,accounts,model_exclusions}`（`accounts` 只含 enabled 账号；
`model_exclusions` 与 enabled accounts 同键、值为模型名列表，可为空）、
`codex_mode`（`"access_only"` 或交接后的 `"full"`）、
`auth_identity_sha256`（enabled Google + Codex 文件名）、`created_at`。

## CLI

```bash
python -B staging/cpa_runtime.py prepare \
  --vault-root <private-vault-dir> \
  --google-source <legacy-accounts.json> \
  [--codex-source-dir <flat-oauth-dir>]

python -B staging/cpa_runtime.py materialize \
  --vault-root <private-vault-dir> \
  --runtime-root <private-runtime-dir> \
  --output <manifest.json> [--port 18317]

python -B staging/cpa_runtime.py checkpoint \
  --vault-root <private-vault-dir> \
  --runtime-root <private-runtime-dir> \
  [--output <summary.json>] \
  [--manifest <public-manifest.json>] [--adopt-new-codex]

# 仅在新旧 CPA 切换窗口内、旧单元已停止后执行
python -B staging/cpa_runtime.py handover-codex \
  --vault-root <private-vault-dir> \
  --runtime-root <private-runtime-dir> \
  --source-auth-dir <stopped-old-cpa-auth-dir> \
  --source-port 8317 \
  [--output <summary.json>]
```

`materialize` 摘要里的两个计数**口径不同**，不可互相换算：`google_accounts`
是 public manifest `google.accounts` 中的 **enabled** Google 账号数（`disabled`
账号的 auth 文件仍留在 runtime/vault 供 `checkpoint` 刷新，但不计入）；
`codex_accounts` 是 runtime `auth/` 下**全部** `type=codex` 文件数，逐个读取
auth 文档自身的 `type` 字段统计。**不要**再用「JSON 文件总数 − Google 数」的
减法，否则 auth 目录中保留的 disabled Google 文件会被误算成 Codex。

失败返回非 0；stdout 只有路径与计数/模式，不含 token、email、client key 或
management key。

## 后续接线（本任务明确不做）

serve/systemd、候选签发与发布、OAuth 主动刷新、runtime 清理、真实 CPA 启动
与端到端探针，均留给后续任务。本切片不提供空成功 stub。

~~下游注意：`staging/cpa_ops.py` 的 `serve` 目前要求
`manifest.codex_mode == "access_only"`。`handover-codex` 之后 manifest 的
`codex_mode` 为 `"full"`；该文件不在本切片写域，需其 owner 同步接受
`full` 后，新 CPA 才能通过 `serve` 启动。本工具只负责把 refresh 能力完整
写入 runtime/vault，不修改下游校验。~~
2026-11-09 已失效：`serve` 接受 access_only/full 两种模式，真实 helper 接入回归
已验证 full 模式的启动、周期新增账户持久化与重启恢复，不依赖该旧阻塞项。
