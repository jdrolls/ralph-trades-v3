"""Live risk controls and risk telemetry.

#2022 deliberately narrows *entry* authority. A configured per-strategy daily
loss limit, position capacity, and explicit operator disable remain gates.
Fleet limits, account floor, snapshot freshness, max-drawdown, and
unloaded-balance observations remain fully instrumented diagnostics: they must
never veto or automatically disable a configured entry.
"""

import asyncio
import logging
import math
import threading
import time
from dataclasses import dataclass
from typing import Optional

from src.live._alert_audit import (
    ACTION_DROP,
    ACTION_IMMEDIATE,
    SEVERITY_CRITICAL,
    SOURCE_RISK,
    record_fire,
)
from src.live._telegram_gate import suppress_if_gated

log = logging.getLogger(__name__)

# Compatibility for consumers that render the historic breaker reason.  #2022
# does not return this value and never writes a max-drawdown cliff stamp.
MAX_DRAWDOWN_CIRCUIT_BREAKER_REASON = "max_drawdown_circuit_breaker"
FIRM_FLOOR_FALLBACK_WORST_CASE_DOLLARS = 500.0
OBSERVATION_THROTTLE_SECONDS = 300.0


@dataclass
class _ObservationThrottleState:
    """Per-condition emission and continuous-recovery timestamps."""

    last_emitted_at: float
    healthy_since: float | None = None


def _post_unloaded_persistent_telegram(
    strategy_id: int,
    unmeasurable_for: float,
    loop: "asyncio.AbstractEventLoop | None" = None,
) -> None:
    """Send the bounded one-shot unloaded-balance alarm without affecting entry."""
    try:
        import requests
        from src.config import get_settings

        settings = get_settings()
        token = getattr(settings, "telegram_bot_token", "")
        chat_id = getattr(settings, "telegram_chat_id", "")
        if not token or not chat_id:
            log.info("telegram_skipped: telegram_bot_token/telegram_chat_id not configured")
            record_fire(
                "unloaded_persistent", str(strategy_id), severity=SEVERITY_CRITICAL,
                delivery_action=ACTION_DROP, delivered=False, source=SOURCE_RISK,
                loop=loop,
            )
            return
        msg = (
            f"🚨 Ralph risk telemetry: strategy_id={strategy_id} real account balance "
            f"has not loaded for {unmeasurable_for:.0f}s "
            f"(real_balance_telemetry_missing_persistent). Configured entries "
            "continue; check the balance-refresh pipeline. (#2022)"
        )
        if suppress_if_gated(
            "unloaded_persistent", str(strategy_id), severity=SEVERITY_CRITICAL,
            source=SOURCE_RISK, message=msg, loop=loop,
        ):
            return
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": msg}, timeout=10,
        )
        if getattr(response, "status_code", None) != 200:
            log.error(
                "🚨 telegram_send_non_200: status=%s body=%s — persistent unloaded-balance page LOST for strategy_id=%d",
                getattr(response, "status_code", "?"), str(getattr(response, "text", ""))[:200], strategy_id,
            )
        record_fire(
            "unloaded_persistent", str(strategy_id), severity=SEVERITY_CRITICAL,
            delivery_action=ACTION_IMMEDIATE,
            delivered=getattr(response, "status_code", None) == 200,
            source=SOURCE_RISK, message=msg, loop=loop,
        )
    except Exception as exc:  # telemetry must never affect the caller
        log.error(
            "🚨 telegram_send_exception: %s — persistent unloaded-balance page LOST for strategy_id=%d",
            exc, strategy_id,
        )
        try:
            record_fire(
                "unloaded_persistent", str(strategy_id), severity=SEVERITY_CRITICAL,
                delivery_action=ACTION_IMMEDIATE, delivered=False, source=SOURCE_RISK,
                loop=loop,
            )
        except Exception:
            # The error above is the observable failure; record_fire is best effort.
            pass


