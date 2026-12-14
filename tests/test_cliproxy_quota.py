"""CPA per-account/model quota contracts through MockTransport only, never live CPA/upstreams.

Protect boundaries where near-correct behavior would silently fail:
  - Match filenames exactly by name/id; never infer accounts from prefixes;
  - Keep accounts/models separate and verify auth_index/project/ `$TOKEN$` placeholders individually;
  - Reject bool/NaN/inf/out-of-range remainingFraction;
  - Missing fraction is not 100% remaining; missing model is not 0%;
  - Account failures cannot contaminate peers; all-failed collection must raise, not return empty readings;
  - observation/reset come from actual `now` and actual resetTime;
  - Aggregate only the highest valid remaining fraction, not a pool sum.
"""
from __future__ import annotations

import asyncio
import json
import math

import httpx
import pytest

from orchestra.quota.cliproxy import (
    API_CALL_PATH,
    CREDENTIALS_PATH,
    CpaAntigravityRead,
    fetch_antigravity_usage,
)
from orchestra.quota.official import OfficialUsageError, OfficialWindow
from orchestra.types import parse_moment

MODEL = "gemini-3.8-flash-tiered"
DECOY = "gemini-2.5-pro"
NOW = 1_800_000_000.0
RESET_GOOD = "2026-11-07T00:00:00Z"
RESET_BEST = "2026-11-06T12:00:00Z"


# --------------------------------------------------------------------------- Fixtures

def cred(
    name: str,
    *,
    id: str | None = None,
    auth_index: str | None = None,
    provider: str = "antigravity",
    type: str = "antigravity",
    disabled: bool = False,
    status: str = "active",
    project_id: str | None = "proj-default",
) -> dict:
    return {
        "name": name,
        "id": id if id is not None else f"id-{name}",
        "auth_index": auth_index if auth_index is not None else f"ai-{name}",
        "provider": provider,
        "type": type,
        "disabled": disabled,
        "status": status,
        "project_id": project_id,
    }


def credentials(*files: dict) -> dict:
    return {"files": list(files)}


def models_body(
    fraction: object,
    *,
    model: str = MODEL,
    reset: object = RESET_GOOD,
    extra_models: dict | None = None,
) -> dict:
    body = {
        "models": {
            model: {
                "quotaInfo": {
                    "remainingFraction": fraction,
                    "resetTime": reset,
                }
            }
        }
    }
    if extra_models:
        body["models"].update(extra_models)
    return body


def outer(body: object, *, status_code: int = 200) -> dict:
    return {"status_code": status_code, "body": json.dumps(body)}


def run(coro):
    return asyncio.run(coro)


async def fetch(handler, *, accounts, model: str = MODEL, now: float = NOW,
                management_key: str = "mgmt-test-key", base_url: str = "http://cpa") -> CpaAntigravityRead:
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        return await fetch_antigravity_usage(
            client,
            base_url=base_url,
            management_key=management_key,
            accounts=accounts,
            model=model,
            now=now,
        )


class Recorder:
    """Record credentials and api-call separately to assert which account was called with which data."""

    def __init__(self, creds: dict, responder, *, cred_status: int = 200):
        self.creds = creds
        self.responder = responder
        self.cred_status = cred_status
        self.cred_headers: list[dict] = []
        self.calls: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == CREDENTIALS_PATH:
            self.cred_headers.append(dict(request.headers))
            return httpx.Response(self.cred_status, json=self.creds)
        assert request.url.path == API_CALL_PATH, request.url.path
        payload = json.loads(request.content)
        self.calls.append(payload)
        result = self.responder(payload)
        if isinstance(result, httpx.Response):
            return result
        return httpx.Response(200, json=result)

    @property
    def auth_indices(self) -> list[str]:
        return [str(p["auth_index"]) for p in self.calls]


# --------------------------------------------------------------------------- Normal path

