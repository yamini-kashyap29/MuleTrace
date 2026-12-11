"""
Repeatable initialization script for MuleTrace bank and hub SQLite databases.

Reuses existing synthetic accounts (data/raw/accounts.csv) and cleaned
transactions (data/processed/transactions_clean.parquet) when present, or
falls back to a compact deterministic fixture for development and testing.

Design guarantees:
- Synthetic opening balances are explicitly labelled (is_synthetic_balance=1)
  rather than fabricating historical balances.
- Legacy float INR amounts are converted to integer paise at the import
  boundary using Decimal arithmetic (ROUND_HALF_UP).
- Historical transactions are tagged ``HISTORICAL_SEED`` (never ``SETTLED``)
  and never modify opening account balances.
- Repeatable via ``INSERT OR IGNORE`` without overwriting or deleting existing
  records unless explicitly authorized.
"""

from __future__ import annotations

import argparse
import sys
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from api.db import (  # noqa: E402
    BANK_ORDER,
    DatabasePaths,
    get_connection,
    init_all_databases,
)
from mulenet.privacy import SUPPORTED_BANKS, tokenize_account  # noqa: E402

# Explicitly documented synthetic opening balances (integer paise; 1 INR = 100 paise)
SYNTHETIC_OPENING_BALANCE_PAISE: dict[str, int] = {
    "personal": 5_000_000,     # ₹50,000.00
    "merchant": 25_000_000,    # ₹2,50,000.00
    "employer": 100_000_000,   # ₹10,00,000.00
}
DEFAULT_SYNTHETIC_BALANCE_PAISE = 5_000_000

SCENARIO_OPENING_BALANCE_FIXTURES: dict[str, tuple[tuple[str, str, int], ...]] = {
    "SCN-04": (
        ("HDFC", "HDFC_SCN04_ORIGIN", 3_000_000),
        ("SBIN", "SBIN_SCN04_TARGET", 0),
    ),
    "SCN-05": (
        ("HDFC", "HDFC_SCN05_ORIGIN", 15_000_000),
        ("PYTM", "PYTM_SCN05_TARGET", 15_000_000),
    ),
    "SCN-06": (
        ("HDFC", "HDFC_SCN06_ORIGIN", 20_000_000),
        ("PYTM", "PYTM_SCN06_EXIT_PROXY", 0),
    ),
}


