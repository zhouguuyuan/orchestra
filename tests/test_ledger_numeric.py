"""Reject invalid ledger numbers before write transactions; use temporary SQLite only."""
from __future__ import annotations

import math

import pytest

from orchestra.quota.ledger import Ledger


_BAD = [pytest.param(float("nan"), id="nan"), pytest.param(float("inf"), id="inf"),
        pytest.param(float("-inf"), id="minus-inf"), pytest.param(10 ** 400, id="overflow")]


@pytest.fixture
def ledger(tmp_path):
    instance = Ledger(tmp_path / "numeric.db")
    try:
        yield instance
    finally:
        instance.close()


def _assert_reusable(ledger):
    assert not ledger._conn.in_transaction
    rid = ledger.reserve("control", 3, now=100)
    ledger.settle(rid, 2, now=101)
    assert ledger.usage("control", 0, 200, now=101) == 2


@pytest.mark.parametrize("bad", _BAD)
@pytest.mark.parametrize("operation", ["reserve", "settle", "record"])
def test_nonfinite_amount_is_rejected_without_partial_write(ledger, bad, operation):
    rid = ledger.reserve("p", 5, now=100) if operation == "settle" else None
    before = ledger.stats()
    with pytest.raises(ValueError, match="finite"):
        if operation == "settle":
            ledger.settle(rid, bad, now=101)
        else:
            getattr(ledger, operation)("p", bad, now=101)
    assert ledger.stats() == before
    assert ledger.usage("p", 0, 200, now=101) == (5 if rid else 0)
    _assert_reusable(ledger)


@pytest.mark.parametrize("bad", _BAD)
@pytest.mark.parametrize("operation", ["reserve", "settle", "record", "purge_expired"])
def test_nonfinite_write_timestamp_is_rejected(ledger, bad, operation):
    rid = ledger.reserve("p", 5, ttl_s=1, now=100)
    before = ledger.stats()
    with pytest.raises(ValueError, match="finite"):
        if operation == "settle":
            ledger.settle(rid, 2, now=bad)
        elif operation == "purge_expired":
            ledger.purge_expired(now=bad)
        else:
            getattr(ledger, operation)("p", 2, now=bad)
    assert ledger.stats() == before
    _assert_reusable(ledger)


@pytest.mark.parametrize("bad", _BAD)
def test_nonfinite_ttl_is_rejected_before_reservation(ledger, bad):
    with pytest.raises(ValueError, match="finite"):
        ledger.reserve("p", 2, ttl_s=bad, now=100)
    assert ledger.stats() == {"charges": 0, "open_reservations": 0}
    _assert_reusable(ledger)


@pytest.mark.parametrize("bad", _BAD)
def test_invalid_default_ttl_does_not_create_ledger(tmp_path, bad):
    path = tmp_path / "unused" / "ledger.db"
    instance = None
    try:
        with pytest.raises(ValueError, match="finite"):
            instance = Ledger(path, default_ttl_s=bad)
        assert not path.parent.exists()
    finally:
        if instance is not None:
            instance.close()


def test_finite_operands_cannot_overflow_expiration(ledger):
    assert math.isfinite(1e308)
    with pytest.raises(ValueError, match="finite"):
        ledger.reserve("p", 2, ttl_s=1e308, now=1e308)
    assert ledger.stats() == {"charges": 0, "open_reservations": 0}
    _assert_reusable(ledger)


def test_finite_zero_negative_epoch_and_expired_ttl_remain_supported(ledger):
    rid = ledger.reserve("p", 0, now=-100)
    ledger.settle(rid, 0, now=-99)
    ledger.record("p", 3, now=-98)
    ledger.record("p", -1, now=-97)  # Preserve finite manual reconciliation adjustments and existing semantics.
    ledger.reserve("p", 4, ttl_s=-1, now=-96)
    assert ledger.purge_expired(now=-96) == 1
    assert ledger.usage("p", -200, 0, now=-96) == 2
    _assert_reusable(ledger)
