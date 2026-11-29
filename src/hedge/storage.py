"""SQLite 持久化：仓位、tranche、费率账本、事件、价差样本、净值。

原则：任何下单意图先写库（prepared）再发出，成功后回写（sent -> acked/failed）。
进程重启后靠 intent 表发现「可能已发未确认」的订单并去交易所核对。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    gate_oz REAL DEFAULT 0,
    mt5_oz REAL DEFAULT 0,
    avg_entry_s_signal REAL DEFAULT 0,
    avg_gate_price REAL DEFAULT 0,
    avg_mt5_price REAL DEFAULT 0,
    unrealized_pnl REAL DEFAULT 0,
    funding_accrued REAL DEFAULT 0,
    fee_paid REAL DEFAULT 0,
    opened_at INTEGER DEFAULT 0,
    updated_at INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS tranches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    tranche_no INTEGER,
    leg TEXT,                 -- gate_short | mt5_long
    oz REAL,
    contracts INTEGER,
    lots REAL,
    limit_price REAL,
    order_id TEXT,
    status TEXT,              -- prepared | sent | acked | filled | failed | rolled_back | canceled
    intent_ts INTEGER,
    sent_ts INTEGER,
    ack_ts INTEGER,
    fill_price REAL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_tranches_status ON tranches(status);
CREATE INDEX IF NOT EXISTS idx_tranches_run ON tranches(run_id);

CREATE TABLE IF NOT EXISTS funding_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    settlement_ts INTEGER,
    rate REAL,
    usdt REAL,
    contracts REAL,
    price REAL,
    recorded_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_funding_ts ON funding_ledger(settlement_ts);

CREATE TABLE IF NOT EXISTS cost_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER,
    kind TEXT,                -- gate_fee | mt5_spread | mt5_commission | mt5_swap
    amount REAL,
    note TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER,
    level TEXT,               -- info | warn | critical
    kind TEXT,
    message TEXT,
    payload TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);

CREATE TABLE IF NOT EXISTS spread_samples (
    ts INTEGER PRIMARY KEY,
    s_signal REAL,
    s_exec REAL,
    mt5_mid REAL,
    gate_mark REAL,
    z REAL,
    ma REAL,
    std REAL
);

CREATE TABLE IF NOT EXISTS equity_curve (
    ts INTEGER PRIMARY KEY,
    equity REAL,
    unrealized REAL,
    funding REAL,
    s_signal REAL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

# 双 MT5 方案（dual_mt5）在 positions 表上追加的列。
# 与 gate_mt5 方案并存，共用同一张表但互不干扰（各自读写自己的列）。
DUAL_COLUMNS = """
    short_oz REAL DEFAULT 0,
    long_oz REAL DEFAULT 0,
    avg_entry_s_signal REAL DEFAULT 0,
    avg_short_price REAL DEFAULT 0,
    avg_long_price REAL DEFAULT 0,
    dual_realized_pnl REAL DEFAULT 0,
    dual_cost REAL DEFAULT 0
