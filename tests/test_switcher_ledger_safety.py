"""Retired switcher must not migrate, overwrite or reset ledgers."""
import sqlite3

import pytest

from orchestra import switcher


@pytest.mark.parametrize('action', ['new', 'old', 'rollback'])
def test_retired_switch_leaves_all_ledger_bytes_untouched(tmp_path, monkeypatch, action):
    ledgers = [tmp_path / 'old.db', tmp_path / 'new.db']
    for index, path in enumerate(ledgers):
        path.write_bytes(('preserve-' + str(index)).encode())
    monkeypatch.setattr(sqlite3, 'connect', lambda *a, **k: pytest.fail('Must not connect to ledgers'))
    assert switcher.main([action]) == 2
    assert [p.read_bytes() for p in ledgers] == [b'preserve-0', b'preserve-1']
