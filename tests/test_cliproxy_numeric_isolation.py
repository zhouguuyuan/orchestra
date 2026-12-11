"""坏账号数值只能影响本账号，不阻断后继账号的真实观测。"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from orchestra.quota.cliproxy import fetch_antigravity_usage


def test_overflowing_fraction_does_not_abort_other_accounts():
    calls = []

    def handler(request):
        calls.append(request)
        if request.method == "GET":
            assert request.url.path == "/v8/management/credentials"
            return httpx.Response(200, json={"files": [
                {"name": "bad.json", "provider": "antigravity", "auth_index": "bad"},
                {"name": "good.json", "provider": "antigravity", "auth_index": "good"},
            ]})
        assert request.url.path == "/v8/management/requests/api-call"
        body = json.loads(request.content)
        fraction = 10 ** 400 if body["auth_index"] == "bad" else 0.25
        return httpx.Response(200, json={"status_code": 200, "body": {"models": {
            "synthetic": {"quotaInfo": {"remainingFraction": fraction}},
        }}})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            read = await fetch_antigravity_usage(client, base_url="http://unused.invalid",
                management_key="synthetic-key", accounts={"bad": "bad.json", "good": "good.json"},
                model="synthetic", now=1000)
        assert set(read.accounts) == {"good"}
        assert "bad" in read.errors and "remainingFraction" in read.errors["bad"]
        assert not read.disabled, "坏观测不等于凭据被官方停用"
        assert read.windows["quota"].headroom == pytest.approx(0.25)
        indices = [json.loads(request.content)["auth_index"] for request in calls if request.method == "POST"]
        assert indices == ["bad", "bad", "bad", "good"], "保留既有三主机有界顺序，不新增重试"
        assert len(calls) == 5

    asyncio.run(run())
