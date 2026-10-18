"""Issue #2201: sustained CrossTrade REST transport-failure detector.

2026-10-13 13:27 UTC -> 10-14 02:19 UTC every CrossTrade REST call failed with 401
(`crosstrade_auth_failed`), and from then on `/positions` answered 408 about once a
second (47k+/day) because the NT host was offline. Nothing paged: DLL flattens were
unverifiable and the position ledger went stale while the executor ran blind.

This module is **observation only**. `CrossTradeClient._request` reports each
attempt outcome to a `TransportHealthMonitor`; the monitor decides when a run of
failures is a sustained outage and hands a `TransportHealthEvent` to an optional
async callback (the live executor injects `_notify_crosstrade_transport_health`,
which owns the dedup / RALPH_TELEGRAM_MODE gate / `record_fire` audit row). It never
changes what the client returns, raises, retries, or waits for.

Episode model (per normalized path *template*, per failure *kind*, monotonic clock):

* A failure is classified `auth` (401/403) or `unavailable` (408, 5xx, timeouts,
  connect/read/write/protocol errors). Other statuses (404, 429, ...) are neutral:
  they neither count as an outage nor prove the NT path healthy.
* Episodes are keyed by `path_template(path)` (account names / order ids collapsed,
  query dropped), so a partial outage — `/positions` 408 every second while
  `/accounts` still answers 200 — is not reset by the healthy endpoint. At most
  `CT_OUTAGE_MAX_TEMPLATES` templates are tracked; overflow folds into one bucket.
* Inside a template's episode a kind alerts once, when it has at least
  `CT_OUTAGE_MIN_FAILURES` failures spanning at least `CT_OUTAGE_MIN_DURATION_S`
  with no success on that template in between. An alerted kind never re-alerts in
  the same episode; a *different* kind that becomes sustained later (the real
  401 -> 408 shape) gets its own alert, because its remedy differs.
* A 2xx on a template that has NOT alerted ends its episode silently. A template
  that HAS alerted only recovers after `CT_RECOVERY_MIN_SUCCESSES` consecutive
  successes AND `CT_RECOVERY_MIN_QUIET_S` since its last failure (debounce); a
  success followed by more failures neither recovers nor re-pages. Recovery emits
  ONE event and resets the template.
* If a not-yet-alerted kind sees no failure for `CT_OUTAGE_STALE_GAP_S` (no traffic
  at all), its counter restarts: two isolated failures hours apart are not an
  outage. An alerted kind is never aged out — only a debounced recovery ends it.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

log = logging.getLogger(__name__)

#: Minimum failures of one kind, with no success between them, before paging. The
#: executor polls CrossTrade roughly once a second, so 10 is reached quickly in a real
#: outage; the duration floor below is what keeps blips from paging.
CT_OUTAGE_MIN_FAILURES = 10

#: Minimum span (seconds, monotonic) from the first to the latest failure of a kind.
#: Five minutes rides out CrossTrade/Cloudflare blips and NT reconnects while still
#: paging long before a session's worth of flattens goes unverified.
CT_OUTAGE_MIN_DURATION_S = 300.0

#: A not-yet-alerted kind whose previous failure is older than this restarts its
#: count, so sparse failures separated by idle periods never accumulate into a page.
CT_OUTAGE_STALE_GAP_S = 600.0

#: Recovery debounce for an alerted template: consecutive 2xx responses required...
CT_RECOVERY_MIN_SUCCESSES = 3

#: ...and minimum quiet time (seconds) since that template's last failure.
CT_RECOVERY_MIN_QUIET_S = 60.0

#: Defensive cap on tracked path templates (the real set is ~10). Beyond it, new
#: templates share one overflow bucket rather than growing state without bound.
CT_OUTAGE_MAX_TEMPLATES = 32
_OVERFLOW_TEMPLATE = "/{other}"

KIND_AUTH = "auth"
KIND_UNAVAILABLE = "unavailable"

EVENT_OUTAGE = "outage"
EVENT_RECOVERED = "recovered"

#: Statuses that mean the credential was rejected.
_AUTH_STATUSES = frozenset({401, 403})


#: Path segments whose *next* segment is an identifier (URL-quoted account name,
#: order id) and must be collapsed so episodes key on the endpoint, not the seat.
_ID_AFTER = {"accounts": "{a}", "orders": "{id}"}


def path_template(path: str) -> str:
    """Normalize a REST path: drop the query, collapse account names / order ids."""
    bare = str(path).split("?", 1)[0]
    parts = bare.split("/")
    out: list[str] = []
    for i, seg in enumerate(parts):
        prev = parts[i - 1] if i > 0 else ""
        out.append(_ID_AFTER[prev] if prev in _ID_AFTER and seg else seg)
    return "/".join(out) or "/"


def classify_status(status: int) -> Optional[str]:
    """Map an HTTP status to a failure kind, or None for a neutral status."""
    if status in _AUTH_STATUSES:
        return KIND_AUTH
    if status == 408 or status >= 500:
        return KIND_UNAVAILABLE
    return None


@dataclass(frozen=True)
class TransportHealthEvent:
    """A transition the operator must hear about. Immutable, safe to hand off."""

    event: str  # EVENT_OUTAGE | EVENT_RECOVERED
    kind: str  # KIND_AUTH | KIND_UNAVAILABLE for outage; first alerted kind for recovery
    failures: int  # failures of `kind` (outage) or of all kinds (recovery) in the episode
    duration_s: float  # span of the failures (outage) or episode length (recovery)
    last_detail: str  # e.g. "status=408 path=/positions" — never contains secrets
    alerted_kinds: tuple[str, ...] = ()
    template: str = ""  # normalized path template the episode is keyed on

    @property
    def subject_id(self) -> str:
        return subject_for(self.kind, self.template)

    def message(self) -> str:
        """Operator-facing HTML text (Telegram parse_mode=HTML)."""
        minutes = int(self.duration_s // 60)
        if self.event == EVENT_RECOVERED:
            kinds = ", ".join(self.alerted_kinds) or self.kind
            return (
                "✅ <b>CrossTrade REST recovered</b>\n\n"
                f"{self.template} outage ({kinds}) cleared after ~{minutes}m and {self.failures} failed "
                "calls. Positions are verifiable again — reconcile any seats that "
                "were orphan-quarantined or flatten-unconfirmed during the outage."
            )
        if self.kind == KIND_AUTH:
            headline = "CrossTrade REST auth failing — check CrossTrade API key"
            remedy = (
                "Every call is rejected (401/403). Check CROSSTRADE_SECRET_KEY / key "
                "rotation on the CrossTrade side. Flattens and positions are UNVERIFIABLE."
            )
        else:
            headline = (
                "NT host/CrossTrade add-on unreachable — positions unverifiable"
            )
            remedy = (
                "CrossTrade REST is timing out / erroring (408, 5xx, connect). Check the "
                "NT Windows host and the NT8 CrossTrade add-on. DLL flattens cannot be "
                "confirmed and the position ledger may be stale."
            )
        return (
            f"🚨 <b>{headline}</b>\n\n"
            f"{self.failures} failed calls on {self.template} over ~{minutes}m, "
            "no success on that endpoint.\n"
            f"Last: {self.last_detail}\n"
            f"{remedy}"
        )


def subject_for(kind: str, template: str) -> str:
    """Dedup / audit subject for a (kind, template) episode."""
    return f"crosstrade:{kind}:{template}"


@dataclass
class _KindState:
    count: int = 0
    first_ts: float = 0.0
    last_ts: float = 0.0
    alerted: bool = False


@dataclass
class _Episode:
    start: float
    failures: int = 0
    last_failure_ts: float = 0.0
    consecutive_successes: int = 0
    kinds: dict[str, _KindState] = field(default_factory=dict)
    alert_order: list[str] = field(default_factory=list)


AlertCallback = Callable[[TransportHealthEvent], Awaitable[object]]


@dataclass
class TransportHealthMonitor:
    """Pure, synchronous per-template episode tracker. Never awaits."""

    clock: Callable[[], float] = time.monotonic
    min_failures: int = CT_OUTAGE_MIN_FAILURES
    min_duration_s: float = CT_OUTAGE_MIN_DURATION_S
    stale_gap_s: float = CT_OUTAGE_STALE_GAP_S
    recovery_min_successes: int = CT_RECOVERY_MIN_SUCCESSES
    recovery_min_quiet_s: float = CT_RECOVERY_MIN_QUIET_S
    max_templates: int = CT_OUTAGE_MAX_TEMPLATES
    _episodes: dict[str, _Episode] = field(default_factory=dict)

    @property
    def in_alerted_episode(self) -> bool:
        return any(ep.alert_order for ep in self._episodes.values())

    def _key(self, path: str) -> str:
        template = path_template(path)
        if template in self._episodes or len(self._episodes) < self.max_templates:
            return template
        return _OVERFLOW_TEMPLATE

    def record_failure(
        self, kind: str, path: str, detail: str,
    ) -> Optional[TransportHealthEvent]:
        """Count one failed attempt; return an outage event when one becomes due."""
        if kind not in (KIND_AUTH, KIND_UNAVAILABLE):
            return None
        now = self.clock()
        template = self._key(path)
        ep = self._episodes.get(template)
        if ep is None:
            ep = self._episodes[template] = _Episode(start=now)
        ep.failures += 1
        ep.last_failure_ts = now
        ep.consecutive_successes = 0
        state = ep.kinds.setdefault(kind, _KindState())
        if (
            not state.alerted
            and state.count
            and now - state.last_ts > self.stale_gap_s
        ):
            state.count = 0
        if state.count == 0:
            state.first_ts = now
        state.count += 1
        state.last_ts = now
        if state.alerted:
            return None
        if state.count >= self.min_failures and now - state.first_ts >= self.min_duration_s:
            state.alerted = True
            ep.alert_order.append(kind)
            return TransportHealthEvent(
                event=EVENT_OUTAGE,
                kind=kind,
                failures=state.count,
                duration_s=now - state.first_ts,
                last_detail=detail,
                alerted_kinds=tuple(ep.alert_order),
                template=template,
            )
        return None

    def record_success(self, path: str, detail: str = "") -> Optional[TransportHealthEvent]:
        """Count a 2xx on `path`'s template; return a recovery event once debounced."""
        template = self._key(path)
        ep = self._episodes.get(template)
        if ep is None:
            return None
        if not ep.alert_order:
            del self._episodes[template]
            return None
        now = self.clock()
        ep.consecutive_successes += 1
        if (
            ep.consecutive_successes < self.recovery_min_successes
            or now - ep.last_failure_ts < self.recovery_min_quiet_s
        ):
            return None
        del self._episodes[template]
        return TransportHealthEvent(
            event=EVENT_RECOVERED,
            kind=ep.alert_order[0],
            failures=ep.failures,
            duration_s=now - ep.start,
            last_detail=detail,
            alerted_kinds=tuple(ep.alert_order),
            template=template,
        )


