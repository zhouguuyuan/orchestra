"""通过真实本地 HTTP 上游验证：全灭后不必清绑定即可回到恢复的前级。"""
from orchestra.config import AliasSpec
from test_gateway_e2e import Harness, anthropic_body, run


def test_full_outage_then_preferred_recovers_with_dwell_still_enabled(tmp_path, farm):
    for mock in farm.mocks.values():
        mock.reset()
    ports = {
        pid: farm.start(pid, fail_mode="500" if pid != "payg" else "none").port
        for pid in ("plan_a", "plan_b", "payg")
    }

    async def exercise():
        h = Harness(
            tmp_path, ports,
            control_block="\ncontrol:\n  recovery_min_dwell_s: 7200\n  recovery_check_interval_s: 300\n",
        )
        h.cfg.aliases["agentos-superior"] = AliasSpec(
            "agentos-superior",
            (("plan_a", "claude-opus-4-6"), ("plan_b", "claude-opus-4-6")),
        )
        # 单圈即可观察全灭，避免达到 provider 熔断阈值后另需等待冷却。
        h.gw.max_attempts = 1
        h.gw.retry_backoff_s = 0
        payload = dict(anthropic_body("full-outage-recovery"), model="agentos-superior")
        try:
            down = await h.post(payload)
            assert down.status_code >= 500, down.text
            health = (await h.client.get("/admin/health")).json()
            assert health["sessions"][0]["provider"] == "plan_b"
            assert health["sessions"][0]["routing_state"] == "reselect"
            # 不清 affinity、不改池顺序、不手动关闭 breaker；只恢复假上游。
            farm.mocks["plan_a"].set_fail_mode("none")
            farm.mocks["plan_b"].set_fail_mode("none")
            recovered = await h.post(payload)
            stable = await h.post(payload)
            assert recovered.status_code == stable.status_code == 200
            assert recovered.headers["x-gateway-provider"] == "plan_a"
            assert "rebind-from:plan_b" in recovered.headers["x-gateway-reason"]
            assert stable.headers["x-gateway-provider"] == "plan_a"
            assert "sticky:" in stable.headers["x-gateway-reason"]
            assert h.gw.ledger.stats()["open_reservations"] == 0
        finally:
            await h.aclose()

    run(exercise())
    assert farm.mocks["plan_b"].stats()["count"] == 1
    assert farm.mocks["payg"].stats()["count"] == 0
