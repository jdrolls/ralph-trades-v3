"""Deterministic differential live-vs-backtest replay harness (#1901 part A).

What runs for real
==================
Backtest side (the selection-time reference):
  ``scripts/edge_validate.run_full_backtest`` — the shared selection/verification
  pipeline (``strategy.generate_signals`` → ``align_signals_to_1m`` →
  ``mask_signals_to_entry_session`` → ``VectorizedBacktester.run``).  Only the
  ``DataLoader`` is replaced, by one that serves the fixture 1m frame and
  resamples it with the production ``resample_to_timeframe``.

Live side:
  * ``StrategyExecutor.load_strategies`` against a fake DB row (so the real
    LiveStrategy construction, session resolution, mini/micro translation and
    CrossTrade contract resolution run).
  * The per-strategy entry gates of ``StrategyExecutor.run`` in their production
    order (session ``can_enter`` → orphan gate → DLL latch → DLL mark staleness →
    ``RiskManager.can_trade`` → failure pause → ``_live_only_entry_block`` →
    ``generate_signal`` → ``_stale_tick_entry_block`` → ``execute_signal``), plus
    ``_snapshot_session_flatten_candidates`` and
    ``_process_pending_next_bar_entries``.  ``run()`` itself is an infinite
    daemon loop with no injectable tick, so ``live_tick`` below re-sequences the
    same calls; ``test_harness_contract.py`` pins that order against the source
    so the replay cannot silently drift from production.
  * ``execute_signal`` → ``_send_order_now`` → ``_execute_crosstrade`` → the real
    ``CrossTradeTrader`` webhook builder.  The broker boundary is
    ``CrossTradeClient.send_webhook`` — the fake below parses the exact webhook
    string the executor would have sent to CrossTrade.

What is simulated (and why)
===========================
  * Market data: ``FakeFeed`` serves completed 1m bars only (the #2083 finality
    rule — the trailing bar is final once its successor exists) with the same
    ``attach_cme_coverage_provenance`` attrs as ``IBKRFeed.get_bars``.
  * Clock: one decision tick per completed 1m bar at ``label + 62s``.
    ``datetime.now/utcnow`` and ``pd.Timestamp.utcnow`` are pinned to that clock
    in the executor, session and CrossTrade modules.
  * Fills: ``FakeNinjaTrader`` applies the backtester's DECLARED fill model, read
    from ``VectorizedBacktester(cfg).fill_model`` — market entry at the first
    bar open after the order; ``stop_first`` dual-touch ordering; stop
    gap-through fills at the gapped open (``observed_open``); TP limit fills on
    touch (``touch``).  Replays run with ``slippage_eta=0`` so prices are exact;
    calibrated fill drift is the separate #1900/#1901-item-5 concern.
  * Fill reconciliation: the real reconciler (``_check_fills_crosstrade`` →
    ``_create_position`` / ``_close_position``) is DB- and NT-feed-bound.
    ``_book_fill`` / ``_book_exit`` apply only the state transitions those paths
    perform on the in-memory ``LiveStrategy`` (position, pending-order removal,
    quarantine release, realized P&L).  Booking is immediate (zero reconcile
    latency); latency is a technical-state concern reported separately.
  * Persistence I/O (orders, reservations, quarantine rows, evidence writes,
    Telegram) is recorded in memory.  The engine conftest refuses any real
    PostgreSQL connection, so an unstubbed DB path fails loudly.
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import math
import sys
import time as _time_mod
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ENGINE_DIR = Path(__file__).resolve().parents[2]
REPO_DIR = ENGINE_DIR.parent
if str(REPO_DIR / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_DIR / "scripts"))

ET = ZoneInfo("America/New_York")
UTC = timezone.utc

# Decision tick offset after a 1m bar's label: the bar is final once its
# successor exists (#2083), i.e. a couple of seconds after label+60s.
DECISION_LAG = pd.Timedelta(seconds=62)


# ---------------------------------------------------------------------------
# Deterministic bar fixtures
# ---------------------------------------------------------------------------


def cme_open(ts_utc: pd.Timestamp) -> bool:
    """Regular CME Globex hours for equity/metal futures (no holidays).

    Closed Mon-Thu 17:00-18:00 ET (maintenance) and Fri 17:00 ET → Sun 18:00 ET.
    """
    et = ts_utc.tz_localize(UTC).tz_convert(ET) if ts_utc.tzinfo is None else ts_utc.tz_convert(ET)
    wd, hm = et.weekday(), et.hour * 60 + et.minute
    if wd == 5:
        return False
    if wd == 6:
        return hm >= 18 * 60
    if wd == 4 and hm >= 17 * 60:
        return False
    return not (17 * 60 <= hm < 18 * 60)


def synthetic_bars(
    start_utc: str,
    end_utc: str,
    *,
    seed: int,
    start_price: float,
    tick_size: float,
    vol_ticks: float = 4.0,
    regimes: Optional[list[tuple[str, float, float]]] = None,
    overrides: Optional[dict[str, tuple[float, float, float, float]]] = None,
    quiet_et: Optional[tuple[int, int]] = None,
) -> pd.DataFrame:
    """Seeded random-walk 1m OHLCV over CME trading minutes in [start, end).

    ``regimes`` is a list of ``(utc_ts, drift_ticks_per_bar, vol_mult)`` change
    points so fixtures can contain trends and chop deterministically.
    ``overrides`` pins exact OHLC for specific bar labels (gaps, dual touches).
    Prices are tick-aligned; opens continue from the prior close except where an
    override (or the session reopen) says otherwise.
    """
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start_utc, end_utc, freq="1min", inclusive="left")
    idx = pd.DatetimeIndex([t for t in idx if cme_open(t)])
    change = sorted((pd.Timestamp(t), d, v) for t, d, v in (regimes or []))
    rows = []
    close = start_price
    drift, vmult = 0.0, 1.0
    ci = 0
    for t in idx:
        while ci < len(change) and t >= change[ci][0]:
            drift, vmult = change[ci][1], change[ci][2]
            ci += 1
        key = str(t)
        quiet = False
        if quiet_et is not None:
            et_h = t.tz_localize(UTC).tz_convert(ET).hour
            quiet = quiet_et[0] <= et_h < quiet_et[1]
        if overrides and key in overrides:
            o, h, l, c = overrides[key]
        elif quiet:
            # Flat tape (e.g. the pre-session hour): no strategy can signal, so the
            # session-open catch-up divergence (#1901 D6) cannot leak into archetype
            # fixtures. D6 (fixed by #2180) has its own regression test in
            # test_session_open_catch_up_2180.py.
            o = h = l = c = close
        else:
            o = close
            steps = rng.normal(drift, vol_ticks * vmult, size=4)
            path = o + np.cumsum(steps) * tick_size
            c = float(path[-1])
            h = max(o, float(path.max()))
            l = min(o, float(path.min()))
            o, h, l, c = (round(round(x / tick_size) * tick_size, 6) for x in (o, h, l, c))
        rows.append((o, h, l, c))
        close = c
    df = pd.DataFrame(rows, index=idx, columns=["Open", "High", "Low", "Close"])
    df["Volume"] = 100.0
    df.index.name = None
    return df


# ---------------------------------------------------------------------------
# Instrument identity (one source: the backtester's Apex instrument config)
# ---------------------------------------------------------------------------


def instrument_config(symbol: str) -> dict:
    import edge_validate as ev  # scripts/edge_validate.py

    cfg = ev._get_instrument_config(symbol, 0.0)
    assert cfg, f"no backtest instrument config for {symbol}"
    return cfg


def declared_fill_model(symbol: str):
    from src.backtest.vectorized import VectorizedBacktester

    return VectorizedBacktester(instrument_config(symbol)).fill_model


# ---------------------------------------------------------------------------
# Backtest reference
# ---------------------------------------------------------------------------


class _FixtureLoader:
    """DataLoader stand-in serving one fixture frame via production resampling."""

    frames: dict[str, pd.DataFrame] = {}

    def __init__(self, *a, **k):
        pass

    def get_data(self, symbol, *a, **k):
        return self.frames[symbol].copy()

    def get_multi_timeframe_data(self, symbol, timeframes=None, resample=False):
        from src.data.loader import resample_to_timeframe

        df = self.frames[symbol].copy()
        return {tf: (df if tf == "1m" else resample_to_timeframe(df, tf)) for tf in (timeframes or ["1m"])}


def run_backtest_reference(
    df_1m: pd.DataFrame,
    *,
    strategy_type: str,
    symbol: str,
    params: dict,
    session,
    monkeypatch,
) -> pd.DataFrame:
    """Selection-time backtest through the shared edge_validate pipeline."""
    import edge_validate as ev
    import src.data.loader as loader_mod

    _FixtureLoader.frames = {symbol: df_1m}
    monkeypatch.setattr(loader_mod, "DataLoader", _FixtureLoader)
    out = ev.run_full_backtest(
        strategy_type, f"{symbol}.v.0", params, 0.0,
        entry_session=session,
    )
    assert "error" not in out, f"backtest reference failed: {out.get('error')}"
    trades = out["trades_df"]
    return trades if trades is not None else pd.DataFrame()


# ---------------------------------------------------------------------------
# Clock
# ---------------------------------------------------------------------------


class ReplayClock:
    def __init__(self, now_utc: pd.Timestamp):
        self.now = now_utc  # tz-naive UTC

    def set(self, now_utc: pd.Timestamp) -> None:
        self.now = pd.Timestamp(now_utc).tz_localize(None) if pd.Timestamp(now_utc).tzinfo else pd.Timestamp(now_utc)

    def aware(self) -> datetime:
        return self.now.to_pydatetime().replace(tzinfo=UTC)


def _clock_datetime_class(clock: ReplayClock):
    """A ``datetime`` subclass whose now/utcnow read the replay clock.

    The metaclass keeps ``isinstance(x, datetime)`` true for ordinary datetimes
    inside the patched modules, so only the clock changes — never type checks.
    """
    real = datetime

    class _Meta(type):
        def __instancecheck__(cls, obj):
            return isinstance(obj, real)

        def __subclasscheck__(cls, sub):
            return issubclass(sub, real)

    class ClockDatetime(real, metaclass=_Meta):
        @classmethod
        def now(cls, tz=None):
            aware = clock.aware()
            if tz is None:
                return real.fromtimestamp(aware.timestamp())
            return aware.astimezone(tz)

        @classmethod
        def utcnow(cls):
            return clock.aware().replace(tzinfo=None)

    return ClockDatetime


def install_clock(monkeypatch, clock: ReplayClock) -> None:
    import src.live.executor as ex_mod
    import src.live.session as sess_mod
    import src.crosstrade.trading as ct_mod

    dt_cls = _clock_datetime_class(clock)
    for mod in (ex_mod, sess_mod, ct_mod):
        monkeypatch.setattr(mod, "datetime", dt_cls)
    monkeypatch.setattr(pd.Timestamp, "utcnow", classmethod(lambda cls: pd.Timestamp(clock.aware())))
    monkeypatch.setattr(ex_mod, "_dll_mark_now_utc", lambda: clock.aware().replace(tzinfo=None))


# ---------------------------------------------------------------------------
# Market data feed
# ---------------------------------------------------------------------------


class FakeFeed:
    """IBKRFeed.get_bars contract over a fixture frame, completed bars only."""

    def __init__(self, frames: dict[str, pd.DataFrame]):
        self.frames = frames
        self.visible_through: Optional[pd.Timestamp] = None
        self.duplicate_last = 0  # adverse case: re-deliver the trailing bar

    def _visible(self, instrument_id: str) -> pd.DataFrame:
        df = self.frames[instrument_id]
        if self.visible_through is None:
            return df.iloc[:0]
        return df.loc[: self.visible_through]

    def is_ready(self, instrument_id: str) -> bool:
        return len(self._visible(instrument_id)) >= 50

    def get_bars(self, instrument_id: str, limit: int = 500, include_in_progress: bool = False) -> pd.DataFrame:
        from src.data.resampling import attach_cme_coverage_provenance

        df = self._visible(instrument_id)
        if df.empty:
            return pd.DataFrame()
        if self.duplicate_last:
            # IBKR may deliver the same bar again (revision/reconnect replay).
            # IBKRFeed.get_bars de-duplicates by index (keep="last").
            dup = pd.concat([df, df.iloc[[-1]] * 1.0])
            dup = dup.sort_index()
            df = dup[~dup.index.duplicated(keep="last")]
        recent = df.iloc[-limit:].copy()
        return attach_cme_coverage_provenance(recent, instrument_id, known_feed_gaps=[])


# ---------------------------------------------------------------------------
# Broker: CrossTrade webhook boundary + NinjaTrader fill simulation
# ---------------------------------------------------------------------------


def is_backtest_session_close_bar(label: pd.Timestamp) -> bool:
    from src.backtest.vectorized import session_close_mask

    frame = pd.DataFrame({"Close": [0.0]}, index=pd.DatetimeIndex([label]))
    return bool(session_close_mask(frame)[0])


def parse_webhook(signal: str) -> dict:
    parts = [p for p in signal.split(";") if p]
    out = {}
    for p in parts:
        k, _, v = p.partition("=")
        out[k] = v
    out.pop("key", None)
    return out


@dataclass
class BrokerOrder:
    seq: int
    sent_at: pd.Timestamp
    command: str
    account: str
    instrument: str
    action: str
    qty: int
    order_type: str
    tp_ticks: Optional[int]
    sl_ticks: Optional[int]
    raw: dict
    limit_price: Optional[float] = None          # order_type=limit entries (#750 A/B)
    fill_after: Optional[pd.Timestamp] = None    # adverse: late acknowledgement / fill
    never_fill: bool = False                     # adverse: accepted, never acknowledged


# NinjaTrader semantics of the CrossTrade atomic bracket webhook: the
# ``take_profit=Nticks`` leg is a LIMIT order and ``stop_loss=Nticks`` a STOP
# (stop-market) order, OCO-linked. The webhook carries ticks, not leg types, so
# this is the broker's mapping, not something the harness chooses.
NT_BRACKET_LEG_TYPES = {"take_profit": "limit", "stop_loss": "stop"}


def declared_order_mechanics(fill_model) -> dict:
    """Order types the backtester's DECLARED fill model assumes.

    entry: ``entry_slippage_model='volatility_impact'`` prices a MARKET entry at
    the next bar open (opens[i+1]); stop: ``stop_gap_model`` is a stop order
    (at_stop / observed_open); target: ``tp_limit_model`` is a resting LIMIT
    (touch / trade_through). Any model the kernel adds must be mapped here or
    this raises, so the replay cannot silently compare against a stale constant.
    """
    entry = {"volatility_impact": "market"}[fill_model.entry_slippage_model]
    stop = {"at_stop": "stop", "observed_open": "stop"}[fill_model.stop_gap_model]
    target = {"touch": "limit", "trade_through": "limit"}[fill_model.tp_limit_model]
    return {"entry": entry, "stop": stop, "target": target}


@dataclass
class BrokerPosition:
    order: BrokerOrder
    side: int  # +1 long, -1 short
    qty: int
    entry_bar: pd.Timestamp
    entry_price: float
    stop: Optional[float]
    target: Optional[float]


class FakeNinjaTrader:
    """Records webhooks and fills them under the backtester's declared fill model.

    It is also the CrossTrade REST ``/positions`` surface (``get_positions``) and
    the source of the native NT execution evidence (``native_fills``) the real
    fill reconciler reads in ``real_reconcile`` replays — the same broker
    boundary, read from the other direction.
    """

    def __init__(self, *, tick_size: float, fill_model, clock: ReplayClock):
        self.tick = tick_size
        self.fill_model = fill_model
        self.clock = clock
        self.orders: list[BrokerOrder] = []
        self.pending: list[BrokerOrder] = []
        self.position: Optional[BrokerPosition] = None
        self.events: list[dict] = []
        # Native NT entry executions by broker order seq (what nt_executions /
        # nt_order_events would hold once the NT feed reconciler ran).
        self.native_fills: dict[int, dict] = {}
        # Adverse-path knobs: technical outcomes the fake broker can model honestly.
        self.reject_next: Optional[str] = None
        self.partial_fill_next: Optional[int] = None
        # Late acknowledgement: the next entry's fill is held for N bars
        # (math.inf = accepted by CrossTrade but never acknowledged/filled).
        self.ack_delay_next: Optional[float] = None
        # Sibling (OCO) over-fill on the next dual-touch bar: both bracket legs
        # fill. "observed_reversed" — the executor's next poll sees only the net
        # reversed position; "observed_flat_then_reversed" — the poll sees the
        # flat state after the first leg, the sibling execution arrives later.
        self.oco_double_fill_next: Optional[str] = None
        # Native NT execution reported with a different identity than the webhook.
        self.native_corrupt_next: Optional[dict] = None
        self._late_sibling: Optional[BrokerPosition] = None
        assert fill_model.intrabar_order == "stop_first", fill_model.intrabar_order
        assert fill_model.tp_limit_model == "touch", fill_model.tp_limit_model

    # CrossTradeClient surface used by CrossTradeTrader.place_* -------------
    @property
    def auth(self):
        return SimpleNamespace(secret_key="parity-secret")

    async def send_webhook(self, signal: str):
        p = parse_webhook(signal)
        if self.reject_next is not None:
            err, self.reject_next = self.reject_next, None
            self.events.append({"kind": "rejected", "at": self.clock.now, "error": err, "webhook": p})
            return {"error": err}
        tp = p.get("take_profit")
        sl = p.get("stop_loss")
        order = BrokerOrder(
            seq=len(self.orders) + 1,
            sent_at=self.clock.now,
            command=p.get("command", ""),
            account=p.get("account", ""),
            instrument=p.get("instrument", ""),
            action=p.get("action", ""),
            qty=int(p.get("qty", 0)),
            order_type=p.get("order_type", ""),
            tp_ticks=int(tp.removesuffix("ticks")) if tp else None,
            sl_ticks=int(sl.removesuffix("ticks")) if sl else None,
            raw=p,
            limit_price=float(p["limit_price"]) if p.get("limit_price") else None,
        )
        self.orders.append(order)
        if order.command == "place":
            if self.ack_delay_next is not None:
                delay, self.ack_delay_next = self.ack_delay_next, None
                if math.isinf(delay):
                    order.never_fill = True
                    self.events.append({"kind": "ack_withheld", "at": order.sent_at, "seq": order.seq})
                else:
                    order.fill_after = order.sent_at.floor("min") + pd.Timedelta(minutes=int(delay))
                    self.events.append({"kind": "ack_delayed", "at": order.sent_at, "seq": order.seq,
                                        "fill_after": order.fill_after})
            self.pending.append(order)
        elif order.command in ("closeposition", "flatten"):
            self.pending.append(order)
        return {"status": "ok"}

    # CrossTradeClient REST surface used by CrossTradeTrader.get_positions --------
    async def get_positions(self, account_name: Optional[str] = None, raise_on_degraded: bool = False):
        pos = self.position
        if pos is None or (account_name is not None and account_name.strip() != pos.order.account):
            return []
        return [{
            "account": pos.order.account, "instrument": pos.order.instrument,
            "marketPosition": "Long" if pos.side > 0 else "Short", "quantity": int(pos.qty),
            "averagePrice": float(pos.entry_price), "unrealizedProfitLoss": 0.0,
        }]

    # Fill simulation ----------------------------------------------------------
    def _round(self, price: float) -> float:
        return round(round(price / self.tick) * self.tick, 6)

    def process_bar(self, label: pd.Timestamp, bar: pd.Series) -> list[dict]:
        """Apply one 1m bar: fill orders sent before it opened, then brackets."""
        return self.process_entries(label, bar) + self.process_brackets(label, bar)

    def _entry_price(self, order: BrokerOrder, side: int, o: float, h: float, l: float) -> Optional[float]:
        if order.order_type == "limit" and order.limit_price is not None:
            lim = order.limit_price
            if side > 0:
                return o if o <= lim else (lim if l <= lim else None)
            return o if o >= lim else (lim if h >= lim else None)
        return o

    def process_entries(self, label: pd.Timestamp, bar: pd.Series) -> list[dict]:
        """Orders working at this bar's open: entries and flattens."""
        fills: list[dict] = []
        o, h, l, c = (float(bar[k]) for k in ("Open", "High", "Low", "Close"))
        if self._late_sibling is not None:
            # The sibling leg's execution arrives after the poll saw the flat state.
            self.position, self._late_sibling = self._late_sibling, None
            self.events.append({"kind": "late_sibling_fill", "at": label, "seq": self.position.order.seq})
        still = []
        for order in self.pending:
            # Declared model: a market order fills at the OPEN of the bar whose
            # interval contains the send instant (the bar after the signal
            # bar), i.e. the backtester's opens[i+1].  Send latency inside that
            # bar is a calibrated fill-drift concern, not decision parity.
            if label + pd.Timedelta(minutes=1) <= order.sent_at:
                still.append(order)  # pragma: no cover - bars are processed in order
                continue
            if label < order.sent_at.floor("min") :
                still.append(order)
                continue
            if order.never_fill or (order.fill_after is not None and label < order.fill_after):
                still.append(order)  # adverse: acknowledgement/fill not (yet) delivered
                continue
            if order.command != "place":
                if self.position is not None:
                    # Declared model: the backtester's forced session exit fills at
                    # the CLOSE of its first session-close bar (16:59 ET, holiday
                    # early closes applied); any other flatten fills at the open.
                    px = c if is_backtest_session_close_bar(label) else o
                    fills.append(self._close(label, px, "FLATTEN", at_open=px == o))
                continue
            if self.position is not None:
                self.events.append({"kind": "order_while_positioned", "at": label, "seq": order.seq})
                continue
            side = 1 if order.action == "buy" else -1
            entry = self._entry_price(order, side, o, h, l)
            if entry is None:
                self.events.append({"kind": "limit_resting", "at": label, "seq": order.seq})
                still.append(order)
                continue
            qty = order.qty
            if self.partial_fill_next is not None:
                qty, self.partial_fill_next = self.partial_fill_next, None
                self.events.append({"kind": "partial_fill", "at": label, "seq": order.seq,
                                    "requested": order.qty, "filled": qty})
            stop = self._round(entry - side * order.sl_ticks * self.tick) if order.sl_ticks else None
            target = self._round(entry + side * order.tp_ticks * self.tick) if order.tp_ticks else None
            self.position = BrokerPosition(order, side, qty, label, entry, stop, target)
            # Native execution time: never before the send instant.
            nt_time = (max(label, order.sent_at) + pd.Timedelta(seconds=1)).to_pydatetime()
            nf = {"bar": label, "price": entry, "qty": qty, "side": side, "nt_time": nt_time,
                  "instrument": order.instrument, "account": order.account}
            if self.native_corrupt_next:
                # Adverse: the NT feed reports the execution with a different
                # identity (account / contract / side / quantity / time).
                nf.update(self.native_corrupt_next)
                self.events.append({"kind": "native_identity_corrupted", "at": label, "seq": order.seq,
                                    "fields": sorted(self.native_corrupt_next)})
                self.native_corrupt_next = None
            self.native_fills[order.seq] = nf
            fills.append({"kind": "entry", "bar": label, "price": entry, "side": side, "qty": qty, "seq": order.seq,
                          "stop": stop, "target": target})
        self.pending = still
        return fills

    def process_brackets(self, label: pd.Timestamp, bar: pd.Series) -> list[dict]:
        """Resting OCO bracket legs (stop + limit) against this bar."""
        fills: list[dict] = []
        o, h, l, c = (float(bar[k]) for k in ("Open", "High", "Low", "Close"))
        pos = self.position
        if pos is not None and (pos.stop is not None or pos.target is not None):
            hit_stop = pos.stop is not None and (l <= pos.stop if pos.side > 0 else h >= pos.stop)
            hit_tp = pos.target is not None and (h >= pos.target if pos.side > 0 else l <= pos.target)
            if hit_stop:  # stop_first: a dual touch resolves to the stop
                gapped = (o < pos.stop) if pos.side > 0 else (o > pos.stop)
                px = o if (gapped and self.fill_model.stop_gap_model == "observed_open") else pos.stop
                if self.oco_double_fill_next and hit_tp and not gapped:
                    return self._oco_double_fill(label, pos, px)
                fills.append(self._close(label, px, "SL", at_open=gapped, ambiguous=hit_tp and not gapped))
            elif hit_tp:
                fills.append(self._close(label, pos.target, "TP", at_open=False))
        return fills

    def _oco_double_fill(self, label, pos: BrokerPosition, stop_px: float) -> list[dict]:
        """Both OCO legs fill: the stop closes the position, the target (whose
        OCO cancel lost the race) opens the opposite side with no protection."""
        mode, self.oco_double_fill_next = self.oco_double_fill_next, None
        reversed_pos = BrokerPosition(pos.order, -pos.side, pos.qty, label, pos.target, None, None)
        self.events.append({"kind": "oco_double_fill", "at": label, "seq": pos.order.seq, "mode": mode,
                            "first": ("SL", stop_px), "second": ("TP", pos.target),
                            "net_after": -pos.side * pos.qty})
        if mode == "observed_reversed":
            self.position = reversed_pos
            return [{"kind": "reversal", "bar": label, "seq": pos.order.seq, "net_after": -pos.side * pos.qty}]
        assert mode == "observed_flat_then_reversed", mode
        fill = self._close(label, stop_px, "SL", at_open=False, ambiguous=True)
        self._late_sibling = reversed_pos
        return [fill]

    def _close(self, label, price, reason, *, at_open, ambiguous=False) -> dict:
        pos = self.position
        self.position = None
        return {"kind": "exit", "bar": label, "price": price, "reason": reason,
                "side": pos.side, "qty": pos.qty, "seq": pos.order.seq, "ambiguous": ambiguous}


