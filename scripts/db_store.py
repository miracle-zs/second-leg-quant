#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Unified SQLite Persistence Layer (WAL + BEGIN IMMEDIATE)
========================================================
Centralizes schema DDL and transactional read/write primitives for:
1. Account analytics snapshots, income ledger, trade fills, equity observations, and recording state.
2. Candidate pool snapshots and 7-day sub-30m symbol history.
3. Daemon open positions, closed position history, and resonance state.

All JSON payloads forbid NaN/Infinity (`allow_nan=False`), and all timestamps written by
this module use explicit ISO-8601 offsets (`+08:00` Beijing time or UTC `Z`).
"""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator, Mapping, Optional, Sequence

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from config import (  # noqa: E402
    BEIJING_TZ,
    clean_symbol,
    normalize_position_side,
    open_sqlite_connection,
    position_storage_key,
)

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS account_snapshot (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        payload TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS income_ledger (
        income_type TEXT NOT NULL,
        transaction_id TEXT NOT NULL,
        timestamp INTEGER NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (income_type, transaction_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_income_ledger_ts
        ON income_ledger (timestamp)
    """,
    """
    CREATE TABLE IF NOT EXISTS trade_fills (
        symbol TEXT NOT NULL,
        trade_id TEXT NOT NULL,
        timestamp INTEGER NOT NULL,
        payload TEXT NOT NULL,
        PRIMARY KEY (symbol, trade_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_trade_fills_ts
        ON trade_fills (timestamp)
    """,
    """
    CREATE TABLE IF NOT EXISTS equity_observations (
        timestamp INTEGER PRIMARY KEY,
        payload TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS account_recording (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        payload TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS candidate_snapshot (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        updated_at TEXT NOT NULL,
        payload TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sub30m_history (
        symbol TEXT PRIMARY KEY,
        payload TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS open_positions (
        symbol TEXT PRIMARY KEY,
        payload TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS position_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol TEXT NOT NULL,
        closed_at TEXT NOT NULL,
        payload TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_position_history_symbol_closed
        ON position_history (symbol, closed_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS resonance_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        payload TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS signal_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol TEXT NOT NULL,
        direction TEXT NOT NULL,
        signal_type TEXT NOT NULL,
        price REAL NOT NULL,
        timestamp INTEGER NOT NULL,
        triggered_at TEXT NOT NULL,
        payload TEXT NOT NULL,
        UNIQUE(symbol, signal_type, direction, timestamp)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_signal_events_symbol_ts
        ON signal_events (symbol, timestamp)
    """,
    """
    CREATE TABLE IF NOT EXISTS daily_reviews (
        review_date TEXT PRIMARY KEY,
        total_score INTEGER NOT NULL,
        grade TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        payload TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS analytics_cache (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        payload TEXT NOT NULL
    )
    """,
)


def now_beijing_iso(ts_sec: Optional[float] = None) -> str:
    """Format a timestamp (or current time) as explicit ISO-8601 Beijing time (+08:00)."""
    dt = (
        datetime.fromtimestamp(ts_sec, tz=BEIJING_TZ)
        if ts_sec is not None
        else datetime.now(BEIJING_TZ)
    )
    return dt.isoformat(timespec="seconds")


def normalize_beijing_iso(raw: Optional[str] = None) -> str:
    """
    Normalize a timestamp string to explicit ISO-8601 (+08:00 or UTC Z).
    Naive ISO/datetime strings are interpreted as Beijing time (+08:00).
    Raises ValueError on empty or malformed strings.
    """
    if raw is None:
        return now_beijing_iso()
    text = raw.strip()
    if not text:
        raise ValueError("Timestamp string cannot be empty")
    if text.endswith("Z"):
        datetime.fromisoformat(text[:-1] + "+00:00")
        return text
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=BEIJING_TZ).isoformat(timespec="seconds")
    return dt.isoformat(timespec="seconds")


def _dumps_json(data: object) -> str:
    """Serialize JSON strictly with UTF-8 preservation, compact separators, and allow_nan=False."""
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _loads_dict(raw_json: str, *, context: str) -> dict[str, object]:
    """Parse a JSON object string, raising ValueError if the decoded value is not a dict."""
    parsed = json.loads(raw_json)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object in {context}, got {type(parsed).__name__}")
    return parsed


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


