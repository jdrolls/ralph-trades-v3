#!/usr/bin/env python3
"""Per-strategy event correlation into incidents (issue #1781).

The 2026-09-02 reconciliation burst was filed as a dozen independent
per-strategy issues for what was one incident: when a reconciliation or
delivery pipeline breaks, every affected strategy trips its own alert within
minutes of each other. Filing one issue per subject buries the single root
cause under per-strategy noise and splits the remediation conversation
across a dozen threads.

This module implements #1781's "aggregate strongly correlated per-strategy
events into one incident, retaining the full affected-subject list": alert
fires of the same type whose subjects first fire within a tight time window
are one incident, and the incident carries every affected subject so the
filed issue states the full blast radius.

Pure correlation, no I/O: callers pass per-type ``(subject, first_fired)``
candidates read from alert_fires (or replayed from a fixture); this module
reads no clock, no database, no environment, so output is fully
deterministic and unit-testable.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True)
class Incident:
    """One correlated burst: an alert type, its time window, its subjects."""

    alert_type: str
    window_start: datetime
    window_end: datetime
    subjects: tuple[str, ...]


def correlate(
    candidates_by_type: dict[str, list[tuple[str, datetime]]],
    *,
    min_subjects: int = 5,
    cluster_gap: timedelta = timedelta(minutes=15),
) -> tuple[list[Incident], set[tuple[str, str]]]:
    """Group per-type candidate fires into incidents.

    For each alert type: sort ``(subject, first_fired)`` by first_fired, then
    split into clusters wherever the gap between consecutive first_fireds
    exceeds ``cluster_gap``. A cluster with at least ``min_subjects`` DISTINCT
    subjects becomes an :class:`Incident` whose window spans the members'
    first_fireds and whose subject list is sorted.

    Returns ``(incidents, absorbed)``: incidents sorted by window_start,
    plus the set of ``(alert_type, subject)`` keys absorbed into any incident
    (what the caller should NOT file as independent issues).
    """
    incidents: list[Incident] = []
    absorbed: set[tuple[str, str]] = set()

    for alert_type, candidates in candidates_by_type.items():
        ordered = sorted(candidates, key=lambda c: (c[1], c[0]))
        clusters: list[list[tuple[str, datetime]]] = []
        for candidate in ordered:
            if (
                clusters
                and candidate[1] - clusters[-1][-1][1] <= cluster_gap
            ):
                clusters[-1].append(candidate)
            else:
                clusters.append([candidate])

        for cluster in clusters:
            subjects = tuple(sorted({subject for subject, _ in cluster}))
            if len(subjects) < min_subjects:
                continue
            fired = [fired_at for _, fired_at in cluster]
            incidents.append(
                Incident(
                    alert_type=alert_type,
                    window_start=min(fired),
                    window_end=max(fired),
                    subjects=subjects,
                )
            )
            absorbed.update((alert_type, subject) for subject in subjects)

    incidents.sort(key=lambda incident: (incident.window_start, incident.alert_type))
    return incidents, absorbed