# ---------------------------------------------------------------------------
# Live executor construction (real load_strategies against a fake DB row)
# ---------------------------------------------------------------------------


class _Row(SimpleNamespace):
    def __getattr__(self, name):  # NULL for any column the fixture does not set
        return None


class FakeDB:
    """Answers exactly the statements load_strategies issues; anything else is loud."""

    def __init__(self, store: "SeatStore"):
        self.store = store
        self.statements: list[str] = []

    @contextlib.contextmanager
    def begin_nested(self):
        yield

    def execute(self, stmt, params=None):
        sql = " ".join(str(stmt).split())
        self.statements.append(sql)
        if "FROM live_strategies ls" in sql and "SELECT ls.id" in sql:
            return SimpleNamespace(fetchall=lambda: [self.store.row()])
        if "executor_feature_flags" in sql:
            return SimpleNamespace(fetchall=lambda: [])
        if "FROM instruments WHERE id" in sql:
            cfg = instrument_config(params["id"].split(".")[0])
            row = _Row(point_value=cfg["point_value"], tick_value=cfg["tick_size"] * cfg["point_value"])
            return SimpleNamespace(fetchone=lambda: row)
        if "to_regclass" in sql or "to_regprocedure" in sql:
            return SimpleNamespace(scalar=lambda: False)
        if "SUM(realized_pnl)" in sql:
            return SimpleNamespace(fetchone=lambda: (self.store.realized_today,))
        if sql.startswith("SET LOCAL statement_timeout"):
            return SimpleNamespace(rowcount=0)
        st = self.store
        # --- #2173 attestation (hydration + post-close) -------------------------
        if "SELECT DISTINCT ON (live_strategy_id)" in sql and "FROM live_positions" in sql:
            if st.hydration_delay_s:
                _time_mod.sleep(st.hydration_delay_s)
            if st.hydration_error is not None:
                raise st.hydration_error
            closed = [p for p in st.positions.values()
                      if p.closed_at is not None and p.closed_at >= params["since"]
                      and p.live_strategy_id in params["ids"]]
            latest = sorted(closed, key=lambda p: p.closed_at)[-1:] if closed else []
            return SimpleNamespace(fetchall=lambda: latest)
        if "FROM live_positions WHERE id = :pid AND closed_at IS NOT NULL" in sql:
            pos = st.positions.get(params["pid"])
            row = pos if pos is not None and pos.closed_at is not None else None
            return SimpleNamespace(fetchone=lambda: row)
        if "FROM nt_executions" in sql and "start_t" in (params or {}):  # #2173 exit attestation
            rows = [
                _Row(order_id=e["order_id"], matched_position_id=e.get("matched_position_id"),
                     matched_order_id=e.get("matched_order_id"), nt_time=e["nt_time"])
                for e in st.executions
                if e["account"].strip().lower() == params["account"]
                and params["start_t"] <= e["nt_time"] <= params["end_t"]
                and (e.get("matched_position_id") == params["pid"] or e["order_id"] in params["bracket_ids"])
            ]
            return SimpleNamespace(fetchall=lambda: rows)
        # --- _close_position (real) ---------------------------------------------
        if "FROM live_positions" in sql and "closed_at IS NULL" in sql and "ORDER BY opened_at DESC" in sql:
            open_rows = [p for p in st.positions.values()
                         if p.live_strategy_id == params["sid"] and p.closed_at is None]
            row = sorted(open_rows, key=lambda p: p.opened_at)[-1] if open_rows else None
            return SimpleNamespace(fetchone=lambda: row)
        if sql.startswith("UPDATE live_positions SET closed_at = NOW()"):
            pos = st.positions.get(params["id"])
            if pos is None or pos.closed_at is not None:
                return SimpleNamespace(rowcount=0)
            pos.closed_at = st.booking_time  # NOW(): the booking instant, never the fill
            pos.realized_pnl = params["rpnl"]
            return SimpleNamespace(rowcount=1)
        if sql.startswith("UPDATE live_strategies SET current_position = 0"):
            return SimpleNamespace(rowcount=1)
        if sql.startswith("SELECT 1 FROM live_positions AS lp JOIN live_strategies"):
            return SimpleNamespace(fetchone=lambda: (1,))
        if sql.startswith("UPDATE live_strategies SET daily_pnl"):
            return SimpleNamespace(rowcount=1)
        rows = self._real_reconcile_statement(sql, params or {})
        if rows is not None:
            return rows
        st.unexpected.append(sql[:200])
        raise AssertionError(f"parity FakeDB: unexpected statement: {sql[:200]}")

    def _nt_executions(self) -> list[dict]:
        """nt_executions entry rows as the NT feed reconciler writes them: one per
        native fill, linked (matched_order_id) to the live_orders row whose
        webhook the broker filled."""
        st, broker = self.store, self.store.native_source
        if broker is None:
            return []
        link = {lo["broker_seq"]: oid for oid, lo in st.live_orders.items() if lo.get("broker_seq")}
        return [{"id": seq, "order_id": f"E-{seq}", "price": nf["price"], "quantity": nf["qty"],
                 "nt_time": nf["nt_time"], "account": nf["account"], "instrument": nf["instrument"],
                 "side": "Long" if nf["side"] > 0 else "Short", "matched_order_id": link.get(seq),
                 "matched_position_id": None}
                for seq, nf in sorted(broker.native_fills.items())]

    def _real_reconcile_statement(self, sql: str, params: dict):
        """Statements of the REAL entry booker / quarantine / reconcile paths.

        Used only by ``real_reconcile`` replays: ``_quarantine_unconfirmed_entry``,
        ``_clear_orphan_state``, ``_quarantine_orphan``, ``_preflight_ct_entry_booking``,
        ``_pending_entry_open_position_match``, ``_create_position`` and
        ``_reconcile_positions`` run for real against this durable store.
        """
        st = self.store
        sid = st.seat_id

        def _open_rows():
            return sorted((p for p in st.positions.values()
                           if p.live_strategy_id == sid and p.closed_at is None),
                          key=lambda p: (p.opened_at, p.id))

        # --- orphan / unconfirmed-entry gate ---------------------------------
        if sql.startswith("UPDATE live_strategies SET orphan_quarantined_at = :ts, updated_at = NOW()"):
            if st.orphan_quarantined_at is not None:
                return SimpleNamespace(rowcount=0)
            st.orphan_quarantined_at = params["ts"]
            return SimpleNamespace(rowcount=1)
        if sql.startswith("UPDATE live_strategies SET orphan_quarantined_at = NULL, orphan_recovery_suppressed = FALSE"):
            if st.orphan_recovery_suppressed:
                return SimpleNamespace(rowcount=0)
            st.orphan_quarantined_at = None
            return SimpleNamespace(rowcount=1)
        if sql.startswith("UPDATE live_strategies SET orphan_quarantined_at = COALESCE(orphan_quarantined_at, :ts)"):
            st.orphan_quarantined_at = st.orphan_quarantined_at or params["ts"]
            # ``recovery_suppressed`` (_quarantine_orphan) / ``suppressed``
            # (_persist_orphan_gate_bounded, #2134 re-assert): both OR the flag.
            if ("orphan_recovery_suppressed = TRUE" in sql or params.get("recovery_suppressed")
                    or params.get("suppressed")):
                st.orphan_recovery_suppressed = True
            return SimpleNamespace(rowcount=1)
        if sql.startswith("UPDATE live_positions SET close_reason = :reason WHERE live_strategy_id = :sid "
                          "AND closed_at IS NULL"):
            # #2186: durable unresolved-contradiction marker on the open row(s).
            rows = [p for p in _open_rows() if p.live_strategy_id == params["sid"]]
            for p in rows:
                p.close_reason = params["reason"]
            return SimpleNamespace(rowcount=len(rows))
        if sql.startswith("DELETE FROM alert_dedup"):
            return SimpleNamespace(rowcount=0)
        if "copy_path_canary_leases" in sql:
            return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])
        # --- entry booking (preflight, ownership, _create_position) ----------
        if sql.startswith("SELECT live_order_id, quantity, price, filled_at FROM live_fills"):
            rows = [_Row(**f) for f in st.live_fills if f["live_order_id"] == params["order_id"]]
            return SimpleNamespace(fetchall=lambda: rows)
        if ("FROM live_positions WHERE live_strategy_id = :strategy_id AND closed_at IS NULL "
                "ORDER BY opened_at ASC" in sql):
            rows = _open_rows()
            return SimpleNamespace(fetchall=lambda: rows)
        if ("FROM live_positions WHERE live_strategy_id = :strategy_id AND closed_at IS NOT NULL "
                "AND opened_at = :native_time" in sql):
            rows = [p for p in st.positions.values() if p.live_strategy_id == sid
                    and p.closed_at is not None and p.opened_at == params["native_time"]]
            return SimpleNamespace(fetchall=lambda: rows)
        if sql.startswith("SELECT pg_advisory_xact_lock"):
            return SimpleNamespace(rowcount=1)
        if sql.startswith("SELECT is_enabled FROM live_strategies WHERE id = :sid"):
            return SimpleNamespace(fetchone=lambda: (True,))
        if "FROM live_positions WHERE live_strategy_id = :sid AND closed_at IS NULL LIMIT 1" in sql:
            rows = _open_rows()
            return SimpleNamespace(fetchone=lambda: rows[0] if rows else None)
        if sql.startswith("INSERT INTO live_positions"):
            pid = st.next_position_id or (max(st.positions, default=20_000) + 1)
            st.positions[pid] = _Row(
                id=pid, live_strategy_id=params["sid"], contract_symbol=params["sym"],
                quantity=params["qty"], avg_entry_price=params["price"], entry_v0_mark=params["ev0"],
                opened_at=params["opened_at"], closed_at=None,
                effective_account=params["effective_account"], stop_order_id=None,
                take_profit_order_id=None, realized_pnl=None)
            return SimpleNamespace(rowcount=1)
        if sql.startswith("UPDATE live_strategies SET current_position = :position"):
            st.current_position = params["position"]
            return SimpleNamespace(rowcount=1)
        # --- native NT evidence (_lookup_bound_entry_fills) -------------------------
        if "FROM nt_executions ne JOIN live_orders lo ON lo.id = ne.matched_order_id" in sql:
            lo = st.live_orders.get(params["order_id"])
            if lo is None or (params.get("strategy_id") is not None
                              and lo["live_strategy_id"] != params["strategy_id"]):
                return SimpleNamespace(fetchall=lambda: [])
            rows = [_Row(native_order_id=r["order_id"], price=r["price"], quantity=r["quantity"],
                         nt_time=r["nt_time"], execution_account=r["account"],
                         execution_instrument=r["instrument"], execution_side=r["side"],
                         matched_position_id=r["matched_position_id"],
                         live_strategy_id=lo["live_strategy_id"], effective_account=lo["effective_account"],
                         broker_account=st.sim_account_name or st.broker_account_name,
                         contract_symbol=lo["contract_symbol"], action=lo["action"],
                         order_quantity=lo["quantity"], order_created_at=lo["created_at"])
                    for r in self._nt_executions() if r["matched_order_id"] == lo["id"]]
            return SimpleNamespace(fetchall=lambda: rows)
        if ("FROM live_positions WHERE LOWER(BTRIM(COALESCE(effective_account, ''))) IN (:account, '')" in sql):
            latest = params["latest_native_time"] + timedelta(seconds=120)
            rows = [p for p in st.positions.values()
                    if str(getattr(p, "effective_account", None) or "").strip().lower() in (params["account"], "")
                    and ((p.opened_at is not None and p.opened_at <= latest)
                         or params["native_order_id"] in (p.stop_order_id, p.take_profit_order_id))]
            return SimpleNamespace(fetchall=lambda: rows)
        if sql.startswith("SELECT matched_order_id, quantity, nt_time, instrument, side, account FROM nt_executions"):
            rows = [_Row(**{k: r[k] for k in ("matched_order_id", "quantity", "nt_time", "instrument", "side",
                                              "account")})
                    for r in self._nt_executions() if r["order_id"] == params["native_order_id"]
                    and r["account"].strip().lower() == params["account"]]
            return SimpleNamespace(fetchall=lambda: rows)
        if "FROM nt_order_events" in sql:
            rows = [_Row(order_id=r["order_id"], quantity=r["quantity"], nt_time=r["nt_time"],
                         instrument=r["instrument"], account=r["account"],
                         order_action="Buy" if r["side"] == "Long" else "SellShort")
                    for r in self._nt_executions() if r["order_id"] == params["native_order_id"]
                    and r["account"].strip().lower() == params["account"]]
            return SimpleNamespace(fetchall=lambda: rows)
        # --- periodic reconcile ------------------------------------------------
        if "FROM live_positions WHERE closed_at IS NULL AND live_strategy_id = ANY(:strategy_ids)" in sql:
            rows = [p for p in _open_rows() if p.live_strategy_id in params["strategy_ids"]]
            return SimpleNamespace(fetchall=lambda: rows)
        return None


