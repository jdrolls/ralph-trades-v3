"""Shared nt_executions copier-fill classification vocabulary (#1371).

Defined SUBTRACTIVELY on purpose. An allowlist of master-fill classifications silently
drops any class added later — that is precisely how ``matched_position_backfill``
(written by scripts/link_roundtrip_fills.py when it links a round-trip's second leg)
vanished from the #1057 monitor's denominator, halving it mid-session.
"""

MIRROR_CLASSIFICATION = "mirror"
NON_MASTER_FILL_CLASSIFICATIONS: tuple[str, ...] = (
    "mirror",
    "copy_path_canary_mirror",
    "pre_session_test",
    "possibly_external",
)


def _quoted_literals(classifications: tuple[str, ...]) -> str:
    """Return validated SQL literals for the fixed, internal vocabulary."""
    if any("'" in classification for classification in classifications):
        raise ValueError("copier fill classification must not contain a single quote")
    return ", ".join(f"'{classification}'" for classification in classifications)


# Evaluate this while importing so a future edit cannot make the SQL fragment unsafe.
_EXCLUDED_SQL_LITERALS = _quoted_literals(NON_MASTER_FILL_CLASSIFICATIONS)


def master_fill_predicate(column: str = "ne.classification") -> str:
    """Return the NULL-safe, subtractive predicate for strategy master fills."""
    return f"({column} IS NULL OR {column} NOT IN ({_EXCLUDED_SQL_LITERALS}))"
