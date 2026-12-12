# 旧发布入口已退役

当前独立 Orchestra 的配置与账本由所选实例持有，候选与运行配置同目录。使用 `orchestra publish` 复用配置校验、备份和仅本实例重启，不再执行旧网关 check/accept/verify/promote 协议。

本目录的旧脚本、历史结果和迁移工具不是当前发布门禁。`stage.sh` 会明确拒绝操作，不能恢复旧服务或修改旧生产配置。

旧协议原文与旧脚本保存在 [历史发布协议](../docs/archive/legacy-staging.md) 和 `docs/archive/legacy-stage.sh.txt`，只作为离线证据；历史回归使用临时配置和假服务，不构成真实生产验收。

当前使用说明：[README](../README.md)、[本机统一入口](../docs/local-entry.md)。