@dataclass
class SeatStore:
    """The durable live_strategies row as load_strategies would SELECT it."""

    seat_id: int
    strategy_type: str
    instrument_id: str
    params: dict
    contract_size: float = 1.0
    entry_timing_mode: str = "signal_close"
    session_start: Any = None
    session_end: Any = None
    trading_days: Optional[str] = None
    broker_account_name: str = "SimRalph-Parity"
    role: str = "bench"
    current_position: int = 0
    daily_pnl: float = 0.0
    total_pnl: float = 0.0
    last_signal_time: Optional[datetime] = None
    last_trade_date: Optional[date] = None
    realized_today: float = 0.0
    # Durable ledger (#2173): live_positions rows by id + nt_executions rows
    # ({account, order_id, matched_position_id, matched_order_id, nt_time}).
    positions: dict = field(default_factory=dict)
    executions: list = field(default_factory=list)
    booking_time: Optional[datetime] = None
    hydration_error: Optional[Exception] = None    # adverse: ledger read fails
    hydration_delay_s: float = 0.0                 # adverse: slow ledger read
    # Durable unconfirmed-entry / orphan gate (live_strategies columns) and the
    # live_fills receipts the real entry booker writes (real_reconcile replays).
    orphan_quarantined_at: Optional[datetime] = None
    orphan_recovery_suppressed: bool = False
    live_fills: list = field(default_factory=list)
    next_position_id: Optional[int] = None
    unexpected: list = field(default_factory=list)
    live_orders: dict = field(default_factory=dict)      # id → live_orders row
    native_source: Any = None                            # FakeNinjaTrader (NT feed)
    sim_account_name: Optional[str] = None               # sim_accounts.broker_account_name

    def row(self) -> _Row:
        cfg = instrument_config(self.instrument_id.split(".")[0])
        return _Row(
            id=self.seat_id, winner_id="00000000-0000-0000-0000-000000001901",
            strategy_type_id=self.strategy_type, instrument_id=self.instrument_id,
            role=self.role, execution_status="forward_testing", executor_revision="stable",
            authorization_revision=0, configuration_fingerprint="",
            parameters=dict(self.params), winner_name=f"parity-{self.seat_id}",
            sim_account_id=1901, tradovate_account_id="0",
            broker_account_name=self.broker_account_name,
            contract_size=self.contract_size, max_positions=None, daily_loss_limit=None,
            max_drawdown=None, session_start=self.session_start, session_end=self.session_end,
            trading_days=self.trading_days, current_position=self.current_position,
            daily_pnl=self.daily_pnl, total_pnl=self.total_pnl,
            last_signal_time=self.last_signal_time, last_trade_date=self.last_trade_date,
            point_value=cfg["point_value"], tick_value=cfg["tick_size"] * cfg["point_value"],
            strategy_name=self.strategy_type, orphan_quarantined_at=self.orphan_quarantined_at,
            orphan_recovery_suppressed=self.orphan_recovery_suppressed,
            entry_timing_mode=self.entry_timing_mode,
            follower_accounts=[], follower_firms=[], historical_pnl=0.0,
            has_real_prop_account=False,
        )


