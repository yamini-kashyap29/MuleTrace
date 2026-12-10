"""
Server-side analyst authentication and role verification for MuleTrace (Feature A5).

Security rules:
- Credentials are loaded strictly from ``MULETRACE_ANALYST_KEYS`` (JSON mapping
  ``analyst_id -> {"role": ..., "secret": "<64-hex-char 32-byte key>"}``).
- Never falls back to hardcoded default passwords or secrets.
- Never logs secrets or presented bearer tokens.
- Never trusts ``analyst_id`` or ``actor_id`` supplied in JSON request bodies;
  identity and role are derived exclusively from verified server-side credentials.
- Only verified server-side code may call ``authorize_ledger_action()`` to mint
  ``InternalLedgerAuthority``; never expose ``issue_internal_authority()`` over HTTP.
"""

from __future__ import annotations

import hmac
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from fastapi import Depends, Header, HTTPException

from api.db import begin_immediate_with_retry, get_hub_connection, resolve_db_paths
from api.ledger import InternalLedgerAuthority, issue_internal_authority
from mulenet.audit import append_audit_event

ANALYST_KEYS_ENV = "MULETRACE_ANALYST_KEYS"
VALID_ROLES: frozenset[str] = frozenset({"ANALYST", "AUDITOR", "ADMIN", "VIEWER"})
_HEX_SECRET_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ANALYST_ID_RE = re.compile(r"^[a-zA-Z0-9_.-]{3,64}$")


class AuthConfigError(RuntimeError):
    """Raised when server analyst credential configuration is missing or invalid."""


@dataclass(frozen=True)
class AnalystIdentity:
    """Verified server-side identity derived exclusively from credentials."""

    analyst_id: str
    role: str


def _is_placeholder(val: str) -> bool:
    u = val.upper()
    return val.startswith("<") or "PLACEHOLDER" in u or "CHANGE_ME" in u or "REPLACE_WITH" in u


def load_analyst_directory() -> dict[str, tuple[str, str]]:
    """
    Load ``analyst_id -> (role, secret_hex)`` from ``MULETRACE_ANALYST_KEYS``.
    """
    raw = os.environ.get(ANALYST_KEYS_ENV)
    if not raw or not raw.strip():
        raise AuthConfigError(
            f"Missing required environment variable {ANALYST_KEYS_ENV}."
        )
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AuthConfigError(
            f"Environment variable {ANALYST_KEYS_ENV} must contain valid JSON."
        ) from exc

    if not isinstance(parsed, dict) or not parsed:
        raise AuthConfigError(
            f"Environment variable {ANALYST_KEYS_ENV} must be a non-empty JSON object."
        )

    directory: dict[str, tuple[str, str]] = {}
    for aid, info in parsed.items():
        if not isinstance(aid, str) or not _ANALYST_ID_RE.fullmatch(aid):
            raise AuthConfigError(f"Invalid analyst_id '{aid}' in {ANALYST_KEYS_ENV}.")
        if not isinstance(info, dict):
            raise AuthConfigError(f"Credential entry for '{aid}' must be an object.")
        role = info.get("role")
        secret = info.get("secret")
        if not isinstance(role, str) or role not in VALID_ROLES:
            raise AuthConfigError(f"Invalid role '{role}' for '{aid}'.")
        if not isinstance(secret, str) or _is_placeholder(secret) or not _HEX_SECRET_RE.fullmatch(secret):
            raise AuthConfigError(
                f"Credential secret for '{aid}' must be a non-placeholder 64-hex-char key."
            )
        if bytes.fromhex(secret) == b"\x00" * 32:
            raise AuthConfigError(f"Credential secret for '{aid}' must not be all-zero.")
        directory[aid] = (role, secret.lower())
    return directory


