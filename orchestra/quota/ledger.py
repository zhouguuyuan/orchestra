"""本地额度账本（SQLite）。

设计要点（对应「不要等请求结束再扣额度」）：
    可用 = limit - (已结算 charges + 未过期 open reservations)

reserve 与 settle 分两步，中间那笔钱是**冻结**状态；每次冻结／结算写入
使用事务。can_reserve 的额度判定由 QuotaManager 单独读取，本类不提供
跨进程的「检查并冻结」原子准入保证，不能把 SQLite 写入原子性当作不会超卖。

⚠️ 单文件 SQLite 允许多进程读写；check_same_thread=False + WAL。
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path


def read_disabled_providers(path: str | Path | None) -> frozenset[str]:
    """只读原生停用状态；显式指定的账本不可读时失败，不创建或修改账本。"""
    if path is None:
        return frozenset()
    try:
        connection = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
        try:
            return frozenset(row[0] for row in connection.execute(
                "SELECT provider_id FROM provider_controls WHERE disabled=1"
            ))
        finally:
            connection.close()
    except (OSError, sqlite3.Error) as exc:
        raise ValueError("无法读取生产渠道停用状态；请检查账本路径及读取权限") from exc


SCHEMA = """
CREATE TABLE IF NOT EXISTS charges (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    ts      REAL NOT NULL,
    amount  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_charges_provider_ts ON charges(provider, ts);

CREATE TABLE IF NOT EXISTS reservations (
    id          TEXT PRIMARY KEY,
    provider    TEXT NOT NULL,
    ts          REAL NOT NULL,
    amount      REAL NOT NULL,
    expires_at  REAL NOT NULL,
    state       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_res_provider_state ON reservations(provider, state);

-- 人工启停控制：只存「被停用」的 provider。
-- ⛔ 没有行 = 启用（默认），这样历史账本/首次启动无需迁移或补数据。
CREATE TABLE IF NOT EXISTS provider_controls (
    provider_id TEXT PRIMARY KEY,
    disabled    INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0, 1))
);