@dataclass
class LiveRecorder:
    orders: list = field(default_factory=list)          # _record_order calls
    reservations: list = field(default_factory=list)
    quarantine_claims: list = field(default_factory=list)
    evidence: list = field(default_factory=list)
    notifications: list = field(default_factory=list)
    rejections: list = field(default_factory=list)
    pages: list = field(default_factory=list)           # operator pages (real_reconcile)
    booked_receipts: list = field(default_factory=list) # _update_order_fill calls


def build_executor(monkeypatch, *, store: SeatStore, feed: FakeFeed, broker: FakeNinjaTrader,
                   recorder: LiveRecorder, real_reconcile: bool = False):
    """A StrategyExecutor wired to fakes at the I/O seams only."""
    import src.live.executor as ex_mod
    from src.crosstrade.trading import CrossTradeTrader
    from src.live.risk import RiskManager

    ex = ex_mod.StrategyExecutor.__new__(ex_mod.StrategyExecutor)
    ex.broker = "crosstrade"
    ex.md_feed = feed
    ex.ct_trader = CrossTradeTrader(broker)  # real webhook builder → fake client
    ex.risk = RiskManager()
    ex.strategies = []
    ex._strategy_modules = {}
    ex._strategy_names = {}
    ex._pending_orders = []
    ex._pending_next_bar_entries = {}
    ex._consecutive_failures = {}
    ex._failure_pause_until = {}
    ex._failure_recovery_until = {}
    ex._last_mismatch_alert_sent = {}   # StrategyExecutor.__init__ default
    ex._daily_rejections = {}
    ex._daily_rejection_date = None
    ex._suppressed_today = []
    ex._flatten_pending = set()
    ex._eval_pass_pending = set()
    ex._eval_pending_sim_accounts = set()
    ex._stale_tick_suspect_contracts = set()
    ex._sl_reject_tasks = set()
    ex._sl_overlap_tasks = set()
    ex._sl_overlap_flatten_pending = set()
    ex._copy_entry_reject_watchers = set()
    ex._async_sl_reject_watchers = set()
    ex.feature_router = None
    ex.concurrent_dispatch = True
    ex._dispatcher_registered = True
    ex._dispatcher_lease_ok_at = _time_mod.monotonic()

    # --- persistence / notification seams (recorded) ---------------------------
    def _record_order(strategy, signal, result, **kw):
        status = getattr(result, "status", None)
        # live_orders.id ↔ the webhook the fake broker just accepted (the NT
        # reconciler's matched_order_id link).
        broker_seq = broker.orders[-1].seq if (status in ("Sent", "Unknown") and broker.orders) else None
        recorder.orders.append({"strategy_id": strategy.id, "signal": dict(signal),
                                "status": status, "broker_seq": broker_seq, **kw})
        order_id = len(recorder.orders)
        # The live_orders row exactly as _record_order INSERTs it (created_at = NOW()).
        store.live_orders[order_id] = {
            "id": order_id, "live_strategy_id": strategy.id,
            "contract_symbol": strategy.live_instrument_id or strategy.instrument_id,
            "action": signal.get("action"), "quantity": strategy.live_quantity or int(strategy.contract_size),
            "effective_account": strategy.broker_account_name or None,
            "created_at": broker.clock.now.to_pydatetime(), "broker_seq": broker_seq, "status": status,
        }
        return order_id

    def _quarantine(strategy, instrument, _qty):
        # Production persists the gate row then stamps the runtime field.
        strategy.orphan_quarantined_at = feed_now(broker)
        recorder.quarantine_claims.append((strategy.id, instrument))
        return True

    def _unwind(strategy, acquired_at, reason):
        strategy.orphan_quarantined_at = None
        return True  # production: True on a confirmed release (#2181 F4 reads it)

    def _clear_orphan_state(strategy):
        strategy.orphan_quarantined_at = None

    async def _noop_async(*a, **k):
        return None

    ex._record_order = _record_order
    ex._reserve_entry_dispatch = lambda strategy, **kw: recorder.reservations.append(kw) or True
    ex._quarantine_unconfirmed_entry = _quarantine
    ex._unwind_unconfirmed_entry_quarantine = _unwind
    ex._clear_orphan_state = _clear_orphan_state

    async def _clear_orphan_state_offloaded(strategy, **kw):
        # Same in-memory gate model as _clear_orphan_state (the DB write is the seam).
        ctx = kw.get("ctx")
        if ctx is not None:
            ctx["clear_attempted"] = True
        strategy.orphan_quarantined_at = None
        return True

    ex._clear_orphan_state_offloaded = _clear_orphan_state_offloaded
    # #2177: the unclassified-reject containment waits a 20 s WALL-CLOCK window
    # for a native fill before its broker read. Replay time does not advance
    # the monotonic clock, and the declared broker model resolves a rejection
    # at once (no fill), so the window runs as zero here: the containment
    # reads the fake broker immediately and concludes as it would after 20 s.
    monkeypatch.setattr(ex_mod, "_SL_OVERLAP_FILL_WAIT_S", 0.0)

    def _root_fill_since(account, base_symbol, action, since_ts):
        # nt_executions seam: the fake broker's native entry executions.
        side = 1 if action == "Buy" else -1
        root = ex_mod.instrument_root(base_symbol)
        for nf in sorted(broker.native_fills.values(), key=lambda f: f["nt_time"]):
            if (nf["side"] == side and str(nf["account"]).lower() == str(account).lower()
                    and ex_mod.instrument_root(str(nf["instrument"])) == root
                    and nf["nt_time"] >= since_ts):
                return float(nf["price"])
        return 0.0

    ex._lookup_broker_fill_price_since_root = _root_fill_since
    ex._shadow_execution_ledger = lambda: (_ for _ in ()).throw(RuntimeError("ledger is DB-backed"))
    ex._schedule_candidate_evidence_write = lambda ev: recorder.evidence.append(ev)
    ex._save_strategy_state = lambda s: store_save(store, s)
    ex._record_rejection_event = lambda **kw: recorder.rejections.append(kw)
    ex._record_news_suppression = lambda **kw: None
    ex._notify_trade = lambda *a, **k: _noop_async()
    ex._notify_rejection_alert = _noop_async
    ex._fast_poll_after_send = _noop_async
    ex._watch_async_sl_reject = _noop_async
    ex._watch_async_copy_entry_reject = _noop_async
    ex._sl_overlap_flatten_after_fill = _noop_async
    ex._spawn_copy_follower_watchers = lambda *a, **k: None
    ex._accumulate_risk_block_events = lambda reasons: None
    ex._maybe_record_blowout_event = _noop_async
    ex._notify_exit_attribution_collision = _noop_async
    # #1901 part C frozen-contract persistence is an append-only DB write; not under test.
    ex._schedule_execution_contract_recording = lambda: None
    # Best-effort post-close side effects of _close_position (DB/alert paths).
    ex._stamp_position_close_reason = lambda *a, **k: None
    ex._schedule_post_close_follower_check = lambda *a, **k: None
    ex._mark_position_suspect = lambda *a, **k: None

    @contextlib.contextmanager
    def _ledger_session():
        yield FakeDB(store)

    ex._last_exit_session_factory = _ledger_session
    if real_reconcile:
        _install_real_reconcile_seams(ex, store=store, broker=broker, recorder=recorder)
    return ex


