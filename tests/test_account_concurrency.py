"""同账号并发与额度方向回归；只用 MockTransport，不证明真实缓存命中。"""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from test_cliproxy_gateway import FakeCpa, _body, _gateway, _load_cfg, _provider

from orchestra.cliproxy_affinity import AccountState, CpaAccountAffinity
from orchestra.engine import GatewayError
from orchestra.quota.official import OfficialWindow


def _setup(tmp_path, monkeypatch, *, accounts=None, legacy=False, wrap=None, limit=100.0):
    monkeypatch.setenv("FAKE_INFERENCE_KEY", "fake-inference")
    accounts = accounts or {"alpha": "alpha.json"}
    provider = _provider("cpa", "m", accounts)
    provider["windows"][0]["limit"] = limit
    provider.pop("usage")
    if legacy:
        provider.pop("cliproxy")
    cfg = _load_cfg(tmp_path, {"cpa": provider}, {
        "agentos-superior": ["cpa/m"], "agentos-subordinate": ["cpa/m"],
    })
    fake = FakeCpa(accounts, {"m": {prefix: 1.0 for prefix in accounts}})
    gateway, client = _gateway(cfg, tmp_path, wrap(fake) if wrap else fake, retry_backoff_s=0)
    return gateway, client, fake


async def _call(
    gateway, alias="agentos-superior", session="shared", *, role="superior", stream=False,
):
    body = _body(stream=stream)
    body["model"] = alias
    return await gateway.handle(
        "anthropic", body, {"x-session-id": session},
        request_context={"role": role},
    )


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("same_session", [False, True])
def test_same_account_requests_overlap_at_upstream(tmp_path, monkeypatch, legacy, same_session):
    """屏障要求两条请求都进入上游后才能返回，串行实现会超时。"""
    # 旧配置即使仍存在也不能读取/迁移/写入；故意放入非 SQLite 内容。
    retired = tmp_path / "retired.sqlite3"
    retired.write_bytes(b"retired occupancy evidence")
    monkeypatch.setenv("LLM_GATEWAY_ACCOUNT_RESERVATIONS_PATH", str(retired))
    entered = 0
    both_entered = asyncio.Event()

    def wrap(fake):
        async def handler(request):
            nonlocal entered
            if request.url.path == "/v1/messages":
                entered += 1
                if entered == 2:
                    both_entered.set()
                await asyncio.wait_for(both_entered.wait(), timeout=2)
            return await fake(request)
        return handler

    gateway, client, fake = _setup(tmp_path, monkeypatch, legacy=legacy, wrap=wrap)

    async def run():
        try:
            results = await asyncio.wait_for(asyncio.gather(
                _call(gateway, session="s1"),
                _call(gateway, "agentos-subordinate",
                      session="s1" if same_session else "s2", role="subordinate"),
            ), timeout=3)
            assert entered == 2
            assert [result.status for result in results] == [200, 200]
            assert [result.account for result in results] == ([None, None] if legacy else ["alpha", "alpha"])
            assert len(fake.inference_calls) == 2
        finally:
            await gateway.aclose()
            await client.aclose()

    asyncio.run(run())
    assert retired.read_bytes() == b"retired occupancy evidence"
    assert not list(tmp_path.glob("*reservations*"))
    assert not list(tmp_path.glob("*.locks"))


class _HeldStream(httpx.AsyncByteStream):
    def __init__(self):
        self.closed = False

    async def __aiter__(self):
        yield (
            b'event: message_start\n'
            b'data: {"type":"message_start","message":{"usage":{"input_tokens":2}}}\n\n'
        )
        await asyncio.Event().wait()

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("separate_gateway", [False, True])
def test_open_sse_does_not_block_same_account(tmp_path, monkeypatch, separate_gateway):
    gateway, client, fake = _setup(tmp_path, monkeypatch)
    held = _HeldStream()
    fake.push("alpha", httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=held,
    ))
    # 第二实例复用同一配置/粘滞库，不能因第一个实例持有流而受阻。
    other, other_client = (_gateway(gateway.cfg, tmp_path, fake, retry_backoff_s=0)
                           if separate_gateway else (gateway, client))

    async def run():
        streaming = None
        try:
            streaming = await _call(gateway, stream=True)
            assert streaming.stream is not None
            assert streaming.account == "alpha"
            assert not held.closed
            result = await asyncio.wait_for(_call(
                other, "agentos-subordinate", session="s2", role="subordinate",
            ), timeout=2)
            assert result.status == 200
            assert result.account == "alpha"
            assert not held.closed, "第二条请求应在第一条流关闭之前完成"
            assert len(fake.inference_calls) == 2
            await streaming.stream.aclose()
            assert held.closed
        finally:
            if streaming is not None and streaming.stream is not None:
                await streaming.stream.aclose()
            if separate_gateway:
                await other.aclose()
                await other_client.aclose()
            await gateway.aclose()
            await client.aclose()

    asyncio.run(run())