def _record_auth_failure(
    actor_id: str,
    reason: str,
    target_id: str = "auth_gate",
    data_dir: str | Path | None = None,
) -> None:
    """Safely log an authorization failure to hub audit_logs if hub.db is initialized."""
    paths = resolve_db_paths(data_dir)
    if not paths.hub_db.exists():
        return
    conn = get_hub_connection(data_dir)
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_logs'"
        ).fetchone()
        if has_table is None:
            return
        begin_immediate_with_retry(conn)
        append_audit_event(
            conn,
            actor_type="SECURITY",
            actor_id=actor_id if _ANALYST_ID_RE.fullmatch(actor_id) else "unverified",
            action="AUTHORIZATION_FAILED",
            target_type="ENDPOINT",
            target_id=target_id,
            details={"reason": reason},
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
    finally:
        conn.close()


def authenticate_bearer_header(authorization: str | None) -> AnalystIdentity:
    """
    Parse and verify ``Authorization: Bearer <analyst_id>:<64_hex_secret>``.
    """
    try:
        directory = load_analyst_directory()
    except AuthConfigError as exc:
        raise HTTPException(
            status_code=503,
            detail={"error": "ERR_AUTH_UNCONFIGURED", "detail": str(exc)},
        ) from exc

    if not authorization or not isinstance(authorization, str):
        _record_auth_failure("anonymous", "missing_authorization_header")
        raise HTTPException(
            status_code=401,
            detail={"error": "ERR_UNAUTHENTICATED", "detail": "Missing Authorization header."},
        )

    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or ":" not in parts[1]:
        _record_auth_failure("anonymous", "malformed_bearer_token")
        raise HTTPException(
            status_code=401,
            detail={"error": "ERR_UNAUTHENTICATED", "detail": "Invalid Authorization bearer format."},
        )

    analyst_id, presented_secret = parts[1].strip().split(":", 1)
    entry = directory.get(analyst_id)
    if entry is None:
        _record_auth_failure("unknown_actor", "unknown_analyst_id")
        raise HTTPException(
            status_code=401,
            detail={"error": "ERR_UNAUTHENTICATED", "detail": "Invalid analyst credentials."},
        )

    role, expected_secret = entry
    if not _HEX_SECRET_RE.fullmatch(presented_secret) or not hmac.compare_digest(
        expected_secret, presented_secret.lower()
    ):
        _record_auth_failure(analyst_id, "invalid_secret")
        raise HTTPException(
            status_code=401,
            detail={"error": "ERR_UNAUTHENTICATED", "detail": "Invalid analyst credentials."},
        )

    return AnalystIdentity(analyst_id=analyst_id, role=role)


def require_roles(*allowed_roles: str) -> Callable[..., AnalystIdentity]:
    """
    Reusable FastAPI dependency enforcing server-side authentication and role checks.

    Designed for reuse by Track A routes and Member C's intervention routes.
    """
    allowed = frozenset(allowed_roles)

    def _dependency(authorization: str | None = Header(default=None)) -> AnalystIdentity:
        identity = authenticate_bearer_header(authorization)
        if identity.role not in allowed:
            _record_auth_failure(
                identity.analyst_id,
                f"role_{identity.role}_not_in_{sorted(allowed)}",
            )
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "ERR_FORBIDDEN",
                    "detail": f"Role '{identity.role}' is not authorized for this action.",
                },
            )
        return identity

    return _dependency


require_analyst = require_roles("ANALYST", "ADMIN")
require_auditor_or_analyst = require_roles("AUDITOR", "ANALYST", "ADMIN")


def authorize_ledger_action(
    identity: AnalystIdentity,
    scope: str,
    reason: str,
) -> InternalLedgerAuthority:
    """
    Server-side bridge converting a verified ``AnalystIdentity`` into an
    ``InternalLedgerAuthority``. Never exposed via HTTP directly.
    """
    if not isinstance(identity, AnalystIdentity) or identity.role not in ("ANALYST", "ADMIN"):
        raise HTTPException(
            status_code=403,
            detail={"error": "ERR_FORBIDDEN", "detail": "Analyst or Admin role required."},
        )
    return issue_internal_authority(
        scope,
        reason,
        issued_by=f"{identity.role}:{identity.analyst_id}",
    )
