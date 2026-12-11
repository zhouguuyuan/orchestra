"""请求/回复的改写钩子链（magpie 的 gateway middleware 对应物）。

三个挂载点，全部作用在 **IR** 上（因此与协议无关）：

    on_request(ctx, req)   —— 出站前；返回 None 表示不改
    on_result(ctx, res)    —— 一次性回复落地前
    on_event(ctx, event)   —— 流式回复的每个事件

⛔ 钩子**不许**抛出中断请求：一个中间件坏了只应让它自己失效（记日志后跳过），
   否则一段可选的改写逻辑会把整条链路变成 500。这与 magpie 的插件边界一致。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Iterable, Protocol

from .ir import Event, Request, Result

log = logging.getLogger("orchestra.middleware")


@dataclass
class Context:
    request_id: str = ""
    session_id: str = ""
    protocol: str = ""
    provider_id: str = ""
    model: str = ""
    attempt: int = 0
    # 任意附加信息（例如 aliases / 原始头），中间件只读
    data: dict[str, Any] = field(default_factory=dict)


class Middleware(Protocol):
    name: str

    def on_request(self, ctx: Context, req: Request) -> Request | None: ...

    def on_result(self, ctx: Context, res: Result) -> Result | None: ...

    def on_event(self, ctx: Context, ev: Event) -> Event | None: ...


class MaxTokensFloor:
    """把 max_tokens 抬到一个下限。

    逼出来的行为：推理模型在预算太小时返回 200 但只有 thinking、没有可见文本。
    旧实现在 engine 的流式路径里就地处理；现在它是一条可配置的钩子，
    一次性与流式共用同一个判据。
    """

    name = "max_tokens_floor"

    def __init__(self, floor: int = 1024) -> None:
        self.floor = floor

    def on_request(self, ctx: Context, req: Request) -> Request | None:
        if req.max_tokens is None or req.max_tokens < self.floor:
            req.max_tokens = self.floor
        return req

    def on_result(self, ctx: Context, res: Result) -> Result | None:
        return None

    def on_event(self, ctx: Context, ev: Event) -> Event | None:
        # ⛔ 必须原样返回事件：`Chain.event` 把 None 解释为「丢弃这条事件」。
        # 一个只改请求的钩子如果在这里返回 None，整条流会被静默吞光。
        return ev


BUILTINS: dict[str, type] = {
    "max_tokens_floor": MaxTokensFloor,
}


class Chain:
    def __init__(self, middleware: Iterable[Middleware] = ()) -> None:
        self.middleware = list(middleware)

    def __bool__(self) -> bool:
        return bool(self.middleware)

    @classmethod
    def from_config(cls, specs: Iterable[dict | str] | None) -> "Chain":
        out: list[Middleware] = []
        for spec in specs or ():
            if isinstance(spec, str):
                spec = {"name": spec}
            if not isinstance(spec, dict) or not spec.get("name"):
                log.warning("忽略无法识别的 middleware 条目：%r", spec)
                continue
            name = str(spec["name"])
            cls_ = BUILTINS.get(name)
            if cls_ is None:
                log.warning("未知 middleware %r；可用：%s", name, sorted(BUILTINS))
                continue
            kwargs = {k: v for k, v in spec.items() if k != "name"}
            out.append(cls_(**kwargs))
        return cls(out)

    # ------------------------------------------------------------------ 运行

    def request(self, ctx: Context, req: Request) -> Request:
        for mw in self.middleware:
            try:
                changed = mw.on_request(ctx, req)
                if changed is not None:
                    req = changed
            except Exception:  # noqa: BLE001 —— 见模块说明：钩子坏了只废它自己
                log.exception("middleware %s on_request 失败（已跳过）", getattr(mw, "name", mw))
        return req

    def result(self, ctx: Context, res: Result) -> Result:
        for mw in self.middleware:
            try:
                changed = mw.on_result(ctx, res)
                if changed is not None:
                    res = changed
            except Exception:  # noqa: BLE001
                log.exception("middleware %s on_result 失败（已跳过）", getattr(mw, "name", mw))
        return res

    def event(self, ctx: Context, ev: Event) -> Event | None:
        for mw in self.middleware:
            try:
                changed = mw.on_event(ctx, ev)
                if changed is None:
                    # 被显式吞掉（例如脱敏中间件决定不发这条）
                    return None
                ev = changed
            except Exception:  # noqa: BLE001
                log.exception("middleware %s on_event 失败（已跳过）", getattr(mw, "name", mw))
        return ev
