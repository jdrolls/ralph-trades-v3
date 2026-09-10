"""V4.1.41 / issue #252 (alert_dedup PR-B): tests for the four sub-items
that landed after PR #251 (PR-A).

  * H3 — bar-export-short rollup: per-tick buffer + single Telegram flush
         + 60-min dedup on the combined-list signature
  * M1 — acknowledge follower-divergence dedup on resolution
  * M3 — startup probe for missing alert_dedup migration
  * M4 — migration smoke test (lives in scripts/, covered by the run
         smoke-test ISC; this file covers its existence via static probe)

These tests share the pattern with test_executor_alert_dedup_wiring.py:
bypass StrategyExecutor's broker-instantiating __init__ via __new__, attach
just enough state, AsyncMock the helpers, assert awaited args / Telegram
payloads.

ib_async is a hard import of executor.py; skip the whole module when it's
unavailable.
"""
from __future__ import annotations

import asyncio
import logging
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("ib_async")

from src.live.executor import StrategyExecutor  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers (mirror test_executor_alert_dedup_wiring.py)
# ---------------------------------------------------------------------------


def _make_strategy(
    *,
    strategy_id: int = 56,
    strategy_type_id: str = "trend_mtf",
    broker_account_name: str = "SimCT-Apex-1",
    instrument_id: str = "ES.v.0",
    live_instrument_id: str | None = None,
    follower_accounts: list[str] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=strategy_id,
        strategy_type_id=strategy_type_id,
        broker_account_name=broker_account_name,
        instrument_id=instrument_id,
        live_instrument_id=live_instrument_id,
        orphan_quarantined_at=None,
        follower_accounts=follower_accounts or [],
    )


def _make_executor(*, broker: str = "crosstrade") -> StrategyExecutor:
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.broker = broker
    ex.strategies = []
    ex._strategy_names = {"trend_mtf": "Trend MTF"}
    ex.ct_trader = SimpleNamespace(flatten_position=AsyncMock(return_value=True))
    ex._record_rejection_event = MagicMock(return_value=None)
    ex._notify_follower_divergence = AsyncMock(return_value=None)
    ex._notify_auto_flatten = AsyncMock(return_value=None)
    # H3 + M1 state — __new__ skips __init__, so populate explicitly.
    ex._bar_export_short_pending = {}
    ex._follower_divergence_active = set()
    return ex


class _SettingsStub:
    def __init__(
        self,
        *,
        telegram_bot_token: str = "fake-token",
        telegram_chat_id: str = "12345",
        ralph_auto_flatten_follower_divergence: bool = False,
    ) -> None:
        self.telegram_bot_token = telegram_bot_token
        self.telegram_chat_id = telegram_chat_id
        self.ralph_auto_flatten_follower_divergence = (
            ralph_auto_flatten_follower_divergence
        )


def _httpx_post_capture():
    """Capture httpx POST payload via a context-manager-compatible mock."""
    captured: dict = {}

    async def _post(url, json=None, **kw):  # noqa: A002
        captured["url"] = url
        captured["json"] = json
        return MagicMock(status_code=200)

    client = MagicMock()
    client.post = _post

    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)

    ac_factory = MagicMock(return_value=cm)
    return captured, ac_factory


# ===========================================================================
# H3 — Bar-export-short rollup
# ===========================================================================


class TestBarExportShortRollupBuffering:
    """`_buffer_bar_export_short` is the sync entry point called by the
    export-tick loop; it must populate `_bar_export_short_pending` without
    side effects (no Telegram, no DB, no log spam)."""

    def test_buffer_adds_entry(self):
        ex = _make_executor()
        ex._buffer_bar_export_short("ES.v.0", datetime(2026, 5, 14, 19, 55), 5)
        assert ex._bar_export_short_pending == {
            "ES.v.0": (datetime(2026, 5, 14, 19, 55), 5)
        }

    def test_buffer_idempotent_last_write_wins(self):
        ex = _make_executor()
        ex._buffer_bar_export_short("ES.v.0", datetime(2026, 5, 14, 19, 55), 5)
        ex._buffer_bar_export_short("ES.v.0", datetime(2026, 5, 14, 20, 0), 7)
        assert ex._bar_export_short_pending == {
            "ES.v.0": (datetime(2026, 5, 14, 20, 0), 7)
        }

    def test_buffer_multi_instrument(self):
        ex = _make_executor()
        ex._buffer_bar_export_short("ES.v.0", datetime(2026, 5, 14, 19, 55), 5)
        ex._buffer_bar_export_short("NQ.v.0", datetime(2026, 5, 14, 19, 50), 10)
        ex._buffer_bar_export_short("RTY.v.0", datetime(2026, 5, 14, 19, 45), 15)
        assert set(ex._bar_export_short_pending.keys()) == {
            "ES.v.0", "NQ.v.0", "RTY.v.0",
        }


