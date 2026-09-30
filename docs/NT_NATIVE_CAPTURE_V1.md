# #1617 native capture v1 source preparation

`copier_native_capture_v1.py` and `migrate_2026-09-30_1617_native_capture_v1.sql`
define a separate, signed native pre-action capture. The capture is tied to the
already claimed intent, execution claim, pre-action observation, grant, lease,
plan digests, and current native process identity. PostgreSQL verifies the
signature against a distinct owner-provisioned native key and stores the
sanitized payload append-only. The capability role cannot read or provision
native key material.

The v1 payload carries only fixed identities, digests, bounded counts, fixed
booleans, and timestamps. It carries no UI labels, window strings, account
names, exception text, or credentials. The source-roster digest is evidence
from the pinned in-process observer's independently sampled native
`Account.All` source set and its full WPF row-set comparison. The capture parser
does not accept account names or a caller-provided expected roster. The guarded
database function derives the initial attempt-context roster commitment only
from this authenticated pre-action capture; any later terminal capture must
match that immutable commitment. The standalone Python verifier separately
requires expected values from its caller and never derives them from the same
payload.
The roster digest matches the post-action v2 canonical model. It contains the
fixed target member `{"identity":"SimRalph-147","kind":"target"}` and each
non-target account as `{"identity":"<opaque hex>","kind":"other"}`. A
non-target identity is HMAC-SHA256 over the domain tag
`copier-observer-post-action-v2/other-identity`, durable intent ID, execution
claim ID, attempt nonce, and native account name, separated by NUL bytes. The
members are sorted by `kind` and `identity`; compact UTF-8 JSON with sorted
object keys is then SHA-256 hashed. This keeps the roster comparable across
pre- and post-action snapshots within one claim without emitting native names
or stable cross-attempt identifiers.

The AddOn reads its actual `Assembly.GetExecutingAssembly()` location hash and
manifest-module MVID and checks them against a protected owner-installed
activation receipt. Its source digest and the receipt digest are signed in the
capture. The guarded ingestion compares all four AddOn artifact fields against
the owner-enrolled native key row before appending the capture. No artifact
hash or MVID is hardcoded as the current compiled AddOn identity.

After verifying the signed capture against the locked current claim, exact
reserved scope, pre-action observation, and fresh risk/grant/lease state, the
database function derives the immutable terminalizer `attempt_context` row from
the signed payload. No caller-supplied context fields are used for that insert.
The capture remains read-only evidence; this insert does not issue a dispatch
permit, report action completion, attest to queue drain, or enable
`COPIER_REPAIR`. Key rows and activation receipts are not seeded. The source
defines protected key and build-receipt validation, but provisioning and the
typed synchronous copier executor remain separate reviewed gates. The
capability remains unavailable.
Unknown or late UI callbacks remain unresolved; no claim-age timer is treated
as proof of drain.

The disposable PostgreSQL suite applies this migration twice after the v2
terminal receipt migration. It verifies signature interoperability, claim and
observation binding, revoked pre-action key rejection and row-lock protection
against concurrent revocation, one-use replay behavior, and that the
capability role cannot read or insert native keys. It also checks that a v2
terminal receipt uses the roster commitment inserted by signed native capture.
It never calls a live database or host.
