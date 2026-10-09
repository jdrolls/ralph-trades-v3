#!/usr/bin/env bash
# nt_addon_parity.test.sh — stub harness for the NinjaScript drift detector (#1534).
#
# `bash -n` and grep prove a line exists; they do not prove control flow reaches
# it. This harness runs the REAL checker and the REAL wrapper inside a scratch
# git tree with stubbed ssh and a stubbed notify.sh, and asserts the behaviour
# that actually matters:
#   1. a synthetic in-parity state exits 0 and sends NOTHING (no alert fatigue)
#   2. a drifted deployed source exits 1 and fires exactly one WARNING alert
#   3. the alert names the drifted file AND the deployed ADDON_VERSION
#   4. a hand-patch (content moved, ADDON_VERSION did not) reports the stale
#      version string as a SECOND, distinct finding
#   5. an unreachable box is a LOUD operational failure, never a silent pass
#   6. line-ending / BOM differences alone are NOT drift (transport artifacts)
#   7. an untracked addon on the box, and a tracked addon missing from it, are
#      both reported
#   8. the wrapper alerts through scripts/notify.sh, never a fresh curl
#   9. the checker never mutates the deployed state it read
#  14. an UNDEPLOYED_BY_DESIGN addon (#2156 item 6) absent from the box is not
#      missing_on_box, but still reports drift if a copy lands on the box
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CHECKER="$REPO_ROOT/scripts/nt_addon_parity.py"
WRAPPER="$REPO_ROOT/scripts/nt-addon-parity-wrapper.sh"
PASS=0
FAIL=0

pass() { echo "  ✓ $1"; PASS=$((PASS + 1)); }
fail() { echo "  ✗ $1"; FAIL=$((FAIL + 1)); }

[[ -f "$CHECKER" ]] || { echo "✗ checker missing: $CHECKER"; exit 1; }
[[ -f "$WRAPPER" ]] || { echo "✗ wrapper missing: $WRAPPER"; exit 1; }

SCRATCH="$(mktemp -d)"
trap 'rm -rf "$SCRATCH"' EXIT

# ── scratch repo: two tracked addons, committed so a git ref exists ──────────
TREE="$SCRATCH/repo"
mkdir -p "$TREE/services/nt-webhook" "$TREE/scripts"
cat > "$TREE/services/nt-webhook/AlphaExporter.cs" <<'CS'
// AlphaExporter.cs — NinjaTrader 8 AddOn
namespace NinjaTrader.NinjaScript.AddOns
{
    public class AlphaExporter
    {
        private const string ADDON_VERSION = "v2026-08-01-alpha";
        private void Run() { /* merged behaviour */ }
    }
}
CS
cat > "$TREE/services/nt-webhook/BetaExporter.cs" <<'CS'
// BetaExporter.cs — NinjaTrader 8 AddOn
namespace NinjaTrader.NinjaScript.AddOns
{
    public class BetaExporter
    {
        private const string ADDON_VERSION = "v2026-08-02-beta";
    }
}
CS
# Tracked but intentionally undeployed (#1617 / #2156 item 6) — must be exempt
# from missing_on_box only.
cat > "$TREE/services/nt-webhook/RalphCopierNativeObserver.cs" <<'CS'
// RalphCopierNativeObserver.cs — review candidate, not deployed
namespace NinjaTrader.NinjaScript.AddOns
{
    public sealed class RalphCopierNativeObserver { }
}
CS
cp "$CHECKER" "$TREE/scripts/nt_addon_parity.py"
cp "$WRAPPER" "$TREE/scripts/nt-addon-parity-wrapper.sh"
chmod +x "$TREE/scripts/nt-addon-parity-wrapper.sh"

git -C "$TREE" init -q
git -C "$TREE" config user.email "harness@example.com"
git -C "$TREE" config user.name "harness"
git -C "$TREE" add -A
git -C "$TREE" commit -qm "scratch addons"
git -C "$TREE" branch -M main

# A REACHABLE origin, so the wrapper's `git fetch origin main` actually succeeds.
# Without one every wrapper case below would exercise the fetch-FAILURE path while
# claiming to test the normal one — which is exactly how the stale-baseline
# silent-pass survived review the first time.
ORIGIN="$SCRATCH/origin.git"
git init -q --bare "$ORIGIN"
# Point the bare HEAD at main; `git init --bare` may default to master, and a
# clone of a bare repo whose HEAD names a missing branch checks out NOTHING —
# which would make the origin-advance below a silent no-op.
git -C "$ORIGIN" symbolic-ref HEAD refs/heads/main
git -C "$TREE" remote add origin "$ORIGIN"
git -C "$TREE" push -q origin main
git -C "$TREE" fetch origin main -q