_SCHEMA_VERSION = 4


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create all managed SQLite tables and indexes if they do not exist."""
    row = conn.execute("PRAGMA user_version").fetchone()
    if row is not None and int(row[0]) >= _SCHEMA_VERSION:
        return
    for stmt in _SCHEMA_STATEMENTS:
        conn.execute(stmt)
    conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")


@contextmanager
def transaction(database: Path, *, ensure: bool = True) -> Iterator[sqlite3.Connection]:
    """
    Open a WAL SQLite connection and execute an atomic BEGIN IMMEDIATE write transaction.
    Guarantees multi-process concurrency safety without read-to-write lock upgrade deadlocks.
    """
    with closing(open_sqlite_connection(database, readonly=False)) as conn:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        try:
            if ensure:
                ensure_schema(conn)
            yield conn
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        else:
            if conn.in_transaction:
                conn.execute("COMMIT")


@contextmanager
def _read_conn(
    database: Path,
    conn: Optional[sqlite3.Connection],
) -> Iterator[Optional[sqlite3.Connection]]:
    """Yield caller connection or open a temporary readonly connection if database exists."""
    if conn is not None:
        yield conn
        return
    target = Path(database)
    if not target.exists():
        yield None
        return
    with closing(open_sqlite_connection(target, readonly=True)) as ro_conn:
        yield ro_conn


def _sync_kv_table(
    conn: sqlite3.Connection,
    table: str,
    key_col: str,
    desired: Mapping[object, str],
) -> None:
    """Sync a `(key_col, payload)` table to `desired`, deleting stale rows and upserting changed ones."""
    existing = dict(conn.execute(f"SELECT {key_col}, payload FROM {table}").fetchall())
    stale = [(k,) for k in existing if k not in desired]
    if stale:
        conn.executemany(f"DELETE FROM {table} WHERE {key_col} = ?", stale)
    changed = [(k, v) for k, v in desired.items() if existing.get(k) != v]
    if changed:
        conn.executemany(
            f"INSERT INTO {table} ({key_col}, payload) VALUES (?, ?) "
            f"ON CONFLICT({key_col}) DO UPDATE SET payload = excluded.payload",
            changed,
        )


@contextmanager
def _write_conn(
    database: Path,
    conn: Optional[sqlite3.Connection],
) -> Iterator[sqlite3.Connection]:
    """Yield caller connection or open a BEGIN IMMEDIATE transaction."""
    if conn is not None:
        ensure_schema(conn)
        yield conn
        return
    with transaction(database) as tx_conn:
        yield tx_conn


# ------------------------------------------------------------------------------
# a) Account analytics persistence
# ------------------------------------------------------------------------------


_SNAPSHOT_EQUITY_INTERNAL_KEYS = frozenset({
    "bucket_samples",
    "raw_equity",
    "peak_adjusted_equity",
    "peak_capital_base",
    "bucket_max_dd_usd",
    "bucket_max_dd_pct",
})
_SNAPSHOT_MAX_EQUITY_POINTS = 500


def slim_equity_curve_for_snapshot(
    equity_curve: Sequence[Mapping[str, object]],
    *,
    max_points: int = _SNAPSHOT_MAX_EQUITY_POINTS,
) -> list[dict[str, object]]:
    """Strip internal compaction fields and downsample >max_points while preserving extrema and transfer steps."""
    n = len(equity_curve)
    if n == 0:
        return []

    def _strip(pt: Mapping[str, object]) -> dict[str, object]:
        return {k: v for k, v in pt.items() if k not in _SNAPSHOT_EQUITY_INTERNAL_KEYS}

    if n <= max_points:
        return [_strip(pt) for pt in equity_curve]

    keep: set[int] = {0, n - 1}
    max_eq_idx = 0
    min_eq_idx = 0
    max_dd_idx = 0
    max_eq_val = float("-inf")
    min_eq_val = float("inf")
    max_dd_val = float("-inf")
    prev_net_inv = equity_curve[0].get("net_invested")

    for i, pt in enumerate(equity_curve):
        raw_eq = pt.get("equity")
        if raw_eq is not None:
            eq_f = float(raw_eq)  # type: ignore[arg-type]
            if eq_f > max_eq_val:
                max_eq_val = eq_f
                max_eq_idx = i
            if eq_f < min_eq_val:
                min_eq_val = eq_f
                min_eq_idx = i
        raw_dd = pt.get("drawdown_pct")
        if raw_dd is not None:
            dd_f = float(raw_dd)  # type: ignore[arg-type]
            if dd_f > max_dd_val:
                max_dd_val = dd_f
                max_dd_idx = i
        cur_net_inv = pt.get("net_invested")
        if i > 0 and cur_net_inv != prev_net_inv:
            keep.add(i - 1)
            keep.add(i)
            prev_net_inv = cur_net_inv

    keep.add(max_eq_idx)
    keep.add(min_eq_idx)
    keep.add(max_dd_idx)

    budget = max(2, max_points)
    if len(keep) < budget:
        step = (n - 1) / (budget - 1)
        for j in range(1, budget - 1):
            idx = min(n - 2, max(1, round(j * step)))
            keep.add(idx)
            if len(keep) >= budget:
                break

    return [_strip(equity_curve[i]) for i in sorted(keep)]


def publish_report(
    database: Path,
    report: Mapping[str, object],
    income: Sequence[Mapping[str, object]] = (),
    fills: Sequence[Mapping[str, object]] = (),
    *,
    incremental_equity_point: Optional[Mapping[str, object]] = None,
    replaced_equity_timestamp: Optional[int] = None,
    analytics_cache_payload: Optional[Mapping[str, object]] = None,
) -> None:
    """Persist the latest complete account report, ledger events, fills, and equity observations."""
    snapshot_report: Mapping[str, object] = report
    raw_eq_curve = report.get("equity_curve")
    if (
        isinstance(raw_eq_curve, Sequence)
        and not isinstance(raw_eq_curve, (str, bytes))
        and len(raw_eq_curve) > _SNAPSHOT_MAX_EQUITY_POINTS
    ):
        slim_copy = dict(report)
        slim_copy["equity_curve"] = slim_equity_curve_for_snapshot(raw_eq_curve)
        snapshot_report = slim_copy

    payload = _dumps_json(snapshot_report)
    with transaction(database) as conn:
        recording = report.get("recording")
        if recording is not None:
            if not isinstance(recording, Mapping):
                raise ValueError(f"report['recording'] must be a mapping, got {type(recording).__name__}")
            conn.execute(
                """
                INSERT INTO account_recording (id, payload) VALUES (1, ?)
                ON CONFLICT(id) DO UPDATE SET payload = excluded.payload
                """,
                (_dumps_json(recording),),
            )
            if incremental_equity_point is not None:
                new_ts = int(incremental_equity_point["timestamp"])  # type: ignore[arg-type]
                if replaced_equity_timestamp is not None and int(replaced_equity_timestamp) != new_ts:
                    conn.execute(
                        "DELETE FROM equity_observations WHERE timestamp = ?",
                        (int(replaced_equity_timestamp),),
                    )
                conn.execute(
                    """
                    INSERT INTO equity_observations (timestamp, payload) VALUES (?, ?)
                    ON CONFLICT(timestamp) DO UPDATE SET payload = excluded.payload
                    """,
                    (new_ts, _dumps_json(incremental_equity_point)),
                )
            else:
                equity_curve = report["equity_curve"]
                if not isinstance(equity_curve, Sequence) or isinstance(equity_curve, (str, bytes)):
                    raise ValueError(f"report['equity_curve'] must be a sequence, got {type(equity_curve).__name__}")
                desired_points: dict[int, str] = {}
                for point in equity_curve:
                    if not isinstance(point, Mapping):
                        raise ValueError(f"equity_curve entry must be a mapping, got {type(point).__name__}")
                    desired_points[int(point["timestamp"])] = _dumps_json(point)
                _sync_kv_table(conn, "equity_observations", "timestamp", desired_points)

        if income:
            conn.executemany(
                "INSERT OR IGNORE INTO income_ledger (income_type, transaction_id, timestamp, payload) "
                "VALUES (?, ?, ?, ?)",
                [
                    (
                        str(item["incomeType"]),
                        str(item["tranId"]),
                        int(item["time"]),
                        _dumps_json(item),
                    )
                    for item in income
                ],
            )

        if fills:
            conn.executemany(
                "INSERT OR IGNORE INTO trade_fills (symbol, trade_id, timestamp, payload) "
                "VALUES (?, ?, ?, ?)",
                [
                    (
                        str(item["symbol"]),
                        str(item["id"]),
                        int(item["time"]),
                        _dumps_json(item),
                    )
                    for item in fills
                ],
            )

        if analytics_cache_payload is not None:
            conn.execute(
                """
                INSERT INTO analytics_cache (id, payload) VALUES (1, ?)
                ON CONFLICT(id) DO UPDATE SET payload = excluded.payload
                """,
                (_dumps_json(analytics_cache_payload),),
            )

        conn.execute(
            """
            INSERT INTO account_snapshot (id, payload) VALUES (1, ?)
            ON CONFLICT(id) DO UPDATE SET payload = excluded.payload
            """,
            (payload,),
        )


def load_analytics_cache(
    database: Path,
    *,
    conn: Optional[sqlite3.Connection] = None,
) -> Optional[dict[str, object]]:
    """Load persisted O(1) incremental analytics cache state if available."""
    with _read_conn(database, conn) as r_conn:
        if r_conn is None or not _table_exists(r_conn, "analytics_cache"):
            return None
        row = r_conn.execute("SELECT payload FROM analytics_cache WHERE id = 1").fetchone()
    if row is None:
        return None
    return _loads_dict(row[0], context="analytics_cache")


def has_unseen_income_or_fills(
    database: Path,
    income: Sequence[Mapping[str, object]],
    fills: Sequence[Mapping[str, object]],
    *,
    start_ms: Optional[int] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> tuple[bool, int, int, int]:
    """
    Fast indexed check whether `income` or `fills` contains any record not yet persisted.
    Returns `(has_unseen, income_count, fills_count, position_history_count)`.
    """
    with _read_conn(database, conn) as r_conn:
        if r_conn is None:
            return True, 0, 0, 0
        existing_tables = {
            row[0]
            for row in r_conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name IN ('income_ledger', 'trade_fills', 'position_history')"
            ).fetchall()
        }
        if start_ms is not None:
            inc_count = (
                int(r_conn.execute("SELECT COUNT(*) FROM income_ledger WHERE timestamp >= ?", (int(start_ms),)).fetchone()[0])
                if "income_ledger" in existing_tables
                else 0
            )
            fills_count = (
                int(r_conn.execute("SELECT COUNT(*) FROM trade_fills WHERE timestamp >= ?", (int(start_ms),)).fetchone()[0])
                if "trade_fills" in existing_tables
                else 0
            )
        else:
            inc_count = (
                int(r_conn.execute("SELECT COUNT(*) FROM income_ledger").fetchone()[0])
                if "income_ledger" in existing_tables
                else 0
            )
            fills_count = (
                int(r_conn.execute("SELECT COUNT(*) FROM trade_fills").fetchone()[0])
                if "trade_fills" in existing_tables
                else 0
            )
        pos_hist_count = (
            int(r_conn.execute("SELECT COUNT(*) FROM position_history").fetchone()[0])
            if "position_history" in existing_tables
            else 0
        )
        if income:
            if "income_ledger" not in existing_tables:
                return True, inc_count, fills_count, pos_hist_count
            for item in income:
                row = r_conn.execute(
                    "SELECT 1 FROM income_ledger WHERE income_type = ? AND transaction_id = ?",
                    (str(item["incomeType"]), str(item["tranId"])),
                ).fetchone()
                if row is None:
                    return True, inc_count, fills_count, pos_hist_count
        if fills:
            if "trade_fills" not in existing_tables:
                return True, inc_count, fills_count, pos_hist_count
            for item in fills:
                row = r_conn.execute(
                    "SELECT 1 FROM trade_fills WHERE symbol = ? AND trade_id = ?",
                    (str(item["symbol"]), str(item["id"])),
                ).fetchone()
                if row is None:
                    return True, inc_count, fills_count, pos_hist_count
    return False, inc_count, fills_count, pos_hist_count


def load_raw_report(
    database: Path,
    *,
    conn: Optional[sqlite3.Connection] = None,
) -> Optional[str]:
    """Load the raw JSON payload string for the latest persisted account report if available."""
    with _read_conn(database, conn) as r_conn:
        if r_conn is None or not _table_exists(r_conn, "account_snapshot"):
            return None
        row = r_conn.execute("SELECT payload FROM account_snapshot WHERE id = 1").fetchone()
    if row is None:
        return None
    return str(row[0])


def load_recording(
    database: Path,
    *,
    conn: Optional[sqlite3.Connection] = None,
) -> Optional[dict[str, object]]:
    """Load persisted account recording metadata from `account_recording` if available."""
    with _read_conn(database, conn) as r_conn:
        if r_conn is None or not _table_exists(r_conn, "account_recording"):
            return None
        row = r_conn.execute("SELECT payload FROM account_recording WHERE id = 1").fetchone()
    if row is None:
        return None
    return _loads_dict(row[0], context="account_recording")


def load_ledger_bundle(
    database: Path,
    *,
    start_ms: Optional[int] = None,
) -> dict[str, object]:
    """
    Load persisted account recording metadata, income ledger, trade fills, and equity observations.
    When `start_ms` is provided, filters ledger, fill, and observation rows by `timestamp >= start_ms`.
    """
    bundle: dict[str, object] = {
        "recording": None,
        "income": [],
        "fills": [],
        "observations": [],
    }
    with _read_conn(database, None) as conn:
        if conn is None:
            return bundle
        existing_tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name IN ('account_recording', 'income_ledger', 'trade_fills', 'equity_observations')"
            ).fetchall()
        }
        if "account_recording" in existing_tables:
            rec_row = conn.execute("SELECT payload FROM account_recording WHERE id = 1").fetchone()
            if rec_row is not None:
                bundle["recording"] = _loads_dict(rec_row[0], context="account_recording")

        for bundle_key, table_name in (
            ("income", "income_ledger"),
            ("fills", "trade_fills"),
            ("observations", "equity_observations"),
        ):
            if table_name not in existing_tables:
                continue
            if start_ms is None:
                rows = conn.execute(f"SELECT payload FROM {table_name} ORDER BY timestamp").fetchall()
            else:
                rows = conn.execute(
                    f"SELECT payload FROM {table_name} WHERE timestamp >= ? ORDER BY timestamp",
                    (int(start_ms),),
                ).fetchall()
            bundle[bundle_key] = [_loads_dict(r[0], context=table_name) for r in rows]

    return bundle


# ------------------------------------------------------------------------------
# b) Candidate pool & sub-30m history persistence
# ------------------------------------------------------------------------------


def publish_candidates(
    database: Path,
    candidates: Sequence[Mapping[str, object]],
    updated_at: Optional[str] = None,
) -> None:
    """Persist the candidate pool snapshot with an explicit ISO-8601 timestamp."""
    normalized_updated_at = normalize_beijing_iso(updated_at)
    payload = _dumps_json(list(candidates))
    with transaction(database) as conn:
        conn.execute(
            """
            INSERT INTO candidate_snapshot (id, updated_at, payload)
            VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                updated_at = excluded.updated_at,
                payload = excluded.payload
            """,
            (normalized_updated_at, payload),
        )


def load_candidates(
    database: Path,
    *,
    conn: Optional[sqlite3.Connection] = None,
) -> Optional[tuple[str, str]]:
    """Return `(updated_at, payload_json)` for the latest candidate snapshot if available."""
    with _read_conn(database, conn) as r_conn:
        if r_conn is None or not _table_exists(r_conn, "candidate_snapshot"):
            return None
        row = r_conn.execute("SELECT updated_at, payload FROM candidate_snapshot WHERE id = 1").fetchone()
    if row is None:
        return None
    return str(row[0]), str(row[1])


def load_candidate_version(
    database: Path,
    *,
    conn: Optional[sqlite3.Connection] = None,
) -> Optional[str]:
    """Return `updated_at` version marker for the latest candidate snapshot if available."""
    with _read_conn(database, conn) as r_conn:
        if r_conn is None or not _table_exists(r_conn, "candidate_snapshot"):
            return None
        row = r_conn.execute("SELECT updated_at FROM candidate_snapshot WHERE id = 1").fetchone()
    return str(row[0]) if row is not None else None


def load_sub30m_history(
    database: Path,
    *,
    conn: Optional[sqlite3.Connection] = None,
) -> dict[str, dict[str, object]]:
    """Load persisted 7-day sub-$30M market cap tracking history keyed by symbol."""
    with _read_conn(database, conn) as r_conn:
        if r_conn is None or not _table_exists(r_conn, "sub30m_history"):
            return {}
        rows = r_conn.execute("SELECT symbol, payload FROM sub30m_history").fetchall()
    return {
        str(sym): _loads_dict(payload_json, context=f"sub30m_history[{sym}]")
        for sym, payload_json in rows
    }


def save_sub30m_history(
    database: Path,
    history: Mapping[str, Mapping[str, object]],
    *,
    conn: Optional[sqlite3.Connection] = None,
) -> None:
    """Replace persisted sub-$30M history rows atomically inside a BEGIN IMMEDIATE transaction."""
    desired: dict[str, str] = {}
    for raw_sym, entry in history.items():
        sym = clean_symbol(str(raw_sym))
        if not sym:
            raise ValueError(f"Empty symbol in sub30m_history: {raw_sym!r}")
        if sym in desired:
            raise ValueError(f"Duplicate normalized symbol in sub30m_history: {sym}")
        desired[sym] = _dumps_json(dict(entry))

    with _write_conn(database, conn) as w_conn:
        _sync_kv_table(w_conn, "sub30m_history", "symbol", desired)


# ------------------------------------------------------------------------------
# c) Daemon open positions, position history, and resonance state
# ------------------------------------------------------------------------------


def load_open_positions(
    database: Path,
    *,
    conn: Optional[sqlite3.Connection] = None,
) -> list[dict[str, object]]:
    """Load currently open daemon positions without touching closed history."""
    with _read_conn(database, conn) as r_conn:
        if r_conn is None or not _table_exists(r_conn, "open_positions"):
            return []
        rows = r_conn.execute("SELECT symbol, payload FROM open_positions ORDER BY rowid").fetchall()
    positions: list[dict[str, object]] = []
    for key_sym, payload_json in rows:
        record = _loads_dict(payload_json, context=f"open_positions[{key_sym}]")
        raw_sym = record.get("symbol") or str(key_sym).split(":")[0]
        record["symbol"] = clean_symbol(str(raw_sym))
        raw_side = record.get("side")
        if raw_side is None and ":" in str(key_sym):
            raw_side = str(key_sym).split(":", 1)[1]
        record["side"] = normalize_position_side(
            str(raw_side) if raw_side is not None else None
        )
        positions.append(record)
    return positions


def save_open_positions(
    database: Path,
    positions: Sequence[Mapping[str, object]],
    *,
    conn: Optional[sqlite3.Connection] = None,
) -> None:
    """
    Persist the full set of currently open positions cleanly (diffing against `open_positions`),
    keyed by `(symbol, side)` (`SYMBOL:LONG` / `SYMBOL:SHORT`) without rewriting `position_history`.
    """
    desired: dict[str, str] = {}
    for pos in positions:
        sym = clean_symbol(str(pos["symbol"]))
        if not sym:
            raise ValueError(f"Position missing valid symbol: {pos!r}")
        raw_side = pos.get("side")
        side = normalize_position_side(str(raw_side) if raw_side is not None else None)
        storage_key = position_storage_key(sym, side)
        if storage_key in desired:
            raise ValueError(f"Duplicate open position key: {storage_key}")
        record = dict(pos)
        record["symbol"] = sym
        record["side"] = side
        desired[storage_key] = _dumps_json(record)

    with _write_conn(database, conn) as w_conn:
        _sync_kv_table(w_conn, "open_positions", "symbol", desired)


def load_position_history(
    database: Path,
    *,
    symbol: Optional[str] = None,
    limit: Optional[int] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> list[dict[str, object]]:
    """Load closed position history ordered chronologically (oldest first; when limited, latest N)."""
    if limit is not None and int(limit) <= 0:
        return []
    with _read_conn(database, conn) as r_conn:
        if r_conn is None or not _table_exists(r_conn, "position_history"):
            return []
        where_clause = ""
        params: list[object] = []
        if symbol is not None:
            sym = clean_symbol(symbol)
            where_clause = " WHERE symbol = ?"
            params.append(sym)
        if limit is not None:
            query = (
                "SELECT payload FROM ("
                f"SELECT id, payload FROM position_history{where_clause} ORDER BY id DESC LIMIT ?"
                ") ORDER BY id ASC"
            )
            params.append(int(limit))
        else:
            query = f"SELECT payload FROM position_history{where_clause} ORDER BY id ASC"
        rows = r_conn.execute(query, params).fetchall()
    return [_loads_dict(row[0], context="position_history") for row in rows]


def append_position_history(
    database: Path,
    position: Mapping[str, object],
    *,
    conn: Optional[sqlite3.Connection] = None,
) -> None:
    """Append a closed position record to `position_history` with explicit ISO-8601 `closed_at`."""
    sym = clean_symbol(str(position["symbol"]))
    if not sym:
        raise ValueError(f"Closed position missing valid symbol: {position!r}")
    raw_closed_at = position.get("closed_at")
    closed_at = normalize_beijing_iso(str(raw_closed_at) if raw_closed_at is not None else None)
    record = dict(position)
    record["symbol"] = sym
    record["closed_at"] = closed_at
    payload = _dumps_json(record)
    with _write_conn(database, conn) as w_conn:
        w_conn.execute(
            "INSERT INTO position_history (symbol, closed_at, payload) VALUES (?, ?, ?)",
            (sym, closed_at, payload),
        )


def default_resonance_state() -> dict[str, object]:
    """Return a fresh default resonance/regime state structure."""
    return {
        "version": 3,
        "initialized": False,
        "five_tf_initialized": False,
        "last_updated": "",
        "active_resonance_symbols": [],
        "last_regimes": {},
        "five_tf_resonance_state": {},
        "five_tf_snapshots": {},
        "notified_breakout_keys": [],
        "notified_breakout_times": {},
        "history": {},
    }


def parse_resonance_state(raw_payload: str) -> dict[str, object]:
    """Parse serialized resonance_state JSON and populate default fields."""
    loaded = _loads_dict(raw_payload, context="resonance_state")
    for key, default_val in default_resonance_state().items():
        loaded.setdefault(key, default_val)
    return loaded


def load_resonance_state(
    database: Path,
    *,
    conn: Optional[sqlite3.Connection] = None,
) -> dict[str, object]:
    """Load persisted resonance state from SQLite or return defaults if not initialized."""
    with _read_conn(database, conn) as r_conn:
        if r_conn is None or not _table_exists(r_conn, "resonance_state"):
            return default_resonance_state()
        row = r_conn.execute("SELECT payload FROM resonance_state WHERE id = 1").fetchone()
    if row is None:
        return default_resonance_state()

    return parse_resonance_state(row[0])


def save_resonance_state(
    database: Path,
    state: Mapping[str, object],
    *,
    conn: Optional[sqlite3.Connection] = None,
) -> dict[str, object]:
    """Persist resonance state atomically with an explicit ISO-8601 `last_updated` timestamp."""
    record = dict(state)
    record["last_updated"] = now_beijing_iso()
    payload = _dumps_json(record)
    with _write_conn(database, conn) as w_conn:
        w_conn.execute(
            """
            INSERT INTO resonance_state (id, payload) VALUES (1, ?)
            ON CONFLICT(id) DO UPDATE SET payload = excluded.payload
            """,
            (payload,),
        )
    return record


# ------------------------------------------------------------------------------
# d) Entry signal history (5-TF resonance & 15m trendline breakouts)
# ------------------------------------------------------------------------------


def record_signal_events(
    database: Path,
    events: Sequence[Mapping[str, object]],
    *,
    conn: Optional[sqlite3.Connection] = None,
) -> int:
    """Append deduplicated LONG/SHORT entry signals to `signal_events` and return inserted count."""
    if not events:
        return 0
    rows: list[tuple[str, str, str, float, int, str, str]] = []
    for ev in events:
        sym = clean_symbol(str(ev["symbol"]))
        if not sym:
            raise ValueError(f"Signal event missing valid symbol: {ev!r}")
        direction = normalize_position_side(str(ev["direction"]))
        sig_type = str(ev["signal_type"]).strip().upper()
        if not sig_type:
            raise ValueError(f"Signal event missing signal_type: {ev!r}")
        price = float(ev["price"])
        if not (price > 0) or price != price or price == float("inf"):
            raise ValueError(f"Signal event invalid price: {ev!r}")
        ts = int(ev["timestamp"])
        if ts <= 0:
            raise ValueError(f"Signal event invalid timestamp: {ev!r}")
        raw_triggered = ev.get("triggered_at")
        triggered_at = (
            normalize_beijing_iso(str(raw_triggered))
            if raw_triggered
            else datetime.fromtimestamp(ts, tz=BEIJING_TZ).isoformat(timespec="seconds")
        )
        meta = ev.get("meta")
        if meta is not None and not isinstance(meta, Mapping):
            raise ValueError(f"Signal event meta must be mapping or None: {ev!r}")
        payload = _dumps_json(dict(meta) if meta is not None else {})
        rows.append((sym, direction, sig_type, price, ts, triggered_at, payload))

    with _write_conn(database, conn) as w_conn:
        before = w_conn.total_changes
        w_conn.executemany(
            """
            INSERT OR IGNORE INTO signal_events
                (symbol, direction, signal_type, price, timestamp, triggered_at, payload)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        return w_conn.total_changes - before


