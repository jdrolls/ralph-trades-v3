"""Durable source/follower copy-episode state machine for issue #1659.

The executor supplies already-settled broker observations and owns dispatch plus
the audited notification chokepoint.  This module deliberately has no broker,
transport, or Telegram client dependency: copy evidence must not perturb exits,
protective orders, flattening, or reconciliation when its writer or alert path
is unavailable.
"""
from __future__ import annotations

import inspect
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Literal

from sqlalchemy import text

log = logging.getLogger(__name__)

EpisodeState = Literal[
    "open", "copy_pass", "follower_missed_roundtrip", "follower_early_exit", "follower_late_exit",
    "follower_exit_unconfirmed",
]

# Terminal episode evidence is immutable once any of these is reached.
TERMINAL_STATES: frozenset[str] = frozenset({
    "copy_pass", "follower_missed_roundtrip", "follower_early_exit", "follower_late_exit",
    "follower_exit_unconfirmed",
})
# Copy-fidelity failures: page the operator and (when enabled) halt the route.
INCIDENT_STATES: frozenset[str] = frozenset({
    "follower_missed_roundtrip", "follower_early_exit", "follower_late_exit",
})
# #2141: the follower was observed still holding the copied leg materially
# after the source leg closed (e.g. its copied stop was rejected).
LATE_EXIT_CLASSIFICATION = "follower_open_after_source_exit"
# #2141: a newer source trade opened before the follower exit of this episode
# was corroborated and without proof it was late. Non-pass, non-paging
# telemetry: the copy outcome is inconclusive.
UNCONFIRMED_EXIT_CLASSIFICATION = "superseded_before_follower_exit_confirmed"


def _sign(value: int) -> int:
    return (value > 0) - (value < 0)