class TransportHealthReporter:
    """Glue between the client and the monitor. Every public method swallows errors.

    Dispatch is fire-and-forget on the running loop (strong refs held until done),
    so the caller's request path never awaits the alert send.
    """

    def __init__(
        self,
        on_event: Optional[AlertCallback] = None,
        monitor: Optional[TransportHealthMonitor] = None,
    ) -> None:
        self.on_event = on_event
        self.monitor = monitor or TransportHealthMonitor()
        self._tasks: set[asyncio.Task] = set()

    def failure(self, kind: Optional[str], path: str, detail: str) -> None:
        try:
            if kind is None:
                return
            self._emit(self.monitor.record_failure(kind, path, detail))
        except Exception as exc:  # noqa: BLE001 — observation must never break a request
            log.warning("crosstrade_health_observe_error: error_type=%s", type(exc).__name__)

    def success(self, path: str, detail: str = "") -> None:
        try:
            self._emit(self.monitor.record_success(path, detail))
        except Exception as exc:  # noqa: BLE001
            log.warning("crosstrade_health_observe_error: error_type=%s", type(exc).__name__)

    def _emit(self, event: Optional[TransportHealthEvent]) -> None:
        if event is None:
            return
        if event.event == EVENT_OUTAGE:
            log.critical(
                "crosstrade_transport_outage: kind=%s template=%s failures=%d "
                "duration_s=%.0f last=%s",
                event.kind, event.template, event.failures, event.duration_s,
                event.last_detail,
            )
        else:
            log.warning(
                "crosstrade_transport_recovered: template=%s kinds=%s failures=%d "
                "duration_s=%.0f",
                event.template, ",".join(event.alerted_kinds), event.failures,
                event.duration_s,
            )
        callback = self.on_event
        if callback is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            log.warning("crosstrade_health_alert_no_loop: event=%s", event.event)
            return
        task = loop.create_task(self._run(callback, event))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _run(callback: AlertCallback, event: TransportHealthEvent) -> None:
        try:
            await callback(event)
        except Exception as exc:  # noqa: BLE001 — a failed page must not escape the task
            log.error(
                "crosstrade_health_alert_failed: event=%s kind=%s error_type=%s",
                event.event, event.kind, type(exc).__name__,
            )