def load_signal_events(
    database: Path,
    *,
    symbol: Optional[str] = None,
    since_ts: Optional[int] = None,
    limit: Optional[int] = 500,
    conn: Optional[sqlite3.Connection] = None,
) -> list[dict[str, object]]:
    """Load chronological entry signal events (oldest first; when limited, latest N)."""
    if limit is not None and int(limit) <= 0:
        return []
    with _read_conn(database, conn) as r_conn:
        if r_conn is None or not _table_exists(r_conn, "signal_events"):
            return []
        clauses: list[str] = []
        params: list[object] = []
        if symbol is not None:
            clauses.append("symbol = ?")
            params.append(clean_symbol(symbol))
        if since_ts is not None:
            clauses.append("timestamp >= ?")
            params.append(int(since_ts))
        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        if limit is not None:
            query = (
                "SELECT symbol, direction, signal_type, price, timestamp, triggered_at, payload FROM ("
                f"SELECT id, symbol, direction, signal_type, price, timestamp, triggered_at, payload "
                f"FROM signal_events{where_sql} ORDER BY timestamp DESC, id DESC LIMIT ?"
                ") ORDER BY timestamp ASC, id ASC"
            )
            params.append(int(limit))
        else:
            query = (
                "SELECT symbol, direction, signal_type, price, timestamp, triggered_at, payload "
                f"FROM signal_events{where_sql} ORDER BY timestamp ASC, id ASC"
            )
        rows = r_conn.execute(query, params).fetchall()

    results: list[dict[str, object]] = []
    for sym, direction, sig_type, price, ts, triggered_at, payload_json in rows:
        meta = _loads_dict(payload_json, context=f"signal_events[{sym}@{ts}]")
        results.append({
            "symbol": str(sym),
            "direction": str(direction),
            "signal_type": str(sig_type),
            "price": float(price),
            "timestamp": int(ts),
            "triggered_at": str(triggered_at),
            "meta": meta,
        })
    return results


