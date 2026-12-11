# WorkBuddy 接入与运行说明（历史 / 已退役）

> **状态：已退役（历史归档，不再用于启用已删除服务）。**
>
> - 根据已批准的移除计划，WorkBuddy 及对应网关（`workbuddy_hy4`、`workbuddy_ds_sg`、`wk-hy4`、对应 alias 以及 Super 中的 WorkBuddy DS fallback）已从活跃目标与网关配置中移除；当前 Sub 生产顺序为 `hydrogen4 → cpa-luna`（统一任务入口 `./gw.sh sub --cwd "$PWD"`，保留 Super 其他成员）。
> - **删除范围边界**：已批准的删除范围仅限 WorkBuddy 及对应网关，**不等于删除 CPA、SeatMux 或其他保留模型**。
> - **运行卸载与回退备份**：WorkBuddy 独立 `127.0.0.1:8788` 服务及活动安装/状态目录计划在发布后卸载，卸载前先保留一份私有离线回退备份；主会话尚未执行的运行卸载与发布不在此宣称已验收。
> - **保留历史证据**：下文 2026-11 接入说明、8788 服务部署步骤、历史测试结果与失败证据仅作历史归档保留，**不再指导启用或部署已删除的 WorkBuddy 服务**。

## 当前状态与用途（2026-11-09 历史记录）

2026-11-09：上游已下载，HY4 已加入测试区候选的 Sub 第二位；**未部署 WorkBuddy、未晋升生产、未切换流量**。

- 上游：<https://github.com/ardeyouxipianyi/workbuddy2api-hub>，MIT；保留原许可证。
- 本地目录：`staging/upstreams/workbuddy2api-hub-yTjDKLwZ/`。
- 下载提交：`15ec7fc4abd8c3eb9f1d554dace1a3d3b285f035`；浅克隆，下载后工作树干净。
- 复用现有 `openai_compatible` adapter 和本网关 `translate: true`；不新增 adapter，不依赖 CPA，也不启用上游实验性 Anthropic 接口。
- 本次检查了 GitHub 页面、仓库源码和现有网关实现。独立互联网搜索工具返回 API 错误，未获得搜索结果；不据此声称没有其他方案。

## 生产路由与协议（2026-11-09 已晋升，现已退役）

`config/providers.live.yaml` 与候选一致：

```text
agentos-subordinate
  1. antigravity_gemini / gemini-3.8-flash-high
  2. workbuddy_hy4 / hy4-preview-f（free 档，x0.00）

agentos-superior
  1. cliproxy_codex_anthropic / gpt-6.1-sol
  2. antigravity_opus / claude-opus-4-6-thinking
  3. workbuddy_ds_sg / deepseek-v4.1-flash-sg   ← WorkBuddy ds-sg，在官方 PAYG 之前
  4. deepseek_anthropic / deepseek-flash（官方现金 PAYG，保留作最后兜底）

workbuddy-hy4 → workbuddy_hy4 / hy4-preview-f（独立验收入口）
workbuddy-ds  → workbuddy_ds_sg / deepseek-v4.1-flash-sg（独立验收入口）
```

2026-11-09 第二次调整（用户要求）：`deepseek-v4.1-flash-sg` 从 Sub 撤下，
放到 Super 的官方 DeepSeek PAYG **之前**。Sub 现在只有两条腿（Gemini、HY4 free），
**没有现金兜底**；Super 仍保留官方 DeepSeek 作最后一级。
两个角色池按列表顺序尝试套餐候选，不是仅靠 tier；已有健康会话仍保持粘滞，
费用、能力、额度和熔断规则不变。其它已有 alias 不改。

```text
Anthropic 客户端 → 本网关 IR / codec → OpenAI Chat Completions
              → http://127.0.0.1:8788/v1/chat/completions → WorkBuddy 账号（当前 intl）
```

provider 使用 `WORKBUDDY_API_KEY`，不把密钥写入 YAML；本机回环连接显式 `proxy: none`。**不设置 `X-Realm`**：当前 5 个账号全部在 `intl`，实测写 `X-Realm: cn` 会得到
`503 no usable account for realm 'cn'`；不写时按模型自动选出口（实测 `egress=direct`）。

