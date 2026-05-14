"""V4.1.38 / issue #224: Postgres-backed Telegram alert deduplication.

Three alert classes were spamming Jonathan with identical messages every
5-20 minutes for hours because dedup state lived in process memory and
either (a) reset between executor restarts, or (b) lived only inside one
alert path (e.g. `_last_follower_alert_sent` keyed by (strategy, follower)
but with a 300s window that re-fired roughly every 5 min indefinitely).

This module exposes two functions:

    should_fire(alert_type, subject_id, window_minutes=60) -> bool
        Returns True iff this is the first fire for the (alert_type,
        subject_id) key, OR `window_minutes` have elapsed since
        `first_fired`. Uses `INSERT ... ON CONFLICT (...) DO UPDATE SET
        last_fired = NOW()` so the upsert and the decision happen in a
        single round-trip. `RETURNING` reports whether the row was newly
        inserted and what the old `first_fired` was.

    acknowledge(alert_type, subject_id) -> None
        DELETE the dedup row so the next call to should_fire fires again.
        Called from recovery paths (e.g. `_clear_orphan_state` when the
        broker comes back and the sweep flatten succeeds).

Fail-OPEN posture (inverse of the executor's risk-gate fail-CLOSED rule):
if the DB is unreachable or the table is missing, `should_fire` returns
True and `acknowledge` is a no-op. The alert IS the recovery signal here —
silently dropping it because dedup infrastructure is broken would hide
real failures from the operator. Logged at WARNING so the infra failure
is still visible in the executor journal.

Migration: apply `scripts/migrate_v4-1-38_alert_dedup.sql` BEFORE
redeploying the executor. The helper survives a missing table by failing
open, but production should not run that way for long.
"""
from __future__ import annotations

import logging

# PR #230 review CRITICAL #1: import sqlalchemy.exc at module top so the
# narrow exception class is in scope at function-tail except clauses below.
# Lazy in the same try/except as `text` to keep the helper importable when
# sqlalchemy isn't available (tests stub it).
try:
    from sqlalchemy import exc as sqlalchemy_exc
except Exception:  # pragma: no cover — sqlalchemy unavailable in some tests
    class _NoSqlalchemyExc:  # noqa: D401
        """Shim so `except (sqlalchemy_exc.SQLAlchemyError, ...)` parses."""
        SQLAlchemyError = type("SQLAlchemyError", (Exception,), {})

    sqlalchemy_exc = _NoSqlalchemyExc()

log = logging.getLogger(__name__)


