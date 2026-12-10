"""
SQLite banking infrastructure for MuleTrace (Feature A2 + A4 atomicity).

Provides logical per-bank database separation (bank_HDFC.db, bank_ICIC.db,
bank_PYTM.db, bank_SBIN.db) alongside a central privacy-reduced hub database
(hub.db). Separate SQLite files enforce logical separation in this
single-process hackathon prototype rather than production multi-host isolation.

Atomicity model:
- All participating databases use ``DELETE`` rollback-journal mode with
  ``PRAGMA synchronous = FULL``.
- Cross-database operations (bank + hub, or source bank + destination bank +
  hub) run on ONE file-backed SQLite connection using ``ATTACH DATABASE``,
  ``BEGIN IMMEDIATE``, and a single ``COMMIT``.
- This gives single-host rollback-journal atomicity across attached SQLite
  files; it is not distributed multi-host two-phase commit.

All financial columns use integer paise (1 INR = 100 paise).
"""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from mulenet.privacy import SUPPORTED_BANKS  # noqa: E402

DATA_DIR_ENV = "MULETRACE_DATA_DIR"
DEFAULT_DATA_DIR = ROOT / "data"
BANK_ORDER: tuple[str, ...] = tuple(sorted(SUPPORTED_BANKS))

# Process-local lock registry keyed by resolved data_dir to serialize
# multi-file ATTACH transactions cleanly across threads in DELETE journal mode.
_DIR_LOCKS_GUARD = threading.Lock()
_DIR_LOCKS: dict[str, threading.RLock] = {}


def _get_dir_lock(base_dir: Path) -> threading.RLock:
    key = str(base_dir.resolve())
    with _DIR_LOCKS_GUARD:
        lock = _DIR_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _DIR_LOCKS[key] = lock
        return lock


@dataclass(frozen=True)
class DatabasePaths:
    """Resolved SQLite file locations for a MuleTrace environment."""

    data_dir: Path
    banks_dir: Path
    hub_db: Path
    bank_dbs: dict[str, Path]


def resolve_db_paths(data_dir: str | Path | None = None) -> DatabasePaths:
    """Resolve configurable SQLite paths for the 4 bank DBs and hub DB."""
    if data_dir is not None:
        base = Path(data_dir)
    else:
        env_dir = os.environ.get(DATA_DIR_ENV)
        base = Path(env_dir) if env_dir else DEFAULT_DATA_DIR

    banks_dir = base / "banks"
    bank_dbs = {bank: banks_dir / f"bank_{bank}.db" for bank in BANK_ORDER}
    return DatabasePaths(
        data_dir=base,
        banks_dir=banks_dir,
        hub_db=base / "hub.db",
        bank_dbs=bank_dbs,
    )


def _configure_journal_and_sync(conn: sqlite3.Connection, schema: str = "main") -> None:
    """Ensure DELETE rollback-journal mode and FULL synchronous safety."""
    mode = conn.execute(f"PRAGMA {schema}.journal_mode;").fetchone()[0]
    if str(mode).lower() != "delete":
        conn.execute(f"PRAGMA {schema}.journal_mode = DELETE;")
    conn.execute(f"PRAGMA {schema}.synchronous = FULL;")


def get_connection(db_path: str | Path, timeout: float = 30.0) -> sqlite3.Connection:
    """
    Open a SQLite connection configured for explicit atomic transactions.

    Uses ``DELETE`` journal mode, ``synchronous = FULL``, and ``isolation_level=None``
    so multi-database ``ATTACH DATABASE`` commits share SQLite's multi-file
    rollback journal cleanly.
    """
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(path),
        timeout=timeout,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    _configure_journal_and_sync(conn, "main")
    return conn


def get_bank_connection(
    bank_id: str,
    data_dir: str | Path | None = None,
) -> sqlite3.Connection:
    """Open a connection to a single bank's isolated SQLite database."""
    if bank_id not in SUPPORTED_BANKS:
        raise ValueError(f"Unsupported bank_id '{bank_id}'.")
    paths = resolve_db_paths(data_dir)
    return get_connection(paths.bank_dbs[bank_id])


def get_hub_connection(data_dir: str | Path | None = None) -> sqlite3.Connection:
    """Open a connection to the central privacy-reduced hub SQLite database."""
    paths = resolve_db_paths(data_dir)
    return get_connection(paths.hub_db)


def begin_immediate_with_retry(conn: sqlite3.Connection, retries: int = 10) -> None:
    """Acquire ``BEGIN IMMEDIATE`` with bounded retry on transient busy state."""
    for attempt in range(retries):
        try:
            conn.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() and attempt < retries - 1:
                time.sleep(0.01 * (attempt + 1))
                continue
            raise