def test_each_account_is_called_with_its_own_auth_index_project_and_token_placeholder():
    creds = credentials(
        cred("a.json", id="id-a", auth_index="ai-a", project_id="proj-a"),
        cred("b.json", id="id-b", auth_index="ai-b", project_id="proj-b"),
    )

    def responder(payload: dict) -> dict:
        frac = 0.25 if payload["auth_index"] == "ai-a" else 0.5
        return outer(models_body(frac, extra_models={DECOY: {"quotaInfo": {"remainingFraction": 0.0}}}))

    rec = Recorder(creds, responder)
    read = run(fetch(rec, accounts={"p1": "a.json", "p2": "b.json"}))

    assert rec.cred_headers[0]["authorization"] == "Bearer mgmt-test-key"
    assert rec.cred_headers[0]["accept"] == "application/json"
    assert rec.auth_indices == ["ai-a", "ai-b"]
    assert len(rec.calls) == 2

    assert rec.calls[0]["method"] == "POST"
    assert rec.calls[0]["url"] == "https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels"
    assert rec.calls[0]["header"] == {
        "Authorization": "Bearer $TOKEN$",
        "Content-Type": "application/json",
        "User-Agent": "antigravity/1.110.0",
    }
    assert json.loads(rec.calls[0]["data"]) == {"project": "proj-a"}
    assert json.loads(rec.calls[1]["data"]) == {"project": "proj-b"}

    assert set(read.accounts) == {"p1", "p2"}
    assert read.accounts["p1"].percent == pytest.approx(75.0)
    assert read.accounts["p2"].percent == pytest.approx(50.0)
    # The selected model’s reading must not come from a decoy model.
    assert read.accounts["p2"].reset_at == pytest.approx(parse_moment(RESET_GOOD))

    assert set(read.windows) == {"quota"}
    # Highest actual remaining=0.5 means 50% used, not two-account summation.
    assert read.windows["quota"].percent == pytest.approx(50.0)
    assert read.windows["quota"].observed_at == NOW
    assert read.windows["quota"].reset_at == pytest.approx(parse_moment(RESET_GOOD))
    assert read.fetched_at == NOW
    assert read.errors == {}
    assert read.disabled == set()


def test_only_the_requested_model_is_read_even_when_other_models_are_lower():
    creds = credentials(cred("a.json", auth_index="ai-a"))
    body = {
        "models": {
            DECOY: {"quotaInfo": {"remainingFraction": 0.0, "resetTime": RESET_BEST}},
            MODEL: {"quotaInfo": {"remainingFraction": 0.8, "resetTime": RESET_GOOD}},
        }
    }
    rec = Recorder(creds, lambda payload: outer(body))
    read = run(fetch(rec, accounts={"p1": "a.json"}, model=MODEL))
    assert read.accounts["p1"].percent == pytest.approx(20.0)
    assert read.windows["quota"].percent == pytest.approx(20.0)


def test_project_id_absent_sends_empty_object():
    creds = credentials(cred("a.json", auth_index="ai-a", project_id=None))
    rec = Recorder(creds, lambda payload: outer(models_body(1.0)))
    read = run(fetch(rec, accounts={"p1": "a.json"}))
    assert json.loads(rec.calls[0]["data"]) == {}
    assert read.windows["quota"].percent == pytest.approx(0.0)


# --------------------------------------------------------------------------- Credential selection

def test_missing_disabled_duplicate_and_non_antigravity_accounts_are_never_called():
    creds = credentials(
        cred("good.json", auth_index="ai-good", project_id="proj-good"),
        cred("dead.json", auth_index="ai-dead", disabled=True),
        cred("off.json", auth_index="ai-off", status="disabled"),
        cred("codex.json", auth_index="ai-codex", provider="codex", type="oauth"),
        cred("dup.json", auth_index="ai-dup-1"),
        cred("dup.json", auth_index="ai-dup-2"),
    )
    rec = Recorder(creds, lambda payload: outer(models_body(0.4)))
    read = run(fetch(rec, accounts={
        "good": "good.json",
        "dead": "dead.json",
        "off": "off.json",
        "other": "codex.json",
        "dup": "dup.json",
        "ghost": "nope.json",
    }))

    # Call only the explicitly valid Antigravity credential, never the wrong account.
    assert rec.auth_indices == ["ai-good"]
    assert set(read.accounts) == {"good"}
    assert read.accounts["good"].percent == pytest.approx(60.0)

    assert set(read.errors) == {"dead", "off", "other", "dup", "ghost"}
    assert "disabled" in read.errors["dead"]
    assert "disabled" in read.errors["off"]
    assert "Antigravity" in read.errors["other"]
    assert "Duplicate" in read.errors["dup"]
    assert "missing" in read.errors["ghost"]
    # Explicitly invalid prefixes enter disabled so consumers cannot treat them as available.
    assert read.disabled == {"dead", "off", "other", "dup", "ghost"}