def inr_to_paise(amount_inr: float | int | str | Decimal) -> int:
    """Convert an INR value into exact integer paise at the import boundary."""
    dec = Decimal(str(amount_inr))
    paise = int((dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if paise <= 0:
        raise ValueError(f"Converted paise amount must be positive, got {paise}.")
    return paise


def _deterministic_fixture() -> tuple[pd.DataFrame, pd.DataFrame]:
    """Small deterministic fixture used when full raw/processed data is absent."""
    accounts = pd.DataFrame(
        [
            {"account_id": "HDFC0000001", "bank": "HDFC", "kind": "personal"},
            {"account_id": "HDFC0000002", "bank": "HDFC", "kind": "merchant"},
            {"account_id": "HDFC0000003", "bank": "HDFC", "kind": "personal"},
            {"account_id": "ICIC0000001", "bank": "ICIC", "kind": "personal"},
            {"account_id": "ICIC0000002", "bank": "ICIC", "kind": "merchant"},
            {"account_id": "ICIC0000003", "bank": "ICIC", "kind": "personal"},
            {"account_id": "PYTM0000001", "bank": "PYTM", "kind": "personal"},
            {"account_id": "PYTM0000002", "bank": "PYTM", "kind": "merchant"},
            {"account_id": "PYTM0000003", "bank": "PYTM", "kind": "personal"},
            {"account_id": "SBIN0000001", "bank": "SBIN", "kind": "personal"},
            {"account_id": "SBIN0000002", "bank": "SBIN", "kind": "employer"},
            {"account_id": "SBIN0000003", "bank": "SBIN", "kind": "personal"},
        ]
    )
    transactions = pd.DataFrame(
        [
            {
                "txn_id": "SEED_000001",
                "ts": 1735693200,
                "src_account": "HDFC0000001",
                "dst_account": "PYTM0000001",
                "amount_inr": 15000.00,
                "channel": "UPI",
            },
            {
                "txn_id": "SEED_000002",
                "ts": 1735693500,
                "src_account": "PYTM0000001",
                "dst_account": "ICIC0000001",
                "amount_inr": 14500.50,
                "channel": "IMPS",
            },
            {
                "txn_id": "SEED_000003",
                "ts": 1735694100,
                "src_account": "SBIN0000002",
                "dst_account": "SBIN0000001",
                "amount_inr": 45000.00,
                "channel": "NEFT",
            },
        ]
    )
    return accounts, transactions


def _load_source_data(
    accounts_path: Path | None,
    transactions_path: Path | None,
    use_fixture_only: bool,
    tx_limit: int | None,
) -> tuple[pd.DataFrame, pd.DataFrame, str]:
    acc_file = accounts_path or (ROOT / "data" / "raw" / "accounts.csv")
    tx_file = transactions_path or (ROOT / "data" / "processed" / "transactions_clean.parquet")

    if use_fixture_only or not acc_file.exists():
        acc, tx = _deterministic_fixture()
        return acc, (tx.head(tx_limit) if tx_limit is not None else tx), "deterministic_fixture"

    acc = pd.read_csv(acc_file, usecols=["account_id", "bank", "kind"])
    if tx_file.exists():
        tx = pd.read_parquet(
            tx_file,
            columns=["txn_id", "ts", "src_account", "dst_account", "amount_inr", "channel"],
        )
        if tx_limit is not None:
            tx = tx.head(tx_limit)
    else:
        tx = pd.DataFrame(columns=["txn_id", "ts", "src_account", "dst_account", "amount_inr", "channel"])

    return acc, tx, "repository_dataset"


def initialize_banking_databases(
    data_dir: str | Path | None = None,
    *,
    accounts_path: Path | None = None,
    transactions_path: Path | None = None,
    use_fixture_only: bool = False,
    tx_limit: int | None = 2000,
    token_version: str = "v1",
    scenario_id: str | None = None,
) -> dict:
    """
    Create schemas and idempotently seed bank DBs and hub DB.

    Existing records are preserved via ``INSERT OR IGNORE``; nothing is
    overwritten or deleted.
    """
    if scenario_id is not None:
        if not use_fixture_only or scenario_id not in SCENARIO_OPENING_BALANCE_FIXTURES:
            raise ValueError("Scenario opening balances require an approved fixture-only scenario.")

    paths: DatabasePaths = init_all_databases(data_dir)
    acc_df, tx_df, source_mode = _load_source_data(
        accounts_path=accounts_path,
        transactions_path=transactions_path,
        use_fixture_only=use_fixture_only,
        tx_limit=tx_limit,
    )

    acc_df = acc_df[acc_df["bank"].isin(SUPPORTED_BANKS)].copy()
    bank_of: dict[str, str] = {}
    token_of: dict[str, str] = {}
    account_rows_by_bank: dict[str, list[tuple]] = {b: [] for b in BANK_ORDER}

    for row in acc_df.itertuples(index=False):
        acct_id = str(row.account_id)
        bank_id = str(row.bank)
        kind = str(getattr(row, "kind", "personal"))
        tok = tokenize_account(bank_id, acct_id, version=token_version)
        bank_of[acct_id] = bank_id
        token_of[acct_id] = tok
        bal = SYNTHETIC_OPENING_BALANCE_PAISE.get(kind, DEFAULT_SYNTHETIC_BALANCE_PAISE)
        account_rows_by_bank[bank_id].append(
            (acct_id, bank_id, bal, 0, "ACTIVE", tok, token_version, 1)
        )

    scenario_account_rows: dict[str, list[tuple]] = {b: [] for b in BANK_ORDER}
    if scenario_id is not None:
        for bank_id, account_id, balance_paise in SCENARIO_OPENING_BALANCE_FIXTURES[scenario_id]:
            scenario_account_rows[bank_id].append(
                (
                    account_id,
                    bank_id,
                    balance_paise,
                    0,
                    "ACTIVE",
                    tokenize_account(bank_id, account_id, version=token_version),
                    token_version,
                    1,
                )
            )

    bank_tx_rows: dict[str, list[tuple]] = {b: [] for b in BANK_ORDER}
    hub_edge_rows: list[tuple] = []

    for row in tx_df.itertuples(index=False):
        src_acct = str(row.src_account)
        dst_acct = str(row.dst_account)
        src_bank = bank_of.get(src_acct)
        dst_bank = bank_of.get(dst_acct)
        if src_bank is None or dst_bank is None:
            continue

        amount_paise = inr_to_paise(row.amount_inr)
        ts_val = int(row.ts)
        txn_id = str(row.txn_id)
        channel = str(row.channel)
        src_tok = token_of[src_acct]
        dst_tok = token_of[dst_acct]

        # Originating bank sees local src_account and remote token (or local dst if intra-bank)
        local_dst_ref = dst_acct if dst_bank == src_bank else dst_tok
        bank_tx_rows[src_bank].append(
            (
                txn_id,
                src_bank,
                dst_bank,
                src_acct,
                local_dst_ref,
                amount_paise,
                "INR",
                channel,
                ts_val,
                "HISTORICAL_SEED",
            )
        )
        # Hub stores pseudonymous directed edge only
        hub_edge_rows.append(
            (
                f"edge_{txn_id}",
                txn_id,
                src_tok,
                dst_tok,
                src_bank,
                dst_bank,
                amount_paise,
                "INR",
                channel,
                ts_val,
                "HISTORICAL_SEED",
            )
        )

    summary = {
        "source_mode": source_mode,
        "data_dir": str(paths.data_dir),
        "accounts_inserted": {},
        "historical_txns_inserted": {},
        "hub_edges_inserted": 0,
    }

    for bank in BANK_ORDER:
        conn = get_connection(paths.bank_dbs[bank])
        try:
            conn.execute("BEGIN IMMEDIATE")
            before_acc = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
            conn.executemany(
                """
                INSERT OR IGNORE INTO accounts (
                    account_id, bank_id, balance_paise, reserved_paise,
                    restriction_status, account_token, token_version, is_synthetic_balance
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                account_rows_by_bank[bank],
            )
            if scenario_account_rows[bank]:
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO accounts (
                        account_id, bank_id, balance_paise, reserved_paise,
                        restriction_status, account_token, token_version, is_synthetic_balance
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    scenario_account_rows[bank],
                )
                for account in scenario_account_rows[bank]:
                    existing = conn.execute(
                        """
                        SELECT bank_id, account_token, token_version, is_synthetic_balance
                        FROM accounts WHERE account_id = ?
                        """,
                        (account[0],),
                    ).fetchone()
                    expected = (account[1], account[5], account[6], account[7])
                    actual = tuple(existing) if existing is not None else None
                    if actual != expected:
                        raise ValueError(
                            f"Scenario opening-balance fixture conflicts for {scenario_id}."
                        )
            after_acc = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]

            before_tx = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
            conn.executemany(
                """
                INSERT OR IGNORE INTO transactions (
                    txn_id, src_bank, dst_bank, src_account, dst_account,
                    amount_paise, currency, channel, timestamp, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                bank_tx_rows[bank],
            )
            after_tx = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
            conn.execute("COMMIT")
            summary["accounts_inserted"][bank] = int(after_acc - before_acc)
            summary["historical_txns_inserted"][bank] = int(after_tx - before_tx)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    hub_conn = get_connection(paths.hub_db)
    try:
        hub_conn.execute("BEGIN IMMEDIATE")
        before_hub = hub_conn.execute("SELECT COUNT(*) FROM tokenized_edges").fetchone()[0]
        hub_conn.executemany(
            """
            INSERT OR IGNORE INTO tokenized_edges (
                edge_id, txn_id, src_token, dst_token, src_bank, dst_bank,
                amount_paise, currency, channel, timestamp, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            hub_edge_rows,
        )
        after_hub = hub_conn.execute("SELECT COUNT(*) FROM tokenized_edges").fetchone()[0]
        hub_conn.execute("COMMIT")
        summary["hub_edges_inserted"] = int(after_hub - before_hub)
    except Exception:
        if hub_conn.in_transaction:
            hub_conn.execute("ROLLBACK")
        raise
    finally:
        hub_conn.close()

    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Initialize MuleTrace SQLite databases.")
    parser.add_argument("--data-dir", type=str, default=None, help="Override data directory.")
    parser.add_argument("--fixture-only", action="store_true", help="Seed small deterministic fixture only.")
    parser.add_argument(
        "--scenario",
        choices=sorted(SCENARIO_OPENING_BALANCE_FIXTURES),
        default=None,
        help="Seed one approved isolated synthetic scenario opening-balance fixture.",
    )
    parser.add_argument("--tx-limit", type=int, default=2000, help="Max historical seed transactions to import.")
    args = parser.parse_args()

    res = initialize_banking_databases(
        data_dir=args.data_dir,
        use_fixture_only=args.fixture_only,
        tx_limit=args.tx_limit,
        scenario_id=args.scenario,
    )
    print(res)


if __name__ == "__main__":
    main()
