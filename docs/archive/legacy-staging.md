# 测试区（staging）—— 与生产隔离

> 2026-10-24 起：**生产配置只允许通过 `stage.sh promote` 修改**。
> 任何直接编辑 `config/providers.live.yaml` 或重启 `orchestra` 的改动都算事故。

## SeatMux / Hydrogen 独立通道发布

SeatMux 外部 Sub 经原生无头 `agy` 调用 Gemini 4 Hydrogen，不经过 CPA；HTTP 原生 Sub 仍可经 CPA/GPT Plan 反代。两条通道的可用性不可相互冒充。

仅修改 `external_sub` 且其他生产配置深比较完全相同时：

```bash
staging/stage.sh verify --external-sub
staging/stage.sh promote --external-sub
```

复用当前候选/包代码绑定的全批次 `accept=PASS`；外部验证再运行契约测试并实际调用 SeatMux，保留完整JSON与 `scope=external-sub` 证据。晋升重检模型、任务结果、配置差异与证据绑定，仍走现有备份、gateway-only重启、health及回滚。不直接写live，不使用approved-degraded，不请求或停用CPA，不引入新的发布器/账号轮换器。验证失败先查看本次 `.external-sub.log` 和原始JSON，不自动重放任务。

这个分支防止未改变的旧CPA故障阻塞独立SeatMux接线；由现有staging脚本维护。若移除外部Sub或以后有统一的依赖范围发布机制，应删除或合并这个分支，而不是叠加门禁。HTTP providers、aliases、settings等任何其他配置变更仍须走原默认verify/CPA验证；默认promote不消费外部scope，外部scope也不接受降级豁免。旧CPA失败证据原样保留，外部通过不代表CPA健康。

## 原生 Messages 桥接的同配置发布

用户于 2026-12-04 批准此依赖范围：候选与生产必须逐字一致，完整 Sub 池保持 Hydrogen→CPA；不改账号、模型池或 Super 路由。

```bash
staging/stage.sh verify --native-messages --cpa-manifest staging/cpa-v8.manifest.json
staging/stage.sh promote --native-messages
# 上线后只连接生产网关；脚本不管理或重启它：
.venv/bin/python staging/verify_native_messages.py --gateway-url http://127.0.0.1:8000 \
  --output tmp/native-messages-production.json
```

复用当前配置/包代码绑定的完整 accept。verify 仍产生 CPA 全部逐腿读数；依赖的 Codex 非流式/SSE 必须实际通过，并绑定 binary/config/manifest 及候选引用的每个账号，不自动采用 manifest 中未引用的新账号。未改变的 Google 资格明确记录为 `NOT_CONSUMED_UNCHANGED_CONFIGURATION`，原故障/degraded 证据保留，不冒称健康。普通全渠道门禁仍校验 Google 并要求 Codex 全集相等。

此范围还必须通过默认完整池 CLI 文件任务和真实官方子 Agent 的 SeatMux Read→Write→Read 逐字文件闭环。promote 重检同配置、证据内容及绑定，再复用现有 gateway-only 重启和 health；不能混用其他范围、降级批准或付费开关，默认 promote 不消费此范围证据。查看本次 `verify-*.txt`、`.serve.log` 和 `native-messages-*.json` 定位失败；不自动重放任务。配置变化须回到普通发布。Google 绑定恢复或统一依赖发布替代时合并删除该有限模式；同配置发布没有旧源码快照，重启失败不等于已回退代码。

### 原生客户端生命周期

验收器为本次官方 CLI 创建独立 session；正常退出及超时／异常均确认自有组停止，
复用 wrapper 的有界 TERM→KILL 回收，不清理已有网关或其他任务的进程。
正常 CLI 退出后若仍有同组后代，回收后仍保留验收失败，不因零退出、文件核验通过而成功。
文件与搜索收据均要求明确的 `descendants_at_exit=false`；缺失是未知，不能当作已完成回收。
旧收据不能手工补该字段来复用，须在原有批准与额度范围内重新取得真实运行证据。

超时或清理错误保留真实已知退出码，不把受控终止伪造为 0；失败不自动重放。
宿主 `CLAUDECODE`／原生权限上下文与既有模型绑定保持原样，不为通过验收删除嵌套保护。
该管理不覆盖主动新建 session 的后代，也不是 OS 沙箱或整条网关生命周期验收。

离线复验：`python -m pytest -o addopts= -q tests/test_native_client_process_cleanup.py`。
仅运行本次合成 Python 可执行文件，模型／路由判据由明确替身隔离，验证实际进程、
合成文件与持久失败，不调用官方 CLI、真实 Provider 或生产服务。

### 验收器自建网关的资源所有权