# notify.sh stub — records every delivery so "sent nothing" is checkable.
NOTIFY_LOG="$SCRATCH/notify.log"
# Alert bodies are multi-line, so the stub flattens each delivery onto ONE line
# — otherwise "how many alerts fired" and "how many lines were logged" diverge.
cat > "$TREE/scripts/notify.sh" <<STUB
#!/bin/bash
printf '%s\n' "\$*" | tr '\n' ' ' >> "$NOTIFY_LOG"
printf '\n' >> "$NOTIFY_LOG"
exit 0
STUB
chmod +x "$TREE/scripts/notify.sh"

run_checker() {
    python3 "$CHECKER" --repo-dir "$TREE" --ref HEAD "$@" 2>&1
}

# ── 1. synthetic in-parity state: silent, exit 0 ────────────────────────────
BOX_PARITY="$SCRATCH/box-parity"
mkdir -p "$BOX_PARITY"
cp "$TREE/services/nt-webhook/"*.cs "$BOX_PARITY/"
OUT="$(run_checker --deployed-dir "$BOX_PARITY")"; RC=$?
if [[ "$RC" -eq 0 ]] && ! grep -q '^DRIFT:' <<< "$OUT"; then
    pass "in-parity state exits 0 with no DRIFT lines"
else
    fail "in-parity state should be silent (rc=$RC): $OUT"
fi

# ── 6. BOM + CRLF alone are transport artifacts, not drift ──────────────────
BOX_EOL="$SCRATCH/box-eol"
mkdir -p "$BOX_EOL"
python3 - "$TREE/services/nt-webhook" "$BOX_EOL" <<'PY'
import pathlib, sys
src, dst = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
for path in src.glob("*.cs"):
    data = path.read_bytes().replace(b"\n", b"\r\n")
    (dst / path.name).write_bytes(b"\xef\xbb\xbf" + data + b"\r\n")
PY
OUT="$(run_checker --deployed-dir "$BOX_EOL")"; RC=$?
if [[ "$RC" -eq 0 ]]; then
    pass "BOM + CRLF differences alone are not reported as drift"
else
    fail "BOM/CRLF normalization failed — detector would fire forever (rc=$RC): $OUT"
fi

# ── 2/3. real drift: exit 1, names the file and the DEPLOYED version ────────
BOX_DRIFT="$SCRATCH/box-drift"
mkdir -p "$BOX_DRIFT"
cp "$TREE/services/nt-webhook/"*.cs "$BOX_DRIFT/"
sed -i 's/v2026-08-01-alpha/v2026-05-13-stale/; s|/\* merged behaviour \*/|/* three merged fixes missing */|' \
    "$BOX_DRIFT/AlphaExporter.cs"
OUT="$(run_checker --deployed-dir "$BOX_DRIFT")"; RC=$?
if [[ "$RC" -eq 1 ]] && grep -q '^DRIFT: AlphaExporter.cs kind=content_drift' <<< "$OUT"; then
    pass "content drift exits 1 and names the drifted file"
else
    fail "content drift not detected (rc=$RC): $OUT"
fi
if grep -q 'deployed_version=v2026-05-13-stale' <<< "$OUT" && grep -q 'repo_version=v2026-08-01-alpha' <<< "$OUT"; then
    pass "drift line carries the deployed ADDON_VERSION (unreadable outside the NT GUI)"
else
    fail "drift line omits the deployed ADDON_VERSION: $OUT"
fi
if grep -q '^OK: BetaExporter.cs' <<< "$OUT"; then
    pass "the in-parity sibling is still reported OK, not swept into the drift"
else
    fail "in-parity sibling missing from output: $OUT"
fi

# ── 4. hand-patch: content moved, ADDON_VERSION did not ─────────────────────
BOX_HANDPATCH="$SCRATCH/box-handpatch"
mkdir -p "$BOX_HANDPATCH"
cp "$TREE/services/nt-webhook/"*.cs "$BOX_HANDPATCH/"
sed -i 's|/\* merged behaviour \*/|/* hand-patched on the box, version untouched */|' \
    "$BOX_HANDPATCH/AlphaExporter.cs"