REVIEW_SCORE_LIMITS: dict[str, int] = {
    "entry_signal": 30,
    "risk_discipline": 30,
    "atr_management": 20,
    "position_sizing": 20,
}


def compute_review_grade(total_score: int) -> str:
    """Map 0-100 review score to S/A/B/C/D letter grade."""
    if total_score >= 90:
        return "S"
    if total_score >= 80:
        return "A"
    if total_score >= 70:
        return "B"
    if total_score >= 60:
        return "C"
    return "D"


def _normalize_review_date(raw_date: object) -> str:
    if not isinstance(raw_date, str):
        raise ValueError(f"review_date must be YYYY-MM-DD string, got {type(raw_date).__name__}")
    text = raw_date.strip()
    if len(text) != 10:
        raise ValueError(f"review_date must be YYYY-MM-DD, got {raw_date!r}")
    datetime.strptime(text, "%Y-%m-%d")
    return text


def _normalize_review_payload(review: Mapping[str, object], *, existing_created_at: Optional[str] = None) -> dict[str, object]:
    review_date = _normalize_review_date(review["review_date"])
    raw_scores = review["scores"]
    if not isinstance(raw_scores, Mapping):
        raise ValueError("review.scores must be a mapping")

    normalized_scores: dict[str, dict[str, object]] = {}
    total_score = 0
    for dim, max_score in REVIEW_SCORE_LIMITS.items():
        dim_entry = raw_scores[dim]
        if not isinstance(dim_entry, Mapping):
            raise ValueError(f"review.scores[{dim}] must be a mapping")
        raw_val = dim_entry["score"]
        if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
            raise ValueError(f"review.scores[{dim}].score must be numeric, got {raw_val!r}")
        score_int = int(round(float(raw_val)))
        if score_int < 0 or score_int > max_score:
            raise ValueError(f"review.scores[{dim}].score={score_int} out of [0, {max_score}]")
        note = str(dim_entry.get("note") or "").strip()
        label = str(dim_entry.get("label") or "").strip()
        normalized_scores[dim] = {
            "label": label or dim,
            "score": score_int,
            "max": max_score,
            "note": note,
        }
        total_score += score_int

    summary = str(review["summary"]).strip()
    if not summary:
        raise ValueError("review.summary cannot be empty")

    highlights = [str(item).strip() for item in (review.get("highlights") or []) if str(item).strip()]
    mistakes = [str(item).strip() for item in (review.get("mistakes") or []) if str(item).strip()]
    action_items = [str(item).strip() for item in (review.get("action_items") or []) if str(item).strip()]

    raw_trade_notes = review.get("trade_notes") or []
    if not isinstance(raw_trade_notes, list):
        raise ValueError("review.trade_notes must be a list")
    trade_notes: list[dict[str, object]] = []
    for item in raw_trade_notes:
        if not isinstance(item, Mapping):
            raise ValueError("Each trade_note must be a mapping")
        sym = clean_symbol(str(item["symbol"]))
        side = normalize_position_side(str(item["side"]))
        net_pnl_raw = item.get("net_pnl")
        net_pnl = float(net_pnl_raw) if net_pnl_raw is not None else None
        pnl_pct_raw = item.get("pnl_pct")
        pnl_pct = float(pnl_pct_raw) if pnl_pct_raw is not None else None
        verdict = str(item.get("verdict") or "NEUTRAL").strip().upper()
        if verdict not in ("GOOD", "WARN", "BAD", "NEUTRAL"):
            raise ValueError(f"Invalid trade_note verdict: {verdict!r}")
        trade_notes.append({
            "order_no": str(item.get("order_no") or "").strip(),
            "symbol": sym,
            "side": side,
            "entry_time": str(item.get("entry_time") or "").strip(),
            "closed_at": str(item.get("closed_at") or "").strip(),
            "entry_price": float(item["entry_price"]) if item.get("entry_price") is not None else None,
            "exit_price": float(item["exit_price"]) if item.get("exit_price") is not None else None,
            "net_pnl": net_pnl,
            "pnl_pct": pnl_pct,
            "tag": str(item.get("tag") or "").strip(),
            "verdict": verdict,
            "comment": str(item["comment"]).strip(),
        })

    raw_metrics = review.get("metrics") or {}
    if not isinstance(raw_metrics, Mapping):
        raise ValueError("review.metrics must be a mapping")

    updated_at = normalize_beijing_iso(str(review["updated_at"])) if review.get("updated_at") else now_beijing_iso()
    created_at = (
        normalize_beijing_iso(str(review["created_at"]))
        if review.get("created_at")
        else (existing_created_at or updated_at)
    )
    grade = compute_review_grade(total_score)

    return {
        "review_date": review_date,
        "total_score": total_score,
        "grade": grade,
        "scores": normalized_scores,
        "metrics": dict(raw_metrics),
        "summary": summary,
        "highlights": highlights,
        "mistakes": mistakes,
        "trade_notes": trade_notes,
        "action_items": action_items,
        "created_at": created_at,
        "updated_at": updated_at,
    }