-- 请求尝试流水：只做审计/追溯，不参与额度计算。
-- payload 保留调用方原始 record 的完整 JSON（usage=null 也原样保留，不猜测）。
CREATE TABLE IF NOT EXISTS request_attempts (
    id          TEXT PRIMARY KEY,
    request_id  TEXT NOT NULL,
    project_id  TEXT,
    mission_id  TEXT,
    task_id     TEXT,
    run_id      TEXT,
    role        TEXT,
    ts          REAL NOT NULL,
    payload     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_request_attempts_project ON request_attempts(project_id);
CREATE INDEX IF NOT EXISTS idx_request_attempts_run ON request_attempts(run_id);
CREATE INDEX IF NOT EXISTS idx_request_attempts_task ON request_attempts(task_id);
"""

# 可持久化的安全标识：ASCII 白名单、最长 128，避免控制字符/路径分隔符/注入面。
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def _validated_id(value: object, field: str) -> str:
    """校验并返回安全标识；None/非字符串/非法字符一律 ValueError。"""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} 必须是非空字符串")
    if not _SAFE_ID_RE.fullmatch(value):
        raise ValueError(
            f"{field} 仅允许 ASCII [A-Za-z0-9_.:-]，最长 128: {value!r}"
        )
    return value


def _optional_id(value: object, field: str) -> str | None:
    """可空标识：None 原样返回，否则走安全校验。"""
    if value is None:
        return None
    return _validated_id(value, field)


def _finite_number(value: object, field: str) -> float:
    """写事务之前转换数值；避免 NaN→NULL 或溢出留下半完成事务。"""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field} 必须是有限数值") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field} 必须是有限数值")
    return number


class Ledger:
    def __init__(
        self, path: str | Path, default_ttl_s: float = 900.0, *, read_only: bool = False,
    ) -> None:
        self.path = str(path)
        self.default_ttl_s = _finite_number(default_ttl_s, "default_ttl_s")
        self._lock = threading.Lock()
        if read_only:
            if self.path == ":memory:":
                raise ValueError("只读账本必须是已存在的数据库文件")
            uri = Path(self.path).expanduser().resolve().as_uri() + "?mode=ro"
            self._conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
            return
        # 默认落点是 ./.orchestra/ledger.db，第一次跑时那个目录还不存在。
        # sqlite 不会替你建目录，只会甩一句 "unable to open database file" ——
        # 一句和「额度」毫无关系的错误，足以让首次启动卡住。
        if self.path != ":memory:":
            Path(self.path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # ------------------------------------------------------------------ 写

    def purge_expired(self, now: float | None = None) -> int:
        """过期的冻结额度直接释放 —— 否则一次异常退出会永久漏额。"""
        now = _finite_number(time.time() if now is None else now, "now")
        with self._lock:
            cur = self._conn.execute(
                "UPDATE reservations SET state='released' "
                "WHERE state='open' AND expires_at <= ?",
                (now,),
            )
            self._conn.commit()
            return cur.rowcount

    def reserve(
        self, provider: str, amount: float, ttl_s: float | None = None,
        now: float | None = None,
    ) -> str:
        """冻结额度。调用方须先 can_reserve 判过，但这里的写是原子的。"""
        now = _finite_number(time.time() if now is None else now, "now")
        amount = _finite_number(amount, "amount")
        ttl = _finite_number(self.default_ttl_s if ttl_s is None else ttl_s, "ttl_s")
        expires_at = _finite_number(now + ttl, "expires_at")
        rid = uuid.uuid4().hex
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute(
                "INSERT INTO reservations(id, provider, ts, amount, expires_at, state) "
                "VALUES(?,?,?,?,?,'open')",
                (rid, provider, now, amount, expires_at),
            )
            self._conn.commit()
        return rid

    def settle(self, rid: str, actual: float, now: float | None = None) -> None:
        """结算：冻结转成实际扣费。actual 来自上游 usage，没有就用估计值。"""
        now = _finite_number(time.time() if now is None else now, "now")
        actual = _finite_number(actual, "actual")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT provider FROM reservations WHERE id=? AND state='open'", (rid,)
            ).fetchone()
            if row is None:
                self._conn.rollback()
                return
            self._conn.execute(
                "UPDATE reservations SET state='settled' WHERE id=?", (rid,)
            )
            self._conn.execute(
                "INSERT INTO charges(provider, ts, amount) VALUES(?,?,?)",
                (row[0], now, actual),
            )
            self._conn.commit()

    def release(self, rid: str) -> None:
        """失败路径：把冻结原样退回。"""
        with self._lock:
            self._conn.execute(
                "UPDATE reservations SET state='released' WHERE id=? AND state='open'",
                (rid,),
            )
            self._conn.commit()

    def record(self, provider: str, amount: float, now: float | None = None) -> None:
        """直接记一笔已结算消耗（用于外部对账 / 手工回填）。"""
        now = _finite_number(time.time() if now is None else now, "now")
        amount = _finite_number(amount, "amount")
        with self._lock:
            self._conn.execute(
                "INSERT INTO charges(provider, ts, amount) VALUES(?,?,?)",
                (provider, now, amount),
            )
            self._conn.commit()

    # ------------------------------------------------------- 请求尝试流水

    def record_request(self, record: dict) -> str:
        """持久化一次请求尝试（含重试），返回本次流水 id。

        - `id` 缺省为 uuid4 hex；调用方显式给 id 时重复即拒绝（ValueError），
          保证重试记录各自独立、不会被重复计数。
        - `request_id` 必填且须为安全标识；project/mission/task/run/role 可空。
        - `ts` 缺省 time.time()；显式给值必须是有限数值（NaN/±inf 与 bool 拒绝），
          但 0 和有限负值（合法 epoch）允许。
        - `payload` 原样保存整个 record 的 JSON：usage 为 null 就保持 null，
          绝不猜测或补值。
        """
        if not isinstance(record, dict):
            raise TypeError("record 必须是 dict")
        raw = dict(record)

        rid = raw.get("id")
        rid = uuid.uuid4().hex if rid is None else _validated_id(rid, "id")
        request_id = _validated_id(raw.get("request_id"), "request_id")
        project_id = _optional_id(raw.get("project_id"), "project_id")
        mission_id = _optional_id(raw.get("mission_id"), "mission_id")
        task_id = _optional_id(raw.get("task_id"), "task_id")
        run_id = _optional_id(raw.get("run_id"), "run_id")
        role = _optional_id(raw.get("role"), "role")
        ts = raw.get("ts")
        if ts is None:
            ts = time.time()
        else:
            # 在任何事务/写入之前拒绝非有限 ts：NaN 写入 SQLite 会变成 NULL，
            # ±inf 则污染排序与时间窗。bool 是 int 子类，也一并拒绝。
            if isinstance(ts, bool):
                raise ValueError("ts必须有限（bool 不接受）")
            try:
                ts = float(ts)
            except (TypeError, ValueError) as exc:
                raise ValueError("ts必须有限") from exc
            if not math.isfinite(ts):
                raise ValueError("ts必须有限")

        # ensure_ascii=False 保留原文；sort_keys 让同内容稳定可比较。
        payload = json.dumps(raw, ensure_ascii=False, sort_keys=True)

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "INSERT INTO request_attempts("
                    "id, request_id, project_id, mission_id, task_id, run_id, role, ts, payload"
                    ") VALUES(?,?,?,?,?,?,?,?,?)",
                    (rid, request_id, project_id, mission_id, task_id, run_id,
                     role, ts, payload),
                )
            except sqlite3.IntegrityError as exc:
                self._conn.rollback()
                # 只有主键冲突才可以标成「重复 id」；其余完整性错误
                # （NOT NULL/CHECK 等）保留 SQLite 的真实原因，不得谎称重复。
                message = str(exc)
                is_duplicate_id = (
                    getattr(exc, "sqlite_errorname", "") == "SQLITE_CONSTRAINT_PRIMARYKEY"
                    or "UNIQUE constraint failed: request_attempts.id" in message
                )
                if is_duplicate_id:
                    raise ValueError(f"重复的请求尝试 id: {rid}") from exc
                raise
            except Exception:
                self._conn.rollback()
                raise
            self._conn.commit()
        return rid

    def request_records(
        self, *, project_id: str | None = None, run_id: str | None = None,
        task_id: str | None = None, limit: int = 100,
    ) -> list[dict]:
        """按过滤条件读取请求尝试，最新 ts 优先（同 ts 按 id 倒序）。

        过滤值全部参数化绑定，绝不拼进 SQL；`limit` 严格为 int（bool 拒绝），
        范围 1..1000。payload 以解析后的 dict 返回，usage=null 仍是 None。
        """
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise TypeError("limit 必须是 int（bool 不接受）")
        if not 1 <= limit <= 1000:
            raise ValueError("limit 必须在 1..1000")

        clauses: list[str] = []
        params: list[object] = []
        for column, value in (
            ("project_id", project_id),
            ("run_id", run_id),
            ("task_id", task_id),
        ):
            if value is None:
                continue
            clauses.append(f"{column}=?")  # column 来自固定白名单，不是用户输入
            params.append(_validated_id(value, column))

        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            "SELECT id, request_id, project_id, mission_id, task_id, run_id, role, ts, payload "
            "FROM request_attempts" + where + " ORDER BY ts DESC, id DESC LIMIT ?"
        )
        params.append(limit)

        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()

        out: list[dict] = []
        for row in rows:
            try:
                payload = json.loads(row[8])
            except (TypeError, ValueError):
                payload = row[8]
            out.append({
                "id": row[0],
                "request_id": row[1],
                "project_id": row[2],
                "mission_id": row[3],
                "task_id": row[4],
                "run_id": row[5],
                "role": row[6],
                "ts": row[7],
                "payload": payload,
            })
        return out

    # ------------------------------------------------------------------ 读

    def usage(self, provider: str, start: float, end: float,
              now: float | None = None) -> float:
        """窗内已消耗 = 已结算 + 未过期冻结。"""
        now = time.time() if now is None else now
        with self._lock:
            c = self._conn.execute(
                "SELECT COALESCE(SUM(amount),0) FROM charges "
                "WHERE provider=? AND ts>=? AND ts<=?",
                (provider, start, end),
            ).fetchone()[0]
            r = self._conn.execute(
                "SELECT COALESCE(SUM(amount),0) FROM reservations "
                "WHERE provider=? AND state='open' AND expires_at>? AND ts>=? AND ts<=?",
                (provider, now, start, end),
            ).fetchone()[0]
        return float(c) + float(r)

    def oldest_charge_ts(self, provider: str, start: float, end: float,
                         now: float | None = None) -> float | None:
        """窗内最早一笔的时刻 —— 滚动窗的 reset_at 由它推出。"""
        now = time.time() if now is None else now
        with self._lock:
            a = self._conn.execute(
                "SELECT MIN(ts) FROM charges WHERE provider=? AND ts>=? AND ts<=?",
                (provider, start, end),
            ).fetchone()[0]
            b = self._conn.execute(
                "SELECT MIN(ts) FROM reservations "
                "WHERE provider=? AND state='open' AND expires_at>? AND ts>=? AND ts<=?",
                (provider, now, start, end),
            ).fetchone()[0]
        vals = [v for v in (a, b) if v is not None]
        return min(vals) if vals else None

    def stats(self) -> dict[str, int]:
        with self._lock:
            ch = self._conn.execute("SELECT COUNT(*) FROM charges").fetchone()[0]
            op = self._conn.execute(
                "SELECT COUNT(*) FROM reservations WHERE state='open'"
            ).fetchone()[0]
        return {"charges": int(ch), "open_reservations": int(op)}

    # ------------------------------------------------------------------ 维护

    def providers(self) -> list[str]:
        """账本里出现过的**账本主体名**（charges ∪ reservations），有序。

        ⛔ 不叫「provider 列表」：迁到额度主体之后，一个键可能对应好几条协议腿。
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT provider FROM charges "
                "UNION SELECT provider FROM reservations ORDER BY 1"
            ).fetchall()
        return [r[0] for r in rows]

    # ------------------------------------------------------------------ 人工启停

    def is_provider_disabled(self, provider_id: str) -> bool:
        """该渠道是否被人工停用。

        无记录 = 启用（默认）—— 这让旧账本、首次启动都不需要补数据；停用状态
        持久化在现有 SQLite 账本里，重建 app / 刷新页面不会把它悄悄恢复。
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT disabled FROM provider_controls WHERE provider_id=?",
                (provider_id,),
            ).fetchone()
        return bool(row[0]) if row is not None else False

    def set_provider_disabled(self, provider_id: str, disabled: bool) -> None:
        """人工启用/停用，幂等。

        ⛔ 只接受真正的 bool：把 `"false"` 之类的字符串当 True 会让「取消勾选」
        反而继续停用。恢复启用的语义是删除记录（无行 = 启用），避免 0 / 无行
        两套默认值在后续查询里分叉。
        """
        if not isinstance(disabled, bool):
            raise TypeError("disabled 必须是 bool")
        with self._lock:
            if disabled:
                self._conn.execute(
                    "INSERT OR REPLACE INTO provider_controls(provider_id, disabled) "
                    "VALUES(?, 1)",
                    (provider_id,),
                )
            else:
                self._conn.execute(
                    "DELETE FROM provider_controls WHERE provider_id=?", (provider_id,)
                )
            self._conn.commit()

    def migrate_keys(self, mapping: dict[str, str]) -> tuple[int, int]:
        """把若干名字下的**全部**行并到新的账本键上（一个事务）。

        ⛔ 这是**合并**，不可逆 —— 并完就再也分不出「哪条腿花了多少」。
        调用方必须先 `backup_to`。

        :param mapping (dict): 旧键 ⇒ 新键；`old == new` 的项跳过
        :return: (改动的 charges 行数, 改动的 reservations 行数)
        """
        ch = rv = 0
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            for old, new in mapping.items():
                if old == new:
                    continue
                ch += self._conn.execute(
                    "UPDATE charges SET provider=? WHERE provider=?", (new, old)
                ).rowcount
                rv += self._conn.execute(
                    "UPDATE reservations SET provider=? WHERE provider=?", (new, old)
                ).rowcount
            self._conn.commit()
        return ch, rv

    def backup_to(self, path: str | Path) -> Path:
        """一致性快照。

        ⛔ 不能只 `cp ledger.db`：本库是 WAL 模式，最近的写入可能还在 `-wal` 里，
        单拷主文件会**静默**丢掉最近那一段账（丢的恰恰是最该保住的那截）。
        用 sqlite 自己的 backup API，与 WAL 状态无关。
        """
        dst_path = Path(path).expanduser()
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        dst = sqlite3.connect(str(dst_path))
        try:
            with self._lock:
                self._conn.backup(dst)
        finally:
            dst.close()
        return dst_path
