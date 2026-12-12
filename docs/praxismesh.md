# PraxisMesh 可选部署模式

Orchestra 独立运行不需要 PraxisMesh。这里的 Manifest、部署描述与 Python 适配器是项目自己的可选集成，不把产品定位降为某个平台的网关。

## 从插件市场一键部署

在 PraxisMesh 工作台的“扩展”中选择 Orchestra，检查固定来源、版本和四项权限，再选择“部署并启用”。这与原来的“安装并保持禁用”不同：前者明确授权联网安装软件和登记可执行 Runtime，后者仍只复制插件快照，不运行下载脚本。

平台按自身随包发布的索引下载固定 Git commit，检查 Manifest，建立插件专有 Python 环境，安装本项目依赖，保留私有安装日志，再启用插件并接入同一 Task/Run/Events 与原生收据。不会在平台解释器内 import 第三方包，也不会复制账号或安装实例。

部署同时启动由该插件拥有的用户级常驻服务并做本机健康检查；常用命令为 `praxismesh orchestra on / off / status`，工作台有对应按钮。独立模式使用 `orchestra on / off / status`，无需进入源码目录；两种入口复用同一个服务模块。首次部署生成独立的空白 `providers.yaml`，结果为 `installed_unconfigured`：**软件与平台接线已安装，Provider 认证和模型目标尚未配置。** 不冒称模型已可用，不扫描已有账号或自动接管正在运行的网关。后续在这个私有配置中明确选择自己的认证和目标；原生权限、费用和真实任务验收仍分别执行。

CLI 等价入口（从 PraxisMesh 源码根）：

```bash
python -m praxismesh plugin deploy-index orchestra \\
  --index praxismesh/plugins/index.json \\
  --grant network --grant process.execute --grant workspace.read --grant workspace.write
```

部署后普通 `praxismesh run TASK --runtime orchestra` 和平台 API 可发现并消费已部署 Runtime，不需要手工注册 Python 回调。插件停用、切换版本或卸载后，后续执行将拒绝；已运行任务仍由其原生 Run 生命周期取消。卸载保留私有环境、配置和日志，防止删除用户认证或成果；不自动清理用户数据。

## 可选免网关原生任务模式

0.1.5 部署描述增加 `[runtime.native]`：同一个 `orchestra` Runtime 可由已适配的平台显式选择 native 模式，使用 `task --channel {channel} --cwd {cwd} --timeout {timeout}`，通过无配置 `targets` 发现客户端；不读取 Gateway config/url，也不要求启动服务。原有 managed `sub` 接线保留。

该元数据只开放 `claude-native/claude-official`，平台消费者的源码适配、固定索引升级和用户实例部署仍须分别验收；元数据存在不等于旧平台已实现。Gemini 独立入口虽然可用，但不在此次平台白名单中，不宣称端到端支持。两种模式的模型参数语义不同：managed 选择 canonical target ID，native 可选传原生模型 ID，不能混用。具体原生契约与边界见 [Gemini CLI 与接线矩阵](gemini-native.md)。

## 独立环境中的显式 SDK 适配

若由可信宿主自行安装 Orchestra 和 PraxisMesh，可使用 `orchestra.praxismesh_plugin.register()`，或者显式入口 `orchestra-praxismesh`。宿主须先在同一个 data-home 登记并启用对应版本的市场插件。该方式不自动发现或 import 市场下载代码。

已有网关工作台仍通过公开 HTTP 契约读写候选，Orchestra 保持唯一配置 producer；平台不复制选池、账号、认证或候选发布逻辑。默认不连接既有生产服务；连接、发布与重启使用各自明确授权的入口。

## 研究依据

- https://packaging.python.org/en/latest/guides/creating-and-discovering-plugins/ ：复用独立 Python 分发原则；不采用自动 entry point import，以保留 PraxisMesh 的显式宿主信任边界。
- https://packaging.python.org/en/latest/specifications/entry-points/ ：标准 console script，避免自建命令生命周期包装器。
- https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/licensing-a-repository ：独立仓根目录保留 MIT 正文，外部依赖许可分别处理。
