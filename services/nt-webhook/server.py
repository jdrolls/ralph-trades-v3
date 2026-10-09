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
fill is booked. Serves read-only GET /tracked_roots (issue #2156 item 8) — the
distinct roots of enabled live_strategies and each root's executor-resolved NT
contract — so the heartbeat AddOn hooks newly traded roots without a recompile.

Bind: tailscale IP only (reachable from tailnet peers, not public internet).
Auth: Bearer token in Authorization header.

Required env:
    RALPH_NT_WEBHOOK_TOKEN   — shared secret (32-byte hex)
Optional env:
    RALPH_NT_WEBHOOK_HOST    — default 100.82.174.29 (dora tailscale IP)
    RALPH_NT_WEBHOOK_PORT    — default 8900
    RALPH_DB_DSN             — default dbname=ralph user=ralph password=ralph host=localhost
    RALPH_NT_WEBHOOK_READ_TIMEOUT_SEC     — header/body socket deadline (default 5)
    RALPH_NT_WEBHOOK_MAX_HANDLERS         — concurrent request workers (default 16)
    RALPH_NT_WEBHOOK_EXECUTION_RESERVED   — slots reserved for /fills + /order_update
                                          (default 8; telemetry max = MAX - this)
    RALPH_NT_WEBHOOK_DB_POOL_MAX          — pooled DB connections max (default MAX_HANDLERS)
    RALPH_NT_WEBHOOK_DB_POOL_MIN          — pooled DB connections kept warm (default DB_POOL_MAX;
                                          psycopg2 CLOSES every connection above minconn on
                                          putconn, so a low min means a fresh scram-auth
                                          connect per concurrent request — issue #2097)
    RALPH_NT_WEBHOOK_ACCEPT_WAIT_SEC      — how long the accept loop waits for a free handler
                                          before shedding 503 handler_capacity (default 3;
                                          0 = shed immediately, the pre-#2097 behaviour)
    RALPH_NT_WEBHOOK_LISTEN_BACKLOG       — kernel listen backlog (default 256)

Admission (issue #2097). The path is unknown until a handler reads the request
line, so the accept loop must never decide by path. When every handler is busy
it now applies BACKPRESSURE — it stops accepting and lets connections queue in
the kernel backlog — for up to ACCEPT_WAIT_SEC, instead of instantly answering
503 path=? (which silently dropped /fills and /order_update during the
/account_snapshot burst at second :41). Lane caps are enforced after routing:
telemetry beyond TELEMETRY_MAX is rejected in ~1ms, so a burst cannot hold the
EXECUTION_RESERVED handlers, and the backlog drains to the critical POSTs.
"""
import hmac
import importlib.util
import json
import logging
import os
import socket
import sys
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from psycopg2.extras import Json
from psycopg2.pool import PoolError, ThreadedConnectionPool

AUTH_TOKEN = os.environ.get("RALPH_NT_WEBHOOK_TOKEN")
if not AUTH_TOKEN:
    print("ERROR: RALPH_NT_WEBHOOK_TOKEN env var required", file=sys.stderr)
    sys.exit(1)

DB_DSN = os.environ.get("RALPH_DB_DSN", "dbname=ralph user=ralph password=ralph host=localhost")
BIND_HOST = os.environ.get("RALPH_NT_WEBHOOK_HOST", "100.82.174.29")
BIND_PORT = int(os.environ.get("RALPH_NT_WEBHOOK_PORT", "8900"))


def _positive_int(name, default):
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        print(f"ERROR: {name} must be a positive integer", file=sys.stderr)
        sys.exit(1)
    if value <= 0:
        print(f"ERROR: {name} must be a positive integer", file=sys.stderr)
        sys.exit(1)
    return value


def _non_negative_float(name, default):
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        print(f"ERROR: {name} must be a non-negative number", file=sys.stderr)
        sys.exit(1)
    if value < 0:
        print(f"ERROR: {name} must be a non-negative number", file=sys.stderr)
        sys.exit(1)
    return value


def _positive_float(name, default):
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        print(f"ERROR: {name} must be a positive number", file=sys.stderr)
        sys.exit(1)
    if value <= 0:
        print(f"ERROR: {name} must be a positive number", file=sys.stderr)
        sys.exit(1)
    return value


READ_TIMEOUT_SEC = _positive_float("RALPH_NT_WEBHOOK_READ_TIMEOUT_SEC", 5.0)
MAX_HANDLERS = _positive_int("RALPH_NT_WEBHOOK_MAX_HANDLERS", 16)
EXECUTION_RESERVED = _positive_int("RALPH_NT_WEBHOOK_EXECUTION_RESERVED", 8)
if EXECUTION_RESERVED > MAX_HANDLERS:
    print("ERROR: RALPH_NT_WEBHOOK_EXECUTION_RESERVED cannot exceed MAX_HANDLERS", file=sys.stderr)
    sys.exit(1)
TELEMETRY_MAX = MAX_HANDLERS - EXECUTION_RESERVED
DB_POOL_MAX = _positive_int("RALPH_NT_WEBHOOK_DB_POOL_MAX", MAX_HANDLERS)
# Warm pool by default (#2097): psycopg2's pool keeps at most `minconn` idle
# connections and closes the rest on putconn, so min=1 paid a TCP + scram-sha-256
# connect for every concurrent request — the per-request cost that let the :41
# snapshot burst pin all handlers.
DB_POOL_MIN = _positive_int("RALPH_NT_WEBHOOK_DB_POOL_MIN", DB_POOL_MAX)
if DB_POOL_MIN > DB_POOL_MAX:
    print("ERROR: RALPH_NT_WEBHOOK_DB_POOL_MIN cannot exceed DB_POOL_MAX", file=sys.stderr)
    sys.exit(1)
ACCEPT_WAIT_SEC = _non_negative_float("RALPH_NT_WEBHOOK_ACCEPT_WAIT_SEC", 3.0)
LISTEN_BACKLOG = _positive_int("RALPH_NT_WEBHOOK_LISTEN_BACKLOG", 256)

EXECUTION_PATHS = frozenset({"/fills", "/order_update"})
TELEMETRY_PATHS = frozenset({"/tick_heartbeat", "/account_snapshot"})


def request_lane(path):
    if path in EXECUTION_PATHS:
        return "execution"
    if path in TELEMETRY_PATHS:
        return "telemetry"
    return "other"


class Admission:
    """Bounded in-flight handlers with a telemetry sub-cap so fills keep reserved slots."""

    def __init__(self, max_handlers, telemetry_max):
        self.max_handlers = max_handlers
        self.telemetry_max = telemetry_max
        self._lock = threading.Lock()
        self._slot_freed = threading.Condition(self._lock)
        self.total = 0
        self.telemetry = 0
        self.peak_total = 0
        self.peak_telemetry = 0
        self.accept_waits = 0
        self.accept_shed = 0

    def try_enter_worker(self):
        return self.enter_worker(0)

    def enter_worker(self, timeout):
        """Take a handler slot, waiting up to `timeout` seconds for one to free.

        Called from the single accept thread, so waiting here is deliberate
        backpressure: new connections stay in the kernel listen backlog until a
        handler frees, rather than being answered 503 before their path is known.
        """
        deadline = None
        with self._slot_freed:
            while self.total >= self.max_handlers:
                if deadline is None:
                    if timeout <= 0:
                        self.accept_shed += 1
                        return False
                    self.accept_waits += 1
                    deadline = time.monotonic() + timeout
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.accept_shed += 1
                    return False
                self._slot_freed.wait(remaining)
            self.total += 1
            if self.total > self.peak_total:
                self.peak_total = self.total
            return True

    def leave_worker(self):
        with self._slot_freed:
            self.total -= 1
            self._slot_freed.notify()

    def try_enter_telemetry(self):
        with self._lock:
            if self.telemetry >= self.telemetry_max:
                return False
            self.telemetry += 1
            if self.telemetry > self.peak_telemetry:
                self.peak_telemetry = self.telemetry
            return True

    def leave_telemetry(self):
        with self._lock:
            self.telemetry -= 1


_POOL = None
_POOL_LOCK = threading.Lock()


def get_pool():
    """Lazy process-wide pool — never constructed at import (tests load without a live DB)."""
    global _POOL
    if _POOL is not None:
        return _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = ThreadedConnectionPool(DB_POOL_MIN, DB_POOL_MAX, DB_DSN)
        return _POOL


def close_pool():
    global _POOL
    with _POOL_LOCK:
        if _POOL is not None:
            _POOL.closeall()
            _POOL = None


def acquire_conn(server=None):
    pool = getattr(server, "pool", None) or get_pool()
    return pool.getconn()


def release_conn(conn, server=None):
    if conn is None:
        return
    try:
        if not getattr(conn, "closed", 1):
            conn.rollback()
    except Exception:
        pass
    pool = getattr(server, "pool", None) or get_pool()
    try:
        pool.putconn(conn)
    except Exception:
        try:
            conn.close()
        except Exception:
            pass


class BoundedWebhookServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with a hard worker cap. Excess accepts get 503, not a new thread."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address,
        RequestHandlerClass,
        *,
        max_handlers=None,
        execution_reserved=None,
        read_timeout=None,
        accept_wait=None,
        pool=None,
    ):
        self.max_handlers = MAX_HANDLERS if max_handlers is None else max_handlers
        self.execution_reserved = EXECUTION_RESERVED if execution_reserved is None else execution_reserved
        if self.execution_reserved > self.max_handlers:
            raise ValueError("execution_reserved cannot exceed max_handlers")
        self.telemetry_max = self.max_handlers - self.execution_reserved
        self.read_timeout = READ_TIMEOUT_SEC if read_timeout is None else read_timeout
        self.accept_wait = ACCEPT_WAIT_SEC if accept_wait is None else accept_wait
        if self.accept_wait < 0:
            raise ValueError("accept_wait cannot be negative")
        # Read by socketserver.server_activate() -> listen(); must be set before
        # super().__init__ binds. The :41 snapshot burst is ~140 connects.
        self.request_queue_size = LISTEN_BACKLOG
        self.pool = pool
        self.admission = Admission(self.max_handlers, self.telemetry_max)
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_handlers, thread_name_prefix="nt-webhook"
        )
        super().__init__(server_address, RequestHandlerClass)

    def process_request(self, request, client_address):
        # Path-blind stage: never shed on the first busy instant (#2097). Wait for
        # a handler; only a pool stuck for the whole accept_wait is shed.
        if not self.admission.enter_worker(self.accept_wait):
            self._send_backlog_and_close(request, "handler_capacity")
            return
        try:
            self._executor.submit(self._run_request, request, client_address)
        except Exception:
            self.admission.leave_worker()
            raise

    def _run_request(self, request, client_address):
        try:
            self.process_request_thread(request, client_address)
        finally:
            self.admission.leave_worker()

    def _send_backlog_and_close(self, request, reason):
        body = json.dumps({"status": "backlogged", "reason": reason}).encode()
        try:
            request.settimeout(1)
            header = (
                "HTTP/1.1 503 Service Unavailable\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode()
            request.sendall(header + body)
        except Exception:
            pass
        try:
            self.shutdown_request(request)
        except Exception:
            pass
        log.warning(
            "ingestion_backlogged path=? reason=%s accept_wait=%s accept_shed_total=%d",
            reason, self.accept_wait, self.admission.accept_shed,
        )

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)

    def server_close(self):
        super().server_close()
        self._executor.shutdown(wait=False)
        if self.pool is None:
            close_pool()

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

# issue #2001: old rows contain no native ExecutionId, so an exact physical
# match across ID formats is ambiguous. The HTTP handler checks the opposite
# format under the fill-identity advisory lock and returns 409 for operator
# review; same-format native siblings remain unique by execution_id.
LEGACY_FORMAT_PHYSICAL_MATCH_SQL = """
SELECT 1 FROM nt_executions
 WHERE execution_id NOT LIKE 'nt:%%'
   AND account    = %s
   AND instrument = %s
   AND side       = %s
   AND quantity   = %s
   AND price      = %s::numeric
   AND nt_time    = %s::timestamptz
 LIMIT 1
"""

NATIVE_FORMAT_PHYSICAL_MATCH_SQL = """
SELECT 1 FROM nt_executions
 WHERE execution_id LIKE 'nt:%%'
   AND account    = %s
   AND instrument = %s
   AND side       = %s
   AND quantity   = %s
   AND price      = %s::numeric
   AND nt_time    = %s::timestamptz
 LIMIT 1
"""

FILL_IDENTITY_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)"


def fill_order_id(payload) -> str:
    """Normalized order_id for a /fills payload — "" when unresolvable.

    The exporter sends `""` (not null) when `ex.Order` is detached, and a
    whitespace-only value is just as unresolvable, so both collapse to "".
    """
    return str(payload.get("order_id") or "").strip()


def _native_execution_id(payload):
    """Validate the `nt:{account-length}:{account}:{execution-id}` namespace."""
    execution_id = str(payload.get("execution_id") or "")
    if not execution_id.startswith("nt:"):
        return False
    try:
        length_text, remainder = execution_id[3:].split(":", 1)
        if not length_text.isdigit():
            return False
        account_len = int(length_text)
        account_part, native_id = remainder[:account_len], remainder[account_len:]
        if not native_id.startswith(":"):
            return False
        native_id = native_id[1:]
        account = str(payload.get("account") or "")
        if account_len != len(account) or account_part != account or not native_id.strip():
            return False
        timestamp = str(payload.get("timestamp") or "")
        if not timestamp.endswith("Z"):
            return False
        event_time = datetime.fromisoformat(timestamp[:-1] + "+00:00")
        if event_time.utcoffset() != timezone.utc.utcoffset(event_time):
            return False
        legacy_time = event_time.strftime("%Y%m%d%H%M%S%f")[:17]
        order_id = str(payload.get("order_id") or "").strip()
        expected_legacy_id = f"{account}_{order_id}_{legacy_time}"
        return str(payload.get("legacy_execution_id") or "") == expected_legacy_id
    except (ValueError, TypeError, OverflowError):
        return False


def _fill_identity_lock_key(payload):
    """Shared serialization key across legacy and native forms of one fill."""
    try:
        price = format(Decimal(str(payload["price"])).normalize(), "f")
    except (InvalidOperation, ValueError):
        price = str(payload["price"])
    try:
        timestamp = str(payload["timestamp"])
        event_time = datetime.fromisoformat(
            timestamp[:-1] + "+00:00" if timestamp.endswith("Z") else timestamp
        )
        if event_time.tzinfo is None:
            event_time = event_time.replace(tzinfo=timezone.utc)
        timestamp = event_time.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, TypeError, OverflowError):
        timestamp = str(payload["timestamp"])
    return json.dumps([
        payload["account"], payload["instrument"], payload["side"],
        payload["quantity"], price, timestamp,
    ], separators=(",", ":"), ensure_ascii=True)


def fill_insert_plan(payload):
    """Return (sql, params, guarded) for a /fills insert — issue #1354.

    Pure and side-effect free so the routing decision is unit-testable without a
    database: legacy IDs with empty order_id take the physical-identity guard;
    native IDs use the stable unique execution_id even when order_id is empty.
    The HTTP handler checks for exact cross-format ambiguity under a shared
    transaction advisory lock before running this plan.
    """
    order_id = fill_order_id(payload)
    # Validate native key and its legacy alias before the handler queries the
    # exact physical tuple for a cross-format ambiguity.
    native_id = _native_execution_id(payload)
    if str(payload.get("execution_id") or "").startswith("nt:") and not native_id:
        raise ValueError("malformed native execution identity or legacy alias")
    identity = (
        payload["account"], payload["instrument"], payload["side"],
        payload["quantity"], payload["price"], payload["timestamp"],
    )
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
    if native_id or order_id:
        return INSERT_SQL, core, False
    return FILL_IDENTITY_INSERT_SQL, core + identity, True


def fill_cross_format_plan(payload):
    """Return (sql, params) to detect exact physical matches in the other ID format."""
    native_id = _native_execution_id(payload)
    execution_id = str(payload.get("execution_id") or "")
    if execution_id.startswith("nt:") and not native_id:
        raise ValueError("malformed native execution identity or legacy alias")
    sql = LEGACY_FORMAT_PHYSICAL_MATCH_SQL if native_id else NATIVE_FORMAT_PHYSICAL_MATCH_SQL
    params = (
        payload["account"], payload["instrument"], payload["side"],
        payload["quantity"], payload["price"], payload["timestamp"],
    )
    return sql, params

# /account_snapshot — issue #201. Inserts into nt_account_snapshots; the
# update_prop_farm_balances.py LATERAL-joins on the latest row per
# account_name. cash_value and net_liquidation are NOT NULL; the rest are
# optional (NT may deliver them in separate AccountItem ticks).
SNAPSHOT_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtext(%s))"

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

# /tracked_roots — issue #2156 item 8. Read-only list of the roots the executor
# trades and the NT contract it would send for each, so the heartbeat AddOn
# hooks a newly enabled root within one refresh, with no F5. Target selection,
# the micro mapping and contract resolution are NOT reimplemented here: they come
# from scripts/nt_heartbeat_coverage.py (its _TARGETS_SQL + resolve_coverage,
# which call the production resolver _instrument_for_nt), so this endpoint and
# the coverage guard that pages on a missing heartbeat cannot disagree.
TRACKED_ROOTS_PATH = "/tracked_roots"
TRACKED_ROOTS_STATEMENT_TIMEOUT_MS = 3000
_COVERAGE_PATH = Path(__file__).resolve().parents[2] / "scripts" / "nt_heartbeat_coverage.py"
_COVERAGE_MODULE = None
_COVERAGE_LOCK = threading.Lock()


def coverage_module():
    """Load the coverage guard lazily (it imports engine/ code, so it needs the
    engine's dependencies). An import failure raises and the handler answers
    503; the listener and every ingestion path stay up either way."""
    global _COVERAGE_MODULE
    with _COVERAGE_LOCK:
        if _COVERAGE_MODULE is None:
            spec = importlib.util.spec_from_file_location("ralph_nt_heartbeat_coverage", _COVERAGE_PATH)
            if spec is None or spec.loader is None:
                raise ImportError(f"cannot load {_COVERAGE_PATH}")
            module = importlib.util.module_from_spec(spec)
            # Registered before exec: its @dataclass decorators resolve the
            # defining module through sys.modules.
            sys.modules[spec.name] = module
            try:
                spec.loader.exec_module(module)
            except BaseException:
                sys.modules.pop(spec.name, None)
                raise
            _COVERAGE_MODULE = module
        return _COVERAGE_MODULE


def tracked_roots_payload(rows, now_utc, coverage=None):
    """Build the /tracked_roots body from enabled (instrument_id, contract_size)
    rows. Raises on any resolution error, so a partial list is never returned
    as complete. ``unmapped`` roots (no traded contract) are listed for
    visibility; the AddOn has nothing to hook for them."""
    coverage = coverage or coverage_module()
    targets, unmapped = coverage.resolve_coverage(
        [(str(iid or ""), None if size is None else float(size)) for iid, size in rows],
        now_utc,
    )
    return {
        "roots": [
            {"root": root, "instrument_id": effective, "nt_contract": contract}
            for root, (effective, contract) in sorted(targets.items())
        ],
        "unmapped": sorted(unmapped),
        "generated_at_utc": now_utc.isoformat().replace("+00:00", "Z"),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "ralph-nt-webhook/1.0"
    timeout = READ_TIMEOUT_SEC

    def setup(self):
        self.timeout = getattr(self.server, "read_timeout", READ_TIMEOUT_SEC)
        self._response_sent = False
        self._telemetry_held = False
        super().setup()

    def handle_one_request(self):
        # Per-request, not per-connection: keep-alive must not inherit the prior ACK flag.
        self._response_sent = False
        super().handle_one_request()

    def handle(self):
        try:
            super().handle()
        except (TimeoutError, socket.timeout):
            path = getattr(self, "path", "?")
            log.warning("ingestion_rejected path=%s reason=read_timeout", path)
            if not getattr(self, "_response_sent", False):
                try:
                    self._send(408, {"status": "rejected", "reason": "read_timeout"})
                except Exception:
                    pass
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"status": "ok"})
            return
        if self.path == TRACKED_ROOTS_PATH:
            # Non-critical read: it shares the telemetry sub-cap, so it can never
            # take a handler reserved for /fills or /order_update.
            admission = getattr(self.server, "admission", None)
            if admission is not None and not admission.try_enter_telemetry():
                log.warning("ingestion_backlogged path=%s reason=telemetry_capacity", self.path)
                self._send(503, {"status": "backlogged", "reason": "telemetry_capacity"})
                return
            try:
                self._handle_tracked_roots()
            finally:
                if admission is not None:
                    admission.leave_telemetry()
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if request_lane(self.path) == "telemetry":
            admission = getattr(self.server, "admission", None)
            if admission is not None and not admission.try_enter_telemetry():
                log.warning("ingestion_backlogged path=%s reason=telemetry_capacity", self.path)
                self._send(503, {"status": "backlogged", "reason": "telemetry_capacity"})
                return
            self._telemetry_held = admission is not None
        try:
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
        finally:
            if self._telemetry_held:
                self.server.admission.leave_telemetry()
                self._telemetry_held = False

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

        try:
            raw = self.rfile.read(length)
        except (TimeoutError, socket.timeout):
            log.warning("ingestion_rejected path=%s reason=read_timeout", self.path)
            self._send(408, {"status": "rejected", "reason": "read_timeout"})
            return None, False
        if len(raw) != length:
            log.warning("ingestion_rejected path=%s reason=read_timeout", self.path)
            self._send(408, {"status": "rejected", "reason": "read_timeout"})
            return None, False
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
            sql, params, guarded = fill_insert_plan(payload)
            cross_format_sql, cross_format_params = fill_cross_format_plan(payload)
        except ValueError as exc:
            log.warning("fill_rejected reason=invalid_native_identity account=%s", payload.get("account"))
            self._send(400, {"error": str(exc)})
            return
        if guarded:
            # Loud, not silent: detached legacy IDs are not collision-stable,
            # so the operator needs to see every use of the physical guard.
            log.warning(
                "fill_order_id_unresolved: execution_id=%s account=%s instrument=%s "
                "side=%s qty=%s px=%s nt_time=%s — ex.Order detached; using the "
                "fill-identity dedupe guard (#1354)",
                payload["execution_id"], payload["account"], payload["instrument"],
                payload["side"], payload["quantity"], payload["price"], payload["timestamp"],
            )

        conn = None
        ambiguous_cutover_identity = False
        incoming_format = "native" if _native_execution_id(payload) else "legacy"
        try:
            try:
                conn = acquire_conn(self.server)
            except PoolError:
                log.warning("ingestion_backlogged path=%s reason=db_capacity", self.path)
                self._send(503, {"status": "backlogged", "reason": "db_capacity"})
                return
            with conn.cursor() as cur:
                # Serialize format checks and inserts for one physical fill.
                cur.execute(FILL_IDENTITY_LOCK_SQL, (_fill_identity_lock_key(payload),))
                cur.execute(cross_format_sql, cross_format_params)
                ambiguous_cutover_identity = cur.fetchone() is not None
                if not ambiguous_cutover_identity:
                    cur.execute(sql, params)
                    row = cur.fetchone()
            if ambiguous_cutover_identity:
                conn.rollback()
            else:
                conn.commit()
        except Exception:
            log.exception("db_insert_failed")
            if not getattr(self, "_response_sent", False):
                self._send(500, {"error": "db insert failed"})
            return
        finally:
            release_conn(conn, self.server)

        if ambiguous_cutover_identity:
            log.warning(
                "fill_rejected status=409 reason=ambiguous_cutover_identity "
                "incoming_format=%s account=%s instrument=%s side=%s qty=%s px=%s nt_time=%s — "
                "matching physical fill exists in the other execution_id format; operator review required",
                incoming_format, payload["account"], payload["instrument"], payload["side"],
                payload["quantity"], payload["price"], payload["timestamp"],
            )
            self._send(409, {"error": "ambiguous_cutover_identity"})
            return

        if row is None and (guarded or _native_execution_id(payload)):
            # The legacy physical guard or native execution unique key matched
            # an already stored same-format fill.
            log.warning(
                "fill_replay_suppressed: execution_id=%s account=%s instrument=%s "
                "side=%s qty=%s px=%s nt_time=%s — existing legacy/native fill "
                "identity matched (#1354/#2001)",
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

        conn = None
        try:
            try:
                conn = acquire_conn(self.server)
            except PoolError:
                log.warning("ingestion_backlogged path=%s reason=db_capacity", self.path)
                self._send(503, {"status": "backlogged", "reason": "db_capacity"})
                return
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
                    ),
                )
                row = cur.fetchone()
            conn.commit()
        except Exception:
            log.exception("snapshot_insert_failed")
            if not getattr(self, "_response_sent", False):
                self._send(500, {"error": "snapshot insert failed"})
            return
        finally:
            release_conn(conn, self.server)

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
        conn = None
        try:
            try:
                conn = acquire_conn(self.server)
            except PoolError:
                log.warning("ingestion_backlogged path=%s reason=db_capacity", self.path)
                self._send(503, {"status": "backlogged", "reason": "db_capacity"})
                return
            with conn.cursor() as cur:
                sql, params, migration_required = order_insert_plan(
                    order_finality_columns(cur), payload, quantity, limit_price, stop_price,
                )
                cur.execute(sql, params)
                row = cur.fetchone()
            conn.commit()
        except Exception:
            log.exception("order_event_insert_failed")
            if not getattr(self, "_response_sent", False):
                self._send(500, {"error": "order event insert failed"})
            return
        finally:
            release_conn(conn, self.server)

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

        conn = None
        try:
            try:
                conn = acquire_conn(self.server)
            except PoolError:
                log.warning("ingestion_backlogged path=%s reason=db_capacity", self.path)
                self._send(503, {"status": "backlogged", "reason": "db_capacity"})
                return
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
            if not getattr(self, "_response_sent", False):
                self._send(500, {"error": "heartbeat insert failed"})
            return
        finally:
            release_conn(conn, self.server)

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

    def _handle_tracked_roots(self):
        """Issue #2156 item 8 — read-only GET, same Bearer secret as
        /tick_heartbeat. The DB read runs in a READ ONLY transaction under a
        statement timeout. Any failure (pool, DB, import, resolver) is a 503
        with an error body, never a partial roots list."""
        if not self._check_auth():
            return
        conn = None
        try:
            try:
                conn = acquire_conn(self.server)
            except PoolError:
                log.warning("tracked_roots_unavailable reason=db_capacity")
                self._send(503, {"status": "unavailable", "reason": "db_capacity"})
                return
            coverage = coverage_module()
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION READ ONLY")
                cur.execute(f"SET LOCAL statement_timeout = {int(TRACKED_ROOTS_STATEMENT_TIMEOUT_MS)}")
                cur.execute(coverage._TARGETS_SQL)
                rows = cur.fetchall()
            conn.rollback()
            body = tracked_roots_payload(rows, datetime.now(timezone.utc), coverage)
        except Exception as exc:
            log.exception("tracked_roots_failed")
            if not getattr(self, "_response_sent", False):
                self._send(503, {
                    "status": "unavailable",
                    "reason": "tracked_roots_failed",
                    "error": type(exc).__name__,
                })
            return
        finally:
            release_conn(conn, self.server)

        log.info("tracked_roots_served: contracts=%s unmapped=%s",
                 [r["nt_contract"] for r in body["roots"]], body["unmapped"])
        self._send(200, body)

    def _send(self, status, body):
        payload_bytes = json.dumps(body).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload_bytes)))
            self.end_headers()
            self.wfile.write(payload_bytes)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
        finally:
            self._response_sent = True

    def log_message(self, format, *args):
        # Silence default per-request stderr logging; we log explicitly.
        pass


def main():
    # pool=None: connections are acquired lazily on first request so a transient
    # DB blip at process start does not prevent the listener from binding.
    server = BoundedWebhookServer((BIND_HOST, BIND_PORT), Handler)
    log.info(
        "ralph-nt-webhook listening on %s:%d max_handlers=%d execution_reserved=%d "
        "telemetry_max=%d read_timeout=%s accept_wait=%s listen_backlog=%d "
        "db_pool_min=%d db_pool_max=%d",
        BIND_HOST,
        BIND_PORT,
        server.max_handlers,
        server.execution_reserved,
        server.telemetry_max,
        server.read_timeout,
        server.accept_wait,
        server.request_queue_size,
        DB_POOL_MIN,
        DB_POOL_MAX,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("shutdown_requested")
    finally:
        server.server_close()
        log.info("server_closed")


if __name__ == "__main__":
    main()
