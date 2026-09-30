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
also requires the expected count and digest from separate trusted context; it
does not treat a list hashed by the same payload as its own expected value.

After verifying the signed capture against the locked current claim, exact
reserved scope, pre-action observation, and fresh risk/grant/lease state, the
database function derives the immutable terminalizer `attempt_context` row from
the signed payload. No caller-supplied context fields are used for that insert.
The capture remains read-only evidence; this insert does not issue a dispatch
permit, report action completion, attest to queue drain, or enable
`COPIER_REPAIR`. Key rows are not seeded and this source preparation does not
yet include the AddOn key-custody integration or a typed synchronous copier
executor. Until both are independently implemented and reviewed, the ingestion
function has no usable signing key and the capability remains unavailable.
Unknown or late UI callbacks remain unresolved; no claim-age timer is treated
as proof of drain.

The disposable PostgreSQL suite applies this migration twice after the v2
terminal receipt migration. It verifies signature interoperability, claim and
observation binding, one-use replay behavior, and that the capability role
cannot read or insert native keys. It never calls a live database or host.
