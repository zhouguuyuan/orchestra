"""Fake-value tests for the pure auth conversion helpers.

All tokens, e-mails, project ids and timestamps below are fabricated.  No
real secret store, Go code, network or clock is touched.
"""

import hashlib
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "staging"))

import cpa_auth  # noqa: E402
from cpa_auth import AuthBundle, codex_access_snapshot, convert_google_accounts  # noqa: E402

DECLARED = ("m-a", "m-b", "m-c")
NOW = 1_800_000_000.0


def _iso(timestamp):
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat().replace(
        "+00:00", "Z"
    )


def _google_account(**overrides):
    account = {
        "email": "User@Example.com",
        "source": "legacy-json",
        "enabled": True,
        "refreshToken": "fake-refresh-000|duet-fake|managed-fake",
        "isInvalid": False,
        "allowedModels": ["m-a"],
    }
    account.update(overrides)
    return account


def _raw(*accounts):
    return {"accounts": list(accounts), "settings": {"fake": True}, "activeIndex": 0}


def _expected_prefix(email):
    normalized = email.strip().lower()
    return "g-" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def test_three_segment_split_and_managed_project_priority():
    account = _google_account(projectId="legacy-project")
    bundle = convert_google_accounts(_raw(account), models=DECLARED)
    filename = bundle.accounts[_expected_prefix(account["email"])]
    payload = bundle.auth_files[filename]

    assert payload["refresh_token"] == "fake-refresh-000"
    assert payload["project_id"] == "managed-fake"


def test_project_id_falls_back_to_explicit_legacy_field():
    account = _google_account(
        refreshToken="fake-refresh-000|duet-only", projectId="legacy-project"
    )
    bundle = convert_google_accounts(_raw(account), models=DECLARED)
    payload = bundle.auth_files[bundle.accounts[_expected_prefix(account["email"])]]
    assert payload["project_id"] == "legacy-project"

    account = _google_account(
        refreshToken="fake-refresh-000|duet-only|", projectId="legacy-project"
    )
    bundle = convert_google_accounts(_raw(account), models=DECLARED)
    payload = bundle.auth_files[bundle.accounts[_expected_prefix(account["email"])]]
    assert payload["project_id"] == "legacy-project"


def test_duet_project_is_never_treated_as_managed_project_id():
    account = _google_account(refreshToken="fake-refresh-000|duet-project")
    bundle = convert_google_accounts(_raw(account), models=DECLARED)
    payload = bundle.auth_files[bundle.accounts[_expected_prefix(account["email"])]]
    assert "project_id" not in payload

    account = _google_account(refreshToken="fake-refresh-000|duet-project|")
    bundle = convert_google_accounts(_raw(account), models=DECLARED)
    payload = bundle.auth_files[bundle.accounts[_expected_prefix(account["email"])]]
    assert "project_id" not in payload


def test_missing_project_is_omitted():
    account = _google_account(refreshToken="fake-refresh-000")
    bundle = convert_google_accounts(_raw(account), models=DECLARED)
    payload = bundle.auth_files[bundle.accounts[_expected_prefix(account["email"])]]
    assert "project_id" not in payload


@pytest.mark.parametrize(
    ("enabled", "is_invalid", "disabled"),
    [
        (True, False, False),
        (False, False, True),
        (True, True, True),
        (False, True, True),
    ],
)
def test_disabled_and_invalid_flags_are_preserved(enabled, is_invalid, disabled):
    account = _google_account(enabled=enabled, isInvalid=is_invalid)
    bundle = convert_google_accounts(_raw(account), models=DECLARED)
    payload = bundle.auth_files[bundle.accounts[_expected_prefix(account["email"])]]
    assert payload["disabled"] is disabled


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("enabled", 0),
        ("enabled", 1),
        ("enabled", "false"),
        ("enabled", None),
        ("isInvalid", 0),
        ("isInvalid", None),
    ],
)
def test_strict_bool_rejects_non_bool_flags(key, value):
    account = _google_account()
    account[key] = value
    with pytest.raises(ValueError):
        convert_google_accounts(_raw(account), models=DECLARED)


def test_stable_mapping_and_raw_legacy_email_key():
    first = convert_google_accounts(
        _raw(_google_account(email="User@Example.com")), models=DECLARED
    )
    second = convert_google_accounts(
        _raw(_google_account(email="  user@example.COM  ")), models=DECLARED
    )

    prefix = _expected_prefix("User@Example.com")
    assert first.accounts == {prefix: prefix + ".json"}
    assert second.accounts == first.accounts
    assert first.legacy_prefixes == {"User@Example.com": prefix}
    assert second.legacy_prefixes == {"  user@example.COM  ": prefix}
    assert set(first.auth_files) == {prefix + ".json"}

    filename = prefix + ".json"
    payload = first.auth_files[filename]
    assert payload["prefix"] == prefix
    assert payload["type"] == "antigravity"


