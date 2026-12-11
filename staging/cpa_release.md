# CPA 逐腿证据的发布链消费

本页说明 `stage.sh verify --cpa-manifest`、`staging/cpa_release.py` 与
`stage.sh promote` 门禁如何共用同一份 CPA 逐腿证据。它不新增发布器、不改
`gw.sh`、不扩展部署、也不执行 promote。

## 边界

- `cpa_verify.py` 仍是唯一的传输验证器：生成单腿 probe 配置、逐 provider/model
  跑非流式 + SSE、产出 `PASS/FAIL` JSON。本页的 helper **不复制**协议解析。
- `cpa_release.py` 只做**绑定判据**：证据是否仍对应当前候选、当前 manifest、
  当前 CPA binary/config，且每个必需用例真实通过。
- 只读本地 owner 产物；不读 `settings.env_files`，不输出 runtime config 正文、
  key 或 token。config 只被读取用于计算 SHA-256。
- 隔离实例仍是 `127.0.0.1:8010` + `staging/ledger.db`；不启动 CPA，不碰生产。

## 1. verify：生成并绑定逐腿证据

```bash
cd AgentOS/orchestra
./staging/stage.sh verify --cpa-manifest /abs/path/to/cpa-manifest.json
```

行为：

1. 用 `cpa_verify.py config` 从候选克隆出 owned probe 配置
   `staging/results/.cpa-probe-<stamp>.yaml`（原候选只读，0600）。
2. 沿用原有 8010 隔离 Gateway 生命周期与独立 ledger；本次 serve 使用 probe
   配置，所以单腿 alias 存在，原有聚合 alias 仍保留。
3. 原样跑原有别名最小推理；随后跑
   `cpa_verify.py run --cpa-manifest`，产出
   `staging/results/cpa-verify-<stamp>.json`。
4. 用 `cpa_release.py check --manifest/--evidence` 做与 gate 相同的绑定校验；
   失败即 `RESULT=FAIL` 且真实非零退出。
5. 在既有 `verify-<stamp>.txt` 收据中追加（`RESULT` 始终是最后一行）：

   ```text
   cpa_verify=PASS|FAIL
   cpa_binding=PASS|FAIL category=<稳定类别>
   cpa_manifest=<绝对路径>
   cpa_manifest_sha256=<sha256>
   cpa_evidence=<绝对路径>
   cpa_evidence_sha256=<sha256>
   ```

6. 退出时只清理 owned probe 文件与本次启动的隔离子进程；不按端口杀进程。
   失败路径同样清理。

**兼容性**：不带 `--cpa-manifest` 时，verify 的配置、serve、别名探测、收据格式
与退出码完全走旧路径。

## 2. gate：cliproxy 候选必须消费逐腿证据

`stage.sh promote` 的 `gate_ok` 在原有 accept/verify 检查之后：

- `cpa_release.py needs-cpa` 判定候选**任一 provider 有 `cliproxy` 段**时，最近
  一次 `verify-*.txt` 必须带 `cpa_evidence=`；否则拒绝旧聚合 receipt。
- `cpa_release.py check --receipt` 校验：
  - 收据 `RESULT=PASS`、`candidate_sha256` 与当前候选一致；
  - 收据记录的 manifest/evidence 绝对路径与文件 SHA 一致；
  - evidence 为 `PASS`，`candidate_sha256` 与当前候选一致；
  - evidence 的 `required` 覆盖当前候选实际启用的 plan 腿（非流式 + SSE），
    每项对应 case `status=pass`、`ok=true`、观测 provider/model 严格相等，
    且没有 `not_run`；`--control-ledger` 由 stage.sh 固定传入真实生产账本，
    消费者重新读取原生停用状态，不信任证据自报的排除资格。
    停用 Plan 两个 case 仍须存在，标记 `excluded_by_policy / provider_disabled / ok=false`。
    重新启用后旧排除证据即失效；账本不可读则拒绝。无该参数保留全部 Plan 必需的旧策略；
  - manifest 的 `binary_path` / `config_path` 当前文件 SHA 与
    `binary_sha256` / `config_sha256` 一致；`port` 合法且非生产/旧入口；
  - 每个 Google provider（`cliproxy.group` 为 `google` 或 `google:<model>`）
    的 `cliproxy.accounts`，等于按 `manifest.google.accounts` 与
    `manifest.google.model_exclusions` **确定性重算**出的映射：enabled 且未
    排除该腿唯一模型的 prefix→filename；出现 manifest enabled accounts 之外的
    prefix（含 disabled 账号）、auth 文件名不符、或给腿配了排除该模型的账号，
    一律拒绝；
  - 所有 cliproxy provider 的 `base_url` 都是字面 loopback，端口等于
    `manifest.port`。
- 任何一项失败都拒绝 promote。`--approved-degraded` 只豁免聚合 alias 的
  `verify RESULT=FAIL`，**不能**豁免上述 CPA 必需失败。