def test_exact_provider_or_type_both_enable_antigravity_matching():
    """Either provider or type may match exactly, allowing whitespace/case normalization."""
    creds = credentials(
        cred("by-provider.json", provider="antigravity", type="oauth", auth_index="ai-provider"),
        cred("by-type.json", provider="codex", type="  AnTiGrAvItY  ", auth_index="ai-type"),
    )
    rec = Recorder(creds, lambda payload: outer(models_body(0.5)))
    read = run(fetch(rec, accounts={"p": "by-provider.json", "t": "by-type.json"}))
    assert rec.auth_indices == ["ai-provider", "ai-type"]
    assert set(read.accounts) == {"p", "t"}
    assert read.errors == {}


@pytest.mark.parametrize(
    "fake",
    [
        {"provider": "not-antigravity", "type": "oauth"},
        {"provider": "antigravity-proxy", "type": "oauth"},
        {"provider": "codex", "type": "x-antigravity-test"},
        {"provider": "anti_antigravity", "type": "oauth"},
    ],
)
def test_antigravity_substring_lookalikes_are_rejected_and_never_called(fake: dict):
    """Substring lookalikes are not Antigravity; never issue api-call with their auth_index."""
    creds = credentials(
        cred("good.json", auth_index="ai-good"),
        cred("fake.json", auth_index="ai-fake", **fake),
    )
    rec = Recorder(creds, lambda payload: outer(models_body(0.5)))
    read = run(fetch(rec, accounts={"good": "good.json", "fake": "fake.json"}))

    assert rec.auth_indices == ["ai-good"]
    assert set(read.accounts) == {"good"}
    assert "Antigravity" in read.errors["fake"]
    assert read.disabled == {"fake"}


def test_prefix_is_not_used_as_a_filename_guess():
    creds = credentials(cred("real.json", auth_index="ai-real"))
    rec = Recorder(creds, lambda payload: outer(models_body(1.0)))
    with pytest.raises(OfficialUsageError, match="No account"):
        run(fetch(rec, accounts={"real.json": "alias.json"}))
    assert rec.calls == []


def test_matching_works_by_id_too():
    creds = credentials(cred("real.json", id="file-id-42", auth_index="ai-real"))
    rec = Recorder(creds, lambda payload: outer(models_body(0.3)))
    read = run(fetch(rec, accounts={"p": "file-id-42"}))
    assert set(read.accounts) == {"p"}
    assert rec.auth_indices == ["ai-real"]


# --------------------------------------------------------------------------- Fraction validity

@pytest.mark.parametrize(
    ("bad", "needle"),
    [
        (True, "bool"),
        (False, "bool"),
        (float("nan"), "nonfinite"),
        (float("inf"), "nonfinite"),
        (-0.01, "out of range"),
        (1.01, "out of range"),
        ("0.5", "type"),
        (None, "type"),
    ],
)
def test_invalid_remaining_fraction_is_an_error_not_a_reading(bad: object, needle: str):
    creds = credentials(
        cred("good.json", auth_index="ai-good"),
        cred("bad.json", auth_index="ai-bad"),
    )

    def responder(payload: dict) -> dict:
        if payload["auth_index"] == "ai-bad":
            return outer(models_body(bad))
        return outer(models_body(0.9))

    rec = Recorder(creds, responder)
    read = run(fetch(rec, accounts={"good": "good.json", "bad": "bad.json"}))

    assert set(read.accounts) == {"good"}
    assert "bad" not in read.accounts
    assert needle in read.errors["bad"]
    # Invalid accounts cannot count as 100% remaining.
    assert read.windows["quota"].percent == pytest.approx(10.0)
    # Bound invalid-account fallback to daily/prod/sandbox, never an infinite retry loop.
    assert rec.auth_indices.count("ai-bad") == 3


def test_missing_fraction_with_only_reset_time_stays_missing():
    creds = credentials(
        cred("good.json", auth_index="ai-good"),
        cred("nodata.json", auth_index="ai-nodata"),
    )

    def responder(payload: dict) -> dict:
        if payload["auth_index"] == "ai-nodata":
            return outer({"models": {MODEL: {"quotaInfo": {"resetTime": RESET_BEST}}}})
        return outer(models_body(1.0))

    rec = Recorder(creds, responder)
    read = run(fetch(rec, accounts={"good": "good.json", "nodata": "nodata.json"}))

    assert set(read.accounts) == {"good"}
    assert "remainingFraction" in read.errors["nodata"]
    # resetTime alone does not establish full remaining quota.
    assert read.windows["quota"].percent == pytest.approx(0.0)


