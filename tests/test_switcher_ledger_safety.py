"""退役切换器不能迁移、覆盖或重置任何账本。"""
import sqlite3

import pytest

from orchestra import switcher


@pytest.mark.parametrize('action', ['new', 'old', 'rollback'])
def test_retired_switch_leaves_all_ledger_bytes_untouched(tmp_path, monkeypatch, action):
    ledgers = [tmp_path / 'old.db', tmp_path / 'new.db']
    for index, path in enumerate(ledgers):
        path.write_bytes(('preserve-' + str(index)).encode())
    monkeypatch.setattr(sqlite3, 'connect', lambda *a, **k: pytest.fail('不得连接账本'))
    assert switcher.main([action]) == 2
    assert [p.read_bytes() for p in ledgers] == [b'preserve-0', b'preserve-1']
