# CPA v8 运行接线、候选与启动控制

`staging/cpa_ops.py` 只做两件事：**按显式 CAS 改写候选**与**受管启动 CPA runtime**。
不重造路由/OAuth/发布器；发布仍走既有 `staging/stage.sh`。

## 1. 前置：runtime 产物

并行 owner 负责 `staging/cpa_runtime.py`，本工具只消费其稳定 CLI：

```bash
python staging/cpa_runtime.py prepare   --vault-root PATH --runtime-root PATH --output MANIFEST \
                                        --google-source PATH --codex-source-dir PATH
python staging/cpa_runtime.py materialize --vault-root PATH --runtime-root PATH --output MANIFEST
python staging/cpa_runtime.py checkpoint  --vault-root PATH --runtime-root PATH --output RUNTIME_ROOT/checkpoint.json \
                                        --manifest MANIFEST
```

manifest 公开字段固定为：

```json
{
  "binary_path": "...", "binary_sha256": "...",
  "config_path": "...", "config_sha256": "...",
  "runtime_dir": "...", "port": 18317,
  "google": {
    "group": "google",
    "accounts": {"prefix": "auth-file.json"},
    "model_exclusions": {"prefix": []}
  },
  "codex_mode": "access_only",
  "auth_identity_sha256": "...", "created_at": "..."
}
```

`accounts` 只含 **enabled** 账号；`model_exclusions` 与 enabled accounts 同键，
值为该账号明确排除的模型列表（可为空列表）。两者都由 `materialize` 从 vault
auth 的 `disabled` / `excluded_models` 派生，是本工具唯一消费的资格来源。

私有产物（不读取、不打印）：`runtime_dir/config.yaml`、`auth/*.json`、`client.env`、
`management.key`。持久 secret 均在 `toolbox/secret/cliproxyapi` 的 GPG vault 中。

> ~~隔离测试期，旧 8317 Codex 仍是**唯一 refresh writer**；新 runtime 只有效
> access-token 快照。本工具**不实现 Codex refresh 交接**，也不实现 OAuth 刷新。~~
> 2026-11-09 订正：`access_only` 仍只读快照；`full` 经既有 `handover-codex`
> 交接后由新 CPA 独占 refresh。`serve` 两种模式均支持，wrapper 自己不实现 OAuth。

## 2. candidate：CAS 改写候选

```bash
SHA=$(sha256sum staging/providers.candidate.yaml | cut -d' ' -f1)
python staging/cpa_ops.py candidate \
  --manifest /path/to/manifest.json \
  --candidate staging/providers.candidate.yaml \
  --expected-sha "$SHA"
```

- 复用 `orchestra.model_management.candidate_lock` 的跨进程 flock；锁内完成
  「读 → CAS → 改 → `GatewayConfig.load` 独立子进程校验 → 原子替换」。
- 只改四条迁移 provider：
  - `cliproxy_codex` / `cliproxy_codex_anthropic`：`base_url` → manifest
    `127.0.0.1:<port>`；`api_key_env` → `CPA_V8_KEY`（runtime `client.env` 最终变量名
    确定后在此对齐）；`usage.auth_file` → `runtime_dir/management.key`，
    `path` 保持 `/v0/management/auth-files`。
  - `antigravity_gemini` / `antigravity_opus`：同样改 `base_url`/`api_key_env`；
    `usage` 改为 `format: cpa_antigravity`、`path: /v8/management/credentials`、
    `auth_file: runtime_dir/management.key`、`live_readout: true`，`window_map`
    原样保留；删除旧 `auth: webui-password` 与 `auth_env`，防止串用旧 WebUI 凭据。
    `provider.cliproxy.accounts` 按 manifest 的 **enabled accounts + model
    exclusions** 逐腿过滤：只保留「未排除该腿唯一模型」的 prefix→filename。
    网关 schema 要求同组映射一致，因此每条腿使用独立命名空间
    `group: "google:<model>"`（group 只是本地 affinity/额度读数键，不发上游）。
    过滤后为空 ⇒ **明确失败**（该腿无可用账号），绝不写空映射或退回全集。
  - 其余 provider、models、aliases、tier、windows 等公开身份一律不变。
