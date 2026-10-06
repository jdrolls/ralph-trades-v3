#!/usr/bin/env bash
# test_live_trading_check.sh — Stub-harness simulation tests for the pre-market
# pre-market gates added in issues #202 and #204.
#
# Strategy: build an isolated PATH where every external command the script
# calls (psql, curl, docker, ss, sudo, systemctl, ps, pgrep, ls of daily_bars)
# is stubbed to a deterministic response, then run live-trading-check.sh with
# RALPH_INVOCATION_PHASE_OVERRIDE=pre_market and assert the right gate fires.
#
# Run: bash scripts/test_live_trading_check.sh
# Exit: 0 = all tests pass, 1 = at least one test failed.
#
# This test file is the runtime probe required by the graduated FixIssue gotcha:
# "Shell wrappers and skill-workflow pseudocode need a runtime stub-harness
# probe, not just static grep ISC verification."

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
TARGET="$SCRIPT_DIR/live-trading-check.sh"

if [[ ! -x "$TARGET" ]]; then
    echo "FAIL: $TARGET not executable or missing" >&2
    exit 1
fi

PASS_COUNT=0
FAIL_COUNT=0

# ---- Test harness setup ----
# Each test gets its own STUB_DIR with stub binaries. The stub psql reads its
# canned response from $PSQL_FIXTURE — set per test to drive a specific DB
# state. All other commands are no-ops returning success.

make_stubs() {
    local stub_dir="$1"
    local fixture_dir="$2"
    mkdir -p "$stub_dir"

    # psql stub: routes by SQL content. Tests place per-query response files in
    # $fixture_dir keyed by a substring of the query. Default response: "0".
    # This avoids the fragile line-by-line round-robin which conflated
    # STRATEGY_STATUS (multi-line) with downstream count queries.
    cat > "$stub_dir/psql" <<EOF
#!/usr/bin/env bash
# Stub psql — content-aware routing. Reads the SQL from -c <query> arg.
FIXTURE_DIR="$fixture_dir"
SQL=""
while [[ \$# -gt 0 ]]; do
    case "\$1" in
        -c) shift; SQL="\$1"; shift ;;
        *) shift ;;
    esac
done
# Route by substring match. First match wins.
ROUTE=""
case "\$SQL" in
    *"GROUP BY sim_account_id"*) ROUTE="orphan_prop_check" ;;
    # issue #446: GATE_8 (silent strategies) + GATE_9 (max_drawdown cliff) both
    # SELECT ls.role and both contain "is_enabled = TRUE" — so their distinctive
    # column aliases MUST be matched BEFORE the generic enabled_count route.
    *"days_since_create"*) ROUTE="silent_strategies" ;;
    *"AS headroom"*) ROUTE="gate9_cliff" ;;
    # issue #488: Gate 12 unverified real-seat canary — distinctive NOT IN list.
    *"NOT IN ('execution_verified','grandfathered')"*) ROUTE="unverified_real_seat" ;;
    *"instrument_sl_floor"*) ROUTE="gate14_floor" ;;
    # Gate 7 (issue #223) active-instrument list — distinct from inactive_syms
    # (active = false). Lets a test stage a clean parquet cache so Gate 7 passes.
    *"active = true"*) ROUTE="active_instruments" ;;
    *"prop_farm_accounts"*"live_strategies"*) ROUTE="active_followers" ;;
    *"is_enabled = TRUE AND (session_start IS NULL OR session_end IS NULL)"*) ROUTE="null_session" ;;
    *"is_enabled = TRUE AND (last_signal_time IS NULL OR last_signal_time"*) ROUTE="stale_signal" ;;
    *"is_enabled = TRUE"*) ROUTE="enabled_count" ;;
    *"live_strategies"*"sim_accounts"*) ROUTE="strategy_status" ;;
    *"closed_at IS NULL"*) ROUTE="open_positions" ;;
    *"live_orders"*) ROUTE="prior_orders" ;;
    *"runs"*"INTERVAL '1 hour'"*) ROUTE="runs_1h" ;;
    *"runs"*"INTERVAL '24 hours'"*) ROUTE="runs_24h" ;;
    *"instruments"*"active = false"*) ROUTE="inactive_syms" ;;
esac
RESP_FILE="\$FIXTURE_DIR/\$ROUTE"
if [[ "\$ROUTE" == "gate14_floor" && -f "\$FIXTURE_DIR/gate14_psql_error" ]]; then
    printf '%s\n' 'ERROR: connection refused' >&2
    exit 7
fi
if [[ -n "\$ROUTE" && -f "\$RESP_FILE" ]]; then
    cat "\$RESP_FILE"