def test_invalid_reset_time_is_not_fabricated():
    creds = credentials(cred("a.json", auth_index="ai-a"))
    rec = Recorder(creds, lambda payload: outer(models_body(0.5, reset="not-a-time")))
    read = run(fetch(rec, accounts={"p": "a.json"}))
    assert read.accounts["p"].reset_at is None
    assert read.windows["quota"].reset_at is None
    assert read.accounts["p"].observed_at == NOW


def test_reset_time_is_really_parsed():
    creds = credentials(cred("a.json", auth_index="ai-a"))
    rec = Recorder(creds, lambda payload: outer(models_body(0.5, reset="2026-11-06T20:00:00+08:00")))
    read = run(fetch(rec, accounts={"p": "a.json"}))
    assert read.accounts["p"].reset_at == pytest.approx(parse_moment("2026-11-06T20:00:00+08:00"))
    assert read.windows["quota"].reset_at == pytest.approx(parse_moment(RESET_BEST))


# --------------------------------------------------------------------------- Failure classification

@pytest.mark.parametrize(
    ("body_or_outer", "needle"),
    [
        ({"models": {DECOY: {"quotaInfo": {"remainingFraction": 1.0}}}}, "lacks model"),
        ({"models": None}, "lacks models"),
        ({"models": {MODEL: {}}}, "quotaInfo"),
        ({"error": {"code": 401, "message": "unauthorized"}}, "401"),
        ({"error": {"code": 500, "message": "boom"}}, "500"),
    ],
)
def test_inner_failures_are_distinguished_and_do_not_pollute_other_accounts(
    body_or_outer: dict, needle: str
):
    creds = credentials(
        cred("good.json", auth_index="ai-good"),
        cred("bad.json", auth_index="ai-bad"),
    )

    def responder(payload: dict) -> dict:
        if payload["auth_index"] == "ai-bad":
            return outer(body_or_outer)
        return outer(models_body(0.2))

    rec = Recorder(creds, responder)
    read = run(fetch(rec, accounts={"good": "good.json", "bad": "bad.json"}))

    assert set(read.accounts) == {"good"}
    assert needle in read.errors["bad"]
    assert read.windows["quota"].percent == pytest.approx(80.0)


@pytest.mark.parametrize(
    ("outer_body", "needle"),
    [
        (outer({}, status_code=401), "outer 401"),
        (outer({}, status_code=500), "outer 500"),
        ({"status_code": 200, "body": "{not-json"}, "Malformed"),
        ({"body": "{}"}, "status_code"),
        ("not-an-object", "outer response is not an object"),
    ],
)
def test_outer_failures_are_distinguished(outer_body: object, needle: str):
    creds = credentials(
        cred("good.json", auth_index="ai-good"),
        cred("bad.json", auth_index="ai-bad"),
    )

    def responder(payload: dict) -> dict:
        if payload["auth_index"] == "ai-bad":
            return outer_body
        return outer(models_body(0.2))

    rec = Recorder(creds, responder)
    read = run(fetch(rec, accounts={"good": "good.json", "bad": "bad.json"}))
    assert needle in read.errors["bad"]
    assert set(read.accounts) == {"good"}


def test_outer_http_401_is_reported_before_body_parsing():
    creds = credentials(
        cred("good.json", auth_index="ai-good"),
        cred("bad.json", auth_index="ai-bad"),
    )

    def responder(payload: dict) -> httpx.Response:
        if payload["auth_index"] == "ai-bad":
            return httpx.Response(401, json={"status_code": 200, "body": "{}"})
        return httpx.Response(200, json=outer(models_body(0.2)))

    rec = Recorder(creds, responder)
    read = run(fetch(rec, accounts={"good": "good.json", "bad": "bad.json"}))
    assert "outer HTTP 401" in read.errors["bad"] or "outer 401" in read.errors["bad"]


def test_all_accounts_failing_raises_instead_of_returning_an_empty_reading():
    creds = credentials(cred("a.json", auth_index="ai-a"), cred("b.json", auth_index="ai-b"))
    rec = Recorder(creds, lambda payload: outer({"error": {"code": 500}}))
    with pytest.raises(OfficialUsageError) as excinfo:
        run(fetch(rec, accounts={"a": "a.json", "b": "b.json"}))
    assert excinfo.value.kind == "unavailable"
    # At most three bounded fallback endpoints per account, never indefinite retries.
    assert len(rec.calls) == 6


# --------------------------------------------------------------------------- Bounded fallback

