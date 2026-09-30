#!/usr/bin/env python3
"""Recorded, attended, read-only discovery of one selected copier tab.

The operator must foreground the already verified root window and selected tab
before collection. This collector never changes focus or invokes a control.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import collect_copier_structure as recorder
import inspect_scoped_copier_discovery as scoped

EXTRA_SOURCE_FILES = recorder.SCOPED_SOURCE_FILES


def _as_passive(exc: scoped.ScopedInspectionError):
    """Keep scoped failures on the recorder's fixed classification path."""
    raise recorder.inspector.PassiveInspectionError(exc.code) from None


def inspect(identity):
    try:
        raw = scoped.read_child(*identity)
        data = scoped.validate(raw, *identity)
    except scoped.ScopedInspectionError as exc:
        _as_passive(exc)
    try:
        captured = datetime.fromisoformat(data["captured_at"].replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise recorder.inspector.PassiveInspectionError("validation_date") from None
    age = (datetime.now(timezone.utc) - captured).total_seconds()
    if captured.tzinfo is None or age < 0 or age > 5:
        raise recorder.inspector.PassiveInspectionError("stale_observation")
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def collect(identity):
    result = recorder.collect(identity, inspect_fn=inspect,
                              result_kind="scoped_discovery", coverage="bounded_scope",
                              extra_source_files=EXTRA_SOURCE_FILES)
    result["verdict"] = "recorded_scoped_discovery"
    result["authoritative_topology"] = False
    return result


def collect_reserved_test_route_diagnostic(identity):
    """Record typed, non-authoritative UI facts for the reserved #1617 route."""
    result = recorder.collect(identity, inspect_fn=inspect,
                              result_kind="reserved_route_diagnostic", coverage="bounded_scope",
                              extra_source_files=EXTRA_SOURCE_FILES)
    result["verdict"] = "recorded_reserved_test_route_diagnostic"
    result["authoritative_route"] = False
    result["authoritative_topology"] = False
    return result


def main(argv=None):
    parser = recorder.argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--process-id", required=True, type=int)
    parser.add_argument("--session-id", required=True, type=int)
    parser.add_argument("--start-ticks", required=True)
    parser.add_argument("--window-handle", required=True, type=int)
    parser.add_argument("--reserved-test-route", action="store_true",
                        help="record typed diagnostics for SimRalph-test to SimRalph-147 on ES")
    args = parser.parse_args(argv)
    try:
        identity = (args.process_id, args.session_id, args.start_ticks, args.window_handle)
        result = (collect_reserved_test_route_diagnostic(identity) if args.reserved_test_route
                  else collect(identity))
        print(json.dumps(result, sort_keys=True))
        return 0
    except BaseException:
        print('{"verdict":"NOT_READY","reason":"recorded_scoped_discovery_failed"}')
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