未传 `--gateway-url` 时，验收器只管理本次新建 session 的隔离网关与私有日志／监听 socket。
启动失败关闭本次日志和 listener；后续代理构造失败也回收已创建的资源。
正常／异常出口按同一作用域关闭代理、等待服务线程、回收网关组并关闭日志，不重复清理。
外部传入的已有网关不在该作用域内，不接管、不停止。

清理失败不能保留 `status=success`：收据记录 `status=error` 与 `cleanup_error`，
保留真实已知退出码，命令非零失败；文件与搜索的证据消费者也拒绝非 null 的清理错误。
不自动重跑验收或重启其他服务。离线复验：
`python -m pytest -o addopts= -q tests/test_native_gateway_cleanup.py`。
测试使用假进程和真实临时 socket／文件，验证所有权及句柄关闭，不执行 `serve`、真实网关或模型。

### 原生验收的流式证据

文件与 WebSearch 两种闭环都观察实际转发的 SSE：命名 `error` 事件、`type: error`、
非 null 的 `error` 字段、损坏 JSON 或缺少完整 `message_stop` 均不能验收通过，
即使 CLI 零退出、文件逐字相同或已看见搜索来源也不能抵消。`stream_errors` 只保存
稳定错误类别，不保存 SSE 上游错误正文。

每次响应最多观察 2 MiB；超限保留 `sse_observation_limit`，不能拿不完整前缀作完整证据。
观察失败不改写／截断转发字节，不重放请求，也不把无法验收等同于 CLI 实际失败；
真实退出码、文件核验和来源消费字段分别保留。

离线复验：`python -m pytest -o addopts= -q tests/test_native_messages_sse_evidence.py`。
它使用本次临时 loopback 代理、HTTP 上游替身和 CLI 启动替身，验证失败持久化、
健康正控、原字节透传及错误正文隔离，不执行官方 CLI／真实模型，不构成上述生产验收。

## WorkBuddy 完整移除的批准范围

```bash
staging/stage.sh accept
staging/stage.sh verify --remove-workbuddy --cpa-manifest staging/cpa-v8.manifest.json
staging/stage.sh promote --remove-workbuddy
```

该范围由现有 `stage.sh` 持有，只允许删除两项 WorkBuddy provider、对应目标/alias/env 引用及 Super 中的同渠道 fallback，其他配置逐项不变。必须验证实际依赖的 Codex/Sol、Luna 非流式/SSE与 binary/config/账号绑定，以及 CPA 文件任务和**默认完整池**的 Gemini 文件消费；不改变普通全渠道门禁。Google 空资格及原有降级不是 PASS，本范围仅不消费未变的 Google 绑定；CPA 手工账号映射按候选逐项绑定 manifest（非空、账号存在、文件名相同），保留既有动态发现策略；移除流程不修改账号、凭据或发现配置。普通全渠道发布仍要求手工账号映射完整相等。原 FAIL 证据保留。证据明确标为 `scope=workbuddy-removal`、`binding_scope=codex`，不能用于普通或其它范围晋升，不能与降级批准混用。live 完成移除后此一次性入口拒绝再次使用；以后统一依赖范围发布取代它时应合并删除，不能叠加控制器。

## WorkBuddy 退役与历史归档

根据已批准的移除计划，WorkBuddy 及其网关（`workbuddy_hy4`、`workbuddy_ds_sg`、`wk-hy4`、对应 alias 及 Super 中的 WorkBuddy DS fallback）从活跃配置中移除；Sub 生产顺序调整为 `hydrogen4 → cpa-luna`。**该删除范围仅限 WorkBuddy 及其网关，不等于删除 CPA、SeatMux 或其他保留模型。**

2026-12-03 已通过 `verify-20261203-200749.txt` 对应的移除范围晋升，并完成独立 8788 服务及活动安装/状态目录卸载；unit 不存在、端口关闭、主网关健康。卸载前已保留本机私有离线回退备份（目录 0700、归档 0600），实际位置见 `tmp/workbuddy-removal-backup.txt`，卸载结果见 `tmp/workbuddy-removal-uninstall-final.log`。历史接入说明、回归测试与失败证据保留归档，见 [WORKBUDDY.md](WORKBUDDY.md)（已标为历史/退役，不再作为当前启用指南）。

## 为什么要这个目录

这个网关是 Claude Code 自己的上游：改错一次，会话当场断，用户看到的是
`502 status code (no body)` 或 `503 …`，没有任何一层能兜住。实测教训（同日）：