elif [[ "\$ROUTE" == "silent_strategies" || "\$ROUTE" == "gate9_cliff" ]]; then
    :    # zero rows — these gates expect an EMPTY result set, not the "0"
         # sentinel (a literal "0" would be parsed as a bogus 1-field row).
else
    echo "0"
fi
exit 0
EOF
    chmod +x "$stub_dir/psql"

    # Generic no-op stubs that always return success.
    for cmd in docker ss sudo systemctl pgrep; do
        cat > "$stub_dir/$cmd" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
        chmod +x "$stub_dir/$cmd"
    done

    # stat stub — Gate 7 (issue #223) reads parquet mtime via `stat -c %Y`
    # (GNU) / `stat -f %m` (BSD). A bare exit-0 stub returns empty → mtime
    # parses as epoch 0 → every staged parquet reads ~20000 days stale. Echo
    # the current epoch so a freshly staged cache file reads as fresh. (Only the
    # stage_parquet_cache tests reach this call; all other tests trip Gate 7's
    # dir-missing branch first and never stat anything.)
    cat > "$stub_dir/stat" <<'EOF'
#!/usr/bin/env bash
date +%s
exit 0
EOF
    chmod +x "$stub_dir/stat"

    # curl stub — content-aware. Default to no-op exit 0 (preserves existing
    # tests). When called with a CT API URL, route by URL substring and emit a
    # fixture-driven response. Fixture keys:
    #   ct_positions_status — HTTP status code returned for /positions
    #     (used by gate 4 status check; %{http_code} format)
    #   ct_accounts_body    — JSON body returned for /accounts (used by gate 6)
    # If a fixture is absent the stub falls back to the legacy no-op behaviour.
    cat > "$stub_dir/curl" <<EOF
#!/usr/bin/env bash
FIXTURE_DIR="$fixture_dir"
URL=""
WRITE_OUT=""
for arg in "\$@"; do
    case "\$arg" in
        *crosstrade.io*) URL="\$arg" ;;
    esac
done
# Detect -w format string — gate 4 uses "%{http_code}".
prev=""
for arg in "\$@"; do
    if [[ "\$prev" == "-w" ]]; then WRITE_OUT="\$arg"; fi
    prev="\$arg"
done

if [[ "\$URL" == *"/accounts"* ]]; then
    if [[ -f "\$FIXTURE_DIR/ct_accounts_body" ]]; then
        cat "\$FIXTURE_DIR/ct_accounts_body"
    fi
    exit 0
fi
if [[ "\$URL" == *"/positions"* && "\$WRITE_OUT" == "%{http_code}" ]]; then
    if [[ -f "\$FIXTURE_DIR/ct_positions_status" ]]; then
        cat "\$FIXTURE_DIR/ct_positions_status"
    fi
    exit 0
fi
exit 0
EOF
    chmod +x "$stub_dir/curl"

    # ps stub — coordinator count check expects a number.
    cat > "$stub_dir/ps" <<'EOF'
#!/usr/bin/env bash
echo ""
exit 0
EOF
    chmod +x "$stub_dir/ps"

    # log_audit_run.sh stub — captures invocations to ${LOG_FILE}.audit-stub.log
    # so tests can assert on result=fail rows without writing to the real
    # audit-runs.jsonl.
    cat > "$stub_dir/log_audit_run.sh" <<EOF
#!/usr/bin/env bash
echo "AUDIT_LOG_INVOKED check_type=\$1 source=\$2 result=\$3 summary=\$4" \\
    >> "$stub_dir/audit-stub.log"
exit 0
EOF
    chmod +x "$stub_dir/log_audit_run.sh"
}

