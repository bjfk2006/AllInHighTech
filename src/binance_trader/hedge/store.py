from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

_KINDS = {"open", "realize", "flatten", "switch", "transfer"}
_MODES = {"rehedge_first", "bfusd_first"}
_STATUSES = {"queued", "running", "succeeded", "failed", "stopped"}
_TRANSITIONS = {"queued": {"running", "stopped"}, "running": {"succeeded", "failed", "stopped"}}
DEFAULT_SETTINGS = {
    "refresh_seconds": "5",
    "default_target_qty": "0.001",
    "default_slice_qty": "0.001",
    "default_leverage": "100",
    "earn_asset": "RWUSD",
    "warn_unimmr": "2",
    "danger_unimmr": "1.5",
    "halt": "0",
    "max_qty": "200",
    "max_notional": "300000",
    "max_leverage": "125",
}


class _Result:
    def __init__(self, cursor):
        self.rows = cursor.fetchall() if cursor.description else []
        self.rowcount = cursor.rowcount
        self.lastrowid = cursor.lastrowid

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class _LockedConnection:
    """网页是多线程的，同一个连接上的语句和取结果要一起做完。"""

    def __init__(self, conn):
        self.raw = conn
        self.lock = threading.RLock()

    def execute(self, sql, params=()):
        with self.lock:
            return _Result(self.raw.execute(sql, params))

    def executescript(self, sql):
        with self.lock:
            self.raw.executescript(sql)


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        raw = sqlite3.connect(self.path, timeout=5, isolation_level=None, check_same_thread=False)
        raw.row_factory = sqlite3.Row
        self.conn = _LockedConnection(raw)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self._create()

    def _create(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY,
                kind TEXT NOT NULL,
                symbol TEXT NOT NULL,
                slice_qty TEXT,
                target_qty TEXT,
                realize_mode TEXT NOT NULL,
                live INTEGER NOT NULL,
                status TEXT NOT NULL,
                params_json TEXT NOT NULL,
                last_error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
            CREATE TABLE IF NOT EXISTS task_events (
                id INTEGER PRIMARY KEY,
                task_id INTEGER NOT NULL,
                ts TEXT NOT NULL,
                state TEXT NOT NULL,
                decision TEXT NOT NULL,
                detail_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_events_task ON task_events(task_id);
            CREATE TABLE IF NOT EXISTS snapshots (
                kind TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS audit (
                id INTEGER PRIMARY KEY,
                ts TEXT NOT NULL,
                account TEXT NOT NULL,
                method TEXT NOT NULL,
                path TEXT NOT NULL,
                params_json TEXT NOT NULL,
                http_status INTEGER,
                code INTEGER,
                order_id TEXT,
                error TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY,
                ts TEXT NOT NULL,
                account TEXT NOT NULL,
                level TEXT NOT NULL,
                kind TEXT NOT NULL,
                message TEXT NOT NULL,
                sent INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_alerts_key ON alerts(account, kind, level);
            CREATE TABLE IF NOT EXISTS transfers (
                id INTEGER PRIMARY KEY,
                task_id INTEGER NOT NULL,
                direction TEXT NOT NULL,
                from_email TEXT NOT NULL,
                to_email TEXT NOT NULL,
                from_type TEXT NOT NULL,
                to_type TEXT NOT NULL,
                asset TEXT NOT NULL,
                amount TEXT NOT NULL,
                client_tran_id TEXT NOT NULL,
                tran_id TEXT,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(tasks)").fetchall()}
        if "account" not in columns:
            self.conn.execute("ALTER TABLE tasks ADD COLUMN account TEXT NOT NULL DEFAULT 'master'")

    def get_setting(self, key: str) -> str:
        row = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if row is not None:
            return row["value"]
        return DEFAULT_SETTINGS.get(key, "")

    def settings(self) -> dict:
        merged = dict(DEFAULT_SETTINGS)
        for row in self.conn.execute("SELECT key, value FROM settings").fetchall():
            merged[row["key"]] = row["value"]
        return merged

    def set_setting(self, key: str, value) -> None:
        self.conn.execute(
            """
            INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, str(value), _now()),
        )

    def halted(self) -> bool:
        return self.get_setting("halt") == "1"

    def stop_open_tasks(self, reason: str) -> int:
        cursor = self.conn.execute(
            "UPDATE tasks SET status = 'stopped', last_error = ?, updated_at = ? WHERE status IN ('queued', 'running')",
            (reason, _now()),
        )
        return cursor.rowcount

    def add_audit(self, *, account, method, path, params, http_status=None, code=None, order_id=None, error="") -> None:
        clean = {key: value for key, value in dict(params or {}).items() if key not in {"signature", "timestamp", "recvWindow"}}
        self.conn.execute(
            """
            INSERT INTO audit (ts, account, method, path, params_json, http_status, code, order_id, error)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (_now(), account, method, path, json.dumps(clean, ensure_ascii=False, default=str), http_status, code, None if order_id is None else str(order_id), error or ""),
        )

    def audit(self, *, limit: int = 100) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (_limit(limit),)).fetchall()
        return [{**dict(row), "params": json.loads(row["params_json"] or "{}")} for row in rows]

    def add_alert(self, *, account, level, kind, message, sent) -> None:
        self.conn.execute(
            "INSERT INTO alerts (ts, account, level, kind, message, sent) VALUES (?, ?, ?, ?, ?, ?)",
            (_now(), account, level, kind, message, 1 if sent else 0),
        )

    def last_alert_ts(self, account: str, kind: str, level: str) -> str | None:
        row = self.conn.execute(
            "SELECT ts FROM alerts WHERE account = ? AND kind = ? AND level = ? ORDER BY id DESC LIMIT 1",
            (account, kind, level),
        ).fetchone()
        return row["ts"] if row else None

    def alerts(self, *, limit: int = 100) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (_limit(limit),)).fetchall()
        return [dict(row) for row in rows]

    def add_transfer(self, *, task_id, direction, from_email, to_email, from_type, to_type, asset, amount, client_tran_id, status, tran_id=None) -> None:
        now = _now()
        self.conn.execute(
            """
            INSERT INTO transfers (task_id, direction, from_email, to_email, from_type, to_type, asset, amount,
                                   client_tran_id, tran_id, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (task_id, direction, from_email, to_email, from_type, to_type, asset, amount, client_tran_id, tran_id, status, now, now),
        )

    def transfers(self, *, limit: int = 50) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM transfers ORDER BY id DESC LIMIT ?", (_limit(limit),)).fetchall()
        return [dict(row) for row in rows]

    def create_task(
        self,
        *,
        kind: str,
        symbol: str,
        account: str = "master",
        slice_qty: str | None = None,
        target_qty: str | None = None,
        realize_mode: str = "rehedge_first",
        live: bool = False,
        params: dict | None = None,
        initial_status: str = "queued",
        last_error: str = "",
    ) -> dict:
        if kind not in _KINDS:
            raise ValueError("任务类型只能是 open、realize、flatten、switch、transfer")
        if realize_mode not in _MODES:
            raise ValueError("realize_mode 只能是 rehedge_first 或 bfusd_first")
        if initial_status not in {"queued", "succeeded", "failed"}:
            raise ValueError("新任务只能是排队、成功或失败")
        now = _now()
        cursor = self.conn.execute(
            """
            INSERT INTO tasks (
                kind, symbol, slice_qty, target_qty, realize_mode, live, status,
                params_json, last_error, created_at, updated_at, account
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                kind,
                symbol,
                slice_qty,
                target_qty,
                realize_mode,
                1 if live else 0,
                initial_status,
                json.dumps(params or {}, ensure_ascii=False),
                last_error,
                now,
                now,
                account,
            ),
        )
        return self.get(cursor.lastrowid)

    def get(self, task_id: int) -> dict:
        row = self.conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise ValueError("任务不存在")
        return _task(row)

    def list_tasks(self, *, status: str | None = None, limit: int = 50) -> list[dict]:
        limit = _limit(limit)
        if status is not None:
            if status not in _STATUSES:
                raise ValueError("未知状态")
            rows = self.conn.execute(
                "SELECT * FROM tasks WHERE status = ? ORDER BY id DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM tasks ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [_task(row) for row in rows]

    def claim(self) -> dict | None:
        with self.conn.lock:
            return self._claim()

    def _claim(self) -> dict | None:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            running = self.conn.execute(
                "SELECT * FROM tasks WHERE status = 'running' ORDER BY id LIMIT 1"
            ).fetchone()
            if running is not None:
                self.conn.execute("COMMIT")
                return _task(running)
            nxt = self.conn.execute(
                "SELECT * FROM tasks WHERE status = 'queued' ORDER BY id LIMIT 1"
            ).fetchone()
            if nxt is None:
                self.conn.execute("COMMIT")
                return None
            self.conn.execute(
                "UPDATE tasks SET status = 'running', updated_at = ? WHERE id = ? AND status = 'queued'",
                (_now(), nxt["id"]),
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return self.get(nxt["id"])

    def finish(self, task_id: int, status: str, error: str) -> None:
        if status not in _TRANSITIONS["running"]:
            raise ValueError("结束状态只能是 succeeded、failed 或 stopped")
        current = self.get(task_id)
        if current["status"] == "stopped":
            return
        if current["status"] != "running":
            raise ValueError("只能结束运行中的任务")
        self.conn.execute(
            "UPDATE tasks SET status = ?, last_error = ?, updated_at = ? WHERE id = ?",
            (status, error, _now(), task_id),
        )

    def add_event(self, task_id: int, *, state: str, decision: str, detail: dict | None = None) -> None:
        self.conn.execute(
            "INSERT INTO task_events (task_id, ts, state, decision, detail_json) VALUES (?, ?, ?, ?, ?)",
            (task_id, _now(), state, decision, json.dumps(detail or {}, ensure_ascii=False)),
        )

    def events(self, task_id: int, *, limit: int = 100) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM task_events WHERE task_id = ? ORDER BY id LIMIT ?",
            (task_id, _limit(limit)),
        ).fetchall()
        found = []
        for row in rows:
            detail = json.loads(row["detail_json"] or "{}")
            found.append(
                {
                    "id": row["id"],
                    "task_id": row["task_id"],
                    "ts": row["ts"],
                    "state": row["state"],
                    "decision": row["decision"],
                    "detail": detail,
                }
            )
        return found

    def set_snapshot(self, kind: str, payload: dict) -> None:
        self.conn.execute(
            """
            INSERT INTO snapshots (kind, payload_json, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(kind) DO UPDATE SET payload_json = excluded.payload_json, updated_at = excluded.updated_at
            """,
            (kind, json.dumps(payload, ensure_ascii=False), _now()),
        )

    def get_snapshot(self, kind: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM snapshots WHERE kind = ?", (kind,)).fetchone()
        if row is None:
            return None
        return {"payload": json.loads(row["payload_json"]), "updated_at": row["updated_at"]}

    def snapshots(self) -> dict:
        rows = self.conn.execute("SELECT * FROM snapshots").fetchall()
        return {
            row["kind"]: {"payload": json.loads(row["payload_json"]), "updated_at": row["updated_at"]}
            for row in rows
        }


def _task(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "kind": row["kind"],
        "account": row["account"],
        "symbol": row["symbol"],
        "slice_qty": row["slice_qty"],
        "target_qty": row["target_qty"],
        "realize_mode": row["realize_mode"],
        "live": row["live"],
        "status": row["status"],
        "params": json.loads(row["params_json"] or "{}"),
        "last_error": row["last_error"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _limit(limit: int) -> int:
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
        raise ValueError("limit 必须是 1 到 200")
    return limit


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()
