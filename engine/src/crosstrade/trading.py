"""
CrossTrade Trading Client

Handles order placement, cancellation, and position management
via CrossTrade webhook (primary) and REST API (state queries).

Webhook signal format: semicolon-delimited key=value pairs.
    key={secret};command=place;account=SimRalph-1;instrument=MES 06-26;action=buy;qty=1;order_type=market;tif=day;take_profit=16ticks;stop_loss=32ticks;

Key difference from Tradovate:
- TP/SL specified in TICKS directly (e.g., "16ticks") — no conversion needed
- Account routing by name (e.g., "SimRalph-1"), not numeric ID
- Webhook is cloud-routed — works from any network (VPS, local, etc.)
- Instrument format: "MES 06-26" (NinjaTrader month-year format)
"""

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Literal, Optional

from src.crosstrade.client import CrossTradeAPIError, CrossTradeClient, CrossTradeTimeoutError

log = logging.getLogger(__name__)


def _normalize_account_identity(value: object) -> str:
    """Canonical comparison key for account names returned by CrossTrade."""
    return str(value or "").strip().casefold()

# NinjaTrader front-month resolution: month code to 2-digit month
_MONTH_CODES = {
    "F": "01", "G": "02", "H": "03", "J": "04", "K": "05", "M": "06",
    "N": "07", "Q": "08", "U": "09", "V": "10", "X": "11", "Z": "12",
}

# Futures expiry cycles per instrument family
_QUARTERLY = {"ES", "MES", "NQ", "MNQ", "YM", "MYM", "RTY", "M2K", "NKD", "SR3", "PA", "HE", "LE", "GF", "6A", "6B", "6C", "6E", "6J", "6S", "6N", "6M", "M6A", "M6B", "M6E"}
# Equity-index futures expire on the third Friday; roll Tuesday of expiry week (#1454).
_INDEX_THIRD_FRIDAY = {"ES", "MES", "NQ", "MNQ", "YM", "MYM", "RTY", "M2K", "NKD"}
_BIMONTHLY = {"GC", "MGC"}          # Gold: Feb/Apr/Jun/Aug/Dec (see _BIMONTHLY_MONTHS)
_SILVER = {"SI", "SIL"}             # Silver: Mar/May/Jul/Sep/Dec (H/K/N/U/Z)
_COPPER = {"HG", "MHG"}             # Copper: Mar/May/Jul/Sep/Dec (H/K/N/U/Z) — same metals cycle as silver
_SOYBEANS = {"ZS"}                  # Soybeans: Jan/Mar/May/Jul/Aug/Sep/Nov (F/H/K/N/Q/U/X)
_PLATINUM_CYCLE = {"PL"}            # Platinum (NYMEX): Jan/Apr/Jul/Oct (F/J/N/V); monthly-style roll
# Treasury futures are physically delivered; roll before First Position Day rather
# than retaining the delivery-month contract through index-futures expiry.
_TREASURY_CYCLE = {"ZN", "ZB", "ZF", "ZT", "UB"}
# All others are monthly (CL, MCL, NG, etc.)

_QUARTERLY_MONTHS = {3, 6, 9, 12}
# Gold: CME lists Feb/Apr/Jun/Aug/Oct/Dec, but October is NOT carried by our
# NinjaTrader/data setup — a probe on 2026-08-05 had NT reject both
# "GC 10-26" and "MGC 10-26" with "Instrument not found" while 08-26, 12-26 and
# 02-27 all placed successfully (issue #1451). October gold is the thinnest of
# the six listed months and liquidity rolls Aug -> Dec, so excluding it here
# matches both the broker and where the volume actually is.
_BIMONTHLY_MONTHS = {2, 4, 6, 8, 12}
_SILVER_MONTHS = {3, 5, 7, 9, 12}
_COPPER_MONTHS = {3, 5, 7, 9, 12}
_SOYBEAN_MONTHS = (1, 3, 5, 7, 8, 9, 11)
_PLATINUM_MONTHS = {1, 4, 7, 10}
_TREASURY_MONTHS = {3, 6, 9, 12}

