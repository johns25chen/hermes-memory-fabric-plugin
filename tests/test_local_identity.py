"""Exercise real signing, durable replay checks, per-client TLS and stdio."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import secrets
import sys

import pytest

from hermes_memory_fabric.provider import MemoryFabricProvider
from hermes_memory_fabric.r8_local_persistence_governance import (
    GovernanceError, _format_utc, proposal_target,
)
from hermes_memory_fabric import local_identity as cli
from hermes_memory_fabric.local_recall import CLIENTS, _exchange, recall
from hermes_memory_fabric.operator_identity import (
    STORE, _signed_bytes, operator_id, sign_decision,
)
from hermes_memory_fabric.p4_m0_subspace_memory import SubspaceMemoryStore


def test_initialize_drops_secrets_and_ignores_unrelated_objects(monkeypatch):
    monkeypatch.delenv("HERMES_MEMORY_FABRIC_PROFILE", raising=False)

    class LiveObject:
        def __deepcopy__(self, memo):
            raise RuntimeError("must not be copied")

    provider = MemoryFabricProvider()
    provider.initialize(
        "local", hermes_home="/tmp/synthetic", api_key=LiveObject(), password="not-retained",
        runtime_config={"token": "not-retained", "memory_limit": 3},
        candidate_jsonl_source={"provider_id": "a", "secret": LiveObject()},
        admission_scope={"project": "p", "namespace": "n", "workspace": "/",
                         "secret": "not-retained"},
    )
    assert provider.runtime_config["memory_limit"] == 3
    assert provider.runtime_config["admission_scope"] is None
    assert provider.runtime_config["candidate_jsonl_source"] is None
    assert "not-retained" not in repr(vars(provider))
    assert not hasattr(provider, "initialized_kwargs")
    assert provider.get_tool_schemas() == []


def test_clear_runtime_candidates_on_session_change(monkeypatch):
    monkeypatch.delenv("HERMES_MEMORY_FABRIC_PROFILE", raising=False)
    provider = MemoryFabricProvider(runtime_memory_candidates=[{"id": "a"}])
    provider.initialize("session1")
    assert provider._runtime_memory_candidates_snapshot()
    provider.on_session_switch("session2")
    assert not provider._runtime_memory_candidates_snapshot()
    provider.set_runtime_memory_candidates([{"id": "b"}])
    provider.initialize("session3")
    assert not provider._runtime_memory_candidates_snapshot()


@pytest.fixture()
def enrolled(tmp_path):
    pytest.importorskip("cryptography", minversion="43")
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    root = tmp_path.resolve() / "instance"
    key_path = tmp_path.resolve() / "private" / "operator.pem"
    password = secrets.token_bytes(32)
    cli.enroll(root, key_path, "project", "notes", password)
    assert b"ENCRYPTED PRIVATE KEY" in key_path.read_bytes()
    key = load_pem_private_key(key_path.read_bytes(), password=password)
    actor = operator_id(key.public_key().public_bytes_raw())
    store = SubspaceMemoryStore(root / STORE, workspace_root=root)
    payload = dict(project="project", namespace="notes", content="镜头 清晨 synthetic-test",
                   source=actor, tags=[], confidence=1.0)
    decision = sign_decision(root, key, operation="PROPOSE_MEMORY", payload=payload,
                             target=proposal_target(payload), sequence=0)
    return root, key, store, payload, decision


def _approve(enrolled):
    root, key, store, payload, decision = enrolled
    proposal = store.propose_memory(**payload, decision=decision)
    approval = dict(proposal_id=proposal.id, approver=payload["source"], note=None)
    token = sign_decision(root, key, operation="APPROVE_PROPOSAL", payload=approval,
                          target=proposal.id, sequence=1)
    return store.approve_proposal(**approval, decision=token)


@pytest.mark.parametrize("case", ["missing", "unknown_key", "modified", "actor", "scope",
                                   "long_lived", "malformed", "missing_policy", "open_policy"])
def test_fail_closed_without_committing(enrolled, case):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    root, key, store, payload, decision = enrolled
    if case == "missing":
        decision = decision["decision"]
    elif case == "unknown_key":
        signing_key = Ed25519PrivateKey.generate()
        decision["signature"] = signing_key.sign(_signed_bytes(decision["decision"])).hex()
    elif case == "modified":
        decision["decision"]["decision_id"] = "different-valid-identifier"
    elif case in {"actor", "scope"}:
        payload["source" if case == "actor" else "namespace"] = "other"
        decision = sign_decision(root, key, operation="PROPOSE_MEMORY", payload=payload,
                                 target=proposal_target(payload), sequence=0)
        if case == "scope":
            decision["decision"]["namespace"] = "other"
            decision["signature"] = key.sign(_signed_bytes(decision["decision"])).hex()
    elif case == "long_lived":
        decision["decision"]["expires_at"] = _format_utc(datetime.now(UTC) + timedelta(days=1))
        decision["signature"] = key.sign(_signed_bytes(decision["decision"])).hex()
    elif case == "malformed":
        decision["signature"] = []
    elif case == "missing_policy":
        (root / STORE / "authority.json").unlink()
        decision = decision["decision"]
    elif case == "open_policy":
        (root / STORE / "authority.json").chmod(0o644)
    with pytest.raises(GovernanceError, match="BLOCK_"):
        store.propose_memory(**payload, decision=decision)
    assert not (root / STORE / "snapshot.json").exists()
    assert store.last_receipt is None


def test_authenticated_receipt_and_restart_replay(enrolled):
    root, key, store, payload, decision = enrolled
    before = deepcopy(decision)
    store.propose_memory(**payload, decision=decision)
    assert store.last_receipt.operator_identity_authenticated is True
    assert store.current_sequence == 1
    assert before == decision
    fresh = SubspaceMemoryStore(root / STORE, workspace_root=root)
    with pytest.raises(GovernanceError, match="BLOCK_DECISION_REPLAY"):
        fresh.propose_memory(**payload, decision=json.dumps(decision))
    assert fresh.current_sequence == 1
    assert decision["signature"] not in (root / STORE / "snapshot.json").read_text()
    assert fresh.list_audit_events()[0].actor == operator_id(key.public_key().public_bytes_raw())


def test_unsigned_approval_cannot_publish_pending_memory(enrolled):
    root, key, store, payload, decision = enrolled
    proposal = store.propose_memory(**payload, decision=decision)
    approve = dict(proposal_id=proposal.id, approver=payload["source"], note=None)
    wrapper = sign_decision(root, key, operation="APPROVE_PROPOSAL", payload=approve,
                            target=proposal.id, sequence=1)
    with pytest.raises(GovernanceError, match="BLOCK_OPERATOR_SIGNATURE_REQUIRED"):
        store.approve_proposal(**approve, decision=wrapper["decision"])
    assert not recall(root / "profiles/hermes", "镜头", expected_client="hermes")
    assert store.current_sequence == 1


def test_clients_share_only_approved_context_and_revoke_independently(enrolled):
    root, _, store, _, _ = enrolled
    _approve(enrolled)
    snapshot = root / STORE / "snapshot.json"
    before = snapshot.read_bytes()
    for name in CLIENTS:
        profile = root / "profiles" / name
        assert "synthetic-test" in recall(profile, "镜头", expected_client=name)
        assert not recall(profile, "unrelated", expected_client=name)
    assert cli.main(["disable", "--root", str(root), "--client", "codex"]) == 0
    with pytest.raises((OSError, ValueError)):
        recall(root / "profiles/codex", "镜头", expected_client="codex")
    assert "synthetic-test" in recall(root / "profiles/openclaw", "镜头", expected_client="openclaw")
    assert store.current_sequence == 2 and snapshot.read_bytes() == before


@pytest.mark.parametrize("change", [
    {"operation": "APPROVE_PROPOSAL"}, {"client": "openclaw"}, {"project": "other"},
    {"namespace": "other"}, {"role": "owner"}, {"query": "x" * 513},
])
def test_request_fields_cannot_select_authority(enrolled, change):
    root, _, store, _, _ = enrolled
    _approve(enrolled)
    packet = dict(operation="RECALL", client="codex", project="project",
                  namespace="notes", query="镜头")
    with pytest.raises((OSError, ValueError)):
        _exchange(root / "profiles/codex", {**packet, **change})
    assert store.current_sequence == 2


@pytest.mark.parametrize("case", ["other_client", "key_permissions", "wrong_server", "symlink"])
def test_pin_and_permission_checks(enrolled, case):
    root = enrolled[0]
    _approve(enrolled)
    folder = root / "profiles/hermes"
    key = folder / "client.pem"
    other = root / "profiles/openclaw/client.pem"
    if case == "other_client":
        key.write_bytes(other.read_bytes())
    elif case == "key_permissions":
        key.chmod(0o640)
    elif case == "wrong_server":
        (folder / "broker.crt").write_bytes((root / "readers/codex.crt").read_bytes())
    elif case == "symlink":
        key.unlink()
        key.symlink_to(other)
    with pytest.raises((OSError, ValueError)):
        recall(folder, "镜头", expected_client="hermes")


def test_hermes_primary_session_only_and_no_fallback(enrolled, monkeypatch):
    root = enrolled[0]
    _approve(enrolled)
    monkeypatch.setenv("HERMES_MEMORY_FABRIC_PROFILE", str(root / "profiles/hermes"))
    provider = MemoryFabricProvider()
    provider.initialize("a", platform="cli", agent_context="primary")
    assert "synthetic-test" in provider.prefetch("镜头", session_id="a")
    assert provider.prefetch("镜头", session_id="b") == ""
    assert provider.prefetch("镜头") == ""
    provider.on_session_switch("b")
    assert not provider.prefetch("镜头", session_id="a")
    provider.initialize("c", platform="telegram")
    assert not provider.prefetch("镜头", session_id="c")
    provider.initialize("d", platform="cli", agent_context="subagent")
    assert not provider.prefetch("镜头", session_id="d")
    provider.initialize("unknown", platform="cli")
    assert not provider.prefetch("镜头", session_id="unknown")
    provider.initialize("e", platform="cli", agent_context="primary")
    monkeypatch.setattr(provider, "_prefetch_memory_candidates_snapshot", lambda: pytest.fail("fallback"))
    assert cli.main(["disable", "--root", str(root), "--client", "hermes"]) == 0
    assert not provider.prefetch("镜头", session_id="e")


@pytest.mark.parametrize("client", ["codex", "openclaw"])
def test_real_stdio_handshake_and_tool_call(enrolled, client):
    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    root = enrolled[0]
    _approve(enrolled)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-B", "-m", "hermes_memory_fabric.local_identity", "mcp",
              "--client", client, "--profile", str(root / "profiles" / client)],
        env={"PYTHONPATH": str(Path(cli.__file__).resolve().parents[1])},
    )

    async def run():
        async with asyncio.timeout(25), stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                assert [tool.name for tool in tools] == ["fabric_recall"]
                assert tools[0].annotations.readOnlyHint is True
                assert list(tools[0].inputSchema["properties"]) == ["query"]
                result = await session.call_tool("fabric_recall", {"query": "镜头"})
                assert not result.isError and "synthetic-test" in result.content[0].text
                assert cli.main(["disable", "--root", str(root), "--client", client]) == 0
                result = await session.call_tool("fabric_recall", {"query": "镜头"})
                assert result.isError and "synthetic-test" not in str(result)

    asyncio.run(run())


def test_operator_review_and_cancellation(tmp_path, monkeypatch, capsys):
    pytest.importorskip("cryptography", minversion="43")
    root = tmp_path.resolve() / "store"
    key_path = tmp_path.resolve() / "owner" / "key.pem"
    password = secrets.token_hex(24)
    monkeypatch.setattr(cli, "_password", lambda _: password.encode())
    args = ["--root", str(root), "--operator-key", str(key_path)]
    init = ["init", *args, "--project", "movie", "--namespace", "notes"]
    assert cli.main(init) == 0
    key_before = key_path.read_bytes()
    assert cli.main(init) == 1
    assert key_path.read_bytes() == key_before
    assert (root / ".gitignore").read_text() == "*\n"
    assert not (root / STORE / "snapshot.json").exists()
    capsys.readouterr()
    replies = iter(["镜头\u202e", "cancel", "镜头 夜景", "SIGN", "SIGN"])
    monkeypatch.setattr("builtins.input", lambda _: next(replies))
    assert cli.main(["propose", *args]) == 1
    denied = capsys.readouterr()
    assert "镜头" in denied.out and "\u202e" not in denied.out
    assert not (root / STORE / "snapshot.json").exists()
    assert cli.main(["propose", *args]) == 0
    preview, receipt = capsys.readouterr().out.splitlines()
    assert json.loads(preview)["content"] == "镜头 夜景"
    assert json.loads(receipt)["operator_identity_authenticated"] is True
    proposal = json.loads(receipt)["target"]
    assert not recall(root / "profiles/hermes", "镜头", expected_client="hermes")
    assert cli.main(["approve", *args, "--proposal-id", proposal]) == 0
    approved = capsys.readouterr()
    assert "镜头 夜景" in approved.out and password not in approved.out + approved.err
    assert "夜景" in recall(root / "profiles/hermes", "镜头", expected_client="hermes")


def test_signed_lifecycle_and_retry_restrictions(enrolled):
    root, key, store, payload, _ = enrolled
    item = _approve(enrolled)
    profile = root / "profiles/codex"
    common = dict(memory_id=item.id, actor=payload["source"], reason="review")

    def change(operation, method, **extra):
        body = {**common, **extra}
        decision = sign_decision(root, key, operation=operation, payload=body,
                                 target=item.id, sequence=store.current_sequence)
        with pytest.raises(GovernanceError, match="BLOCK_OPERATOR_SIGNATURE_REQUIRED"):
            method(**body, decision=decision["decision"])
        method(**body, decision=decision)
        assert store.last_receipt.operator_identity_authenticated

    change("SET_DO_NOT_RETRY", store.set_do_not_retry, alternative=None)
    assert not recall(profile, "镜头", expected_client="codex")
    change("CLEAR_DO_NOT_RETRY", store.clear_do_not_retry)
    assert "synthetic-test" in recall(profile, "镜头", expected_client="codex")
    for state in ("stale", "archived"):
        change("SET_MEMORY_LIFECYCLE", store.set_memory_lifecycle, lifecycle=state)
        assert not recall(profile, "镜头", expected_client="codex")


def test_signed_rejection(enrolled):
    root, key, store, payload, decision = enrolled
    item = store.propose_memory(**payload, decision=decision)
    body = dict(proposal_id=item.id, reviewer=payload["source"], reason="review")
    decision = sign_decision(root, key, operation="REJECT_PROPOSAL", payload=body,
                             target=item.id, sequence=1)
    with pytest.raises(GovernanceError, match="BLOCK_OPERATOR_SIGNATURE_REQUIRED"):
        store.reject_proposal(**body, decision=decision["decision"])
    assert store.reject_proposal(**body, decision=decision).status == "rejected"
    assert store.last_receipt.operator_identity_authenticated
    assert not recall(root / "profiles/openclaw", "镜头", expected_client="openclaw")


def test_expired_while_waiting_for_lock(enrolled):
    root, _, _, payload, decision = enrolled
    start = datetime.fromisoformat(decision["decision"]["issued_at"])
    clock = iter([start, start + timedelta(minutes=2)])
    store = SubspaceMemoryStore(root / STORE, workspace_root=root, clock=lambda: next(clock))
    with pytest.raises(GovernanceError, match="BLOCK_DECISION_TIME_INVALID"):
        store.propose_memory(**payload, decision=decision)
    assert not (root / STORE / "snapshot.json").exists()
