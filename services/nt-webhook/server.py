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
    RALPH_NT_WEBHOOK_HOST    — default 100.82.174.29 (dora tailscale IP)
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
BIND_HOST = os.environ.get("RALPH_NT_WEBHOOK_HOST", "100.82.174.29")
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

# /account_snapshot — issue #201. Inserts into nt_account_snapshots; the
# update_prop_farm_balances.py LATERAL-joins on the latest row per
# account_name. cash_value and net_liquidation are NOT NULL; the rest are
# optional (NT may deliver them in separate AccountItem ticks).
SNAPSHOT_INSERT_SQL = """
INSERT INTO nt_account_snapshots
    (account_name, cash_value, net_liquidation, realized_pnl, unrealized_pnl, buying_power, observed_at)
VALUES (%s, %s, %s, %s, %s, %s, %s)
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
     order_state, oco_id, quantity, limit_price, stop_price, nt_time, raw_json)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (account, order_id, order_state, nt_time) DO NOTHING
RETURNING id
"""

ORDER_REQUIRED_FIELDS = ("order_id", "account", "instrument", "order_state", "timestamp")

# /tick_heartbeat — issue #571 Ask #2 (stale-fill PREVENTION). Persists a
# per-instrument market-data liveness heartbeat from the NT sim-master so the
# executor can detect a FROZEN NT feed (stale ticks) BEFORE a stale fill is
# booked. Append-only time series (like /account_snapshot); the consumer reads
# DISTINCT ON (instrument) ORDER BY last_tick_utc DESC within a recent window.
HEARTBEAT_INSERT_SQL = """
INSERT INTO nt_tick_heartbeats
    (instrument, last_tick_utc, tick_count, source, raw_json)
VALUES (%s, %s, %s, %s, %s)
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

        try:
            with psycopg2.connect(DB_DSN) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        INSERT_SQL,
                        (
                            payload["execution_id"],
                            payload.get("order_id"),
                            payload["account"],
                            payload["instrument"],
                            payload["side"],
                            payload["price"],
                            payload["quantity"],
                            payload["timestamp"],
                            Json(payload),
                        ),
                    )
                    row = cur.fetchone()
                conn.commit()
        except Exception:
            log.exception("db_insert_failed")
            self._send(500, {"error": "db insert failed"})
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

        try:
            with psycopg2.connect(DB_DSN) as conn:
                with conn.cursor() as cur:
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

        try:
            with psycopg2.connect(DB_DSN) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        ORDER_INSERT_SQL,
                        (
                            payload["order_id"],
                            payload["account"],
                            payload["instrument"],
                            payload.get("order_name"),
                            payload.get("order_type"),
                            payload.get("order_action"),
                            payload["order_state"],
                            payload.get("oco_id"),
                            quantity,
                            limit_price,
                            stop_price,
                            payload["timestamp"],
                            Json(payload),
                        ),
                    )
                    row = cur.fetchone()
                conn.commit()
        except Exception:
            log.exception("order_event_insert_failed")
            self._send(500, {"error": "order event insert failed"})
            return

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
            self._send(200, {"status": "stored", "id": inserted_id})
        else:
            log.info(
                "order_event_duplicate: order_id=%s state=%s",
                payload["order_id"],
                payload["order_state"],
            )
            self._send(200, {"status": "duplicate"})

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
            "heartbeat_stored: id=%s instrument=%s last_tick_utc=%s tick_count=%s source=%s",
            inserted_id,
            payload["instrument"],
            payload["last_tick_utc"],
            tick_count,
            source,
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
