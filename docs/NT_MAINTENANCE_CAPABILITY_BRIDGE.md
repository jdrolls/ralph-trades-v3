# Attended recovery maintenance bridge

This forward migration connects the existing attended close/launch verifier to
the durable maintenance admission gate. Installation alone returns no positive
acknowledgement. It seeds no inventory, key, proof, hold, authorization or service.
Apply only after independent complete-diff and security review of the combined
provider, lifecycle reconciler and recovery source. No deployment trigger or
unattended recovery path is added.

## Independent trust anchor and evidence

The database administrator must first enroll a complete audited entry-path
inventory in `production_maintenance_inventory`. Its only supported producer set
is exactly one registered `ralph-live-entry` producer on `nt-windows`, including
its dedicated role and exact registration timestamp. Additional producers,
unsafe roles or registration changes make this implementation refuse; extend
this closed scope through review before using a larger deployment.

Enrollment records the deployed Git commit, deployed source-tree digest, complete
inventory artifact digest and external-entry enforcement artifact digest. These
are actual private evidence artifacts verified independently against deployed
files and runtime identities, not names invented by a coordinator. The complete
inventory must cover every entry path, including direct scripts, alternate
provider methods, copier-generated entries, native/manual NinjaTrader input and
third-party senders. Registered producer count alone is not completeness proof.

The fixed external boundary type is
`native_entry_disabled_and_external_senders_denied`. Its artifact must establish
persistent denial of entries outside the registered admission path throughout the
hold, including provider/host restart and connection loss. It must preserve
exit, cancellation and monitoring. Desktop reservation, a screenshot, operator
absence, a process being stopped, or an API acknowledgement does not establish
this boundary. **That enforcement and its actual deployment evidence have not
been supplied by this patch. Do not enroll a positive inventory without them.**

A separate verifier authenticates as `ralph_nt_containment_verifier` and holds its
own per-inventory 32-byte HMAC key. Neither coordinator, capability issuer,
observer, entry producer nor maintenance owner receives that key or login. The
migration creates an isolated NOLOGIN/NOINHERIT role; administrator provisioning
of authentication and the protected enrollment remains explicit. Enrollment and
binding tables are append-only, RLS-enabled and unavailable to runtime roles.
Inventory revocation is append-only and takes effect at the next verifier read.

The verifier publishes a closed signed proof identifying the exact incident,
owner, hold, strictly increasing generation, inventory, deployed hashes, runtime
host/boot UUID/PID/start time, actual producer DB role and producer-set digest.
It signs observed facts from its independent inspection. The publication API
checks that the hold was requested for that owner, is active and drained, and
that the incident is open, actionable, monitoring-only and NinjaTrader unhealthy.
The independent verifier's signature binds the owner to that exact incident and
hold; the freely supplied `requested_by` string alone is insufficient authority.

The canonical signature is HMAC-SHA256 over `canonical_bytes(proof)` in
`maintenance_containment_proof.py`: a versioned domain followed by every string
value ordered by ASCII field name and separated by `|`. Fields cannot contain
`|`, booleans, extras or omissions. `publish(verifier_connection, proof, signature)`
uses the real psycopg2 transport and leaves transaction commit to its caller. It
does not produce observations, sign guessed facts or retimestamp evidence.
Configure the verifier connection with a three-second statement timeout and
one-second lock timeout, matching the attended coordinator's bounded DB profile.

The producer digest is SHA256 of UTF-8 PostgreSQL JSONB text returned by
`production_maintenance_current_producers()`. The administrator/verifier must
obtain that exact protected snapshot; do not reproduce PostgreSQL JSONB key
ordering with an arbitrary JSON serializer. The inventory stores the same JSONB
snapshot. The helper is executable only by the registry owner, so independent
inspection requires a protected export alongside actual deployment evidence.

## Read and renewal semantics

Publication must be within five seconds of observation; the signed proof expires
within 120 seconds. The existing coordinator calls
`production_capability_verify_maintenance_hold(incident, owner)` through its
registry-owner connection. The function acquires the same host advisory lock as
admission/hold operations, and a shared producer-table lock because the existing
registration function does not acquire the host lock. It verifies the exact
current registration snapshot, zero open admissions, active unreleased hold,
unchanged incident eligibility, proof lifetime and inventory revocation.

The returned `observed_at` describes this current database containment read.
Original proof observation/expiry fields remain unchanged in the response and
audit history. No broker, account, position or working-order observation is
refreshed. Existing outage code still requires exact hold ID/generation and its
immutable preclose broker evidence. Releasing the hold or changing registration
immediately prevents a positive result.

Fresh independently observed proof may append a higher generation for the same
incident/owner/hold. Old rows remain immutable, old generations cease matching
outage proofs, and duplicate/reordered proof publication fails. A hold cannot
transfer to another incident or owner. Expired proof makes recovery NOT_READY;
it never releases the hold or admits new entries. This bridge has no release
operation and process readiness provides no release authority.

## Validation and remaining deployment prerequisites

The disposable PostgreSQL suite uses actual migrations and stock psycopg2,
including isolated verifier login, HMAC verification, missing evidence, changed
producer set/registration, wrong owner, open admissions, released holds, closed
incidents, revocation, replay, renewal, expiry and immutable history. Its incident
table uses the existing incident migration's actual DDL. Other provider/host
observations in tests are fixtures, not live containment evidence.

The typed order-lifecycle reconciler is integrated in this branch and must be
reviewed together with the bridge before deployment. The combined PostgreSQL
test proves that free-form reconciliation is denied and an exact bound terminal
receipt permits drainage before bridge publication. Lifecycle payload hashing
uses built-in `pg_catalog.sha256`, avoiding an assumption that the separately
protected `pgcrypto` extension lives in `public`. Actual complete
inventory, persistent external/native entry enforcement, deployed SHA and process
identity evidence, protected verifier provisioning, clock synchronization and an
attended console recording remain prerequisites. No production database or host
was touched during this work.

Run the PostgreSQL script suites separately from engine test collection: the
engine's database guard rejects the disposable script fixtures' database names.
Do not disable the guard globally. The local provider dependencies are installed
in an isolated test virtual environment, and existing deprecation warnings remain.