- 未做真实推理验证的渠道进了生产别名 ⇒ 整条会话 400；
- 重启窗口内的请求打到正在关闭的端口 ⇒ 502 空 body；
- 客户端把 `127.0.0.1:8000` 也交给 HTTP 代理 ⇒ Clash 回 502 空 body；
- 兜底腿被小 token 请求打成 thinking-only ⇒ 熔断打开，粘滞会话 503。

⇒ 结论：**先在隔离实例上跑通，再晋升**。生产进程在晋升前一个字节都不动。

## 隔离边界

| 项 | 生产 | 测试区 |
|---|---|---|
| 配置文件 | `config/providers.live.yaml` | `staging/providers.candidate.yaml` |
| 监听 | `127.0.0.1:8000`（systemd socket） | `127.0.0.1:8010`（脚本临时起） |
| 额度账本 | `.orchestra/ledger.db` | `staging/ledger.db` |
| 生命周期 | 常驻 | 只在 `verify` 期间存在，结束即停 |
| 写者 | `stage.sh promote`（唯一） | 人/AI 自由编辑 |

⚠️ 上游账户与额度**无法隔离**（同一批 key）：`verify` 会真实消耗一点套餐额度
（每个别名 1 次、`max_tokens=256`）。默认只探 Plan 别名，付费兜底腿需 `--with-paid`。

## 流程（唯一合法路径）

```bash
cd orchestra
staging/stage.sh status      # 看候选与生产差异、最近一次验收结果
staging/stage.sh reset       # 从生产拉一份新的候选（覆盖候选，先备份）
… 编辑 staging/providers.candidate.yaml …
staging/stage.sh check       # 配置能否加载（不需要 key）
staging/stage.sh accept      # 确定性验收：路由/额度/E2E（mock 上游，零外网）
staging/stage.sh verify      # 隔离实例 8010 + 真实最小推理（每条别名一次）
staging/stage.sh promote     # 门禁通过才覆盖生产并请求网关重启
```

`promote` 默认拒绝条件（任一即拒，且**不改生产**）：

1. ~~候选与生产**无差异**（没什么可晋升）；~~ **2026-11-10 更正：这不是拒绝条件。** 现有 `stage.sh` 已支持候选与生产一致的纯代码发布：仍须当前配置与代码哈希绑定的 `accept`、`verify` 通过，晋升仅重启、不改生产配置。可证伪条件：同配置且证据匹配时，`gate_ok` 因“无差异”拒绝；当前实现没有此分支。回退本条说明不会改变发布行为。
2. 没有 `accept`/`verify` 结果，或结果的 `candidate_sha256` 与当前候选**不一致**
   （结论必须晚于被验证的那一版，改完再验）；
3. 任一验收结果不是 `PASS`。

若上游存在已测明的降级，但用户明确要求上线，可由 AI 执行
`staging/stage.sh promote --approved-degraded`。它仍要求当前候选/代码哈希匹配且 `accept` 通过；仅允许 `verify=FAIL`，原失败读数不改写，并自动生成 `staging/results/promotion-<ts>.txt`，记录授权来源、证据路径和最终部署/回滚结果。此模式不把失败伪装成通过；没有 `verify` 结果、哈希不匹配或 `accept` 失败仍然拒绝。

### “同一份代码”的绑定范围

既有 `code_sha256` 同时消费网关包内 Python／HTML 文件、`staging/` 顶层 Python／Shell
脚本（含 `stage.sh`）和 `gw.sh`，按相对路径和实际内容计算；文件链接绑定其目标内容。
使用固定排序及 NUL 分隔，路径含空白／换行也不会被拆错。
不递归 `staging/` 的结果、runtime 或下载目录，不读取其中的认证、账本或临时数据。
新增／删除／修改上述代码会使旧 `accept`／`verify` 失效，须重新运行原有验收流程；
**不能手工替换旧收据里的摘要**来绕过真实验证。指纹命令失败时在写配置前拒绝晋升，
即使它曾输出形似合法的摘要也不放行。

这仍是稳定源码快照的内容绑定，不是并发修改隔离、文件系统沙箱或已运行版本证明。
离线复验：`python -m pytest -o addopts= -q tests/test_staging_code_binding.py`；
只在临时副本检查旧证据拒绝与健康正控，不运行真实发布或模型。

## 验收判据

