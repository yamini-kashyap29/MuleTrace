"""
Privacy pseudonymization and bank-specific message authentication for MuleTrace.

This module enforces two distinct cryptographic boundaries:
1. Account pseudonymization (MULETRACE_TOKEN_KEYS): deterministic, versioned
   HMAC-SHA256 tokens so cross-bank intelligence can link activity without
   exposing raw customer account numbers. Tokenization is pseudonymization,
   not encryption or complete anonymization.
2. Bank message authentication (MULETRACE_BANK_AUTH_KEYS): per-bank
   HMAC-SHA256 signatures over canonical JSON payloads so a receiving service
   can verify originating bank authenticity and message integrity.

Replay protection (nonce/timestamp freshness) and idempotency persistence
belong to downstream ingestion services and are intentionally out of scope
here.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from typing import Any

SUPPORTED_BANKS: frozenset[str] = frozenset({"HDFC", "ICIC", "PYTM", "SBIN"})
TOKEN_ENV_VAR = "MULETRACE_TOKEN_KEYS"
BANK_AUTH_ENV_VAR = "MULETRACE_BANK_AUTH_KEYS"
KEY_BYTES = 32
KEY_HEX_LEN = 64
TOKEN_DIGEST_HEX_LEN = 24
TXN_MSG_TYPE = "TXN_INGEST"

_TOKEN_VERSION_RE = re.compile(r"^v[1-9]\d*$")
_AUTH_VERSION_RE = re.compile(r"^k[1-9]\d*$")
_MSG_TYPE_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,31}$")
_HEX_KEY_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_MAC_RE = re.compile(r"^[0-9a-f]{64}$")
_SENDER_KEYS = ("src_bank", "bank_id", "origin_bank")


class PrivacyConfigError(ValueError):
    """Raised when cryptographic keyring configuration is missing or invalid."""


def _is_placeholder(raw: str) -> bool:
    stripped = raw.strip()
    upper = stripped.upper()
    return (
        (stripped.startswith("<") and stripped.endswith(">"))
        or "PLACEHOLDER" in upper
        or "REPLACE_WITH" in upper
        or "CHANGE_ME" in upper
    )


def _decode_key(raw: Any, label: str) -> bytes:
    """Decode and validate an exact 32-byte (64-hex-char) secret key."""
    if not isinstance(raw, str) or not raw:
        raise PrivacyConfigError(f"Secret key for {label} must be a non-empty string.")
    if _is_placeholder(raw):
        raise PrivacyConfigError(f"Secret key for {label} contains an unconfigured placeholder.")
    if not _HEX_KEY_RE.fullmatch(raw):
        raise PrivacyConfigError(
            f"Secret key for {label} must be exactly {KEY_HEX_LEN} hexadecimal characters ({KEY_BYTES} bytes)."
        )

    key_bytes = bytes.fromhex(raw)
    if (
        key_bytes == b"\x00" * KEY_BYTES
        or key_bytes.startswith(b"\x00" * 8)
        or key_bytes.endswith(b"\x00" * 8)
    ):
        raise PrivacyConfigError(
            f"Secret key for {label} must not be all-zero or zero-padded."
        )
    return key_bytes


def _load_json_env(env_var: str) -> dict[str, Any]:
    raw = os.environ.get(env_var)
    if not raw or not raw.strip():
        raise PrivacyConfigError(
            f"Missing required environment variable {env_var}."
        )
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PrivacyConfigError(
            f"Environment variable {env_var} must contain valid JSON."
        ) from exc
    if not isinstance(parsed, dict) or not parsed:
        raise PrivacyConfigError(
            f"Environment variable {env_var} must be a non-empty JSON object."
        )
    return parsed


def load_keyrings() -> tuple[dict[str, bytes], dict[str, dict[str, bytes]]]:
    """
    Load and validate tokenization and bank-authentication keyrings.

    Raises PrivacyConfigError if either keyring is missing, malformed, contains
    short/placeholder keys, lacks any supported bank, or reuses keys across
    purposes or across banks.
    """
    raw_token_keys = _load_json_env(TOKEN_ENV_VAR)
    token_keys: dict[str, bytes] = {}
    for ver, secret in raw_token_keys.items():
        if not isinstance(ver, str) or not _TOKEN_VERSION_RE.match(ver):
            raise PrivacyConfigError(
                f"Invalid token key version '{ver}' in {TOKEN_ENV_VAR}; expected 'v1', 'v2', ..."
            )
        token_keys[ver] = _decode_key(secret, f"{TOKEN_ENV_VAR}[{ver}]")

    raw_auth_keys = _load_json_env(BANK_AUTH_ENV_VAR)
    unknown_banks = set(raw_auth_keys) - SUPPORTED_BANKS
    if unknown_banks:
        raise PrivacyConfigError(
            f"Unsupported bank entries in {BANK_AUTH_ENV_VAR}: {sorted(unknown_banks)}."
        )
    missing_banks = SUPPORTED_BANKS - set(raw_auth_keys)
    if missing_banks:
        raise PrivacyConfigError(
            f"Missing bank authentication keys in {BANK_AUTH_ENV_VAR}: {sorted(missing_banks)}."
        )

    bank_auth_keys: dict[str, dict[str, bytes]] = {}
    all_bank_key_bytes: dict[bytes, str] = {}

    for bank in sorted(SUPPORTED_BANKS):
        versions_map = raw_auth_keys[bank]
        if not isinstance(versions_map, dict) or not versions_map:
            raise PrivacyConfigError(
                f"{BANK_AUTH_ENV_VAR}[{bank}] must be a non-empty JSON object of key versions."
            )
        bank_versions: dict[str, bytes] = {}
        for kver, secret in versions_map.items():
            if not isinstance(kver, str) or not _AUTH_VERSION_RE.match(kver):
                raise PrivacyConfigError(
                    f"Invalid auth key version '{kver}' for {bank}; expected 'k1', 'k2', ..."
                )
            key_bytes = _decode_key(secret, f"{BANK_AUTH_ENV_VAR}[{bank}][{kver}]")
            prev_owner = all_bank_key_bytes.get(key_bytes)
            if prev_owner is not None and prev_owner != bank:
                raise PrivacyConfigError(
                    f"Bank authentication keys must be distinct across banks ({bank} vs {prev_owner})."
                )
            all_bank_key_bytes[key_bytes] = bank
            bank_versions[kver] = key_bytes
        bank_auth_keys[bank] = bank_versions

    overlap = set(token_keys.values()) & set(all_bank_key_bytes.keys())
    if overlap:
        raise PrivacyConfigError(
            "Tokenization keys and bank authentication keys must be cryptographically separate."
        )

    return token_keys, bank_auth_keys


def _validate_bank(bank_id: str) -> None:
    if not isinstance(bank_id, str) or bank_id not in SUPPORTED_BANKS:
        raise ValueError(f"Unsupported bank_id '{bank_id}'.")


def _validate_account_id(account_id: str) -> None:
    if not isinstance(account_id, str) or not account_id or account_id.strip() != account_id:
        raise ValueError("account_id must be a non-empty string without surrounding whitespace.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in account_id):
        raise ValueError("account_id contains invalid control characters.")


def tokenize_account(bank_id: str, account_id: str, version: str = "v1") -> str:
    """
    Generate a deterministic, versioned HMAC-SHA256 pseudonym for an account.

    Format: ``tok_{version}_{24_hex_chars}`` (e.g. ``tok_v1_...``).
    Uses length-delimited JSON array encoding of ``[version, bank_id, account_id]``
    so delimiter collisions between inputs are impossible.
    """
    _validate_bank(bank_id)
    _validate_account_id(account_id)
    if not isinstance(version, str) or not _TOKEN_VERSION_RE.match(version):
        raise ValueError(f"Invalid token version '{version}'.")

    token_keys, _ = load_keyrings()
    key = token_keys.get(version)
    if key is None:
        raise ValueError(f"Unknown token key version '{version}'.")

    canonical_input = json.dumps(
        [version, bank_id, account_id],
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    digest = hmac.new(key, canonical_input, hashlib.sha256).hexdigest()
    return f"tok_{version}_{digest[:TOKEN_DIGEST_HEX_LEN]}"


def _validate_sender_claim(bank_id: str, payload: dict[str, Any]) -> None:
    found = [payload[k] for k in _SENDER_KEYS if k in payload]
    if not found:
        raise ValueError(
            "Payload must declare a sender bank identity ('src_bank', 'bank_id', or 'origin_bank')."
        )
    for claimed in found:
        if not isinstance(claimed, str) or claimed != bank_id:
            raise ValueError(
                f"Sender identity mismatch: authenticated bank '{bank_id}' != payload '{claimed}'."
            )


def _validate_txn_payload(msg_type: str, payload: dict[str, Any], key_version: str) -> None:
    if "msg_type" in payload and payload["msg_type"] != msg_type:
        raise ValueError("Payload 'msg_type' does not match authenticated msg_type.")
    if "auth_key_version" in payload and payload["auth_key_version"] != key_version:
        raise ValueError("Payload 'auth_key_version' does not match key_version.")

    if msg_type != TXN_MSG_TYPE:
        return

    required_strs = ("txn_id", "src_bank", "dst_bank", "currency", "channel", "nonce", "idempotency_key")
    for field in required_strs:
        val = payload.get(field)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"Transaction payload missing valid '{field}'.")

    if payload["dst_bank"] not in SUPPORTED_BANKS:
        raise ValueError(f"Unsupported dst_bank '{payload['dst_bank']}'.")

    has_src_id = any(
        isinstance(payload.get(k), str) and bool(payload.get(k, "").strip())
        for k in ("src_account", "src_token")
    )
    has_dst_id = any(
        isinstance(payload.get(k), str) and bool(payload.get(k, "").strip())
        for k in ("dst_account", "dst_token")
    )
    if not has_src_id or not has_dst_id:
        raise ValueError(
            "Transaction payload must include source and destination account or token identifiers."
        )

    amount_paise = payload.get("amount_paise")
    if isinstance(amount_paise, bool) or not isinstance(amount_paise, int) or amount_paise <= 0:
        raise ValueError("Transaction 'amount_paise' must be a positive integer.")

    ts = payload.get("ts")
    if isinstance(ts, bool) or not isinstance(ts, int) or ts < 0:
        raise ValueError("Transaction 'ts' must be a non-negative integer.")


def canonicalize_message(
    bank_id: str,
    msg_type: str,
    payload: dict[str, Any],
    key_version: str,
) -> bytes:
    """
    Build deterministic canonical UTF-8 JSON bytes over the envelope and payload.

    Excludes ``mac`` from the payload without mutating the caller's dictionary.
    """
    _validate_bank(bank_id)
    if not isinstance(msg_type, str) or not _MSG_TYPE_RE.match(msg_type):
        raise ValueError(f"Invalid msg_type '{msg_type}'.")
    if not isinstance(key_version, str) or not _AUTH_VERSION_RE.match(key_version):
        raise ValueError(f"Invalid key_version '{key_version}'.")
    if not isinstance(payload, dict) or not payload:
        raise ValueError("payload must be a non-empty dictionary.")

    _validate_sender_claim(bank_id, payload)
    _validate_txn_payload(msg_type, payload, key_version)

    clean_payload = {k: v for k, v in payload.items() if k != "mac"}
    envelope = {
        "auth_key_version": key_version,
        "bank_id": bank_id,
        "msg_type": msg_type,
        "payload": clean_payload,
    }
    try:
        return json.dumps(
            envelope,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("Payload contains non-serializable or non-finite values.") from exc


def sign_message(
    bank_id: str,
    msg_type: str,
    payload: dict[str, Any],
    key_version: str = "k1",
) -> str:
    """
    Compute a bank-specific HMAC-SHA256 hex digest over the canonical message.
    """
    canonical_bytes = canonicalize_message(bank_id, msg_type, payload, key_version)
    _, bank_auth_keys = load_keyrings()
    key = bank_auth_keys[bank_id].get(key_version)
    if key is None:
        raise ValueError(f"Unknown auth key version '{key_version}' for bank '{bank_id}'.")
    return hmac.new(key, canonical_bytes, hashlib.sha256).hexdigest()


def verify_message(
    bank_id: str,
    msg_type: str,
    payload: dict[str, Any],
    mac: str,
    key_version: str,
) -> bool:
    """
    Verify a bank-specific HMAC-SHA256 signature in constant time.

    Raises PrivacyConfigError if server keyring configuration is missing or
    invalid. Returns False for unknown banks, invalid key versions, sender
    mismatches, invalid payload structure, malformed MACs, or MAC mismatches.
    """
    _, bank_auth_keys = load_keyrings()

    if not isinstance(mac, str) or not _MAC_RE.match(mac):
        return False
    if not isinstance(bank_id, str) or bank_id not in bank_auth_keys:
        return False
    if not isinstance(key_version, str):
        return False

    key = bank_auth_keys[bank_id].get(key_version)
    if key is None:
        return False

    try:
        canonical_bytes = canonicalize_message(bank_id, msg_type, payload, key_version)
    except ValueError:
        return False

    expected_mac = hmac.new(key, canonical_bytes, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected_mac, mac)