class TestBarExportShortRollupFlush:
    """`_flush_bar_export_short_rollup` emits ONE Telegram per export tick
    listing all affected instruments, with 60-min dedup keyed on the
    sorted-tuple combined-list signature."""

    def _run(self, coro):
        return asyncio.run(coro)

    def test_empty_buffer_noop(self):
        ex = _make_executor()
        # No Telegram, no dedup helper call when nothing is buffered.
        fake_should_fire = AsyncMock(return_value=True)
        with patch("src.live._alert_dedup.should_fire", fake_should_fire):
            self._run(ex._flush_bar_export_short_rollup())
        fake_should_fire.assert_not_called()

    def test_flush_clears_buffer_even_when_creds_missing(self):
        """#231 M2 doctrine: creds-check FIRST, no dedup state mutation
        when Telegram is not configured. But the buffer ITSELF must clear
        regardless — next export tick starts fresh."""
        ex = _make_executor()
        ex._buffer_bar_export_short("ES.v.0", datetime(2026, 5, 14, 19, 55), 5)
        fake_should_fire = AsyncMock(return_value=True)
        no_creds = _SettingsStub(telegram_bot_token="", telegram_chat_id="")
        with patch("src.live._alert_dedup.should_fire", fake_should_fire), \
             patch("src.config.get_settings", return_value=no_creds):
            self._run(ex._flush_bar_export_short_rollup())
        # Buffer cleared.
        assert ex._bar_export_short_pending == {}
        # No dedup mutation.
        fake_should_fire.assert_not_called()

    def test_flush_fires_single_telegram_for_multiple_instruments(self):
        """The whole point of the rollup: N affected → 1 Telegram listing all N."""
        ex = _make_executor()
        ex._buffer_bar_export_short("ES.v.0", datetime(2026, 5, 14, 19, 55), 5)
        ex._buffer_bar_export_short("NQ.v.0", datetime(2026, 5, 14, 19, 50), 10)
        ex._buffer_bar_export_short("RTY.v.0", datetime(2026, 5, 14, 19, 45), 15)

        fake_should_fire = AsyncMock(return_value=True)
        fake_settings = _SettingsStub()
        captured, ac_factory = _httpx_post_capture()

        with patch("src.live._alert_dedup.should_fire", fake_should_fire), \
             patch("src.config.get_settings", return_value=fake_settings), \
             patch("httpx.AsyncClient", ac_factory):
            self._run(ex._flush_bar_export_short_rollup())

        # Exactly ONE should_fire call (the combined-list signature).
        fake_should_fire.assert_awaited_once()
        # Subject_id = sorted root symbols joined by comma.
        call_args = fake_should_fire.await_args
        assert call_args.args[0] == "bar_export_short_rollup"
        assert call_args.args[1] == "ES,NQ,RTY"
        assert call_args.kwargs.get("window_minutes") == 60

        # Exactly ONE Telegram POST listing all three.
        assert captured.get("json"), "expected POST body"
        text = captured["json"]["text"]
        assert "3 instruments" in text or "3 instrument" in text
        for root in ("ES", "NQ", "RTY"):
            assert root in text, f"missing {root!r} in rollup body: {text!r}"

        # Buffer cleared.
        assert ex._bar_export_short_pending == {}

    def test_flush_suppresses_when_dedup_returns_false(self):
        """should_fire=False → no Telegram POST. Buffer still clears."""
        ex = _make_executor()
        ex._buffer_bar_export_short("ES.v.0", datetime(2026, 5, 14, 19, 55), 5)

        fake_should_fire = AsyncMock(return_value=False)
        fake_settings = _SettingsStub()
        captured, ac_factory = _httpx_post_capture()

        with patch("src.live._alert_dedup.should_fire", fake_should_fire), \
             patch("src.config.get_settings", return_value=fake_settings), \
             patch("httpx.AsyncClient", ac_factory):
            self._run(ex._flush_bar_export_short_rollup())

        fake_should_fire.assert_awaited_once()
        assert "json" not in captured, "Telegram should not have fired"
        assert ex._bar_export_short_pending == {}

    def test_flush_subject_id_uses_sorted_signature(self):
        """Sorted-tuple signature is critical for dedup stability. Insert
        in non-alpha order; expect signature in alpha order."""
        ex = _make_executor()
        ex._buffer_bar_export_short("RTY.v.0", datetime(2026, 5, 14, 19, 45), 15)
        ex._buffer_bar_export_short("ES.v.0", datetime(2026, 5, 14, 19, 55), 5)
        ex._buffer_bar_export_short("NQ.v.0", datetime(2026, 5, 14, 19, 50), 10)

        fake_should_fire = AsyncMock(return_value=True)
        fake_settings = _SettingsStub()
        captured, ac_factory = _httpx_post_capture()

        with patch("src.live._alert_dedup.should_fire", fake_should_fire), \
             patch("src.config.get_settings", return_value=fake_settings), \
             patch("httpx.AsyncClient", ac_factory):
            self._run(ex._flush_bar_export_short_rollup())

        assert fake_should_fire.await_args.args[1] == "ES,NQ,RTY", (
            "rollup subject_id must be sorted alphabetically"
        )

    def test_flush_different_subset_re_fires_within_window(self):
        """Different set of instruments on a later tick = different
        subject_id = different dedup row = re-fires inside the 60-min
        window. This is the whole reason the dedup key is the combined-list
        signature, not 'bar_export_short_rollup' alone."""
        ex = _make_executor()
        fake_should_fire = AsyncMock(return_value=True)
        fake_settings = _SettingsStub()
        _captured, ac_factory = _httpx_post_capture()

        with patch("src.live._alert_dedup.should_fire", fake_should_fire), \
             patch("src.config.get_settings", return_value=fake_settings), \
             patch("httpx.AsyncClient", ac_factory):
            ex._buffer_bar_export_short("ES.v.0", datetime(2026, 5, 14, 19, 55), 5)
            ex._buffer_bar_export_short("NQ.v.0", datetime(2026, 5, 14, 19, 50), 10)
            self._run(ex._flush_bar_export_short_rollup())

            # Next tick — different combo (CL added, NQ dropped)
            ex._buffer_bar_export_short("ES.v.0", datetime(2026, 5, 14, 20, 30), 7)
            ex._buffer_bar_export_short("CL.v.0", datetime(2026, 5, 14, 20, 25), 12)
            self._run(ex._flush_bar_export_short_rollup())

        # Two should_fire calls — different subject_ids.
        assert fake_should_fire.await_count == 2
        keys = [c.args[1] for c in fake_should_fire.await_args_list]
        assert keys == ["ES,NQ", "CL,ES"], (
            f"expected stable sorted signatures per tick, got {keys}"
        )


