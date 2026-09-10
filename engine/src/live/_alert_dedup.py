"""V4.1.38 / issue #224 + #231: Postgres-backed Telegram alert deduplication.

Three alert classes were spamming Jonathan with identical messages every
5-20 minutes for hours because dedup state lived in process memory and
either (a) reset between executor restarts, or (b) lived only inside one
alert path (e.g. `_last_follower_alert_sent` keyed by (strategy, follower)
but with a 300s window that re-fired roughly every 5 min indefinitely).

This module exposes two functions:

    should_fire(alert_type, subject_id, window_minutes=60) -> bool
        Returns True iff this is the first fire for the (alert_type,
        subject_id) key, OR `window_minutes` have elapsed since
        `first_fired`. Single CTE: INSERT ... ON CONFLICT (...) DO UPDATE
        with a CASE expression that conditionally resets first_fired when
        the window has elapsed. The whole decision lands in ONE round-trip,
        and `RETURNING (xmax = 0 OR first_fired = NOW())` tells us whether
        the alert should fire.

    acknowledge(alert_type, subject_id) -> None
        DELETE the dedup row so the next call to should_fire fires again.
        Called from recovery paths (e.g. `_clear_orphan_state` when the
        broker comes back and the sweep flatten succeeds).

V4.1.39 / issue #231 changes:
    - C2: switched from sync `get_db()` to async `get_async_db()` so the
      helper does not stall the executor event loop under pool exhaustion
      (3 sync + 5 max overflow; 4 hot paths competing).
    - H1: collapsed the prior 2-statement upsert (UPSERT, then conditional
      UPDATE first_fired) into a single CTE with a CASE expression. The
      previous form had a race at window boundary: two concurrent callers
      both saw the pre-reset first_fired, both returned True, and the
      window-reset UPDATE ran twice harmlessly. Single statement closes
      that race — the CASE expression runs atomically inside ON CONFLICT.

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

    V4.1.39 / issue #231 H1: single CTE with CASE expression — no 2-statement
    window-boundary race. The whole decision (insert-or-update, conditional
    window-reset, return fire-or-suppress) lands in one round-trip:

      ON CONFLICT (alert_type, subject_id) DO UPDATE SET
        last_fired  = NOW(),
        first_fired = CASE
          WHEN NOW() - alert_dedup.first_fired >= make_interval(mins => :w)
          THEN NOW()                  -- window elapsed: restart it
          ELSE alert_dedup.first_fired -- inside window: leave alone
        END
      RETURNING (xmax = 0 OR first_fired = last_fired) AS should_fire

    `xmax = 0` is true when the row was freshly inserted (first fire).
    `first_fired = last_fired` is true when the CASE above just reset
    first_fired to NOW() (and last_fired is also NOW() from the SET above) —
    i.e. the window just elapsed. Either condition → fire.

    Fail-OPEN: any exception returns True. Better duplicate than drop.
    """
    # Import inside the function so test stubs that mock the executor's
    # sqlalchemy module at sys.modules level don't fail at module-import
    # time. This also defers the (heavy) sqlalchemy import to first call,
    # which keeps `import _alert_dedup` cheap.
    try:
        from sqlalchemy import text
        from src.database.connection import get_async_db
    except Exception as e:  # pragma: no cover — defensive
        log.warning("alert_dedup_import_failed: %s", str(e))
        return True

    # V4.1.39 / H1: single CTE with CASE expression. No second UPDATE.
    # Note: `make_interval(mins => :window_minutes)` is Postgres-only;
    # we already depend on Postgres elsewhere (alert_dedup migration uses
    # `timestamptz`).
    sql = text("""
        INSERT INTO alert_dedup (alert_type, subject_id, first_fired, last_fired)
        VALUES (:alert_type, :subject_id, NOW(), NOW())
        ON CONFLICT (alert_type, subject_id) DO UPDATE
          SET last_fired = NOW(),
              first_fired = CASE
                  WHEN NOW() - alert_dedup.first_fired
                       >= make_interval(mins => :window_minutes)
                  THEN NOW()
                  ELSE alert_dedup.first_fired
              END
        RETURNING (xmax = 0 OR first_fired = last_fired) AS should_fire
    """)

    try:
        async with get_async_db() as db:
            result = await db.execute(
                sql,
                {
                    "alert_type": alert_type,
                    "subject_id": subject_id,
                    "window_minutes": window_minutes,
                },
            )
            row = result.first()
            if row is None:
                # Shouldn't happen — RETURNING on a successful UPSERT
                # always yields a row. Be defensive: fail open.
                log.warning(
                    "alert_dedup_no_returning_row: alert_type=%s subject_id=%s",
                    alert_type, subject_id,
                )
                return True
            return bool(row[0])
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