- `settings.env_files` 追加 `runtime_dir/client.env`，原有 DeepSeek 等条目保留。
- 输出只有新 SHA 与变更计数；不打印配置、路径或凭据。
- **无 `--candidate` 参数绝不改配置**；CAS 不匹配直接失败且候选一个字节不动。

### 账号资格（disabled 与模型排除）

- **谁产出**：`cpa_runtime materialize` 读 vault auth 的 `disabled` 与
  `excluded_models`，写成 `manifest.google.accounts`（仅 enabled）与
  `manifest.google.model_exclusions`（与 enabled accounts 同键，可为空列表）。
- **谁消费**：本工具的 `candidate` 只按这两个字段逐腿过滤 `cliproxy.accounts`；
  不读 vault、不读 auth 文件、不猜网关侧行为。`model_exclusions` 只留在
  manifest，不写进候选（`cliproxy` 只允许 `group` / `accounts` 两个键）。
- **失败时**：某腿过滤后为空即 `candidate` 失败且候选一个字节不动。下一步是
  补授权或换账号，再 `prepare`/`checkpoint` → `materialize` → `candidate` →
  `verify`；不要手工放宽映射。
- disabled 与模型排除**都在 manifest 里显式表达**；manifest 缺
  `model_exclusions`、键集与 enabled accounts 不一致、或值不是模型名列表时，
  本工具明确拒绝，不会退回「全部账号都可用」的旧行为。

## 3. serve：受管启动

```bash
python staging/cpa_ops.py serve \
  --manifest /path/to/manifest.json \
  --vault-root /path/to/vault \
  --runtime-root /path/to/runtime
```

- ~~先执行 `materialize`；再校验 `port == 18317`、`codex_mode == access_only`、
  `runtime_dir` 与 `--runtime-root` 一致、二进制/配置 SHA 与 manifest 一致。~~
  2026-11-09 修正：先持有 runtime `.serve.lock`；如果已有 `auth/`，先 checkpoint
  残留快照再 materialize，恢复失败则绝不覆盖 runtime 最新 refresh。随后校验固定
  端口 18317、模式 access_only/full、runtime 路径与 binary/config SHA。全新 runtime
  直接 materialize。反证测试：残留 checkpoint 失败时 materialize 调用次数必须为 0。
- 以最小环境启动 binary：`HOME/XDG_*/TMPDIR` 全部指向私有 runtime；
  **不继承** `PGSTORE/GITSTORE/OBJECTSTORE/MANAGEMENT_PASSWORD` 等隐式入口。
- Google 账号可全部删除：`serve` 接受 `google.accounts` 为空映射（`model_exclusions`
  必须同时为空），此时只有 Codex 账号可用；`candidate` 发布仍要求每条 Gemini 腿至少
  一个可用账号，空集合时明确失败并保持候选不动。
- 子进程 stdout/stderr 均为 `DEVNULL`（不把可能含 token 的上游日志送进 journal）。
- 每 60 秒调用一次 `checkpoint`；正常退出（含 SIGTERM 受控停止）也落一次。
  checkpoint 摘要固定写到私有 `<runtime-root>/checkpoint.json`（0600），
  **`--output` 绝不指向 public manifest**。
  ~~每次 checkpoint 前后都要求 manifest 逐字节不变且关键字段仍可解析，否则立即停 CPA 并非零退出。~~
  2026-11-09 修正：字节全等与合法 bcrypt/新身份更新矛盾；改为固定字段不得变化，
  仅允许 helper 完整校验且带 `manifest_refreshed` 摘要的配置 SHA/轮换标记/时间及
  新 Codex 身份 SHA 变更。修改 binary、路径、端口、Google 资格、模式时仍失败。