"""


class Storage:
    def __init__(self, db_path: str | Path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            self._ensure_dual_columns()
            self._conn.commit()

    def _ensure_dual_columns(self) -> None:
        """给已有的 positions 表补上双 MT5 方案的列（幂等）。"""
        rows = self._conn.execute("PRAGMA table_info(positions)").fetchall()
        existing = {str(r["name"]) for r in rows}
        for line in DUAL_COLUMNS.strip().splitlines():
            line = line.strip().rstrip(",")
            if not line:
                continue
            col = line.split()[0]
            if col in existing:
                continue
            self._conn.execute(f"ALTER TABLE positions ADD COLUMN {line}")
            log.info("positions 表新增列: %s", col)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------------- 仓位 ----------------

    def get_position(self) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM positions WHERE id = 1").fetchone()
        if row is None:
            return {
                "gate_oz": 0.0, "mt5_oz": 0.0, "avg_entry_s_signal": 0.0,
                "avg_gate_price": 0.0, "avg_mt5_price": 0.0, "unrealized_pnl": 0.0,
                "funding_accrued": 0.0, "fee_paid": 0.0, "opened_at": 0, "updated_at": 0,
            }
        return dict(row)

    def update_position(self, **fields: Any) -> None:
        if not fields:
            return
        col_names = ", ".join(fields.keys())
        placeholders = ", ".join("?" * len(fields))
        set_clause = ", ".join(f"{k} = excluded.{k}" for k in fields)
        vals = list(fields.values())
        with self._lock:
            self._conn.execute(
                f"INSERT INTO positions (id, {col_names}) VALUES (1, {placeholders}) "
                f"ON CONFLICT(id) DO UPDATE SET {set_clause}",
                vals,
            )
            self._conn.commit()

    def reset_position(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM positions")
            self._conn.commit()

    # ---------------- 双 MT5 仓位 ----------------

    def get_dual_position(self) -> dict[str, Any]:
        """读取双 MT5 方案的仓位。"""
        with self._lock:
            row = self._conn.execute("SELECT * FROM positions WHERE id = 1").fetchone()
        if row is None:
            return {
                "short_oz": 0.0, "long_oz": 0.0, "avg_entry_s_signal": 0.0,
                "avg_short_price": 0.0, "avg_long_price": 0.0,
                "dual_realized_pnl": 0.0, "dual_cost": 0.0,
                "opened_at": 0, "updated_at": 0,
            }
        d = dict(row)
        return {
            "short_oz": float(d.get("short_oz") or 0.0),
            "long_oz": float(d.get("long_oz") or 0.0),
            "avg_entry_s_signal": float(d.get("avg_entry_s_signal") or 0.0),
            "avg_short_price": float(d.get("avg_short_price") or 0.0),
            "avg_long_price": float(d.get("avg_long_price") or 0.0),
            "dual_realized_pnl": float(d.get("dual_realized_pnl") or 0.0),
            "dual_cost": float(d.get("dual_cost") or 0.0),
            "opened_at": int(d.get("opened_at") or 0),
            "updated_at": int(d.get("updated_at") or 0),
        }

    def update_dual_position(self, **fields: Any) -> None:
        """更新双 MT5 仓位。只允许写双 MT5 方案的列 + opened_at/updated_at。"""
        allowed = {
            "short_oz", "long_oz", "avg_entry_s_signal",
            "avg_short_price", "avg_long_price",
            "dual_realized_pnl", "dual_cost", "opened_at", "updated_at",
        }
        fields = {k: v for k, v in fields.items() if k in allowed}
        if not fields:
            return
        col_names = ", ".join(fields.keys())
        placeholders = ", ".join("?" * len(fields))
        set_clause = ", ".join(f"{k} = excluded.{k}" for k in fields)
        vals = list(fields.values())
        with self._lock:
            self._conn.execute(
                f"INSERT INTO positions (id, {col_names}) VALUES (1, {placeholders}) "
                f"ON CONFLICT(id) DO UPDATE SET {set_clause}",
                vals,
            )
            self._conn.commit()

    def reset_dual_position(self) -> None:
        """清空双 MT5 仓位（保留 gate_mt5 方案的列不动）。"""
        self.update_dual_position(
            short_oz=0.0, long_oz=0.0, avg_entry_s_signal=0.0,
            avg_short_price=0.0, avg_long_price=0.0,
            dual_realized_pnl=0.0, dual_cost=0.0, updated_at=0,
        )

    def known_order_ids(self) -> set[str]:
        """本地 tranches 记录过的交易所订单 id（用于孤儿挂单检测）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT order_id FROM tranches WHERE order_id IS NOT NULL"
            ).fetchall()
        return {str(r["order_id"]) for r in rows}

    # ---------------- tranches ----------------

    def create_tranche(
        self,
        run_id: str,
        tranche_no: int,
        leg: str,
        oz: float,
        contracts: int | None = None,
        lots: float | None = None,
        limit_price: float | None = None,
        intent_ts: int = 0,
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO tranches (run_id, tranche_no, leg, oz, contracts, lots, "
                "limit_price, status, intent_ts) VALUES (?,?,?,?,?,?,?,'prepared',?)",
                (run_id, tranche_no, leg, oz, contracts, lots, limit_price, intent_ts),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def update_tranche(self, tranche_id: int, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self._lock:
            self._conn.execute(
                f"UPDATE tranches SET {cols} WHERE id = ?",
                list(fields.values()) + [tranche_id],
            )
            self._conn.commit()

    def pending_tranches(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tranches WHERE status IN ('prepared','sent') ORDER BY id"
            ).fetchall()
        return [dict(r) for r in rows]

    def open_tranches(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tranches WHERE run_id = ? AND status IN "
                "('prepared','sent','acked','filled') ORDER BY id",
                (run_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------------- 费率与成本 ----------------

    def add_funding(self, settlement_ts: int, rate: float, usdt: float, contracts: float, price: float) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO funding_ledger (settlement_ts, rate, usdt, contracts, price, recorded_at) "
                "VALUES (?,?,?,?,?,strftime('%s','now'))",
                (settlement_ts, rate, usdt, contracts, price),
            )
            self._conn.commit()

    def add_cost(self, ts: int, kind: str, amount: float, note: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO cost_ledger (ts, kind, amount, note) VALUES (?,?,?,?)",
                (ts, kind, amount, note),
            )
            self._conn.commit()

    def total_funding(self) -> float:
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(SUM(usdt),0) AS s FROM funding_ledger").fetchone()
        return float(row["s"])

    def total_costs(self) -> float:
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(SUM(amount),0) AS s FROM cost_ledger").fetchone()
        return float(row["s"])

    # ---------------- 事件 ----------------

    def log_event(self, ts: int, level: str, kind: str, message: str, payload: dict | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO events (ts, level, kind, message, payload) VALUES (?,?,?,?,?)",
                (ts, level, kind, message, json.dumps(payload or {}, ensure_ascii=False)),
            )
            self._conn.commit()

    def recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------------- 价差样本 ----------------

    def add_spread(self, ts: int, s_signal: float, s_exec: float, mt5_mid: float,
                   gate_mark: float, z: float = 0.0, ma: float = 0.0, std: float = 0.0) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO spread_samples (ts, s_signal, s_exec, mt5_mid, gate_mark, z, ma, std) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (ts, s_signal, s_exec, mt5_mid, gate_mark, z, ma, std),
            )
            self._conn.commit()

    def spread_history(self, limit: int = 1000, since_ts: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM spread_samples WHERE ts >= ? ORDER BY ts DESC LIMIT ?",
                (since_ts, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def add_equity(self, ts: int, equity: float, unrealized: float, funding: float, s_signal: float) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO equity_curve (ts, equity, unrealized, funding, s_signal) "
                "VALUES (?,?,?,?,?)",
                (ts, equity, unrealized, funding, s_signal),
            )
            self._conn.commit()

    # ---------------- meta ----------------

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)", (key, value)
            )
            self._conn.commit()

    def get_meta(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default
