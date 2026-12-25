"""Signature enforcement for separately enrolled local stores."""

from __future__ import annotations

import hashlib
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from .r8_local_persistence_governance import (
    GovernanceError, _format_utc, _parse_utc, _strict_json_loads,
    build_decision_payload, canonical_json,
)

DOMAIN = b"hermes-memory-fabric/operator-decision/v1\x00"
AUTHORITY = "authority.json"
STORE = "memory.signed"
LIFETIME = timedelta(minutes=2)
ACTOR_FIELD = {
    "PROPOSE_MEMORY": "source",
    "APPROVE_PROPOSAL": "approver",
    "REJECT_PROPOSAL": "reviewer",
    "SET_MEMORY_LIFECYCLE": "actor",
    "SET_DO_NOT_RETRY": "actor",
    "CLEAR_DO_NOT_RETRY": "actor",
}


def operator_id(public_key: bytes) -> str:
    return "ed25519:" + hashlib.sha256(public_key).hexdigest()


def read_authority(directory_fd: int) -> dict[str, str]:
    """Read only the operator's public policy, relative to the locked store."""
    try:
        fd = os.open(AUTHORITY, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=directory_fd)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.geteuid() or info.st_mode & 0o077):
                raise ValueError
            data = stream.read(4097)
        if len(data) > 4096:
            raise ValueError
        obj = _strict_json_loads(data.decode(), malformed="BLOCK_OPERATOR_POLICY")
        if (not isinstance(obj, dict)
                or set(obj) != {"public_key", "project", "namespace"}
                or any(type(v) is not str or not v or v.strip() != v or len(v) > 256
                       for v in obj.values())):
            raise ValueError
        key = bytes.fromhex(obj["public_key"])
        if len(key) != 32 or obj["public_key"] != key.hex():
            raise ValueError
        return obj
    except (OSError, ValueError, TypeError, RecursionError):
        raise GovernanceError("BLOCK_OPERATOR_POLICY") from None


def policy_for(root: Path) -> dict[str, str]:
    fd = os.open(root / STORE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return read_authority(fd)
    finally:
        os.close(fd)


def _signed_bytes(decision: Mapping[str, Any]) -> bytes:
    return DOMAIN + canonical_json(decision).encode("utf-8")


def verify_decision(directory_fd: int, decision: dict[str, Any], signature: Any,
                    payload: Mapping[str, Any]) -> None:
    """Check the pinned operator, signed scope and business actor before mutation."""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        raise GovernanceError("BLOCK_OPERATOR_VERIFIER_UNAVAILABLE") from None

    authority = read_authority(directory_fd)
    pub = bytes.fromhex(authority["public_key"])
    actor = operator_id(pub)
    if (any(decision[k] != authority[k] for k in ("project", "namespace"))
            or decision["audit"] != {"actor": actor}
            or payload.get(ACTOR_FIELD[decision["operation"]]) != actor):
        raise GovernanceError("BLOCK_OPERATOR_BINDING")
    if _parse_utc(decision["expires_at"]) - _parse_utc(decision["issued_at"]) > LIFETIME:
        raise GovernanceError("BLOCK_DECISION_TIME_INVALID")
    try:
        if type(signature) is not str or len(signature) != 128:
            raise ValueError
        Ed25519PublicKey.from_public_bytes(pub).verify(
            bytes.fromhex(signature), _signed_bytes(decision)
        )
    except (InvalidSignature, ValueError, TypeError):
        raise GovernanceError("BLOCK_OPERATOR_SIGNATURE") from None


def sign_decision(root: Path, key, *, operation: str, payload: dict[str, Any],
                  target: str, sequence: int) -> dict[str, Any]:
    """The CLI calls this only after interactive review, outside the broker."""
    authority = policy_for(root)
    public = key.public_key().public_bytes_raw()
    if public.hex() != authority["public_key"]:
        raise GovernanceError("BLOCK_OPERATOR_BINDING")
    now = datetime.now(UTC).replace(microsecond=0)
    decision = build_decision_payload(
        workspace_scope=root, storage_scope=root / STORE,
        operation=operation, target=target, payload=payload,
        project=authority["project"], namespace=authority["namespace"],
        decision_id=str(uuid4()), expected_sequence=sequence,
        issued_at=_format_utc(now), expires_at=_format_utc(now + LIFETIME),
        audit={"actor": operator_id(public)},
    )
    return {"decision": decision, "signature": key.sign(_signed_bytes(decision)).hex()}