@contextmanager
def attached_transaction(
    primary_db_path: str | Path,
    attachments: dict[str, str | Path],
    *,
    data_dir: str | Path | None = None,
    timeout: float = 30.0,
) -> Iterator[sqlite3.Connection]:
    """
    Execute a multi-database operation inside ONE SQLite ``BEGIN IMMEDIATE``
    transaction and ONE ``COMMIT`` using ``ATTACH DATABASE``.

    All participating DBs run in ``DELETE`` journal mode with ``synchronous = FULL``.
    Rolls back automatically on any exception.
    """
    base_dir = Path(data_dir) if data_dir is not None else Path(primary_db_path).parent
    lock = _get_dir_lock(base_dir)
    with lock:
        conn = get_connection(primary_db_path, timeout=timeout)
        attached_aliases: list[str] = []
        try:
            for alias, db_path in attachments.items():
                if not alias.isidentifier():
                    raise ValueError(f"Invalid SQLite attachment alias '{alias}'.")
                resolved = Path(db_path)
                if resolved.resolve() == Path(primary_db_path).resolve():
                    raise ValueError(
                        f"Cannot attach primary database '{resolved}' again under alias '{alias}'."
                    )
                conn.execute(f"ATTACH DATABASE ? AS {alias}", (str(resolved),))
                attached_aliases.append(alias)
                _configure_journal_and_sync(conn, alias)

            begin_immediate_with_retry(conn)
            yield conn
            if conn.in_transaction:
                conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            for alias in reversed(attached_aliases):
                try:
                    conn.execute(f"DETACH DATABASE {alias}")
                except sqlite3.Error:
                    pass
            conn.close()


_BANK_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS accounts (
    account_id TEXT PRIMARY KEY,
    bank_id TEXT NOT NULL CHECK (bank_id IN ('HDFC', 'ICIC', 'PYTM', 'SBIN')),
    balance_paise INTEGER NOT NULL CHECK (balance_paise >= 0),
    reserved_paise INTEGER NOT NULL DEFAULT 0 CHECK (reserved_paise >= 0),
    restriction_status TEXT NOT NULL DEFAULT 'ACTIVE'
        CHECK (restriction_status IN (
            'ACTIVE',
            'VERIFY_CHALLENGE',
            'PENDING_ANALYST_AUTH',
            'RESTRICTED',
            'LIEN_ACTIVE'
        )),
    account_token TEXT UNIQUE NOT NULL,
    token_version TEXT NOT NULL DEFAULT 'v1',
    is_synthetic_balance INTEGER NOT NULL DEFAULT 1 CHECK (is_synthetic_balance IN (0, 1)),
    CHECK (reserved_paise <= balance_paise)
);

CREATE TABLE IF NOT EXISTS transactions (
    txn_id TEXT PRIMARY KEY,
    src_bank TEXT NOT NULL CHECK (src_bank IN ('HDFC', 'ICIC', 'PYTM', 'SBIN')),
    dst_bank TEXT NOT NULL CHECK (dst_bank IN ('HDFC', 'ICIC', 'PYTM', 'SBIN')),
    src_account TEXT NOT NULL,
    dst_account TEXT NOT NULL,
    amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
    currency TEXT NOT NULL CHECK (currency = 'INR'),
    channel TEXT NOT NULL,
    timestamp INTEGER NOT NULL CHECK (timestamp >= 0),
    status TEXT NOT NULL DEFAULT 'VALIDATED_PENDING_PROCESSING'
        CHECK (status IN (
            'HISTORICAL_SEED',
            'VALIDATED_PENDING_PROCESSING',
            'PENDING_REVIEW_HOLD',
            'HELD',
            'RELEASED',
            'CANCELLED',
            'BLOCKED',
            'SETTLED'
        )),
    hold_reason TEXT,
    hold_expires_ts INTEGER CHECK (hold_expires_ts IS NULL OR hold_expires_ts >= 0),
    settled_ts INTEGER CHECK (settled_ts IS NULL OR settled_ts >= 0)
);

CREATE TABLE IF NOT EXISTS seen_nonces (
    bank_id TEXT NOT NULL CHECK (bank_id IN ('HDFC', 'ICIC', 'PYTM', 'SBIN')),
    nonce TEXT NOT NULL,
    received_ts INTEGER NOT NULL CHECK (received_ts >= 0),
    expires_ts INTEGER NOT NULL CHECK (expires_ts >= received_ts),
    PRIMARY KEY (bank_id, nonce)
);