def test_daily_failure_falls_back_to_prod_then_returns_without_sandbox():
    creds = credentials(cred("a.json", auth_index="ai-a"))
    seen_hosts: list[str] = []

    def responder(payload: dict) -> dict:
        seen_hosts.append(payload["url"])
        if "daily-cloudcode-pa.googleapis.com" in payload["url"]:
            return outer({}, status_code=500)
        return outer(models_body(0.7))

    rec = Recorder(creds, responder)
    read = run(fetch(rec, accounts={"p": "a.json"}))
    assert seen_hosts == [
        "https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels",
        "https://cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels",
    ]
    assert read.windows["quota"].percent == pytest.approx(30.0)


def test_prod_failure_falls_back_to_sandbox():
    creds = credentials(cred("a.json", auth_index="ai-a"))
    seen: list[str] = []

    def responder(payload: dict) -> dict:
        seen.append(payload["url"])
        if "sandbox" not in payload["url"]:
            return outer({"error": {"code": 500}})
        return outer(models_body(0.1))

    rec = Recorder(creds, responder)
    read = run(fetch(rec, accounts={"p": "a.json"}))
    assert len(seen) == 3
    assert "sandbox" in seen[-1]
    assert read.windows["quota"].percent == pytest.approx(90.0)


# --------------------------------------------------------------------------- Aggregation / partial success

def test_partial_success_aggregates_the_highest_real_remaining_fraction_not_the_pool_sum():
    creds = credentials(
        cred("a.json", auth_index="ai-a"),
        cred("b.json", auth_index="ai-b"),
        cred("c.json", auth_index="ai-c"),
    )

    def responder(payload: dict) -> dict:
        frac = {
            "ai-a": 0.15,  # 85% used
            "ai-b": 0.80,  # 20% used; highest actual remaining fraction.
            "ai-c": 0.40,
        }[payload["auth_index"]]
        reset = "2026-11-08T00:00:00Z" if payload["auth_index"] == "ai-b" else RESET_GOOD
        return outer(models_body(frac, reset=reset))

    rec = Recorder(creds, responder)
    read = run(fetch(rec, accounts={"a": "a.json", "b": "b.json", "c": "c.json"}))

    assert read.accounts["a"].percent == pytest.approx(85.0)
    assert read.accounts["b"].percent == pytest.approx(20.0)
    assert read.accounts["c"].percent == pytest.approx(60.0)
    assert read.windows["quota"].percent == pytest.approx(20.0)
    # Reset follows the actual account with maximum remaining, not an arbitrary account.
    assert read.windows["quota"].reset_at == pytest.approx(parse_moment("2026-11-08T00:00:00Z"))
    assert read.windows["quota"].observed_at == NOW
    assert read.fetched_at == NOW


def test_one_account_failing_does_not_change_aggregation_of_the_others():
    creds = credentials(
        cred("a.json", auth_index="ai-a"),
        cred("b.json", auth_index="ai-b"),
    )

    def responder(payload: dict) -> dict:
        if payload["auth_index"] == "ai-b":
            return outer({"error": {"code": 500}})
        return outer(models_body(0.35))

    rec = Recorder(creds, responder)
    read = run(fetch(rec, accounts={"a": "a.json", "b": "b.json"}))
    assert set(read.accounts) == {"a"}
    assert read.windows["quota"].percent == pytest.approx(65.0)
    assert read.errors.keys() == {"b"}


# --------------------------------------------------------------------------- Preflight validation

def test_empty_management_key_is_rejected_before_any_request():
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json=credentials())

    with pytest.raises(OfficialUsageError) as excinfo:
        run(fetch(handler, accounts={"p": "a.json"}, management_key=""))
    assert excinfo.value.kind == "no_key"
    assert called is False


def test_empty_accounts_is_rejected():
    with pytest.raises(OfficialUsageError) as excinfo:
        run(fetch(lambda request: httpx.Response(200, json=credentials()), accounts={}))
    assert excinfo.value.kind == "no_accounts"


@pytest.mark.parametrize(
    ("status", "kind"),
    [(401, "management_auth"), (500, "management_upstream"), (403, "management_http")],
)
def test_credentials_endpoint_failures_are_classified(status: int, kind: str):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": "nope"})

    with pytest.raises(OfficialUsageError) as excinfo:
        run(fetch(handler, accounts={"p": "a.json"}))
    assert excinfo.value.kind == kind
    assert excinfo.value.status == status


def test_malformed_credentials_payload_is_rejected():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"not_files": []})

    with pytest.raises(OfficialUsageError) as excinfo:
        run(fetch(handler, accounts={"p": "a.json"}))
    assert excinfo.value.kind == "management_shape"