run_test() {
    local name="$1"
    if [[ -n "${RALPH_HEALTH_TEST_FILTER:-}" && "$name" != *"$RALPH_HEALTH_TEST_FILTER"* ]]; then
        return
    fi
    local fixture_kv="$2"           # newline-separated key=value (route=response)
    local expected_exit="$3"
    local expected_grep="$4"        # regex that MUST appear in script's stderr+stdout
    local extra_env="${5:-}"
    local stage_daily_bars="${6:-0}"  # 1 = create a fake prior-day daily-bar parquet
    # stage_nt_csv (issue #242 / Gate 10):
    #   "" or "0" → do NOT create $HOME/live/ninjatrader/backtests/ at all
    #              (tests the dir-missing CRITICAL path)
    #   "empty"   → create the dir but no CSVs (tests the no-export path)
    #   "prev"    → create dir + drop a Grid CSV dated for prev business day
    #   "stale"   → create dir + drop a Grid CSV dated for 5 business days ago
    local stage_nt_csv="${7:-}"
    # stage_parquet_cache (issue #223 / Gate 7): "1" → create a fresh parquet
    # cache ($ENGINE_DIR/data/nt_exports/cache/ES_stitched.parquet) AND seed the
    # active_instruments fixture so Gate 7's "WHERE active = true" query returns
    # ES. Lets a pre_market test reach a genuinely clean exit 0 where the only
    # gate that can fire is the one under test (issue #446 role-tier tests).
    local stage_parquet_cache="${8:-0}"
    local expected_not_grep="${9:-}" # regex that MUST NOT appear in stderr+stdout

    local tmp_dir
    tmp_dir=$(mktemp -d)
    local fixture_dir="$tmp_dir/fixtures"
    mkdir -p "$fixture_dir"
    # Parse fixture_kv: each non-empty line is "route=value".
    while IFS= read -r line; do
        [[ -z "$line" ]] && continue
        local key="${line%%=*}"
        local val="${line#*=}"
        # Gate 8 mixed-cause fixtures use a literal \\n to represent two psql rows.
        if [[ "$key" == "silent_strategies" ]]; then
            printf '%b\n' "$val" > "$fixture_dir/$key"
        else
            printf '%s\n' "$val" > "$fixture_dir/$key"
        fi
    done <<< "$fixture_kv"

    make_stubs "$tmp_dir/stubs" "$fixture_dir"

    # Override AUDIT_LOG_HELPER discovery — the script computes it as
    # $SCRIPT_DIR/log_audit_run.sh (relative to the real target dir). To force
    # use of the stub, we shadow it via PATH — but the script uses an absolute
    # path. So instead we copy the target into the stub dir and run that copy
    # so its $SCRIPT_DIR resolves to our stub dir.
    cp "$TARGET" "$tmp_dir/stubs/live-trading-check.sh"
    chmod +x "$tmp_dir/stubs/live-trading-check.sh"

    # Minimal fake .env so credential check doesn't abort.
    mkdir -p "$tmp_dir/engine"
    cat > "$tmp_dir/engine/.env" <<'EOF'
TELEGRAM_BOT_TOKEN=stub
TELEGRAM_CHAT_ID=stub
CROSSTRADE_SECRET_KEY=stub
EOF

    # Optionally stage a fake prior-day daily-bar parquet so Gate 4 finds one.
    # We pre-compute prev_business_day in the test (matches the script's logic).
    if [[ "$stage_daily_bars" == "1" ]]; then
        local dow_today prev_biz_day
        dow_today=$(date -u +%u)
        case "$dow_today" in
            1) prev_biz_day=$(date -u -v-3d +%Y%m%d 2>/dev/null || date -u -d '3 days ago' +%Y%m%d) ;;
            7) prev_biz_day=$(date -u -v-2d +%Y%m%d 2>/dev/null || date -u -d '2 days ago' +%Y%m%d) ;;
            *) prev_biz_day=$(date -u -v-1d +%Y%m%d 2>/dev/null || date -u -d 'yesterday' +%Y%m%d) ;;
        esac
        mkdir -p "$tmp_dir/engine/data/daily_bars"
        : > "$tmp_dir/engine/data/daily_bars/${prev_biz_day}_ES.parquet"
    fi

    # Optionally stage the NT backtests folder for Gate 10 (issue #242).
    # Script reads $HOME/live/ninjatrader/backtests/ and looks for files
    # matching "NinjaTrader Grid YYYY-MM-DD" for the prior business day.
    if [[ -n "$stage_nt_csv" && "$stage_nt_csv" != "0" ]]; then
        local nt_dir="$tmp_dir/live/ninjatrader/backtests"
        mkdir -p "$nt_dir"
        if [[ "$stage_nt_csv" == "prev" || "$stage_nt_csv" == "stale" ]]; then
            local dow_today_nt prev_biz_day_iso stale_day_iso
            dow_today_nt=$(date -u +%u)
            case "$dow_today_nt" in
                1) prev_biz_day_iso=$(date -u -v-3d +%Y-%m-%d 2>/dev/null || date -u -d '3 days ago' +%Y-%m-%d) ;;
                7) prev_biz_day_iso=$(date -u -v-2d +%Y-%m-%d 2>/dev/null || date -u -d '2 days ago' +%Y-%m-%d) ;;
                *) prev_biz_day_iso=$(date -u -v-1d +%Y-%m-%d 2>/dev/null || date -u -d 'yesterday' +%Y-%m-%d) ;;
            esac
            if [[ "$stage_nt_csv" == "prev" ]]; then
                : > "$nt_dir/NinjaTrader Grid ${prev_biz_day_iso} 04-05 PM.csv"
            else
                # Stale: drop a CSV dated ~10 days ago, none for prev_biz_day
                stale_day_iso=$(date -u -v-10d +%Y-%m-%d 2>/dev/null || date -u -d '10 days ago' +%Y-%m-%d)
                : > "$nt_dir/NinjaTrader Grid ${stale_day_iso} 04-05 PM.csv"
            fi
        fi
        # stage_nt_csv == "empty": dir exists but no CSV files for any date.
    fi

    # Optionally stage a fresh parquet cache so Gate 7 (issue #223) passes.
    # Creates $ENGINE_DIR/data/nt_exports/cache + a fresh ES_stitched.parquet
    # and seeds the active_instruments fixture (Gate 7 reads "WHERE active =
    # true" → ES). A just-created file has mtime=now → not stale → Gate 7 OK.
    if [[ "$stage_parquet_cache" == "1" ]]; then
        local cache_dir="$tmp_dir/engine/data/nt_exports/cache"
        mkdir -p "$cache_dir"
        : > "$cache_dir/ES_stitched.parquet"
        printf '%s\n' "ES" > "$fixture_dir/active_instruments"
    fi

    # Override paths via env. Run the COPIED script so its dirname resolves to
    # the stub directory containing log_audit_run.sh.
    local engine_dir_override="$tmp_dir/engine"
    local out
    set +e
    out=$(
        env -i \
            PATH="$tmp_dir/stubs:/usr/bin:/bin" \
            HOME="$tmp_dir" \
            RALPH_INVOCATION_PHASE_OVERRIDE=pre_market \
            RALPH_HEALTH_LOG="$tmp_dir/health.log" \
            RALPH_AUDIT_LOG="$tmp_dir/audit-runs.jsonl" \
            RALPH_SKIP_POST_MARKET_AUDIT=1 \
            $extra_env \
            bash "$tmp_dir/stubs/live-trading-check.sh" 2>&1
    )
    local rc=$?
    set -e

    local pass=true
    if [[ "$rc" -ne "$expected_exit" ]]; then
        pass=false
        echo "  FAIL [$name]: expected exit=$expected_exit, got rc=$rc"
        echo "  --- output ---"
        printf '%s\n' "$out" | sed 's/^/    /'
        echo "  --- end output ---"
    fi

    if ! echo "$out" | grep -qE "$expected_grep"; then
        # Also check the audit stub log + health log for the pattern, since
        # log_critical writes to those rather than the script's own stdout.
        local merged="$out"
        if [[ -f "$tmp_dir/health.log" ]]; then
            merged="$merged"$'\n'"$(cat "$tmp_dir/health.log")"
        fi
        if [[ -f "$tmp_dir/stubs/audit-stub.log" ]]; then
            merged="$merged"$'\n'"$(cat "$tmp_dir/stubs/audit-stub.log")"
        fi
        if ! echo "$merged" | grep -qE "$expected_grep"; then
            pass=false
            echo "  FAIL [$name]: expected output to match /$expected_grep/"
            echo "  --- merged (stdout + health.log + audit-stub.log) ---"
            printf '%s\n' "$merged" | sed 's/^/    /'
            echo "  --- end ---"
        fi
    fi

    if [[ -n "$expected_not_grep" ]] && echo "$out" | grep -qE "$expected_not_grep"; then
        pass=false
        echo "  FAIL [$name]: output must not match /$expected_not_grep/"
        echo "  --- output ---"
        printf '%s\n' "$out" | sed 's/^/    /'
        echo "  --- end output ---"
    fi

    if $pass; then
        echo "  PASS [$name]"
        PASS_COUNT=$((PASS_COUNT + 1))
    else
        FAIL_COUNT=$((FAIL_COUNT + 1))
    fi

    rm -rf "$tmp_dir"
}