@dataclass(frozen=True)
class CopyRouteKey:
    """The durable entry-halt scope: one source/follower/exact contract route."""

    source_account: str
    follower_account: str
    canonical_contract: str

    def __post_init__(self) -> None:
        for name, value in (
            ("source_account", self.source_account),
            ("follower_account", self.follower_account),
            ("canonical_contract", self.canonical_contract),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty exact string")


@dataclass(frozen=True)
class CopyRoute:
    """Episode identity; native source trade/order evidence distinguishes rounds."""

    source_account: str
    follower_account: str
    canonical_contract: str
    source_trade_id: str

    def __post_init__(self) -> None:
        # Do not manufacture a strategy or route constant here. source_trade_id
        # is a stable native source order/trade identity captured by the caller.
        for name, value in (
            ("source_account", self.source_account),
            ("follower_account", self.follower_account),
            ("canonical_contract", self.canonical_contract),
            ("source_trade_id", self.source_trade_id),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty exact string")

    @property
    def halt_key(self) -> CopyRouteKey:
        return CopyRouteKey(self.source_account, self.follower_account, self.canonical_contract)

    @property
    def alert_subject(self) -> str:
        # Delimiter-safe stable key: JSON preserves exact account/contract text.
        return json.dumps(
            [self.source_account, self.follower_account, self.canonical_contract, self.source_trade_id],
            separators=(",", ":"),
            ensure_ascii=True,
        )


@dataclass
class CopyEpisode:
    route: CopyRoute
    source_entry_at: datetime
    source_entry_position: int | None = None
    source_entry_id: str | None = None
    follower_entry_at: datetime | None = None
    follower_entry_id: str | None = None
    follower_entry_position: int | None = None
    source_exit_at: datetime | None = None
    source_exit_id: str | None = None
    follower_exit_at: datetime | None = None
    follower_exit_id: str | None = None
    follower_window_start: datetime | None = None
    follower_window_end: datetime | None = None
    pending_source_exit_at: datetime | None = None
    pending_follower_exit_at: datetime | None = None
    pending_follower_exit_id: str | None = None
    # #2141: first follower-flat read at/after the source exit that is not yet
    # confirmed by a second flat read or a follower exit execution. A broker
    # reconnect can report a transient flat position.
    pending_follower_flat_at: datetime | None = None
    pending_follower_flat_id: str | None = None
    # Latest observation proving the follower still held the copied leg after
    # the source exit, and the most recent flat read a later open read disproved.
    follower_open_after_source_exit_at: datetime | None = None
    disproved_follower_flat_at: datetime | None = None
    follower_flat_confirmation: str | None = None
    state: EpisodeState = "open"
    causal_classification: str | None = None
    observations: list[dict[str, Any]] = field(default_factory=list)

    def evidence(self) -> dict[str, Any]:
        """Bound retained observation evidence independently of DB storage."""
        return {
            "source": {
                "entry_at": _iso(self.source_entry_at), "entry_id": self.source_entry_id,
                "exit_at": _iso(self.source_exit_at), "exit_id": self.source_exit_id,
            },
            "follower": {
                "entry_at": _iso(self.follower_entry_at), "entry_id": self.follower_entry_id,
                "exit_at": _iso(self.follower_exit_at), "exit_id": self.follower_exit_id,
                "window_start": _iso(self.follower_window_start),
                "window_end": _iso(self.follower_window_end),
            },
            "pending_source_exit_at": _iso(self.pending_source_exit_at),
            "pending_follower_exit_at": _iso(self.pending_follower_exit_at),
            "pending_follower_exit_id": self.pending_follower_exit_id,
            "pending_follower_flat_at": _iso(self.pending_follower_flat_at),
            "pending_follower_flat_id": self.pending_follower_flat_id,
            "follower_open_after_source_exit_at": _iso(self.follower_open_after_source_exit_at),
            "disproved_follower_flat_at": _iso(self.disproved_follower_flat_at),
            "follower_flat_confirmation": self.follower_flat_confirmation,
            "observations": self.observations[-32:],
        }


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError("observation time must be datetime")
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return _utc(value).isoformat().replace("+00:00", "Z") if value else None


def _call_writer(writer: Callable[..., Any], *args: Any) -> bool:
    """Run a synchronous audit writer without allowing it to change trading flow."""
    try:
        return writer(*args) is not False
    except Exception as exc:
        log.warning("copy_episode_persist_failed: %s", exc)
        return False


class CopyEpisodeTracker:
    """Settled-observation transition engine with durable exact-route halt state.

    It opens only from source-open/follower-flat.  Terminal episode evidence is
    immutable: later observations and alert dedup acknowledgement are not a
    rearm mechanism.  ``restore_halts`` is called at executor startup; only
    ``rearm`` with operator verification is allowed to clear a route halt.
    """

    def __init__(
        self,
        *,
        exit_debounce: timedelta = timedelta(seconds=5),
        late_exit_tolerance: timedelta = timedelta(seconds=120),
        follower_flat_confirm: timedelta = timedelta(seconds=30),
        persist: Callable[[CopyEpisode], bool] | None = None,
        persist_halt: Callable[[CopyRoute, CopyEpisode], bool] | None = None,
        record_containment: Callable[[str, str, CopyRoute, dict[str, Any], dict[str, Any]], Any] | None = None,
    ) -> None:
        if exit_debounce.total_seconds() < 0:
            raise ValueError("exit_debounce must be non-negative")
        if late_exit_tolerance.total_seconds() < 0:
            raise ValueError("late_exit_tolerance must be non-negative")
        if follower_flat_confirm.total_seconds() < 0:
            raise ValueError("follower_flat_confirm must be non-negative")
        self.exit_debounce = exit_debounce
        # A follower proven open longer than this after the source exit is a
        # late exit, not copier lag.
        self.late_exit_tolerance = late_exit_tolerance
        # Minimum span between two consecutive follower-flat reads at/after
        # the source exit before the first one is accepted as the exit.
        self.follower_flat_confirm = follower_flat_confirm
        self._persist = persist or (lambda _episode: True)
        self._persist_halt = persist_halt or (lambda _route, _episode: True)
        self._record_containment = record_containment
        self._episodes: dict[CopyRoute, CopyEpisode] = {}
        self._halted_routes: set[CopyRouteKey] = set()
        # A terminal incident is allowed to halt locally before its bounded DB
        # writes complete. A failed terminal-episode or route-halt write must
        # block that exact route because a restart could otherwise reopen it.
        # This is intentionally route-local: an unreadable durable halt store
        # remains a global entry failure at the executor hydration gate, but one
        # failed route write does not fabricate containment failures for
        # unrelated, successfully hydrated routes.
        self._halt_persistence_failed_routes: set[CopyRouteKey] = set()
        # Broker rejected follower entries are an independent, always-on
        # containment signal.  They must remain effective when #1659 is still
        # observe-only, because the follower may be liquidation-only.
        self._rejected_entry_halted_routes: set[CopyRouteKey] = set()
        self._superseded_incidents: list[CopyEpisode] = []

    @property
    def halted_routes(self) -> frozenset[CopyRouteKey]:
        return frozenset(self._halted_routes)

    @property
    def halt_persistence_failed(self) -> bool:
        """Whether any armed terminal episode or route halt is not durable."""
        return bool(self._halt_persistence_failed_routes)

    def halt_persistence_failed_for(self, route: CopyRoute | CopyRouteKey) -> bool:
        """Return whether this exact route's armed terminal persistence failed."""
        key = route.halt_key if isinstance(route, CopyRoute) else route
        return key in self._halt_persistence_failed_routes

    def restore_halts(self, routes: list[CopyRouteKey] | tuple[CopyRouteKey, ...] | set[CopyRouteKey]) -> None:
        """Reload active route halts after restart; no current observation clears them."""
        self._halted_routes.update(routes)

    def restore_rejected_entry_halts(
        self, routes: list[CopyRouteKey] | tuple[CopyRouteKey, ...] | set[CopyRouteKey],
    ) -> None:
        """Reload broker-rejected entry halts independently of #1659 policy."""
        self._rejected_entry_halted_routes.update(routes)
        self._halted_routes.update(routes)

    def restore_episodes(self, episodes: list[CopyEpisode] | tuple[CopyEpisode, ...]) -> None:
        """Reload open episodes before the next settled broker observation."""
        for episode in episodes:
            if episode.state == "open":
                self._episodes.setdefault(episode.route, episode)

    def is_halted(self, route: CopyRoute | CopyRouteKey) -> bool:
        return (route.halt_key if isinstance(route, CopyRoute) else route) in self._halted_routes

    def is_rejected_entry_halted(self, route: CopyRoute | CopyRouteKey) -> bool:
        key = route.halt_key if isinstance(route, CopyRoute) else route
        return key in self._rejected_entry_halted_routes

    def arm_rejected_entry_halt(
        self, route: CopyRoute, *, evidence: dict[str, Any],
        persist: Callable[[CopyRoute, dict[str, Any]], bool],
    ) -> bool:
        """Arm a durable route halt from an authoritative follower reject event."""
        try:
            persisted = persist(route, evidence)
        except Exception as exc:
            log.warning("rejected_entry_route_halt_persist_failed: %s", exc)
            persisted = False
        # None is reserved for a verified stale/no-op event (for example, a
        # rejection older than an operator rearm). It must not arm memory.
        if persisted is None:
            return False
        self._rejected_entry_halted_routes.add(route.halt_key)
        self._halted_routes.add(route.halt_key)
        if not persisted:
            self._halt_persistence_failed_routes.add(route.halt_key)
        self._audit(
            "copy_route_halt_persist", "succeeded" if persisted else "failed", route,
            {"halted": True}, {"halted": True, "reason": "follower_entry_rejected"},
        )
        return persisted

    def arm_route_unavailable(self, route: CopyRoute) -> None:
        """Fail closed when the rejection feed cannot be read for this route."""
        self._halted_routes.add(route.halt_key)
        self._halt_persistence_failed_routes.add(route.halt_key)

    def _audit(self, event_kind: str, outcome: str, route: CopyRoute, before: dict[str, Any], after: dict[str, Any]) -> None:
        """Emit bounded observations; telemetry failures never affect containment.

        ``outcome`` deliberately distinguishes an observed broker state from a
        durable persistence result and a verified rearm.  In particular, an
        observation is never reported as a successful receipt merely because a
        later best-effort writer happened to be scheduled.
        """
        if self._record_containment is None:
            return
        try:
            self._record_containment(event_kind, outcome, route, before, after)
        except Exception as exc:
            log.warning("copy_episode_containment_audit_failed: %s", type(exc).__name__)

    def rearm(
        self,
        route: CopyRoute | CopyRouteKey,
        *,
        verified_by: str,
        verification_evidence: str,
        persist_rearm: Callable[[CopyRouteKey, str, str], bool],
    ) -> bool:
        """Clear only after documented verification has durably succeeded."""
        key = route.halt_key if isinstance(route, CopyRoute) else route
        if not isinstance(verified_by, str) or not verified_by.strip():
            raise ValueError("verified_by is required for route-halt rearm")
        if not isinstance(verification_evidence, str) or not verification_evidence.strip():
            raise ValueError("verification_evidence is required for route-halt rearm")
        if key not in self._halted_routes:
            return False
        route_for_audit = route if isinstance(route, CopyRoute) else CopyRoute(
            key.source_account, key.follower_account, key.canonical_contract, "rearm"
        )
        before = {"halted": True}
        if not _call_writer(persist_rearm, key, verified_by, verification_evidence):
            self._audit("copy_route_rearm", "persistence_failed", route_for_audit, before, {"halted": True})
            return False
        self._halted_routes.discard(key)
        self._rejected_entry_halted_routes.discard(key)
        self._halt_persistence_failed_routes.discard(key)
        self._audit("copy_route_rearm", "verified", route_for_audit, before, {"halted": False})
        return True

    def episode(self, route: CopyRoute) -> CopyEpisode | None:
        return self._episodes.get(route)

    def open_episode_for_route(self, source_account: str, follower_account: str, canonical_contract: str) -> CopyEpisode | None:
        """Return one rehydrated/open episode for an exact route, if unambiguous."""
        matches = [
            episode for route, episode in self._episodes.items()
            if episode.state == "open"
            and route.source_account == source_account
            and route.follower_account == follower_account
            and route.canonical_contract == canonical_contract
        ]
        return matches[0] if len(matches) == 1 else None

    def has_pending_exit(self, key: CopyRouteKey) -> bool:
        """Whether this exact route has an open episode awaiting flat settle."""
        return any(
            episode.state == "open" and episode.source_exit_at is not None
            and episode.route.halt_key == key
            for episode in self._episodes.values()
        )

    def observe(
        self,
        route: CopyRoute,
        *,
        source_position: int,
        follower_position: int,
        observed_at: datetime,
        source_order_id: str | None = None,
        follower_order_id: str | None = None,
        halt_enabled: bool = False,
    ) -> CopyEpisode | None:
        """Apply one already-settled source/follower observation.

        A flat/flat observation without an existing episode is ignored.  This
        prevents a stale reconcile read from inventing a successful round trip.
        """
        at = _utc(observed_at)
        episode = self._episodes.get(route)
        if episode is None:
            if source_position == 0:
                return None
            self._supersede_older_episodes(
                route, at=at, source_position=source_position,
                follower_position=follower_position, halt_enabled=halt_enabled,
            )
            episode = CopyEpisode(
                route=route,
                source_entry_at=at,
                source_entry_position=source_position,
                source_entry_id=source_order_id,
                follower_window_start=at,
            )
            self._episodes[route] = episode
            self._record(episode, at, source_position, follower_position)
            self._audit(
                "copy_episode_observed", "observed", route, {},
                {"state": episode.state, "source_position": source_position, "follower_position": follower_position},
            )
            if follower_position != 0 and follower_position * source_position > 0:
                episode.follower_entry_at = at
                episode.follower_entry_id = follower_order_id
                episode.follower_entry_position = follower_position
            self._save(episode)
            return episode

        # A duplicate observation of a terminal source trade must not reopen,
        # backdate, or otherwise rewrite its proven outcome.
        if episode.state in TERMINAL_STATES:
            return episode

        prior_state = episode.state
        self._record(episode, at, source_position, follower_position)
        self._audit(
            "copy_episode_observed", "observed", route, {"state": prior_state},
            {"state": episode.state, "source_position": source_position, "follower_position": follower_position},
        )
        if source_position != 0:
            # A source reopen disproves an unterminalized flat read.  Do not
            # retain its provisional exit evidence: the next real source exit
            # must carry its own timestamp and native identity into the audit.
            # Follower evidence measured against that provisional exit is
            # equally provisional.
            episode.pending_follower_flat_at = None
            episode.pending_follower_flat_id = None
            episode.follower_open_after_source_exit_at = None
            episode.pending_source_exit_at = None
            episode.source_exit_at = None
            episode.source_exit_id = None
            if episode.source_entry_id is None and source_order_id:
                episode.source_entry_id = source_order_id
            if (
                episode.follower_entry_position is not None
                and follower_position * episode.follower_entry_position < 0
            ):
                # A settled opposite-side position is a reversal, not ordinary
                # flat-leading copier lag. Preserve this fact even if both
                # accounts become flat inside the timing allowance.
                if episode.pending_follower_exit_at is None:
                    episode.pending_follower_exit_at = at
                    episode.pending_follower_exit_id = follower_order_id
                episode.follower_exit_at = episode.pending_follower_exit_at
                episode.follower_exit_id = episode.pending_follower_exit_id
                episode.causal_classification = "follower_exited_while_source_open_then_reversed"
                episode.follower_window_end = at
                self._save(episode)
                return episode
            if follower_position != 0 and episode.follower_entry_at is None and follower_position * source_position > 0:
                episode.follower_entry_at = at
                episode.follower_entry_id = follower_order_id
                episode.follower_entry_position = follower_position
            elif follower_position != 0 and episode.pending_follower_exit_at is not None:
                if at - episode.pending_follower_exit_at < self.exit_debounce:
                    # A brief flat read followed by the same leg is copier
                    # timing noise, not a proven early exit.
                    episode.pending_follower_exit_at = None
                elif episode.follower_exit_at is None:
                    episode.follower_exit_at = episode.pending_follower_exit_at
                    episode.follower_exit_id = episode.pending_follower_exit_id
            elif episode.follower_entry_at is not None and follower_position == 0 and episode.pending_follower_exit_at is None:
                # A follower that goes flat while the source remains open is
                # an early exit candidate. Keep it provisional until the
                # source closes so a short copier lead does not halt a route.
                episode.pending_follower_exit_at = at
                episode.pending_follower_exit_id = follower_order_id
                self._save(episode)
                return episode
            elif (
                follower_position != 0 and episode.follower_entry_at is not None
                and episode.follower_entry_position is not None
                and follower_position * episode.follower_entry_position < 0
                and episode.pending_follower_exit_at is None
            ):
                episode.pending_follower_exit_at = at
                episode.pending_follower_exit_id = follower_order_id
                self._save(episode)
                return episode
            elif episode.pending_follower_exit_at is not None and follower_position == 0:
                if at - episode.pending_follower_exit_at >= self.exit_debounce:
                    episode.follower_exit_at = episode.pending_follower_exit_at
                    episode.follower_exit_id = episode.pending_follower_exit_id
            episode.follower_window_end = at
            self._save(episode)
            return episode

        if episode.source_exit_at is None:
            episode.source_exit_at = at
            episode.source_exit_id = source_order_id
        if episode.causal_classification == "follower_exited_while_source_open_then_reversed":
            episode.follower_window_end = at
            episode.state = "follower_early_exit"
            self._arm_halt(episode, route, halt_enabled)
            return episode
        if follower_position != 0:
            # A position first observed after the source has closed cannot
            # prove that this source trade was copied. In particular, an
            # opposite-side position is a later/reverse follower trade.
            if episode.follower_entry_at is None:
                if (
                    episode.pending_source_exit_at is not None
                    and at - episode.pending_source_exit_at <= self.exit_debounce
                    and (
                        episode.source_entry_position is None
                        or follower_position * episode.source_entry_position > 0
                    )
                ):
                    episode.follower_entry_at = at
                    episode.follower_entry_id = follower_order_id
                    episode.follower_entry_position = follower_position
                    episode.follower_window_end = at
                    self._save(episode)
                    return episode
                episode.follower_window_end = at
                self._save(episode)
                if episode.pending_source_exit_at is None:
                    episode.pending_source_exit_at = at
                return episode
            if (
                episode.follower_entry_position is not None
                and follower_position * episode.follower_entry_position < 0
            ):
                if episode.pending_follower_exit_at is not None and episode.follower_exit_at is None:
                    episode.follower_exit_at = episode.pending_follower_exit_at
                    episode.follower_exit_id = episode.pending_follower_exit_id
                episode.follower_window_end = at
                episode.state = "follower_early_exit"
                episode.causal_classification = "follower_exited_while_source_open_then_reversed"
                self._arm_halt(episode, route, halt_enabled)
                return episode
            # #2141: the follower still holds the copied leg after the source
            # exit. Any flat read since the source exit is disproved (e.g. a
            # broker reconnect briefly reported the follower flat).
            if episode.pending_follower_flat_at is not None:
                episode.disproved_follower_flat_at = episode.pending_follower_flat_at
                episode.pending_follower_flat_at = None
                episode.pending_follower_flat_id = None
            episode.follower_open_after_source_exit_at = at
            episode.follower_window_end = at
            if self._follower_open_past_tolerance(episode):
                episode.state = "follower_late_exit"
                episode.causal_classification = LATE_EXIT_CLASSIFICATION
                self._arm_halt(episode, route, halt_enabled)
                return episode
            self._save(episode)
            return episode
        if episode.follower_entry_at is not None:
            if episode.pending_follower_exit_at is not None:
                # The follower already read flat while the source was open, so
                # this flat read is the second consecutive one.
                episode.follower_exit_at = episode.pending_follower_exit_at
                episode.follower_exit_id = follower_order_id
                gap = episode.source_exit_at - episode.follower_exit_at
                if gap > self.exit_debounce:
                    episode.follower_window_end = at
                    episode.state = "follower_early_exit"
                    episode.causal_classification = "follower_exited_while_source_open"
                    self._arm_halt(episode, route, halt_enabled)
                    return episode
                episode.follower_flat_confirmation = "consecutive_flat_reads"
            elif follower_order_id:
                # A follower exit execution corroborates a single flat read.
                episode.follower_exit_at = episode.pending_follower_flat_at or at
                episode.follower_exit_id = follower_order_id
                episode.follower_flat_confirmation = "follower_exit_execution"
            elif episode.pending_follower_flat_at is None:
                # #2141: one flat follower read is not an exit. Wait for a
                # second flat read so a broker reconnect blip cannot end the
                # follower leg.
                episode.pending_follower_flat_at = at
                episode.pending_follower_flat_id = follower_order_id
                episode.follower_window_end = at
                self._save(episode)
                return episode
            elif at - episode.pending_follower_flat_at < self.follower_flat_confirm:
                # Still inside a plausible reconnect window; keep waiting.
                episode.follower_window_end = at
                self._save(episode)
                return episode
            else:
                episode.follower_exit_at = episode.pending_follower_flat_at
                episode.follower_exit_id = episode.pending_follower_flat_id
                episode.follower_flat_confirmation = "consecutive_flat_reads"
            episode.pending_follower_flat_at = None
            episode.pending_follower_flat_id = None
            episode.follower_window_end = at
            if self._follower_open_past_tolerance(episode):
                # Defensive: open-past-tolerance normally terminalizes on the
                # open read itself, before any confirming flat read arrives.
                episode.state = "follower_late_exit"
                episode.causal_classification = LATE_EXIT_CLASSIFICATION
                self._arm_halt(episode, route, halt_enabled)
                return episode
            episode.state = "copy_pass"
            episode.causal_classification = "follower_entry_observed"
            self._save(episode)
            return episode

        if episode.pending_source_exit_at is None:
            episode.pending_source_exit_at = at
            episode.follower_window_end = at
            if self.exit_debounce > timedelta(0):
                self._save(episode)
                return episode
        if at - episode.pending_source_exit_at < self.exit_debounce:
            episode.follower_window_end = at
            self._save(episode)
            return episode

        episode.follower_window_end = at
        episode.state = "follower_missed_roundtrip"
        episode.causal_classification = "source_open_follower_flat_then_source_exit_without_follower_entry"
        if halt_enabled:
            # Preserve local containment before either best-effort audit writer.
            # Only the normal-entry gate consumes this state; exits, protection,
            # flattening, and reconciliation remain independent.
            self._halted_routes.add(route.halt_key)
        episode_persisted = self._save(episode)
        if halt_enabled:
            # A terminal episode that cannot be retained would be forgotten on
            # restart unless the normal-entry gate treats this exact route as
            # unavailable. Do not let successful route-halt persistence hide a
            # failed episode-audit write.
            if not episode_persisted:
                self._halt_persistence_failed_routes.add(route.halt_key)
                log.error(
                    "copy_episode_terminal_persistence_unavailable: source=%s follower=%s contract=%s",
                    route.source_account,
                    route.follower_account,
                    route.canonical_contract,
                )
            halt_persisted = _call_writer(self._persist_halt, route, episode)
            self._audit(
                "copy_route_halt_persist",
                "succeeded" if halt_persisted else "failed",
                route, {"halted": True}, {"halted": True, "state": episode.state},
            )
            if not halt_persisted:
                self._halt_persistence_failed_routes.add(route.halt_key)
        return episode

    def _follower_open_past_tolerance(self, episode: CopyEpisode) -> bool:
        """Whether an observation proves the follower open beyond tolerance.

        Measured from the last read that saw the follower open, not from the
        first flat read: the real follower exit lies somewhere between those
        two reads, so only the open read proves lateness.
        """
        return (
            episode.source_exit_at is not None
            and episode.follower_open_after_source_exit_at is not None
            and episode.follower_open_after_source_exit_at - episode.source_exit_at > self.late_exit_tolerance
        )

    def take_superseded_incidents(self) -> list[CopyEpisode]:
        """Return (and clear) older episodes a new source trade terminalized as incidents.

        ``observe`` returns the new trade's episode, so a caller that pages on
        the returned episode must also page these.
        """
        incidents, self._superseded_incidents = self._superseded_incidents, []
        return incidents

    def _supersede_older_episodes(
        self, route: CopyRoute, *, at: datetime, source_position: int, follower_position: int,
        halt_enabled: bool,
    ) -> None:
        """Finalize older post-source-exit episodes when a new source trade opens.

        The executor routes observations to the newest source trade once one
        opens, so an older episode on the same exact route that is still
        waiting on its follower leg would never be observed again. The opening
        observation of the new trade is that episode's last follower evidence.
        A pass needs corroborated exit evidence; supersession alone is not.
        """
        for other in list(self._episodes.values()):
            if (
                other.route == route or other.state != "open"
                or other.route.halt_key != route.halt_key
                or other.source_exit_at is None
                or other.follower_entry_at is None
            ):
                continue
            self._record(other, at, source_position, follower_position)
            other.follower_window_end = at
            other.follower_flat_confirmation = "superseded_by_next_source_trade"
            old_side = _sign(other.follower_entry_position or other.source_entry_position or 0)
            follower_side = _sign(follower_position)
            if follower_position == 0:
                if (
                    other.pending_follower_flat_at is not None
                    and at - other.pending_follower_flat_at >= self.follower_flat_confirm
                ):
                    # Second consecutive flat read spanning the confirmation
                    # window: the same corroboration as the normal path.
                    other.follower_exit_at = other.pending_follower_flat_at
                    other.follower_exit_id = other.pending_follower_flat_id
                    other.pending_follower_flat_at = None
                    other.pending_follower_flat_id = None
                    other.follower_flat_confirmation = "consecutive_flat_reads"
                    other.state = "copy_pass"
                    other.causal_classification = "follower_entry_observed"
                    self._save(other)
                    continue
            elif follower_side == old_side and (
                _sign(source_position) != old_side or abs(follower_position) > abs(source_position)
            ):
                # The new source trade cannot explain this follower position:
                # the follower still holds the old copied leg.
                if other.pending_follower_flat_at is not None:
                    other.disproved_follower_flat_at = other.pending_follower_flat_at
                    other.pending_follower_flat_at = None
                    other.pending_follower_flat_id = None
                other.follower_open_after_source_exit_at = at
                if self._follower_open_past_tolerance(other):
                    other.state = "follower_late_exit"
                    other.causal_classification = LATE_EXIT_CLASSIFICATION
                    self._arm_halt(other, other.route, halt_enabled)
                    self._superseded_incidents.append(other)
                    continue
            # No corroborated follower exit and no proof of a late exit.
            other.state = "follower_exit_unconfirmed"
            other.causal_classification = UNCONFIRMED_EXIT_CLASSIFICATION
            self._save(other)

    def _arm_halt(self, episode: CopyEpisode, route: CopyRoute, halt_enabled: bool) -> None:
        """Terminalize containment while keeping audit/alert failures isolated."""
        if halt_enabled:
            self._halted_routes.add(route.halt_key)
        episode_persisted = self._save(episode)
        if halt_enabled:
            if not episode_persisted:
                self._halt_persistence_failed_routes.add(route.halt_key)
            halt_persisted = _call_writer(self._persist_halt, route, episode)
            self._audit(
                "copy_route_halt_persist",
                "succeeded" if halt_persisted else "failed",
                route, {"halted": True}, {"halted": True, "state": episode.state},
            )
            if not halt_persisted:
                self._halt_persistence_failed_routes.add(route.halt_key)

    @staticmethod
    def _record(episode: CopyEpisode, at: datetime, source_position: int, follower_position: int) -> None:
        episode.observations.append({
            "at": _iso(at), "source_position": int(source_position), "follower_position": int(follower_position),
        })
        if len(episode.observations) > 32:
            del episode.observations[:-32]

    def _save(self, episode: CopyEpisode) -> bool:
        """Return whether this episode snapshot reached durable storage."""
        persisted = _call_writer(self._persist, episode)
        self._audit(
            "copy_episode_persist",
            "succeeded" if persisted else "failed",
            episode.route,
            {"state": episode.state},
            {"state": episode.state, "halted": self.is_halted(episode.route)},
        )
        return persisted


async def notify_missed_roundtrip(
    episode: CopyEpisode,
    notification_chokepoint: Callable[[CopyEpisode], Any],
    *,
    record_fire: Callable[[str, str], Any] | None = None,
    record_drop: Callable[[str, str, str], Any] | None = None,
    window_minutes: int = 30,
) -> bool:
    """Deliver one terminal incident through the executor's sanctioned path.

    The adapter's boundary is deliberately ``CopyEpisode`` so callers cannot
    accidentally pass a strategy/reason notifier with incompatible arity.
    Each dedup suppression, transport failure, and completed delivery is sent
    to the supplied money-path audit seams.  Audit/notification failures never
    change the already-local containment state.
    """
    if episode.state not in INCIDENT_STATES:
        return False

    alert_type = episode.state
    subject = episode.route.alert_subject

    async def audit_drop(reason: str) -> None:
        if record_drop is None:
            return
        try:
            result = record_drop(alert_type, subject, reason)
            if inspect.isawaitable(result):
                await result
        except Exception:
            log.exception("copy_episode_alert_drop_audit_failed: reason=%s", reason)

    try:
        from src.live import _alert_dedup
        should_fire = await _alert_dedup.should_fire(alert_type, subject, window_minutes=window_minutes)
    except Exception:
        log.exception("copy_episode_alert_dedup_failed")
        await audit_drop("dedup_failed")
        return False
    if not should_fire:
        await audit_drop("dedup_suppressed")
        return False

    try:
        result = notification_chokepoint(episode)
        if inspect.isawaitable(result):
            await result
    except Exception:
        # Containment was committed before this best-effort operator page.
        log.exception("copy_episode_alert_delivery_failed")
        await audit_drop("delivery_failed")
        return False

    if record_fire is not None:
        try:
            recorded = record_fire(alert_type, subject)
            if inspect.isawaitable(recorded):
                await recorded
        except Exception:
            # The page was delivered; retain that fact in logs even if the
            # secondary audit writer is unavailable.
            log.exception("copy_episode_alert_fire_audit_failed")
    return True


def persist_copy_episode(session_factory: Callable[[], Any], episode: CopyEpisode, *, logger=None) -> bool:
    """Durably upsert an episode; this audit writer never becomes an order dependency."""
    logger = logger or log
    try:
        with session_factory() as session:
            # Evidence must not become an unbounded order-path dependency.
            session.execute(text("SET LOCAL lock_timeout = '100ms'"))
            session.execute(text("SET LOCAL statement_timeout = '250ms'"))
            session.execute(text("""
                INSERT INTO follower_copy_episodes (
                    source_account, follower_account, canonical_contract, source_trade_id,
                    source_entry_at, source_entry_position, source_entry_id, source_exit_at, source_exit_id,
                    follower_entry_at, follower_entry_id, follower_entry_position, follower_exit_at, follower_exit_id,
                    follower_window_start, follower_window_end, state, causal_classification, evidence
                ) VALUES (
                    :source_account, :follower_account, :canonical_contract, :source_trade_id,
                    :source_entry_at, :source_entry_position, :source_entry_id, :source_exit_at, :source_exit_id,
                    :follower_entry_at, :follower_entry_id, :follower_entry_position,
                    :follower_exit_at, :follower_exit_id,
                    :follower_window_start, :follower_window_end, :state, :causal_classification,
                    CAST(:evidence AS jsonb)
                ) ON CONFLICT (source_account, follower_account, canonical_contract, source_trade_id, source_entry_at)
                DO UPDATE SET
                    source_entry_position = EXCLUDED.source_entry_position,
                    source_entry_id = EXCLUDED.source_entry_id, source_exit_at = EXCLUDED.source_exit_at,
                    source_exit_id = EXCLUDED.source_exit_id, follower_entry_at = EXCLUDED.follower_entry_at,
                    follower_entry_position = EXCLUDED.follower_entry_position,
                    follower_entry_id = EXCLUDED.follower_entry_id, follower_exit_at = EXCLUDED.follower_exit_at,
                    follower_exit_id = EXCLUDED.follower_exit_id, follower_window_start = EXCLUDED.follower_window_start,
                    follower_window_end = EXCLUDED.follower_window_end, state = EXCLUDED.state,
                    causal_classification = EXCLUDED.causal_classification, evidence = EXCLUDED.evidence,
                    updated_at = CURRENT_TIMESTAMP
            """), {
                "source_account": episode.route.source_account, "follower_account": episode.route.follower_account,
                "canonical_contract": episode.route.canonical_contract, "source_trade_id": episode.route.source_trade_id,
                "source_entry_at": episode.source_entry_at, "source_entry_position": episode.source_entry_position,
                "source_entry_id": episode.source_entry_id,
                "source_exit_at": episode.source_exit_at, "source_exit_id": episode.source_exit_id,
                "follower_entry_at": episode.follower_entry_at, "follower_entry_id": episode.follower_entry_id,
                "follower_entry_position": episode.follower_entry_position,
                "follower_exit_at": episode.follower_exit_at, "follower_exit_id": episode.follower_exit_id,
                "follower_window_start": episode.follower_window_start, "follower_window_end": episode.follower_window_end,
                "state": episode.state, "causal_classification": episode.causal_classification,
                "evidence": json.dumps(episode.evidence(), sort_keys=True, separators=(",", ":")),
            })
            session.commit()
        return True
    except Exception as exc:
        logger.warning("copy_episode_persist_failed: %s", exc)
        return False


def persist_copy_route_halt(session_factory: Callable[[], Any], route: CopyRoute, episode: CopyEpisode, *, logger=None) -> bool:
    """Persist/reactivate an active exact-route halt with immutable rearm audit."""
    logger = logger or log
    try:
        with session_factory() as session:
            session.execute(text("SET LOCAL lock_timeout = '100ms'"))
            session.execute(text("SET LOCAL statement_timeout = '250ms'"))
            result = session.execute(text("""
                INSERT INTO follower_copy_route_halts (
                    source_account, follower_account, canonical_contract, source_trade_id,
                    source_entry_at, reason, evidence
                ) VALUES (
                    :source_account, :follower_account, :canonical_contract, :source_trade_id,
                    :source_entry_at, :reason, CAST(:evidence AS jsonb)
                ) ON CONFLICT (source_account, follower_account, canonical_contract)
                DO UPDATE SET
                    source_trade_id = EXCLUDED.source_trade_id,
                    source_entry_at = EXCLUDED.source_entry_at,
                    reason = EXCLUDED.reason,
                    evidence = EXCLUDED.evidence,
                    halted_at = CURRENT_TIMESTAMP,
                    -- A verified rearm is immutable audit history.  A later
                    -- incident reactivates the route atomically rather than
                    -- being suppressed by the old rearmed_at marker.
                    rearmed_at = NULL,
                    rearmed_by = NULL,
                    rearm_evidence = NULL
                RETURNING source_account
            """), {
                "source_account": route.source_account, "follower_account": route.follower_account,
                "canonical_contract": route.canonical_contract, "source_trade_id": route.source_trade_id,
                "source_entry_at": episode.source_entry_at,
                "reason": episode.causal_classification,
                "evidence": json.dumps(episode.evidence(), sort_keys=True, separators=(",", ":")),
            })
            # A durable containment write is confirmed only by exactly one
            # affected row.  SQLAlchemy uses an unknown rowcount when a driver
            # cannot verify it; that is not proof an active halt persisted.
            if getattr(result, "rowcount", None) != 1:
                rollback = getattr(session, "rollback", None)
                if callable(rollback):
                    rollback()
                logger.warning(
                    "copy_route_halt_persist_unconfirmed_rows: rowcount=%r",
                    getattr(result, "rowcount", None),
                )
                return False
            session.commit()
        return True
    except Exception as exc:
        logger.warning("copy_route_halt_persist_failed: %s", exc)
        return False


def persist_rejected_entry_route_halt(
    session_factory: Callable[[], Any], route: CopyRoute, evidence: dict[str, Any], *, logger=None,
) -> bool | None:
    """Persist an exact route halt caused by an authoritative NT reject event."""
    logger = logger or log
    try:
        with session_factory() as session:
            session.execute(text("SET LOCAL lock_timeout = '100ms'"))
            session.execute(text("SET LOCAL statement_timeout = '250ms'"))
            result = session.execute(text("""
                INSERT INTO follower_copy_route_halts (
                    source_account, follower_account, canonical_contract, source_trade_id,
                    source_entry_at, reason, evidence
                ) VALUES (
                    :source_account, :follower_account, :canonical_contract, :source_trade_id,
                    :source_entry_at, 'follower_entry_rejected', CAST(:evidence AS jsonb)
                ) ON CONFLICT (source_account, follower_account, canonical_contract)
                DO UPDATE SET source_trade_id = CASE
                                  WHEN follower_copy_route_halts.reason = 'follower_entry_rejected'
                                  THEN EXCLUDED.source_trade_id ELSE follower_copy_route_halts.source_trade_id END,
                              source_entry_at = CASE
                                  WHEN follower_copy_route_halts.reason = 'follower_entry_rejected'
                                  THEN EXCLUDED.source_entry_at ELSE follower_copy_route_halts.source_entry_at END,
                              reason = follower_copy_route_halts.reason,
                              evidence = CASE
                                  WHEN follower_copy_route_halts.reason = 'follower_entry_rejected'
                                  THEN EXCLUDED.evidence
                                  ELSE follower_copy_route_halts.evidence ||
                                       jsonb_build_object(
                                           'containment_reason', 'follower_entry_rejected',
                                           'rejected_entry_evidence', EXCLUDED.evidence
                                       ) END,
                              halted_at = CASE WHEN follower_copy_route_halts.rearmed_at IS NULL
                                               THEN follower_copy_route_halts.halted_at
                                               ELSE CURRENT_TIMESTAMP END,
                              rearmed_at = NULL, rearmed_by = NULL, rearm_evidence = NULL
                WHERE (
                    follower_copy_route_halts.rearmed_at IS NULL
                    AND follower_copy_route_halts.reason = 'follower_entry_rejected'
                    AND EXCLUDED.source_entry_at >= follower_copy_route_halts.source_entry_at
                ) OR (
                    follower_copy_route_halts.rearmed_at IS NOT NULL
                    AND EXCLUDED.source_entry_at > follower_copy_route_halts.rearmed_at
                ) OR (
                    follower_copy_route_halts.rearmed_at IS NULL
                    AND follower_copy_route_halts.reason <> 'follower_entry_rejected'
                )
                RETURNING source_account
            """), {
                "source_account": route.source_account, "follower_account": route.follower_account,
                "canonical_contract": route.canonical_contract, "source_trade_id": route.source_trade_id,
                "source_entry_at": evidence.get("nt_time") or evidence.get("source_entry_at") or datetime.now(timezone.utc),
                "evidence": json.dumps(evidence, sort_keys=True, separators=(",", ":")),
            })
            if getattr(result, "rowcount", None) != 1:
                rollback = getattr(session, "rollback", None)
                if callable(rollback):
                    rollback()
                return None
            session.commit()
        return True
    except Exception as exc:
        logger.warning("rejected_entry_route_halt_persist_failed: %s", exc)
        return False


def load_active_copy_route_halts(
    session_factory: Callable[[], Any], *, logger=None, strict: bool = False,
    reason: str | None = None,
) -> set[CopyRouteKey]:
    """Load only unrearmed exact route halts for executor startup.

    ``strict`` is for the normal-entry gate: an unreadable database is not
    evidence that no route is halted, so callers must fail closed.  The default
    preserves the historical best-effort audit-reader contract.
    """
    logger = logger or log
    try:
        with session_factory() as session:
            session.execute(text("SET LOCAL lock_timeout = '100ms'"))
            session.execute(text("SET LOCAL statement_timeout = '250ms'"))
            rows = session.execute(text("""
                SELECT source_account, follower_account, canonical_contract
                  FROM follower_copy_route_halts
                 WHERE rearmed_at IS NULL
                   AND (:reason IS NULL OR reason = :reason
                        OR evidence ->> 'containment_reason' = :reason)
            """), {"reason": reason}).fetchall()
        return {CopyRouteKey(str(row[0]), str(row[1]), str(row[2])) for row in rows}
    except Exception as exc:
        logger.warning("copy_route_halt_load_failed: %s", exc)
        if strict:
            raise RuntimeError("copy route halt state unavailable") from exc
        return set()


def load_open_copy_episodes(
    session_factory: Callable[[], Any], *, logger=None, strict: bool = False,
) -> list[CopyEpisode]:
    """Load open durable episodes; strict mode fails closed at entry hydration."""
    logger = logger or log
    try:
        with session_factory() as session:
            session.execute(text("SET LOCAL lock_timeout = '100ms'"))
            session.execute(text("SET LOCAL statement_timeout = '250ms'"))
            rows = session.execute(text("""
                SELECT source_account, follower_account, canonical_contract, source_trade_id,
                       source_entry_at, source_entry_position, source_entry_id,
                       source_exit_at, source_exit_id, follower_entry_at, follower_entry_id,
                       follower_entry_position, follower_exit_at, follower_exit_id,
                       follower_window_start, follower_window_end, state,
                       causal_classification, evidence
                  FROM follower_copy_episodes
                 WHERE state = 'open'
            """)).fetchall()
        episodes = []
        for row in rows:
            route = CopyRoute(str(row[0]), str(row[1]), str(row[2]), str(row[3]))
            evidence = row[18] if isinstance(row[18], dict) else {}
            observations = evidence.get("observations", []) if isinstance(evidence, dict) else []
            if not isinstance(observations, list):
                raise ValueError("copy episode observations must be a list")
            from datetime import datetime
            parse_time = lambda value: datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else None
            episodes.append(CopyEpisode(
                route=route, source_entry_at=row[4], source_entry_position=row[5], source_entry_id=row[6],
                source_exit_at=row[7], source_exit_id=row[8], follower_entry_at=row[9], follower_entry_id=row[10],
                follower_entry_position=row[11], follower_exit_at=row[12], follower_exit_id=row[13],
                follower_window_start=row[14], follower_window_end=row[15], state=row[16],
                causal_classification=row[17], observations=observations,
                pending_source_exit_at=parse_time(evidence.get("pending_source_exit_at")),
                pending_follower_exit_at=parse_time(evidence.get("pending_follower_exit_at")),
                pending_follower_exit_id=evidence.get("pending_follower_exit_id"),
                pending_follower_flat_at=parse_time(evidence.get("pending_follower_flat_at")),
                pending_follower_flat_id=evidence.get("pending_follower_flat_id"),
                follower_open_after_source_exit_at=parse_time(evidence.get("follower_open_after_source_exit_at")),
                disproved_follower_flat_at=parse_time(evidence.get("disproved_follower_flat_at")),
                follower_flat_confirmation=evidence.get("follower_flat_confirmation"),
            ))
        return episodes
    except Exception as exc:
        logger.warning("copy_episode_load_failed: %s", exc)
        if strict:
            raise RuntimeError("copy episode state unavailable") from exc
        return []


def rearm_copy_route_halt(
    session_factory: Callable[[], Any], key: CopyRouteKey, verified_by: str, verification_evidence: str, *, logger=None,
    broker_entry_acceptance_verified: bool = False,
) -> bool:
    """Durably document a verified rearm. Alerts and flat reads cannot call this."""
    if not verified_by.strip() or not verification_evidence.strip():
        raise ValueError("verified rearm requires operator and evidence")
    logger = logger or log
    try:
        with session_factory() as session:
            session.execute(text("SET LOCAL lock_timeout = '100ms'"))
            session.execute(text("SET LOCAL statement_timeout = '250ms'"))
            result = session.execute(text("""
                UPDATE follower_copy_route_halts
                   SET rearmed_at = CURRENT_TIMESTAMP,
                       rearmed_by = :verified_by,
                       rearm_evidence = :verification_evidence,
                       rearm_history = rearm_history || jsonb_build_array(jsonb_build_object(
                           'rearmed_at', CURRENT_TIMESTAMP,
                           'rearmed_by', :verified_by,
                           'rearm_evidence', :verification_evidence,
                           'broker_entry_acceptance_verified', :broker_entry_acceptance_verified
                       ))
                 WHERE source_account = :source_account AND follower_account = :follower_account
                   AND canonical_contract = :canonical_contract AND rearmed_at IS NULL
                   AND (
                       (reason <> 'follower_entry_rejected'
                        AND (evidence ->> 'containment_reason') IS DISTINCT FROM 'follower_entry_rejected')
                       OR :broker_entry_acceptance_verified
                   )
            """), {
                "source_account": key.source_account, "follower_account": key.follower_account,
                "canonical_contract": key.canonical_contract, "verified_by": verified_by,
                "verification_evidence": verification_evidence,
                "broker_entry_acceptance_verified": broker_entry_acceptance_verified,
            })
            session.commit()
        # A missing/unknown rowcount is not proof that the durable rearm happened.
        # Keep the in-memory halt armed unless PostgreSQL confirms one row changed.
        return getattr(result, "rowcount", None) == 1
    except Exception as exc:
        logger.warning("copy_route_halt_rearm_failed: %s", exc)
        return False
