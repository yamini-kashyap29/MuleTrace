"""
SQLite banking infrastructure for MuleTrace (Feature A2).

Provides logical per-bank database separation (bank_HDFC.db, bank_ICIC.db,
bank_PYTM.db, bank_SBIN.db) alongside a central privacy-reduced hub database
(hub.db). Separate SQLite files enforce logical separation in this
single-process hackathon prototype rather than production multi-host isolation.

All financial columns use integer paise (1 INR = 100 paise).
"""

from __future__ import annotations

import os
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from mulenet.privacy import SUPPORTED_BANKS  # noqa: E402

DATA_DIR_ENV = "MULETRACE_DATA_DIR"
DEFAULT_DATA_DIR = ROOT / "data"
BANK_ORDER: tuple[str, ...] = tuple(sorted(SUPPORTED_BANKS))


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


def get_connection(db_path: str | Path, timeout: float = 30.0) -> sqlite3.Connection:
    """
    Open a SQLite connection configured for explicit atomic transactions.

    Uses ``isolation_level=None`` so callers manage ``BEGIN IMMEDIATE`` blocks
    explicitly without deferred lock-upgrade contention under concurrency.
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
    conn.execute("PRAGMA journal_mode = WAL;")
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
    is_synthetic_balance INTEGER NOT NULL DEFAULT 1 CHECK (is_synthetic_balance IN (0, 1))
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
            'BLOCKED',
            'SETTLED'
        ))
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
            'BLOCKED',
            'SETTLED'
        ))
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
