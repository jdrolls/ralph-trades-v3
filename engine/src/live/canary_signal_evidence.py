"""Process-pinned evidence for the actual canary selfcheck signal call site.

This is observability, never an order or feature-policy decision. Unknown or
changed process provenance omits evidence rather than attributing it to HEAD.
"""
from __future__ import annotations

import logging
import importlib.util
from functools import lru_cache
import stat
import os
from pathlib import Path
import re
import subprocess


log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[3]


def capture_process_commit(root=ROOT):
    try:
        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(root), *args], text=True,
                stderr=subprocess.DEVNULL, timeout=5,
            ).strip()
        before = git("rev-parse", "HEAD")
        if git("status", "--porcelain", "--untracked-files=no"):
            raise ValueError("tracked checkout is dirty")
        if git("rev-parse", "HEAD") != before or not re.fullmatch(r"[0-9a-f]{40}", before):
            raise ValueError("checkout changed during process initialization")
        return before
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        log.warning("canary_process_provenance_unavailable: %s", exc)
        return None


# Captured while the executor imports its modules, never at post-market time.
PROCESS_COMMIT = capture_process_commit()


def exercised_signal_context(strategy, *, feature_name='canary_selfcheck', marker_path=Path('/tmp/ralph-live-artifact-state')):
    if not isinstance(feature_name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', feature_name):
        return None
    if strategy.role not in {'bench', 'test'} or strategy.executor_revision != 'canary':
        return None
    if not re.fullmatch(r'SimRalph-[1-9][0-9]*', strategy.broker_account_name or ''):
        return None
    try:
        # The deploy marker is owner-written in /tmp. Refuse symlinks, foreign
        # ownership and writable-by-others files rather than trusting the path.
        with os.fdopen(os.open(marker_path, os.O_RDONLY | os.O_NOFOLLOW), 'r') as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise ValueError('unsafe process marker ownership or permissions')
            raw_marker = source.read(4097)
            if len(raw_marker) > 4096:
                raise ValueError('oversized process marker')
        marker = dict(line.split('=', 1) for line in raw_marker.splitlines() if '=' in line)
        if (not PROCESS_COMMIT or marker.get('artifact_sha') != PROCESS_COMMIT
                or marker.get('checkout_sha') != PROCESS_COMMIT
                or marker.get('main_pid') != str(os.getpid())
                or marker.get('activation') != 'restart'):
            raise ValueError('missing matching process-bound restart receipt')
        return {
            'schema_version': 'executor-canary-signal/v1',
            'action': 'canary_signal_exercised',
            'feature_name': feature_name,
            'target_commit': PROCESS_COMMIT,
            'process_id': os.getpid(),
            'account': strategy.broker_account_name,
            'winner_id': str(strategy.winner_id),
            'instrument_id': getattr(strategy, 'winner_instrument_id', '') or strategy.instrument_id,
            'feed_instrument_id': strategy.instrument_id,
            'strategy_type_id': strategy.strategy_type_id,
            'contract_size': strategy.contract_size,
            'role': strategy.role,
        }
    except (OSError, ValueError) as exc:
        log.warning('canary_signal_provenance_unavailable: seat=%s reason=%s', strategy.id, exc)
        return None


@lru_cache(maxsize=1)
def _receipt_helpers():
    # Import only the canonical helper file; never add scripts/ to the executor's
    # module search path, where it could shadow a later broker/stdlib import.
    spec = importlib.util.spec_from_file_location('ralph_canary_receipts', ROOT / 'scripts/canary_rollout_common.py')
    if spec is None or spec.loader is None:
        raise ImportError('canonical canary receipt helpers unavailable')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def persist_signal_context(session, evidence):
    context = evidence.get('_canary_exercise')
    if context is None:
        return
    helpers = _receipt_helpers()
    detail = {
        **context,
        'decision_fingerprint': evidence['decision_fingerprint'],
        'candidate': evidence['candidate'],
        'source_window': evidence['source_window'],
        'source_bars': evidence['source_bars'],
        'strategy_snapshot': evidence['strategy_snapshot'],
    }
    receipt = helpers.executor_event_receipt(
        feature_name=context['feature_name'], phase='canary',
        live_strategy_id=evidence['live_strategy_id'], executor_revision='canary', detail=detail,
    )
    helpers.insert_executor_event(session, receipt)
