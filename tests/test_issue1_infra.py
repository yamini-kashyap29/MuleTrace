"""
Security tests for MuleTrace Feature A1: HMAC tokenization and bank-specific
message authentication.

Uses isolated temporary cryptographic keys generated via `secrets` inside a
pytest fixture so tests never depend on local environment variables.
"""

import hashlib
import hmac
import json
import re
import secrets
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mulenet.privacy import (  # noqa: E402
    BANK_AUTH_ENV_VAR,
    TOKEN_ENV_VAR,
    PrivacyConfigError,
    canonicalize_message,
    sign_message,
    tokenize_account,
    verify_message,
)


@pytest.fixture
def isolated_keys(monkeypatch):
    """Populate temporary 32-byte test keys for tokenization and all 4 banks."""
    token_keys = {
        "v1": secrets.token_hex(32),
        "v2": secrets.token_hex(32),
    }
    bank_auth_keys = {
        "HDFC": {"k1": secrets.token_hex(32), "k2": secrets.token_hex(32)},
        "ICIC": {"k1": secrets.token_hex(32)},
        "PYTM": {"k1": secrets.token_hex(32)},
        "SBIN": {"k1": secrets.token_hex(32)},
    }
    monkeypatch.setenv(TOKEN_ENV_VAR, json.dumps(token_keys))
    monkeypatch.setenv(BANK_AUTH_ENV_VAR, json.dumps(bank_auth_keys))
    return token_keys, bank_auth_keys


def _sample_txn_payload():
    return {
        "txn_id": "LIVE_20261211_0001",
        "src_bank": "HDFC",
        "dst_bank": "PYTM",
        "src_account": "HDFC0009362",
        "dst_account": "PYTM0013380",
        "amount_paise": 1_000_000,  # ₹10,000.00
        "currency": "INR",
        "channel": "UPI",
        "ts": 1765390000,
        "nonce": "nonce_9f4b2c1a88e1",
        "idempotency_key": "idem_hdfc_0001",
    }


def test_token_format(isolated_keys):
    tok = tokenize_account("HDFC", "HDFC0009362", version="v1")
    assert re.fullmatch(r"tok_v1_[0-9a-f]{24}", tok), f"unexpected token format: {tok}"
    assert "HDFC0009362" not in tok


def test_token_deterministic(isolated_keys):
    t1 = tokenize_account("HDFC", "HDFC0009362", version="v1")
    t2 = tokenize_account("HDFC", "HDFC0009362", version="v1")
    assert t1 == t2


def test_different_accounts_produce_different_tokens(isolated_keys):
    t1 = tokenize_account("HDFC", "HDFC0009362", version="v1")
    t2 = tokenize_account("HDFC", "HDFC0009363", version="v1")
    assert t1 != t2


def test_different_banks_produce_different_tokens(isolated_keys):
    t_hdfc = tokenize_account("HDFC", "SHARED_ACC_001", version="v1")
    t_icic = tokenize_account("ICIC", "SHARED_ACC_001", version="v1")
    assert t_hdfc != t_icic


def test_token_key_rotation(isolated_keys):
    t_v1 = tokenize_account("HDFC", "HDFC0009362", version="v1")
    t_v2 = tokenize_account("HDFC", "HDFC0009362", version="v2")
    assert t_v1.startswith("tok_v1_")
    assert t_v2.startswith("tok_v2_")
    assert t_v1 != t_v2
    with pytest.raises(ValueError):
        tokenize_account("HDFC", "HDFC0009362", version="v99")


def test_valid_message_authentication(isolated_keys):
    payload = _sample_txn_payload()
    mac = sign_message("HDFC", "TXN_INGEST", payload, key_version="k1")
    assert re.fullmatch(r"[0-9a-f]{64}", mac)
    assert verify_message("HDFC", "TXN_INGEST", payload, mac, key_version="k1") is True


def test_modified_amount_rejected(isolated_keys):
    payload = _sample_txn_payload()
    mac = sign_message("HDFC", "TXN_INGEST", payload, key_version="k1")

    tampered = dict(payload, amount_paise=9_000_000)  # ₹90,000.00
    assert verify_message("HDFC", "TXN_INGEST", tampered, mac, key_version="k1") is False


def test_modified_destination_bank_rejected(isolated_keys):
    payload = _sample_txn_payload()
    mac = sign_message("HDFC", "TXN_INGEST", payload, key_version="k1")

    tampered = dict(payload, dst_bank="ICIC")
    assert verify_message("HDFC", "TXN_INGEST", tampered, mac, key_version="k1") is False