OUT="$(run_checker --deployed-dir "$BOX_HANDPATCH")"; RC=$?
if [[ "$RC" -eq 1 ]] \
   && grep -q '^DRIFT: AlphaExporter.cs kind=content_drift' <<< "$OUT" \
   && grep -q '^DRIFT: AlphaExporter.cs kind=version_false_parity' <<< "$OUT"; then
    pass "a hand-patch reads as TWO distinct failures (content drift + false version)"
else
    fail "hand-patch did not produce a version_false_parity finding (rc=$RC): $OUT"
fi

# ── 7. untracked on box / missing from box ──────────────────────────────────
BOX_EXTRA="$SCRATCH/box-extra"
mkdir -p "$BOX_EXTRA"
cp "$TREE/services/nt-webhook/AlphaExporter.cs" "$BOX_EXTRA/"
printf '// GammaExporter.cs\nprivate const string ADDON_VERSION = "v2026-01-01-unknown";\n' > "$BOX_EXTRA/GammaExporter.cs"
OUT="$(run_checker --deployed-dir "$BOX_EXTRA")"; RC=$?
if [[ "$RC" -eq 1 ]] \
   && grep -q '^DRIFT: BetaExporter.cs kind=missing_on_box' <<< "$OUT" \
   && grep -q '^DRIFT: GammaExporter.cs kind=untracked_on_box' <<< "$OUT"; then
    pass "a tracked addon missing from the box and an untracked addon on it both report"
else
    fail "inventory drift not detected (rc=$RC): $OUT"
fi

# ── 14. undeployed-by-design addon: absent is fine, present-and-drifted is not
BOX_NO_OBSERVER="$SCRATCH/box-no-observer"
mkdir -p "$BOX_NO_OBSERVER"
cp "$TREE/services/nt-webhook/"*.cs "$BOX_NO_OBSERVER/"
rm "$BOX_NO_OBSERVER/RalphCopierNativeObserver.cs"
OUT="$(run_checker --deployed-dir "$BOX_NO_OBSERVER")"; RC=$?
if [[ "$RC" -eq 0 ]] && ! grep -q 'RalphCopierNativeObserver.cs kind=missing_on_box' <<< "$OUT" \
   && grep -q '^SKIP: RalphCopierNativeObserver.cs undeployed_by_design' <<< "$OUT"; then
    pass "an undeployed-by-design addon absent from the box is not missing_on_box"
else
    fail "undeployed-by-design addon reported missing (rc=$RC): $OUT"
fi
BOX_OBSERVER_DRIFT="$SCRATCH/box-observer-drift"
mkdir -p "$BOX_OBSERVER_DRIFT"
cp "$TREE/services/nt-webhook/"*.cs "$BOX_OBSERVER_DRIFT/"
sed -i 's/{ }/{ int handPatched; }/' "$BOX_OBSERVER_DRIFT/RalphCopierNativeObserver.cs"
OUT="$(run_checker --deployed-dir "$BOX_OBSERVER_DRIFT")"; RC=$?
if [[ "$RC" -eq 1 ]] && grep -q '^DRIFT: RalphCopierNativeObserver.cs kind=content_drift' <<< "$OUT"; then
    pass "an undeployed-by-design addon that DOES land on the box still reports drift"
else
    fail "drift on a present undeployed-by-design addon was hidden (rc=$RC): $OUT"
fi
BOX_MISSING_OBS="$SCRATCH/box-missing-observer-and-beta"
mkdir -p "$BOX_MISSING_OBS"
cp "$TREE/services/nt-webhook/AlphaExporter.cs" "$BOX_MISSING_OBS/"
OUT="$(run_checker --deployed-dir "$BOX_MISSING_OBS")"; RC=$?
if [[ "$RC" -eq 1 ]] && grep -q '^DRIFT: BetaExporter.cs kind=missing_on_box' <<< "$OUT" \
   && ! grep -q 'RalphCopierNativeObserver.cs kind=missing_on_box' <<< "$OUT"; then
    pass "the exclusion is exactly scoped — other tracked addons still report missing_on_box"
else
    fail "exclusion scope wrong (rc=$RC): $OUT"
fi

# ── 9. the checker never mutates what it read ───────────────────────────────
BEFORE="$(cd "$BOX_DRIFT" && md5sum ./*.cs | sort)"
run_checker --deployed-dir "$BOX_DRIFT" > /dev/null
AFTER="$(cd "$BOX_DRIFT" && md5sum ./*.cs | sort)"
if [[ "$BEFORE" == "$AFTER" ]]; then
    pass "deployed sources are untouched — the check is read-only"
