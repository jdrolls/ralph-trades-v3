#!/usr/bin/env python3
"""
Migration v5.2 - Winner Name Suffix (issue #348)

Appends a deterministic 4-char hex suffix (derived from md5(winner_id::text))
to every row in `winners` whose name is not already suffixed. Optionally
performs a conservative anchored rewrite of `prop_farm_accounts.notes`
where the legacy name appears as a header token at the start of the field.

Idempotent:
- Skips winners whose name already matches `-[0-9a-f]{4}$`
- Notes-backfill only rewrites at start-of-string with `(` or ` strategy.` follower
- `--dry-run` reports affected rows without writing

Usage:
    # Local dry-run (against engine venv connected to dora)
    python3 scripts/migrate_v5-2_winner_name_suffix.py --dry-run

    # Apply (winners only)
    python3 scripts/migrate_v5-2_winner_name_suffix.py --apply

    # Apply with notes-backfill (requires explicit operator confirmation)
    python3 scripts/migrate_v5-2_winner_name_suffix.py --apply --backfill-notes

The Postgres equivalent of `suffix_for_winner_id(id)` is:
    lower(substring(md5(id::text) for 4))
This invariant was verified against dora 2026-05-21 (see test_namer.py).
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

# Make engine/src importable when invoked from the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine"))

from sqlalchemy import text

from src.database.connection import get_db  # noqa: E402
from src.utils.namer import suffix_for_winner_id  # noqa: E402

SUFFIX_RE = re.compile(r"-[0-9a-f]{4}$")


def winners_needing_suffix(db) -> list[tuple[str, str]]:
    """Return [(winner_id, current_name), ...] for rows that don't already have a suffix."""
    rows = db.execute(
        text(
            """
            SELECT id::text, name
            FROM winners
            WHERE name IS NOT NULL
              AND name !~ '-[0-9a-f]{4}$'
            ORDER BY created_at
            """
        )
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


def apply_winner_suffix(db, dry_run: bool) -> dict:
    """Append `-xxxx` suffix to every un-suffixed winners.name row."""
    targets = winners_needing_suffix(db)
    print(f"[winners] {len(targets)} rows need suffixing")
    if dry_run:
        # Show a representative sample.
        for wid, name in targets[:5]:
            new_name = f"{name}-{suffix_for_winner_id(wid)}"
            print(f"  {name:30s} -> {new_name}")
        if len(targets) > 5:
            print(f"  ... and {len(targets) - 5} more")
        return {"targets": len(targets), "applied": 0}

    applied = 0
    for wid, name in targets:
        new_name = f"{name}-{suffix_for_winner_id(wid)}"
        if len(new_name) > 255:
            raise RuntimeError(
                f"new name {new_name!r} exceeds varchar(255) — refusing to truncate"
            )
        db.execute(
            text("UPDATE winners SET name = :n WHERE id = CAST(:wid AS uuid)"),
            {"n": new_name, "wid": wid},
        )
        applied += 1
    db.commit()
    print(f"[winners] applied {applied} updates")
    return {"targets": len(targets), "applied": applied}


def notes_candidates(db) -> list[tuple[str, str, str]]:
    """Find `prop_farm_accounts.notes` rows whose header token matches a known winner name.

    Returns [(account_name, current_notes, candidate_new_notes), ...].

    Conservative: only matches at start-of-string with ` (` or ` strategy.` follower.
    Mid-prose mentions of names are left untouched.
    """
    rows = db.execute(
        text(
            """
            SELECT account_name, notes
            FROM prop_farm_accounts
            WHERE notes IS NOT NULL
              AND notes <> ''
            ORDER BY account_name
            """
        )
    ).fetchall()

    # Pull the full winners map so we can match the longest name first.
    winners_rows = db.execute(
        text("SELECT name FROM winners WHERE name IS NOT NULL ORDER BY length(name) DESC")
    ).fetchall()
    # Strip suffixes if any (post-winners-migration calls can see suffixed names).
    legacy_names = {SUFFIX_RE.sub("", row[0]) for row in winners_rows}

    candidates: list[tuple[str, str, str]] = []
    for account_name, notes in rows:
        # Match longest legacy name at start, followed by ` (` or ` strategy.`
        matched = None
        for legacy in sorted(legacy_names, key=len, reverse=True):
            if not legacy:
                continue
            anchor_paren = f"{legacy} ("
            anchor_strat = f"{legacy} strategy."
            if notes.startswith(anchor_paren) or notes.startswith(anchor_strat):
                matched = legacy
                break
        if not matched:
            continue

        # Locate the winner row for this legacy root. Either it's already suffixed
        # (post-apply) and we read it directly, or it's still raw (pre-apply / dry-run)
        # and we project the suffix using the same function the winners migration uses.
        suffixed_row = db.execute(
            text(
                """
                SELECT name
                FROM winners
                WHERE name LIKE :prefix
                LIMIT 1
                """
            ),
            {"prefix": f"{matched}-%"},
        ).fetchone()
        if suffixed_row:
            new_first_token = suffixed_row[0]
        else:
            raw_row = db.execute(
                text(
                    """
                    SELECT id::text
                    FROM winners
                    WHERE name = :nm
                    ORDER BY created_at DESC
                    LIMIT 1
                    """
                ),
                {"nm": matched},
            ).fetchone()
            if not raw_row:
                continue
            new_first_token = f"{matched}-{suffix_for_winner_id(raw_row[0])}"
        new_notes = new_first_token + notes[len(matched) :]
        if new_notes == notes:
            continue
        candidates.append((account_name, notes, new_notes))

    return candidates


def apply_notes_backfill(db, dry_run: bool) -> dict:
    candidates = notes_candidates(db)
    print(f"[notes] {len(candidates)} prop_farm_accounts.notes rows match anchored pattern")
    for account_name, old, new in candidates:
        head_old = old.splitlines()[0][:80]
        head_new = new.splitlines()[0][:80]
        print(f"  {account_name}: {head_old!r}")
        print(f"     -> {head_new!r}")
    if dry_run:
        return {"candidates": len(candidates), "applied": 0}

    applied = 0
    for account_name, _old, new in candidates:
        db.execute(
            text(
                "UPDATE prop_farm_accounts SET notes = :n WHERE account_name = :a"
            ),
            {"n": new, "a": account_name},
        )
        applied += 1
    db.commit()
    print(f"[notes] applied {applied} updates")
    return {"candidates": len(candidates), "applied": applied}


def verify_postmigration(db) -> bool:
    """Post-apply sanity probes — match ISC-12/13/14/15.

    Returns True if every probe passes. False on ANY violation so the caller
    can fail loudly (silent-failure-hunter F1 from PR #354 review).

    ISC-13 (collision count) is the only soft probe — the 4-char hex suffix
    has a small birthday-paradox residual within shared (adj,noun) buckets;
    on the 15K-winner corpus the theoretical expectation is ~1.83 and we
    accept up to 5 without failing (follow-up tracks per-bucket disambiguation).
    """
    print("\n[verify] post-migration probes:")
    ok = True
    unsuffixed = db.execute(
        text("SELECT COUNT(*) FROM winners WHERE name IS NOT NULL AND name !~ '-[0-9a-f]{4}$'")
    ).scalar()
    total = db.execute(text("SELECT COUNT(*) FROM winners WHERE name IS NOT NULL")).scalar()
    distinct = db.execute(
        text("SELECT COUNT(DISTINCT name) FROM winners WHERE name IS NOT NULL")
    ).scalar()
    maxlen = db.execute(
        text("SELECT MAX(LENGTH(name)) FROM winners WHERE name IS NOT NULL")
    ).scalar()
    collisions = total - distinct
    print(f"  total winners (named): {total}")
    print(f"  unsuffixed remaining:  {unsuffixed}  (ISC-12 = 0)")
    print(f"  distinct names:        {distinct}")
    print(f"  name collisions:       {collisions}  (ISC-13 <= 5)")
    print(f"  max name length:       {maxlen}      (ISC-15 <= 30)")

    if unsuffixed:
        print(f"  [FAIL] ISC-12: {unsuffixed} winners still un-suffixed")
        ok = False
    if collisions > 5:
        print(f"  [FAIL] ISC-13: {collisions} collisions exceeds birthday-paradox tolerance (5)")
        ok = False
    if maxlen is not None and maxlen > 30:
        print(f"  [FAIL] ISC-15: max name length {maxlen} > 30")
        ok = False

    # ISC-14: spot-check Python suffix == Postgres suffix
    sample = db.execute(
        text(
            """
            SELECT id::text, name,
                   lower(substring(md5(id::text) for 4)) AS pg_suffix
            FROM winners
            WHERE name ~ '-[0-9a-f]{4}$'
            ORDER BY random()
            LIMIT 5
            """
        )
    ).fetchall()
    for wid, name, pg_suffix in sample:
        py_suffix = suffix_for_winner_id(wid)
        actual_suffix = name.rsplit("-", 1)[1]
        agree = (py_suffix == pg_suffix == actual_suffix)
        print(f"  {wid} {name} py={py_suffix} pg={pg_suffix} actual={actual_suffix} ok={agree}")
        if not agree:
            print(f"  [FAIL] ISC-14: suffix mismatch on {wid}")
            ok = False
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill winners.name with winner_id hash suffix")
    parser.add_argument("--dry-run", action="store_true", help="Report affected rows without writing")
    parser.add_argument("--apply", action="store_true", help="Apply the winners suffix update")
    parser.add_argument(
        "--backfill-notes",
        action="store_true",
        help="Also rewrite anchored name tokens in prop_farm_accounts.notes",
    )
    args = parser.parse_args()

    if not args.dry_run and not args.apply:
        parser.error("must pass --dry-run or --apply")

    dry_run = args.dry_run

    verify_ok = True
    with get_db() as db:
        winner_stats = apply_winner_suffix(db, dry_run=dry_run)
        notes_stats: dict | None = None
        if args.backfill_notes or dry_run:
            notes_stats = apply_notes_backfill(db, dry_run=dry_run)
        if args.apply:
            verify_ok = verify_postmigration(db)

    print("\nsummary:")
    print(f"  winners: targets={winner_stats['targets']} applied={winner_stats['applied']}")
    if notes_stats is not None:
        print(
            f"  notes:   candidates={notes_stats['candidates']} applied={notes_stats['applied']}"
        )
    if args.apply and not verify_ok:
        print("  [FAIL] post-migration verification reported violations — see above")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