- 候选没有任何 `cliproxy` 段时不进入本节，普通旧门禁行为不变。
- 门禁的 CPA 判定来自**候选文本**里的 provider 级 `cliproxy:` 键，而不是调用
  `cpa_release.py needs-cpa`：被裁剪的隔离夹具（只复制 `stage.sh`）不会把普通
  候选的既有门禁打成 127。判定为「需要 CPA」而 `.venv/bin/python` 不可执行或
  `staging/cpa_release.py` 缺失时是**硬失败**（明确报错并给出下一步），不会
  静默跳过，也不会让 helper 缺失退化成不可读的 127。

### 账号资格（disabled 与模型排除）

- **谁产出**：`cpa_runtime materialize` 从 vault auth 的 `disabled` /
  `excluded_models` 生成 `manifest.google.accounts`（仅 enabled）与
  `manifest.google.model_exclusions`（与 enabled accounts 同键，可为空列表）。
- **谁消费**：本模块 `check` 按这份 manifest **确定性重算**每条 Google 腿
  应有的 `prefix → filename` 并逐项比对。它不读 vault、不读 auth 文件、不把
  「manifest 没写排除」解释成「没有排除」：缺 `model_exclusions`、键集不符或
  值不是模型名列表时直接 `manifest_field_invalid`。
- **失败时**：`cliproxy_accounts_mismatch` 表示候选与 manifest 资格不一致。
  下一步不是改候选凑数，而是补授权/换账号，重新
  `materialize` → `candidate` → `verify`；若 manifest 本身缺字段，重跑
  `materialize` 生成资格映射。
- disabled 与模型排除**都在 manifest 里显式表达**，门禁不靠网关猜。

## 3. helper CLI

```bash
# gate 用：解析收据并校验其指向的 manifest/evidence
.venv/bin/python staging/cpa_release.py check \
  --candidate staging/providers.candidate.yaml \
  --receipt staging/results/verify-<stamp>.txt

# verify 内联用：尚无收据时直接绑定路径
.venv/bin/python staging/cpa_release.py check \
  --candidate staging/providers.candidate.yaml \
  --manifest /abs/path/cpa-manifest.json \
  --evidence staging/results/cpa-verify-<stamp>.json

# 候选是否需要 CPA 证据：0=需要，3=普通候选，2=参数/读取错误
.venv/bin/python staging/cpa_release.py needs-cpa \
  --candidate staging/providers.candidate.yaml
```

退出码：`0` 绑定通过；`1` 绑定/读取不成立；`2` 参数错误。

## 4. 稳定失败类别（下一步）

失败信息只给 `category=<稳定类别>` 与下一步动作，不含 config 正文/key。常见：

| 类别 | 含义 / 下一步 |
| --- | --- |
| `receipt_legacy` | 最近 verify 是旧聚合 receipt；重跑 `verify --cpa-manifest` |
| `receipt_sha_mismatch` | 收据记录的 manifest/evidence SHA 与文件不符；重跑 verify |
| `receipt_candidate_mismatch` | 收据属于旧候选；对当前候选重跑 verify |
| `evidence_result_not_pass` | 逐腿结果为 FAIL；修复失败腿后重跑 verify |
| `evidence_candidate_mismatch` | 证据属于旧候选；重跑 verify |
| `evidence_required_missing` | required 缺当前候选 plan 腿；重跑完整 verify |
| `evidence_required_not_pass` | 必需 case 未 PASS；修复后重跑 verify |
| `evidence_not_run` | 必需 case not_run；重跑 verify |
| `evidence_identity_mismatch` | 观测 provider/model 与目标不符；修复路由 |
| `evidence_manifest_mismatch` | 证据绑定的 manifest/binary/config/port 已变；重跑 verify |
| `binary_sha_mismatch` / `config_sha_mismatch` | binary/config 被替换或启动改写；重跑 runtime checkpoint 后 verify |
| `manifest_google_missing` / `cliproxy_accounts_mismatch` | google 资格映射缺失或不一致（disabled/模型排除）；补授权或换账号后重跑 materialize/candidate/verify |
| `cliproxy_base_url_mismatch` | cliproxy provider 未指向 manifest loopback 端口；修正候选 |

## 5. 回滚

改动仅限：

- `staging/stage.sh`：`verify` 新增可选 `--cpa-manifest` 与 gate 追加 cliproxy
  检查；
- 新增 `staging/cpa_release.py`、`staging/cpa_release.md`、
  `tests/test_cpa_release.py`。

回滚方式：还原 `stage.sh` 的上述两处 hunk，并删除三个新增文件即可。由于
`--cpa-manifest` 是可选参数、无 cliproxy 候选不进入新门禁，回滚不需要改配置、
不需要迁移数据，也不影响既有 `verify-*.txt` / `accept-*.txt` 的读取。`gw.sh`、
生产服务、候选/live、vault 与 ledger 均未被本改动写入。

## 6. 验证

```bash
bash -n AgentOS/orchestra/staging/stage.sh
cd AgentOS/orchestra && .venv/bin/python -m pytest -q tests/test_cpa_release.py
```

测试全部使用本地临时假文件（假 binary/config/manifest/evidence），不启动真实
CPA、不连接账号、不发送 LLM 请求，也不重跑旧 suite。