else
    fail "checker mutated the deployed sources"
fi

# ── 5. unreachable box: loud operational failure, never a silent pass ───────
FAKE_SSH="$SCRATCH/ssh-fail"
cat > "$FAKE_SSH" <<'STUB'
#!/bin/bash
echo "ssh: connect to host nt-windows port 22: No route to host" >&2
exit 255
STUB
chmod +x "$FAKE_SSH"
OUT="$(run_checker --ssh-bin "$FAKE_SSH" --nt-host nt-windows)"; RC=$?
if [[ "$RC" -eq 2 ]] && grep -q 'status=operational_failure' <<< "$OUT"; then
    pass "an unreachable box exits 2 as an operational failure"
else
    fail "unreachable box did not fail loudly (rc=$RC): $OUT"
fi

# ── wrapper: end-to-end alert routing through the notify chokepoint ─────────
wrapper_run() {
    : > "$NOTIFY_LOG"
    NT_ADDON_PARITY_LOG="$SCRATCH/wrapper.log" \
    NT_ADDON_PARITY_LOCK="$SCRATCH/wrapper.lock" \
    NT_ADDON_PARITY_REF=HEAD \
        bash "$TREE/scripts/nt-addon-parity-wrapper.sh" "$@" > "$SCRATCH/wrapper.out" 2>&1
}

# 1 (wrapper axis) — in-parity run sends nothing at all.
wrapper_run --deployed-dir "$BOX_PARITY" --ref HEAD; RC=$?
if [[ "$RC" -eq 0 ]] && [[ ! -s "$NOTIFY_LOG" ]]; then
    pass "wrapper: in-parity run exits 0 and sends no Telegram"
else
    fail "wrapper: in-parity run alerted or failed (rc=$RC, notify=$(cat "$NOTIFY_LOG"))"
fi

# 2/3/8 (wrapper axis) — drift fires exactly one WARNING through notify.sh.
wrapper_run --deployed-dir "$BOX_DRIFT" --ref HEAD; RC=$?
NOTIFY_COUNT="$(wc -l < "$NOTIFY_LOG" | tr -d ' ')"
if [[ "$RC" -eq 1 ]] && [[ "$NOTIFY_COUNT" == "1" ]]; then
    pass "wrapper: drift exits 1 and sends exactly one alert"
else
    fail "wrapper: expected one alert on drift (rc=$RC, count=$NOTIFY_COUNT)"
fi
if grep -q -- '--severity WARNING' "$NOTIFY_LOG"; then
    pass "wrapper: drift alert is WARNING (INFO/DIGEST would batch and never reach a phone)"
else
    fail "wrapper: drift alert severity is not WARNING: $(cat "$NOTIFY_LOG")"
fi
if grep -q 'AlphaExporter.cs' "$NOTIFY_LOG" && grep -q 'v2026-05-13-stale' "$NOTIFY_LOG"; then
    pass "wrapper: alert body names the drifted file and its deployed ADDON_VERSION"
else
    fail "wrapper: alert body missing file or deployed version: $(cat "$NOTIFY_LOG")"
fi
# Comments are exempt — the wrapper's header cites the chokepoint rule by name.
if grep -vE '^\s*#' "$WRAPPER" | grep -qE 'api\.telegram\.org'; then
    fail "wrapper: writes a raw api.telegram.org curl instead of using notify.sh"
else
    pass "wrapper: alerting goes through the notify.sh chokepoint, no inline curl"
fi

# 5 (wrapper axis) — an unreachable box still pages; silence would be the bug.
wrapper_run --ssh-bin "$FAKE_SSH" --nt-host nt-windows --ref HEAD; RC=$?
if [[ "$RC" -eq 2 ]] && grep -q -- '--severity WARNING' "$NOTIFY_LOG" && grep -q 'UNKNOWN' "$NOTIFY_LOG"; then
    pass "wrapper: an unreachable box pages that deployed state is UNKNOWN, not clean"
else
    fail "wrapper: unreachable box did not page (rc=$RC, notify=$(cat "$NOTIFY_LOG"))"
fi

# gotcha #81 — a non-zero checker exit must be CAPTURED, not swallowed by set -e.
if grep -q 'EXIT_CODE=\$?' "$WRAPPER"; then
    pass "wrapper: checker exit code is captured with the || EXIT_CODE=\$? pattern"