def test_modified_source_account_rejected(isolated_keys):
    payload = _sample_txn_payload()
    mac = sign_message("HDFC", "TXN_INGEST", payload, key_version="k1")

    tampered = dict(payload, src_account="HDFC0000001")
    assert verify_message("HDFC", "TXN_INGEST", tampered, mac, key_version="k1") is False


def test_modified_nonce_or_timestamp_rejected(isolated_keys):
    payload = _sample_txn_payload()
    mac = sign_message("HDFC", "TXN_INGEST", payload, key_version="k1")

    tampered_nonce = dict(payload, nonce="nonce_other")
    tampered_ts = dict(payload, ts=payload["ts"] + 1)
    assert verify_message("HDFC", "TXN_INGEST", tampered_nonce, mac, key_version="k1") is False
    assert verify_message("HDFC", "TXN_INGEST", tampered_ts, mac, key_version="k1") is False


def test_wrong_bank_key_rejected(isolated_keys):
    payload = _sample_txn_payload()
    # ICIC cannot sign a message whose payload claims src_bank="HDFC"
    with pytest.raises(ValueError, match="Sender identity mismatch"):
        sign_message("ICIC", "TXN_INGEST", payload, key_version="k1")

    # Even if an attacker obtains a valid HDFC MAC, verifying under ICIC must fail
    mac_hdfc = sign_message("HDFC", "TXN_INGEST", payload, key_version="k1")
    assert verify_message("ICIC", "TXN_INGEST", payload, mac_hdfc, key_version="k1") is False


def test_modified_message_type_rejected(isolated_keys):
    payload = _sample_txn_payload()
    mac = sign_message("HDFC", "TXN_INGEST", payload, key_version="k1")
    assert verify_message("HDFC", "RISK_SIGNAL", payload, mac, key_version="k1") is False


def test_invalid_auth_key_version_rejected(isolated_keys):
    payload = _sample_txn_payload()
    mac = sign_message("HDFC", "TXN_INGEST", payload, key_version="k1")
    assert verify_message("HDFC", "TXN_INGEST", payload, mac, key_version="k2") is False
    assert verify_message("HDFC", "TXN_INGEST", payload, mac, key_version="k99") is False


def test_missing_or_invalid_secret_config_handled_safely(monkeypatch):
    monkeypatch.delenv(TOKEN_ENV_VAR, raising=False)
    monkeypatch.delenv(BANK_AUTH_ENV_VAR, raising=False)

    with pytest.raises(PrivacyConfigError):
        tokenize_account("HDFC", "HDFC0009362", version="v1")

    with pytest.raises(PrivacyConfigError):
        sign_message("HDFC", "TXN_INGEST", _sample_txn_payload(), key_version="k1")

    with pytest.raises(PrivacyConfigError):
        verify_message("HDFC", "TXN_INGEST", _sample_txn_payload(), "0" * 64, key_version="k1")


def test_shared_or_short_keys_rejected(monkeypatch):
    shared_secret = secrets.token_hex(32)
    monkeypatch.setenv(TOKEN_ENV_VAR, json.dumps({"v1": shared_secret}))
    monkeypatch.setenv(
        BANK_AUTH_ENV_VAR,
        json.dumps(
            {
                "HDFC": {"k1": shared_secret},
                "ICIC": {"k1": secrets.token_hex(32)},
                "PYTM": {"k1": secrets.token_hex(32)},
                "SBIN": {"k1": secrets.token_hex(32)},
            }
        ),
    )
    with pytest.raises(PrivacyConfigError, match="separate"):
        tokenize_account("HDFC", "HDFC0009362", version="v1")

    monkeypatch.setenv(TOKEN_ENV_VAR, json.dumps({"v1": "too-short"}))
    with pytest.raises(PrivacyConfigError, match="64 hexadecimal characters"):
        tokenize_account("HDFC", "HDFC0009362", version="v1")


def test_cross_bank_shared_auth_keys_rejected(monkeypatch):
    shared_bank_key = secrets.token_hex(32)
    monkeypatch.setenv(TOKEN_ENV_VAR, json.dumps({"v1": secrets.token_hex(32)}))
    monkeypatch.setenv(
        BANK_AUTH_ENV_VAR,
        json.dumps(
            {
                "HDFC": {"k1": shared_bank_key},
                "ICIC": {"k1": shared_bank_key},
                "PYTM": {"k1": secrets.token_hex(32)},
                "SBIN": {"k1": secrets.token_hex(32)},
            }
        ),
    )
    with pytest.raises(PrivacyConfigError, match="distinct across banks"):
        verify_message("HDFC", "TXN_INGEST", _sample_txn_payload(), "0" * 64, key_version="k1")


