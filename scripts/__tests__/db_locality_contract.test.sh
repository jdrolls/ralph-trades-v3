#!/usr/bin/env bash
# issue #1344 — DB-locality contract guard (gotcha #107, follow-up to #1303/PR #1316).
#
# Two layers:
#   1. A hermetic repo sweep: no script may decide "is the DB local?" from hostname
#      ALONE. ralph-live's hostname is `vps-20eea485`, so a hostname-only gate never
#      selects the local branch in production; the script then shells out to `ssh dora`
#      ON THE BOX, where that name does not resolve, and dies. Every locality gate must
#      also honor RALPH_DB_LOCAL, which the owning systemd unit sets.
#   2. A behavioural stub harness for scripts/check_runtime_privileges.ts — the instance
#      #1344 fixed. Stub `ssh` and `psql` onto PATH and prove RALPH_DB_LOCAL=1 takes the
#      LOCAL branch (never invokes ssh) while the unset case still takes the ssh
#      fallback. A grep alone cannot prove the branch actually flips; PR #1316 shipped
#      the same class of bug because it was only ever exercised from the Mac, where the
#      ssh branch happens to work.
#
# Contacts no database, host, or systemd. Safe to run anywhere.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SELF_REL="scripts/__tests__/db_locality_contract.test.sh"
CHECKER="$REPO_ROOT/scripts/check_runtime_privileges.ts"
CONSEQUENCE="the deployed unit takes the ssh branch on the box itself, where no 'dora' alias resolves → the check dies with a CONNECTION ERROR and the drift it guards goes undetected (#1303, #1344)"
PASS=0

ok() { echo "  ✓ $*"; PASS=$((PASS + 1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }

# ---------------------------------------------------------------------------
# Layer 1 — repo sweep: every hostname-vs-dora comparison must carry RALPH_DB_LOCAL
# ---------------------------------------------------------------------------

# Matches both dialects in use:
#   TS   — hostname() === 'dora'
#   bash — "$(hostname)" == "dora"
LOCALITY_RE='hostname.*==.*['"'"'"]dora['"'"'"]'

OFFENDERS=""
while IFS= read -r hit; do
    [[ -z "$hit" ]] && continue
    # This guard's own source carries the pattern in its regex and prose.
    [[ "$hit" == "$SELF_REL:"* ]] && continue
    # A compliant gate names RALPH_DB_LOCAL on the same line as the hostname test.
    [[ "$hit" == *RALPH_DB_LOCAL* ]] && continue
    OFFENDERS+="$hit"$'\n'
done < <(cd "$REPO_ROOT" && grep -rnE "$LOCALITY_RE" scripts/ 2>/dev/null || true)

if [[ -n "${OFFENDERS//[[:space:]]/}" ]]; then
    die "hostname-only DB-locality gate(s) found — $CONSEQUENCE
$(printf '%s' "$OFFENDERS" | sed 's/^/    /')
  Fix: test RALPH_DB_LOCAL first, e.g. \`process.env.RALPH_DB_LOCAL === '1' || hostname() === 'dora'\`
       (TS) or \`[[ \"\${RALPH_DB_LOCAL:-0}\" == \"1\" || \"\$(hostname)\" == \"dora\" ]]\` (bash),
       and set Environment=RALPH_DB_LOCAL=1 in the owning systemd unit."
fi
ok "no hostname-only DB-locality gate remains under scripts/"

# The three known locality gates must each still carry the contract, so a future
# edit that drops RALPH_DB_LOCAL entirely (rather than reverting to hostname-only)
# also trips this guard.
for rel in scripts/check_runtime_privileges.ts scripts/schema-snapshot-refresh.ts scripts/check_migrations_applied.sh; do
    [[ -f "$REPO_ROOT/$rel" ]] \
        || die "$rel is missing — the locality-contract inventory in this guard is stale; update it or restore the file"
    grep -q 'RALPH_DB_LOCAL' "$REPO_ROOT/$rel" \
        || die "$rel no longer honors RALPH_DB_LOCAL — $CONSEQUENCE"
done
ok "all three known locality gates honor RALPH_DB_LOCAL"

# ---------------------------------------------------------------------------
# Layer 2 — behavioural stub harness for check_runtime_privileges.ts
# ---------------------------------------------------------------------------

[[ -f "$CHECKER" ]] || die "scripts/check_runtime_privileges.ts is missing — nothing to verify"

if ! command -v bun >/dev/null 2>&1; then
    echo "  ⚠ bun not on PATH — skipping the behavioural stub harness (sweep assertions above still ran)"
    echo "PASS ($PASS assertions, stub harness skipped)"
    exit 0
fi

STUB_DIR="$(mktemp -d)"
trap 'rm -rf "$STUB_DIR"' EXIT
SSH_MARKER="$STUB_DIR/ssh-was-called"

# Stub psql: every query this checker runs is a boolean predicate, a single-column
# list, or pg_get_serial_sequence. `t` is a valid answer to all of them, so a clean
# run exits 0 without touching a database.
cat >"$STUB_DIR/psql" <<'STUB'
#!/usr/bin/env bash
cat >/dev/null    # drain the SQL fed on stdin
echo t
STUB

# Stub ssh: records that the remote branch was taken, then fails the way the real
# on-box failure does (unresolvable host).
cat >"$STUB_DIR/ssh" <<STUB
#!/usr/bin/env bash
echo "ssh \$*" >>"$SSH_MARKER"
echo "ssh: Could not resolve hostname dora" >&2
exit 255
STUB

chmod +x "$STUB_DIR/psql" "$STUB_DIR/ssh"

run_checker() {
    # RALPH_PRIV_CHECK_PSQL must stay unset — it bypasses the locality gate entirely.
    env -u RALPH_PRIV_CHECK_PSQL PATH="$STUB_DIR:$PATH" "$@" \
        bun "$CHECKER" >"$STUB_DIR/out" 2>&1
}

# Case A — RALPH_DB_LOCAL=1 must take the LOCAL branch: exit 0, ssh never invoked.
rm -f "$SSH_MARKER"
if ! run_checker RALPH_DB_LOCAL=1; then
    die "with RALPH_DB_LOCAL=1 the checker did not exit 0 against a local-psql stub — $CONSEQUENCE
$(sed 's/^/    /' "$STUB_DIR/out")"
fi
[[ ! -e "$SSH_MARKER" ]] \
    || die "with RALPH_DB_LOCAL=1 the checker still shelled out via ssh — $CONSEQUENCE
$(sed 's/^/    /' "$SSH_MARKER")"
ok "RALPH_DB_LOCAL=1 selects local psql and never invokes ssh"

# Case B — without the flag, the ssh fallback must survive (so the Mac path keeps
# working). Skipped on a box actually named `dora`, where the legacy hostname
# fallback legitimately selects local psql.
if [[ "$(hostname)" == "dora" ]]; then
    ok "ssh-fallback case skipped — this host IS named 'dora' (legacy fallback correctly selects local psql)"
else
    rm -f "$SSH_MARKER"
    run_checker RALPH_DB_LOCAL=0 && die "without RALPH_DB_LOCAL the checker exited 0 despite the ssh stub failing — the ssh fallback was silently dropped or its failure is being swallowed"
    [[ -e "$SSH_MARKER" ]] \
        || die "without RALPH_DB_LOCAL the checker never invoked ssh — the legacy remote fallback was dropped, so runs from the Mac can no longer reach ralph-live"
    ok "unset RALPH_DB_LOCAL retains the ssh fallback (off-box runs still work)"
fi

echo "PASS ($PASS assertions)"