- checkpoint 同时传 `--manifest` 与 `--adopt-new-codex`：仅 full 模式接受通过现有
  完整 Codex auth 验证器的全新身份，一次保存新账号和已有账号最新 refresh。
  非 JSON 日志仍忽略；未知类型、重复身份、symlink、不完整 auth 均拒绝。官方登录
  后最多 60 秒持久化，不需手工 adopt、不因合法新账号停服务。首次合法 bcrypt
  更新或旧 SHA 对齐也可刷新配置 SHA；wrapper 再核对实际 config 文件哈希。
  **checkpoint 失败 ⇒ 停 CPA 并非零退出**，不允许带着丢失的刷新状态继续跑。
- 停止时只对本 wrapper 自己启动的进程组发 SIGTERM，等待整个组消失而非只等组长；
  超时才 SIGKILL，再有界确认（最多 2 秒）。不按端口杀其他服务，不清理未知 runtime 文件。
  组长自行退出却仍有同组后代时也执行回收，并将本轮记为失败，不能因组长零退出而成功。
  状态不可确认或回收未完成返回不可自动重试的 `2`，不写退出 checkpoint、不宣称停止成功；
  先核对本次自有进程组并排除残留写者，再按原流程启动。
  已确认回收但本轮存在后代遗留的异常返回 `1`，保留组长真实退出码，不改写成假进程失败码。
  轮询／checkpoint 错误与受控停止复用同一 finally，不自动重复发送多轮终止信号。
- wrapper 临时接管的 SIGINT／SIGTERM 处理器在正常出口、启动失败、轮询异常及
  终止异常时均恢复原值；恢复不吞掉原异常，也不将失败计为成功。
  离线复验：`python -m pytest -o addopts= -q tests/test_cpa_ops_handlers.py`。
  该测试在独立 pytest 进程里检查真实处理器，runtime／helper／子进程均为替身，
  不发送信号、不启动 CPA，不证明真实进程组回收或 systemd 生命周期已经验收。
- 本地进程组复验：`python -m pytest -o addopts= -q tests/test_cpa_ops_process_cleanup.py`。
  仅启动隔离的合成 Python 组长／后代，覆盖组长已退出／仍运行、后代响应／忽略 TERM、
  遗留后代不能成功、未知与未完成回收保持失败。Linux 测试进程临时接收并 waitpid 自己的
  孤儿后代，finally 杀死／回收本次组并恢复原设置，不留下测试写者或僵尸。
  它不覆盖后代自行新建 session 逃离进程组、真实 CPA／OAuth 或 systemd 启停，
  不将进程组管理冒充 OS 沙箱，也不授权按进程名、端口或其他任务的 PID 清理。

该入口由单独的 systemd 服务消费（`MemoryMax=512M`、`TasksMax=64`），
本仓库不安装单元文件。

### 登录持久化与失败恢复

- 正常 Codex 官方登录继续使用 CPA 原入口，**不要手工改 vault/manifest，也不需停机
  adopt**。full 模式下新增账户将在下一次 checkpoint（最多 60 秒）收编，受控退出
  也会保存。机器断电且尚未 checkpoint 的 tmpfs 新账号不保证恢复。
- 离线 `adopt`（见 `cpa_runtime.md`）会检查 `.serve.lock` 与监听端口，不能与受管
  writer 同时运行；Google 新账号因资格变更仍需离线 adopt 后重跑 candidate/release。
- wrapper 返回 `2`：确定性校验错误（未知/重复 auth、模式或配置漂移等），单元不重启；
  先检查 journal 的安全提示并修正源，再 `systemctl --user reset-failed cpa-v8 &&
  systemctl --user start cpa-v8`。不要删除合法新账户来消除错误。
- wrapper 返回 `1`：helper 超时/启动失败、helper `75`（vault/GPG/I/O 暂不可用）、
  helper 被信号中断，或 CPA 子进程任何非零退出；允许 `Restart=on-failure`。
  子进程退出码 `2` 不再误作 wrapper 的不可重试校验错误。
- 模板在 300 秒内最多启动 5 次，避免持续资源故障刷 journal。达到限流后，先解决
  磁盘/权限/GPG/资源问题，再 reset-failed/start；不通过无限重启伪装恢复。
