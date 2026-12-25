"""Offline enrollment, interactive signing and read-only client entry points."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime, timedelta
from getpass import getpass
import json
import os
from pathlib import Path
import sys

from .local_recall import CLIENTS, HOST, private_path, recall, run_mcp
from .operator_identity import AUTHORITY, STORE, operator_id, policy_for, sign_decision
from .p4_m0_subspace_memory import SubspaceMemoryStore
from .r8_local_persistence_governance import GovernanceError, proposal_target


def _create(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


def _certificate(name: str, *, server: bool = False) -> tuple[bytes, bytes]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization as ser
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(UTC)
    usage = ExtendedKeyUsageOID.SERVER_AUTH if server else ExtendedKeyUsageOID.CLIENT_AUTH
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject).issuer_name(subject)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
    )
    if server:
        builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST)]),
                                        critical=False)
    cert = builder.sign(key, hashes.SHA256()).public_bytes(ser.Encoding.PEM)
    pem = key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption())
    return cert, cert + pem


def enroll(root: Path, operator_key: Path, project: str, namespace: str, password: bytes) -> None:
    """Create a new instance only. Never adopt or modify pre-existing memory."""
    from cryptography.hazmat.primitives import serialization as ser
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    if (not root.is_absolute() or not operator_key.is_absolute()
            or operator_key.is_relative_to(root) or root.is_relative_to(operator_key)
            or root.exists() or operator_key.exists() or len(password) < 12
            or any(not value.strip() or value.strip() != value or len(value) > 256
                   or not value.isprintable() for value in (project, namespace))):
        raise ValueError("invalid enrollment inputs")
    if root.resolve() != root or operator_key.resolve() != operator_key:
        raise ValueError("canonical paths required")
    operator_key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_path(operator_key.parent, directory=True)
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    _create(root / ".gitignore", b"*\n")
    for name in (STORE, "readers", "profiles"):
        (root / name).mkdir(mode=0o700)
    key = Ed25519PrivateKey.generate()
    _create(operator_key, key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8,
                                            ser.BestAvailableEncryption(password)))
    scope = {"project": project, "namespace": namespace}
    authority = {**scope, "public_key": key.public_key().public_bytes_raw().hex()}
    _create(root / STORE / AUTHORITY, json.dumps(authority).encode())
    server_cert, server_pem = _certificate(HOST, server=True)
    _create(root / "broker.pem", server_pem)
    for client in CLIENTS:
        folder = root / "profiles" / client
        folder.mkdir(mode=0o700)
        public, pem = _certificate(client)
        config = {**scope, "client": client}
        _create(folder / "client.json", json.dumps(config).encode())
        _create(folder / "broker.crt", server_cert)
        _create(folder / "client.pem", pem)
        _create(root / "readers" / (client + ".crt"), public)


def _password(prompt: str) -> bytes:
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise ValueError("interactive terminal required")
    return getpass(prompt).encode()


def _review(root: Path, args: argparse.Namespace) -> None:
    from cryptography.hazmat.primitives import serialization as ser
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    policy = policy_for(root)
    actor = operator_id(bytes.fromhex(policy["public_key"]))
    store = SubspaceMemoryStore(root / STORE, workspace_root=root)
    sequence = store.current_sequence
    if args.command == "propose":
        content = input("Memory text (one line)> ")
        payload = dict(project=policy["project"], namespace=policy["namespace"],
                       content=content, source=actor, tags=[], confidence=1.0)
        target = proposal_target(payload)
        operation = "PROPOSE_MEMORY"
    else:
        target = args.proposal_id
        item = store._pending_proposal_or_raise(target)
        content = item.content
        operation = "APPROVE_PROPOSAL"
        payload = dict(proposal_id=target, approver=actor, note=None)

    preview = json.dumps(
        {"operation": operation, "project": policy["project"],
         "namespace": policy["namespace"], "target": target, "content": content},
        ensure_ascii=False,
    )
    # Keep multilingual text legible without interpreting terminal or bidi controls.
    print("".join(c if c.isprintable() else ascii(c)[1:-1] for c in preview))
    if input("Type SIGN to authorize this operation> ") != "SIGN":
        raise PermissionError("cancelled")
    key = ser.load_pem_private_key(private_path(args.operator_key).read_bytes(),
                                  password=_password("Operator passphrase> "))
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("wrong key type")
    decision = sign_decision(root, key, operation=operation, payload=payload,
                             target=target, sequence=sequence)
    if args.command == "propose":
        store.propose_memory(**payload, decision=decision)
    else:
        store.approve_proposal(**payload, decision=decision)
    print(json.dumps({"status": store.last_receipt.commit_status, "target": target,
                      "operator_identity_authenticated": store.last_receipt.operator_identity_authenticated}))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m hermes_memory_fabric.local_identity")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "propose", "approve", "disable", "mcp", "read"):
        cmd = sub.add_parser(name)
        if name in ("mcp", "read"):
            cmd.add_argument("--profile", type=Path, required=True)
        else:
            cmd.add_argument("--root", type=Path, required=True)
        if name in ("disable", "mcp", "read"):
            cmd.add_argument("--client", choices=CLIENTS, required=True)
        if name in ("init", "propose", "approve"):
            cmd.add_argument("--operator-key", type=Path, required=True)
        if name == "init":
            cmd.add_argument("--project", required=True)
            cmd.add_argument("--namespace", required=True)
        if name == "approve":
            cmd.add_argument("--proposal-id", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "mcp":
            run_mcp(args.profile, args.client)
            return 0
        if args.command == "read":
            print(recall(args.profile, input(), expected_client=args.client))
            return 0
        root = args.root.expanduser().resolve()
        if args.command == "init":
            password = _password("New operator passphrase (at least 12 bytes)> ")
            if password != _password("Repeat passphrase> "):
                raise ValueError("passphrase mismatch")
            enroll(root, args.operator_key.expanduser().resolve(), args.project,
                   args.namespace, password)
            print("Enrolled. No memory imported. Keep the encrypted operator key separate.")
        elif args.command == "disable":
            folder = private_path(root / "readers", directory=True)
            pin = private_path(folder / (args.client + ".crt"))
            pin.rename(pin.with_suffix(".disabled"))
            print("Reader disabled for new connections.")
        else:
            _review(root, args)
        return 0
    except KeyboardInterrupt:
        return 130
    except ImportError:
        print("Install the identity extra in the selected Python environment.", file=sys.stderr)
    except GovernanceError as error:
        print(error.code, file=sys.stderr)
    except (OSError, ValueError, TypeError, EOFError):
        print("Operation refused. Check the private paths, authorization and service.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