def upsert_daily_review(
    database: Path,
    review: Mapping[str, object],
    *,
    conn: Optional[sqlite3.Connection] = None,
) -> dict[str, object]:
    """Validate and upsert a daily trading review record into `daily_reviews`."""
    review_date = _normalize_review_date(review["review_date"])
    with _write_conn(database, conn) as w_conn:
        existing_created: Optional[str] = None
        if _table_exists(w_conn, "daily_reviews"):
            existing_row = w_conn.execute(
                "SELECT payload FROM daily_reviews WHERE review_date = ?",
                (review_date,),
            ).fetchone()
            if existing_row is not None:
                prev_payload = _loads_dict(existing_row[0], context=f"daily_reviews[{review_date}]")
                raw_created = prev_payload.get("created_at")
                if isinstance(raw_created, str) and raw_created.strip():
                    existing_created = raw_created.strip()

        normalized = _normalize_review_payload(review, existing_created_at=existing_created)
        payload_json = _dumps_json(normalized)
        w_conn.execute(
            """
            INSERT INTO daily_reviews (review_date, total_score, grade, updated_at, payload)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(review_date) DO UPDATE SET
                total_score = excluded.total_score,
                grade = excluded.grade,
                updated_at = excluded.updated_at,
                payload = excluded.payload
            """,
            (
                normalized["review_date"],
                int(normalized["total_score"]),
                str(normalized["grade"]),
                str(normalized["updated_at"]),
                payload_json,
            ),
        )
    return normalized