async def should_fire(
    alert_type: str,
    subject_id: str,
    window_minutes: int = 60,
) -> bool:
    """Return True iff the alert (alert_type, subject_id) should be sent now.

    Logic (single SQL statement, one round-trip):
      1. INSERT a new row with first_fired = last_fired = NOW().
      2. ON CONFLICT (PK), UPDATE last_fired = NOW() but leave first_fired
         alone.
      3. RETURNING (xmax = 0) tells us "was this an insert?" — when xmax
         is 0 the row is freshly inserted (no prior version), when it's
         non-zero the row pre-existed and we updated it.
      4. Also RETURN the (pre-update) first_fired so the caller can decide
         whether the window has elapsed.

    Fire-decision:
      - Newly inserted → fire (first ever, by definition).
      - Pre-existing and (NOW() - first_fired) >= window_minutes → fire
        AND reset first_fired = NOW() so the next window starts now
        (otherwise we'd fire on every call after the window expired).
      - Pre-existing and inside window → suppress.

    Fail-OPEN: any exception returns True. Better duplicate than drop.
    """
    # Import inside the function so test stubs that mock the executor's
    # sqlalchemy module at sys.modules level don't fail at module-import
    # time. This also defers the (heavy) sqlalchemy import to first call,
    # which keeps `import _alert_dedup` cheap.
    try:
        from sqlalchemy import text
        from src.database.connection import get_db
    except Exception as e:  # pragma: no cover — defensive
        log.warning("alert_dedup_import_failed: %s", str(e))
        return True

    # Two-step inside a single transaction: upsert + read existing
    # first_fired, then conditionally reset it. We could squash this into
    # one CTE statement, but the two-step form is dramatically easier to
    # read and the second statement only fires on the rare elapsed-window
    # case. Hot path is one INSERT.
    sql_upsert = text("""
        INSERT INTO alert_dedup (alert_type, subject_id, first_fired, last_fired)
        VALUES (:alert_type, :subject_id, NOW(), NOW())
        ON CONFLICT (alert_type, subject_id) DO UPDATE
          SET last_fired = NOW()
        RETURNING (xmax = 0) AS inserted,
                  first_fired,
                  EXTRACT(EPOCH FROM (NOW() - first_fired)) AS age_seconds
    """)

    sql_reset_window = text("""
        UPDATE alert_dedup
           SET first_fired = NOW(), ack_at = NULL
         WHERE alert_type = :alert_type AND subject_id = :subject_id
    """)

    try:
        with get_db() as db:
            row = db.execute(
                sql_upsert,
                {"alert_type": alert_type, "subject_id": subject_id},
            ).first()
            if row is None:
                # Shouldn't happen — RETURNING on a successful UPSERT
                # always yields a row. Be defensive: fail open.
                log.warning(
                    "alert_dedup_no_returning_row: alert_type=%s subject_id=%s",
                    alert_type, subject_id,
                )
                return True

            inserted = bool(row[0])
            age_seconds = float(row[2]) if row[2] is not None else 0.0

            if inserted:
                return True

            window_seconds = window_minutes * 60
            if age_seconds >= window_seconds:
                # Window elapsed — fire AND restart the window so the
                # next call inside the new window is suppressed.
                db.execute(
                    sql_reset_window,
                    {"alert_type": alert_type, "subject_id": subject_id},
                )
                return True

            return False
    except (sqlalchemy_exc.SQLAlchemyError, OSError, ConnectionError) as e:
        # Fail OPEN ONLY on transport / DB errors. The alert itself is
        # the recovery signal — losing it to a dedup-infra outage is
        # worse than a duplicate.
        # PR #230 review CRITICAL #1 (silent-failure-hunter): the prior
        # blanket `except Exception` mirrored the bug PR #228 just fixed
        # in `_send_telegram` — programming errors (NameError, TypeError,
        # KeyError, ImportError) and `asyncio.CancelledError` would all
        # be swallowed, producing permanent fail-OPEN spam with no stack
        # trace pointing back to the actual bug. Narrowed.
        log.warning(
            "alert_dedup_should_fire_error: alert_type=%s subject_id=%s error=%s",
            alert_type, subject_id, str(e),
        )
        return True


async def acknowledge(alert_type: str, subject_id: str) -> None:
    """Clear the dedup row so the next `should_fire(...)` fires again.

    Called from recovery paths (e.g. orphan quarantine cleared, divergence
    resolved) so when the same condition recurs we tell the operator about
    it instead of silently suppressing under the old dedup window.

    Fail-OPEN: errors are logged and swallowed. The dedup row will time
    out naturally on the next `window_minutes` boundary anyway, so a
    failed acknowledge is at worst a delayed re-alert.
    """
    try:
        from sqlalchemy import text
        from src.database.connection import get_db
    except Exception as e:  # pragma: no cover — defensive
        log.warning("alert_dedup_import_failed: %s", str(e))
        return

    sql = text("""
        DELETE FROM alert_dedup
         WHERE alert_type = :alert_type AND subject_id = :subject_id
    """)
    try:
        with get_db() as db:
            db.execute(sql, {"alert_type": alert_type, "subject_id": subject_id})
    except (sqlalchemy_exc.SQLAlchemyError, OSError, ConnectionError) as e:
        # PR #230 review CRITICAL #1: same narrowing as should_fire above —
        # transport/DB errors only. Programming errors propagate so dev
        # sees them.
        log.warning(
            "alert_dedup_acknowledge_error: alert_type=%s subject_id=%s error=%s",
            alert_type, subject_id, str(e),
        )
