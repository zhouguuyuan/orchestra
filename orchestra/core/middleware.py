"""Request/response rewriting hooks, corresponding to magpie gateway middleware.

Three protocol-independent hooks operate on IR:

    on_request(ctx, req) -- before sending upstream; None means unchanged
    on_result(ctx, res) -- before returning a nonstreaming response
    on_event(ctx, event) -- for each streaming event

A broken hook must not abort a request; log and skip that middleware,
   rather than turning optional rewriting into a gateway-wide 500. This follows magpie’s plugin boundary.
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
    # Additional read-only context such as aliases and original headers.
    data: dict[str, Any] = field(default_factory=dict)


class Middleware(Protocol):
    name: str

    def on_request(self, ctx: Context, req: Request) -> Request | None: ...

    def on_result(self, ctx: Context, res: Result) -> Result | None: ...

    def on_event(self, ctx: Context, ev: Event) -> Event | None: ...


class MaxTokensFloor:
    """Raise max_tokens to a minimum.

    Reasoning models can return 200 with thinking but no visible text when budgets are too small.
    Previously handled inline in the engine’s streaming path; now a configurable hook
    shares the same criterion across streaming and nonstreaming responses.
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
        # Preserve the original event: `Chain.event` interprets None as discarding the event.
        # A request-only hook returning None here would silently consume the entire stream.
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
                log.warning("Ignoring unrecognized middleware entry: %r", spec)
                continue
            name = str(spec["name"])
            cls_ = BUILTINS.get(name)
            if cls_ is None:
                log.warning("Unknown middleware %r; available: %s", name, sorted(BUILTINS))
                continue
            kwargs = {k: v for k, v in spec.items() if k != "name"}
            out.append(cls_(**kwargs))
        return cls(out)

    # ------------------------------------------------------------------ Execution

    def request(self, ctx: Context, req: Request) -> Request:
        for mw in self.middleware:
            try:
                changed = mw.on_request(ctx, req)
                if changed is not None:
                    req = changed
            except Exception:  # noqa: BLE001 -- A broken hook disables only itself; see module documentation.
                log.exception("middleware %s on_request failed; skipped", getattr(mw, "name", mw))
        return req

    def result(self, ctx: Context, res: Result) -> Result:
        for mw in self.middleware:
            try:
                changed = mw.on_result(ctx, res)
                if changed is not None:
                    res = changed
            except Exception:  # noqa: BLE001
                log.exception("middleware %s on_result failed; skipped", getattr(mw, "name", mw))
        return res

    def event(self, ctx: Context, ev: Event) -> Event | None:
        for mw in self.middleware:
            try:
                changed = mw.on_event(ctx, ev)
                if changed is None:
                    # Explicitly suppressed, for example by a redaction middleware.
                    return None
                ev = changed
            except Exception:  # noqa: BLE001
                log.exception("middleware %s on_event failed; skipped", getattr(mw, "name", mw))
        return ev