def test_duplicate_normalized_identity_rejected():
    raw = _raw(
        _google_account(email="user@example.com"),
        _google_account(email="  USER@example.com  "),
    )
    with pytest.raises(ValueError) as excinfo:
        convert_google_accounts(raw, models=DECLARED)
    assert "SUPER-SECRET" not in str(excinfo.value)


def test_allowed_models_generates_excluded_models_without_expansion():
    account = _google_account(allowedModels=["m-a", "m-z"])
    bundle = convert_google_accounts(_raw(account), models=DECLARED)
    payload = bundle.auth_files[bundle.accounts[_expected_prefix(account["email"])]]
    assert payload["excluded_models"] == ["m-b", "m-c"]


def test_empty_allowed_models_means_unrestricted():
    account = _google_account(allowedModels=[])
    bundle = convert_google_accounts(_raw(account), models=DECLARED)
    payload = bundle.auth_files[bundle.accounts[_expected_prefix(account["email"])]]
    assert "excluded_models" not in payload


@pytest.mark.parametrize("allowed", ["m-a", [1], ["m-a", 2], None])
def test_allowed_models_must_be_a_list_of_strings(allowed):
    account = _google_account(allowedModels=allowed)
    with pytest.raises(ValueError):
        convert_google_accounts(_raw(account), models=DECLARED)


def test_auth_payload_has_no_sensitive_or_cache_fields():
    account = _google_account(
        refreshToken="fake-refresh-000|duet-fake",
        quota={"fake": 1},
        modelRateLimits={"fake": 2},
        password="fake-password",
        invalidReason="fake-reason",
        verifyUrl="https://fake.invalid/verify",
        access_token="fake-access-token",
        expired="2099-01-01T00:00:00Z",
        nested={"refresh_token": "fake-nested"},
    )
    bundle = convert_google_accounts(_raw(account), models=DECLARED)
    payload = bundle.auth_files[bundle.accounts[_expected_prefix(account["email"])]]

    assert set(payload) == {
        "type",
        "prefix",
        "refresh_token",
        "proxy_url",
        "disabled",
        "excluded_models",
    }
    assert payload["excluded_models"] == ["m-b", "m-c"]
    for forbidden in (
        "access_token",
        "expired",
        "quota",
        "modelRateLimits",
        "password",
        "invalidReason",
        "verifyUrl",
        "nested",
    ):
        assert forbidden not in payload
    assert payload.get("access_token") is None


def test_proxy_url_default_override_and_omission():
    account = _google_account()
    bundle = convert_google_accounts(_raw(account), models=DECLARED)
    payload = bundle.auth_files[bundle.accounts[_expected_prefix(account["email"])]]
    assert payload["proxy_url"] == "http://127.0.0.1:7890"

    bundle = convert_google_accounts(
        _raw(account), models=DECLARED, proxy_url="http://127.0.0.1:9999"
    )
    payload = bundle.auth_files[bundle.accounts[_expected_prefix(account["email"])]]
    assert payload["proxy_url"] == "http://127.0.0.1:9999"

    for empty in (None, ""):
        bundle = convert_google_accounts(_raw(account), models=DECLARED, proxy_url=empty)
        payload = bundle.auth_files[bundle.accounts[_expected_prefix(account["email"])]]
        assert "proxy_url" not in payload

    with pytest.raises(ValueError):
        convert_google_accounts(_raw(account), models=DECLARED, proxy_url=123)


def test_missing_or_invalid_email_rejected():
    for email in (None, "", "   ", 123):
        with pytest.raises(ValueError):
            convert_google_accounts(_raw(_google_account(email=email)))
    account = _google_account()
    del account["email"]
    with pytest.raises(ValueError):
        convert_google_accounts(_raw(account))


def test_missing_or_invalid_refresh_token_rejected():
    for token in (None, "", "   ", 123):
        with pytest.raises(ValueError):
            convert_google_accounts(_raw(_google_account(refreshToken=token)))
    account = _google_account()
    del account["refreshToken"]
    with pytest.raises(ValueError):
        convert_google_accounts(_raw(account))

    with pytest.raises(ValueError):
        convert_google_accounts(
            _raw(_google_account(refreshToken="a|b|c|d")), models=DECLARED
        )


def test_conversion_errors_do_not_leak_token():
    with pytest.raises(ValueError) as excinfo:
        convert_google_accounts(
            _raw(_google_account(refreshToken="SUPER-SECRET-TOKEN|a|b|c")),
            models=DECLARED,
        )
    assert "SUPER-SECRET" not in str(excinfo.value)


def test_raw_shape_errors():
    with pytest.raises(ValueError):
        convert_google_accounts([], models=DECLARED)
    with pytest.raises(ValueError):
        convert_google_accounts({"accounts": {}}, models=DECLARED)
    with pytest.raises(ValueError):
        convert_google_accounts(_raw("not-an-account"), models=DECLARED)


def test_returns_auth_bundle():
    bundle = convert_google_accounts(_raw(_google_account()), models=DECLARED)
    assert isinstance(bundle, AuthBundle)
    assert isinstance(bundle.auth_files, dict)
    assert isinstance(bundle.accounts, dict)
    assert isinstance(bundle.legacy_prefixes, dict)