else
    fail "wrapper: no captured-exit pattern — set -e would abort before the alert"
fi

# ── 10. a baseline that could not be refreshed may NEVER report parity ───────
# The wrapper compares the box against `origin/main`. A FAILED `git fetch` does
# not make that ref unresolvable — it makes it STALE, and a stale ref resolves
# perfectly. So a box matching last week's main would exit 0 and stay silent
# while being genuinely behind: this issue's own failure mode (a green signal
# nobody verified), one layer up. Reproduce it exactly: move origin ahead, leave
# the local remote-tracking ref behind, break the fetch, and deploy the STALE
# content to the box.
#
# Control first: the same in-parity state with a WORKING fetch must still be
# silent, so the assertion below is about the stale baseline and not about
# `--ref origin/main` merely being stricter than `--ref HEAD`.
wrapper_run --deployed-dir "$BOX_PARITY" --ref origin/main; RC=$?
if [[ "$RC" -eq 0 ]] && [[ ! -s "$NOTIFY_LOG" ]]; then
    pass "wrapper: in-parity against a FRESHLY FETCHED origin/main is silent (control)"
else
    fail "wrapper: control run alerted or failed (rc=$RC, notify=$(cat "$NOTIFY_LOG"))"
fi

# Advance origin without letting $TREE see it, then break the fetch.
CLONE="$SCRATCH/advancer"
git clone -q --branch main "$ORIGIN" "$CLONE"
git -C "$CLONE" config user.email "harness@example.com"
git -C "$CLONE" config user.name "harness"
sed -i 's/v2026-08-01-alpha/v2026-08-09-alpha-merged/' "$CLONE/services/nt-webhook/AlphaExporter.cs"
git -C "$CLONE" commit -qam "advance main past the box"
git -C "$CLONE" push -q origin main
git -C "$TREE" remote set-url origin "$SCRATCH/does-not-exist.git"

# The setup is the whole test — assert it actually took. A no-op advance (empty
# clone, failed push) would leave the local ref equal to real main and the case
# below would pass for the wrong reason.
STALE_REF="$(git -C "$TREE" rev-parse origin/main)"
TRUE_MAIN="$(git -C "$ORIGIN" rev-parse main)"
if [[ "$STALE_REF" != "$TRUE_MAIN" ]]; then
    pass "setup: origin advanced to ${TRUE_MAIN:0:8} while the local ref is stale at ${STALE_REF:0:8}"
else
    fail "setup: origin never advanced (both at ${STALE_REF:0:8}) — the stale-baseline case would be vacuous"
fi
if ! git -C "$TREE" fetch origin main -q 2>/dev/null; then
    pass "setup: the fetch is genuinely broken, so the wrapper cannot refresh the baseline"
else
    fail "setup: fetch still succeeds — the wrapper would refresh and the case would be vacuous"
fi

# $BOX_PARITY still holds the OLD content — it matches $TREE's stale
# origin/main exactly, and does NOT match what is really on main now.
wrapper_run --deployed-dir "$BOX_PARITY" --ref origin/main; RC=$?
if [[ "$RC" -ne 0 ]] && [[ -s "$NOTIFY_LOG" ]]; then
    pass "wrapper: an unrefreshable baseline never reports parity — it pages instead"
else
    fail "wrapper: SILENT PASS against a stale baseline (rc=$RC, notify=$(cat "$NOTIFY_LOG"))"
fi
if grep -q -- '--severity WARNING' "$NOTIFY_LOG" && grep -qi 'NOT REFRESHED\|UNVERIFIED' "$NOTIFY_LOG"; then
    pass "wrapper: the stale-baseline page is WARNING and says the parity is UNVERIFIED"
else
    fail "wrapper: stale-baseline alert is wrong severity or wording: $(cat "$NOTIFY_LOG")"
fi
# Restore the reachable origin so any case added after this one is unaffected.
git -C "$TREE" remote set-url origin "$ORIGIN"

# ── 11. a FAILING notifier must not crash the job, but must not be silent ────
# The house rule is that a Telegram outage never takes down the job that alerts
# — but swallowed without a trace, a broken notifier turns this into a check
# that runs, finds drift, and says nothing: the exact thing #1534 replaces.
cp "$TREE/scripts/notify.sh" "$SCRATCH/notify-ok.sh"
cat > "$TREE/scripts/notify.sh" <<'STUB'
#!/bin/bash
exit 7
STUB
chmod +x "$TREE/scripts/notify.sh"
wrapper_run --deployed-dir "$BOX_DRIFT" --ref HEAD; RC=$?
if [[ "$RC" -eq 1 ]]; then
    pass "wrapper: a failing notifier does not crash the run (drift exit preserved)"