def _install_real_reconcile_seams(ex, *, store: SeatStore, broker: FakeNinjaTrader, recorder: LiveRecorder):
    """Run the REAL fill reconciler, entry booker, quarantine and reconcile code.

    Production decision logic is used unmodified: ``_quarantine_unconfirmed_entry``
    (pre-send claim), ``_check_fills_crosstrade`` (pending resolution, 60 s
    timeout, entry-only recovery, re-quarantine), ``_resolve_entry_fill_price``,
    ``_lookup_broker_fill_time``, ``_preflight_ct_entry_booking``,
    ``_pending_entry_open_position_match``, ``_create_position``,
    ``_clear_orphan_state``, ``_quarantine_orphan`` and ``_reconcile_positions``.
    Their SQL is answered by ``FakeDB`` from the durable ``SeatStore``.

    ``_lookup_bound_entry_fills`` (native identity: account, contract, side,
    quantity, strategy and the 120 s order/fill window) runs for real too:
    ``FakeDB`` serves its nt_executions ⋈ live_orders, live_positions,
    nt_executions-cluster and nt_order_events reads from the fake broker's
    native fills and the recorded live_orders rows.

    Faked only at the NT-feed / broker seams:
      * ``_release_native_rejected_entry`` — #2113 native-rejection proof from
        nt_order_events; the fake broker never natively rejects, so False.
      * ``_update_order_fill`` / ``_record_fill`` — receipt writers (recorded;
        ``live_fills`` rows feed the real preflight on later passes).
      * ``_try_save_bracket_order_ids`` — CrossTrade REST /orders; stamps the
        bracket leg ids the NT broker created.
      * operator pages — recorded in ``recorder.pages``.
      * ``_update_position_prices`` — unrealized-P&L mark writer (observation).
    """
    store.native_source = broker
    for name in ("_quarantine_unconfirmed_entry", "_clear_orphan_state"):
        ex.__dict__.pop(name, None)  # the real methods

    def _unwind(strategy, acquired_at, reason):
        strategy.orphan_quarantined_at = None
        store.orphan_quarantined_at = None
        return True  # production: True on a confirmed release (#2181 F4 reads it)

    ex._unwind_unconfirmed_entry_quarantine = _unwind

    async def _no_native_rejection(pending):
        return False

    def _update_order_fill(order_db_id, fill_price, quantity, fill_timestamp=""):
        recorder.booked_receipts.append({"order_db_id": order_db_id, "price": fill_price,
                                         "quantity": quantity, "at": fill_timestamp})

    def _record_fill(order_db_id, price, quantity, fill_timestamp=None, **kw):
        store.live_fills.append({"live_order_id": int(order_db_id), "quantity": int(quantity),
                                 "price": float(price),
                                 "filled_at": datetime.fromisoformat(fill_timestamp)})
        return True

    async def _save_bracket_ids(strategy, account_name):
        pos = broker.position
        rows = [p for p in store.positions.values() if p.live_strategy_id == strategy.id and p.closed_at is None]
        if pos is not None and len(rows) == 1:
            seq = pos.order.seq
            rows[0].stop_order_id = f"SL-{seq}" if pos.stop is not None else None
            rows[0].take_profit_order_id = f"TP-{seq}" if pos.target is not None else None

    def _page(kind):
        async def _rec(*a, **k):
            recorder.pages.append({"kind": kind, "args": a, "kw": k})
        return _rec

    ex._release_native_rejected_entry = _no_native_rejection
    ex._update_order_fill = _update_order_fill
    ex._record_fill = _record_fill
    ex._try_save_bracket_order_ids = _save_bracket_ids
    ex._notify_reconcile_mismatch = _page("reconcile_mismatch")
    ex._notify_flatten_deadline_missed = _page("flatten_deadline_missed")
    ex._notify_suspect_fill_booked = _page("suspect_fill")
    ex._schedule_ambiguous_reconcile_positions_page = (
        lambda *a, **k: recorder.pages.append({"kind": "ambiguous_positions", "args": a}))
    ex._last_mismatch_alert_sent = {}
    ex._post_session_flatten_failures = {}

    async def _no_marks():
        # Mark-to-market writer at the end of the fill pass (live_positions
        # current_price / unrealized_pnl). Observation only for these seats
        # (no DLL); the default replay does not run it either.
        return None

    ex._update_position_prices = _no_marks