- `accept`：`test_policy.py`、`test_router.py`、`test_quota.py`（第一批）；
  `test_gateway_e2e.py`、`test_config.py`、`test_thinking_echo.py`（第二批）；
  `test_recovery_schedule.py`、`test_dwell_review.py`、`test_model_pools.py`（第三批：本级两小时驻留、定期检查与多级回切）；
  `test_cpa_live_recovery.py`、`test_official.py`、`test_recovery_interval_config.py`（第四批：只读恢复观测、额度准入及运行态参数）；
  `test_staging_promote.py`、`test_staging_cleanup.py`（第五批：批准降级、证据缺失/过期拒绝、失败自动回滚与隔离实例有界清理，使用临时目录与假服务，绝不触碰生产）；
  `test_release_disabled_controls.py`、`test_cpa_verify.py`、`test_cpa_release.py`（第六批：生产启停状态的消费、停用排除与重新启用后的证据失效）。
  工具回归批次另含 `test_sub_permissions.py`、`test_codec_tool_search.py` 和 `test_staging_tool_regressions.py`，确保按次授权与工具搜索转换不会只在开发时手跑而被正式 accept 漏掉。
  原生渠道批次包含 `test_official_channels.py`、`test_official_auth.py`、`test_super_session.py`，
  使用合成 CLI／PTY 验证认证、目录和会话绑定，不消费真实账号或模型。渠道 HTML 同属代码绑定，
  页面修改不能复用旧发布证据；浏览器回归单独按网关 README 的 Playwright 入口执行。
  每批独立进程（≤3 个文件/批，避免一台机器上并行会话被内存拖死）。任何一批非零即 FAIL。
- `verify`：对候选里的每个 Plan 别名发一次真实 `/v1/messages`
  （`max_tokens=256`，要求 HTTP 200 且响应含**可见 text** —— 只有 thinking 不算）。
  同时记录命中的 `x-gateway-provider` 与 `x-gateway-reason`。
  结束时只清理本次隔离子进程：先发 TERM，约两秒未退出则发 KILL，
  不让已取消的上游请求无限阻塞回执；生产 8000 不受影响。
  清理超时不会把失败改写为成功，仍以原始逐渠道证据决定 `RESULT`。
- **启停状态（2026-11-11，用户明确批准隔离故障渠道后上线）**：有 CPA manifest 时，
  `verify` 自动只读生产 `.orchestra/ledger.db` 的原生 `provider_controls`，
  通过已有管理接口同步并核对隔离实例的状态；只有实际启用的 Plan 必须通过逐腿验证。
  停用项保留 `excluded_by_policy / provider_disabled / ok=false`，不是 PASS。
  `promote` 再次读取同一生产账本；若已重新启用，旧排除证据不再足够，必须重新验证。
  账本不可读或隔离实例未消费状态都拒绝发布。命令不变，不需要人工抄写清单。
  回退该策略：移除 stage.sh 的 `--control-ledger` 接线，恢复所有 Plan 都必需的原规则；
  不删除故障证据，也不自动重新启用故障渠道。单独重新启用仍使用现有渠道管理接口。
- 晋升与回滚使用 `gw.sh restart --gateway-only`，仅重启网关，不重启 CPA。
  常规 `gw.sh restart` 保留用户主动重启整条链的原行为；代码发布不再牵连上游。

## 产物与回滚

- 结果写在 `staging/results/{accept,verify}-<ts>.txt`，首行是 `candidate_sha256`，
  末行是 `RESULT=PASS|FAIL`。`promote` 只认这两样。
- `promote` 需要写配置时，先备份为 `config/providers.live.yaml.bak-<ts>`；
  同配置的纯代码晋升不新增配置备份。`stage.sh rollback` 恢复**最新**备份并请求网关重启。
- `reset`／`promote` 备份复制失败时拒绝覆盖；写入失败时尝试恢复当次备份并非零退出，
  不继续请求重启。恢复也失败则明确报告“状态未知”，保留备份和真实残留，人工核对后再操作。
  这只是异常补偿，不是跨文件事务、掉电恢复或并发写者隔离。
- 自动／手动回滚必须成功复制才能请求重启；重启失败不能由旧进程的健康 HTTP 200 抵消。
  降级发布记录区分 `BACKUP_FAILED`、`CONFIG_RESTORED_NO_RESTART`、`ROLLBACK_FAILED`；
  只有回滚重启及健康检查均成功才记 `ROLLED_BACK`。原发布仍以非零退出，不自动再次发布。
- 重启命令成功和 `/healthz` 200 不是无损切换、实际加载代码版本或业务任务验收证明。
  复制／恢复失败时，先核对日志中的原配置、候选及备份，不对未知配置自动重启。
  离线复验：`python -m pytest -o addopts= -q tests/test_staging_promote.py`；
  使用临时脚本副本、合成配置和假网关／假 curl，不触及真实服务或发布授权。

## 生产侧的安全网（已就位，不属于本目录）

- `orchestra.socket`：端口由 systemd 持有，重启进程时端口不关闭
  （实测：重启窗口内 400/400 请求成功）。
- `gw.sh on` 写 `NO_PROXY` 精确项：客户端不再把 loopback 交给 Clash。