# ===========================================================================
# M1 — Acknowledge follower-divergence on resolve
# ===========================================================================


class TestFollowerDivergenceAckOnResolve:
    """`_check_and_track_follower_divergences` must:
      - track (strategy_id, follower) divergent pairs in
        `_follower_divergence_active`
      - on transition-to-clear, call
        `_alert_dedup.acknowledge('follower_divergence', '{sid}:{follower}')`
      - leave the existing dedup-then-alert pipeline intact for genuinely
        divergent pairs.
    """

    def _run(self, coro):
        return asyncio.run(coro)

    def test_no_followers_is_a_noop(self):
        ex = _make_executor()
        strat = _make_strategy(strategy_id=42, follower_accounts=[])
        ex._check_follower_divergence = AsyncMock(return_value=[])
        fake_ack = AsyncMock()
        with patch("src.live._alert_dedup.acknowledge", fake_ack):
            self._run(ex._check_and_track_follower_divergences(strat))
        ex._check_follower_divergence.assert_not_called()
        fake_ack.assert_not_called()

    def test_divergent_first_time_adds_to_tracker(self):
        """First call: divergent. Tracker gains the entry, no ack
        (nothing was-clear to acknowledge yet)."""
        ex = _make_executor()
        strat = _make_strategy(strategy_id=42, follower_accounts=["F1"])
        ex._check_follower_divergence = AsyncMock(
            return_value=[("F1", 0, 1)]
        )
        ex._handle_follower_divergences = AsyncMock()
        fake_ack = AsyncMock()
        with patch("src.live._alert_dedup.acknowledge", fake_ack):
            self._run(ex._check_and_track_follower_divergences(strat))

        assert (42, "F1") in ex._follower_divergence_active
        fake_ack.assert_not_called()
        ex._handle_follower_divergences.assert_awaited_once()

    def test_resolved_follower_triggers_acknowledge(self):
        """Was divergent, now clear → acknowledge() fires with the right key."""
        ex = _make_executor()
        strat = _make_strategy(strategy_id=42, follower_accounts=["F1"])
        # Pre-seed the tracker — pretend we already detected divergence
        # on a prior tick.
        ex._follower_divergence_active.add((42, "F1"))
        # This tick reports zero divergences (clear).
        ex._check_follower_divergence = AsyncMock(return_value=[])
        ex._handle_follower_divergences = AsyncMock()
        fake_ack = AsyncMock()
        with patch("src.live._alert_dedup.acknowledge", fake_ack):
            self._run(ex._check_and_track_follower_divergences(strat))

        # acknowledge called with the canonical (alert_type, subject_id).
        fake_ack.assert_awaited_once_with("follower_divergence", "42:F1")
        # Tracker no longer holds the resolved pair.
        assert (42, "F1") not in ex._follower_divergence_active
        # No alert handler fired (nothing divergent right now).
        ex._handle_follower_divergences.assert_not_called()

    def test_partial_resolution_only_acks_resolved_followers(self):
        """Strategy has F1, F2, F3. F1 and F2 were divergent. This tick F1
        cleared but F2 still divergent. F3 is freshly divergent now. Expect:
          - acknowledge(F1)
          - F2 stays in tracker (still divergent, no ack)
          - F3 added to tracker (no ack — wasn't divergent before)
          - _handle_follower_divergences called with [F2, F3] (whichever
             order check returns).
        """
        ex = _make_executor()
        strat = _make_strategy(strategy_id=42, follower_accounts=["F1", "F2", "F3"])
        ex._follower_divergence_active.add((42, "F1"))
        ex._follower_divergence_active.add((42, "F2"))
        ex._check_follower_divergence = AsyncMock(
            return_value=[("F2", 0, 1), ("F3", 0, 2)]
        )
        ex._handle_follower_divergences = AsyncMock()
        fake_ack = AsyncMock()
        with patch("src.live._alert_dedup.acknowledge", fake_ack):
            self._run(ex._check_and_track_follower_divergences(strat))

        fake_ack.assert_awaited_once_with("follower_divergence", "42:F1")
        # Tracker: F1 gone, F2 still there, F3 added.
        assert (42, "F1") not in ex._follower_divergence_active
        assert (42, "F2") in ex._follower_divergence_active
        assert (42, "F3") in ex._follower_divergence_active
        ex._handle_follower_divergences.assert_awaited_once()

    def test_strategy_loses_followers_cleans_tracker(self):
        """If a strategy's follower_accounts list is empty mid-session,
        any stale tracker entries for that strategy must be evicted so
        we don't try to ack against followers that no longer exist."""
        ex = _make_executor()
        strat = _make_strategy(strategy_id=42, follower_accounts=[])
        ex._follower_divergence_active.add((42, "F1"))
        ex._follower_divergence_active.add((99, "F2"))  # different strategy
        fake_ack = AsyncMock()
        with patch("src.live._alert_dedup.acknowledge", fake_ack):
            self._run(ex._check_and_track_follower_divergences(strat))

        # Tracker for strategy 42 is empty; other strategies untouched.
        assert not any(
            key[0] == 42 for key in ex._follower_divergence_active
        )
        assert (99, "F2") in ex._follower_divergence_active
        # Cleanup is silent — no acknowledge calls.
        fake_ack.assert_not_called()


