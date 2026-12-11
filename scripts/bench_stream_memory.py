#!/usr/bin/env python3
"""零外网的流式内存对照；逐块生成、逐块消费，不在测试端保存回复。"""
from __future__ import annotations

import argparse
import asyncio
import gc
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import tracemalloc

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from orchestra.config import GatewayConfig


def memory() -> dict[str, int]:
    """Linux 进程指标，单位 KiB；不能读取的项保持缺失。"""
    values = {}
    for filename, keys in (
        ("status", ("VmRSS", "VmSwap", "VmHWM")),
        ("smaps_rollup", ("Pss", "SwapPss")),
    ):
        try:
            for line in Path(f"/proc/self/{filename}").read_text().splitlines():
                key, _, value = line.partition(":")
                if key in keys:
                    values[key] = int(value.split()[0])
        except OSError:
            pass
    return values


class GeneratedStream(httpx.AsyncByteStream):
    def __init__(self, count: int, frame: bytes) -> None:
        self.count, self.frame, self.closed = count, frame, False

    async def __aiter__(self):
        for _ in range(self.count):
            yield self.frame
            # 允许并发流真实交错，而非单条流一次消耗完毕。
            await asyncio.sleep(0)
        yield (b'data: {"choices":[],"usage":{"prompt_tokens":7,'
               b'"completion_tokens":11}}\n\ndata: [DONE]\n\n')

    async def aclose(self):
        self.closed = True


async def run(args) -> dict:
    if args.engine_source:
        spec = importlib.util.spec_from_file_location(
            "orchestra.engine_memory_baseline", args.engine_source
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        Gateway = module.Gateway
    else:
        from orchestra.engine import Gateway

    frame = (b'data: ' + json.dumps({
        "choices": [{"index": 0, "delta": {"content": "x" * 4096}}]
    }).encode() + b'\n\n')
    count = max(1, int(args.mib * 1024 * 1024 / len(frame)))
    streams = []

    def handler(request):
        # 唯一上游是内存中的 MockTransport，不会连接真实模型服务。
        stream = GeneratedStream(count, frame)
        streams.append(stream)
        return httpx.Response(200, stream=stream,
                              headers={"content-type": "text/event-stream"})

    os.environ["GW_MEMORY_BENCH_KEY"] = "mock-only"
    with tempfile.TemporaryDirectory(prefix="stream-memory-", dir=args.work_dir) as tmp:
        cfg_path = Path(tmp) / "providers.yaml"
        cfg_path.write_text(yaml.safe_dump({
            "providers": {"mock": {
                "adapter": "openai_compatible", "base_url": "http://mock.invalid",
                "api_key_env": "GW_MEMORY_BENCH_KEY", "cache_domain": "mock",
                "billing": "payg", "tier": 1, "models": {"mock-model": {}},
            }},
            "model_aliases": {"bench": ["mock/mock-model"]},
        }))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gw = Gateway(GatewayConfig.load(cfg_path), Path(tmp) / "ledger.db", client=client)
            gc.collect()
            before = memory()
            # 与 Python 堆快照分开记录追踪器本身的存储成本。
            tracemalloc.start(1)
            samples = [before]

            async def one(index):
                result = await gw.handle("openai", {
                    "model": "bench", "stream": True, "max_tokens": 32,
                    "messages": [{"role": "user", "content": "synthetic benchmark"}],
                }, {"x-session-id": f"bench-{index}"})
                total = 0
                next_sample = 1024 * 1024
                try:
                    async for chunk in result.stream:
                        total += len(chunk)
                        if total >= next_sample:
                            samples.append(memory())
                            next_sample += 1024 * 1024
                finally:
                    await result.stream.aclose()
                return total

            started = time.perf_counter()
            totals = await asyncio.gather(*(one(i) for i in range(args.concurrency)))
            duration = time.perf_counter() - started
            gc.collect()
            current, peak = tracemalloc.get_traced_memory()
            tracker = tracemalloc.get_tracemalloc_memory()
            tracemalloc.stop()
            after = memory()
            stats = gw.ledger.stats()
            records = [{"usage": r.usage, "status": r.status} for r in gw.records]
            active = len(gw._active_calls)
            await gw.aclose()
            gw.ledger.close()

    return {
        "engine_source": str(args.engine_source) if args.engine_source else "current",
        "stream_mib": args.mib, "concurrency": args.concurrency,
        "duration_s": duration,
        "bytes_received": totals, "before_kib": before, "after_gc_kib": after,
        "sampled_peak_kib": {key: max(s.get(key, 0) for s in samples + [after])
                             for key in before},
        "python_traced_current_bytes": current, "python_traced_peak_bytes": peak,
        "tracemalloc_overhead_bytes": tracker,
        "records": records, "active_calls": active,
        "open_reservations": stats["open_reservations"],
        "all_upstreams_closed": all(s.closed for s in streams),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mib", type=float, default=12)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--work-dir", type=Path, required=True,
                        help="调用方自己的临时目录，不使用共享 /tmp")
    parser.add_argument("--engine-source", type=Path,
                        help="可选：本地改前 engine.py 快照，用于独立进程对照")
    args = parser.parse_args()
    if args.mib <= 0 or args.concurrency < 1:
        parser.error("mib 必须 > 0，concurrency 必须 >= 1")
    if not args.work_dir.is_dir():
        parser.error("work-dir 必须是已存在的、调用方自己的临时目录")
    print(json.dumps(asyncio.run(run(args)), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
