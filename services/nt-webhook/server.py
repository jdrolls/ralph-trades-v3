"""
ralph-nt-webhook — receives fill-event POSTs from the RalphFillsExporter
NinjaScript add-on on the Windows NT VPS and writes raw NT execution rows
into nt_executions. Also receives /account_snapshot POSTs (issue #201) and
writes them into nt_account_snapshots so prop-farm balance updates run off
broker truth, not sim-master P&L (gotcha #83). Also receives /order_update
POSTs (issue #752) — NT OrderUpdate state transitions — and writes them into
nt_order_events so the entry-fill → bracket-stop placement gap is measured
directly. Also receives /tick_heartbeat POSTs (issue #571 Ask #2) — per-instrument
market-data liveness heartbeats from the NT sim-master — and writes them into
nt_tick_heartbeats so the executor can detect a FROZEN NT feed before a stale
fill is booked.

Bind: tailscale IP only (reachable from tailnet peers, not public internet).
Auth: Bearer token in Authorization header.

Required env:
    RALPH_NT_WEBHOOK_TOKEN   — shared secret (32-byte hex)
Optional env:
    RALPH_NT_WEBHOOK_HOST    — default 100.92.182.40 (ralph-live tailscale IP)
    RALPH_NT_WEBHOOK_PORT    — default 8900
    RALPH_DB_DSN             — default dbname=ralph user=ralph password=ralph host=localhost
"""
import hmac
import json
import logging
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg2
import psycopg2.extras
from psycopg2.extras import Json

AUTH_TOKEN = os.environ.get("RALPH_NT_WEBHOOK_TOKEN")
if not AUTH_TOKEN:
    print("ERROR: RALPH_NT_WEBHOOK_TOKEN env var required", file=sys.stderr)
    sys.exit(1)