async def has_fired_once(alert_type: str, subject_id: str) -> bool:
    """Return whether a terminal alert was successfully delivered for this incident.

    Fail-open: a DB error returns ``False`` so the caller retries the operator
    page rather than treating an unknown dedup state as already delivered.
    """
    try:
        from sqlalchemy import text
        from src.database.connection import get_async_db
    except Exception as e:  # pragma: no cover — defensive
        log.warning("alert_dedup_import_failed: %s", str(e))
        return False

    sql = text("""
        SELECT EXISTS (
            SELECT 1 FROM alert_dedup
             WHERE alert_type = :alert_type AND subject_id = :subject_id
        ) AS has_fired
    """)
    try:
        async with get_async_db() as db:
            result = await db.execute(
                sql, {"alert_type": alert_type, "subject_id": subject_id}
            )
            row = result.first()
            if row is None:
                log.warning(
                    "alert_dedup_no_returning_row: alert_type=%s subject_id=%s",
                    alert_type, subject_id,
                )
                return False
            return bool(row[0])
    except (sqlalchemy_exc.SQLAlchemyError, OSError, ConnectionError) as e:
        log.warning(
            "alert_dedup_has_fired_once_error: alert_type=%s subject_id=%s error=%s",
            alert_type, subject_id, str(e),
        )
        return False


async def record_fired_once(alert_type: str, subject_id: str) -> None:
    """Persist a terminal-alert delivery after its transport confirms success.

    This is intentionally separate from :func:`has_fired_once`: persisting a
    dedup row *before* a Telegram send could permanently suppress a page that
    never arrived. A rare concurrent duplicate is safer than that failure mode.
    """
    try:
        from sqlalchemy import text
        from src.database.connection import get_async_db
    except Exception as e:  # pragma: no cover — defensive
        log.warning("alert_dedup_import_failed: %s", str(e))
        return

    sql = text("""
        INSERT INTO alert_dedup (alert_type, subject_id, first_fired, last_fired)
        VALUES (:alert_type, :subject_id, NOW(), NOW())
        ON CONFLICT (alert_type, subject_id) DO NOTHING
    """)
    try:
        async with get_async_db() as db:
            await db.execute(sql, {"alert_type": alert_type, "subject_id": subject_id})
    except (sqlalchemy_exc.SQLAlchemyError, OSError, ConnectionError) as e:
        log.warning(
            "alert_dedup_record_fired_once_error: alert_type=%s subject_id=%s error=%s",
            alert_type, subject_id, str(e),
        )


