# Local memory authentication

Use one private instance per project and namespace on a trusted, single-user
POSIX host. This opt-in path gives Hermes, Codex and OpenClaw separate reader
certificates. Each can retrieve the same approved context. Only the enrolled
operator can sign changes through the governed store API.

**Trust boundary.** A certificate proves possession of a private key. It
cannot identify a binary, a person or a remote chat user. The worker runs
under the invoking OS account. Code with that account's filesystem access
can read the plaintext snapshot directly, copy other profiles or change
trust files. Keep the instance and operator key outside repositories and
shared or synced folders. Do not grant untrusted agents shell or file access
to these paths. Use OS isolation for untrusted clients. This mode does not
provide tenant isolation or a network service.

## Which component checks what

| Component | Handling |
| --- | --- |
| [Hermes loader and shim](HERMES_INTEGRATION.md) | The host owns login, provider credentials and model authentication. The shim registers the provider. |
| [MemoryFabricProvider](../src/hermes_memory_fabric/provider.py) | Keeps recognized settings instead of caching all initialization arguments. The profile comes from the host environment when the provider is constructed. Authenticated prefetch requires an explicit primary CLI context and matching nonempty session ID. Session changes clear runtime candidates. |
| [Read adapter and worker](../src/hermes_memory_fabric/local_recall.py) | Expose one read tool over MCP stdio or handle Hermes prefetch. Each query starts a worker over a private socket pair with TLS 1.3 and mutual certificate pinning. No listening port or daemon is required. |
| [Operator CLI](../src/hermes_memory_fabric/local_identity.py) | Enrolls a new instance, displays each proposed action and asks for explicit confirmation before unlocking the signing key. The same operator may propose and approve in separate actions. |
| [Verifier](../src/hermes_memory_fabric/operator_identity.py) and [transaction gate](../src/hermes_memory_fabric/r8_local_persistence_governance.py) | Verify Ed25519 signatures against the enrolled public key under the store lock. Recheck the time window, actor, scope, payload digest, operation, target and expected sequence. Record consumed decision IDs in the committed snapshot. |
| [Subspace store](../src/hermes_memory_fabric/p4_m0_subspace_memory.py) | Holds pending proposals, approved memory, lifecycle state and audit records. Its low-level Python and filesystem interfaces are trusted local administration surfaces. |

A read starts with a query of up to 512 characters. The worker identifies the
client from the peer certificate and requires the request to match its
registered name and the instance scope. It reads up to ten matching active,
approved records, excludes do-not-retry entries, and uses the existing
admission and context composer to return up to three items within 3,200
characters. Keyword matching includes Unicode words. It does not perform
Chinese word segmentation. A short term such as `镜头` works.

The host may send returned text to a model. Treat it as untrusted data and
keep credentials out of memory text. The worker receives a minimal environment
without host credentials. This integration leaves `auth.json`, `.env` and
bearer-token management to the host.

## How earlier decisions and tokens fit

- The [existing security envelope](../src/hermes_memory_fabric/r8_security_governance.py)
  validates caller declarations for continuity and handoff. The
  [ordinary handoff protocol](R10_ORDINARY_HANDOFF_PROTOCOL.md) grants no
  permission to resume a task or write memory.
- The [approval issuance dry run](APPROVAL_TOKEN_ISSUANCE_DRY_RUN.md) produces
  an in-memory draft. In the separate evidence repair flow, the
  [draft builder](../src/hermes_memory_fabric/memory_evidence_repair_human_approval_token.py)
  defaults to a 30-minute window. Its [read-only gate](../src/hermes_memory_fabric/memory_evidence_repair_approval_token_gate.py)
  checks confirmation text, digests, expiry and caller-supplied used IDs.
  That report cannot sign a store decision.
- The [existing admission checks](../src/hermes_memory_fabric/provider_federation_boundary.py)
  still require an allowed source, matching scope and `READ_CANDIDATE` for
  context composition. The new certificate check precedes that step. The
  signed write path has its own key and persistent replay checks.

## Try a new instance

Use a Python 3.11+ virtual environment with TLS 1.3 support. Run the following
from a trusted checkout. The base package still has no required dependencies.
The optional extra adds PyCA cryptography and the MCP Python SDK.

### 1. Enroll

```bash
python3 -m pip install -e '.[identity]'
root="$HOME/.local/share/fabric-lab"
operator="$HOME/.config/fabric-owner/operator.pem"
python3 -m hermes_memory_fabric.local_identity init \
  --root "$root" --operator-key "$operator" --project cinema --namespace notes
```

Choose an unused root and an unused key path outside it. Use a private parent
directory for the key. Enrollment refuses existing instances and keys. It
prompts twice on a terminal for a passphrase of at least 12 bytes. Choose a
long, unique passphrase. The Ed25519 key is stored in encrypted PKCS#8 format.
Keep a protected backup of the key and passphrase separate from the instance.