### 为什么选择 `hy4-preview-f`

不能使用未确认的简写 `hy4`。下载版本的 `wb_catalog.py` 中：

- `hy4-preview-f` 是 **free 档**：`/v1/models` 元数据 `credits: "x0.00"`，源码注释也称其为 *the free hy4-preview-f*；支持工具、图片、推理，最大输入 1,000,000、最大输出 64,000 token；不能关闭 thinking。
- `hy4-preview`、`hy4-preview-dev`、`hy4-preview-x` 标记 `x0.29`（付费档），不要混用。

**实测（2026-11-09，intl 账号）**：`hy4-preview-f` 普通对话 200（3.4s，thinking 171 tokens），工具调用 200（`stop_reason=tool_use`，参数 `{"city":"Paris"}`）；经隔离网关 8010 的 Anthropic→OpenAI 转换同样 200，`x-gateway-provider: workbuddy_hy4`、`translate:anthropic->openai`。

响应里的 `usage.credit=0.03` 是上游返回的计量字段；目录倍率仍是 `x0.00`。如果要求绝对零积分消耗，需要登录**国内（cn）**免费账号——当前 5 个账号全部是 intl。`windows: []` 表示没有接入官方额度窗口，不能解释成无限容量。

转换不保证 thinking 等价：Anthropic thinking budget 不会等价发送到 OpenAI，返回的无 Anthropic 签名 reasoning 不会伪造成签名 thinking。工具参数可能缓冲到流结束才输出 Anthropic tool blocks。

## 便捷入口与后续动作（历史操作记录，已退役，勿用于启用已删除服务）

当前可直接运行，不联网、不需要新 Key、不启动服务：

```bash
staging/stage.sh check
```

本次结果：配置通过；明确报告缺少 `WORKBUDDY_API_KEY`，**这不是可用性验收通过**。日志：`staging/results/workbuddy-candidate-check-20261109.log`。

另用实际 `Router`、候选配置和临时账本离线验证：首选 Gemini、排除第一腿后选择 HY4、Anthropic 入口产生 OpenAI 出口、HY4 独立 alias 可选、Super 与其它已有 alias 保持不变，断言全部通过。日志：`staging/results/workbuddy-route-check-20261109.log`。该验证未发送上游 HTTP，不能代替真实账号推理测试。

可复跑的接入回归：`python -m pytest -q tests/test_workbuddy_candidate.py`。6 项用例通过（0.31 秒），覆盖候选契约、两种首选/降级状态，以及真实 Gateway 经 MockTransport 的普通响应、SSE 和工具调用/结果往返（核对真实模型名、不写 X-Realm、Bearer 鉴权和 OpenAI 路径）。配置副本移除凭据文件设置，账本放临时目录；不读取真实凭据、不起上游服务。日志：`staging/results/workbuddy-candidate-tests-20261109.log`。

WorkBuddy 服务已在 `127.0.0.1:8788` 由 `workbuddy-hub.service` 常驻；浏览器账号授权后实测 5 个 intl 账号就绪。服务 API Key 与面板密码分别保存在
`~/.local/state/workbuddy2api-hub/service.env` 与 `panel.password`（0600）。后续 AI 应负责校验真实目录、测试、记录与晋升；不要求人手工创建配置、复制哈希或填写验收文件。浏览器账号授权本身不能伪造，也不能用自造 API Key 代替。

部署时仅绑定 `127.0.0.1:8788`；目前该端口未占用，但启动前必须重查。不要运行未经审查的上游一键脚本，不使用默认 `admin` 面板密码。容器部署应固定版本或 digest，而不是长期依赖可变 `latest`。本机上游 HTTP(S) 出站使用 `127.0.0.1:7890` 代理；回环请求不走代理。

账号与服务就绪后，先核对使用同一 API Key（**不写 `X-Realm`**）的 `/v1/models` 是否真正列出 `hy4-preview-f`，再做普通响应、SSE、工具调用往返和错误降级验证。不能只测试 `agentos-subordinate` 的 200，因为那可能仍是第一腿 Gemini 回答。