def _codex(**overrides):
    raw = {
        "type": "codex",
        "access_token": "fake-access-token-000",
        "expired": _iso(NOW + 600),
        "account_id": "acct-fake",
        "id_token": "header.payload.signature",
        "email": "codex@example.com",
    }
    raw.update(overrides)
    return raw


def test_codex_snapshot_keeps_only_the_whitelist():
    raw = _codex(
        refresh_token="fake-refresh-token",
        siwc="fake-siwc",
        nested_tokens={"access_token": "fake-nested"},
        client_secret="fake-client-secret",
        proxy_url="http://fake-user:fake-pass@127.0.0.1:1",
        prefix="should-not-be-copied",
        other="fake-extra",
    )
    snapshot = codex_access_snapshot(raw, now=NOW)

    assert set(snapshot) == {
        "type",
        "access_token",
        "expired",
        "account_id",
        "id_token",
        "email",
    }
    assert snapshot["type"] == "codex"
    assert snapshot["access_token"] == "fake-access-token-000"
    assert snapshot["expired"] == _iso(NOW + 600)
    assert "prefix" not in snapshot
    assert "refresh_token" not in snapshot
    assert "siwc" not in snapshot
    assert "client_secret" not in snapshot
    assert "proxy_url" not in snapshot


def test_codex_requires_flat_codex_type():
    raw = _codex()
    del raw["type"]
    with pytest.raises(ValueError):
        codex_access_snapshot(raw, now=NOW)

    with pytest.raises(ValueError):
        codex_access_snapshot(_codex(type="antigravity"), now=NOW)


def test_codex_requires_a_non_empty_access_token():
    for token in (None, "", "   ", 123):
        with pytest.raises(ValueError):
            codex_access_snapshot(_codex(access_token=token), now=NOW)
    raw = _codex()
    del raw["access_token"]
    with pytest.raises(ValueError):
        codex_access_snapshot(raw, now=NOW)


def test_codex_missing_expiry_is_not_unlimited_validity():
    raw = _codex()
    del raw["expired"]
    with pytest.raises(ValueError):
        codex_access_snapshot(raw, now=NOW)


@pytest.mark.parametrize("expired", [None, "", "   ", "not-a-date", True, [], {}])
def test_codex_malformed_expiry_rejected(expired):
    with pytest.raises(ValueError):
        codex_access_snapshot(_codex(expired=expired), now=NOW)


@pytest.mark.parametrize("delta", [-600.0, 0.0, 299.999])
def test_codex_expired_or_nearly_expired_token_rejected(delta):
    with pytest.raises(ValueError):
        codex_access_snapshot(_codex(expired=_iso(NOW + delta)), now=NOW)


def test_codex_minimum_window_boundary_is_accepted():
    snapshot = codex_access_snapshot(_codex(expired=_iso(NOW + 300)), now=NOW)
    assert snapshot["access_token"] == "fake-access-token-000"

    snapshot = codex_access_snapshot(_codex(expired=_iso(NOW + 301)), now=NOW)
    assert snapshot["access_token"] == "fake-access-token-000"


def test_codex_accepts_epoch_seconds_expiry():
    snapshot = codex_access_snapshot(_codex(expired=NOW + 600.0), now=NOW)
    assert snapshot["access_token"] == "fake-access-token-000"


def test_codex_optional_whitelisted_fields_must_be_strings():
    with pytest.raises(ValueError):
        codex_access_snapshot(_codex(account_id=123), now=NOW)
    with pytest.raises(ValueError):
        codex_access_snapshot(_codex(id_token=None), now=NOW)
    with pytest.raises(ValueError):
        codex_access_snapshot(_codex(email=456), now=NOW)


def test_codex_errors_do_not_leak_the_access_token():
    with pytest.raises(ValueError) as excinfo:
        codex_access_snapshot(
            _codex(access_token="SUPER-SECRET-CODEX", expired="not-a-date"),
            now=NOW,
        )
    assert "SUPER-SECRET" not in str(excinfo.value)

    with pytest.raises(ValueError) as excinfo:
        codex_access_snapshot(
            _codex(access_token="SUPER-SECRET-CODEX", expired=_iso(NOW)),
            now=NOW,
        )
    assert "SUPER-SECRET" not in str(excinfo.value)


def test_codex_invalid_now_and_window_rejected():
    with pytest.raises(ValueError):
        codex_access_snapshot(_codex(), now="1800000000")
    with pytest.raises(ValueError):
        codex_access_snapshot(_codex(), now=NOW, minimum_validity_s=-1)
    with pytest.raises(ValueError):
        codex_access_snapshot(_codex(), now=NOW, minimum_validity_s=float("nan"))


def test_module_exports_expected_api():
    assert cpa_auth.AuthBundle is AuthBundle
    assert callable(cpa_auth.convert_google_accounts)
    assert callable(cpa_auth.codex_access_snapshot)
