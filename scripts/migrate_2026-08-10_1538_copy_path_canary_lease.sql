-- ═══════════════════════════════════════════════════════════════════════════
-- migrate_2026-08-10_1538_copy_path_canary_lease.sql  (#1538)
-- ═══════════════════════════════════════════════════════════════════════════
-- Part 1 — bounded canary ownership leases.
--
-- The scheduled copy-path canary (#1268) intentionally opens a synthetic
-- position on a sim master. The live executor's position reconciler correctly
-- treats an unexplained broker position as an orphan and flattens it. On
-- 2026-08-10 the two overlapped: the canary bought 1 GC on SimCT-Bulenox-2 at
-- 12:45:10Z, the copier mirrored it onto funded follower BX-M103090050562, and
-- the reconciler flattened the "orphan" 53 seconds later while raising a
-- Ralph Position Mismatch alert attributed to strategy 913 — a seat that had
-- not traded.
--
-- This table is the shared ownership protocol the two components lacked. The
-- canary registers a lease BEFORE submitting its entry; reconciliation defers
-- flattening only for an exact, unreleased, unexpired lease on the same
-- (account, symbol_root).
--
-- The bounded-expiry CHECK is the load-bearing safety property: it is enforced
-- by the DATABASE, not by the canary. A crashed, hung, or buggy canary can
-- therefore never write a lease that suppresses orphan remediation for longer
-- than 15 minutes, whatever the client code believes. Every other guarantee in
-- this design is client-side and could regress; this one cannot.
--
-- Additive and idempotent: re-running leaves an existing table intact.
--
-- Part 2 — backfill the canary follower fills the tagging cap refused to stamp.
--
-- Apply on ralph-live (money-path DB):
--   PGPASSWORD=... psql -h 127.0.0.1 -U ralph -d ralph \
--     -f scripts/migrate_2026-08-10_1538_copy_path_canary_lease.sql
-- ═══════════════════════════════════════════════════════════════════════════

BEGIN;

-- ── Part 1: the lease table ────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS copy_path_canary_leases (
    run_id       TEXT PRIMARY KEY,
    account      TEXT NOT NULL,
    symbol_root  TEXT NOT NULL,
    acquired_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at   TIMESTAMPTZ NOT NULL,
    released_at  TIMESTAMPTZ,
    release_note TEXT,

    -- Non-empty keys: a blank account or symbol would match nothing on the
    -- reconciler side, but it would also record an unauditable lease. Refuse it
    -- at write time instead.
    CONSTRAINT copy_path_canary_leases_keys_present
        CHECK (run_id <> '' AND account <> '' AND symbol_root <> ''),

    -- Case is normalised on write so the reconciler's exact-match lookup cannot
    -- be defeated by a client that upper-cased one side and not the other.
    CONSTRAINT copy_path_canary_leases_symbol_upper
        CHECK (symbol_root = UPPER(symbol_root)),

    -- THE bounded-expiry guarantee. 15 minutes is ~2x the canary wrapper's own
    -- 420s timeout, so a legitimate run always fits, and an abandoned lease is
    -- structurally incapable of leaving a position unmanaged beyond it.
    CONSTRAINT copy_path_canary_leases_bounded
        CHECK (expires_at > acquired_at
               AND expires_at <= acquired_at + INTERVAL '15 minutes')
);

COMMENT ON TABLE copy_path_canary_leases IS
  'Bounded ownership leases for copy-path-canary (#1268) synthetic positions (#1538). '
  'A row that is unreleased and unexpired tells the live executor''s position '
  'reconciler that a broker position on (account, symbol_root) is an intentional '
  'canary hold, not an orphan. Every other state fails closed to orphan flattening.';

COMMENT ON COLUMN copy_path_canary_leases.run_id IS
  'Unique per canary run. The reconciler logs it as ownership evidence, so an '
  'incident can always be traced back to the exact run that took the lease.';

COMMENT ON COLUMN copy_path_canary_leases.expires_at IS
  'Hard bound on suppression. DB-enforced to <= acquired_at + 15 minutes (#1538).';

COMMENT ON COLUMN copy_path_canary_leases.released_at IS
  'Set by the canary AFTER its flatten-and-verify step on every exit path, '
  'including the not-flat path — handing an un-flattenable position straight '
  'back to orphan reconciliation is strictly safer than holding the lease.';

-- Partial index on exactly the reconciler's lookup shape. Keeping released rows
-- out of the index keeps it tiny (one live row at a time in practice) while the
-- table stays a full audit trail of every canary hold.
CREATE INDEX IF NOT EXISTS idx_copy_path_canary_leases_active
    ON copy_path_canary_leases (account, symbol_root, expires_at)
    WHERE released_at IS NULL;

-- ── Part 2: backfill the untagged canary follower round trips ───────────────
--
-- `tag_canary_mirror_fills` caps how many follower rows it will re-classify, and
-- the cap was derived from the leader fill count observed at ENTRY (1). A canary
-- round trip produces TWO follower rows (entry + exit), so every completed run
-- exceeded its own cap and refused to tag anything — visible in
-- engine/copy_path_canary.log as "refused to tag 2 follower rows ... expected <= 1"
-- on 2026-08-05, -06, -07 and -10.
--
-- Only those four runs are backfilled. Each is proven canary-owned by that log
-- line naming the exact account and symbol. Earlier `mirror` rows in the same
-- clock window are deliberately left alone: without a log line asserting canary
-- ownership, re-classifying a row would hide a possibly-genuine mirror fill from
-- the money-path audit — the exact failure `tag_canary_mirror_fills` refuses to
-- risk.
--
-- Idempotent: the predicate only matches rows still classified 'mirror'.

DO $$
DECLARE
    -- (account, symbol root, UTC date) triples, each proven by a log line.
    _runs TEXT[][] := ARRAY[
        ARRAY['BX-M103090050562',  'MNQ', '2026-08-05'],
        ARRAY['TDFYSL50948981871', 'M2K', '2026-08-06'],
        ARRAY['APEX2573690000058', 'NQ',  '2026-08-07'],
        ARRAY['BX-M103090050562',  'GC',  '2026-08-10']
    ];
    _account TEXT;
    _symbol  TEXT;
    _day     DATE;
    _matched INTEGER;
    _tagged  INTEGER;
    _total   INTEGER := 0;
    i        INTEGER;
BEGIN
    FOR i IN 1 .. array_length(_runs, 1) LOOP
        _account := _runs[i][1];
        _symbol  := _runs[i][2];
        _day     := _runs[i][3]::DATE;

        -- Over-match guard. A canary round trip is two legs; anything more in
        -- this six-minute window is traffic this migration cannot attribute, so
        -- refuse the whole backfill rather than mis-stamp a real mirror fill.
        SELECT COUNT(*) INTO _matched
          FROM nt_executions
         WHERE account = _account
           AND UPPER(SPLIT_PART(instrument, ' ', 1)) = _symbol
           AND nt_time >= (_day + TIME '12:44') AT TIME ZONE 'UTC'
           AND nt_time <  (_day + TIME '12:50') AT TIME ZONE 'UTC'
           AND classification IN ('mirror', 'copy_path_canary_mirror');

        IF _matched > 2 THEN
            RAISE EXCEPTION
                'migrate #1538: refusing backfill — % rows match %/% on %, expected <= 2 '
                '(cannot attribute the surplus to the canary)',
                _matched, _account, _symbol, _day;
        END IF;

        UPDATE nt_executions
           SET classification = 'copy_path_canary_mirror',
               reconciled_at  = COALESCE(reconciled_at, NOW())
         WHERE account = _account
           AND UPPER(SPLIT_PART(instrument, ' ', 1)) = _symbol
           AND nt_time >= (_day + TIME '12:44') AT TIME ZONE 'UTC'
           AND nt_time <  (_day + TIME '12:50') AT TIME ZONE 'UTC'
           AND classification = 'mirror';
        GET DIAGNOSTICS _tagged = ROW_COUNT;
        _total := _total + _tagged;

        RAISE NOTICE 'migrate #1538: %/% on % — % matched, % re-classified',
            _account, _symbol, _day, _matched, _tagged;
    END LOOP;

    RAISE NOTICE 'migrate #1538: backfill complete — % row(s) re-classified as copy_path_canary_mirror', _total;
END $$;

COMMIT;