复用现有测试区流程：

```bash
staging/stage.sh check
staging/stage.sh accept
staging/stage.sh verify --aliases 'agentos-subordinate workbuddy-hy4'
# 所有运行消费证据满足后，且用户明确要求上线，再由 AI 执行：
# staging/stage.sh promote
```

`verify` 默认每次 `max_tokens=256`，HY4 不能关闭 thinking，可能只返回思考而没有正文；这应视为真实失败，而不是伪造可见文本或改写 PASS。若遇到，应调整隔离验收的合理生成预算并补测试后重跑，而不是据此宣称 HY4 不可用。

## 失败的含义与下一步

| 现象 | 含义与下一步 |
|---|---|
| `缺 WORKBUDDY_API_KEY` | 本地服务 Key 尚未接线；服务部署后由 AI 安全持久化并接入既有凭据文件，不能填写假 Key 当作验收。 |
| 8788 连接失败 | 本地 WorkBuddy 服务未部署或未运行；先查进程与监听，不能据此判账号或模型失效。 |
| 401 / 403 | 检查本地服务 Key 与上游账号授权，两层认证不可混淆；不打印令牌。 |
| 模型列表缺 `hy4-preview-f` | 查 Key 的 realm、账号状态和实际模型目录；不静默改成 `hy4-preview`（x0.29 付费档）。 |
| 只有 thinking、没有正文 | 检查生成预算与上游输出；保留失败证据，不能把思考当可见正文。 |
| Sub 未落 HY4 | 先检查第一腿是否仍健康、是否为旧粘滞会话；使用 `workbuddy-hy4` 独立入口和 `x-gateway-provider` 验证，而不是停用生产第一腿。 |

## 本次网关审验与证据

2026-11-09，审验覆盖网关请求链、IR/codec、SSE、路由、额度与角色池管理；不是完整第三方项目安全审计，也不宣称网关已无任何缺陷。修复/清理共 26 条，主要包括：

- SSE 首帧 error 可在发给客户端前正常换腿；半途 error、空流和异常截断不再伪装成功，不在流已开始后重放请求。
- thinking-only 重试逐次结算实际用量；缺失 usage 保持未知，补齐 OpenAI 流式 usage 请求、晚到的输入/缓存读数及缓存创建 token 计数。
- CPA 后续账号调用受共享 deadline 真正约束；取消和初始化失败不遗留预占。
- OpenAI 空 200 与错误字段类型封闭处理；准入识别 `max_completion_tokens` 和工具结果内嵌图片。
- 无签名 reasoning 历史不伪造成合法 Anthropic thinking，转换保持多模态内容顺序。
- 角色池管理与运行时共用 `outbound_for`，支持 HY4 这类显式翻译渠道；有序付费池不再被原生协议偏好重排。
- groups-only 配置可加载，模型发现包含路由组；拒绝非有限 Retry-After；减少流观察器保留整段正文和重复序列化。

**明确保留的旧策略风险：** `antigravity_limits` 的聚合余量仍可能把某个账号的额度错误改判成削峰。直接改变它会改变既有的短冷却及 PAYG 阻断语义，本次未擅自改变付费/救援规则；它不是已修复项。当前生产使用 `cpa_antigravity`，不是该旧格式；CPA 聚合读数不能反驳单腿 429 的现有限制保留。不能据当前生产不使用它推导该旧格式没有风险。

