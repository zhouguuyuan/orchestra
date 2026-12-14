"""Ledger migration preserves existing destination usage; dry-run never writes the old database."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from orchestra import cli
from orchestra.config import GatewayConfig
from orchestra.quota.ledger import Ledger
from orchestra.types import ProviderSpec


def _config():
    specs = [ProviderSpec(id=name, adapter="anthropic", base_url="http://unused.invalid",
                          api_key_env="MIGRATION_TEST_ONLY_KEY", cache_domain=name,
                          quota_key="account") for name in ("leg_a", "leg_b")]
    return GatewayConfig(providers={spec.id: spec for spec in specs})


def _args(path, dry_run=False):
    return SimpleNamespace(ledger=str(path), dry_run=dry_run)


def test_merging_into_existing_target_preserves_base_and_reports_success(tmp_path, monkeypatch, capsys):
    path = tmp_path / "ledger.db"
    with closing(Ledger(path)) as ledger:
        ledger.record("account", 7, now=900)
        ledger.reserve("account", 1.5, now=900)
        ledger.record("leg_a", 2, now=900)
        ledger.reserve("leg_a", 1, now=900)
        ledger.record("leg_b", 5, now=900)
        ledger.reserve("leg_b", 2, now=900)
        ledger.record("unrelated", 10, now=900)
    monkeypatch.setattr(cli, "_load", lambda _: _config())
    monkeypatch.setattr(cli.time, "time", lambda: 1000.0)
    assert cli.cmd_migrate_ledger(_args(path)) == 0
    assert "do not reconcile" not in capsys.readouterr().err
    with closing(Ledger(path)) as ledger:
        assert ledger.usage("account", 0, 1000, 1000) == pytest.approx(18.5)
        assert ledger.usage("leg_a", 0, 1000, 1000) == 0
        assert ledger.usage("leg_b", 0, 1000, 1000) == 0
        assert ledger.usage("unrelated", 0, 1000, 1000) == 10
    backups = list(tmp_path.glob("ledger.db.bak-*"))
    assert len(backups) == 1
    with closing(Ledger(backups[0])) as ledger:
        assert ledger.usage("account", 0, 1000, 1000) == pytest.approx(8.5)
        assert ledger.usage("leg_a", 0, 1000, 1000) == 3
        assert ledger.usage("leg_b", 0, 1000, 1000) == 7


def test_dry_run_does_not_upgrade_or_rewrite_legacy_database(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
            CREATE TABLE charges(id INTEGER PRIMARY KEY, provider TEXT, ts REAL, amount REAL);
            CREATE TABLE reservations(id TEXT PRIMARY KEY, provider TEXT, ts REAL, amount REAL,
                                      expires_at REAL, state TEXT);
            INSERT INTO charges VALUES(1, 'leg_a', 900, 2);
            INSERT INTO reservations VALUES('expired', 'leg_b', 900, 3, 950, 'open');
        """)
        conn.commit()
    before = path.read_bytes()
    monkeypatch.setattr(cli, "_load", lambda _: _config())
    monkeypatch.setattr(cli.time, "time", lambda: 1000.0)
    assert cli.cmd_migrate_ledger(_args(path, dry_run=True)) == 0
    assert path.read_bytes() == before, "dry-run must not create tables, change journal_mode, or update old reservations"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["legacy.db"]


@pytest.mark.parametrize("dry_run", [False, True])
def test_noop_migration_closes_ledger_on_return(tmp_path, monkeypatch, dry_run):
    path = tmp_path / "ledger.db"
    Ledger(path).close()
    opened = []

    def open_ledger(*args, **kwargs):
        ledger = Ledger(*args, **kwargs)
        opened.append(ledger)
        return ledger

    monkeypatch.setattr(cli, "Ledger", open_ledger)
    monkeypatch.setattr(cli, "_load", lambda _: _config())
    assert cli.cmd_migrate_ledger(_args(path, dry_run)) == 0
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0]._conn.execute("SELECT 1")


def test_readonly_ledger_does_not_create_missing_parent(tmp_path):
    path = tmp_path / "missing" / "ledger.db"
    with pytest.raises(sqlite3.OperationalError):
        Ledger(path, read_only=True)
    assert not path.parent.exists()


def test_readonly_ledger_reads_existing_data_and_rejects_writes(tmp_path):
    path = tmp_path / "ledger.db"
    with closing(Ledger(path)) as ledger:
        ledger.record("account", 2, now=900)
    with closing(Ledger(path, read_only=True)) as ledger:
        assert ledger.usage("account", 0, 1000, 1000) == 2
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            ledger.record("account", 9, now=900)
    with closing(Ledger(path)) as ledger:
        assert ledger.usage("account", 0, 1000, 1000) == 2