def load_daily_reviews(
    database: Path,
    *,
    limit: Optional[int] = 60,
    conn: Optional[sqlite3.Connection] = None,
) -> list[dict[str, object]]:
    """Load stored daily trading reviews ordered newest-first."""
    if limit is not None and int(limit) <= 0:
        return []
    with _read_conn(database, conn) as r_conn:
        if r_conn is None or not _table_exists(r_conn, "daily_reviews"):
            return []
        if limit is not None:
            rows = r_conn.execute(
                "SELECT review_date, payload FROM daily_reviews ORDER BY review_date DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        else:
            rows = r_conn.execute(
                "SELECT review_date, payload FROM daily_reviews ORDER BY review_date DESC"
            ).fetchall()
    return [_loads_dict(payload_json, context=f"daily_reviews[{r_date}]") for r_date, payload_json in rows]


def load_daily_review(
    database: Path,
    review_date: str,
    *,
    conn: Optional[sqlite3.Connection] = None,
) -> Optional[dict[str, object]]:
    """Load a single daily trading review by YYYY-MM-DD date, or None if missing."""
    norm_date = _normalize_review_date(review_date)
    with _read_conn(database, conn) as r_conn:
        if r_conn is None or not _table_exists(r_conn, "daily_reviews"):
            return None
        row = r_conn.execute(
            "SELECT payload FROM daily_reviews WHERE review_date = ?",
            (norm_date,),
        ).fetchone()
    if row is None:
        return None
    return _loads_dict(row[0], context=f"daily_reviews[{norm_date}]")