协调者在最终源码版本上独立执行以下两批 Python 回归，每批 3 个文件、串行运行：

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -o addopts='' -q tests/test_workbuddy_candidate.py tests/test_gateway_translation.py tests/test_model_pools.py
# 50 passed in 7.39s
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -o addopts='' -q tests/test_gateway_e2e.py tests/test_core_translation.py tests/test_smart_cc_candidate.py
# 90 passed in 85.62s
node --test tests/test_dashboard_pools.mjs
# tests 21 / pass 21 / fail 0
```

合计 **140 个 Python 用例及 21 个 Node 用例通过**；这是聚焦回归，不是全仓测试。HTTP E2E 使用临时本地假上游，HY4 请求使用 MockTransport，没有消费真实 WorkBuddy 账号额度。

日志：

- `staging/results/workbuddy-integration-regression-20261109.log`
- `staging/results/workbuddy-http-regression-20261109.log`
- `staging/results/workbuddy-dashboard-pools-20261109.log`

两批 Python 日志绑定同一源码 SHA-256：`9ba24c54ac13a36793604a9b8aef7a715113ec103289a48257e5508ea19c520e`。
`git diff --check` 通过。源码修复尚未通过生产晋升部署，不能宣称运行中的旧进程已获得这些修复。

## 晋升记录（2026-11-09 13:21，池顺序调整）

- 候选：Sub 去掉 ds-sg（只剩 Gemini + HY4 free）；Super 在官方 DeepSeek PAYG
  前插入 ds-sg。
- `accept-20261109-131908.txt`：PASS。
- `verify-20261109-132036.txt`：`RESULT=PASS`（含 CPA 逐腿绑定）。
- `promote`：备份 `config/providers.live.yaml.bak-20261109-132116`，写入
  sha=`8993052227…`，零停机重启，`/healthz` 200。
- 生产实测：`agentos-subordinate` → `antigravity_gemini`（第一腿健康）；
  `agentos-superior` → `workbuddy_ds_sg/deepseek-v4.1-flash-sg`
  （前两条 Plan 腿真实额度耗尽，按池顺序下沉到 ds-sg，未走到官方 PAYG）。
- 回归：`tests/test_workbuddy_candidate.py` 覆盖两池逐级顺序，含最后一级官方
  PAYG 需 Plan 已确认耗尽的闸门。

## 晋升记录（2026-11-09 13:07）

- `accept-20261109-130537.txt`：PASS（三批：policy/router/quota、gateway/config/thinking、promotion）。
- `verify-20261109-130707.txt`：`RESULT=PASS`；`cpa_verify=PASS_WITH_DEGRADED`，
  Codex 503 / Opus 429/503 是真实订阅额度耗尽，记为 degraded（失败读数保留），
  `cpa_binding=PASS`。`hy4-preview-f` 非流式曾被 `MAX_TOKENS=64` 判成
  `no_visible_text`（thinking 吃掉预算），已把逐腿预算提到 1024 后通过。
- `promote`：备份生产配置 `config/providers.live.yaml.bak-20261109-130752`，
  写入候选（sha=`ed5cc11a…`），零停机重启，`/healthz` 200。
- 生产实测：`workbuddy-hy4` 200/`hy4-preview-f`、`workbuddy-ds`
  200/`deepseek-v4.1-flash-sg`、`agentos-subordinate` 新会话 200 落
  `antigravity_gemini`（第一腿健康，符合池顺序）。

**验收机制修正（附带回退路径）**：`staging/cpa_verify.py` 把上游 429/502/503
计为 `degraded` 而非硬 FAIL（400/身份错误/SSE 截断仍 FAIL）；`staging/cpa_release.py`
接受 `PASS_WITH_DEGRADED` 但要求 degraded 用例的 error 仍属 429/502/503；
`staging/cpa_runtime.py checkpoint` 在 config 与 vault 一致、manifest 哈希过期时
也对齐 `config_sha256`（此前只在 secret 轮换时刷新，导致门禁永久过期）。
回退：恢复 `staging/providers.candidate.yaml.bak-20261109-125...` 前的生产备份并
`staging/stage.sh rollback`；机制改动对应测试在 `test_cpa_verify.py`、
`test_cpa_release.py`、`test_cpa_runtime.py`。

## 撤销本次准备

尚未上线，无需重启生产。只从候选移除 `workbuddy_hy4` provider、`workbuddy-hy4` alias，以及 Sub 中的 `workbuddy_hy4/hy4-preview-f` 一项，即恢复本次接入前的路由。保留下载目录和验证日志作为证据；不要覆盖候选中的其他工作。若未来已上线，再使用既有 `staging/stage.sh rollback` 流程。