@pytest.mark.parametrize(
    "bad_key",
    [
        "arbitrary-utf8-secret-that-is-over-32-bytes-long!",
        "base64:" + "A" * 44,
        "z" * 64,                           # non-hex 64-char string
        secrets.token_hex(16),              # shorter key (16 bytes / 32 hex)
        secrets.token_hex(31),              # shorter key (31 bytes / 62 hex)
        secrets.token_hex(33),              # longer key (33 bytes / 66 hex)
        secrets.token_hex(64),              # longer key (64 bytes / 128 hex)
        secrets.token_hex(32) + "00",       # 32-byte key extended with 1 zero byte
        secrets.token_hex(32) + "00" * 16,  # 32-byte key extended with 16 zero bytes
        secrets.token_hex(16) + "00" * 16,  # 16-byte key zero-padded to 64 hex chars
        "00" * 32,                          # all-zero 64-hex key
        "0x" + secrets.token_hex(32),       # malformed 0x prefix
        " " + secrets.token_hex(32),        # leading whitespace
        secrets.token_hex(32) + "\n",       # trailing newline
    ],
)
def test_invalid_key_lengths_and_formats_rejected(monkeypatch, bad_key):
    valid_auth = {
        "HDFC": {"k1": secrets.token_hex(32)},
        "ICIC": {"k1": secrets.token_hex(32)},
        "PYTM": {"k1": secrets.token_hex(32)},
        "SBIN": {"k1": secrets.token_hex(32)},
    }
    monkeypatch.setenv(TOKEN_ENV_VAR, json.dumps({"v1": bad_key}))
    monkeypatch.setenv(BANK_AUTH_ENV_VAR, json.dumps(valid_auth))
    with pytest.raises(PrivacyConfigError):
        tokenize_account("HDFC", "HDFC0009362", version="v1")

    monkeypatch.setenv(TOKEN_ENV_VAR, json.dumps({"v1": secrets.token_hex(32)}))
    bad_auth = dict(valid_auth, HDFC={"k1": bad_key})
    monkeypatch.setenv(BANK_AUTH_ENV_VAR, json.dumps(bad_auth))
    with pytest.raises(PrivacyConfigError):
        sign_message("HDFC", "TXN_INGEST", _sample_txn_payload(), key_version="k1")


def test_manual_icic_mac_claiming_hdfc_rejected_by_hdfc(isolated_keys):
    _, bank_auth_keys = isolated_keys
    hdfc_payload = _sample_txn_payload()
    assert hdfc_payload["src_bank"] == "HDFC"

    # Manually construct the exact canonical HDFC message bytes, then sign with ICIC's key
    canonical_bytes = canonicalize_message("HDFC", "TXN_INGEST", hdfc_payload, "k1")
    icic_key_bytes = bytes.fromhex(bank_auth_keys["ICIC"]["k1"])
    forged_mac = hmac.new(icic_key_bytes, canonical_bytes, hashlib.sha256).hexdigest()

    assert verify_message("HDFC", "TXN_INGEST", hdfc_payload, forged_mac, key_version="k1") is False


def test_malformed_mac_rejected(isolated_keys):
    payload = _sample_txn_payload()
    for bad_mac in ("", "not-hex", "a" * 63, "a" * 65, "A" * 64, None):
        assert verify_message("HDFC", "TXN_INGEST", payload, bad_mac, key_version="k1") is False


def test_canonical_serialization_key_order_independent(isolated_keys):
    payload = _sample_txn_payload()
    reordered = dict(reversed(list(payload.items())))
    reordered["mac"] = "deadbeef"  # mac field must be excluded from canonical digest

    mac_a = sign_message("HDFC", "TXN_INGEST", payload, key_version="k1")
    mac_b = sign_message("HDFC", "TXN_INGEST", reordered, key_version="k1")
    assert mac_a == mac_b
    assert verify_message("HDFC", "TXN_INGEST", reordered, mac_a, key_version="k1") is True


def test_authenticated_sender_must_match_payload_sender(isolated_keys):
    # Sign a valid message from ICIC, then claim src_bank="HDFC" in payload
    icic_payload = dict(_sample_txn_payload(), src_bank="ICIC", src_account="ICIC0001234")
    icic_mac = sign_message("ICIC", "TXN_INGEST", icic_payload, key_version="k1")

    spoofed_payload = dict(icic_payload, src_bank="HDFC")
    assert verify_message("ICIC", "TXN_INGEST", spoofed_payload, icic_mac, key_version="k1") is False
    assert verify_message("HDFC", "TXN_INGEST", spoofed_payload, icic_mac, key_version="k1") is False
