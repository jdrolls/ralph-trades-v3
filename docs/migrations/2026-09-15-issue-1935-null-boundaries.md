# Issue #1935: null discovery boundaries

The supplied evidence (`before.jsonl`, SHA-256
`87e21d487088c0c270958a5c1eed945792d9b9518f77b4cb84d19a896aea10d0`) contains
two PA winners with `edge_status=discovered`, zero seats and zero bench rows,
and null immutable discovery provenance. The exact rows are:

| winner | run | strategy / instrument |
| --- | --- | --- |
| `67444abc-e955-495c-80f3-9f782f9be53b` | `0b1bb9f1-507c-4864-a617-7b5270a8f7ec` | `donchian` / `MES.v.0` |
| `d8850bb7-4085-40c5-b52e-8184ca5cad4e` | `d27dfa05-cc37-4ca0-9d6f-551d6974132c` | `stoch_pop` / `MYM.v.0` |

The legacy producer at commit `9fd5c062` populated `backtest_start` and
`backtest_end` from wall-clock dates, so those fields do not prove the
evaluated data boundary. The current producer has richer provenance, but that
does not repair these historical rows. The migration therefore archives both
rows and sets `assignment_eligible=false` with the explicit reason
`missing immutable discovery provenance`. It preserves edge verdict and appeal
fields and performs no `runs` write.

## Attended run

Review the exact manifest and evidence, then apply as the database owner:

```sh
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 \
  -f scripts/migrate_2026-09-15_issue_1935_null_boundaries.sql
```

The transaction takes a three-second lock timeout and a 30-second statement
timeout. It refuses wrong IDs, modes, strategies, instruments, non-null
boundaries or provenance, any seat/bench occupancy, or a partial prior receipt.
The append-only receipt table stores full before/after winner and run snapshots.
An exact rerun is a verified no-op; drift fails closed.

Isolated PostgreSQL validation is provided by
`scripts/test_issue_1935_null_boundaries.sh`.
