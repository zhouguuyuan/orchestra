"""切换器账本仅用临时 SQLite；禁止调用真实服务、客户端设置或探活。"""
from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from orchestra import switcher


def _database(root, values):
    path = root / ".orchestra" / "ledger.db"
    path.parent.mkdir(parents=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE records(value TEXT)")
    conn.executemany("INSERT INTO records VALUES (?)", [(value,) for value in values])
    conn.commit()
    return path, conn


def _values(path):
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return [row[0] for row in conn.execute("SELECT value FROM records ORDER BY rowid")]


def test_online_copy_and_backup_include_committed_wal(tmp_path):
    src_root, dst_root = tmp_path / "source", tmp_path / "target"
    src_path, src = _database(src_root, ["new-1", "new-2"])
    dst_path, dst = _database(dst_root, ["old-1", "old-2"])
    try:
        switcher.sync_ledger(str(src_root), str(dst_root))
        backups = list(dst_path.parent.glob("ledger.db.bak-*"))
        assert len(backups) == 1
        assert backups[0].stat().st_mode & 0o777 == 0o600
        assert _values(backups[0]) == ["old-1", "old-2"], "备份必须包含目标已提交的 WAL 内容"
        assert _values(dst_path) == ["new-1", "new-2"]
        assert [row[0] for row in dst.execute("SELECT value FROM records ORDER BY rowid")] == ["new-1", "new-2"]
        assert _values(src_path) == ["new-1", "new-2"]
    finally:
        src.close()
        dst.close()


def test_database_open_failure_is_not_reported_as_success(tmp_path, monkeypatch):
    src_root, dst_root = tmp_path / "source", tmp_path / "target"
    src_path, src = _database(src_root, ["new"])
    dst_path, dst = _database(dst_root, ["old"])
    src.close()
    dst.close()

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("synthetic open failure")

    with monkeypatch.context() as patch:
        patch.setattr(switcher.sqlite3, "connect", fail)
        with pytest.raises(sqlite3.OperationalError, match="synthetic"):
            switcher.sync_ledger(str(src_root), str(dst_root))
    assert _values(dst_path) == ["old"]
    assert _values(src_path) == ["new"]


def test_switch_stops_before_service_and_settings_on_ledger_failure(tmp_path, monkeypatch, capsys):
    src_root, dst_root = tmp_path / "source", tmp_path / "target"
    src_path, src = _database(src_root, ["new"])
    dst_path, dst = _database(dst_root, ["old"])
    src.close()
    dst.close()
    # 用 old 目标，避免生产目标 mtime 分支；全部目录均为本测试新建。
    monkeypatch.setattr(switcher, "NEW_GATEWAY_DIR", str(src_root))
    monkeypatch.setattr(switcher, "OLD_GATEWAY_DIR", str(dst_root))
    monkeypatch.setattr(switcher, "get_active_gateway_mode", lambda: ("new", str(src_root)))
    monkeypatch.setattr(switcher, "preflight_check", lambda _: (True, "synthetic"))

    def fail(*args, **kwargs):
        raise OSError("synthetic ledger failure")

    def forbidden(*args, **kwargs):
        pytest.fail("账本失败后不得触碰服务、设置或网络")

    monkeypatch.setattr(switcher, "sync_ledger", fail)
    monkeypatch.setattr(switcher.subprocess, "run", forbidden)
    monkeypatch.setattr(switcher, "update_claude_settings", forbidden)
    monkeypatch.setattr(switcher, "health_check", forbidden)
    assert switcher.switch_gateway("old") == 5
    output = capsys.readouterr()
    assert "账本同步失败" in output.err
    assert "账本状态对齐完成" not in output.out
    assert _values(src_path) == ["new"] and _values(dst_path) == ["old"]


@pytest.mark.parametrize("locked", ["source", "target"])
def test_locked_backup_has_bounded_wait_and_preserves_target(tmp_path, monkeypatch, locked):
    src_root, dst_root = tmp_path / "source", tmp_path / "target"
    _, src = _database(src_root, ["new"])
    dst_path, dst = _database(dst_root, ["old"])
    holder = src if locked == "source" else dst
    try:
        holder.execute("PRAGMA journal_mode=DELETE")
        holder.execute("BEGIN EXCLUSIVE")
        holder.execute("INSERT INTO records VALUES ('not-committed')")
        clock = iter([0.0, 31.0, 62.0])
        with monkeypatch.context() as patch:
            patch.setattr(switcher.time, "monotonic", lambda: next(clock))
            with pytest.raises(TimeoutError, match="30 秒"):
                switcher.sync_ledger(str(src_root), str(dst_root))
    finally:
        holder.rollback()
        src.close()
        dst.close()
    assert _values(dst_path) == ["old"]
    backups = list(dst_path.parent.glob("ledger.db.bak-*"))
    if locked == "target":
        assert not backups, "未完成的自有备份不能冒充可恢复快照"
    else:
        assert len(backups) == 1 and _values(backups[0]) == ["old"]


def test_missing_source_does_not_create_target(tmp_path):
    target = tmp_path / "target"
    assert switcher.sync_ledger(str(tmp_path / "missing"), str(target)) is False
    assert not target.exists()


def test_same_ledger_is_not_backed_up_or_overwritten(tmp_path):
    path, conn = _database(tmp_path, ["keep"])
    conn.close()
    assert switcher.sync_ledger(str(tmp_path), str(tmp_path)) is False
    assert _values(path) == ["keep"]
    assert not list(path.parent.glob("ledger.db.bak-*"))