def should_fire_sync(
    alert_type: str,
    subject_id: str,
    window_minutes: int = 60,
) -> bool:
    """Synchronous twin of :func:`should_fire`, for callers without a loop.

    Identical single-CTE upsert + CASE window-reset, run through the sync
    engine (`get_db`). Use this from synchronous code that processes more
    than one subject per process — e.g. `eval_threshold_monitor` iterating
    multiple NULL-target accounts in one run.

    WHY THIS EXISTS (issue: eval_threshold NULL-target spam, 2026-05-28):
    the async `should_fire` must NOT be wrapped in `asyncio.run()` more than
    once per process. The module-level async engine (connection.py
    `async_engine`) pools asyncpg connections bound to the event loop they
    were created on. `asyncio.run()` opens and CLOSES a fresh loop per call,
    so the second call reuses a pooled connection bound to the now-closed
    loop and raises "got Future <…> attached to a different loop". That
    exception failed the dedup OPEN on every run, so the 2nd+ NULL-target
    account re-alerted every 5 min and never persisted a dedup row. The sync
    engine has no event-loop affinity, so repeated calls in a loop are safe.

    Fail-OPEN on transport/DB errors — identical posture to `should_fire`.
    """
    try:
        from sqlalchemy import text
        from src.database.connection import get_db
    except Exception as e:  # pragma: no cover — defensive
        log.warning("alert_dedup_import_failed: %s", str(e))
        return True

    sql = text("""
        INSERT INTO alert_dedup (alert_type, subject_id, first_fired, last_fired)
        VALUES (:alert_type, :subject_id, NOW(), NOW())
        ON CONFLICT (alert_type, subject_id) DO UPDATE
          SET last_fired = NOW(),
              first_fired = CASE
                  WHEN NOW() - alert_dedup.first_fired
                       >= make_interval(mins => :window_minutes)
                  THEN NOW()
                  ELSE alert_dedup.first_fired
              END
        RETURNING (xmax = 0 OR first_fired = last_fired) AS should_fire
    """)

    try:
        with get_db() as db:
            row = db.execute(
                sql,
                {
                    "alert_type": alert_type,
                    "subject_id": subject_id,
                    "window_minutes": window_minutes,
                },
            ).first()
            if row is None:
                log.warning(
                    "alert_dedup_no_returning_row: alert_type=%s subject_id=%s",
                    alert_type, subject_id,
                )
                return True
            return bool(row[0])
    except (sqlalchemy_exc.SQLAlchemyError, OSError, ConnectionError) as e:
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

    V4.1.39 / issue #231 C2: switched to `get_async_db()` so the helper
    does not stall the event loop under sync-pool exhaustion.

    Fail-OPEN: errors are logged and swallowed. The dedup row will time
    out naturally on the next `window_minutes` boundary anyway, so a
    failed acknowledge is at worst a delayed re-alert.
    """
    try:
        from sqlalchemy import text
        from src.database.connection import get_async_db
    except Exception as e:  # pragma: no cover — defensive
        log.warning("alert_dedup_import_failed: %s", str(e))
        return

    sql = text("""
        DELETE FROM alert_dedup
         WHERE alert_type = :alert_type AND subject_id = :subject_id
    """)
    try:
        async with get_async_db() as db:
            await db.execute(
                sql, {"alert_type": alert_type, "subject_id": subject_id}
            )
    except (sqlalchemy_exc.SQLAlchemyError, OSError, ConnectionError) as e:
        # PR #230 review CRITICAL #1: same narrowing as should_fire above —
        # transport/DB errors only. Programming errors propagate so dev
        # sees them.
        log.warning(
            "alert_dedup_acknowledge_error: alert_type=%s subject_id=%s error=%s",
            alert_type, subject_id, str(e),
        )


def classify_fire_sync(
    alert_type: str,
    subject_id: str,
    reminder_minutes: int = 240,
) -> str:
    """Classify a heartbeat finding without mutating its dedup row.

    Heartbeats need edge-triggered incidents rather than the legacy helper's
    periodic upsert: a first observation must page even while Globex is closed,
    while an already-open incident is only eligible for a market-hours reminder.
    The elapsed-time decision remains in Postgres so timestamps retain their
    database timezone semantics. Fail-OPEN returns ``"new"`` because losing the
    recovery alert during a dedup outage is riskier than a duplicate page.
    """
    try:
        from sqlalchemy import text
        from src.database.connection import get_db
    except (ImportError, OSError, ConnectionError) as e:  # pragma: no cover - defensive
        log.warning("alert_dedup_import_failed: %s", str(e))
        return "new"

    sql = text("""
        SELECT NOW() - last_fired >= make_interval(mins => :reminder_minutes)
                 AS reminder_due
          FROM alert_dedup
         WHERE alert_type = :alert_type AND subject_id = :subject_id
    """)
    try:
        with get_db() as db:
            row = db.execute(
                sql,
                {
                    "alert_type": alert_type,
                    "subject_id": subject_id,
                    "reminder_minutes": reminder_minutes,
                },
            ).first()
            if row is None:
                return "new"
            return "reminder" if bool(row[0]) else "suppressed"
    except (sqlalchemy_exc.SQLAlchemyError, OSError, ConnectionError) as e:
        log.warning(
            "alert_dedup_classify_fire_error: alert_type=%s subject_id=%s error=%s",
            alert_type, subject_id, str(e),
        )
        return "new"


def record_fire_sync(alert_type: str, subject_id: str) -> None:
    """Record a delivered heartbeat edge or reminder after it is surfaced.

    Keeping this separate from classification lets a closed-market reminder stay
    quiet without extending its timer, so the incident remains eligible as soon
    as Globex reopens. Fail-OPEN preserves visibility if dedup storage is down.

    Issue #1846: the upsert also clears ``ack_at``, so a re-fire reopens a
    cooldown-acked incident — without this, an acked row could never resolve
    again after a genuine recurrence.
    """
    try:
        from sqlalchemy import text
        from src.database.connection import get_db
    except (ImportError, OSError, ConnectionError) as e:  # pragma: no cover - defensive
        log.warning("alert_dedup_import_failed: %s", str(e))
        return

    sql = text("""
        INSERT INTO alert_dedup (alert_type, subject_id, first_fired, last_fired)
        VALUES (:alert_type, :subject_id, NOW(), NOW())
        ON CONFLICT (alert_type, subject_id) DO UPDATE SET last_fired = NOW(), ack_at = NULL
    """)
    try:
        with get_db() as db:
            db.execute(sql, {"alert_type": alert_type, "subject_id": subject_id})
    except (sqlalchemy_exc.SQLAlchemyError, OSError, ConnectionError) as e:
        log.warning(
            "alert_dedup_record_fire_error: alert_type=%s subject_id=%s error=%s",
            alert_type, subject_id, str(e),
        )


def acknowledge_sync(
    alert_type: str,
    subject_id: str,
    cooldown_minutes: int | None = None,
) -> None:
    """Resolve a heartbeat incident so a later recurrence re-pages.

    Two modes (issue #1846):

    * ``cooldown_minutes is None`` (default, backward compatible): DELETE the
      dedup row. The next staleness observation classifies as a brand-new
      edge. Existing callers (``scripts/dark_follower_liveness.py``,
      ``scripts/overnight_follower_heartbeat.py``) keep this behavior.
    * ``cooldown_minutes`` given: UPSERT instead of delete — ``ack_at`` is
      set and ``last_fired`` bumped, so the subject is closed for
      ``cooldown_minutes`` and only then eligible again as a reminder via
      ``classify_fire_sync``. This suppresses the ALARM/RESOLVED flap around
      a threshold (observed 13-minute ALARM→RESOLVED cycles, #1846) without
      losing the incident: ``record_fire_sync`` clears ``ack_at`` on the next
      real fire, reopening it so a later resolve is possible again.
      Enforcement note: the value is not bound into the SQL — the cooldown
      is realized by the ``last_fired`` bump interacting with
      ``classify_fire_sync``'s reminder window, so callers MUST pass the
      same interval they use for classification (an arbitrary value would
      not independently shorten or lengthen suppression).

    Fail-OPEN leaves the old row in place if storage is unavailable.
    """
    try:
        from sqlalchemy import text
        from src.database.connection import get_db
    except (ImportError, OSError, ConnectionError) as e:  # pragma: no cover - defensive
        log.warning("alert_dedup_import_failed: %s", str(e))
        return

    if cooldown_minutes is None:
        sql = text("""
            DELETE FROM alert_dedup
             WHERE alert_type = :alert_type AND subject_id = :subject_id
        """)
        params: dict[str, object] = {
            "alert_type": alert_type,
            "subject_id": subject_id,
        }
    else:
        sql = text("""
            INSERT INTO alert_dedup (alert_type, subject_id, first_fired, last_fired, ack_at)
            VALUES (:alert_type, :subject_id, NOW(), NOW(), NOW())
            ON CONFLICT (alert_type, subject_id)
            DO UPDATE SET last_fired = NOW(), ack_at = NOW()
        """)
        params = {
            "alert_type": alert_type,
            "subject_id": subject_id,
        }

    try:
        with get_db() as db:
            db.execute(sql, params)
    except (sqlalchemy_exc.SQLAlchemyError, OSError, ConnectionError) as e:
        log.warning(
            "alert_dedup_acknowledge_sync_error: alert_type=%s subject_id=%s error=%s",
            alert_type, subject_id, str(e),
        )


def list_open_subjects_sync(alert_type: str) -> list[str]:
    """Return tracked heartbeat incidents so disappeared subjects can resolve.

    Only UNacked rows count as open incidents (``ack_at IS NULL``, #1846): a
    cooldown-acked row is a deliberately closed incident for its cooldown
    window, and resolving it again would defeat the flap suppression. This
    matches the ``ack_at`` convention already used by
    ``scripts/daily_digest.py`` and ``scripts/critical_alert_promoter.py``,
    and the partial index ``idx_alert_dedup_ack_at`` supports the filter.
    DELETE-ack callers are unaffected — their rows never carry ``ack_at``.

    The heartbeat compares this durable set with findings from the current run;
    an empty fallback deliberately emits no potentially false resolutions during
    a database outage. That is the safe fail-OPEN direction for this alert path.
    """
    try:
        from sqlalchemy import text
        from src.database.connection import get_db
    except (ImportError, OSError, ConnectionError) as e:  # pragma: no cover - defensive
        log.warning("alert_dedup_import_failed: %s", str(e))
        return []

    sql = text("""
        SELECT subject_id
          FROM alert_dedup
         WHERE alert_type = :alert_type
           AND ack_at IS NULL
    """)
    try:
        with get_db() as db:
            return [str(row[0]) for row in db.execute(sql, {"alert_type": alert_type})]
    except (sqlalchemy_exc.SQLAlchemyError, OSError, ConnectionError) as e:
        log.warning(
            "alert_dedup_list_open_subjects_error: alert_type=%s error=%s",
            alert_type, str(e),
        )
        return []