# ===========================================================================
# M3 — Startup probe for missing alert_dedup migration
# ===========================================================================


class TestAlertDedupStartupProbe:
    """`_probe_alert_dedup_table` runs once at startup, emits:
      - log.error('MIGRATION_MISSING_alert_dedup') if the table is missing
      - one-shot Telegram if creds present and table missing
      - log.info('alert_dedup_probe_ok') if the table exists
    """

    def _run(self, coro):
        return asyncio.run(coro)

    def _stub_async_db(self, *, raise_exc: Exception | None = None):
        """Build a get_async_db replacement that yields a session whose
        .execute either succeeds (returns a stubbed Result) or raises."""
        class _Session:
            async def execute(self, stmt):
                if raise_exc is not None:
                    raise raise_exc
                return MagicMock(first=lambda: (1,))

        class _Ctx:
            async def __aenter__(self_inner):
                return _Session()

            async def __aexit__(self_inner, *exc):
                return False

        return MagicMock(return_value=_Ctx())

    def test_probe_table_exists_logs_ok(self, caplog):
        ex = _make_executor()
        stub_db = self._stub_async_db()
        with patch("src.database.connection.get_async_db", stub_db), \
             caplog.at_level(logging.INFO):
            self._run(ex._probe_alert_dedup_table())
        assert any(
            "alert_dedup_probe_ok" in rec.getMessage()
            for rec in caplog.records
        ), [rec.getMessage() for rec in caplog.records]

    def test_probe_ok_does_not_record_migration_missing_fire(self):
        """#1857: probe_ok used to write a CRITICAL DROP row that R2 promoted as #1851."""
        ex = _make_executor()
        stub_db = self._stub_async_db()
        with patch("src.database.connection.get_async_db", stub_db), \
             patch("src.live.executor.record_fire") as fire:
            self._run(ex._probe_alert_dedup_table())
        fire.assert_not_called()

    def test_probe_inconclusive_does_not_record_migration_missing_fire(self):
        ex = _make_executor()
        stub_db = self._stub_async_db(raise_exc=OSError("connection refused"))
        with patch("src.database.connection.get_async_db", stub_db), \
             patch("src.live.executor.record_fire") as fire:
            self._run(ex._probe_alert_dedup_table())
        fire.assert_not_called()

    def test_probe_table_missing_logs_error_with_canonical_tag(self, caplog):
        """The error tag MUST be `MIGRATION_MISSING_alert_dedup` verbatim —
        operators grep for that exact string in `journalctl -u ralph-live -p err`.
        """
        ex = _make_executor()
        # Simulate "table not found" via a SQLAlchemyError whose str
        # repr matches one of the known patterns (the probe greps for
        # 'relation "alert_dedup" does not exist' / 'undefinedtable' /
        # 'no such table'). The probe's narrowed except clause requires
        # a SQLAlchemyError/OSError/ConnectionError — programming
        # errors propagate (and would fail this test if we used a
        # bare Exception).
        from sqlalchemy.exc import ProgrammingError
        missing_err = ProgrammingError(
            'SELECT 1 FROM alert_dedup LIMIT 1',
            {},
            Exception('relation "alert_dedup" does not exist'),
        )
        stub_db = self._stub_async_db(raise_exc=missing_err)

        # Block Telegram path — we're asserting the log shape here.
        no_creds = _SettingsStub(telegram_bot_token="", telegram_chat_id="")
        with patch("src.database.connection.get_async_db", stub_db), \
             patch("src.config.get_settings", return_value=no_creds), \
             caplog.at_level(logging.ERROR):
            self._run(ex._probe_alert_dedup_table())

        error_records = [
            rec for rec in caplog.records
            if rec.levelname == "ERROR"
            and "MIGRATION_MISSING_alert_dedup" in rec.getMessage()
        ]
        assert error_records, (
            "expected log.error containing MIGRATION_MISSING_alert_dedup, "
            f"got: {[(r.levelname, r.getMessage()) for r in caplog.records]}"
        )

    def test_probe_table_missing_fires_telegram_when_creds_present(self):
        ex = _make_executor()
        from sqlalchemy.exc import ProgrammingError
        missing_err = ProgrammingError(
            'SELECT 1 FROM alert_dedup LIMIT 1',
            {},
            Exception('relation "alert_dedup" does not exist'),
        )
        stub_db = self._stub_async_db(raise_exc=missing_err)
        captured, ac_factory = _httpx_post_capture()
        with patch("src.database.connection.get_async_db", stub_db), \
             patch("src.config.get_settings", return_value=_SettingsStub()), \
             patch("httpx.AsyncClient", ac_factory), \
             patch("src.live.executor.record_fire") as fire:
            self._run(ex._probe_alert_dedup_table())

        assert captured.get("json"), "expected Telegram POST"
        fire.assert_called()
        assert fire.call_args.args[0] == "alert_dedup_migration_missing"
        text = captured["json"]["text"]
        assert "MIGRATION MISSING" in text
        assert "alert_dedup" in text

    def test_probe_table_missing_skips_telegram_when_creds_absent(self):
        """#231 M2 doctrine: no Telegram when creds missing. No dedup
        state to mutate here, but still respect the creds-first rule so
        the probe's behavior is consistent with the rest of the alert
        paths."""
        ex = _make_executor()
        from sqlalchemy.exc import ProgrammingError
        missing_err = ProgrammingError(
            'SELECT 1 FROM alert_dedup LIMIT 1',
            {},
            Exception('relation "alert_dedup" does not exist'),
        )
        stub_db = self._stub_async_db(raise_exc=missing_err)
        captured, ac_factory = _httpx_post_capture()
        no_creds = _SettingsStub(telegram_bot_token="", telegram_chat_id="")
        with patch("src.database.connection.get_async_db", stub_db), \
             patch("src.config.get_settings", return_value=no_creds), \
             patch("httpx.AsyncClient", ac_factory):
            self._run(ex._probe_alert_dedup_table())
        assert "json" not in captured

    def test_probe_transport_error_is_inconclusive_not_loud(self, caplog):
        """Network failure / auth error / etc should NOT page the operator
        with a MIGRATION_MISSING_alert_dedup error — the dedup helper's
        own fail-OPEN logging covers that case, and pages on flaky DB
        connectivity train operators to ignore the alert."""
        ex = _make_executor()
        transport_err = OSError("connection refused")
        stub_db = self._stub_async_db(raise_exc=transport_err)
        no_creds = _SettingsStub(telegram_bot_token="", telegram_chat_id="")
        with patch("src.database.connection.get_async_db", stub_db), \
             patch("src.config.get_settings", return_value=no_creds), \
             caplog.at_level(logging.WARNING):
            self._run(ex._probe_alert_dedup_table())

        # No ERROR-level MIGRATION_MISSING record.
        assert not any(
            rec.levelname == "ERROR"
            and "MIGRATION_MISSING_alert_dedup" in rec.getMessage()
            for rec in caplog.records
        )
        # But SHOULD have a WARN-level inconclusive record.
        assert any(
            rec.levelname == "WARNING"
            and "alert_dedup_probe_inconclusive" in rec.getMessage()
            for rec in caplog.records
        ), [(r.levelname, r.getMessage()) for r in caplog.records]


