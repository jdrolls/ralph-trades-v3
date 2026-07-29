# 16 — Per-Firm Tradable Instrument Matrix

> **Canonical source of truth for which instruments each prop firm can trade / pay out on.**
> Machine source: [`engine/src/core/firm_instrument_matrix.py`](../../engine/src/core/firm_instrument_matrix.py).
> The table below is **generated** from that module and drift-tested — do not hand-edit it.
> Issue: [#698](https://github.com/jdrolls/ralph-trades-v3/issues/698) · Epic: [#695](https://github.com/jdrolls/ralph-trades-v3/issues/695).

## Why this exists

A strategy can be technically valid yet **useless for a firm/account** if the instrument
is not tradable / payable there. Bench selection, archetype-coverage campaigns, and
L2→L3 promotion (epic #695) must **hard-exclude** instruments the target firm won't pay
out on — otherwise scarce verification capacity is burned on payout-risk landmines.

This matrix is the queryable answer. Future #695 work consumes it:

- **L2→L3 promotion diversity caps** call `is_payout_safe_excluded(firm, instrument)` to
  hard-exclude `disallowed` instruments for the target firm.
- **Archetype-coverage campaigns** call `is_tradable(firm, instrument)` to pick candidates
  valid for the target firm.
- **Dashboard** can surface per-firm availability / firm constraints.

## Design — respects the #440 doctrine

`engine/src/core/apex.py:1498` deliberately removed the old hardcoded
`APEX_V4_SUSPENDED` set: global instrument availability is **DB-driven via
`instruments.active`**, never a static constant that silently rots. This matrix honors
that and does **not** reintroduce a hardcoded global ban set:

| Layer | Authority | Effect |
|-------|-----------|--------|
| **Global backbone** | a dated snapshot of `instruments.active` | a globally-inactive instrument is `disallowed` for **every** firm (the engine produces no winners for it) |
| **Per-firm overrides** | evidence only (live-fill ground truth, published firm product lists, documented caveats) | `allowed` / `disallowed` / `caveat` cells with provenance; everything else resolves to `unknown` |

`unknown` is an **honest state, not a guess** — it means "globally tradable, but not yet
verified for this firm." Every non-`unknown` assertion carries provenance + an as-of date.

### Per-firm bans and how they are enforced (#1324)

A **per-firm `disallowed`** cell is the case `instruments.active` structurally cannot
express: the instrument is globally active and legal on *other* firms, but **this** firm
will not trade it. Tradeify carries no US treasury products — ZN is globally active and
trades fine elsewhere, yet on Tradeify every order is rejected with a max-qty-0 rule.

Because the SQL enforcement path cannot import Python, those cells are **materialized**
into the `firm_instrument_policy` table by
`scripts/migrate_2026-07-29_firm_instrument_policy.sql`, and read through the shared
`firm_instrument_block_reason(firm, instrument_id)` function:

| Ban type | Source of truth | SQL mirror |
|---|---|---|
| Global | `instruments.active = false` | the column itself |
| Per-firm | `FIRM_OVERRIDES` → `per_firm_disallowed_cells()` | `firm_instrument_policy` |

Both layers gate at two chokepoints: `promotion_cap_block_reason()` (bench → live
promotion) and `enrollCandidateIntoVerifiedFreeSeat()` / `--re-enroll` in
`scripts/refresh_bench.ts` (new bench assignment). A ban that is asserted in the matrix but
missing from the table is **unenforced**, which is exactly the #1324 bug — so
`engine/tests/test_firm_matrix_sql_equivalence.py` fails loud if the two ever diverge.
Absence of a row means *no known ban* (`unknown`), which does **not** block.

## The four states

| State | Glyph | Meaning | Consumer behavior |
|-------|-------|---------|-------------------|
| `allowed` | ✅ | tradable AND payable on this firm | `is_tradable` → True |
| `disallowed` | 🚫 | firm will not trade / pay out on it | `is_payout_safe_excluded` → True (hard-exclude) |
| `unknown` | ❔ | not yet verified for this firm | neither tradable nor hard-excluded — **surface for operator verification** |
| `caveat` | ⚠️ | tradable WITH a firm-specific restriction | inspect provenance before relying on it |

## The matrix

<!-- BEGIN GENERATED MATRIX (firm_instrument_matrix.py --render) -->
_Matrix as of 2026-06-20. Legend: ✅ allowed · 🚫 disallowed · ❔ unknown/needs-verification · ⚠️ caveat._

| Instrument | Family | apex | tradeify | bulenox | mffu | lucid | goat | blueguardian | blusky | tradeday |
|---|---|---|---|---|---|---|---|---|---|---|
| ES | indices | ❔ | ✅ | ✅ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| M2K | indices | ✅ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| MES | indices | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| MNQ | indices | ✅ | ✅ | ✅ | ❔ | ❔ | ✅ | ❔ | ❔ | ❔ |
| MYM | indices | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| NQ | indices | ❔ | ❔ | ✅ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| RTY | indices | ❔ | ✅ | ✅ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| YM | indices | ✅ | ✅ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| CL | energy | ✅ | ✅ | ✅ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| MCL | energy | ❔ | ❔ | ❔ | ❔ | ❔ | ✅ | ❔ | ❔ | ❔ |
| MNG | energy | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| NG | energy | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| QM | energy | ❔ | ✅ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| GC | metals | ✅ | ❔ | ✅ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| HG | metals | ✅ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| MGC | metals | ✅ | ❔ | ❔ | ❔ | ❔ | ✅ | ❔ | ❔ | ❔ |
| PL | metals | ✅ | ❔ | ✅ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| SI | metals | ✅ | ❔ | ✅ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| SIL | metals | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 |
| 6A | currencies | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| 6B | currencies | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| 6C | currencies | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| 6E | currencies | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 |
| 6J | currencies | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| 6S | currencies | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| M6A | currencies | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| M6E | currencies | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| SR3 | rates | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 |
| UB | rates | ❔ | 🚫 | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| ZB | rates | ❔ | 🚫 | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| ZF | rates | ❔ | 🚫 | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| ZN | rates | ❔ | 🚫 | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| ZT | rates | ❔ | 🚫 | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| ZC | agriculture | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| ZL | agriculture | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 |
| ZM | agriculture | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 |
| ZS | agriculture | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ | ❔ |
| ZW | agriculture | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 |
| MBT | crypto | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 |
| MET | crypto | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 | 🚫 |
<!-- END GENERATED MATRIX -->

### Provenance of the seeded cells (as of 2026-06-20)

- **🚫 disallowed** cells are the eight globally-inactive instruments (`instruments.active=f`
  on dora prod): `SIL, 6E, SR3, ZL, ZM, ZW, MBT, MET`. Disallowed for every firm because
  the engine produces no winners for them.
- **✅ allowed** cells come from two evidence sources:
  - **Live-fill ground truth** — a `role='live'` seat on the firm right now proves the
    instrument is tradable there. Derived from the **correct firm join**
    (`prop_farm_accounts.sim_account_id = live_strategies.sim_account_id`) on dora prod
    2026-06-20: apex: CL/M2K/MNQ/SI/YM · bulenox: CL/ES/GC/MNQ/NQ/PL/RTY/SI ·
    goat: MCL/MGC/MNQ · tradeify: CL/ES/MNQ/QM/RTY/YM. Payout-eligibility is *assumed*;
    operator should confirm payout rules for completeness.
  - **Apex metals re-enable** — GC/MGC/HG/PL on Apex: operator report (#698) +
    `instruments.active=t` + apex bench seats (Apex SI is additionally live). **This
    supersedes the long-stale "Apex metals suspended" claim** that was in `AGENTS.md`.
    Metals also appear **live** on bulenox (GC/PL/SI) and goat (MGC) — independent
    corroboration that the ban was stale fleet-wide.
- **❔ unknown** cells are globally-active instruments with no per-firm evidence yet. They are
  **not** auto-tradable and **not** auto-excluded — they are the operator's verification
  backlog (see "How to update").

> ⚠️ **Most cells are `unknown` by design.** This is the honest starting state. The matrix's
> value compounds as the operator confirms per-firm tradable/payout rules and converts
> `unknown` → `allowed`/`disallowed`/`caveat` with provenance.

## Auditing current seats against the matrix

The audit is **report-only — it never auto-disables a seat** (per the issue's acceptance
criterion). Run it against live DB state:

```bash
cd engine && python -m src.core.firm_instrument_matrix --audit
```

It buckets every live/pending/bench seat into:

- **🚫 disallowed** — seats on instruments the firm is known not to trade/pay out on
  (payout-risk landmines to remediate via a *separate* approval).
- **❔ unknown** — seats on instruments unverified for the firm (verification backlog).
- **— unattributed** — seats with no firm (sim/unassigned); cannot be matrixed.

**Snapshot of the audit as of 2026-06-20** (correct firm join): **0 disallowed** and
**0 unknown** attributed seats — every firm-attributed seat sits on an `allowed`
instrument, so there are **no current payout-risk landmines and no verification gaps among
attributed seats**. The remaining ~30 seat-groups are **unattributed** (sim/unassigned —
their `sim_account_id` maps to no `prop_farm_accounts` row), the bulk of the bench fleet.
Re-run the command for current numbers.

## How to update the matrix

When a prop firm changes its tradable instruments, **edit the Python module, not this doc**:

1. **Per-firm change** → edit `FIRM_OVERRIDES` in
   `engine/src/core/firm_instrument_matrix.py`. Add a cell as
   `"SYMBOL": (ALLOWED|DISALLOWED|CAVEAT, "provenance + date")`. **Never add an
   `allowed`/`disallowed` cell without real provenance** — leave it absent so it resolves to
   `unknown`.

   **Adding or removing a `DISALLOWED` cell is a two-file change.** It must also be seeded
   into `scripts/migrate_2026-07-29_firm_instrument_policy.sql` (or a successor migration),
   or the ban is inert — the matrix will report it while the gate keeps letting it through.
   Never `UPDATE firm_instrument_policy` by hand: the table is a materialized view of the
   Python matrix, and a re-apply re-asserts the seed over any manual edit.
   `test_sql_seed_matches_python_per_firm_disallowed` fails loud on drift in either direction.
2. **Global availability change** (an instrument turned on/off platform-wide) → that is the
   `instruments.active` flag in the DB (the #440 authority). Re-snapshot
   `_INSTRUMENTS_SNAPSHOT` and bump `AS_OF`.
3. **Regenerate this doc's table:**
   ```bash
   cd engine && python -m src.core.firm_instrument_matrix --render
   ```
   Paste the output between the `BEGIN/END GENERATED MATRIX` markers above.
4. **Verify no drift:**
   ```bash
   cd engine && pytest tests/test_firm_instrument_matrix.py
   ```
   `test_doc_matrix_snapshot_matches_render` fails if the embedded table is stale.

## Related

- Epic: [#695](https://github.com/jdrolls/ralph-trades-v3/issues/695) — pipeline-levels rebuild
  (`docs/prd/pipeline-levels-rebuild.md` §2.4, §8).
- #440 doctrine: `engine/src/core/apex.py:1498` — availability is DB-driven, never hardcoded.
- `engine/src/core/firm_configs.py` — the canonical firm roster + per-firm rule sets.