- 本次回滚：撤销 `--adopt-new-codex` 会恢复严格拒绝新 JSON；撤销有限 manifest
  更新会恢复首启停机缺陷，故应整体回滚代码/模板，而不是放宽配置校验。vault 内
  已收编账户无需删除；模板修改只在明确安装并 daemon-reload 后生效。

## 4. 发布链与交接边界

```text
candidate → （systemd 受管）serve → stage.sh verify --cpa-manifest → promote
          → 停用旧 cpa/旧 Node 服务
```

- `gw.sh` 只读生产配置：存在任一 `cliproxy:` 段时 `UNITS=(cpa-v8 orchestra)`，
  否则维持 `(cpa orchestra)`；新模式不再重启旧 CPA。
- `gw.sh google-status` 新模式经 `http://127.0.0.1:8000/v1/messages` 发
  `gemini-cc` 单腿请求（网关无入站鉴权，无需 API key）；旧模式行为不变。
- `gw.sh google-login` 新模式拒绝重启旧 Node，并提示改用 CPA OAuth 入口；
  本轮不实现登录。
- ~~**Codex full-refresh 交接尚未实现**：必须先停旧 `cpa` unit，才能把 refresh
  writer 移交给 runtime helper（后续独立小改），本工具不声称已完成交接。~~
  2026-11-09 订正：交接入口已是 `cpa_runtime.py handover-codex`；旧 writer 必须先停，
  `serve` 消费 `full` vault，不另做第二次交接。反证：两 writer 并发时不能离线 adopt。

## 5. 受管单元（cpa-v8.service 模板，本仓库不安装）

仓库内保管 user unit 模板 `staging/systemd/cpa-v8.service`：它只调用上面的
`serve` CLI，`MemoryMax=512M`、`TasksMax=64`、`NoNewPrivileges=yes`、
`PrivateTmp=yes`，并带 `Restart=on-failure` / `RestartSec=5` / `KillSignal=SIGTERM` /
`TimeoutStopSec=120`。单元**不写端口字面量**（端口来自 manifest），
也**不含任何 key/token**。

> **本单元不安装**：仓库只保管模板，安装与启停由主会话执行。

安装（一条命令）：

```bash
mkdir -p ~/.config/systemd/user \
  && cp ~/.claude/AgentOS/orchestra/staging/systemd/cpa-v8.service ~/.config/systemd/user/ \
  && systemctl --user daemon-reload \
  && systemctl --user enable --now cpa-v8.service
```

停止与回滚：

```bash
# 停止（保留单元文件）
systemctl --user disable --now cpa-v8.service

# 回滚（彻底移除单元）
systemctl --user disable --now cpa-v8.service
rm -f ~/.config/systemd/user/cpa-v8.service
systemctl --user daemon-reload
```

失败时看 journal（`serve` 只在 stderr 输出不含秘密的 `cpa_ops:` 错误；
CPA 子进程的 stdout/stderr 已被 wrapper 定向到 `/dev/null`，不会进 journal）：

```bash
systemctl --user status cpa-v8.service
journalctl --user -u cpa-v8.service -n 200 --no-pager
journalctl --user -u cpa-v8.service -f
```

- `serve` 启动时有残留 auth 就先 checkpoint，再跑 `materialize`；manifest 由该步骤生成/刷新；单元的
  `--manifest` 指向 `staging/cpa-v8.manifest.json`，`--runtime-root` 使用
  systemd 的 `%t` 即 `$XDG_RUNTIME_DIR/cpa-v8`。
- **runtime 目录在 `$XDG_RUNTIME_DIR`，重启后由 `serve` 重新 materialize；
  密钥只在 GPG vault 与私有 runtime 中**，单元文件与 journal 都不含密钥。
- **切换完成前不得停用旧 `cpa.service`**：旧 Codex 仍是唯一 refresh writer；
  只有完成 §4 的 Codex full-refresh 交接后才可停旧单元。