# Per-instrument early-roll offsets (days before standard expiry).
# Prop firms may flag near-expiry contracts as "Liquidation only" before
# the natural expiry (e.g., Apex rejects CL MAY from ~Apr 18). Setting
# N here rolls the contract N days earlier than the standard rule.
_MONTHLY_EARLY_ROLL_DAYS = {
    "CL": 7,
    "MCL": 7,
    # QM stops trading one business day before CL (NYMEX rule 401102.F).
    # Use the crude-oil early roll; the default 25th can select expired QM.
    "QM": 7,
}


def _third_friday(year: int, month: int) -> date:
    """Return the third Friday of *month*."""
    first = date(year, month, 1)
    return first + timedelta(days=(4 - first.weekday()) % 7 + 14)


def _get_front_month_mmyy(base_symbol: str, ref_date: Optional[datetime] = None) -> str:
    """Get NinjaTrader-style 'MM-YY' for the front-month contract.

    NinjaTrader instrument format: 'ES 06-26' (base + space + MM-YY).

    Roll conventions differ by settlement type:
    - Physically-delivered commodities (metals, energy) roll before the delivery
      month because first notice day is the last business day of the prior month.
    - Equity-index futures roll on Tuesday of expiry week, three calendar days
      before their third-Friday expiry.
    - Other quarterly futures retain the historical after-the-14th convention.
    """
    if ref_date is None:
        ref_date = datetime.utcnow()

    # The annotation says datetime, but a plain ``date`` has always worked here
    # because only .month/.day/.year were read. Keep that tolerance: this helper
    # is on the flatten path, where an AttributeError must never escape.
    ref_day = ref_date.date() if isinstance(ref_date, datetime) else ref_date

    month = ref_date.month
    day = ref_date.day
    year = ref_date.year % 100  # 2-digit year

    # Determine valid expiry months for this instrument
    if base_symbol in _QUARTERLY:
        valid_months = sorted(_QUARTERLY_MONTHS)
    elif base_symbol in _BIMONTHLY:
        valid_months = sorted(_BIMONTHLY_MONTHS)
    elif base_symbol in _SILVER:
        valid_months = sorted(_SILVER_MONTHS)
    elif base_symbol in _COPPER:
        valid_months = sorted(_COPPER_MONTHS)
    elif base_symbol in _SOYBEANS:
        # ZS is physically delivered, so retain the monthly-style pre-delivery
        # roll below while constraining the contract grid to listed months.
        valid_months = _SOYBEAN_MONTHS
    elif base_symbol in _PLATINUM_CYCLE:
        # NYMEX PL trades Jan/Apr/Jul/Oct but expires last business day of
        # month BEFORE delivery — same roll convention as monthly-cycle
        # contracts. Keep is_monthly=True below so the 25th-of-prior-month
        # roll math applies; only the valid-months grid changes.
        valid_months = sorted(_PLATINUM_MONTHS)
    elif base_symbol in _TREASURY_CYCLE:
        # CME Treasury contracts are physically delivered. First Position Day
        # precedes the delivery month, so retain the prior-month roll rule.
        valid_months = sorted(_TREASURY_MONTHS)
    else:
        valid_months = list(range(1, 13))

    is_monthly = base_symbol not in _QUARTERLY

    # Find the first contract that hasn't expired yet
    roll_day = 25 - _MONTHLY_EARLY_ROLL_DAYS.get(base_symbol, 0)
    for vm in valid_months:
        if is_monthly:
            # Physical delivery requires rolling before first notice day in the prior month.
            # E.g., NG April delivery expires ~March 25-28 (or earlier per early-roll).
            if vm == 1:
                # January delivery expires ~Dec 25 of prior year
                expired = month >= 1  # If we're in Jan+, Dec 25 has passed
            else:
                exp_month = vm - 1
                expired = month > exp_month or (month == exp_month and day > roll_day)
        else:
            if base_symbol in _INDEX_THIRD_FRIDAY:
                expired = ref_day >= _third_friday(ref_date.year, vm) - timedelta(days=3)
            else:
                # Preserve the historical rule for non-index quarterly futures.
                expired = month > vm or (month == vm and day > 14)

        if not expired:
            return f"{vm:02d}-{year:02d}"

    # All this year's contracts expired — wrap to first month of next year
    return f"{valid_months[0]:02d}-{(year + 1) % 100:02d}"