def feed_now(broker: FakeNinjaTrader) -> datetime:
    return broker.clock.now.to_pydatetime()


def store_save(store: SeatStore, s) -> None:
    store.current_position = s.current_position
    store.daily_pnl = s.daily_pnl
    store.total_pnl = s.total_pnl
    store.last_signal_time = s.last_signal_time
    store.last_trade_date = s.last_trade_date


async def load_seat(ex, monkeypatch, store: SeatStore, *, real_reconcile: bool = False) -> Any:
    import src.live.executor as ex_mod

    fake_db = FakeDB(store)

    @contextlib.contextmanager
    def _get_db():
        yield fake_db

    monkeypatch.setattr(ex_mod, "get_db", _get_db)
    if real_reconcile:
        monkeypatch.setattr(ex_mod, "get_db_bounded", lambda **_timeouts: _get_db())
    await ex.load_strategies()
    assert len(ex.strategies) == 1, "load_strategies did not load the parity seat"
    return ex.strategies[0]


# ---------------------------------------------------------------------------
# One production-ordered tick
# ---------------------------------------------------------------------------


@dataclass
class TickOutcome:
    blocked: Optional[str] = None
    signal: Optional[dict] = None
    flatten: bool = False


async def live_tick(ex, strategy, now_utc: datetime, reconcile: Optional[Callable] = None) -> TickOutcome:
    """The per-tick section of ``StrategyExecutor.run`` in production order.

    run(): ``_check_fills`` (the replay's fill pass, before this) → session-
    flatten snapshot → periodic ``_reconcile_positions`` (``reconcile``, real
    reconciler replays only) → second snapshot of NEW candidates →
    ``_process_pending_next_bar_entries`` → per-strategy gates → dispatch.
    """
    from zoneinfo import ZoneInfo as _ZI

    out = TickOutcome()
    preclose = ex._snapshot_session_flatten_candidates()
    if reconcile is not None:
        await reconcile()
    later = ex._snapshot_session_flatten_candidates() - preclose
    if strategy.id in preclose or strategy.id in later:
        out.flatten = True
    # run()'s FL-10 post-session sweep (end of the tick in production; the same
    # predicate and CME exit-market guard). #2178: in faithful mode this is the
    # forced-exit session, so a held position outside the entry window is kept.
    if ex._post_session_sweep_due(strategy) and ex._is_cme_market_open(
        instrument=strategy.live_instrument_id or strategy.instrument_id,
    ):
        out.flatten = True
    await ex._process_pending_next_bar_entries()
    now_et = now_utc.astimezone(_ZI("America/New_York"))
    if strategy.session and not strategy.session.can_enter(now_et):
        out.blocked = "session"
        return out
    if strategy.id in ex._eval_pass_pending or strategy.sim_account_id in ex._eval_pending_sim_accounts:
        out.blocked = "eval_settlement_pending"
        return out
    if strategy.orphan_quarantined_at is not None:
        out.blocked = "orphan_quarantined"
        return out
    if ex._daily_loss_latch_blocks_entry(strategy, "signal"):
        out.blocked = "daily_loss_latched"
        return out
    if ex._dll_mark_stale_blocks_entry(strategy, "signal"):
        out.blocked = "dll_mark_stale"
        return out
    ok, reason = ex.risk.can_trade(
        strategy_id=strategy.id,
        current_position=strategy.current_position,
        daily_pnl=strategy.daily_pnl + strategy.unrealized_pnl,
        total_pnl=strategy.total_pnl,
        max_positions=strategy.max_positions,
        daily_loss_limit=strategy.daily_loss_limit,
        max_drawdown=strategy.max_drawdown,
        historical_pnl=strategy.historical_pnl,
        has_real_account=False,
    )
    if not ok:
        out.blocked = f"risk:{reason}"
        return out
    wall = _time_mod.time()
    if wall < ex._failure_pause_until.get(strategy.id, 0) or wall < ex._failure_recovery_until.get(strategy.id, 0):
        out.blocked = "failure_pause"
        return out
    live_block = ex._live_only_entry_block(
        strategy, now_utc=now_utc.replace(tzinfo=None), now_et=now_et,
    )
    if live_block:
        out.blocked = live_block
        return out
    trade_signal = await ex.generate_signal(strategy)
    if not trade_signal:
        return out
    if ex._stale_tick_entry_block(strategy) == "stale_tick_suspect":
        out.blocked = "stale_tick_suspect"
        return out
    out.signal = dict(trade_signal)
    await ex._dispatch_collected([(strategy, trade_signal)])
    return out


# ---------------------------------------------------------------------------
# Replay driver
# ---------------------------------------------------------------------------


@dataclass
class ParityTrade:
    entry_bar: pd.Timestamp
    side: str
    exit_bar: Optional[pd.Timestamp]
    exit_reason: Optional[str]
    entry_price: float
    exit_price: Optional[float]
    sl_price: Optional[float] = None
    tp_price: Optional[float] = None
    quantity: Optional[int] = None
    contract: Optional[str] = None
    order_type: Optional[str] = None
    timing: Optional[str] = None
    signal_bar: Optional[pd.Timestamp] = None
    limit_price: Optional[float] = None       # entry limit price the webhook carried
    sl_order_type: Optional[str] = None       # NT leg type of stop_loss=… (stop)
    tp_order_type: Optional[str] = None       # NT leg type of take_profit=… (limit)
    technical: Optional[str] = None           # technical fault attached to this trip


@dataclass
class ReplayResult:
    trades: list[ParityTrade]
    orders: list[BrokerOrder]
    ticks: list[tuple[pd.Timestamp, TickOutcome]]
    broker_events: list[dict]
    recorder: LiveRecorder
    executor: Any
    strategy: Any
    technical: list = field(default_factory=list)   # technical faults (never strategy trades)
    holds: list = field(default_factory=list)       # (label, seat held by quarantine) per tick


