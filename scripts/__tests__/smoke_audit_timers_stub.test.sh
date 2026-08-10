#!/usr/bin/env bash
# =============================================================================
# smoke_audit_timers_stub.test.sh  (issue #882)
#
# Runtime stub-harness for scripts/smoke-audit-timers.sh. `systemctl` is stubbed
# so we drive scenarios (all-green, dead-unarmed, pending-armed, non-zero last
# run, preflight syntax error, fresh-run under --run, DENY-never-force-run,
# unclassified) and assert the script's EXIT CODE + control flow — the
# behavioural checks a static `bash -n` cannot make (graduated gotcha: shell
# wrappers need a runtime stub-harness, not just static grep).
#
# The stub renders the real `systemctl show -p ExecStart --value` struct shape
# ({ path=... ; argv[]=... ; start_time=[...] ; code=... ; status=N }) plus the
# timer NextElapseUSec* fields the DEAD-vs-PENDING logic reads.
# =============================================================================
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="$(cd "${SCRIPT_DIR}/.." && pwd)/smoke-audit-timers.sh"
[ -r "$TARGET" ] || { echo "FATAL: target not found: $TARGET"; exit 1; }

PASS=0; FAIL=0
ok()  { PASS=$((PASS+1)); echo "  ✓ $1"; }
bad() { FAIL=$((FAIL+1)); echo "  ✗ $1"; }

# ---- stub tree --------------------------------------------------------------
# STATE files (all optional; sane defaults):
#   timers               newline list of enabled timer basenames (no .timer)
#   wrap.<svc>           ExecStart wrapper .sh path (default good-wrapper.sh)
#   start.<svc>          start_time value; "n/a" => never ran (default a ts)
#   status.<svc>         last-run status (default 0)
#   armed.<svc>          "no" => timer unarmed/dead (default armed)
#   startrc.<svc>        rc for `start`; also stamps status/start on fresh run
#   started_units        spy: appended with each `start <svc>`
make_env() {
    STUBDIR="$(mktemp -d)"; STATE="$(mktemp -d)"
    printf '#!/usr/bin/env bash\necho ok\n'      > "${STATE}/good-wrapper.sh"
    printf '#!/usr/bin/env bash\nif then fi\n'   > "${STATE}/bad-wrapper.sh"   # syntax error
    cat > "${STUBDIR}/systemctl" <<STUB
#!/usr/bin/env bash
args=("\$@"); [ "\${args[0]:-}" = "--user" ] && args=("\${args[@]:1}")
sub="\${args[0]:-}"
case "\$sub" in
  list-unit-files)
    # --type=service feeds the #1421 box-resolution topology probe; the default
    # (timer) listing feeds the audit loop. Keep them separate state files so a
    # topology fixture cannot accidentally enable a timer.
    want_service=0; for a in "\${args[@]}"; do [ "\$a" = "--type=service" ] && want_service=1; done
    if [ "\$want_service" -eq 1 ]; then
      while read -r s; do [ -n "\$s" ] && echo "\${s} enabled enabled"; done < "${STATE}/services" 2>/dev/null
    else
      while read -r t; do [ -n "\$t" ] && echo "\${t}.timer enabled enabled"; done < "${STATE}/timers" 2>/dev/null
    fi ;;
  show)
    unit="\${args[1]}"; svc="\${unit%.service}"; svc="\${svc%.timer}"
    prop=""; for a in "\${args[@]}"; do case "\$a" in ExecStart|NextElapseUSecRealtime|NextElapseUSecMonotonic) prop="\$a";; esac; done
    case "\$prop" in
      ExecStart)
        w="\$(cat "${STATE}/wrap.\$svc" 2>/dev/null || echo "${STATE}/good-wrapper.sh")"
        st="\$(cat "${STATE}/start.\$svc" 2>/dev/null || echo 'Sat 2026-07-04 06:00:00 UTC')"
        stt="\$(cat "${STATE}/status.\$svc" 2>/dev/null || echo 0)"
        echo "{ path=/bin/bash ; argv[]=/bin/bash \$w ; ignore_errors=no ; start_time=[\$st] ; stop_time=[\$st] ; pid=123 ; code=exited ; status=\$stt }" ;;
      NextElapseUSecRealtime)
        [ "\$(cat "${STATE}/armed.\$svc" 2>/dev/null)" = "no" ] && echo "" || echo "Sat 2026-07-04 23:00:00 UTC" ;;
      NextElapseUSecMonotonic)
        [ "\$(cat "${STATE}/armed.\$svc" 2>/dev/null)" = "no" ] && echo "infinity" || echo "0" ;;
    esac ;;
  start)
    svc="\${args[1]%.service}"; echo "\$svc" >> "${STATE}/started_units"
    rc="\$(cat "${STATE}/startrc.\$svc" 2>/dev/null || echo 0)"
    echo "\$rc" > "${STATE}/status.\$svc"; echo 'Sat 2026-07-04 12:00:00 UTC' > "${STATE}/start.\$svc"
    exit "\$rc" ;;
  is-enabled)
    # EXPECTED-manifest guard (#821): a known/classified timer must be enabled.
    # Default enabled; per-svc override via enabled.<svc> (e.g. "disabled").
    svc="\${args[1]%.timer}"; svc="\${svc%.service}"
    cat "${STATE}/enabled.\$svc" 2>/dev/null || echo "enabled" ;;
  *) echo "" ;;
