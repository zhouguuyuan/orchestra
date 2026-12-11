# 固定版官方 CPA 零凭据隔离启动切片

本切片只做一件事：把**指定 SHA256 的官方 `cli-proxy-api` binary** 拉起来，让它只能连到本机既有 mock 上游，并做 chat / messages 的最小真实往返。它不是完整迁移，也不覆盖 Google/Codex 全协议矩阵。

## 固定输入

- binary：`staging/cliproxyapi-official-v8.0.57-XQuw0c4S/binary/cli-proxy-api`
- SHA256：`047e384525c93abe1c98cdf3769ed5b720f621030f9777254c2985c11904c985`
- 官方版本：v8.0.57，commit `c2f402b45643f0740d70b9010fd7d8d0aab7ef65`
- 上游：`orchestra.mock_upstream`（OpenAI chat + Anthropic messages，含 SSE），**CPA 直接连接既有 mock 端口**；不存在中继或兼容垫片（旧方案已于 2026-11-06 撤销，见下）

binary 在执行前按 1 MiB 分块流式计算 SHA256；不匹配直接拒绝，**不会 exec**。工具不接受其他 binary 路径的生产部署，也不接受任意配置或真实凭据。

### 既有 mock 的 SSE 事实（直连，无中继）

CPA v8.0.57 **直接连接既有 mock 端口**。成功路径由 `mock_upstream` 自己发出带 `finish_reason: "stop"` 的 chunk，CPA 因此可以直接消费该 SSE；不存在第二个 mock 服务、中继或补帧进程，配置中的 `base-url` 与实际 mock 端口一致。

负向判据仍然必须成立：只有 `finish_reason: "stop"` 不算通过。若流缺少 `data: [DONE]` / `message_stop`，或响应在事件中途被截断，探针**必须失败**，不得由客户端或中继补一个成功结尾。

> **已于 2026-11-06 撤销：SSE 兼容垫片 / 中继方案**
>
> 以下为撤销前原文，仅作历史记录，**不是当前运行步骤**，不得照此部署：
>
> > 实测 CPA v8.0.57：mock 的 OpenAI SSE 只发 content/usage/`[DONE]`，从不发带 `finish_reason` 的 chunk，CPA 会以 `upstream stream closed before any chunk carried finish_reason` 拒绝该流（messages SSE 也走同一 OpenAI 兼容上游）。
> >
> > 为遵守“不改 mock 源码”，工具在 CPA 与 mock 之间加了一个**只监听 `127.0.0.1` 的 SSE 兼容垫片**：
> >
> > - 真实 mock 跑在内部 loopback 端口；
> > - 配置里的 `base-url` 指向垫片端口；
> > - 垫片把请求原样转发给 mock，只在 `[DONE]` 前补一个仅含 `finish_reason: "stop"` 的空 delta chunk；
> > - Landlock 只放行垫片端口，真实 mock 的内部端口对 CPA 不可达；
> > - 非流式响应、Anthropic SSE 原样透传，不改变正文。
> >
> > 垫片是协议缺陷的最小修正，不是生产组件，也不扩大任何网络访问面。
>
> **撤销原因**：中继在 EOF（`[DONE]`）处补成功帧，会把上游“提前断流”伪装成正常结束，从而掩盖断流缺陷；成功帧本应由成功路径自己给出。
>
> **可证伪条件**：
> - 源码中不存在中继/垫片实现，进程也不再额外监听第二个 loopback 端口（只有 CPA 与既有 mock 各自的端口）；
> - 断流负控（截断且缺 `[DONE]`/`message_stop`）在测试中失败；若该负控反而通过，说明撤销不成立或探针被放宽。

## 用法

```bash
.venv/bin/python -B staging/cliproxyapi.py smoke \
    --output staging/results/cliproxyapi-smoke.json
```

失败（含启动失败、探针失败）退出码非 0，并且同样写 JSON 证据。证据包含：binary 核验值、端口、Landlock ABI、四项请求的逐项结果、失败时的 CPA 日志尾部。