CREATE TABLE IF NOT EXISTS idempotency_records (
    bank_id TEXT NOT NULL CHECK (bank_id IN ('HDFC', 'ICIC', 'PYTM', 'SBIN')),
    idempotency_key TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    response_json TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    created_ts INTEGER NOT NULL CHECK (created_ts >= 0),
    PRIMARY KEY (bank_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_bank_accounts_token ON accounts(account_token);
CREATE INDEX IF NOT EXISTS idx_bank_tx_ts ON transactions(timestamp);
CREATE INDEX IF NOT EXISTS idx_bank_tx_src ON transactions(src_account, timestamp);
CREATE INDEX IF NOT EXISTS idx_bank_tx_dst ON transactions(dst_account, timestamp);
CREATE INDEX IF NOT EXISTS idx_bank_nonces_exp ON seen_nonces(expires_ts);
"""

_HUB_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS risk_signals (
    signal_id TEXT PRIMARY KEY,
    account_token TEXT NOT NULL,
    token_version TEXT NOT NULL,
    bank_id TEXT NOT NULL CHECK (bank_id IN ('HDFC', 'ICIC', 'PYTM', 'SBIN')),
    ts_bucket INTEGER NOT NULL CHECK (ts_bucket >= 0),
    risk_score REAL NOT NULL CHECK (risk_score >= 0.0 AND risk_score <= 1.0),
    velocity_band TEXT NOT NULL,
    typology_flags_json TEXT NOT NULL,
    amount_band_paise TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tokenized_edges (
    edge_id TEXT PRIMARY KEY,
    txn_id TEXT UNIQUE NOT NULL,
    src_token TEXT NOT NULL,
    dst_token TEXT NOT NULL,
    src_bank TEXT NOT NULL CHECK (src_bank IN ('HDFC', 'ICIC', 'PYTM', 'SBIN')),
    dst_bank TEXT NOT NULL CHECK (dst_bank IN ('HDFC', 'ICIC', 'PYTM', 'SBIN')),
    amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
    currency TEXT NOT NULL CHECK (currency = 'INR'),
    channel TEXT NOT NULL,
    timestamp INTEGER NOT NULL CHECK (timestamp >= 0),
    status TEXT NOT NULL DEFAULT 'VALIDATED_PENDING_PROCESSING'
        CHECK (status IN (
            'HISTORICAL_SEED',
            'VALIDATED_PENDING_PROCESSING',
            'PENDING_REVIEW_HOLD',
            'HELD',
            'RELEASED',
            'CANCELLED',
            'BLOCKED',
            'SETTLED'
        )),
    reservation_bank TEXT CHECK (
        reservation_bank IS NULL OR reservation_bank IN ('HDFC', 'ICIC', 'PYTM', 'SBIN')
    ),
    hold_expires_ts INTEGER CHECK (hold_expires_ts IS NULL OR hold_expires_ts >= 0),
    settled_ts INTEGER CHECK (settled_ts IS NULL OR settled_ts >= 0)
);

CREATE TABLE IF NOT EXISTS seen_nonces (
    bank_id TEXT NOT NULL CHECK (bank_id IN ('HDFC', 'ICIC', 'PYTM', 'SBIN')),
    nonce TEXT NOT NULL,
    received_ts INTEGER NOT NULL CHECK (received_ts >= 0),
    expires_ts INTEGER NOT NULL CHECK (expires_ts >= received_ts),
    PRIMARY KEY (bank_id, nonce)
);

CREATE INDEX IF NOT EXISTS idx_hub_signals_tok ON risk_signals(account_token, ts_bucket);
CREATE INDEX IF NOT EXISTS idx_hub_edges_src_ts ON tokenized_edges(src_token, timestamp);
CREATE INDEX IF NOT EXISTS idx_hub_edges_dst_ts ON tokenized_edges(dst_token, timestamp);
CREATE INDEX IF NOT EXISTS idx_hub_nonces_exp ON seen_nonces(expires_ts);
"""


def init_bank_schema(conn: sqlite3.Connection) -> None:
    """Create tables and indexes inside a bank SQLite database."""
    conn.executescript(_BANK_SCHEMA_SQL)


def init_hub_schema(conn: sqlite3.Connection) -> None:
    """Create tables and indexes inside the privacy-reduced hub database."""
    conn.executescript(_HUB_SCHEMA_SQL)


def init_all_databases(data_dir: str | Path | None = None) -> DatabasePaths:
    """Initialize all four bank databases and the central hub database."""
    paths = resolve_db_paths(data_dir)
    paths.banks_dir.mkdir(parents=True, exist_ok=True)

    for bank in BANK_ORDER:
        conn = get_connection(paths.bank_dbs[bank])
        try:
            init_bank_schema(conn)
        finally:
            conn.close()

    hub_conn = get_connection(paths.hub_db)
    try:
        init_hub_schema(hub_conn)
    finally:
        hub_conn.close()

    return paths
