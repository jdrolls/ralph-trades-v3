#!/usr/bin/env python3
"""Append an honest #1100 safe-capacity measurement from live NT fill evidence.

An unproven result is normal (for example, a closed market) and is deliberately
recorded with a NULL ceiling.  It is not an error and never activates capacity.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any
from urllib.error import HTTPError, URLError

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from notify import notify

PRODUCER_VERSION = "capacity-measure/v1"


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def positive_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, str(default))
    try:
        value = int(raw)
    except ValueError as error:
        raise RuntimeError(f"{name} must be a positive integer") from error
    if value <= 0:
        raise RuntimeError(f"{name} must be a positive integer")
    return value


def ratio_env(name: str, default: float) -> float:
    raw = os.environ.get(name, str(default))
    try:
        value = float(raw)
    except ValueError as error:
        raise RuntimeError(f"{name} must be a number between 0 and 1") from error
    if not 0 < value <= 1:
        raise RuntimeError(f"{name} must be a number between 0 and 1")
    return value


def psql_base(env: dict[str, str]) -> list[str]:
    return [env.get("RALPH_PSQL_BIN", "psql"), "-X", "-qAt", "-v", "ON_ERROR_STOP=1",
            "-h", env.get("POSTGRES_HOST", "127.0.0.1"), "-p", env.get("POSTGRES_PORT", "5432"),
            "-U", env.get("POSTGRES_USER", "ralph"), "-d", env.get("POSTGRES_DB", "ralph")]


def database_env() -> dict[str, str]:
    env = os.environ.copy()
    if not env.get("PGPASSWORD") and env.get("POSTGRES_PASSWORD"):
        env["PGPASSWORD"] = env["POSTGRES_PASSWORD"]
    return env


def read_measurement_inputs(window_minutes: int, bucket_minutes: int) -> dict[str, Any]:
    # Both interpolated values were parsed as positive integers above; no raw
    # environment text reaches SQL.  This query is read-only on all source tables.
    query = f"""
