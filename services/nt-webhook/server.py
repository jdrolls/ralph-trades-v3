"""
ralph-nt-webhook — receives fill-event POSTs from the RalphFillsExporter
NinjaScript add-on on the Windows NT VPS and writes raw NT execution rows
into nt_executions.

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


class Handler(BaseHTTPRequestHandler):
    server_version = "ralph-nt-webhook/1.0"

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"status": "ok"})
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/fills":
            self._send(404, {"error": "not found"})
            return

        auth = self.headers.get("Authorization", "")
        expected = "Bearer " + AUTH_TOKEN
        if not hmac.compare_digest(auth, expected):
            log.warning("auth_failure: client=%s", self.client_address)
            self._send(401, {"error": "unauthorized"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except (TypeError, ValueError):
            self._send(400, {"error": "bad content-length"})
            return
        if length <= 0 or length > 65536:
            self._send(400, {"error": "bad content-length"})
            return

        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as e:
            self._send(400, {"error": f"bad json: {e}"})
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
