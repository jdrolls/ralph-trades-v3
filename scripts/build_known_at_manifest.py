#!/usr/bin/env python3
"""Record retained file provenance for an attended historical replay.

ctime/mtime are supporting filesystem evidence, not cryptographic historical
attestations. An archived prefix additionally needs its dated source receipt.
No database or publication writes occur.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

import pandas as pd


def sha256(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def iso(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat()


def read_frame(path, cutoff):
    frame = pd.read_parquet(path)
    frame.index = pd.to_datetime(frame.index, utc=True)
    if frame.index.has_duplicates:
        raise ValueError(f'duplicate source timestamps: {path}')
    return frame.loc[frame.index < cutoff].sort_index()


def build(root, symbol, cutoff, output, frame_output=None, archive_prefix=None, receipt=None, conflict_policy='reject'):
    if cutoff.tzinfo is None:
        raise ValueError('known-at cutoff must include a timezone')
    if bool(archive_prefix) != bool(receipt):
        raise ValueError('archive prefix requires a separately reviewed dated receipt')
    selected, rejected, frames = [], [], []
    for path in sorted(root.glob(f'*_{symbol}.parquet')):
        before = path.stat()
        info = {'path': str(path), 'ctime': iso(before.st_ctime),
                'mtime': iso(before.st_mtime), 'mtime_ns': before.st_mtime_ns, 'size': before.st_size}
        if before.st_ctime > cutoff.timestamp() or before.st_mtime > cutoff.timestamp():
            rejected.append(info)
            continue
        frame = read_frame(path, cutoff)
        info['sha256'] = sha256(path)
        after = path.stat()
        if (before.st_ctime_ns, before.st_mtime_ns, before.st_size) != (after.st_ctime_ns, after.st_mtime_ns, after.st_size):
            raise ValueError(f'source changed during capture: {path}')
        selected.append(info)
        frames.append(frame)
    if conflict_policy not in {'reject', 'latest_mtime'}:
        raise ValueError('unsupported source conflict policy')
    order = sorted(range(len(frames)), key=lambda i: (selected[i]['mtime_ns'], selected[i]['path']))
    daily = pd.concat([frames[i] for i in order]).sort_index(kind='stable') if frames else pd.DataFrame()
    prefix = read_frame(archive_prefix, cutoff) if archive_prefix else None
    if prefix is not None and not daily.empty:
        daily = daily.loc[daily.index > prefix.index.max()]
    duplicate_rows = daily.loc[daily.index.duplicated(keep=False)]
    conflicts = (duplicate_rows.groupby(level=0).nunique(dropna=False).gt(1).any(axis=1)
                 if not duplicate_rows.empty else pd.Series(dtype=bool))
    conflict_count = int(conflicts.sum())
    duplicate_count = int(daily.index.duplicated().sum())
    if conflict_count and conflict_policy == 'reject':
        raise ValueError(f'daily sources contain {conflict_count} conflicting timestamps')
    # Equal duplicate rows collapse losslessly. Conflicting versions require
    # an explicit policy based only on modification times known by cutoff.
    daily = daily.loc[~daily.index.duplicated(keep='last')]
    archive = None
    frame = daily
    if archive_prefix:
        # The retained stitched prefix owns overlaps; later inputs only extend
        # its end, rather than replacing any historical feature bars.
        suffix = daily.loc[daily.index > prefix.index.max()] if not daily.empty else daily
        frame = pd.concat([prefix, suffix]).sort_index()
        archive = {'path': str(archive_prefix), 'sha256': sha256(archive_prefix),
                   'receipt_path': str(receipt), 'receipt_sha256': sha256(receipt),
                   'receipt_status': 'requires_independent_verification'}
    dates = sorted({stamp.date().isoformat() for stamp in frame.index})
    result = {'schema': 'known-at-source-manifest/v2', 'symbol': symbol,
              'known_at': cutoff.isoformat(), 'selected_file_count': len(selected),
              'rejected_file_count': len(rejected), 'selected_files': selected,
              'rejected_files': rejected, 'archive_prefix': archive, 'rows': len(frame),
              'source_conflict_policy': conflict_policy,
              'source_precedence': 'archive_prefix_then_latest_known_mtime_then_lexical_path',
              'duplicate_rows_removed': duplicate_count, 'conflicting_timestamps': conflict_count,
              'first_timestamp': str(frame.index.min()) if len(frame) else None,
              'last_timestamp': str(frame.index.max()) if len(frame) else None,
              'observed_dates': dates,
              'limitations': ['Filesystem times are supporting evidence, not signed historical content attestations.',
                              'Observed dates do not by themselves establish complete intraday bar coverage.']}
    if frame_output:
        frame.to_parquet(frame_output)
        result.update(frame_path=str(frame_output), frame_sha256=sha256(frame_output))
    output.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--daily-root', type=Path, required=True)
    parser.add_argument('--symbol', required=True)
    parser.add_argument('--known-at', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--frame-output', type=Path)
    parser.add_argument('--archive-prefix', type=Path)
    parser.add_argument('--receipt', type=Path)
    parser.add_argument('--conflict-policy', choices=('reject', 'latest_mtime'), default='reject')
    args = parser.parse_args()
    result = build(args.daily_root, args.symbol,
                   datetime.fromisoformat(args.known_at.replace('Z', '+00:00')),
                   args.output, args.frame_output, args.archive_prefix, args.receipt, args.conflict_policy)
    print(json.dumps({key: result[key] for key in ('symbol', 'selected_file_count', 'rows', 'first_timestamp', 'last_timestamp')}))


if __name__ == '__main__':
    main()