WITH observation AS (
  SELECT now() AS window_end, now() - make_interval(mins => {window_minutes}) AS window_start
), enabled_bench AS (
  SELECT count(*)::int AS seats
  FROM live_strategies ls JOIN sim_accounts sa ON sa.id=ls.sim_account_id
  WHERE ls.role='bench' AND ls.is_enabled AND sa.is_active
), window_fills AS (
  SELECT ne.account,ne.nt_time,
    date_trunc('minute', ne.nt_time)
      - (extract(minute FROM ne.nt_time)::int % {bucket_minutes}) * interval '1 minute' AS bucket
  FROM nt_executions ne CROSS JOIN observation o
  WHERE ne.account ILIKE 'SimRalph-%' AND ne.account <> 'SimRalph-Test'
    AND ne.nt_time >= o.window_start AND ne.nt_time <= o.window_end
), fill_buckets AS (
  SELECT bucket,count(DISTINCT account)::int AS concurrent_fillers
  FROM window_fills GROUP BY bucket
), latest_proven AS (
  SELECT safe_capacity_ceiling,measured_at
  FROM campaign_safe_capacity_measurements
  WHERE verdict='proven'
  ORDER BY measured_at DESC,id DESC LIMIT 1
)
SELECT json_build_object(
  'window_start',(SELECT window_start FROM observation),
  'window_end',(SELECT window_end FROM observation),
  'enabled_bench_seats',(SELECT seats FROM enabled_bench),
  'fleet_fill_count',(SELECT count(*)::int FROM window_fills),
  'distinct_active_fillers',(SELECT count(DISTINCT account)::int FROM window_fills),
  'peak_concurrent_fillers',COALESCE((SELECT max(concurrent_fillers) FROM fill_buckets),0),
  'concurrency_bucket_minutes',{bucket_minutes},
  'last_proven_ceiling',(SELECT safe_capacity_ceiling FROM latest_proven),
  'last_proven_measured_at',(SELECT measured_at FROM latest_proven)
)::text;
"""
    env = database_env()
    completed = subprocess.run(psql_base(env) + ["-c", query], env=env, text=True,
                               capture_output=True, check=False)
    if completed.returncode != 0:
        raise RuntimeError(f"capacity measurement query failed: {completed.stderr.strip()}")
    try:
        return json.loads(completed.stdout.strip())
    except json.JSONDecodeError as error:
        raise RuntimeError("capacity measurement query returned invalid JSON") from error


def append_measurement(result: dict[str, Any]) -> int:
    env = database_env()
    query = """INSERT INTO campaign_safe_capacity_measurements
  (window_start,window_end,enabled_bench_seats,peak_concurrent_fillers,fill_coverage_ratio,
   verdict,safe_capacity_ceiling,evidence,producer_version)
  VALUES (:'window_start'::timestamptz,:'window_end'::timestamptz,:'enabled_bench_seats'::int,
    :'peak_concurrent_fillers'::int,NULLIF(:'fill_coverage_ratio','')::numeric,:'verdict',
    NULLIF(:'safe_capacity_ceiling','')::int,:'evidence'::jsonb,:'producer_version')
  RETURNING id;"""
    values = {
        "window_start": result["window_start"], "window_end": result["window_end"],
        "enabled_bench_seats": result["enabled_bench_seats"],
        "peak_concurrent_fillers": result["peak_concurrent_fillers"],
        "fill_coverage_ratio": "" if result["fill_coverage_ratio"] is None else result["fill_coverage_ratio"],
        "verdict": result["verdict"],
        "safe_capacity_ceiling": "" if result["safe_capacity_ceiling"] is None else result["safe_capacity_ceiling"],
        "evidence": canonical_json(result["evidence"]), "producer_version": PRODUCER_VERSION,
    }
    command = psql_base(env)
    for name, value in values.items():
        command.extend(["-v", f"{name}={value}"])
    # psql applies :'var' expansion only to script input, not a -c command.
    completed = subprocess.run(command, env=env, input=query, text=True, capture_output=True, check=False)
    if completed.returncode != 0:
        raise RuntimeError(f"capacity measurement insert failed: {completed.stderr.strip()}")
    try:
        return int(completed.stdout.strip())
    except ValueError as error:
        raise RuntimeError("capacity measurement insert did not return an id") from error


def send_telegram(message: str) -> int | None:
    token, chat_id = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("measure_campaign_capacity: Telegram credentials missing; alert not delivered", file=sys.stderr)
        return None
    alert_type = (
        "campaign_capacity_new_proven_ceiling"
        if "new proven ceiling" in message
        else "campaign_capacity_enabled_seats_exceed_proven_ceiling"
    )
    try:
        return 200 if notify(
            alert_type,
            "-",
            "WARNING",
            message,
            source="scripts/measure_campaign_capacity.py",
            parse_mode="HTML",
            timeout=30,
        ) else None
    except HTTPError as error:
        return error.code
    except (URLError, TimeoutError) as error:
        print(f"measure_campaign_capacity: Telegram transport failure: {error}", file=sys.stderr)
        return None


def evaluate(observed: dict[str, Any], min_fleet_fills: int, min_coverage: float) -> dict[str, Any]:
    enabled = int(observed["enabled_bench_seats"])
    peak = int(observed["peak_concurrent_fillers"])
    fleet_fills = int(observed["fleet_fill_count"])
    coverage = peak / enabled if enabled else None
    reasons: list[str] = []
    if fleet_fills < min_fleet_fills:
        reasons.append("insufficient_market_open_fills")
    if enabled == 0:
        reasons.append("no_enabled_bench_seats")
    elif coverage is not None and coverage < min_coverage:
        reasons.append("insufficient_fill_coverage")
    verdict = "proven" if not reasons else "unproven"
    return {
        "window_start": observed["window_start"], "window_end": observed["window_end"],
        "enabled_bench_seats": enabled, "peak_concurrent_fillers": peak,
        "fill_coverage_ratio": coverage, "verdict": verdict,
        "safe_capacity_ceiling": peak if verdict == "proven" else None,
        "evidence": {
            "source": "nt_executions", "market_open_proven": fleet_fills >= min_fleet_fills,
            "fleet_fill_count": fleet_fills, "distinct_active_fillers": int(observed["distinct_active_fillers"]),
            "concurrency_bucket_minutes": int(observed["concurrency_bucket_minutes"]),
            "minimum_fleet_fills": min_fleet_fills, "minimum_coverage": min_coverage,
            "reasons": reasons,
        },
    }


def main() -> int:
    try:
        window_minutes = positive_int_env("CAPACITY_WINDOW_MINUTES", 60)
        bucket_minutes = positive_int_env("CAPACITY_CONCURRENCY_BUCKET_MINUTES", 4)
        min_fleet_fills = positive_int_env("CAPACITY_MIN_FLEET_FILLS", 30)
        min_coverage = ratio_env("CAPACITY_MIN_COVERAGE", 0.60)
        observed = read_measurement_inputs(window_minutes, bucket_minutes)
        result = evaluate(observed, min_fleet_fills, min_coverage)
        measurement_id = append_measurement(result)

        previous = observed.get("last_proven_ceiling")
        ceiling = result["safe_capacity_ceiling"] if result["verdict"] == "proven" else previous
        new_higher = result["verdict"] == "proven" and (previous is None or result["safe_capacity_ceiling"] > int(previous))
        exceeded = ceiling is not None and result["enabled_bench_seats"] > int(ceiling)
        telegram_http_code = None
        if new_higher or exceeded:
            detail = (f"new proven ceiling <code>{result['safe_capacity_ceiling']}</code>"
                      if new_higher else f"enabled bench seats <code>{result['enabled_bench_seats']}</code> exceed proven ceiling <code>{ceiling}</code>")
            telegram_http_code = send_telegram(f"⚠️ <b>Campaign safe-capacity observation</b>\n{detail}\nMeasurement: <code>{measurement_id}</code>")
        print(canonical_json({"measurement_id": measurement_id, **result,
                              "previous_proven_ceiling": previous,
                              "telegram_http_code": telegram_http_code}))
        return 0
    except Exception as error:
        print(f"measure_campaign_capacity: FAILED: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