class LiveReplay:
    """Steps a live executor bar-by-bar against a fixture frame."""

    def __init__(self, monkeypatch, *, df_1m: pd.DataFrame, store: SeatStore, settings_env: Optional[dict] = None,
                 real_reconcile: bool = False):
        import src.live.executor as ex_mod  # noqa: F401  (import after conftest stub)

        self.mp = monkeypatch
        self.df = df_1m
        self.store = store
        self.clock = ReplayClock(df_1m.index[0])
        install_clock(monkeypatch, self.clock)
        _configure_settings(monkeypatch, settings_env or {})
        sym = store.instrument_id.split(".")[0]
        self.feed = FakeFeed({store.instrument_id: df_1m})
        self.recorder = LiveRecorder()
        self.trades: list[ParityTrade] = []
        self.ticks: list[tuple[pd.Timestamp, TickOutcome]] = []
        self.broker: Optional[FakeNinjaTrader] = None
        self.ex = None
        self.strategy = None
        self._sym = sym
        self._open: Optional[ParityTrade] = None
        self._signal_by_seq: dict[int, Any] = {}
        # real_reconcile: entries are booked by the REAL _check_fills_crosstrade
        # (and _reconcile_positions runs on its 300 s cadence) instead of _book.
        self.real_reconcile = real_reconcile
        self.technical: list[dict] = []
        self._last_reconcile: Optional[pd.Timestamp] = None
        self.holds: list[tuple[pd.Timestamp, bool]] = []

    async def start(self, at_label: pd.Timestamp) -> None:
        """(Re)start an executor process with bars visible through ``at_label``."""
        self.feed.visible_through = at_label
        self.clock.set(at_label + DECISION_LAG)
        if self.broker is None:
            live_tick_size = None
            self.broker = FakeNinjaTrader(tick_size=1.0, fill_model=declared_fill_model(self._sym), clock=self.clock)
        self.ex = build_executor(self.mp, store=self.store, feed=self.feed, broker=self.broker, recorder=self.recorder,
                                 real_reconcile=self.real_reconcile)
        self.strategy = await load_seat(self.ex, self.mp, self.store, real_reconcile=self.real_reconcile)
        self.broker.tick = float(self.strategy.tick_size)
        if self.broker.position is not None:
            # Restart with a broker position: production restores current_position
            # from the DB row; the fill reconciler owns the open ledger row.
            assert self.strategy.current_position != 0

    async def restart(self) -> None:
        """Process restart at the current decision instant (no in-flight order).

        A fresh StrategyExecutor runs the production startup path the replay can
        model: ``load_strategies`` (DB row incl. #2173 exit hydration) followed by
        ``_warmup_position_state``. The broker (and any open position with its
        resting brackets) and the market-data feed survive, as they do in prod.
        """
        # Without the real reconciler the replay cannot represent an unresolved
        # entry across a restart (its quarantine would be a harness stub).
        assert self.real_reconcile or not self.ex._pending_orders, \
            "restart with an unresolved entry is modeled only with real_reconcile=True"
        if self.ex._pending_orders:
            # Production keeps _pending_orders in memory only; a restart loses
            # them. The durable unconfirmed-entry gate is what survives.
            seqs = [self.recorder.orders[p["order_db_id"] - 1].get("broker_seq") for p in self.ex._pending_orders]
            sent = [o.sent_at.floor("min") for o in self.broker.orders if o.seq in seqs]
            self.technical.append({"kind": "restart_with_unresolved_entry", "at": self.clock.now,
                                   "decision_entry_bar": min(sent) if sent else None,
                                   "pending": [p.get("order_db_id") for p in self.ex._pending_orders]})
        self.ex = build_executor(self.mp, store=self.store, feed=self.feed, broker=self.broker,
                                 recorder=self.recorder, real_reconcile=self.real_reconcile)
        self.strategy = await load_seat(self.ex, self.mp, self.store, real_reconcile=self.real_reconcile)
        await self.ex._warmup_position_state()
        self.restarts = getattr(self, "restarts", 0) + 1

    async def step(self, label: pd.Timestamp) -> TickOutcome:
        bar = self.df.loc[label]
        if self.real_reconcile:
            await self._step_fills_real(label, bar)
        else:
            for fill in self.broker.process_bar(label, bar):
                await self._book(fill, label)
        self.feed.visible_through = label
        if label in getattr(self, "restart_after_fills", ()):
            # Restart between the bar's fills being booked and its close decision.
            self.clock.set(label + DECISION_LAG)
            await self.restart()
        self.clock.set(label + DECISION_LAG)
        self.ex._dispatcher_lease_ok_at = _time_mod.monotonic()
        outcome = await live_tick(self.ex, self.strategy, self.clock.aware(),
                                  reconcile=self._maybe_reconcile if self.real_reconcile else None)
        if self.ex._sl_reject_tasks:
            # #2177: background SL-reject containment (prod: runs between 1 s
            # ticks) concludes before the next bar, as it would within its window.
            await asyncio.gather(*list(self.ex._sl_reject_tasks), return_exceptions=True)
        if (
            outcome.flatten
            and self.broker.position is not None
            and not any(o.command == "flatten" for o in self.broker.pending)
        ):
            # Production flattens via _flatten_session_snapshot → closeposition.
            # The fake broker models it as a market close at the next bar open.
            await self.ex.ct_trader.place_order(
                account_name=self.strategy.broker_account_name,
                instrument_id=self.strategy.live_instrument_id or self.strategy.instrument_id,
                action="Sell" if self.broker.position.side > 0 else "Buy",
                quantity=self.broker.position.qty,
            )
            self.broker.orders[-1].command = "flatten"
            self.broker.pending[-1].command = "flatten"
        if outcome.signal is not None:
            self._last_signal_bar = pd.Timestamp(outcome.signal.get("_bar_time"))
        self.ticks.append((label, outcome))
        self.holds.append((label, self.strategy.orphan_quarantined_at is not None))
        return outcome

    async def _step_fills_real(self, label: pd.Timestamp, bar) -> None:
        """Broker fills for one bar with the REAL reconciler booking entries.

        Order: orders working at the open fill (entries are NOT booked here) →
        the executor's fill-check pass (run(): ``_check_fills`` precedes the
        strategy loop) → the 300 s ``_reconcile_positions`` backstop when due →
        resting bracket legs. Exits that leave the broker FLAT are booked through
        the real ``_close_position`` exactly as in the default replay; a broker
        transition that is not flat (OCO over-fill) is left to the real code.
        """
        self.clock.set(label + pd.Timedelta(seconds=2))
        for fill in self.broker.process_entries(label, bar):
            if fill["kind"] != "entry":
                await self._book(fill, label)
        self.clock.set(label + pd.Timedelta(seconds=4))
        await self._real_fill_pass(label)
        for fill in self.broker.process_brackets(label, bar):
            if fill["kind"] == "reversal":
                # Not flat: the real reconciler owns what happens next. The trip
                # it hit is the affected trade of this fault.
                if self._open is not None:
                    self._open.technical = "oco_over_fill"
                continue
            await self._book(fill, label)

    async def _real_fill_pass(self, label: pd.Timestamp) -> None:
        s, st = self.strategy, self.store
        pos = self.broker.position
        st.next_position_id = 10_000 + pos.order.seq if pos is not None else None
        await self.ex._check_fills_crosstrade()
        if s.current_position != 0 and self._open is None:
            rows = [p for p in st.positions.values() if p.live_strategy_id == s.id and p.closed_at is None]
            assert len(rows) == 1, f"real booker left {len(rows)} open ledger rows"
            row = rows[0]
            seq = row.id - 10_000
            order = next(o for o in self.broker.orders if o.seq == seq)
            nf = self.broker.native_fills[seq]
            st.executions.append({"account": s.broker_account_name, "order_id": f"E-{seq}",
                                  "matched_position_id": row.id, "matched_order_id": seq,
                                  "nt_time": nf["nt_time"]})
            sig = next((o for o in self.recorder.orders if o.get("broker_seq") == seq), {})
            bpos = self.broker.position if (pos is not None and pos.order.seq == seq) else None
            late = order.fill_after is not None
            self._open = ParityTrade(
                entry_bar=nf["bar"], side="Long" if row.quantity > 0 else "Short",
                exit_bar=None, exit_reason=None, entry_price=float(row.avg_entry_price), exit_price=None,
                sl_price=bpos.stop if bpos else None, tp_price=bpos.target if bpos else None,
                quantity=abs(int(row.quantity)), contract=order.instrument, order_type=order.order_type,
                timing=sig.get("entry_timing_mode"),
                signal_bar=pd.Timestamp(sig["signal"]["_bar_time"]) if sig.get("signal", {}).get("_bar_time") else None,
                limit_price=order.limit_price,
                sl_order_type=NT_BRACKET_LEG_TYPES["stop_loss"] if order.sl_ticks else None,
                tp_order_type=NT_BRACKET_LEG_TYPES["take_profit"] if order.tp_ticks else None,
                technical="late_ack" if late else None,
            )
            if late:
                self.technical.append({"kind": "late_ack_booked", "at": label, "seq": seq,
                                       "decision_entry_bar": order.sent_at.floor("min"), "entry_bar": nf["bar"]})
        # run() sleeps between passes, so tasks the pass scheduled (pages via
        # asyncio.ensure_future) execute before the next one.
        for _ in range(3):
            await asyncio.sleep(0)

    async def _maybe_reconcile(self) -> None:
        """run()'s 300 s ``_reconcile_positions``: AFTER the first session-flatten
        snapshot, BEFORE the second one (live_tick calls this in that slot)."""
        label = self.clock.now.floor("min") - pd.Timedelta(minutes=1)
        if not self.ex._periodic_reconcile_session_open():
            return
        if self._last_reconcile is None or label - self._last_reconcile >= pd.Timedelta(minutes=5):
            self._last_reconcile = label
            await self.ex._reconcile_positions()
            for _ in range(3):
                await asyncio.sleep(0)

    async def _book(self, fill: dict, label: pd.Timestamp) -> None:
        s = self.strategy
        if fill["kind"] == "exit" and self.real_reconcile and (s.current_position == 0 or self._open is None):
            # The broker closed exposure the executor never booked (an unresolved
            # or orphaned entry): technical, never a strategy trade.
            self.technical.append({"kind": "unbooked_broker_exit", "at": label, "seq": fill["seq"],
                                   "reason": fill["reason"], "price": fill["price"]})
            return
        if fill["kind"] == "entry":
            order = next(o for o in self.broker.orders if o.seq == fill["seq"])
            sig = self.recorder.orders[-1] if self.recorder.orders else {}
            s.current_position = fill["side"] * fill["qty"]
            s._last_signal_time_parity = label
            # The reconciler books the fill and releases the unconfirmed-entry gate.
            self.ex._pending_orders = [p for p in self.ex._pending_orders if p.get("strategy") is not s]
            s.orphan_quarantined_at = None
            seq = fill["seq"]
            pid = 10_000 + seq
            self.store.positions[pid] = _Row(
                id=pid, live_strategy_id=s.id, quantity=fill["side"] * fill["qty"],
                avg_entry_price=fill["price"], opened_at=label.to_pydatetime() + timedelta(seconds=1),
                closed_at=None, entry_v0_mark=None,
                stop_order_id=f"SL-{seq}" if order.sl_ticks else None,
                take_profit_order_id=f"TP-{seq}" if order.tp_ticks else None,
            )
            # NT feed + reconciler: the entry execution, linked to the position and
            # to its dispatched live_orders row (matched_order_id).
            self.store.executions.append({
                "account": s.broker_account_name, "order_id": f"E-{seq}", "matched_position_id": pid,
                "matched_order_id": seq, "nt_time": label.to_pydatetime() + timedelta(seconds=1)})
            self._open = ParityTrade(
                entry_bar=label, side="Long" if fill["side"] > 0 else "Short",
                exit_bar=None, exit_reason=None, entry_price=fill["price"], exit_price=None,
                sl_price=fill["stop"], tp_price=fill["target"],
                quantity=fill["qty"], contract=order.instrument, order_type=order.order_type,
                timing=sig.get("entry_timing_mode"),
                signal_bar=getattr(self, "_last_signal_bar", None),
                limit_price=order.limit_price,
                sl_order_type=NT_BRACKET_LEG_TYPES["stop_loss"] if order.sl_ticks else None,
                tp_order_type=NT_BRACKET_LEG_TYPES["take_profit"] if order.tp_ticks else None,
            )
            if order.tp_ticks is None and order.sl_ticks is None and s.id in self.ex._sl_overlap_flatten_pending:
                # #1854: the signal bar already traded through the SL distance, so the
                # entry went out WITHOUT bracket legs and _sl_overlap_flatten_after_fill
                # market-flattens on fill. Modeled as an immediate close at the fill.
                self.ex._sl_overlap_flatten_pending.discard(s.id)
                self.broker.position = None
                self.broker.events.append({"kind": "sl_overlap_flatten", "at": label, "seq": order.seq})
                store_save(self.store, s)
                await self._book({"kind": "exit", "bar": label, "price": fill["price"],
                            "reason": "SL_OVERLAP_FLATTEN", "side": fill["side"], "qty": fill["qty"],
                            "seq": order.seq}, label)
                return
        else:
            # NT feed: the exit execution (mid-bar). Bracket legs carry the
            # position's recorded stop/target order id; a verified flatten /
            # overlap flatten is a separate order with no durable link.
            seq = fill["seq"]
            pid = 10_000 + seq
            fill_at = (label + pd.Timedelta(seconds=30)).to_pydatetime()
            exit_oid = {"SL": f"SL-{seq}", "TP": f"TP-{seq}"}.get(fill["reason"], f"FLAT-{seq}")
            self.store.executions.append({"account": s.broker_account_name, "order_id": exit_oid,
                                          "matched_position_id": None, "nt_time": fill_at})
            # Booking lands just after the bar boundary (the Sol #2176 r1 shape).
            self.store.booking_time = self.clock.aware().replace(tzinfo=None) + timedelta(seconds=59)
            # The REAL close path: durable ledger close + #2173 exit attestation.
            # Only the DB-bound broker price heuristic is stubbed (the replay's
            # fill price is the declared-model price).
            self.ex._resolve_exit_fill_price = lambda *a, **k: (float(fill["price"]), "broker")
            kind = "bracket" if fill["reason"] in ("SL", "TP") else "flatten"
            assert self.ex._close_position(s, float(fill["price"]), kind), "real _close_position refused"
            entry = self.ex._exit_attestations().get(int(s.id))
            task = entry[2] if entry else None
            if task is not None:
                await task  # prod: resolves within the 1s tick loop; generate_signal defers meanwhile
            if fill["reason"] == "FLATTEN":
                s._last_entry_bar_time = None  # run(): "V4.1.12: Reset dedup on flatten"
            self._open.exit_bar = label
            self._open.exit_reason = fill["reason"]
            self._open.exit_price = fill["price"]
            self.trades.append(self._open)
            self._open = None
        store_save(self.store, s)

    async def run(self, start_label: pd.Timestamp, end_label: Optional[pd.Timestamp] = None,
                  on_step: Optional[Callable] = None) -> ReplayResult:
        if self.ex is None:
            await self.start(start_label)
        labels = self.df.index[(self.df.index > start_label)]
        if end_label is not None:
            labels = labels[labels <= end_label]
        for label in labels:
            if on_step is not None:
                await on_step(self, label)
            await self.step(label)
        return self.result()

    def result(self) -> ReplayResult:
        trades = list(self.trades)
        if self._open is not None:
            trades.append(dataclasses.replace(self._open, exit_reason="OPEN"))
        technical = list(self.technical)
        # Broker-side technical faults (over-fills) and entries still unresolved
        # at the end of the replay — never strategy trades.
        for ev in self.broker.events:
            if ev["kind"] == "oco_double_fill":
                technical.append({"kind": "oco_over_fill", "at": ev["at"], "seq": ev["seq"], "mode": ev["mode"]})
        for p in getattr(self.ex, "_pending_orders", []) if self.real_reconcile else []:
            rec = self.recorder.orders[p["order_db_id"] - 1] if p.get("order_db_id") else {}
            order = next((o for o in self.broker.orders if o.seq == rec.get("broker_seq")), None)
            technical.append({"kind": "unresolved_entry", "at": pd.Timestamp(p["placed_at"]),
                              "decision_entry_bar": order.sent_at.floor("min") if order else None,
                              "order_db_id": p.get("order_db_id")})
        return ReplayResult(trades, list(self.broker.orders), list(self.ticks),
                            list(self.broker.events), self.recorder, self.ex, self.strategy,
                            technical=technical, holds=list(self.holds))


