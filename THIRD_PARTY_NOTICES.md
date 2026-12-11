# 第三方与来源说明

本仓是从 PraxisMesh 公开源码拆分的可选插件；保留原 MIT 版权声明，不携带旧 Git 历史、部署凭据、会话、账号库或下载的第三方源码树。自有代码依根目录 LICENSE 使用 MIT 授权。

FastAPI、Uvicorn、HTTPX、PyYAML、setuptools、pytest 和 Playwright 作为外部依赖安装，不由本仓 MIT 重新授权；其许可证以对应发行包为准。PraxisMesh 为可选宿主依赖。SeatMux、CPA 与官方客户端都是外部集成，不在本仓 vendoring；使用时另行遵守其许可证、服务条款、认证与权限要求。

协议与分层参考记录见 docs/magpie-refactor.md；参考设计不表示捆绑第三方实现。新增外部代码须保留实际版权与兼容许可证，不能把未知来源代码重新标为 MIT。