def _instrument_for_nt(instrument_id: str, ref_date: Optional[datetime] = None) -> str:
    """Resolve a Ralph instrument ID to the NinjaTrader contract string.

    Ralph: 'ES.v.0' -> NinjaTrader: 'ES 09-26'

    This module-level production helper is intentionally shared by execution
    callers and operational preflights, so a monitor cannot independently
    reimplement (and accidentally disagree with) front-month selection.

    Deliberately does NOT validate its input. `flatten_position()` resolves
    through this helper, and that is an emergency path — a malformed ID must
    degrade to a broker rejection the caller can handle, never to an exception
    raised out of a flatten. Callers that want strictness validate up front;
    `contract_preflight.py` does exactly that.
    """
    base = instrument_id.removesuffix(".v.0")
    return f"{base} {_get_front_month_mmyy(base, ref_date=ref_date)}"


@dataclass
class OrderResult:
    """Result of an order placement (webhook-based)."""
    order_id: int  # 0 for webhook (no ID returned)
    status: str  # "Sent", "Working", "Filled", "Rejected"
    error: Optional[str] = None


@dataclass
class BracketOrderResult:
    """Result of a bracket order placement."""
    entry_order_id: int
    tp_order_id: int
    sl_order_id: int
    status: str
    error: Optional[str] = None


@dataclass
class PositionInfo:
    """Current position information from CrossTrade REST API."""
    account_name: str
    instrument: str  # NinjaTrader format, e.g., "MES JUN26"
    net_pos: int  # Positive = long, negative = short
    avg_price: float
    unrealized_pnl: float