def _configure_settings(monkeypatch, env: dict) -> None:
    from src.config import get_settings

    base = {
        "RALPH_LIVE_BACKTEST_FAITHFUL": "true",   # production value (ralph-live .env)
        "RALPH_CROSSTRADE_ORDER_FORMAT": "atomic",
        "RALPH_TELEGRAM_MODE": "off",
    }
    base.update(env)
    for k, v in base.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------


def backtest_trades(trades_df: pd.DataFrame, *, tick_size: float) -> list[ParityTrade]:
    out = []
    if trades_df is None or len(trades_df) == 0:
        return out

    def r(x):
        return round(round(float(x) / tick_size) * tick_size, 6)

    for _, row in trades_df.iterrows():
        out.append(ParityTrade(
            entry_bar=pd.Timestamp(row["EntryTime"]).tz_localize(None) if pd.Timestamp(row["EntryTime"]).tzinfo else pd.Timestamp(row["EntryTime"]),
            side=row["Direction"],
            exit_bar=pd.Timestamp(row["ExitTime"]).tz_localize(None) if pd.Timestamp(row["ExitTime"]).tzinfo else pd.Timestamp(row["ExitTime"]),
            exit_reason=row["ExitReason"],
            entry_price=r(row["EntryPrice"]),
            exit_price=r(row["ExitPrice"]),
        ))
    return out


def expected_brackets(bt: ParityTrade, *, tp_ticks: int, sl_ticks: int, tick_size: float) -> tuple[float, float]:
    sgn = 1 if bt.side == "Long" else -1
    def r(x):
        return round(round(x / tick_size) * tick_size, 6)
    return r(bt.entry_price - sgn * sl_ticks * tick_size), r(bt.entry_price + sgn * tp_ticks * tick_size)


def diff_trades(bt: list[ParityTrade], live: list[ParityTrade], *, tp_ticks: int, sl_ticks: int,
                bt_tick_size: float, expected_qty: int, expected_contract_prefix: str,
                order_mechanics: dict, expected_timing: str = "signal_close") -> list[str]:
    """Structural diff. Empty list ⇔ live reproduced the backtest's trades.

    ``order_mechanics`` is ``declared_order_mechanics(fill_model)``: the entry /
    stop / target order types the backtest's declared fill model assumes. Live
    order types are what the real webhook builder emitted (``order_type``) and
    what NinjaTrader makes of the bracket fields; a live limit entry also
    reports its limit price, so a non-marketable limit is visible as such.
    """
    diffs: list[str] = []
    bt_by_entry = {t.entry_bar: t for t in bt}
    live_by_entry = {t.entry_bar: t for t in live}
    for k in sorted(set(bt_by_entry) - set(live_by_entry)):
        diffs.append(f"MISSING_LIVE entry_bar={k} side={bt_by_entry[k].side} (backtest exit {bt_by_entry[k].exit_reason}@{bt_by_entry[k].exit_bar})")
    for k in sorted(set(live_by_entry) - set(bt_by_entry)):
        t = live_by_entry[k]
        diffs.append(f"EXTRA_LIVE entry_bar={k} side={t.side} signal_bar={t.signal_bar} exit={t.exit_reason}@{t.exit_bar}")
    for k in sorted(set(bt_by_entry) & set(live_by_entry)):
        b, l = bt_by_entry[k], live_by_entry[k]
        sl_px, tp_px = expected_brackets(b, tp_ticks=tp_ticks, sl_ticks=sl_ticks, tick_size=bt_tick_size)
        checks = [
            ("side", b.side, l.side),
            ("entry_price", b.entry_price, l.entry_price),
            ("sl_price", sl_px, l.sl_price),
            ("tp_price", tp_px, l.tp_price),
            # The backtester's forced 16:59 ET exit and the live session flatten are
            # the same decision; anything else must match by name.
            ("exit_reason", b.exit_reason,
             "SESSION_CLOSE" if (l.exit_reason == "FLATTEN" and b.exit_reason == "SESSION_CLOSE") else l.exit_reason),
            ("exit_bar", b.exit_bar, l.exit_bar),
            ("exit_price", b.exit_price, l.exit_price),
            ("quantity", expected_qty, l.quantity),
            ("order_type", order_mechanics["entry"], l.order_type),
            ("limit_price", None, l.limit_price) if order_mechanics["entry"] == "market"
            else ("limit_price", l.limit_price, l.limit_price),
            ("sl_order_type", order_mechanics["stop"], l.sl_order_type),
            ("tp_order_type", order_mechanics["target"], l.tp_order_type),
            ("timing", expected_timing, l.timing),
        ]
        if b.exit_reason == "DATA_END" and l.exit_reason == "OPEN":
            # The fixture ended with the position open on both sides; the
            # backtester's synthetic DATA_END mark is not a trading decision.
            checks = [c for c in checks if c[0] not in ("exit_reason", "exit_bar", "exit_price")]
        for name, want, got in checks:
            if isinstance(want, float) and isinstance(got, float):
                same = math.isclose(want, got, abs_tol=1e-9)
            else:
                same = want == got
            if not same:
                diffs.append(f"MISMATCH entry_bar={k} {name}: backtest={want!r} live={got!r}")
        if not str(l.contract or "").startswith(expected_contract_prefix + " "):
            diffs.append(f"MISMATCH entry_bar={k} contract: expected {expected_contract_prefix} <MM-YY> live={l.contract!r}")
    return diffs


# ---------------------------------------------------------------------------
# Technical-fault attribution (#1901 principle)
# ---------------------------------------------------------------------------

def _diff_entry_bar(d: str) -> Optional[pd.Timestamp]:
    if "entry_bar=" not in d:
        return None
    return pd.Timestamp(" ".join(d.split("entry_bar=")[1].split(" ")[:2]))


# Order mechanics are compared on every trade and are NEVER excused by a fault.
MECHANICS_FIELDS = {"order_type", "limit_price", "sl_order_type", "tp_order_type",
                    "entry_price", "sl_price", "tp_price"}


def containment_intervals(result: "ReplayResult") -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """OBSERVED holds: from the first tick production had the seat quarantined
    (``orphan_quarantined_at`` set by the real unconfirmed-entry / orphan gate)
    to the first tick it was released, or the end of the replay.

    Every healthy entry is held between its webhook and its booked fill; such a
    hold is released by booking an untagged live trade and never qualifies. A
    hold qualifies only when a recorded technical fault happened at or before
    its end and it was not released by an ordinary booking."""
    faults = [pd.Timestamp(ev.get("decision_entry_bar") or ev["at"]).floor("min") for ev in result.technical]
    spans, start, prev = [], None, None
    for lbl, held in result.holds:
        if held and start is None:
            start = lbl
        if not held and start is not None:
            spans.append((start, lbl))
            start = None
        prev = lbl
    if start is not None:
        spans.append((start, prev))
    healthy_release = {t.entry_bar for t in result.trades if not t.technical}
    return [(a, b) for a, b in spans if b not in healthy_release and any(f <= b for f in faults)]


def split_diffs(diffs: list[str], result: "ReplayResult") -> tuple[list[str], list[str]]:
    """(strategy_diffs, technical_diffs).

    A diff is technical only when it belongs to the AFFECTED trade:
      * MISSING_LIVE for a backtest entry inside an observed containment hold
        (the seat could not trade because production held it);
      * EXTRA_LIVE / non-mechanics MISMATCH of a live trip the harness tagged
        with a technical fault (late-acknowledged or over-filled trip).
    Mechanics differences (order type, limit price, bracket leg types, entry /
    bracket prices) and anything outside a hold stay strategy diffs.
    """
    holds = containment_intervals(result)
    tagged = {t.entry_bar for t in result.trades if t.technical}
    strategy, technical = [], []
    for d in diffs:
        bar = _diff_entry_bar(d)
        kind = d.split(" ")[0]
        field_name = d.split(" ")[3].rstrip(":") if kind == "MISMATCH" else None
        if kind == "MISSING_LIVE":
            hit = bar is not None and any(a <= bar <= b for a, b in holds)
        elif kind == "EXTRA_LIVE":
            hit = bar in tagged
        else:
            hit = bar in tagged and field_name not in MECHANICS_FIELDS
        (technical if hit else strategy).append(d)
    return strategy, technical