聚焦测试（只跑这一条）：

```bash
.venv/bin/python -B -m pytest -o addopts= -q tests/test_cliproxyapi_stage.py
```

## 实际约束

1. **私有运行目录**：`tempfile.mkdtemp` 创建 0700 目录，内含 `home/`、`xdg-*/`、`auth/`、`logs/`、`tmp/`、`work/`；config 以 0600 创建。
2. **配置零凭据**：只生成 literal `127.0.0.1` 的假上游：
   - `server.host/port` 独立 loopback，排除 8000 / 8080 / 8317；
   - `management.secret-key` 为空，panel 与自动更新关闭；
   - `access.api-keys` 只有运行时生成的 `sk-mock-*` 假 key；
   - `api-keys.openai-compatibility` 只有 `prefix: acct-a` + `sk-fake-mock-upstream`；
   - `oauth.auth-dir`、`server.kv-store.path` 指向私有目录；
   - `routing.force-model-prefix: true`，重试为 0；
   - request/file logging、debug、usage、pprof、plugins 全部关闭。
3. **环境白名单**：CPA 子进程只保留 `PATH/LANG/LC_*/TZ`，其余由工具重建。`HOME`、`XDG_*`、`TMPDIR` 指向私有目录；`PGSTORE`、`GITSTORE`、`OBJECTSTORE`、代理变量、CPA 插件变量、`PYTHONPATH` 不会继承。cwd 是私有 `work/`，不会在仓库根目录自动读 `.env`。
4. **Landlock**：父进程先查询 ABI，再用独立、单线程的 Python child 执行 `prctl(NO_NEW_PRIVS)` → `landlock_create_ruleset` → 只放行配置中 mock 端点（`orchestra.mock_upstream` 的既有 loopback 端口，CPA 直连该端口）TCP 端口的 `CONNECT_TCP` → `landlock_restrict_self` → `execve(binary)`。ABI < 4、syscall 失败或规则安装失败都会明确报错，**不会静默放宽**。未使用 root、netns、全局防火墙。
   - 只声明 **TCP connect** 约束；不声称拦截 UDP/DNS，也不声称文件系统沙箱。
   - mock 配置是 literal loopback 且 `--local-model`，正常后台外网入口被关闭。
5. **进程生命周期**：两个子进程均以独立 session 启动；正常／异常退出时回收各自整组，组长已退出也不跳过同组后代。TERM 等待 5 秒，必要时 KILL 后再有界确认 2 秒；权限不明或回收未完成明确失败，不吞超时。某组清理失败仍尝试其他自有进程与日志读者，保留私有运行目录，不删除可能仍在写入的状态。冒烟的四项结果即使通过，收尾异常仍使整体 `ok=false` 且退出非零，已完成逐项结果保留。绝不按端口或进程名杀其他服务；不覆盖主动脱离 session 的后代，不构成 OS 沙箱。
6. **日志与响应有界**：子进程输出由父进程线程有界落盘（512 KiB，超出继续 drain）；HTTP 响应 2 MiB 上限，SSE 单行 256 KiB 上限。

## 冒烟判据

不是 `GET /v1/models = 200`。四项都必须通过：

| 请求 | 判据 |
| --- | --- |
| `POST /v1/chat/completions` 非流式 | 200，正文包含 mock 文本，`finish_reason=stop` |
| `POST /v1/messages` 非流式 | 200，正文包含 mock 文本，`stop_reason=end_turn` |
| `POST /v1/chat/completions` SSE | 正文增量拼出 mock 文本，收到 `data: [DONE]` |
| `POST /v1/messages` SSE | 正文增量拼出 mock 文本，收到 `message_stop` |

模型名为 `acct-a/mock-model`（正确 prefix）。

## 明确不做

- 不写生产/候选 YAML，不改 `gw.sh`，不动服务、真实账户、SQLite 或任何密钥。
- 不访问外网、不下载、不编译。
- 不把本切片说成完整 Google/Codex 协议矩阵或完整迁移验收。