class CrossTradeTrader:
    """Handles all trading operations via CrossTrade webhook + REST API.

    Webhook: semicolon-delimited key=value pairs for order placement.
    REST API: JSON for querying positions, orders, accounts.
    """

    def __init__(self, client: CrossTradeClient):
        self.client = client
        # Per-call reason flag consumed by the executor to distinguish a known
        # pre-send veto from an unknown webhook outcome.
        self._last_flatten_refused_before_send = False

    def _instrument_for_nt(self, instrument_id: str) -> str:
        """Convert a Ralph instrument ID to a NinjaTrader contract string."""
        return _instrument_for_nt(instrument_id)

    def _base_symbol(self, instrument_id: str) -> str:
        """Extract base symbol from Ralph instrument ID."""
        return instrument_id.replace(".v.0", "")

    def _build_signal(self, **kwargs) -> str:
        """Build semicolon-delimited webhook signal.

        The secret key is prepended automatically.
        """
        parts = [f"key={self.client.auth.secret_key}"]
        for k, v in kwargs.items():
            if v is not None:
                parts.append(f"{k}={v}")
        return ";".join(parts) + ";"

    async def place_bracket(
        self,
        account_name: str,
        instrument_id: str,
        action: Literal["Buy", "Sell"],
        quantity: int,
        tp_ticks: int = 0,
        sl_ticks: int = 0,
        entry_price: Optional[float] = None,
        order_id: Optional[str] = None,
    ) -> BracketOrderResult:
        """Place a bracket order (entry + TP + SL) via CrossTrade webhook.

        ``order_id`` is an optional caller marker for CrossTrade's place command;
        it is not a NinjaTrader native order ID. CrossTrade accepts TP/SL in
        ticks directly — no conversion needed.
        """
        if order_id is not None:
            if (not isinstance(order_id, str) or not order_id.strip()
                    or any(delimiter in order_id for delimiter in (";", "=", "\r", "\n"))):
                raise ValueError("order_id must be a nonblank protocol-safe string")
        instrument = self._instrument_for_nt(instrument_id)

        signal_params = {
            "command": "place",
            "account": account_name,
            "instrument": instrument,
            "action": action.lower(),
            "qty": quantity,
            "order_type": "market" if entry_price is None else "limit",
            "tif": "day",
            "order_id": order_id,
        }

        if entry_price is not None:
            signal_params["limit_price"] = entry_price

        if tp_ticks > 0:
            signal_params["take_profit"] = f"{tp_ticks}ticks"
        if sl_ticks > 0:
            signal_params["stop_loss"] = f"{sl_ticks}ticks"

        signal = self._build_signal(**signal_params)

        log.info(
            "placing_bracket: account=%s instrument=%s action=%s qty=%d tp=%dticks sl=%dticks",
            account_name, instrument, action, quantity, tp_ticks, sl_ticks,
        )
        log.debug("webhook_signal: %s", signal[:120])

        try:
            result = await self.client.send_webhook(signal)
            # Check for CrossTrade error response
            if isinstance(result, dict) and result.get("error"):
                error_msg = result["error"]
                log.error("bracket_order_error: %s", error_msg)
                return BracketOrderResult(
                    entry_order_id=0, tp_order_id=0, sl_order_id=0,
                    status="Rejected", error=error_msg,
                )

            log.info(
                "bracket_order_sent: account=%s instrument=%s action=%s qty=%d response=%s",
                account_name, instrument, action, quantity, str(result)[:200],
            )
            return BracketOrderResult(
                entry_order_id=0, tp_order_id=0, sl_order_id=0,
                status="Sent",
            )
        except CrossTradeTimeoutError as e:
            log.critical(
                "bracket_order_outcome_unknown: account=%s instrument=%s action=%s qty=%d error=%s",
                account_name, instrument, action, quantity, str(e),
            )
            return BracketOrderResult(
                entry_order_id=0, tp_order_id=0, sl_order_id=0,
                status="Unknown", error=str(e),
            )
        except Exception as e:
            log.error("bracket_order_failed: error=%s", str(e))
            return BracketOrderResult(
                entry_order_id=0, tp_order_id=0, sl_order_id=0,
                status="Rejected", error=str(e),
            )

    async def place_limit_bracket(
        self,
        account_name: str,
        instrument_id: str,
        action: Literal["Buy", "Sell"],
        quantity: int,
        entry_price: float,
        tick_size: float,
        tp_ticks: int = 0,
        sl_ticks: int = 0,
        buffer_ticks: int = 4,
    ) -> BracketOrderResult:
        """Second CrossTrade order FORMAT (issue #750, AC-4 follow-up): a
        MARKETABLE-LIMIT-entry bracket, as the A/B counterpart to the atomic
        MARKET-entry `place_bracket`.

        Both formats are a single atomic webhook (entry + TP + SL in one call),
        so this avoids the #575 naked-bracket window entirely. The ONLY
        difference is the entry leg's order_type: `place_bracket` sends a market
        entry (`order_format=atomic`); this sends a LIMIT entry priced
        `buffer_ticks` THROUGH the reference market so it still fills like a
        market order but exercises the limit-order code path
        (`order_format=limit`). That is exactly the dimension the
        `analyze_detect_lag.py --compare-by order_format` harness measures:
        does the entry order type change `detect_lag_s` / slippage / placeability?

        `entry_price` is the caller's reference price (the executor passes the
        latest IBKR bar close). The limit is offset toward the market —
        UP for a Buy, DOWN for a Sell — and rounded to the instrument tick so
        NinjaTrader accepts it. A non-positive `tick_size` disables the offset
        (limit == reference price).

        Delegates the actual webhook build/send to `place_bracket` (the single
        tested send path) with `entry_price` set → `order_type=limit`.
        """
        if tick_size and tick_size > 0:
            offset = max(0, buffer_ticks) * tick_size  # never offset AWAY from the market
            raw_limit = entry_price + offset if action == "Buy" else entry_price - offset
            # Tick-align so NinjaTrader does not reject a fractional-tick limit. round(…,6)
            # strips binary float artifacts (e.g. 5000.2500000001 on 0.1-tick GC) that NT
            # would otherwise reject as off-tick.
            limit_price = round(round(raw_limit / tick_size) * tick_size, 6)
        else:
            limit_price = entry_price

        log.info(
            "placing_limit_bracket: account=%s instrument=%s action=%s qty=%d "
            "ref_price=%.4f limit_price=%.4f buffer_ticks=%d tp=%dticks sl=%dticks",
            account_name, self._instrument_for_nt(instrument_id), action, quantity,
            entry_price, limit_price, buffer_ticks, tp_ticks, sl_ticks,
        )
        return await self.place_bracket(
            account_name=account_name,
            instrument_id=instrument_id,
            action=action,
            quantity=quantity,
            tp_ticks=tp_ticks,
            sl_ticks=sl_ticks,
            entry_price=limit_price,
        )

    async def place_order(
        self,
        account_name: str,
        instrument_id: str,
        action: Literal["Buy", "Sell"],
        order_type: str = "MARKET",
        quantity: int = 1,
        price: Optional[float] = None,
    ) -> OrderResult:
        """Place a single order (no bracket) via CrossTrade webhook."""
        instrument = self._instrument_for_nt(instrument_id)

        signal_params = {
            "command": "place",
            "account": account_name,
            "instrument": instrument,
            "action": action.lower(),
            "qty": quantity,
            "order_type": order_type.lower(),
            "tif": "day",
        }

        if price is not None:
            if order_type.upper() == "LIMIT":
                signal_params["limit_price"] = price
            elif order_type.upper() in ("STOP", "STOPMARKET"):
                signal_params["stop_price"] = price

        signal = self._build_signal(**signal_params)

        log.info(
            "placing_order: account=%s instrument=%s action=%s type=%s qty=%d",
            account_name, instrument, action, order_type, quantity,
        )

        try:
            result = await self.client.send_webhook(signal)
            if isinstance(result, dict) and result.get("error"):
                return OrderResult(order_id=0, status="Rejected", error=result["error"])
            return OrderResult(order_id=0, status="Sent")
        except CrossTradeTimeoutError as e:
            log.critical(
                "order_outcome_unknown: account=%s instrument=%s action=%s qty=%d error=%s",
                account_name, instrument, action, quantity, str(e),
            )
            return OrderResult(order_id=0, status="Unknown", error=str(e))
        except Exception as e:
            log.error("order_placement_failed: error=%s", str(e))
            return OrderResult(order_id=0, status="Rejected", error=str(e))

    async def flatten_position(self, account_name: str, instrument_id: str) -> bool:
        """Close all positions for an instrument (legacy bool contract)."""
        acknowledged, _refused_before_send = await self.flatten_position_with_status(
            account_name, instrument_id,
        )
        return acknowledged

    async def flatten_position_with_status(
        self, account_name: str, instrument_id: str,
    ) -> tuple[bool, bool]:
        """Return (acknowledged, refused_before_send) for one close attempt.

        A tuple keeps the no-send reason scoped to this call, even when callers
        concurrently use one trader instance. Existing callers retain the bool
        contract through `flatten_position`.
        """
        from src.live.session import cme_exit_send_safe

        self._last_flatten_refused_before_send = False
        if not cme_exit_send_safe(instrument_id, datetime.now(timezone.utc)):
            self._last_flatten_refused_before_send = True
            log.critical(
                "flatten_suppressed_exit_send_cutoff_preserving_oco: account=%s instrument=%s",
                account_name, instrument_id,
            )
            return False, True
        instrument = self._instrument_for_nt(instrument_id)
        signal = self._build_signal(
            command="closeposition",
            account=account_name,
            instrument=instrument,
        )

        log.info("flattening_position: account=%s instrument=%s", account_name, instrument)

        try:
            result = await self.client.send_webhook(signal, throttle=False)
            if isinstance(result, dict) and result.get("error"):
                log.error("flatten_error: %s", result["error"])
                return False, False
            log.info("position_flattened: account=%s instrument=%s", account_name, instrument)
            return True, False
        except Exception as e:
            log.error(
                "flatten_failed: account=%s instrument=%s error_type=%s",
                account_name, instrument, type(e).__name__,
            )
            return False, False

    async def flatten_account(
        self,
        account_name: str,
        *,
        before_each_flatten: Optional[Callable[[], None]] = None,
        raise_on_degraded: bool = False,
    ) -> dict:
        """Close every open position on an account (defense-in-depth flatten).

        Issue #336 — eval-threshold-monitor calls this when an eval account
        crosses its profit target. The pre-check should already have
        confirmed zero open positions, but we still send the per-instrument
        `closeposition` for every position CrossTrade reports back. If the
        position list is empty, this is a no-op that returns ok=True with
        flattened=0. ``before_each_flatten`` is an optional fail-closed guard
        invoked immediately before each emitted closeposition signal.
        ``raise_on_degraded`` forwards strict REST-read handling to
        ``get_positions``; it defaults to False for backward compatibility.

        Returns:
            {
              "ok": bool,           # True iff every flatten succeeded (or 0 positions)
              "account": str,
              "flattened": int,     # count of `closeposition` signals sent ok
              "failed": int,        # count of `closeposition` signals that errored
              "positions": list[dict],  # raw position list at flatten time (for log)
              "error": Optional[str],   # set when `ok=False`
            }
        """
        log.info("flatten_account_starting: account=%s", account_name)

        # 1. Snapshot positions via REST (raises on network failure — caller wraps).
        # Strict callers must not acknowledge an empty sweep from a degraded body.
        try:
            positions = await self.get_positions(
                account_name=account_name,
                raise_on_degraded=raise_on_degraded,
            )
        except Exception as e:
            log.error("flatten_account_get_positions_failed: account=%s error=%s", account_name, str(e))
            return {
                "ok": False,
                "account": account_name,
                "flattened": 0,
                "failed": 0,
                "positions": [],
                "error": f"get_positions failed: {e}",
            }

        if not positions:
            log.info("flatten_account_no_positions: account=%s (already flat)", account_name)
            return {
                "ok": True,
                "account": account_name,
                "flattened": 0,
                "failed": 0,
                "positions": [],
                "error": None,
            }

        # 2. Fire `closeposition` per instrument. CrossTrade returns the NT
        #    front-month instrument string verbatim (e.g. "MES JUN26"); we
        #    pass it straight back, NOT through _instrument_for_nt — that
        #    helper expects Ralph IDs (ES.v.0). Build the signal directly.
        flattened = 0
        failed = 0
        market_closed_suppressed = False
        positions_log = []
        for pos in positions:
            if before_each_flatten is not None:
                before_each_flatten()
            instrument_str = pos.instrument
            positions_log.append({
                "instrument": instrument_str,
                "net_pos": pos.net_pos,
                "avg_price": pos.avg_price,
            })
            from src.live.session import cme_exit_send_safe

            if not cme_exit_send_safe(instrument_str, datetime.now(timezone.utc)):
                log.critical(
                    "flatten_account_suppressed_exit_send_cutoff_preserving_oco: account=%s instrument=%s",
                    account_name, instrument_str,
                )
                market_closed_suppressed = True
                failed += 1
                continue
            signal = self._build_signal(
                command="closeposition",
                account=account_name,
                instrument=instrument_str,
            )
            try:
                result = await self.client.send_webhook(signal, throttle=False)
                if isinstance(result, dict) and result.get("error"):
                    log.error(
                        "flatten_account_closepos_error: account=%s instrument=%s error=%s",
                        account_name, instrument_str, result["error"],
                    )
                    failed += 1
                else:
                    log.info(
                        "flatten_account_closepos_sent: account=%s instrument=%s",
                        account_name, instrument_str,
                    )
                    flattened += 1
            except Exception as e:
                log.error(
                    "flatten_account_closepos_failed: account=%s instrument=%s error=%s",
                    account_name, instrument_str, str(e),
                )
                failed += 1

        ok = failed == 0
        return {
            "ok": ok,
            "account": account_name,
            "flattened": flattened,
            "failed": failed,
            "positions": positions_log,
            "error": (
                None if ok else (
                    f"market closed or inside exit-send safety buffer; closeposition suppressed to preserve OCO; "
                    f"{failed}/{flattened + failed} flatten signals failed"
                    if market_closed_suppressed else
                    f"{failed}/{flattened + failed} flatten signals failed"
                )
            ),
        }

    async def cancel_all_orders(self, account_name: str, instrument_id: str) -> bool:
        """Cancel all pending orders.

        Note: CrossTrade's cancelallorders command is global — it cancels
        ALL orders across ALL accounts. The account/instrument params are
        kept for logging but not sent to the webhook.
        """
        instrument = self._instrument_for_nt(instrument_id)
        signal = self._build_signal(
            command="cancelallorders",
        )

        try:
            result = await self.client.send_webhook(signal, throttle=False)
            if isinstance(result, dict) and result.get("error"):
                log.error("cancel_error: %s", result["error"])
                return False
            log.info("orders_cancelled: account=%s instrument=%s", account_name, instrument)
            return True
        except Exception as e:
            log.error("cancel_failed: error=%s", str(e))
            return False

    # -- REST API methods for state queries --

    async def get_positions(self, account_name: Optional[str] = None,
                            raise_on_degraded: bool = False,
                            strict_rows: bool = False) -> list[PositionInfo]:
        """Get current positions via REST API.

        Strict account-scoped reads use NT8's documented per-account route and
        reject blank or contradictory row identities. Nonstrict reads preserve
        the legacy global snapshot plus client-side filtering behavior.

        raise_on_degraded (#677): forwarded to client.get_positions — when True a
        malformed/204/error body RAISES instead of normalizing to [] (so a degraded
        read fail-CLOSES rather than reporting 'no open positions'). Default False
        preserves every existing caller.

        strict_rows (#2106): with raise_on_degraded and no account, apply the
        SAME per-row validation the strict account-scoped read applies (dict
        row, nonblank account and instrument, int quantity > 0, Long/Short
        side) to EVERY row of the global snapshot, raising on the first
        malformed row. A strict global snapshot may only confirm an open
        position; it still cannot prove an account flat (see below).

        CrossTrade REST response format:
        {
            "account": "SimRalph-1",
            "instrument": "MES JUN26",
            "marketPosition": "Long",
            "quantity": 1,
            "averagePrice": 5384.5,
            "unrealizedProfitLoss": -2.5
        }

        Raises on network/parse failure so callers can distinguish "API failure"
        from "confirmed flat". All callers already have try/except around this call.
        V4.1.19: removed internal exception swallowing (issue #100).
        """
        if raise_on_degraded and account_name is not None:
            if not _normalize_account_identity(account_name):
                raise CrossTradeAPIError("strict position read requires a nonblank account")
            # Strict account-scoped reads use the documented exact-account route;
            # filtering a possibly incomplete global snapshot cannot prove flat.
            raw = await self.client.get_positions(
                account_name.strip(), raise_on_degraded=True,
            )
        else:
            # Preserve legacy global/client-side filtering for nonstrict callers.
            raw = await self.client.get_positions(raise_on_degraded=raise_on_degraded)
        if not isinstance(raw, list):
            raw = [raw] if raw else []

        positions = []
        for p in raw:
            if raise_on_degraded and (account_name is not None or strict_rows):
                if not isinstance(p, dict):
                    raise CrossTradeAPIError("malformed account-scoped position row")
                reported_account = _normalize_account_identity(p.get("account"))
                if not reported_account:
                    raise CrossTradeAPIError("account-scoped position row omitted account identity")
                if (
                    account_name is not None
                    and reported_account != _normalize_account_identity(account_name)
                ):
                    raise CrossTradeAPIError("account-scoped position row names another account")
                if not isinstance(p.get("instrument"), str) or not p["instrument"].strip():
                    raise CrossTradeAPIError("account-scoped position row has blank instrument")
                raw_qty = p.get("quantity")
                if type(raw_qty) is not int or raw_qty <= 0:
                    raise CrossTradeAPIError("account-scoped position row has invalid quantity")
                raw_side = p.get("marketPosition")
                if not isinstance(raw_side, str) or raw_side.strip().casefold() not in {"long", "short"}:
                    raise CrossTradeAPIError("account-scoped position row has unknown marketPosition")
            # Client-side account filtering (CrossTrade API doesn't filter server-side)
            if account_name:
                reported_account = _normalize_account_identity(p.get("account"))
                if reported_account != _normalize_account_identity(account_name):
                    if raise_on_degraded and not reported_account:
                        raise CrossTradeAPIError("position row omitted account identity")
                    continue

            qty = p.get("quantity", 0)
            if qty == 0:
                continue

            # Determine sign from marketPosition
            market_pos = p.get("marketPosition", "").strip().casefold()
            if market_pos == "short":
                qty = -abs(qty)
            else:
                qty = abs(qty)

            positions.append(
                PositionInfo(
                    account_name=p.get("account", account_name or ""),
                    instrument=p.get("instrument", ""),
                    net_pos=qty,
                    avg_price=float(p.get("averagePrice", 0)),
                    unrealized_pnl=float(p.get("unrealizedProfitLoss", 0)),
                )
            )
        return positions

    async def get_orders(self, account_name: Optional[str] = None,
                         raise_on_degraded: bool = False) -> list[dict]:
        """Get active/working orders via CrossTrade REST API.

        Returns raw order dicts — structure is pass-through since the CrossTrade
        orders schema is not fully documented. Strict account reads use the
        documented account-scoped endpoint and validate every returned identity;
        nonstrict account reads keep legacy local filtering.
        Raises on network/parse failure (let callers handle).

        raise_on_degraded (#841): forwarded to client.get_orders — when True a
        malformed/204/error body RAISES instead of normalizing to [] (so a degraded
        read fail-CLOSES rather than reporting 'no working orders'). Default False
        preserves every existing caller.
        """
        if raise_on_degraded and account_name is not None:
            if not _normalize_account_identity(account_name):
                raise CrossTradeAPIError("strict order read requires a nonblank account")
            # Use NT8's documented account route. The global endpoint can omit a
            # seat's rows while still returning a syntactically valid envelope.
            raw = await self.client.get_orders(
                account_name.strip(), raise_on_degraded=True,
            )
        else:
            raw = await self.client.get_orders(raise_on_degraded=raise_on_degraded)
        if not isinstance(raw, list):
            raw = [raw] if raw else []
        if account_name:
            matching = []
            for order in raw:
                if raise_on_degraded:
                    if not isinstance(order, dict):
                        raise CrossTradeAPIError("malformed account-scoped order row")
                    reported_account = _normalize_account_identity(order.get("account"))
                    if not reported_account:
                        raise CrossTradeAPIError("account-scoped order row omitted account identity")
                    if reported_account != _normalize_account_identity(account_name):
                        raise CrossTradeAPIError("account-scoped order row names another account")
                reported_account = _normalize_account_identity(order.get("account"))
                if reported_account == _normalize_account_identity(account_name):
                    matching.append(order)
                elif not reported_account and raise_on_degraded:
                    raise CrossTradeAPIError("order row omitted account identity")
            raw = matching
        return raw

    async def get_executions(
        self, account_name: Optional[str] = None, *, raise_on_degraded: bool = False,
    ) -> list[dict]:
        """Get recent executions (fills) via REST API.

        Strict callers propagate degraded reads so a malformed response cannot
        masquerade as a valid empty execution set.
        """
        try:
            executions = await self.client.get_executions(
                account_name, raise_on_degraded=raise_on_degraded,
            )
        except Exception as e:
            if raise_on_degraded:
                raise
            log.warning("get_executions_failed: %s", str(e))
            return []
        if account_name and raise_on_degraded:
            # The strict client route is already scoped by account in its URL.
            # NT8 normally repeats the identity in each row, but a row that
            # omits it is still scoped by that route. An explicit contradiction
            # means the server response is unsafe to use as fill evidence.
            for execution in executions:
                if not isinstance(execution, dict):
                    raise CrossTradeAPIError("malformed account-scoped execution row")
                reported = execution.get("account")
                # The executions endpoint is account-scoped. Omitted account is
                # therefore acceptable, but a present blank or contradictory
                # identity is not safe evidence for a strict money-path caller.
                if reported is not None and _normalize_account_identity(reported) != _normalize_account_identity(account_name):
                    raise CrossTradeAPIError("account-scoped execution row names another account")
        return executions

    async def get_accounts(self) -> list[dict]:
        """Get all NinjaTrader accounts visible to CrossTrade."""
        try:
            return await self.client.get_accounts()
        except Exception as e:
            log.warning("get_accounts_failed: %s", str(e))
            return []