DB_DSN = os.environ.get("RALPH_DB_DSN", "dbname=ralph user=ralph password=ralph host=localhost")
# PR #1504 review: default was the RETIRED dora box's tailscale IP — a fresh
# deploy without RALPH_NT_WEBHOOK_HOST set would crash-loop on bind
# (cannot assign requested address). ralph-live's tailnet IP is the home.
BIND_HOST = os.environ.get("RALPH_NT_WEBHOOK_HOST", "100.92.182.40")
BIND_PORT = int(os.environ.get("RALPH_NT_WEBHOOK_PORT", "8900"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("ralph-nt-webhook")

INSERT_SQL = """
INSERT INTO nt_executions
    (execution_id, order_id, account, instrument, side, price, quantity, nt_time, raw_json)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (execution_id) DO NOTHING
RETURNING id
"""

REQUIRED_FIELDS = ("execution_id", "account", "instrument", "side", "price", "quantity", "timestamp")

# ── issue #1354: fill-identity guard for the degraded (empty order_id) path ──
#
# RalphFillsExporter composites execution_id as `{account}_{orderId}_{ts}`. When
# NT re-fires Account.ExecutionUpdate on a broker RECONNECT it replays the
# session's executions with `ex.Order` DETACHED, so orderId degrades to "" and
# the id becomes `ACCOUNT__<ts>` — a DIFFERENT key for the SAME physical fill.
# `nt_executions_execution_id_key` therefore cannot collapse the pair, and the
# authoritative reconciliation surface admits a phantom fill.
# (Confirmed 2026-07-29: Bulenox-Rithmic reconnected at 20:54:54.726Z and six
# 13:3x fills were re-POSTed at 20:54:54.695–.720Z, all with order_id=''.)
#
# So when order_id is absent/empty we insert only if no row already carries the
# same PHYSICAL fill identity — (account, instrument, side, quantity, price,
# nt_time). The populated-order_id path keeps INSERT_SQL byte-identical: the
# money path must not change shape, and two genuine same-millisecond partial
# fills at one price legitimately share this tuple while carrying distinct
# order ids. The guard is therefore scoped to the one degraded case that can
# bypass the unique key. Casts are explicit so `numeric = numeric` and
# `timestamptz = timestamptz` compare exactly rather than through a float.
FILL_IDENTITY_INSERT_SQL = """
INSERT INTO nt_executions
    (execution_id, order_id, account, instrument, side, price, quantity, nt_time, raw_json)
SELECT %s, %s, %s, %s, %s, %s::numeric, %s, %s::timestamptz, %s
WHERE NOT EXISTS (
    SELECT 1 FROM nt_executions
     WHERE account    = %s
       AND instrument = %s
       AND side       = %s
       AND quantity   = %s
       AND price      = %s::numeric
       AND nt_time    = %s::timestamptz
)
ON CONFLICT (execution_id) DO NOTHING
RETURNING id
"""


def fill_order_id(payload) -> str:
    """Normalized order_id for a /fills payload — "" when unresolvable.

    The exporter sends `""` (not null) when `ex.Order` is detached, and a
    whitespace-only value is just as unresolvable, so both collapse to "".
    """
    return str(payload.get("order_id") or "").strip()


def fill_insert_plan(payload):
    """Return (sql, params, guarded) for a /fills insert — issue #1354.

    Pure and side-effect free so the routing decision is unit-testable without a
    database: the empty-order_id payload MUST take the fill-identity guard, and
    the normal path MUST keep the unchanged 9-parameter INSERT_SQL.
    """
    order_id = fill_order_id(payload)
    core = (
        payload["execution_id"],
        order_id,
        payload["account"],
        payload["instrument"],
        payload["side"],
        payload["price"],
        payload["quantity"],
        payload["timestamp"],
        Json(payload),
    )
    if order_id:
        return INSERT_SQL, core, False
    identity = (
        payload["account"],
        payload["instrument"],
        payload["side"],
        payload["quantity"],
        payload["price"],
        payload["timestamp"],
    )
    return FILL_IDENTITY_INSERT_SQL, core + identity, True

# /account_snapshot — issue #201. Inserts into nt_account_snapshots; the
# update_prop_farm_balances.py LATERAL-joins on the latest row per
# account_name. cash_value and net_liquidation are NOT NULL; the rest are
# optional (NT may deliver them in separate AccountItem ticks).
SNAPSHOT_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtext(%s))"

SNAPSHOT_INSERT_SQL = """
INSERT INTO nt_account_snapshots
    (account_name, cash_value, net_liquidation, realized_pnl, unrealized_pnl, buying_power,
     observed_at, source, event_observed_at, connection_state)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
RETURNING id
"""

SNAPSHOT_REQUIRED_FIELDS = ("account", "cash_value", "net_liquidation", "observed_at")

# /order_update — issue #752 (AC-5 follow-up to #654/#661). Persists NT
# OrderUpdate state transitions so the entry-fill → bracket-stop PLACEMENT gap
# is measured directly. UNIQUE (account, order_id, order_state, nt_time) dedups
# exact retries without dropping a recycled OrderId's event on a later session
# (a bare OrderId is not durably unique across daily NT restarts — same reason
# /fills composites execution_id). The exporter also dedups client-side per
# (order_id, order_state) within a session, so this ON CONFLICT DO NOTHING only
# ever fires on a genuine network retry of the identical event.
ORDER_INSERT_SQL = """
INSERT INTO nt_order_events
    (order_id, account, instrument, order_name, order_type, order_action,
     order_state, oco_id, quantity, limit_price, stop_price, nt_time, raw_json,
     native_reason, decision_fingerprint)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (account, order_id, order_state, nt_time) DO NOTHING
RETURNING id
"""
# Source deploy can precede the #1660 schema migration. This legacy insert still
# durably preserves the full order payload in raw_json; it never pretends the
# explicit finality columns were written. Once both columns exist, only the full
# insert above is used. A partially applied schema is an error, not a downgrade.
ORDER_INSERT_LEGACY_SQL = """
INSERT INTO nt_order_events
    (order_id, account, instrument, order_name, order_type, order_action,
     order_state, oco_id, quantity, limit_price, stop_price, nt_time, raw_json)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (account, order_id, order_state, nt_time) DO NOTHING
RETURNING id
"""
ORDER_FINALITY_COLUMNS = frozenset({"native_reason", "decision_fingerprint"})
ORDER_FINALITY_COLUMN_SQL = """
SELECT column_name
  FROM information_schema.columns
 WHERE table_schema = 'public' AND table_name = 'nt_order_events'
   AND column_name IN ('native_reason', 'decision_fingerprint')
"""

ORDER_REQUIRED_FIELDS = ("order_id", "account", "instrument", "order_state", "timestamp")


def normalized_native_reason(payload):
    """Extract bounded native rejection text without treating it as execution proof."""
    for key in ("native_reason", "reason", "error", "error_message", "message", "reject_reason"):
        value = payload.get(key)
        if value is not None:
            text = " ".join(str(value).split())
            return text[:512] or None
    return None


def order_decision_fingerprint(payload):
    """Accept only a canonical optional source fingerprint for fail-closed matching."""
    value = payload.get("decision_fingerprint")
    if value is None:
        return None
    value = str(value).strip().lower()
    return value if len(value) == 64 and all(ch in "0123456789abcdef" for ch in value) else None


def order_insert_plan(available_columns, payload, quantity, limit_price, stop_price):
    """Choose a schema-safe order-event insert without discarding evidence.

    Before #1660, raw_json is the durable receipt and callers receive an explicit
    migration-required warning. After #1660, both indexed finality fields are
    written. Seeing exactly one column means the database contract is altered or
    partially migrated, so raise rather than silently losing correlation data.
    """
    available = frozenset(available_columns)
    core = (
        payload["order_id"], payload["account"], payload["instrument"],
        payload.get("order_name"), payload.get("order_type"), payload.get("order_action"),
        payload["order_state"], payload.get("oco_id"), quantity, limit_price,
        stop_price, payload["timestamp"], Json(payload),
    )
    finality_columns = available & ORDER_FINALITY_COLUMNS
    if not finality_columns:
        return ORDER_INSERT_LEGACY_SQL, core, True
    if finality_columns != ORDER_FINALITY_COLUMNS:
        raise RuntimeError("nt_order_events finality schema is incomplete; refusing partial evidence insert")
    return ORDER_INSERT_SQL, core + (
        normalized_native_reason(payload), order_decision_fingerprint(payload),
    ), False


def order_finality_columns(cur):
    """Read the authoritative local schema; DB errors propagate to the webhook."""
    cur.execute(ORDER_FINALITY_COLUMN_SQL)
    return {row[0] for row in cur.fetchall()}

# /tick_heartbeat — issue #571 Ask #2 (stale-fill PREVENTION). Persists a
# per-instrument market-data liveness heartbeat from the NT sim-master so the
# executor can detect a FROZEN NT feed (stale ticks) BEFORE a stale fill is
# booked. Append-only time series (like /account_snapshot); the consumer reads
# DISTINCT ON (instrument) ORDER BY last_tick_utc DESC within a recent window.
HEARTBEAT_INSERT_SQL = """
INSERT INTO nt_tick_heartbeats
    (instrument, last_tick_utc, tick_count, source, provider, raw_json)
VALUES (%s, %s, %s, %s, %s, %s)
RETURNING id
"""

HEARTBEAT_REQUIRED_FIELDS = ("instrument", "last_tick_utc")


class Handler(BaseHTTPRequestHandler):
    server_version = "ralph-nt-webhook/1.0"

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"status": "ok"})
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/fills":
            self._handle_fills()
            return
        if self.path == "/account_snapshot":
            self._handle_account_snapshot()
            return
        if self.path == "/order_update":
            self._handle_order_update()
            return
        if self.path == "/tick_heartbeat":
            self._handle_tick_heartbeat()
            return
        self._send(404, {"error": "not found"})

    def _check_auth(self) -> bool:
        """Bearer-token auth; both /fills and /account_snapshot share the
        same RALPH_NT_WEBHOOK_TOKEN secret. Returns True on success and
        sends a 401 + logs a warning on failure."""
        auth = self.headers.get("Authorization", "")
        expected = "Bearer " + AUTH_TOKEN
        if not hmac.compare_digest(auth, expected):
            log.warning("auth_failure: client=%s path=%s", self.client_address, self.path)
            self._send(401, {"error": "unauthorized"})
            return False
        return True

    def _read_json_body(self):
        """Parse the request body as JSON. Returns (payload, ok). On failure
        the appropriate 4xx is already sent."""
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except (TypeError, ValueError):
            self._send(400, {"error": "bad content-length"})
            return None, False
        if length <= 0 or length > 65536:
            self._send(400, {"error": "bad content-length"})
            return None, False

        raw = self.rfile.read(length)
        try:
            return json.loads(raw), True
        except json.JSONDecodeError as e:
            self._send(400, {"error": f"bad json: {e}"})
            return None, False

    def _handle_fills(self):
        if not self._check_auth():
            return
        payload, ok = self._read_json_body()
        if not ok:
            return

        missing = [f for f in REQUIRED_FIELDS if f not in payload]
        if missing:
            self._send(400, {"error": f"missing fields: {missing}"})
            return

        sql, params, guarded = fill_insert_plan(payload)
        if guarded:
            # Loud, not silent: an unresolvable order_id means execution_id is NOT
            # collision-stable for this fill (issue #1354), so the operator needs to
            # see it whether or not the identity guard ends up suppressing the row.
            log.warning(
                "fill_order_id_unresolved: execution_id=%s account=%s instrument=%s "
                "side=%s qty=%s px=%s nt_time=%s — ex.Order detached (NT reconnect "
                "replay?); falling back to the fill-identity dedupe guard (#1354)",
                payload["execution_id"],
                payload["account"],
                payload["instrument"],
                payload["side"],
                payload["quantity"],
                payload["price"],
                payload["timestamp"],
            )

        try:
            with psycopg2.connect(DB_DSN) as conn:
                with conn.cursor() as cur:
                    cur.execute(sql, params)
                    row = cur.fetchone()
                conn.commit()
        except Exception:
            log.exception("db_insert_failed")
            self._send(500, {"error": "db insert failed"})
            return

        if row is None and guarded:
            # The guard matched an existing physical fill — this POST is a replay of
            # a fill already stored under its real order_id. Dropping it is the fix.
            log.warning(
                "fill_replay_suppressed: execution_id=%s account=%s instrument=%s "
                "side=%s qty=%s px=%s nt_time=%s — empty order_id duplicates an "
                "already-stored fill identity (#1354)",
                payload["execution_id"],
                payload["account"],
                payload["instrument"],
                payload["side"],
                payload["quantity"],
                payload["price"],
                payload["timestamp"],
            )
            self._send(200, {"status": "replay_suppressed"})
            return

        if row is not None:
            inserted_id = row[0]
            log.info(
                "fill_stored: id=%d execution_id=%s account=%s instrument=%s side=%s qty=%d px=%s",
                inserted_id,
                payload["execution_id"],
                payload["account"],
                payload["instrument"],
                payload["side"],
                payload["quantity"],
                payload["price"],
            )
            self._send(200, {"status": "stored", "id": inserted_id})
        else:
            log.info("fill_duplicate: execution_id=%s", payload["execution_id"])
            self._send(200, {"status": "duplicate"})

    def _handle_account_snapshot(self):
        """Issue #201 — accept an NT account snapshot and append to
        nt_account_snapshots. No dedup: snapshots are time-series; the
        balance updater LATERAL-joins on observed_at DESC LIMIT 1."""
        if not self._check_auth():
            return
        payload, ok = self._read_json_body()
        if not ok:
            return

        missing = [f for f in SNAPSHOT_REQUIRED_FIELDS if f not in payload]
        if missing:
            self._send(400, {"error": f"missing fields: {missing}"})
            return

        # Numeric cast — the schema is NUMERIC(12,2). psycopg2 accepts
        # Python floats and ints directly; reject strings outright so
        # bad payloads fail fast instead of silently storing garbage.
        try:
            cash_value      = float(payload["cash_value"])
            net_liquidation = float(payload["net_liquidation"])
            realized_pnl    = float(payload["realized_pnl"])    if "realized_pnl"   in payload and payload["realized_pnl"]   is not None else None
            unrealized_pnl  = float(payload["unrealized_pnl"])  if "unrealized_pnl" in payload and payload["unrealized_pnl"] is not None else None
            buying_power    = float(payload["buying_power"])    if "buying_power"   in payload and payload["buying_power"]   is not None else None
        except (TypeError, ValueError) as e:
            self._send(400, {"error": f"bad numeric field: {e}"})
            return

        source = payload.get("source", "event")
        if source not in ("event", "get_refresh"):
            self._send(400, {"error": "bad source"})
            return
        event_observed_at = payload.get("event_observed_at")
        connection_state = payload.get("connection_state")

        try:
            with psycopg2.connect(DB_DSN) as conn:
                with conn.cursor() as cur:
                    # Serialize snapshot truth with money-path reconciliation.
                    # The monitor takes the same account-keyed xact lock before
                    # its final below-target re-read and state restoration.
                    cur.execute(SNAPSHOT_LOCK_SQL, (payload["account"],))
                    cur.execute(
                        SNAPSHOT_INSERT_SQL,
                        (
                            payload["account"],
                            cash_value,
                            net_liquidation,
                            realized_pnl,
                            unrealized_pnl,
                            buying_power,
                            payload["observed_at"],
                            source,
                            event_observed_at,
                            connection_state,
                        ),
                    )
                    row = cur.fetchone()
                conn.commit()
        except Exception:
            log.exception("snapshot_insert_failed")
            self._send(500, {"error": "snapshot insert failed"})
            return

        inserted_id = row[0] if row is not None else None
        log.info(
            "snapshot_stored: id=%s account=%s cash_value=%s net_liquidation=%s observed_at=%s",
            inserted_id,
            payload["account"],
            cash_value,
            net_liquidation,
            payload["observed_at"],
        )
        self._send(200, {"status": "stored", "id": inserted_id})

    def _handle_order_update(self):
        """Issue #752 — accept an NT OrderUpdate state transition and append to
        nt_order_events. Deduped on (order_id, order_state) so the earliest
        timestamp of each transition is kept (placement analyzer wants the
        earliest Submitted/Accepted per leg). Shares the /fills Bearer secret."""
        if not self._check_auth():
            return
        payload, ok = self._read_json_body()
        if not ok:
            return

        missing = [f for f in ORDER_REQUIRED_FIELDS if f not in payload]
        if missing:
            self._send(400, {"error": f"missing fields: {missing}"})
            return
        if payload.get("decision_fingerprint") is not None and order_decision_fingerprint(payload) is None:
            # Preserve the authenticated native receipt in raw_json even when a
            # purported source link is malformed. The untrusted link is omitted
            # from the indexed column, so finality can only remain uncertain; a
            # malformed optional field must not discard a native rejection.
            log.warning(
                "order_event_invalid_decision_fingerprint_preserved_raw: "
                "order_id=%s account=%s state=%s",
                payload["order_id"], payload["account"], payload["order_state"],
            )

        # Numeric casts — quantity is INTEGER, the prices are DOUBLE PRECISION,
        # all nullable. Reject non-numeric outright so a bad payload fails fast
        # instead of silently storing garbage (mirrors /account_snapshot).
        try:
            quantity    = int(payload["quantity"])       if payload.get("quantity")    is not None else None
            limit_price = float(payload["limit_price"])  if payload.get("limit_price") is not None else None
            stop_price  = float(payload["stop_price"])   if payload.get("stop_price")  is not None else None
        except (TypeError, ValueError) as e:
            self._send(400, {"error": f"bad numeric field: {e}"})
            return

        migration_required = False
        try:
            with psycopg2.connect(DB_DSN) as conn:
                with conn.cursor() as cur:
                    sql, params, migration_required = order_insert_plan(
                        order_finality_columns(cur), payload, quantity, limit_price, stop_price,
                    )
                    cur.execute(sql, params)
                    row = cur.fetchone()
                conn.commit()
        except Exception:
            log.exception("order_event_insert_failed")
            self._send(500, {"error": "order event insert failed"})
            return

        if migration_required:
            # Fail loudly without dropping the webhook receipt: raw_json retained
            # this event, but terminal rejection reconciliation remains unavailable
            # until scripts/migrate_2026-09-03_1660_nt_entry_finality.sql is applied.
            log.error(
                "FINALITY_MIGRATION_REQUIRED: nt_order_events lacks #1660 columns; "
                "order event retained only in raw_json; apply migration before relying on rejection finality"
            )

        if row is not None:
            inserted_id = row[0]
            log.info(
                "order_event_stored: id=%d order_id=%s account=%s instrument=%s type=%s state=%s",
                inserted_id,
                payload["order_id"],
                payload["account"],
                payload["instrument"],
                payload.get("order_type"),
                payload["order_state"],
            )
            body = {"status": "stored", "id": inserted_id}
            if migration_required:
                body["warning"] = "finality_migration_required"
            self._send(200, body)
        else:
            log.info(
                "order_event_duplicate: order_id=%s state=%s",
                payload["order_id"],
                payload["order_state"],
            )
            body = {"status": "duplicate"}
            if migration_required:
                body["warning"] = "finality_migration_required"
            self._send(200, body)

    def _handle_tick_heartbeat(self):
        """Issue #571 Ask #2 — accept an NT per-instrument market-data liveness
        heartbeat and append to nt_tick_heartbeats. No dedup: heartbeats are a
        time series; the executor reads DISTINCT ON (instrument) ORDER BY
        last_tick_utc DESC within a recent window. Shares the /fills Bearer
        secret. Mirrors /account_snapshot's numeric-cast-and-reject posture."""
        if not self._check_auth():
            return
        payload, ok = self._read_json_body()
        if not ok:
            return

        missing = [f for f in HEARTBEAT_REQUIRED_FIELDS if f not in payload]
        if missing:
            self._send(400, {"error": f"missing fields: {missing}"})
            return

        # tick_count is optional BIGINT; reject non-integer outright so a bad
        # payload fails fast instead of silently storing garbage (mirrors the
        # other endpoints). None/absent is allowed.
        try:
            tick_count = int(payload["tick_count"]) if payload.get("tick_count") is not None else None
        except (TypeError, ValueError) as e:
            self._send(400, {"error": f"bad numeric field: {e}"})
            return

        source = payload.get("source")
        provider = payload.get("provider")

        try:
            with psycopg2.connect(DB_DSN) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        HEARTBEAT_INSERT_SQL,
                        (
                            payload["instrument"],
                            payload["last_tick_utc"],
                            tick_count,
                            source,
                            provider,
                            Json(payload),
                        ),
                    )
                    row = cur.fetchone()
                conn.commit()
        except Exception:
            log.exception("heartbeat_insert_failed")
            self._send(500, {"error": "heartbeat insert failed"})
            return

        inserted_id = row[0] if row is not None else None
        log.info(
            "heartbeat_stored: id=%s instrument=%s last_tick_utc=%s tick_count=%s source=%s provider=%s",
            inserted_id,
            payload["instrument"],
            payload["last_tick_utc"],
            tick_count,
            source,
            provider,
        )
        self._send(200, {"status": "stored", "id": inserted_id})

    def _send(self, status, body):
        payload_bytes = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload_bytes)))
        self.end_headers()
        self.wfile.write(payload_bytes)

    def log_message(self, format, *args):
        # Silence default per-request stderr logging; we log explicitly.
        pass


def main():
    server = ThreadingHTTPServer((BIND_HOST, BIND_PORT), Handler)
    log.info("ralph-nt-webhook listening on %s:%d", BIND_HOST, BIND_PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("shutdown_requested")
    finally:
        server.server_close()
        log.info("server_closed")


if __name__ == "__main__":
    main()