echo "== test_live_trading_check.sh =="

# ---- Test 1: Gate 1 FAILs when zero strategies enabled ----
run_test \
    "Gate 1 FAILs on zero enabled strategies" \
"enabled_count=0
null_session=0
stale_signal=0
open_positions=0
prior_orders=0
runs_1h=0
runs_24h=0" \
    2 \
    "GATE_1.*[Zz]ero enabled live_strategies"

# ---- Test 2: Gate 2 is NOTE-only when enabled > 0 but NULL session_start/end ----
run_test \
    "Gate 2 NOTE-only on NULL session_start/session_end" \
"enabled_count=12
null_session=12
stale_signal=12
open_positions=0
prior_orders=0
runs_1h=50
runs_24h=300" \
    0 \
    "Gate 2 NOTE.*NULL session_start/session_end"

# ---- Test 3: Healthy state — no GATE_N CRITICAL fires ----
# Healthy state still trips soft alerts (no IB Gateway, no executor log, etc.)
# under the stub harness, but those are ALERTS not CRITICAL_FAILURES, so the
# script should still exit 0. What we assert is the absence of any GATE_N
# CRITICAL line in the merged output.
run_test \
    "Healthy state — no GATE_N CRITICAL fires" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=10
runs_1h=50
runs_24h=300" \
    0 \
    "^\[" \
    "" \
    "1"

# ---- Test 4: Gate 4 FAILs when prior session had orders but no daily-bar export ----
# This is the Friday 2026-05-08 SECOND signature path: prior_orders > 0 but no
# *_<YYYYMMDD>.parquet under engine/data/daily_bars/.
run_test \
    "Gate 4 FAILs when prior session had orders but no daily-bar export" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=15
runs_1h=50
runs_24h=300" \
    2 \
    "GATE_4.*No daily-bar export"

# ---- Test 5: Healthy gates when phase=other (every-30-min invocation) ----
# Even with zero enabled strategies, GATE_1 must NOT fire on a non-pre-market
# invocation. The legacy "No live strategies enabled!" alert still fires (as
# always), but no CRITICAL row → exit 0.
run_test \
    "phase=other — gates do not fire even on zero strategies" \
"enabled_count=0
null_session=0
stale_signal=0
open_positions=0
prior_orders=0
runs_1h=50
runs_24h=300" \
    0 \
    "No live strategies enabled" \
    "RALPH_INVOCATION_PHASE_OVERRIDE=other"

# ---- Test 6: Gate 6 FAILs when an active follower is missing from CT ----
# Issue #216 — follower account not signed in on NT/CT at session open.
# active_followers fixture lists 2 followers; ct_accounts_body lists only 1.
# Expect GATE_6 CRITICAL fires with the missing account name.
run_test \
    "Gate 6 FAILs when active follower account is not signed in on CT" \
'enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=10
runs_1h=50
runs_24h=300
active_followers=APEX2573690000054
BX103090-04
ct_positions_status=200
ct_accounts_body={"accounts":[{"id":1,"name":"BX103090-04","status":"Enabled"}],"success":true}' \
    2 \
    "GATE_6.*APEX2573690000054.*Sign in before session open" \
    "" \
    "1"

# ---- Test 7: Gate 6 passes silently when all active followers are present ----
run_test \
    "Gate 6 passes when all active followers are signed in on CT" \
'enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=10
runs_1h=50
runs_24h=300
active_followers=APEX2573690000054
BX103090-04
ct_positions_status=200
ct_accounts_body={"accounts":[{"id":1,"name":"BX103090-04","status":"Enabled"},{"id":2,"name":"APEX2573690000054","status":"Enabled"}],"success":true}' \
    0 \
    "^\[" \
    "" \
    "1"

# ---- Test 8: Gate 6 is NOTE-only when no active followers exist ----
# Empty active_followers fixture (zero lines). Should not FAIL, should log NOTE.
run_test \
    "Gate 6 NOTE-only when no active followers on enabled strategies" \
'enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=10
runs_1h=50
runs_24h=300
active_followers=
ct_positions_status=200
ct_accounts_body={"accounts":[],"success":true}' \
    0 \
    "Gate 6 NOTE: no active follower accounts" \
    "" \
    "1"

# ---- Test 9: Gate 10 FAILs when prior session had orders but no NT Grid CSV (issue #242) ----
# Same signature as 2026-05-14: live_orders > 0 yesterday, no Grid CSV landed.
# Windows DLL is stale and writing to %USERPROFILE%\live\ninjatrader\backtests\.
# stage_nt_csv="empty" → dir exists, no CSVs.
run_test \
    "Gate 10 FAILs when prior session had orders but no NT Grid CSV" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=15
runs_1h=50
runs_24h=300" \
    2 \
    "GATE_10.*No NT Grid CSV.*despite.*live_orders.*Windows DLL likely stale" \
    "" \
    "1" \
    "empty"

# ---- Test 10: Gate 10 passes silently when NT Grid CSV exists for prior business day ----
# Note: expected_exit=2 because the legacy test harness (tests #7 #8 above) does
# not stub parquet-cache-dir / silent-strategy state, so Gates 7+8 fire CRITICAL
# regardless of what Gate 10 does. We assert on the Gate 10 OK line in stdout,
# which is independent of unrelated gate failures. This matches the existing
# convention where stdout assertions are the authoritative gate-behavior probe.
run_test \
    "Gate 10 passes when NT Grid CSV present for prior business day" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=15
runs_1h=50
runs_24h=300" \
    2 \
    "Gate 10 OK: NT Grid CSV present" \
    "" \
    "1" \
    "prev"

# ---- Test 11: Gate 10 is WARN-only when no NT Grid CSV but zero live_orders (holiday) ----
# Zero prior_orders → holiday / no-trade day. Drift exists but no trades were
# missed, so this is a soft WARN, not a CRITICAL. Exit=2 again due to legacy
# Gate 7+8 harness gap (same as Test 10).
run_test \
    "Gate 10 WARN-only when no CSV but zero prior live_orders (holiday)" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=0
runs_1h=50
runs_24h=300" \
    2 \
    "Gate 10 WARN: no NT Grid CSV.*zero prior live_orders" \
    "" \
    "1" \
    "empty"

# ---- Test 12: Gate 10 FAILs CRITICAL when backtests dir does not exist (Syncthing broken) ----
# stage_nt_csv="" (default) → $HOME/live/ninjatrader/backtests/ never created.
# This is the Syncthing-broken signature: folder missing entirely from the box.
run_test \
    "Gate 10 FAILs CRITICAL when backtests dir does not exist" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=15
runs_1h=50
runs_24h=300" \
    2 \
    "GATE_10.*NT backtests dir.*does not exist.*Syncthing replication broken" \
    "" \
    "1"

# ---- Test 13: Gate 11 FAILs when an active prop account has zero enabled strategies (issue #377) ----
# Stub psql returns one orphan row when the GROUP BY sim_account_id query fires.
# Format: pipe-delimited account_name|status|sim_leader|sim_account_id.
run_test \
    "Gate 11 FAILs when active prop account has zero enabled strategies" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=15
runs_1h=50
runs_24h=300
orphan_prop_check=APEX2573690000054|eval|SimCT-Apex-1|abc-uuid-1" \
    2 \
    "GATE_11.*APEX2573690000054.*eval.*SimCT-Apex-1.*Recovery.*FindStrategy" \
    "" \
    "1"

# ---- Test 14: Gate 11 passes when every active prop account has at least one enabled strategy ----
# orphan_prop_check fixture absent → stub default returns "0" (empty) → no orphans.
# Expected exit=2 because legacy harness gap on Gates 7+8 (same convention as
# Tests 10/11/12 above). We assert Gate 11 OK stdout line.
run_test \
    "Gate 11 passes when every active prop account has at least one enabled strategy" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=15
runs_1h=50
runs_24h=300" \
    2 \
    "Gate 11 OK: 0 active prop accounts" \
    "" \
    "1"

# ---- Test 14b: Gate 12 FAILs when an enabled role='live' seat is not verified/grandfathered (issue #488) ----
# Stub psql returns one unverified real seat when the NOT IN (...) query fires.
# Format: pipe-delimited id|sim_leader|execution_status.
run_test \
    "Gate 12 FAILs when an enabled role=live seat is not verified/grandfathered" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=15
runs_1h=50
runs_24h=300
unverified_real_seat=243|SimCT-Apex-3|pending" \
    2 \
    "GATE_12.*ls.id=243 on SimCT-Apex-3 .execution_status=pending.*execution_verify" \
    "" \
    "1"

# ---- Test 14c: Gate 12 passes when no enabled role='live' seat is unverified ----
# unverified_real_seat fixture absent → stub default returns "0" (empty) → no rows.
# Expected exit=2 because of the legacy harness gap on Gates 7+8 (same convention
# as Tests 13/14); we assert the Gate 12 OK stdout line specifically.
run_test \
    "Gate 12 passes when every enabled role=live seat is verified/grandfathered" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=15
runs_1h=50
runs_24h=300" \
    2 \
    "Gate 12 OK: 0 enabled role='live' seats" \
    "" \
    "1"

# ====================================================================
# issue #446 — GATE_8 / GATE_9 role-tiering (bench → WARNING, live → CRITICAL)
# These tests stage a CLEAN pre_market environment (daily-bar export + NT Grid
# CSV + fresh parquet cache) so the ONLY gate that can fire is the one under
# test. That makes the role-tier behavior literally provable:
#   bench-only failure → exit 0 (soft WARN, does NOT block) — ISC-6
#   live  failure      → exit 2 (CRITICAL, sole blocker)    — ISC-7
# (Earlier tests accept exit=2 because they don't stage Gates 7/10; these do.)
# ====================================================================

# ---- Test 15: GATE_8 bench silent-strategy → WARNING, no block (exit 0) ----
run_test \
    "Gate 8 bench silent-strategy downgrades to WARNING, does NOT block (#446)" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=10
runs_1h=50
runs_24h=300
silent_strategies=206|SimRalph-17|CL.v.0|orb|NEVER|10|bench|NONE|-|" \
    0 \
    "Gate 8 WARN: 1 enabled bench .*forward-test.* strategies silent-since-deployment" \
    "" \
    "1" \
    "prev" \
    "1"

# ---- Test 16: GATE_8 live silent-strategy → CRITICAL, blocks (exit 2) ----
# Clean env → GATE_8 is the SOLE critical, so exit 2 is attributable to it.
run_test \
    "Gate 8 live silent-strategy stays CRITICAL and blocks (exit 2) (#446)" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=10
runs_1h=50
runs_24h=300
silent_strategies=235|SimCT-Bulenox-1|MCL.v.0|bb_fade|NEVER|8|live|NONE|-|" \
    2 \
    "GATE_8.*silent-since-deployment regression.*role=live" \
    "" \
    "1" \
    "prev" \
    "1"

# ---- Gate 8 issue #1429: classify stale rows by newest order outcome ----
# Each test stages a clean environment, so Gate 8 is the only hard gate.
run_test \
    "Gate 8 rejected newest order routes to broker/webhook recovery (#1429)" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=10
runs_1h=50
runs_24h=300
silent_strategies=756|SimCT-Apex-1|NQ.v.0|micro_scalp|6|10|live|Rejected|2026-07-31|Webhook send failed:" \
    2 \
    "cause=order_send_failed.*last_order=Rejected@2026-07-31.*broker/webhook fault" \
    "" \
    "1" \
    "prev" \
    "1" \
    "ensure_subscriptions_gap_detected"

run_test \
    "Gate 8 no-order row routes to subscription recovery (#1429)" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=10
runs_1h=50
runs_24h=300
silent_strategies=235|SimCT-Bulenox-1|MCL.v.0|bb_fade|NEVER|8|live|NONE|-|" \
    2 \
    "cause=no_signal.*ensure_subscriptions_gap_detected" \
    "" \
    "1" \
    "prev" \
    "1"

run_test \
    "Gate 8 Filled newest order remains no-signal (#1429)" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=10
runs_1h=50
runs_24h=300
silent_strategies=300|SimCT-Apex-2|ES.v.0|orb|9|20|live|Filled|2026-07-26|" \
    2 \
    "cause=no_signal" \
    "" \
    "1" \
    "prev" \
    "1"

run_test \
    "Gate 8 bench rejected newest order remains WARN-only (#1429)" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=10
runs_1h=50
runs_24h=300
silent_strategies=660|SimRalph-89|GC.v.0|micro_scalp|7|10|bench|Rejected|2026-07-29|Webhook send failed:" \
    0 \
    "Gate 8 WARN:.*cause=order_send_failed" \
    "" \
    "1" \
    "prev" \
    "1"

# Mixed causes emit BOTH branches as SEPARATE alert lines. The assertion is split
# across two run_test calls over the same fixture because the matcher is grep
# (line-based) — a single `A.*B` regex can never span two lines, and writing one
# would silently assert far less than it appears to.
MIXED_CAUSE_FIXTURE="enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=10
runs_1h=50
runs_24h=300
silent_strategies=235|SimCT-Bulenox-1|MCL.v.0|bb_fade|NEVER|8|live|NONE|-|\\n756|SimCT-Apex-1|NQ.v.0|micro_scalp|6|10|live|Rejected|2026-07-31|Webhook send failed:"

run_test \
    "Gate 8 mixed causes: no_signal row keeps the subscription branch (#1429)" \
    "$MIXED_CAUSE_FIXTURE" \
    2 \
    "id=235 .*cause=no_signal.*ensure_subscriptions_gap_detected" \
    "" \
    "1" \
    "prev" \
    "1"

run_test \
    "Gate 8 mixed causes: order_send_failed row gets its own broker branch (#1429)" \
    "$MIXED_CAUSE_FIXTURE" \
    2 \
    "id=756 .*cause=order_send_failed.*broker/webhook fault" \
    "" \
    "1" \
    "prev" \
    "1"

# ---- Test 17: GATE_9 bench at-cliff → WARNING, no block (exit 0) ----
run_test \
    "Gate 9 bench at-cliff downgrades to WARNING, does NOT block (#446)" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=10
runs_1h=50
runs_24h=300
gate9_cliff=206|SimRalph-17|CL.v.0|orb|-2110|2000|-110|CRITICAL|bench" \
    0 \
    "Gate 9 WARN: 1 enabled bench .*forward-test.* strategies at/past max_drawdown cliff" \
    "" \
    "1" \
    "prev" \
    "1"

# ---- Test 18: GATE_9 live at-cliff → CRITICAL, blocks (exit 2) ----
run_test \
    "Gate 9 live at-cliff stays CRITICAL and blocks (exit 2) (#446)" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=10
runs_1h=50
runs_24h=300
gate9_cliff=235|SimCT-Bulenox-1|MCL.v.0|bb_fade|-2050|2000|-50|CRITICAL|live" \
    2 \
    "GATE_9.*max_drawdown cliff.*role=live" \
    "" \
    "1" \
    "prev" \
    "1"

# ---- Test 19: GATE_8 role='test' stays CRITICAL (fail-safe — only 'bench' downgrades) ----
# 'test' is the documented third role value (dora: bench/live/test). It is NOT
# bench, so it MUST route loud. Guards against a refactor from `!= "bench"` to
# `== "live"` silently dropping the safety guarantee.
run_test \
    "Gate 8 role=test silent-strategy stays CRITICAL (fail-safe) (#446)" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=10
runs_1h=50
runs_24h=300
silent_strategies=998|SimRalph-99|NQ.v.0|bb_squeeze|NEVER|10|test|NONE|-|" \
    2 \
    "GATE_8.*silent-since-deployment regression.*role=test" \
    "" \
    "1" \
    "prev" \
    "1"

# ---- Test 20: GATE_8 EMPTY/unknown role stays CRITICAL (fail-safe — malformed → loud) ----
# An empty 7th field (NULL/malformed role) must land in the LOUD bucket, never
# the soft bench bucket. This is the silent-downgrade hazard the `!= "bench"`
# test (vs `== "live"`) is designed to be safe against.
run_test \
    "Gate 8 empty/unknown role silent-strategy stays CRITICAL (fail-safe) (#446)" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=10
runs_1h=50
runs_24h=300
silent_strategies=997|SimRalph-98|ES.v.0|orb|NEVER|10||NONE|-|" \
    2 \
    "GATE_8.*silent-since-deployment regression" \
    "" \
    "1" \
    "prev" \
    "1"

# ---- Test 21: GATE_9 role='test' at-cliff stays CRITICAL (fail-safe) ----
run_test \
    "Gate 9 role=test at-cliff stays CRITICAL (fail-safe) (#446)" \
"enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=10
runs_1h=50
runs_24h=300
gate9_cliff=996|SimRalph-97|NQ.v.0|bb_squeeze|-2100|2000|-100|CRITICAL|test" \
    2 \
    "GATE_9.*max_drawdown cliff.*role=test" \
    "" \
    "1" \
    "prev" \
    "1"

# ---- Test 22-24: Gate 14 warnings from the real pre-market script never veto ----
# Stage every other hard gate clean. The psql stub routes the actual Gate 14 query,
# and run_test asserts the process exit rather than a copied exit-code classifier.
GATE14_CLEAN_FIXTURE="enabled_count=12
null_session=0
stale_signal=0
open_positions=0
prior_orders=10
runs_1h=50
runs_24h=300"
run_test \
    "Gate 14 measured sub-floor stays WARNING and exits 0 (#2022)" \
    "$GATE14_CLEAN_FIXTURE
gate14_floor=303|SimRalph-44|bench|RTY.v.0|5|10" \
    0 \
    "GATE_14 WARNING:.*sl=5 floor=10" \
    "" "1" "prev" "1" \
    "CRITICAL gate failures|CRITICAL GATE_14|GATE_14:"

run_test \
    "Gate 14 unknown floor stays WARNING and exits 0 (#2022)" \
    "$GATE14_CLEAN_FIXTURE
gate14_floor=999|SimRalph-9|live|ZZ.v.0|3|NULL" \
    0 \
    "GATE_14 WARNING:.*floor=NULL" \
    "" "1" "prev" "1" \
    "CRITICAL gate failures|CRITICAL GATE_14|GATE_14:"

run_test \
    "Gate 14 psql failure stays WARNING and exits 0 (#2022)" \
    "$GATE14_CLEAN_FIXTURE
gate14_psql_error=1" \
    0 \
    "GATE_14 WARNING:.*risk failed \(rc=7\)" \
    "" "1" "prev" "1" \
    "CRITICAL gate failures|CRITICAL GATE_14|GATE_14:"

# ---- Summary ----
echo
echo "== Results: $PASS_COUNT passed, $FAIL_COUNT failed =="
if [[ "$FAIL_COUNT" -gt 0 ]]; then
    exit 1
fi
exit 0