# ===========================================================================
# M4 — Migration smoke test (existence + structural assertions)
# ===========================================================================


class TestMigrationSmokeTestExists:
    """The full M4 smoke runs against real Postgres (out-of-process), but
    this file pins the deliverable's existence + structural shape so a
    future refactor that accidentally renames or deletes the script trips
    pytest collection."""

    def test_script_exists(self):
        # Path is engine/tests/test_alert_dedup_pr_b.py → walk up to repo root.
        repo_root = Path(__file__).resolve().parent.parent.parent
        script = repo_root / "scripts" / "test_alert_dedup_migration.py"
        assert script.exists(), (
            f"migration smoke test missing at {script}. "
            "Issue #252 M4 requires scripts/test_alert_dedup_migration.py."
        )

    def test_script_uses_explicit_exit_codes(self):
        """Per gotcha #81 doctrine: explicit exit codes. The script must
        define EXIT_PASS/EXIT_FAIL/EXIT_ERROR/EXIT_SKIP at module top so
        shell wrappers can map them deterministically."""
        repo_root = Path(__file__).resolve().parent.parent.parent
        script = repo_root / "scripts" / "test_alert_dedup_migration.py"
        body = script.read_text()
        for name in ("EXIT_PASS", "EXIT_FAIL", "EXIT_ERROR", "EXIT_SKIP"):
            assert name in body, (
                f"smoke test missing exit-code constant {name!r}. "
                "Required for deterministic CI / shell-wrapper mapping."
            )

    def test_script_applies_migration_against_real_postgres(self):
        """The whole point of M4: the script must read the actual
        migration SQL and execute it against a Postgres connection.
        SQL-stubbed tests already cover the helper's logic; this one
        catches PK column-order mismatches that string-mocks cannot."""
        repo_root = Path(__file__).resolve().parent.parent.parent
        script = repo_root / "scripts" / "test_alert_dedup_migration.py"
        body = script.read_text()
        # Must invoke the migration SQL file by name.
        assert "migrate_v4-1-38_alert_dedup.sql" in body, (
            "smoke test must reference the migration SQL by filename "
            "so a future migration rename surfaces here"
        )
        # Must execute SQL via SQLAlchemy/psycopg2 against Postgres
        # (not via a SQL string mock).
        assert "exec_driver_sql" in body or "execute" in body, (
            "smoke test must execute SQL against Postgres, not "
            "mock the engine"
        )
        # Must probe the PK column order — the named bug it exists to catch.
        assert "PK column-order" in body or "indisprimary" in body, (
            "smoke test must verify PRIMARY KEY column order — the "
            "specific bug class the issue body called out by name"
        )