def test_super_takes_rich_account_and_sub_takes_thin_one(tmp_path):
    with CpaAccountAffinity(tmp_path / "affinity.sqlite3") as affinity:
        states = {
            "rich": AccountState(remaining_fraction=0.90),
            "thin": AccountState(remaining_fraction=0.10),
            "empty": AccountState(remaining_fraction=0.0),
            "unknown": AccountState(remaining_fraction=None),
        }
        assert affinity.select("super", "google", "m", states).prefix == "rich"
        assert affinity.select("sub", "google", "m", states, prefer_low_quota=True).prefix == "thin"
        # 角色方向不能把已有健康绑定搬家。
        assert affinity.select("super", "google", "m", states, prefer_low_quota=True).prefix == "rich"


@pytest.mark.parametrize("explicit_role", [True, False])
def test_gateway_preserves_quota_direction(tmp_path, monkeypatch, explicit_role):
    """真实 _cpa_states 路径：90% 余量给 super，10% 余量给 sub。"""
    gateway, client, _fake = _setup(
        tmp_path, monkeypatch, accounts={"alpha": "alpha.json", "beta": "beta.json"},
    )
    now = time.time()
    gateway._cpa_reads[("google", "m")] = SimpleNamespace(
        accounts={
            "alpha": {"primary": OfficialWindow("primary", "ok", 10.0, None, now)},
            "beta": {"primary": OfficialWindow("primary", "ok", 90.0, None, now)},
        },
        fetched_at=now, complete_accounts=set(), disabled=set(), unavailable=set(),
    )

    async def run():
        try:
            superior = await _call(gateway, session="s-super", role="superior" if explicit_role else "")
            other = await _call(gateway, session="s-new", role="superior" if explicit_role else "")
            assert other.account == "beta"
            subordinate = await _call(
                gateway, "agentos-subordinate", session="s-sub",
                role="subordinate" if explicit_role else "",
            )
            assert superior.account == "alpha"
            assert subordinate.account == "beta"
            assert (await _call(gateway, session="s-super")).account == "alpha"
        finally:
            await gateway.aclose()
            await client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("known", [True, False])
def test_super_uses_live_load_when_all_accounts_busy(tmp_path, monkeypatch, known):
    accounts = {key: key + ".json" for key in ("alpha", "beta", "gamma")}
    entered = asyncio.Queue()
    gates = []

    def wrap(fake):
        async def handler(request):
            if request.url.path == "/v1/messages":
                gate = asyncio.Event()
                gates.append(gate)
                entered.put_nowait((json.loads(request.content)["model"].split("/")[0], gate))
                await gate.wait()
            return await fake(request)
        return handler

    gateway, client, _ = _setup(tmp_path, monkeypatch, accounts=accounts, wrap=wrap, limit=500.0)
    if known:
        now = time.time()
        gateway._cpa_reads[("google", "m")] = SimpleNamespace(
            accounts={k: {"primary": OfficialWindow("primary", "ok", 10.0, None, now)} for k in accounts},
            fetched_at=now, complete_accounts=set(), disabled=set(), unavailable=set(),
        )

    async def run():
        tasks = []

        async def start():
            task = asyncio.create_task(_call(gateway, session=f"live-{len(tasks)}"))
            tasks.append(task)
            account, gate = await asyncio.wait_for(entered.get(), 3)
            return account, gate, task

        try:
            held = [await start() for _ in range(7)]
            # 七条绑定 3/2/2，结束第一组的两条，实时负载变成 1/2/2。
            light = held[-1][0]
            group = [row for row in held if row[0] == light]
            assert len(group) == 3
            for _, gate, task in group[:2]:
                gate.set()
                assert (await task).status == 200
            assert len(gateway._active_calls) == 5
            assert (await start())[0] == light
            assert len(gateway._active_calls) == 6
        finally:
            for gate in gates:
                gate.set()
            await asyncio.gather(*tasks)
            await gateway.aclose()
            await client.aclose()
        assert not gateway._active_calls

    asyncio.run(run())


def test_exhausted_account_still_rejected_without_inference(tmp_path, monkeypatch):
    gateway, client, fake = _setup(tmp_path, monkeypatch)

    async def run():
        try:
            gateway._cpa_affinity.note_failure("google", "alpha", "m", "quota_exhausted", 3600)
            with pytest.raises(GatewayError) as exc:
                await _call(gateway)
            assert exc.value.status == 429
            assert exc.value.code != "account_occupied"
            assert not fake.inference_calls
        finally:
            await gateway.aclose()
            await client.aclose()

    asyncio.run(run())