else
    fail "wrapper: a failing notifier changed the run's exit (rc=$RC, expected 1)"
fi
if grep -q 'notify.sh exited 7' "$SCRATCH/wrapper.log"; then
    pass "wrapper: an undelivered alert is recorded loudly instead of vanishing"
else
    fail "wrapper: notifier failure left no trace in the log: $(tail -3 "$SCRATCH/wrapper.log")"
fi
cp "$SCRATCH/notify-ok.sh" "$TREE/scripts/notify.sh"

# ── 11b. a SUCCESSFUL fetch must actually move the comparison baseline ──────
# The stale-baseline case above covers a fetch that FAILS. This is its mirror:
# a fetch that succeeds must leave origin/main on real main, so a box matching
# yesterday's main is caught. If the wrapper's refspec ever stopped updating
# the remote-tracking ref (updating only FETCH_HEAD), the run would report
# parity with FETCH_OK=1 — no failed fetch to notice, and no alert.
# $ORIGIN is currently AHEAD of the box content in $BOX_PARITY (advanced in the
# stale-baseline case), and the reachable origin has been restored.
wrapper_run --deployed-dir "$BOX_PARITY" --ref origin/main; RC=$?
if [[ "$RC" -eq 1 ]] && grep -q 'v2026-08-09-alpha-merged' "$NOTIFY_LOG"; then
    pass "wrapper: a successful fetch refreshes the baseline — drift vs the NEW main is caught"
else
    fail "wrapper: baseline was not refreshed by a successful fetch (rc=$RC, notify=$(cat "$NOTIFY_LOG"))"
fi

# ── 12. losing the lock is NOT a successful run ─────────────────────────────
# A wedged or orphaned instance holding the lock would otherwise make every
# later daily run exit 0 in silence: a green timer that compared nothing.
HELD_LOCK="$SCRATCH/held.lock"
( exec 8>"$HELD_LOCK"; flock -n 8 && sleep 25 ) &
HOLDER=$!
sleep 1
: > "$NOTIFY_LOG"
NT_ADDON_PARITY_LOG="$SCRATCH/wrapper.log" \
NT_ADDON_PARITY_LOCK="$HELD_LOCK" \
NT_ADDON_PARITY_REF=HEAD \
    bash "$TREE/scripts/nt-addon-parity-wrapper.sh" --deployed-dir "$BOX_PARITY" --ref HEAD \
    > "$SCRATCH/wrapper.out" 2>&1
RC=$?
kill "$HOLDER" 2>/dev/null; wait "$HOLDER" 2>/dev/null || true
if [[ "$RC" -ne 0 ]] && [[ -s "$NOTIFY_LOG" ]]; then
    pass "wrapper: lock contention pages that nothing was compared, instead of exiting 0"
else
    fail "wrapper: SILENT SKIP on lock contention (rc=$RC, notify=$(cat "$NOTIFY_LOG"))"
fi

# ── 13. absent credentials cannot silently swallow every page ───────────────
# notify.sh --silent-on-missing-creds EXITS 0 when a credential is absent, so
# the delivery check in send_telegram sees success and every alert vanishes.
: > "$NOTIFY_LOG"
NT_ADDON_PARITY_LOG="$SCRATCH/creds.log" \
NT_ADDON_PARITY_LOCK="$SCRATCH/creds.lock" \
NT_ADDON_PARITY_REF=HEAD \
    bash "$TREE/scripts/nt-addon-parity-wrapper.sh" --deployed-dir "$BOX_DRIFT" --ref HEAD \
    > "$SCRATCH/creds.out" 2>&1 || true
# $TREE has no engine/.env at all, so both credentials are empty.
if grep -q 'TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID missing' "$SCRATCH/creds.log"; then
    pass "wrapper: missing credentials are announced up front, not discovered by silence"
else
    fail "wrapper: absent credentials left no trace: $(tail -3 "$SCRATCH/creds.log")"
fi

echo ""
echo "  passed: $PASS   failed: $FAIL"
[[ "$FAIL" -eq 0 ]]