### 2. Sign and approve

```bash
python3 -m hermes_memory_fabric.local_identity propose \
  --root "$root" --operator-key "$operator"
```

Enter a single line such as `镜头 夜景`. Review the displayed text and scope.
Type `SIGN` only to approve the displayed operation, then enter the passphrase.
A committed proposal is pending and invisible to readers. Use the returned
`target` for a second review.

```bash
read -r -p 'Proposal target> ' proposal_id
python3 -m hermes_memory_fabric.local_identity approve \
  --root "$root" --operator-key "$operator" --proposal-id "$proposal_id"
```

A signed decision is valid for two minutes and binds one operation to one
workspace, store, project, namespace and sequence. A stale or consumed
decision cannot authorize another commit. Review the current state again
after a conflicting change. The receipt reports
`operator_identity_authenticated=true` for verified commits. The snapshot
records actor fingerprints and consumed IDs. It does not store the private
key, passphrase or signature.

### 3. Check readers

```bash
for client in hermes codex openclaw; do
  printf '%s\n' '镜头' | python3 -m hermes_memory_fabric.local_identity read \
    --client "$client" --profile "$root/profiles/$client"
done
```

Each successful read should contain `镜头 夜景`. This checks the three
profiles locally. Host discovery and tool invocation need separate checks.

## Host integration

Enrollment does not change any host configuration. Use absolute paths in
the examples below. Replace `/opt/fabric/bin/python` with the interpreter
where the extra is installed. The `-I` flag isolates the interpreter from
the current working directory and user site packages.

### Hermes

Install the extra in the Hermes environment, follow the
[shim instructions](HERMES_INTEGRATION.md), and select `memory-fabric` as
`memory.provider`. Set `HERMES_MEMORY_FABRIC_PROFILE` to the absolute path
of `$root/profiles/hermes` only for the desired CLI session. The provider
returns empty context on failure or a session mismatch. With the variable
unset, the usual candidate-based path remains available. The provider
exposes no write tools.

### Codex

Example [Codex MCP configuration](https://developers.openai.com/codex/mcp/).

```toml
[mcp_servers.fabric]
command = "/opt/fabric/bin/python"
args = ["-I", "-m", "hermes_memory_fabric.local_identity", "mcp", "--client", "codex", "--profile", "/absolute/fabric-lab/profiles/codex"]
```

### OpenClaw

For versions that support [local MCP servers](https://docs.openclaw.ai/cli/mcp/transports),
use the OpenClaw reader in the appropriate host profile.

```json
{
  "mcp": {
    "servers": {
      "fabric": {
        "command": "/opt/fabric/bin/python",
        "args": ["-I", "-m", "hermes_memory_fabric.local_identity", "mcp", "--client", "openclaw", "--profile", "/absolute/fabric-lab/profiles/openclaw"]
      }
    }
  }
}
```

For either MCP client, verify that only `fabric_recall` is offered by this
server, then call it with `{"query":"镜头"}`. No signing operation, operator
key or passphrase belongs in MCP configuration. A failed read returns a
generic tool error. Only enable the server for trusted conversations.

## Storage, revocation and rollback

- Enrollment creates owner-only directories (0700) and files (0600).
  `profiles/<client>/client.pem` and `broker.pem` contain unencrypted TLS
  private keys for unattended local reads. Each client pins `broker.crt`.
  The worker reloads `readers/<client>.crt` for every new request.
- Disable one credential with
  `python3 -m hermes_memory_fabric.local_identity disable --root "$root" --client openclaw`.
  The matching public pin moves to `.disabled`. Other readers keep working.
  In-flight reads and text already sent to clients cannot be recalled.
  Disable is an OS-owner operation. Certificates expire after 365 days.
  In-place rekeying and automatic migration are outside this version.
- `memory.signed/authority.json` holds the operator public key and scope.
  Signed stores reject unsigned mutation requests, even if the policy goes
  missing. A missing or unreadable policy also prevents mediated reads.
  Legacy stores without the reserved `.signed` suffix or `authority.json`
  retain decision validation without operator authentication. Existing data
  is never imported by enrollment. Preserve the original store and policy.
- To stop using the integration, remove only the added MCP entries, unset
  the Hermes variable and restart the affected hosts. Retain private files
  according to your backup policy. Do not point older writers at a signed
  store. They lack the signature gate.

## Verification

```bash
python3 -m pip install -e '.[dev,identity]'
python3 -m pytest -q tests/test_local_identity.py tests/test_provider*.py \
  tests/test_p4_m0*.py tests/test_r8*.py
```

[Integration tests](../tests/test_local_identity.py) create temporary keys
and stores, exercise the MCP SDK over stdio and check signature, session,
scope, revocation and replay behavior. They do not require host logins or
model calls. Tests that need optional packages skip when those are absent.
