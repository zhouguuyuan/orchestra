# 可选 Rust 内核

增量提取 SSE 的 data 行，允许 flush 消费未以空行结尾的尾帧。终态、用量与重试由网关负责。

在仓库根目录、已装本项目和测试依赖的 CPython >=3.10 虚拟环境运行。源码构建另需稳定版 Rust；已有匹配平台的 wheel 时只需安装 wheel。不要用原生 wheel 替换主程序。

```sh
python -m pip install 'maturin>=1.9,<2'
maturin build --release --locked --manifest-path native/Cargo.toml --out native/target/wheels
python -m pip install native/target/wheels/orchestra_sse_kernel-*.whl
python -c "from orchestra.core.stream import SSESplitter as active; assert active.__module__.startswith('orchestra_sse_kernel')"
python -m pytest -q tests/test_sse_kernel.py
```

新进程自动加载。若扩展已安装但加载报错，检查平台与解释器 ABI；不会静默吞掉损坏的安装。要回退，在同一环境执行 `python -m pip uninstall orchestra-sse-kernel`，下次启动自动改用 Python。运行中的服务须按原发布流程安全重启。
