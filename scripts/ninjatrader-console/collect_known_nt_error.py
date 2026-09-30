#!/usr/bin/env python3
"""Record a bounded, read-only inspection of a fixed owned NT error modal."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import sys

import collect_copier_structure as recorder
import inspect_known_nt_error as observer

EXTRA_SOURCE_FILES = recorder.ERROR_INSPECTION_SOURCE_FILES


def inspect(identity, candidate_window_handle=None):
    try:
        raw = observer.read_child(*identity, candidate_window_handle=candidate_window_handle)
        data = observer.validate(raw, *identity, candidate_window_handle)
    except observer.KnownErrorInspectionError as exc:
        raise recorder.inspector.PassiveInspectionError(exc.code) from None
    try:
        captured = datetime.fromisoformat(data['captured_at'].replace('Z', '+00:00'))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise recorder.inspector.PassiveInspectionError('validation_date') from None
    age = (datetime.now(timezone.utc) - captured).total_seconds()
    if captured.tzinfo is None or not 0 <= age <= 5:
        raise recorder.inspector.PassiveInspectionError('stale_observation')
    return json.dumps(data, sort_keys=True, separators=(',', ':')).encode()


def collect(identity, *, candidate_window_handle=None, inspect_fn=None):
    if candidate_window_handle is not None and (
            type(candidate_window_handle) is not int or not 1 <= candidate_window_handle <= 0xFFFFFFFF):
        raise recorder.RecordingError('candidate window identity is invalid')
    if inspect_fn is None:
        inspect_fn = lambda target: inspect(target, candidate_window_handle)
    result = recorder.collect(identity,
        inspect_fn=inspect_fn,
        result_kind=('known_error_candidate_metadata' if candidate_window_handle is not None else 'known_error_inspection'),
        coverage=('bounded_candidate_window_metadata' if candidate_window_handle is not None else 'bounded_owned_modal_inspection'),
        extra_source_files=EXTRA_SOURCE_FILES,
        artifact_name=('known-window-candidate.json' if candidate_window_handle is not None else 'known-nt-error.json'),
        candidate_window_handle=candidate_window_handle)
    result['verdict'] = 'recorded_known_error_inspection'
    if candidate_window_handle is not None:
        result['verdict'] = 'recorded_candidate_window_metadata'
    result['authoritative'] = False
    result['complete'] = False
    return result


def main(argv=None):
    parser = recorder.argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--process-id', required=True, type=int)
    parser.add_argument('--session-id', required=True, type=int)
    parser.add_argument('--start-ticks', required=True)
    parser.add_argument('--window-handle', required=True, type=int)
    parser.add_argument('--candidate-window-handle', type=int)
    args = parser.parse_args(argv)
    try:
        result = collect((args.process_id, args.session_id, args.start_ticks, args.window_handle),
                         candidate_window_handle=args.candidate_window_handle)
        print(json.dumps(result, sort_keys=True))
        return 0
    except BaseException:
        print('{"verdict":"NOT_READY","reason":"recorded_known_error_inspection_failed"}')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