def _send_unloaded_persistent_telegram(strategy_id: int, unmeasurable_for: float) -> None:
    """Dispatch the one-shot page off the executor loop; never raise."""
    try:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        threading.Thread(
            target=_post_unloaded_persistent_telegram,
            args=(strategy_id, unmeasurable_for, loop),
            name=f"tg-unloaded-{strategy_id}", daemon=True,
        ).start()
    except Exception as exc:
        log.error(
            "🚨 telegram_thread_spawn_failed: %s — persistent unloaded-balance page LOST for strategy_id=%d",
            exc, strategy_id,
        )


@dataclass
class RiskLimits:
    """Configured account and fleet limits."""

    max_positions: int = 1
    daily_loss_limit: float = 500.0
    max_drawdown: float = 2000.0
    max_global_positions: int = 10
    global_daily_loss_limit: float = 5000.0


class RiskManager:
    """Configured entry gates plus non-vetoing account-risk telemetry."""

    def __init__(self, global_limits: Optional[RiskLimits] = None):
        self.global_limits = global_limits or RiskLimits()
        self._disabled_strategies: set[int] = set()
        self._global_daily_pnl: float = 0.0
        self._global_position_count: int = 0
        self._last_limit_log: dict[int | str, float] = {}
        self._last_global_limit_log: dict[int | str, float] = {}

        # Preserve the monitoring and helper interfaces used by operations/tests.
        self._last_unloaded_balance_log: dict[int, float] = {}
        self._last_real_balance_observation_log: dict[
            tuple[int, str], _ObservationThrottleState
        ] = {}
        self._last_observation_failure_log: dict[tuple[int, str], float] = {}
        self._first_unloaded_balance_seen: dict[int, float] = {}
        self._unloaded_balance_escalated: set[int] = set()
        self._mdd_disabled_real_warned: set[int] = set()
        self._stale_no_dll_floor_warned: set[int] = set()
        self._unloaded_balance_escalate_seconds: float = 900.0
        # Kept empty under #2022. Executor consumers can continue to pop this
        # interface safely; diagnostics are not historical blowout events.
        self._last_cliff_detail: dict[int, dict] = {}
        # Snapshot failures are independently throttled per reason. Each state
        # retains its emission time through brief recoveries or reason changes,
        # then expires only after a continuous healthy interval.
        self._last_firm_floor_log: dict[
            tuple[int, str], _ObservationThrottleState
        ] = {}

        from src.config import get_settings

        settings = get_settings()
        self._backtest_faithful = bool(
            getattr(settings, "ralph_live_backtest_faithful", False)
        )
        # Deprecated compatibility setting: retain the arm state so the executor
        # continues its snapshot telemetry reads. It no longer authorizes a veto.
        self._firm_floor_breaker_enabled = (
            getattr(settings, "ralph_firm_floor_snapshot_breaker_enabled", False) is True
        )
        if self._backtest_faithful:
            log.warning(
                "risk_backtest_faithful_mode=ON — fleet-limit observations remain "
                "diagnostic-only, as in every mode."
            )
        if self._firm_floor_breaker_enabled:
            log.warning(
                "risk_firm_floor_telemetry_deprecated=ON — snapshot telemetry "
                "is observed only; configured entry continues (#2022)."
            )

    def can_trade(
        self,
        strategy_id: int,
        current_position: int,
        daily_pnl: float,
        total_pnl: float,
        max_positions: Optional[int],
        daily_loss_limit: Optional[float],
        max_drawdown: Optional[float],
        *,
        historical_pnl: float = 0.0,
        current_balance: Optional[float] = None,
        high_water_mark: Optional[float] = None,
        account_size: Optional[float] = None,
        firm: Optional[str] = None,
        drawdown_type: Optional[str] = None,
        real_balance_stale: Optional[bool] = None,
        contract_worst_case_loss: Optional[float] = None,
        real_balance_safety_buffer: float = 2.0,
        has_real_account: bool = False,
        snapshot_balance: Optional[float] = None,
        snapshot_stale: Optional[bool] = None,
    ) -> tuple[bool, str]:
        """Return the configured entry decision and record account diagnostics.

        ``max_drawdown`` and balance/floor/snapshot inputs are accepted for API and
        reload compatibility. They are observations only: no observation path calls
        :meth:`disable_strategy`, returns a block reason, or creates a cliff stamp.
        """
        # Fleet limits are alarm-level observations only. Record them before any
        # per-seat return so a crossed fleet state remains visible even while a
        # configured seat is independently blocked.
        self._observe_global_limits()

        if strategy_id in self._disabled_strategies:
            return False, "emergency_disabled"

        # Account evidence is observational under #2022, including when a
        # configured gate will reject this signal. Keep it after the explicit
        # operator-disable return above: disabled strategies intentionally do no
        # additional signal-tick work.
        try:
            self._observe_real_balance(
                strategy_id=strategy_id,
                total_pnl=total_pnl,
                historical_pnl=historical_pnl,
                max_drawdown=max_drawdown,
                daily_loss_limit=daily_loss_limit,
                current_balance=current_balance,
                high_water_mark=high_water_mark,
                account_size=account_size,
                firm=firm,
                real_balance_stale=real_balance_stale,
                contract_worst_case_loss=contract_worst_case_loss,
                real_balance_safety_buffer=real_balance_safety_buffer,
                has_real_account=has_real_account,
            )
        except Exception as exc:
            self._throttled_observation_failure(
                strategy_id, "real_balance", exc
            )

        # Preserve the broker-snapshot decision utility and logging under its
        # compatibility arm, but intentionally discard its historical would-block
        # reason. The data remains available to post-market diagnostics.
        if self._firm_floor_breaker_enabled and has_real_account:
            try:
                self._firm_floor_snapshot_decision(
                    strategy_id=strategy_id, daily_loss_limit=daily_loss_limit,
                    snapshot_balance=snapshot_balance, snapshot_stale=snapshot_stale,
                    high_water_mark=high_water_mark, firm=firm, account_size=account_size,
                    contract_worst_case_loss=contract_worst_case_loss,
                    real_balance_safety_buffer=real_balance_safety_buffer,
                )
            except Exception as exc:
                self._throttled_observation_failure(
                    strategy_id, "firm_floor_snapshot", exc
                )

        if daily_loss_limit is not None and daily_loss_limit > 0 and daily_pnl <= -daily_loss_limit:
            self._throttled_log(
                self._last_limit_log, strategy_id, log.warning,
                "daily_loss_limit_hit: strategy_id=%d daily_pnl=%s limit=%s",
                strategy_id, daily_pnl, -daily_loss_limit,
            )
            return False, "daily_loss_limit"

        if max_positions is not None and abs(current_position) >= max_positions:
            return False, "max_positions"

        return True, ""

    @staticmethod
    def _throttled_log(
        ledger: dict[object, float], key: object, level_fn, message: str, *args
    ) -> None:
        now = time.time()
        if now - ledger.get(key, 0.0) >= 300.0:
            level_fn(message, *args)
            ledger[key] = now

    def _throttled_observation_failure(
        self, strategy_id: int, condition: str, exc: Exception
    ) -> None:
        """Warn at most once per observation condition without changing entry authority."""
        self._throttled_log(
            self._last_observation_failure_log,
            (strategy_id, condition),
            log.warning,
            "risk_observation_failed: strategy_id=%d condition=%s — diagnostic only; "
            "configured entry continues: %s",
            strategy_id,
            condition,
            exc,
        )

    @staticmethod
    def _throttled_observation_log(
        ledger: dict[tuple[int, str], _ObservationThrottleState],
        key: tuple[int, str],
        level_fn,
        message: str,
        *args,
    ) -> None:
        """Log a diagnostic once per condition, preserving brief-recovery throttle.

        A condition's timestamp is deliberately retained while it is healthy.
        Only 300 seconds of continuously observed health re-arms a new episode.
        This prevents alternating observations from bypassing the page-safe
        diagnostic throttle while retaining a bounded per-condition ledger.
        """
        now = time.time()
        state = ledger.get(key)
        if state is None:
            level_fn(message, *args)
            ledger[key] = _ObservationThrottleState(last_emitted_at=now)
            return

        if (
            state.healthy_since is not None
            and now - state.healthy_since >= OBSERVATION_THROTTLE_SECONDS
        ):
            level_fn(message, *args)
            ledger[key] = _ObservationThrottleState(last_emitted_at=now)
            return

        if now - state.last_emitted_at >= OBSERVATION_THROTTLE_SECONDS:
            level_fn(message, *args)
            state.last_emitted_at = now
        # An active condition ends any candidate recovery, even when this
        # invocation is throttled.
        state.healthy_since = None

    @staticmethod
    def _mark_observation_healthy(
        ledger: dict[tuple[int, str], _ObservationThrottleState],
        key: tuple[int, str],
    ) -> None:
        """Expire a condition only after continuously observed healthy telemetry."""
        state = ledger.get(key)
        if state is None:
            return
        now = time.time()
        if state.healthy_since is None:
            state.healthy_since = now
        elif now - state.healthy_since >= OBSERVATION_THROTTLE_SECONDS:
            ledger.pop(key, None)

    def _throttled_real_balance_observation(
        self, strategy_id: int, condition: str, message: str, *args
    ) -> None:
        """Emit one account-risk observation per strategy/condition every five minutes."""
        self._throttled_observation_log(
            self._last_real_balance_observation_log,
            (strategy_id, condition),
            log.error,
            message,
            *args,
        )

    def _clear_real_balance_observation(self, strategy_id: int, condition: str) -> None:
        """Mark a condition healthy; sustained health re-arms its next episode."""
        self._mark_observation_healthy(
            self._last_real_balance_observation_log, (strategy_id, condition)
        )

    def _observe_global_limits(self) -> None:
        """Alarm on crossed fleet limits without changing entry authority."""
        if self._global_position_count >= self.global_limits.max_global_positions:
            self._throttled_log(
                self._last_global_limit_log, "position", log.error,
                "global_position_limit_observed: global_positions=%s limit=%s — "
                "diagnostic only; configured entries remain allowed (#2022)",
                self._global_position_count, self.global_limits.max_global_positions,
            )
        if self._global_daily_pnl <= -self.global_limits.global_daily_loss_limit:
            self._throttled_log(
                self._last_global_limit_log, "daily_pnl", log.error,
                "global_daily_loss_limit_observed: global_pnl=%s limit=%s — "
                "diagnostic only; configured entries remain allowed (#2022)",
                self._global_daily_pnl, -self.global_limits.global_daily_loss_limit,
            )

    @staticmethod
    def _finite_real_balance_pair(
        current_balance: object, high_water_mark: object
    ) -> tuple[float, float] | None:
        """Return a finite balance/HWM pair, or mark the telemetry unmeasurable."""
        if current_balance is None or high_water_mark is None:
            return None
        try:
            balance = float(current_balance)
            high_water = float(high_water_mark)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(balance) or not math.isfinite(high_water):
            return None
        return balance, high_water

    def _observe_real_balance(
        self,
        *,
        strategy_id: int,
        total_pnl: float,
        historical_pnl: float,
        max_drawdown: Optional[float],
        daily_loss_limit: Optional[float],
        current_balance: Optional[float],
        high_water_mark: Optional[float],
        account_size: Optional[float],
        firm: Optional[str],
        real_balance_stale: Optional[bool],
        contract_worst_case_loss: Optional[float],
        real_balance_safety_buffer: float,
        has_real_account: bool,
    ) -> None:
        """Keep legacy account evidence/alarming without changing entry authority."""
        mdd_enabled = max_drawdown is not None and max_drawdown > 0
        if mdd_enabled:
            self._mdd_disabled_real_warned.discard(strategy_id)
        elif has_real_account and strategy_id not in self._mdd_disabled_real_warned:
            log.error(
                "🚨 real_account_max_drawdown_disabled: strategy_id=%d — real seat has NULL/0 "
                "max_drawdown; diagnostic only under #2022.", strategy_id,
            )
            self._mdd_disabled_real_warned.add(strategy_id)

        balance_pair = self._finite_real_balance_pair(
            current_balance, high_water_mark
        )
        loaded = balance_pair is not None
        invalid_telemetry = (
            current_balance is not None
            and high_water_mark is not None
            and not loaded
        )
        if has_real_account and not loaded:
            if invalid_telemetry:
                self._throttled_real_balance_observation(
                    strategy_id, "real_balance_telemetry_invalid",
                    "real_balance_telemetry_invalid: strategy_id=%d current_balance=%r "
                    "high_water_mark=%r — unmeasurable diagnostic only; configured entry "
                    "continues.",
                    strategy_id, current_balance, high_water_mark,
                )
            now = time.time()
            first = self._first_unloaded_balance_seen.setdefault(strategy_id, now)
            if (
                now - first >= self._unloaded_balance_escalate_seconds
                and strategy_id not in self._unloaded_balance_escalated
            ):
                log.error(
                    "🚨 real_balance_telemetry_missing_persistent: strategy_id=%d "
                    "unmeasurable_for=%.0fs max_drawdown=%s — diagnostic only; configured "
                    "entry continues. Check the balance-refresh pipeline.",
                    strategy_id, now - first, -max_drawdown if mdd_enabled else None,
                )
                self._unloaded_balance_escalated.add(strategy_id)
                _send_unloaded_persistent_telegram(strategy_id, now - first)
            elif not invalid_telemetry:
                self._throttled_log(
                    self._last_unloaded_balance_log, strategy_id, log.warning,
                    "real_balance_telemetry_missing: strategy_id=%d effective_total=%.2f "
                    "max_drawdown=%s — diagnostic only; configured entry continues.",
                    strategy_id, total_pnl + historical_pnl,
                    -max_drawdown if mdd_enabled else None,
                )
            return

        if loaded:
            current_balance_value, high_water_mark_value = balance_pair
            self._clear_unloaded_tracking(strategy_id)
            self._clear_real_balance_observation(
                strategy_id, "real_balance_telemetry_invalid"
            )
            real_dd = current_balance_value - high_water_mark_value
            effective_total = total_pnl + historical_pnl
            # Retain the distinct stale-balance evidence which previously chose a
            # breaker value. It now documents the competing observations only.
            if real_balance_stale is True:
                if has_real_account:
                    self._clear_real_balance_observation(
                        strategy_id, "stale_using_strict_fallback"
                    )
                    self._throttled_observation_log(
                        self._last_real_balance_observation_log,
                        (strategy_id, "stale_real_account_trusting_real_dd"), log.warning,
                        "real_balance_stale_real_account_trusting_real_dd: strategy_id=%d "
                        "real_dd=%.2f effective_total=%.2f — diagnostic only; neither "
                        "observation can disable entry (#2022)",
                        strategy_id, real_dd, effective_total,
                    )
                else:
                    self._clear_real_balance_observation(
                        strategy_id, "stale_real_account_trusting_real_dd"
                    )
                    if effective_total < real_dd:
                        self._throttled_observation_log(
                            self._last_real_balance_observation_log,
                            (strategy_id, "stale_using_strict_fallback"), log.warning,
                            "real_balance_stale_using_strict_fallback: strategy_id=%d "
                            "real_dd=%.2f effective_total=%.2f — diagnostic only; no entry "
                            "veto is derived from the comparison (#2022)",
                            strategy_id, real_dd, effective_total,
                        )
                    else:
                        self._clear_real_balance_observation(
                            strategy_id, "stale_using_strict_fallback"
                        )
            elif real_balance_stale is False:
                # A measured fresh observation begins sustained recovery; it does
                # not immediately re-arm stale diagnostics before the 300-second
                # healthy interval has elapsed.
                self._clear_real_balance_observation(
                    strategy_id, "stale_real_account_trusting_real_dd"
                )
                self._clear_real_balance_observation(
                    strategy_id, "stale_using_strict_fallback"
                )
            no_dll_floor = daily_loss_limit is None or daily_loss_limit <= 0
            if has_real_account and real_balance_stale is True and no_dll_floor:
                if strategy_id not in self._stale_no_dll_floor_warned:
                    log.error(
                        "🚨 real_account_stale_balance_no_intraday_floor: strategy_id=%d "
                        "real_dd=%.2f daily_loss_limit=%s — diagnostic only; check the "
                        "balance-refresh feed.", strategy_id, real_dd, daily_loss_limit,
                    )
                    self._stale_no_dll_floor_warned.add(strategy_id)
            elif has_real_account and real_balance_stale is False:
                self._stale_no_dll_floor_warned.discard(strategy_id)

            real_dd_breached = mdd_enabled and real_dd <= -max_drawdown
            if real_dd_breached:
                self._throttled_real_balance_observation(
                    strategy_id, "max_drawdown_hit_observed_real",
                    "max_drawdown_hit_observed_real: strategy_id=%d real_dd=%.2f "
                    "current_balance=%.2f high_water_mark=%.2f stale=%s max_drawdown=%s "
                    "— diagnostic only; not disabling configured entry (#2022)",
                    strategy_id, real_dd, current_balance_value, high_water_mark_value,
                    bool(real_balance_stale), -max_drawdown,
                )
            else:
                self._clear_real_balance_observation(
                    strategy_id, "max_drawdown_hit_observed_real"
                )

            # A loaded balance remains the authoritative drawdown observation for
            # real seats, including in backtest-faithful mode. Only bench seats
            # retain the carried-PnL diagnostic when their balance is above its
            # drawdown threshold. Do not emit it alongside a breached real
            # drawdown: the real-balance observation already explains that condition.
            if (
                mdd_enabled
                and not has_real_account
                and not real_dd_breached
                and effective_total <= -max_drawdown
            ):
                self._throttled_real_balance_observation(
                    strategy_id, "max_drawdown_hit_observed_effective_total",
                    "max_drawdown_hit_observed_effective_total: strategy_id=%d "
                    "total_pnl=%s historical_pnl=%s effective_total=%s real_dd=%.2f "
                    "max_drawdown=%s — diagnostic only; not disabling configured entry "
                    "(#2022)",
                    strategy_id, total_pnl, historical_pnl, effective_total, real_dd,
                    -max_drawdown,
                )
            else:
                self._clear_real_balance_observation(
                    strategy_id, "max_drawdown_hit_observed_effective_total"
                )
        elif mdd_enabled:
            effective_total = total_pnl + historical_pnl
            if effective_total <= -max_drawdown:
                self._throttled_real_balance_observation(
                    strategy_id, "max_drawdown_hit_observed",
                    "max_drawdown_hit_observed: strategy_id=%d total_pnl=%s historical_pnl=%s "
                    "effective_total=%s max_drawdown=%s — diagnostic only; not disabling "
                    "configured entry (#2022)",
                    strategy_id, total_pnl, historical_pnl, effective_total,
                    -max_drawdown,
                )
            else:
                self._clear_real_balance_observation(
                    strategy_id, "max_drawdown_hit_observed"
                )

        # The old near-floor calculation is still valuable evidence. Compute it
        # best-effort and log an observed condition rather than returning a veto.
        if not loaded or firm is None or account_size is None:
            return
        try:
            from src.core.firm_configs import get_firm_config
            cfg = get_firm_config(str(firm), int(account_size))
            floor = high_water_mark_value - float(cfg.trailing_drawdown)
            worst_case = (
                float(contract_worst_case_loss)
                if contract_worst_case_loss is not None and contract_worst_case_loss > 0
                else float(daily_loss_limit or 0.0)
            )
            if worst_case > 0:
                required = real_balance_safety_buffer * worst_case
                distance = current_balance_value - floor
                if distance < required:
                    self._throttled_real_balance_observation(
                        strategy_id, "real_account_near_drawdown_floor_observed",
                        "real_account_near_drawdown_floor_observed: strategy_id=%d firm=%s "
                        "current_balance=%.2f floor=%.2f distance=%.2f buffer=%.2fx "
                        "worst_case=%.2f required=%.2f — diagnostic only; configured entries "
                        "remain allowed (#2022)",
                        strategy_id, firm, current_balance_value, floor, distance,
                        real_balance_safety_buffer, worst_case, required,
                    )
                else:
                    self._clear_real_balance_observation(
                        strategy_id, "real_account_near_drawdown_floor_observed"
                    )
            else:
                self._clear_real_balance_observation(
                    strategy_id, "real_account_near_drawdown_floor_observed"
                )
        except Exception as exc:  # observation remains fail-open
            self._throttled_observation_log(
                self._last_real_balance_observation_log,
                (strategy_id, "real_balance_gate_error"),
                log.warning,
                "real_balance_gate_error: strategy_id=%d firm=%s — observation failed: %s",
                strategy_id, firm, exc,
            )
        else:
            self._clear_real_balance_observation(
                strategy_id, "real_balance_gate_error"
            )

    @staticmethod
    def _finite_firm_floor_snapshot_pair(
        snapshot_balance: object, high_water_mark: object
    ) -> tuple[float, float] | None:
        """Return finite snapshot telemetry, reserving ``None`` for missing inputs."""
        try:
            balance = float(snapshot_balance)
            high_water = float(high_water_mark)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(balance) or not math.isfinite(high_water):
            return None
        return balance, high_water

    def _firm_floor_snapshot_decision(
        self,
        *,
        strategy_id: int,
        daily_loss_limit: Optional[float],
        snapshot_balance: Optional[float],
        snapshot_stale: Optional[bool],
        high_water_mark: Optional[float],
        firm: Optional[str],
        account_size: Optional[float],
        contract_worst_case_loss: Optional[float],
        real_balance_safety_buffer: float,
    ) -> str:
        """Return the historical *would-block* snapshot reason for diagnostics.

        This pure decision interface is intentionally retained for post-market and
        telemetry consumers. #2022's :meth:`can_trade` records it but never uses
        the return value to gate, disable, flatten, or stamp a blowout event.
        """
        def observed(
            reason: str, message: str, *args, preserves_prior_observations: bool = False
        ) -> str:
            self._record_firm_floor_observation(
                strategy_id, reason, message, *args,
                preserves_prior_observations=preserves_prior_observations,
            )
            return reason

        # Preserve missing-input precedence, but reject malformed present values
        # before either the configured-DLL short circuit or any snapshot arithmetic.
        # An invalid sample cannot be evidence of recovery for a prior alarm.
        snapshot_pair = None
        if high_water_mark is not None and snapshot_balance is not None:
            snapshot_pair = self._finite_firm_floor_snapshot_pair(
                snapshot_balance, high_water_mark
            )
            if snapshot_pair is None:
                return observed(
                    "firm_floor_snapshot_invalid",
                    "🚨 firm_floor_telemetry_invalid: strategy_id=%d firm=%s "
                    "snapshot_balance=%r high_water_mark=%r — unmeasurable diagnostic "
                    "only; configured entry continues (#2022).",
                    strategy_id, firm, snapshot_balance, high_water_mark,
                    preserves_prior_observations=True,
                )

        if daily_loss_limit is not None and daily_loss_limit > 0:
            self._clear_firm_floor_observations(strategy_id)
            return ""

        # A missing high-water mark means the real-balance measurement has not
        # loaded. It is not evidence that firm configuration is absent or bad.
        if high_water_mark is None:
            return observed(
                "firm_floor_high_water_mark_missing",
                "🚨 firm_floor_telemetry_high_water_mark_missing: strategy_id=%d firm=%s "
                "account_size=%s — diagnostic only; configured entry continues (#2022).",
                strategy_id, firm, account_size,
            )
        if firm is None or account_size is None:
            return observed(
                "firm_floor_config_missing",
                "🚨 firm_floor_telemetry_missing: strategy_id=%d firm=%s account_size=%s "
                "— diagnostic only; configured entry continues (#2022).",
                strategy_id, firm, account_size,
            )
        if snapshot_balance is None:
            return observed(
                "firm_floor_no_snapshot",
                "🚨 firm_floor_telemetry_snapshot_missing: strategy_id=%d firm=%s — "
                "diagnostic only; configured entry continues (#2022).", strategy_id, firm,
            )
        if snapshot_stale is not False:
            return observed(
                "firm_floor_stale_snapshot",
                "🚨 firm_floor_telemetry_stale: strategy_id=%d firm=%s snapshot_stale=%s "
                "— diagnostic only; configured entry continues (#2022).",
                strategy_id, firm, snapshot_stale,
            )
        try:
            from src.core.firm_configs import get_firm_config
            cfg = get_firm_config(str(firm), int(account_size))
            # ``snapshot_pair`` is finite here: missing and invalid inputs return
            # above, before configuration lookup or arithmetic.
            assert snapshot_pair is not None
            snapshot_balance_value, high_water_mark_value = snapshot_pair
            floor = high_water_mark_value - float(cfg.trailing_drawdown)
            if cfg.lock_drawdown_after > 0:
                floor = min(floor, float(account_size) + float(cfg.lock_drawdown_after))
        except Exception as exc:
            return observed(
                "firm_floor_config_error",
                "🚨 firm_floor_telemetry_config_error: strategy_id=%d firm=%s account_size=%s "
                "— diagnostic only; configured entry continues: %s",
                strategy_id, firm, account_size, exc,
            )
        worst_case = (
            float(contract_worst_case_loss)
            if contract_worst_case_loss is not None and contract_worst_case_loss > 0
            else FIRM_FLOOR_FALLBACK_WORST_CASE_DOLLARS
        )
        required = real_balance_safety_buffer * worst_case
        distance = snapshot_balance_value - floor
        if distance <= required:
            return observed(
                "firm_floor_snapshot_breaker",
                "🚨 firm_floor_distance_observed: strategy_id=%d firm=%s snapshot_balance=%.2f "
                "floor=%.2f distance=%.2f buffer=%.2fx worst_case=%.2f required=%.2f "
                "— diagnostic only; configured entry continues (#2022).",
                strategy_id, firm, snapshot_balance_value, floor, distance,
                real_balance_safety_buffer, worst_case, required,
            )
        self._clear_firm_floor_observations(strategy_id)
        return ""

    def _record_firm_floor_observation(
        self,
        strategy_id: int,
        reason: str,
        message: str,
        *args,
        preserves_prior_observations: bool = False,
    ) -> None:
        """Log a firm-floor condition without letting reason changes bypass throttle.

        An invalid sample is an active unmeasurable condition, not proof that a
        stale or near-floor condition recovered. It therefore cancels any pending
        healthy interval without re-arming or removing the prior observation.
        """
        key = (strategy_id, reason)
        for existing_key in tuple(self._last_firm_floor_log):
            if existing_key[0] != strategy_id or existing_key == key:
                continue
            if preserves_prior_observations:
                self._last_firm_floor_log[existing_key].healthy_since = None
            else:
                self._mark_observation_healthy(self._last_firm_floor_log, existing_key)
        self._throttled_observation_log(
            self._last_firm_floor_log, key, log.error, message, *args
        )

    def _clear_firm_floor_observations(self, strategy_id: int) -> None:
        """Mark snapshot conditions healthy; sustained recovery re-arms them."""
        for key in tuple(self._last_firm_floor_log):
            if key[0] == strategy_id:
                self._mark_observation_healthy(self._last_firm_floor_log, key)

    def _clear_unloaded_tracking(self, strategy_id: int) -> None:
        """Re-arm unloaded-balance monitoring after a finite balance observation."""
        self._first_unloaded_balance_seen.pop(strategy_id, None)
        self._unloaded_balance_escalated.discard(strategy_id)
        self._last_unloaded_balance_log.pop(strategy_id, None)

    def disable_strategy(self, strategy_id: int) -> None:
        """Apply an explicit operator disable."""
        self._disabled_strategies.add(strategy_id)
        log.warning("strategy_disabled: strategy_id=%d", strategy_id)

    def enable_strategy(self, strategy_id: int) -> None:
        """Re-enable a previously explicitly disabled strategy."""
        self._disabled_strategies.discard(strategy_id)
        log.info("strategy_re_enabled: strategy_id=%d", strategy_id)

    def update_global_state(self, total_positions: int, total_daily_pnl: float) -> None:
        """Update and observe the established cross-fleet limit state."""
        self._global_position_count = total_positions
        self._global_daily_pnl = total_daily_pnl
        self._observe_global_limits()

    def reset_daily(self) -> None:
        self._global_daily_pnl = 0.0
        log.info("risk_daily_reset")

    def is_disabled(self, strategy_id: int) -> bool:
        return strategy_id in self._disabled_strategies

    @property
    def backtest_faithful(self) -> bool:
        return self._backtest_faithful

    @property
    def firm_floor_breaker_enabled(self) -> bool:
        """Deprecated arm retained to preserve broker snapshot telemetry reads."""
        return self._firm_floor_breaker_enabled
