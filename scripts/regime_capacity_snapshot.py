#!/usr/bin/env python3
"""Build certifier-equivalent regime capacity evidence (issue #1462)."""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from execution_verify import (  # noqa: E402
    REGIME_BASELINE_MIN_SESSIONS,
    REGIME_HIGH_VOL_RET_STD,
    REGIME_HIGH_VOL_PCTL,
    REGIME_LOW_VOL_RET_STD,
    REGIME_LOW_VOL_PCTL,
    REGIME_TREND_NET_MOVE_FRAC,
    _is_finite_number,
    classify_session_regime,
    session_return_std,
)

SCHEMA_VERSION = 2
DEFAULT_WINDOW_DAYS = 90
DEFAULT_MIN_BARS_PER_SESSION = 120


def snapshot_version(min_bars_per_session: int) -> str:
    return ":".join(map(str, (SCHEMA_VERSION, REGIME_HIGH_VOL_RET_STD,
                               REGIME_LOW_VOL_RET_STD, REGIME_TREND_NET_MOVE_FRAC,
                               REGIME_LOW_VOL_PCTL, REGIME_HIGH_VOL_PCTL,
                               REGIME_BASELINE_MIN_SESSIONS,
                               min_bars_per_session)))


def group_sessions(bars: Iterable[tuple[str, float | None]], *, min_bars_per_session: int) -> OrderedDict[str, dict]:
    """Group timestamp-ordered bars, preserving raw-count capacity gating."""
    grouped: OrderedDict[str, dict] = OrderedDict()
    for session_date, close in bars:
        group = grouped.setdefault(session_date, {"closes": [], "bars": 0})
        group["bars"] += 1
        if _is_finite_number(close):
            group["closes"].append(float(close))
    return OrderedDict((date, group) for date, group in grouped.items()
                       if group["bars"] >= min_bars_per_session)


def classify_sessions(instrument_id: str, grouped: OrderedDict[str, dict]) -> list[dict]:
    baseline = [std for std in (session_return_std(group["closes"]) for group in grouped.values())
                if std is not None]
    return [{"instrument_id": instrument_id, "session_date": date,
             "regime": classify_session_regime(group["closes"], baseline), "bars": group["bars"]}
            for date, group in grouped.items()]


def build_snapshot(*, sessions: list[dict], instruments: list[str], errors: list[dict], window_days: int,
                   min_bars_per_session: int, generated_at: str) -> dict:
    return {
        "version": snapshot_version(min_bars_per_session), "source": "dataloader", "session_keying": "utc_date",
        "generated_at": generated_at, "window_days": window_days, "min_bars_per_session": min_bars_per_session,
        "thresholds": {"high_vol_ret_std": REGIME_HIGH_VOL_RET_STD, "low_vol_ret_std": REGIME_LOW_VOL_RET_STD,
                       "trend_net_move_frac": REGIME_TREND_NET_MOVE_FRAC,
                       "low_vol_pctl": REGIME_LOW_VOL_PCTL, "high_vol_pctl": REGIME_HIGH_VOL_PCTL,
                       "baseline_min_sessions": REGIME_BASELINE_MIN_SESSIONS},
        "instruments": instruments, "errors": errors, "sessions": sessions,
    }


def load_instrument_bars(instrument_id: str, *, window_days: int) -> list[tuple[str, float | None]]:
    """Thin pandas/DataLoader adapter; all core processing remains stdlib-only."""
    from src.data.loader import DataLoader
    symbol = str(instrument_id).split(".")[0]
    df = DataLoader().get_data(symbol)
    if df is None or getattr(df, "empty", True):
        raise RuntimeError(f"no data frame for {symbol}")
    if "Close" not in df.columns:
        raise RuntimeError(f"missing Close column for {symbol}")
    idx = df.index
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_convert("UTC").tz_localize(None)
    newest = idx.max()
    cutoff = newest - timedelta(days=window_days)
    mask = idx >= cutoff
    sliced_idx = idx[mask]
    closes = df["Close"].to_numpy()[mask]
    return list(zip(sliced_idx.strftime("%Y-%m-%d"), closes))


def measure_instruments(instrument_ids: Iterable[str], *, window_days: int, min_bars_per_session: int,
                        adapter: Callable[..., list[tuple[str, float | None]]] = load_instrument_bars) -> tuple[list[dict], list[str], list[dict]]:
    sessions: list[dict] = []
    instruments: list[str] = []
    errors: list[dict] = []
    for instrument_id in instrument_ids:
        try:
            bars = adapter(instrument_id, window_days=window_days)
            sessions.extend(classify_sessions(instrument_id, group_sessions(bars, min_bars_per_session=min_bars_per_session)))
            instruments.append(instrument_id)
        except Exception as exc:
            errors.append({"instrument_id": instrument_id, "error": str(exc)})
            print(f"WARN: regime_capacity_snapshot failed for {instrument_id}: {exc}", file=sys.stderr)
    return sessions, instruments, errors


def default_instruments() -> list[str]:
    engine_dir = SCRIPT_DIR.parent / "engine"
    if str(engine_dir) not in sys.path:
        sys.path.insert(0, str(engine_dir))
    try:
        from src.tradovate.ibkr_feed import INSTRUMENT_MAP
        return sorted(INSTRUMENT_MAP)
    except Exception as exc:
        raise RuntimeError("could not import engine INSTRUMENT_MAP; pass --instruments explicitly or run with the engine venv") from exc


def atomic_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        temporary.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def default_output_path() -> Path:
    configured = os.environ.get("REGIME_CAPACITY_SNAPSHOT_PATH")
    if configured:
        return Path(configured)
    return Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache"))) / "ralph/regime_capacity_snapshot.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--instruments")
    parser.add_argument("--window-days", type=int, default=DEFAULT_WINDOW_DAYS)
    parser.add_argument("--min-bars-per-session", type=int, default=DEFAULT_MIN_BARS_PER_SESSION)
    parser.add_argument("--out", type=Path, default=default_output_path())
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.window_days < 1 or args.min_bars_per_session < 1:
        parser.error("--window-days and --min-bars-per-session must be positive")
    try:
        requested = [item for item in args.instruments.split(",") if item] if args.instruments else default_instruments()
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    sessions, instruments, errors = measure_instruments(requested, window_days=args.window_days,
                                                         min_bars_per_session=args.min_bars_per_session)
    generated_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    payload = build_snapshot(sessions=sessions, instruments=instruments, errors=errors, window_days=args.window_days,
                             min_bars_per_session=args.min_bars_per_session, generated_at=generated_at)
    if instruments:
        atomic_write(args.out, payload)
    print(f"regime_capacity_snapshot: measured={len(instruments)} errors={len(errors)} sessions={len(sessions)} out={args.out}", file=sys.stderr)
    if args.json:
        print(json.dumps(payload, sort_keys=True))
    return 0 if instruments else 1


if __name__ == "__main__":
    raise SystemExit(main())
