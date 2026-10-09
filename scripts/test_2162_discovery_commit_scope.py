"""#2162: discovery publication commit must validate only its own attempt.

``ralph_commit_discovery_publication`` (#1952) ran three ``IF EXISTS``
validations over *every* row of ``discovery_refresh_staging_batches``.  Failed
attempts never delete their staging payloads, so orphaned batches from older
attempts either collided with the new attempt (``duplicate item_key``) or made
the commit scan grow until it hit the publisher's 120 s statement timeout.

The PostgreSQL cases run with ``RALPH_TEST_PG=docker`` against a throwaway
``*_test`` database migrated by the real #1930 → #1952 → #2162 files through
``psql``.  Connection settings come from ``POSTGRES_HOST/PORT/USER/PASSWORD/DB``
(superuser, mirroring production where migrations run as ``postgres``).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import uuid

import pytest

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = [
    ROOT / "scripts" / "migrate_2026-09-15_1930_discovery_publication.sql",
    ROOT / "scripts" / "migrate_2026-09-16_1952_discovery_refresh_storage.sql",
    ROOT / "scripts" / "migrate_2026-10-09_2162_discovery_commit_scope.sql",
]
CLEANUP = ROOT / "scripts" / "migrations" / "2162_cleanup_orphaned_discovery_staging.sql"
WRITER_ROLE = "ralph_discovery_publication_writer"
HEX = "a" * 64


# --------------------------------------------------------------------------
# Static contract (always runs)
# --------------------------------------------------------------------------

def _commit_body(sql: str) -> str:
    return sql.split("CREATE OR REPLACE FUNCTION public.ralph_commit_discovery_publication", 1)[1] \
              .split("$$;", 1)[0]


def test_every_staging_scan_in_commit_is_attempt_scoped():
    body = _commit_body(MIGRATIONS[2].read_text())
    scans = body.split("FROM public.discovery_refresh_staging_batches")[1:]
    assert len(scans) >= 9, "expected every #1952 staging scan to be carried over"
    for scan in scans:
        # The scope predicate must appear in the same statement as the scan.
        statement = scan.split(";", 1)[0].split("IF EXISTS", 1)[0]
        assert "attempt_id = p_attempt_id" in statement, statement[:400]


def test_migration_preserves_definer_settings_and_writer_grants():
    sql = MIGRATIONS[2].read_text()
    for fn in ("ralph_commit_discovery_publication", "ralph_create_discovery_refresh_attempt"):
        header = sql.split(f"CREATE OR REPLACE FUNCTION public.{fn}", 1)[1].split("AS $$", 1)[0]
        assert "SECURITY DEFINER" in header
        assert "SET search_path = pg_catalog, public" in header
    assert "SET statement_timeout = '60s'" in sql
    assert "GRANT EXECUTE ON FUNCTION public.ralph_create_discovery_refresh_attempt" in sql
    assert "public.ralph_commit_discovery_publication(uuid,uuid,text,text,jsonb,jsonb,text)" in sql
    assert "TO ralph_discovery_publication_writer" in sql
    assert not re.search(r"^\s*VACUUM", sql, re.M | re.I)


def test_cleanup_keeps_vacuum_outside_the_transaction():
    sql = CLEANUP.read_text()
    vacuum = re.search(r"^\s*VACUUM", sql, re.M | re.I)
    commit = re.search(r"^\s*COMMIT;", sql, re.M | re.I)
    assert vacuum and commit and vacuum.start() > commit.start()


# --------------------------------------------------------------------------
# Isolated PostgreSQL
# --------------------------------------------------------------------------

def _env(name: str) -> str:
    return os.environ[name]


class _Pg:
    def __init__(self, dbname: str):
        import psycopg2

        self.dbname = dbname
        self.conn = psycopg2.connect(
            dbname=dbname, user=_env("POSTGRES_USER"), password=_env("POSTGRES_PASSWORD"),
            host=_env("POSTGRES_HOST"), port=int(_env("POSTGRES_PORT")),
        )
        self.conn.autocommit = True

    def sql(self, statement: str, params=None):
        with self.conn.cursor() as cur:
            cur.execute(statement, params)
            return cur.fetchall() if cur.description else None

    def one(self, statement: str, params=None):
        return self.sql(statement, params)[0][0]

    def as_writer(self, statement: str, params=None):
        """Run one call through the narrow capability role, in its own txn."""
        with self.conn.cursor() as cur:
            cur.execute("BEGIN")
            try:
                cur.execute(f"SET LOCAL ROLE {WRITER_ROLE}")
                cur.execute(statement, params)
                rows = cur.fetchall() if cur.description else None
                cur.execute("COMMIT")
                return rows
            except Exception:
                cur.execute("ROLLBACK")
                raise

    def psql_file(self, path: Path, *variables: str) -> subprocess.CompletedProcess:
        assert self.dbname.endswith("_test")
        args = ["psql", "-X", "-q", "-h", _env("POSTGRES_HOST"), "-p", _env("POSTGRES_PORT"),
                "-U", _env("POSTGRES_USER"), "-d", self.dbname, "-v", "ON_ERROR_STOP=1"]
        for variable in variables:
            args += ["-v", variable]
        result = subprocess.run(
            args + ["-f", str(path)],
            env={**os.environ, "PGPASSWORD": _env("POSTGRES_PASSWORD")},
            capture_output=True, text=True, timeout=120,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result


@pytest.fixture
def pg():
    if os.environ.get("RALPH_TEST_PG") != "docker":
        pytest.skip("run with RALPH_TEST_PG=docker for isolated PostgreSQL coverage")
    import psycopg2

    dbname = f"t2162_{uuid.uuid4().hex[:12]}_test"
    admin = psycopg2.connect(
        dbname=_env("POSTGRES_DB"), user=_env("POSTGRES_USER"),
        password=_env("POSTGRES_PASSWORD"), host=_env("POSTGRES_HOST"),
        port=int(_env("POSTGRES_PORT")),
    )
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f'CREATE DATABASE "{dbname}"')
    db = _Pg(dbname)
    for migration in MIGRATIONS:
        db.psql_file(migration)
    try:
        yield db
    finally:
        db.conn.close()
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')
        admin.close()


def _item(key: str, rank: int, *, firm: str = "F") -> dict:
    selector = {"account_size": "50000", "firm": firm, "goal": "eval", "product": "P",
                "plan": "std", "account_type": "eval", "drawdown_type": "eod",
                "platform": "nt", "instrument": "ES", "session": "rth"}
    return {
        "item_key": key, "winner_id": f"w-{key}", "rank": str(rank), "selector": selector,
        "item": {"candidate_id": key, "winner_id": f"w-{key}",
                 "objective": {"positive": True},
                 "product": {k: selector[k] for k in ("firm", "goal", "product", "plan",
                                                       "account_type", "drawdown_type", "platform")},
                 "strategy": {"instrument": "ES", "session": "rth"}},
    }


def _create(db: _Pg, key: str, *, items: int, batches: int, publication_id: str) -> str:
    return str(db.as_writer(
        "SELECT public.ralph_create_discovery_refresh_attempt(%s, 'rev', 'snap', %s, "
        "'2026-10-01T00:00:00Z', %s, %s, %s, %s::jsonb)",
        (key, HEX, HEX, items, batches, json.dumps({"publication_id": publication_id})),
    )[0][0])


def _stage(db: _Pg, attempt_id: str, batch_no: int, items: list[dict]) -> None:
    db.as_writer("SELECT public.ralph_stage_discovery_refresh_batch(%s::uuid, %s, %s::jsonb)",
                 (attempt_id, batch_no, json.dumps(items)))


def _orphan_attempt(db: _Pg, items: list) -> str:
    """Insert a still-`staging` attempt + batch the way a crashed commit leaves it.

    Written directly (superuser) so creating it does not trigger the #2162
    retirement path; this models orphans that already exist in production.
    """
    attempt_id = str(uuid.uuid4())
    db.sql(
        "INSERT INTO public.discovery_refresh_attempts (attempt_id, idempotency_key, source_revision, "
        "source_snapshot_id, source_snapshot_hash, data_as_of, inventory_hash, expected_item_count, "
        "expected_batch_count) VALUES (%s, %s, 'rev', 'snap', %s, '2026-09-20', %s, %s, 1)",
        (attempt_id, f"orphan-{attempt_id}", HEX, HEX, len(items)),
    )
    payload = json.dumps(items)
    db.sql(
        "INSERT INTO public.discovery_refresh_staging_batches (attempt_id, batch_no, items, item_count, batch_hash) "
        "VALUES (%s, 1, %s::jsonb, %s, %s)",
        (attempt_id, payload, len(items), hashlib.sha256(payload.encode()).hexdigest()),
    )
    return attempt_id


def _commit(db: _Pg, attempt_id: str, publication_id: str, *, items: int) -> str:
    manifest = db.one("SELECT public.ralph_discovery_refresh_manifest(%s::uuid)", (attempt_id,))
    population = {"candidate_count": str(items), "winner_inventory_count": str(items),
                  "published_winner_count": str(items), "winner_excluded_count": "0",
                  "accounted_winner_count": str(items), "scenario_excluded_count": "0",
                  "product_catalog_count": "1", "failed_count": "0", "unprocessed_count": "0",
                  "product_candidate_counts": {"F": items}}
    return str(db.as_writer(
        "SELECT public.ralph_commit_discovery_publication(%s::uuid, %s::uuid, 'discovery-evidence/v2', "
        "'account-fit-profitability/v1', %s::jsonb, %s::jsonb, %s)",
        (attempt_id, publication_id, json.dumps({"version": "account-fit-profitability/v1"}),
         json.dumps(population), manifest),
    )[0][0])


def _batches(db: _Pg, attempt_id: str) -> int:
    return db.one("SELECT count(*) FROM public.discovery_refresh_staging_batches WHERE attempt_id = %s",
                  (attempt_id,))


def _status(db: _Pg, attempt_id: str) -> str:
    return db.one("SELECT status FROM public.discovery_refresh_attempts WHERE attempt_id = %s",
                  (attempt_id,))


def test_commit_ignores_other_attempts_malformed_and_duplicate_staging(pg):
    publication_id = str(uuid.uuid4())
    attempt = _create(pg, "run-current", items=2, batches=1, publication_id=publication_id)
    _stage(pg, attempt, 1, [_item("k1", 1), _item("k2", 2)])
    # Orphans from failed attempts: same item_keys/ranks as the current
    # attempt (the 09-23 "duplicate item_key" era) and a malformed item.
    duplicate_orphan = _orphan_attempt(pg, [_item("k1", 1), _item("k2", 2)])
    malformed_orphan = _orphan_attempt(pg, [{"item_key": "", "rank": "x"}])

    assert _commit(pg, attempt, publication_id, items=2) == publication_id

    assert _status(pg, attempt) == "committed"
    assert _batches(pg, attempt) == 0
    assert pg.one("SELECT count(*) FROM public.discovery_publication_items WHERE publication_id = %s",
                  (publication_id,)) == 2
    # The commit validates and cleans only its own attempt.
    assert _status(pg, duplicate_orphan) == "staging" and _batches(pg, duplicate_orphan) == 1
    assert _status(pg, malformed_orphan) == "staging" and _batches(pg, malformed_orphan) == 1


def test_commit_still_rejects_its_own_malformed_and_duplicate_rows(pg):
    import psycopg2

    pub = str(uuid.uuid4())
    attempt = _create(pg, "run-dup", items=2, batches=1, publication_id=pub)
    _stage(pg, attempt, 1, [_item("k1", 1), _item("k1", 2)])
    with pytest.raises(psycopg2.Error, match="duplicate item_key"):
        _commit(pg, attempt, pub, items=2)

    pub = str(uuid.uuid4())
    attempt = _create(pg, "run-rank", items=2, batches=1, publication_id=pub)
    _stage(pg, attempt, 1, [_item("k1", 1), _item("k2", 1)])
    with pytest.raises(psycopg2.Error, match="duplicate positive ranks"):
        _commit(pg, attempt, pub, items=2)

    pub = str(uuid.uuid4())
    attempt = _create(pg, "run-bad", items=2, batches=1, publication_id=pub)
    bad = _item("k2", 2)
    bad["selector"]["firm"] = ""
    _stage(pg, attempt, 1, [_item("k1", 1), bad])
    with pytest.raises(psycopg2.Error, match="malformed publication items"):
        _commit(pg, attempt, pub, items=2)


def test_new_attempt_retires_superseded_attempts_and_deletes_their_batches(pg):
    old_pub = str(uuid.uuid4())
    old = _create(pg, "run-old", items=2, batches=1, publication_id=old_pub)
    _stage(pg, old, 1, [_item("k1", 1), _item("k2", 2)])
    failed = _create(pg, "run-failed", items=1, batches=1, publication_id=str(uuid.uuid4()))
    _stage(pg, failed, 1, [_item("k9", 1)])
    pg.as_writer("SELECT public.ralph_fail_discovery_refresh_attempt(%s::uuid, 'boom')", (failed,))
    # Creating `failed` already retired `old`.
    assert _status(pg, old) == "stale" and _batches(pg, old) == 0
    assert _status(pg, failed) == "failed" and _batches(pg, failed) == 1

    new_pub = str(uuid.uuid4())
    new = _create(pg, "run-new", items=2, batches=1, publication_id=new_pub)

    assert _status(pg, new) == "staging"
    # Terminal-but-uncommitted payloads are dead weight; they are removed too.
    assert _batches(pg, failed) == 0 and _status(pg, failed) == "failed"
    row = pg.sql("SELECT finished_at IS NOT NULL, failure_code, failure_detail "
                 "FROM public.discovery_refresh_attempts WHERE attempt_id = %s", (old,))[0]
    assert row[0] is True and row[1] == "superseded" and failed in row[2]
    # The superseded attempt is fenced: it can no longer stage or commit.
    import psycopg2
    with pytest.raises(psycopg2.Error, match="not staging"):
        _stage(pg, old, 1, [_item("k1", 1), _item("k2", 2)])

    # Idempotent resume of the newest run returns it without retiring it, and
    # the cleanup flag does not leak to the rest of the caller's transaction.
    with pg.conn.cursor() as cur:
        cur.execute("BEGIN")
        cur.execute(f"SET LOCAL ROLE {WRITER_ROLE}")
        cur.execute(
            "SELECT public.ralph_create_discovery_refresh_attempt('run-new', 'rev', 'snap', %s, "
            "'2026-10-01T00:00:00Z', %s, 2, 1, %s::jsonb)",
            (HEX, HEX, json.dumps({"publication_id": new_pub})))
        assert str(cur.fetchone()[0]) == new
        cur.execute("SELECT current_setting('ralph.discovery_storage_cleanup', true)")
        assert cur.fetchone()[0] in (None, "", "off")
        cur.execute("COMMIT")
    assert _status(pg, new) == "staging"
    _stage(pg, new, 1, [_item("k1", 1), _item("k2", 2)])
    assert _commit(pg, new, new_pub, items=2) == new_pub


def test_creating_a_new_attempt_retires_preexisting_orphans(pg):
    orphan = _orphan_attempt(pg, [_item("k1", 1)])
    new = _create(pg, "run-after-orphans", items=1, batches=1, publication_id=str(uuid.uuid4()))
    assert _status(pg, orphan) == "stale" and _batches(pg, orphan) == 0
    assert _status(pg, new) == "staging"


def test_one_time_cleanup_spares_newest_and_recently_written_attempts(pg):
    old_a = _orphan_attempt(pg, [_item("a", 1)])
    old_b = _orphan_attempt(pg, [_item("b", 1)])
    recent = _orphan_attempt(pg, [_item("r", 1)])
    newest = _orphan_attempt(pg, [_item("n", 1)])
    # Age the two old orphans and their batches past the idle window.  The
    # DELETE-guard trigger only covers UPDATE/DELETE of batches, so disable
    # the triggers just for this fixture surgery.
    pg.sql("ALTER TABLE public.discovery_refresh_staging_batches DISABLE TRIGGER USER")
    pg.sql("ALTER TABLE public.discovery_refresh_attempts DISABLE TRIGGER USER")
    pg.sql("UPDATE public.discovery_refresh_attempts SET created_at = now() - interval '2 days' "
           "WHERE attempt_id IN (%s, %s, %s)", (old_a, old_b, recent))
    pg.sql("UPDATE public.discovery_refresh_staging_batches SET created_at = now() - interval '2 days' "
           "WHERE attempt_id IN (%s, %s)", (old_a, old_b))
    pg.sql("ALTER TABLE public.discovery_refresh_staging_batches ENABLE TRIGGER USER")
    pg.sql("ALTER TABLE public.discovery_refresh_attempts ENABLE TRIGGER USER")

    # Dry run reports but changes nothing.
    pg.psql_file(CLEANUP, "dry_run=1")
    assert all(_batches(pg, a) == 1 for a in (old_a, old_b, recent, newest))

    pg.psql_file(CLEANUP)
    assert _status(pg, old_a) == "stale" and _batches(pg, old_a) == 0
    assert _status(pg, old_b) == "stale" and _batches(pg, old_b) == 0
    assert _status(pg, recent) == "staging" and _batches(pg, recent) == 1
    assert _status(pg, newest) == "staging" and _batches(pg, newest) == 1