esac
STUB
    chmod +x "${STUBDIR}/systemctl"
    # Separate journalctl stub — the tool reads the journal via `journalctl --user`,
    # NOT `systemctl` (systemctl has no -u/--since). A stub that routed journal
    # reads through the fake systemctl masked a real box bug (jctl-vs-uctl); this
    # keeps the harness honest about which binary each read hits.
    cat > "${STUBDIR}/journalctl" <<JCTL
#!/usr/bin/env bash
args=("\$@"); [ "\${args[0]:-}" = "--user" ] && args=("\${args[@]:1}")
jsvc=""; for ((i=0;i<\${#args[@]};i++)); do [ "\${args[\$i]}" = "-u" ] && jsvc="\${args[\$((i+1))]%.service}"; done
cat "${STATE}/journal.\$jsvc" 2>/dev/null || true
JCTL
    chmod +x "${STUBDIR}/journalctl"
}
cleanup() { rm -rf "$STUBDIR" "$STATE" 2>/dev/null; }
run() { PATH="${STUBDIR}:${PATH}" bash "$TARGET" "$@"; }

# =============================================================================
# S1: discovery, all wired, last-run exit 0 (preflight mode) => PASS(0)
make_env
printf 'ralph-edge-validate\nralph-firm-score\nralph-health-check\n' > "${STATE}/timers"
out="$(run discovery 2>&1)"; rc=$?
[ $rc -eq 0 ] && ok "S1 all-green -> exit 0" || bad "S1 expected 0 got $rc: $out"
cleanup

# S2: enabled timer never-ran AND unarmed => DEAD FAIL(1), names it (#813/#821)
make_env
printf 'ralph-edge-validate\nralph-firm-score\n' > "${STATE}/timers"
echo "n/a" > "${STATE}/start.ralph-firm-score"; echo "no" > "${STATE}/armed.ralph-firm-score"
out="$(run discovery 2>&1)"; rc=$?
{ [ $rc -eq 1 ] && grep -q "DEAD" <<<"$out" && grep -q "ralph-firm-score" <<<"$out"; } \
  && ok "S2 dead-unarmed -> exit 1 + named" || bad "S2 expected 1+DEAD got $rc: $out"
cleanup

# S2b: never-ran BUT armed (future next-elapse) => PENDING, NOT a failure => PASS(0)
make_env
printf 'ralph-edge-validate\nralph-firm-score\n' > "${STATE}/timers"
echo "n/a" > "${STATE}/start.ralph-firm-score"   # armed defaults to yes
out="$(run discovery 2>&1)"; rc=$?
{ [ $rc -eq 0 ] && grep -qi "PENDING" <<<"$out"; } \
  && ok "S2b never-ran-but-armed -> PENDING, exit 0" || bad "S2b expected 0+PENDING got $rc: $out"
cleanup

# S3: last-run non-zero => FAIL(1)
make_env
printf 'ralph-edge-validate\nralph-health-check\n' > "${STATE}/timers"
echo 127 > "${STATE}/status.ralph-health-check"
out="$(run discovery 2>&1)"; rc=$?
{ [ $rc -eq 1 ] && grep -q "status=127" <<<"$out" && grep -q "ralph-health-check" <<<"$out"; } \
  && ok "S3 last-run 127 -> exit 1" || bad "S3 expected 1+127 got $rc: $out"
cleanup

# S4: preflight syntax error in a wrapper => FAIL(1)
make_env
printf 'ralph-edge-validate\n' > "${STATE}/timers"
echo "${STATE}/bad-wrapper.sh" > "${STATE}/wrap.ralph-edge-validate"
out="$(run discovery 2>&1)"; rc=$?
{ [ $rc -eq 1 ] && grep -qi "PREFLIGHT FAIL" <<<"$out"; } \
  && ok "S4 wrapper syntax error -> exit 1" || bad "S4 expected 1+PREFLIGHT got $rc: $out"
cleanup

# S5: --run force-runs a SAFE unit; fresh-run non-zero => FAIL(1) + it was started
make_env
printf 'ralph-edge-validate\n' > "${STATE}/timers"
echo 5 > "${STATE}/startrc.ralph-edge-validate"
out="$(run discovery --run 2>&1)"; rc=$?
{ [ $rc -eq 1 ] && grep -q "ralph-edge-validate" "${STATE}/started_units" 2>/dev/null; } \
  && ok "S5 --run SAFE fresh non-zero -> exit 1 + started" || bad "S5 expected 1+started got $rc: $out"
cleanup

# S6 (KEY SAFETY): live --run --include-heavy must NEVER `start` a DENY unit
#   (ralph-eval-threshold-monitor auto-flattens live accounts). Attested from
#   history (exit 0) instead => overall PASS, and the SAFE unit IS force-run.
make_env
printf 'ralph-db-backup\nralph-eval-threshold-monitor\nralph-daily-ibkr-backfill\n' > "${STATE}/timers"
out="$(run live --run --include-heavy 2>&1)"; rc=$?
started="$(cat "${STATE}/started_units" 2>/dev/null || true)"
{ [ $rc -eq 0 ] \
  && ! grep -q "ralph-eval-threshold-monitor" <<<"$started" \
  && ! grep -q "ralph-daily-ibkr-backfill" <<<"$started" \
  && grep -q "ralph-db-backup" <<<"$started" \
  && grep -q "DENY" <<<"$out"; } \
  && ok "S6 DENY units never force-run (auto-flatten/IBKR); SAFE forced only" \
  || bad "S6 SAFETY VIOLATION rc=$rc started=[$started]"
cleanup

# S7: an enabled timer not in any list => UNCLASSIFIED, never force-run under --run
make_env
printf 'ralph-mystery-new-timer\n' > "${STATE}/timers"
out="$(run live --run 2>&1)"; rc=$?
started="$(cat "${STATE}/started_units" 2>/dev/null || true)"
{ grep -qi "UNCLASSIFIED" <<<"$out" && ! grep -q "ralph-mystery-new-timer" <<<"$started"; } \
  && ok "S7 unclassified enabled timer -> not force-run (fail-safe)" \
  || bad "S7 expected UNCLASSIFIED+not-started rc=$rc started=[$started]: $out"
cleanup

# S8 (daemon-reload robustness): struct cleared (start=n/a) but the persistent
#   journal shows a clean finish => attest exit 0 from journal => PASS(0), NOT
#   PENDING. This is the post-git-deploy case every cutover hits.
make_env
printf 'ralph-edge-validate\n' > "${STATE}/timers"
echo "n/a" > "${STATE}/start.ralph-edge-validate"
printf '2026-07-04T18:00:00+0000 h ralph-edge-validate[1]: Finished Ralph FT-pipeline P1.\n2026-07-04T18:00:00+0000 h ralph-edge-validate[1]: Deactivated successfully.\n' > "${STATE}/journal.ralph-edge-validate"
out="$(run discovery 2>&1)"; rc=$?
{ [ $rc -eq 0 ] && grep -q "last real run exit 0" <<<"$out" && ! grep -q "PENDING (armed" <<<"$out"; } \
  && ok "S8 struct-cleared + journal clean-finish -> attested exit 0 (not PENDING)" \
  || bad "S8 expected 0+attested-not-PENDING got $rc: $out"
cleanup

# S9 (failure survives a reload): struct cleared but journal's last run FAILED
#   127 => FAIL(1) even though the timer is armed — a reload must not bury a
#   real last-run failure behind a PENDING.
make_env
printf 'ralph-health-check\n' > "${STATE}/timers"
echo "n/a" > "${STATE}/start.ralph-health-check"
printf '2026-07-04T18:00:00+0000 h ralph-health-check[1]: Main process exited, code=exited, status=127/n/a\n2026-07-04T18:00:00+0000 h ralph-health-check[1]: Failed with result '\''exit-code'\''.\n' > "${STATE}/journal.ralph-health-check"
out="$(run discovery 2>&1)"; rc=$?
{ [ $rc -eq 1 ] && grep -q "status=127" <<<"$out"; } \
  && ok "S9 struct-cleared + journal last-run 127 -> exit 1 (armed doesn't mask it)" \
  || bad "S9 expected 1+127 got $rc: $out"
cleanup

# S10 (#821 EXPECTED-manifest guard): a KNOWN/classified timer that is disabled
#   must FAIL(1) naming EXPECTED-BUT-DISABLED — even when it is absent from the
#   --state=enabled listing (the blind spot that let #813/#821 go undetected).
#   ralph-nightly-batch is a classified discovery timer (HEAP); mark it disabled.
make_env
printf 'ralph-edge-validate\n' > "${STATE}/timers"   # enabled-listing omits nightly-batch
echo "disabled" > "${STATE}/enabled.ralph-nightly-batch"
out="$(run discovery 2>&1)"; rc=$?
{ [ $rc -eq 1 ] && grep -q "EXPECTED-BUT-DISABLED" <<<"$out" && grep -q "ralph-nightly-batch" <<<"$out"; } \
  && ok "S10 expected-but-disabled -> exit 1 + named (#813/#821 class)" \
  || bad "S10 expected 1+EXPECTED-BUT-DISABLED got $rc: $out"
cleanup

# =============================================================================
# S11-S15 (issue #1421): the ALERT-DELIVERY leg and the box-resolution ladder.
#
# S1-S10 prove the audit reaches the right VERDICT. They never proved it can
# TELL anyone — and until #1421 it could not: send_tg hardcoded `--severity INFO`
# for every message, and scripts/notification_policy.py maps INFO/DIGEST to
# DeliveryAction.BATCH with no batch drain, so the `🚨 ... FAIL` line was written
# to the audit log and delivered to nobody. A detector wired to a timer that
# pages no one is the #1421 failure mode wearing a schedule.
#
# notify.sh is invoked as "$SCRIPT_DIR/notify.sh" (an absolute sibling path), so
# a PATH shim cannot intercept it. run_isolated() copies the target into the
# state dir next to a spy notify.sh, which moves SCRIPT_DIR onto the spy.
# =============================================================================
run_isolated() {
    cp "$TARGET" "${STATE}/smoke-audit-timers.sh"
    cat > "${STATE}/notify.sh" <<'SPY'
#!/usr/bin/env bash
# Spy: record every argv verbatim, one invocation per line.
printf '%s\n' "$*" >> "${NOTIFY_SPY_LOG}"
exit 0
SPY
    chmod +x "${STATE}/notify.sh"
    NOTIFY_SPY_LOG="${STATE}/notify_calls" \
    TELEGRAM_BOT_TOKEN=stub-token TELEGRAM_CHAT_ID=stub-chat \
    PATH="${STUBDIR}:${PATH}" bash "${STATE}/smoke-audit-timers.sh" "$@"
}

# S11 (AC1+AC2 end-to-end): a REGISTERED timer that is DISABLED must produce a
#   loud alert that NAMES it AND is sent at a severity the policy delivers.
make_env
printf 'ralph-edge-validate\n' > "${STATE}/timers"
echo "disabled" > "${STATE}/enabled.ralph-nightly-batch"
out="$(run_isolated discovery --telegram 2>&1)"; rc=$?
calls="$(cat "${STATE}/notify_calls" 2>/dev/null || true)"
fail_call="$(grep -F '🚨' <<<"$calls" || true)"
{ [ $rc -eq 1 ] \
  && [ -n "$fail_call" ] \
  && grep -q -- '--severity WARNING' <<<"$fail_call" \
  && grep -q 'ralph-nightly-batch' <<<"$fail_call" \
  && grep -q 'EXPECTED-BUT-DISABLED' <<<"$fail_call"; } \
  && ok "S11 (#1421) disabled registered timer -> FAIL alert FIRES, names the unit, severity WARNING" \
  || bad "S11 expected rc1 + WARNING alert naming ralph-nightly-batch; rc=$rc calls=[$calls]"
cleanup

# S12 (#1421 regression guard): the FAIL alert must NEVER go out as INFO/DIGEST.
#   Those map to DeliveryAction.BATCH and there is no batch drain — an INFO alert
#   is logged and never delivered. This is the exact bug S11 was written against;
#   assert its absence directly so a future "tidy up the severities" edit trips.
make_env
printf 'ralph-health-check\n' > "${STATE}/timers"
echo 127 > "${STATE}/status.ralph-health-check"
out="$(run_isolated discovery --telegram 2>&1)"; rc=$?
calls="$(cat "${STATE}/notify_calls" 2>/dev/null || true)"
fail_call="$(grep -F '🚨' <<<"$calls" || true)"
{ [ $rc -eq 1 ] \
  && [ -n "$fail_call" ] \
  && ! grep -qE -- '--severity (INFO|DIGEST)' <<<"$fail_call"; } \
  && ok "S12 (#1421) FAIL alert is not INFO/DIGEST (would be batched, never delivered)" \
  || bad "S12 FAIL alert used a batched severity; rc=$rc fail_call=[$fail_call]"
cleanup

# S13: routine success stays log-only — a PASS run must NOT page at WARNING+.
make_env
printf 'ralph-edge-validate\nralph-firm-score\nralph-health-check\n' > "${STATE}/timers"
out="$(run_isolated discovery --telegram 2>&1)"; rc=$?
calls="$(cat "${STATE}/notify_calls" 2>/dev/null || true)"
{ [ $rc -eq 0 ] \
  && grep -q -- '--severity INFO' <<<"$calls" \
  && ! grep -qE -- '--severity (WARNING|CRITICAL)' <<<"$calls"; } \
  && ok "S13 (#1421) PASS/STARTING stay INFO — routine success does not page" \
  || bad "S13 expected rc0 + INFO-only; rc=$rc calls=[$calls]"
cleanup

# S14 (#1421): RALPH_BOX resolves the box when the hostname carries no role.
#   The scheduled unit is ONE file on BOTH boxes, so it passes no box argument —
#   and the real hostnames (v2202606374065475836 / vps-20eea485) match neither
#   substring, so hostname inference alone would have exited 2 on every fire.
make_env
printf 'ralph-edge-validate\n' > "${STATE}/timers"
out="$(RALPH_BOX=discovery run_isolated 2>&1)"; rc=$?
{ [ $rc -eq 0 ] && grep -q 'box=discovery' <<<"$out"; } \
  && ok "S14 (#1421) RALPH_BOX resolves the box with no CLI arg" \
  || bad "S14 expected rc0 + box=discovery; rc=$rc out=$out"
cleanup

# S15 (#1421): an UNRESOLVABLE box fails loud (exit 2) — it never guesses.
make_env
printf 'ralph-edge-validate\n' > "${STATE}/timers"
out="$(RALPH_BOX= run_isolated 2>&1)"; rc=$?
{ [ $rc -eq 2 ] && grep -qi 'cannot resolve box' <<<"$out"; } \
  && ok "S15 (#1421) unresolvable box -> exit 2, loud, never guessed" \
  || bad "S15 expected rc2 + 'cannot resolve box'; rc=$rc out=$out"
cleanup

# S16 (#1421): topology resolution is ASYMMETRIC on purpose.
#   ralph-live still carries a STALE ralph-engine.service in its user manager
#   from before the dora-split (verified on the box, 2026-08-04). A symmetric
#   engine-vs-web test therefore read live as AMBIGUOUS and fell through to a
#   hostname with no role — exit 2 on every scheduled fire. The live-only web
#   units win; engine is only consulted when they are absent. The stub harness
#   passed the symmetric version; only the real box refuted it, so pin it here.
make_env
printf 'ralph-db-backup\n' > "${STATE}/timers"
printf 'ralph-engine.service\nralph-api.service\nralph-dashboard.service\n' > "${STATE}/services"
out="$(run_isolated 2>&1)"; rc=$?
grep -q 'box=live' <<<"$out" \
  && ok "S16 (#1421) stale ralph-engine on live does not shadow the web units -> box=live" \
  || bad "S16 expected box=live with engine+web both present; rc=$rc out=$(head -3 <<<"$out")"
cleanup

# S17 (#1421): engine alone (no web units) still resolves discovery.
make_env
printf 'ralph-edge-validate\n' > "${STATE}/timers"
printf 'ralph-engine.service\nralph-engine-onfailure.service\n' > "${STATE}/services"
out="$(run_isolated 2>&1)"; rc=$?
grep -q 'box=discovery' <<<"$out" \
  && ok "S17 (#1421) engine-only topology -> box=discovery" \
  || bad "S17 expected box=discovery; rc=$rc out=$(head -3 <<<"$out")"
cleanup

# S18 (#1100): --resolve-box publishes the ladder as a pure query, so the campaign
#   reverse-check producer reuses this resolver instead of reimplementing the
#   asymmetric topology test in Python. It must print ONLY the box and audit nothing.
make_env
printf 'ralph-edge-validate\n' > "${STATE}/timers"
printf 'ralph-engine.service\n' > "${STATE}/services"
out="$(run_isolated --resolve-box 2>&1)"; rc=$?
{ [ $rc -eq 0 ] && [ "$out" = "discovery" ]; } \
  && ok "S18 (#1100) --resolve-box prints only the box, audits nothing" \
  || bad "S18 expected rc0 + bare 'discovery'; rc=$rc out=$out"
cleanup

# S19 (#1100): the resolver's failure is the CALLER's fail-closed signal — an
#   unresolvable box must exit non-zero and print no box name to stdout, or the
#   Python probe would read empty output as a resolved box.
make_env
printf 'ralph-edge-validate\n' > "${STATE}/timers"
out="$(RALPH_BOX= run_isolated --resolve-box 2>/dev/null)"; rc=$?
{ [ $rc -eq 2 ] && [ -z "$out" ]; } \
  && ok "S19 (#1100) unresolvable --resolve-box -> exit 2, empty stdout" \
  || bad "S19 expected rc2 + empty stdout; rc=$rc out=$out"
cleanup

# S20 (#1100): --help must not silently truncate. It was a hardcoded '2,52p' line
#   range that dropped the EXIT contract the moment the header grew.
make_env
out="$(run_isolated --help 2>&1)"; rc=$?
{ [ $rc -eq 0 ] && grep -q 'EXIT: 0 =' <<<"$out" && grep -q -- '--resolve-box' <<<"$out"; } \
  && ok "S20 (#1100) --help prints the whole header incl. EXIT contract" \
  || bad "S20 expected rc0 + EXIT contract + --resolve-box in help; rc=$rc"
cleanup

echo "=================================================================="
echo "smoke_audit_timers_stub: PASS=$PASS FAIL=$FAIL"
[ "$FAIL" -eq 0 ] || exit 1
