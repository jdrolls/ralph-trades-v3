# 07 — Add New Firm Runbook

**Purpose:** repeatable process to add a new prop firm (e.g., TopStep, Earn2Trade, Elite Trader Funding) to the scoring system, leaderboard, and live-trading pipeline.

**Time estimate:** 2–6 hours (depending on rule complexity) + 1–3 days of wall-clock for backfill.

**Prerequisites:** `docs/prop-farming/06-FIRM-SCORING-PRD.md` deployed (Phase 3 complete).

---

## Phase A — Research (pre-code, 1–4 h)

Before touching code, answer all of these. Half the cost of adding a firm is reading 20 pages of marketing copy to extract 10 numbers.

### A.1 Account structure
- [ ] What account sizes are offered? (25K, 50K, 75K, 100K, 150K, 200K, 300K?)
- [ ] What is the **profit target** for each size?
- [ ] What is the **trailing drawdown** (or static MLL)?
- [ ] **Drawdown type:** intraday (`intraday`) or end-of-day (`eod`)?
- [ ] Is there a **daily loss limit**? If yes, how much per size?
- [ ] **Max contracts** during evaluation and during PA/funded?
- [ ] **Progressive scaling rules** in funded? (e.g., "start with 1 contract, +1 per $1,000 profit")
- [ ] Are **minis and micros of the same instrument** allowed simultaneously? (Tradeify says no.)
- [ ] **Suspended instruments** at this firm? (Metals have been suspended industry-wide before.)

### A.2 Pass rules
- [ ] **Consistency rule during eval?** What threshold? (0.40 means no single day > 40% of total.)
- [ ] **Consistency rule during PA/funded?** Same threshold or different?
- [ ] **Minimum trading days** before pass?
- [ ] **Minimum profitable days**?
- [ ] **Drawdown locking rule** in funded? (e.g., "locks at start + $100", "locks at $3K profit", "never locks")

### A.3 Payout structure
- [ ] **First payout split** (1.0 = 100%, 0.9 = 90%, 0.8 = 80%)
- [ ] **First payout cap** (e.g., "50% of profit up to $1,250")
- [ ] **Subsequent payouts split**
- [ ] **Qualifying days before first payout**
- [ ] **Minimum daily profit to qualify a day**

### A.4 Cost structure
- [ ] **Eval fee per size** (monthly or one-time)
- [ ] **Activation fee per size** (one-time, when passing to funded)
- [ ] **Monthly funded cost** (if any)
- [ ] **Reset fee** (in-eval reset cost)
- [ ] **Total cost to funded** = eval + activation + first month
- [ ] **Max concurrent accounts** allowed

### A.5 Operational
- [ ] **Broker** (Rithmic, CQG, Tradovate)?
- [ ] **Algorithmic trading allowed**? ("no algos" firms are non-starters.)
- [ ] **Copy trading allowed**? Same-account? Cross-firm?
- [ ] **News trading restrictions**?
- [ ] **Payment processor** (PayPal, Wise, wire)? Matters for US residents.

### A.6 Document the source

Create `docs/prop-farming/firms/{firm}.md` with:
- Link to firm's official rule doc
- Screenshot of rule summary page (rules change; preserve the snapshot)
- Date captured
- Any ambiguous rules (email support, document the answer)

---

## Phase B — Code changes (1–2 h)

### B.1 Add FirmConfig

**File:** `engine/src/core/firm_configs.py`

1. Add a new `{FIRM}_ACCOUNTS` dict modeled on `BULENOX_ACCOUNTS`, with one `FirmConfig` per account size.
2. For every `FirmConfig`:
   - Set `firm_name` = lowercase canonical name (e.g., `"topstep"`)
   - Fill every field from Phase A research
   - Default unknowns **to the strictest reasonable value** (fail-closed), not zero
3. Add to `ALL_FIRM_CONFIGS`:
   ```python
   ALL_FIRM_CONFIGS = {
       "apex": APEX_ACCOUNTS,
       "tradeify": TRADEIFY_SELECT_ACCOUNTS,
       "bulenox": BULENOX_ACCOUNTS,
       "mffu": MFFU_ACCOUNTS,
       "lucid": LUCIDFLEX_ACCOUNTS,
       "topstep": TOPSTEP_ACCOUNTS,  # NEW
   }
   ```
4. If the firm has a rule not expressible in existing `FirmConfig` fields, **add the field** — don't hack it into an unrelated one. Examples of past additions: `eval_consistency_threshold` vs `pa_consistency_threshold`, `payout_first_cap`.
5. If the firm's contract-compatibility rules differ from the default (e.g., mini+micro conflict), update `check_contract_compatibility()` with a firm-specific branch.

### B.2 Bump `CURRENT_SCORE_VERSION`

If the code change is **additive only** (new firm, no impact on existing firms), no version bump needed — existing rows remain valid.

If the change **modifies an existing firm's rules**, bump:
```python
# engine/src/core/firm_configs.py
CURRENT_SCORE_VERSION = 2  # was 1
```
This forces nightly sweep to re-score all existing rows for every firm.

### B.3 Write migration (only if firm-specific tables needed)

Most firms don't need their own tables — `winner_firm_scores` is keyed by `(winner_id, firm, account_size)`.

Exception: if the firm has a unique tracking need (e.g., Lucid needs `prop_farm_accounts` row to track account lifecycle), add a migration:
```bash
engine/migrations/add_{firm}_firm.sql
```

Mirror the style of `add_lucid_firm.sql`. Apply on VPS:
```bash
ssh ralph-live 'PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph \
  -f ~/live/ralph-trades-v3/engine/migrations/add_{firm}_firm.sql'
```

### B.4 Dashboard

**File:** `dashboard/src/app/prop-farm/page.tsx`

```typescript
const FIRMS = ['apex', 'tradeify', 'mffu', 'bulenox', 'lucid', 'topstep'] as const;

const FIRM_COLORS = {
  // ... existing ...
  topstep: 'bg-rose-500/20 text-rose-400 border-rose-500/30',
};
```

Pick a color not already in use. Current palette:
| Firm | Tailwind color |
|---|---|
| apex | blue |
| tradeify | purple |
| mffu | amber |
| bulenox | emerald |
| lucid | cyan |

Available: rose, orange, indigo, pink, teal, yellow, lime.

### B.5 CLAUDE.md / memory updates

- Add the firm's rules as a gotcha/pointer if any are non-obvious (e.g., "TopStep requires 10 days minimum").
- Update `MEMORY/` memory files with the new firm capability if you expect future sessions to need it.
- Do **not** duplicate what's in `docs/prop-farming/firms/{firm}.md`.

---

## Phase C — Deploy and backfill (wall-clock 1–3 days)

### C.1 Deploy code

```bash
# Deploy is git-only (#743): merge to main first, then pull on the boxes.
ssh ralph-live "cd ~/live/ralph-trades-v3 && git fetch origin main -q && git pull --ff-only origin main"
ssh ralph-discovery "cd ~/live/ralph-trades-v3 && git fetch origin main -q && git pull --ff-only origin main"

ssh ralph-live "systemctl --user restart ralph-api ralph-dashboard"
# Engine does NOT need restart for firm config changes — the scorer loads
# firm_configs.py fresh each run (picked up on ralph-discovery's next run).
```

Verify API sees the new firm:
```bash
curl -s https://ralph.rhds.dev/api/firms | jq '.'
```
(If `/api/firms` endpoint doesn't exist, skip — nightly sweep will populate regardless.)

### C.2 Kick backfill manually (don't wait for nightly)

Manual producers run from the same **pinned producer tree** as the nightly unit
(`~/ralph-worktrees/firm-score-producer`, a detached worktree at the active epoch's
`source_revision` — issue #2107, gotcha #124), never from the git-pull checkout.
`ensure-firm-score-producer-tree.sh` creates or repins it and links its
`engine/{.venv,data,.env}` back to the primary checkout; the source fence then checks
that tree. Running from `~/live/ralph-trades-v3` fails the fence after any engine merge.

```bash
ssh ralph-discovery 'set -eo pipefail; set -a; . ~/live/ralph-trades-v3/engine/.env; set +a
  ROW=$(PGPASSWORD="$POSTGRES_PASSWORD" psql -h "$POSTGRES_HOST" \
    -U "$POSTGRES_USER" -d "$POSTGRES_DB" -AtF "|" -c \
    "SELECT epoch_key, source_revision FROM economic_model_epoch_current_state WHERE state = '\''activated'\''")
  IFS="|" read -r ACTIVE_EPOCH ACTIVE_REVISION <<< "$ROW"
  test -n "$ACTIVE_EPOCH" && test -n "$ACTIVE_REVISION"
  P=~/ralph-worktrees/firm-score-producer
  ~/live/ralph-trades-v3/scripts/ensure-firm-score-producer-tree.sh \
    "$ACTIVE_REVISION" ~/live/ralph-trades-v3 "$P"
  ~/live/ralph-trades-v3/scripts/verify-firm-score-epoch-source.sh \
    "$ACTIVE_REVISION" "$P"
  tmux new-session -d -s firm-backfill \
  "cd $P/engine && \
   RALPH_CODE_REVISION=${ACTIVE_REVISION} .venv/bin/python ../scripts/firm_score_worker.py --run-mode manual \
     --target-epoch ${ACTIVE_EPOCH} \
     --firm topstep \
     --account-sizes 50000 \
     2>&1 | tee ~/logs/topstep-backfill-50k.log"'
```

Never reuse an example/base epoch name here: manual and scheduled producers
must name the exact active immutable epoch or fail closed.

Repeat for every account size the firm offers.

For a full-universe backfill (all firms, all sizes, all winners):
```bash
ssh ralph-discovery 'set -eo pipefail; set -a; . ~/live/ralph-trades-v3/engine/.env; set +a
  ROW=$(PGPASSWORD="$POSTGRES_PASSWORD" psql -h "$POSTGRES_HOST" \
    -U "$POSTGRES_USER" -d "$POSTGRES_DB" -AtF "|" -c \
    "SELECT epoch_key, source_revision FROM economic_model_epoch_current_state WHERE state = '\''activated'\''")
  IFS="|" read -r ACTIVE_EPOCH ACTIVE_REVISION <<< "$ROW"
  test -n "$ACTIVE_EPOCH" && test -n "$ACTIVE_REVISION"
  P=~/ralph-worktrees/firm-score-producer
  ~/live/ralph-trades-v3/scripts/ensure-firm-score-producer-tree.sh \
    "$ACTIVE_REVISION" ~/live/ralph-trades-v3 "$P"
  ~/live/ralph-trades-v3/scripts/verify-firm-score-epoch-source.sh \
    "$ACTIVE_REVISION" "$P"
  tmux new-session -d -s firm-backfill-all \
  "cd $P/engine && \
   RALPH_CODE_REVISION=${ACTIVE_REVISION} .venv/bin/python ../scripts/backfill_firm_scores.py \
     --target-epoch ${ACTIVE_EPOCH} 2>&1 | \
   tee ~/logs/firm-backfill-full.log"'
```

Watch progress:
```bash
ssh ralph-discovery 'tail -f ~/logs/topstep-backfill-50k.log'
```

### C.3 Wait and verify

```bash
ssh ralph-live 'PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c "
  SELECT
    firm,
    account_size,
    COUNT(*) AS scored,
    COUNT(*) FILTER (WHERE contract_compatible = true) AS compatible,
    COUNT(*) FILTER (WHERE eval_pass_rate >= 0.5) AS eval_pass,
    COUNT(*) FILTER (WHERE error_message IS NOT NULL) AS errors
  FROM winner_firm_scores
  WHERE firm = '\''topstep'\''
  GROUP BY firm, account_size
  ORDER BY account_size;
"'
```

Expected after backfill: `scored` equals `SELECT COUNT(*) FROM winners WHERE status != 'archived' AND winner_mode IS NOT NULL`.

---

## Phase D — Validation

### D.1 Spot-check a known strategy

Pick 5 winners with strong Apex scores and a rule you know should matter for this firm (e.g., ORB strategies on Tradeify with 40% consistency — expect poor pass rates).

```bash
ssh ralph-live 'PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -c "
  SELECT w.id::text::varchar(8) AS id, st.name, w.instrument_id,
         w.apex_potential_score AS apex,
         wfs.eval_pass_rate AS {firm}_pass,
         wfs.eval_score AS {firm}_score
  FROM winners w
  JOIN strategy_types st ON w.strategy_type_id = st.id
  JOIN winner_firm_scores wfs ON wfs.winner_id = w.id AND wfs.firm = '\''topstep'\''
  WHERE w.apex_potential_score > 50
  ORDER BY w.apex_potential_score DESC
  LIMIT 5;
"'
```

Confirm the firm's known "bad fits" actually score low — if an ORB strategy scores 90% on a 40%-consistency firm, something is wrong in `FirmConfig` or the sim wrapper.

### D.2 Dashboard visual check

1. Open https://ralph.rhds.dev/prop-farm
2. Select the new firm from the dropdown
3. Verify:
   - Leaderboard renders (no 500, no empty)
   - Color badge matches the one you added
   - Coverage stats show ~100%
   - "Pending" count is near 0
4. Open `/leaderboard?firm={firm}` and verify same

### D.3 Nightly sweep handoff

Watch the next nightly run's journal:
```bash
ssh ralph-discovery 'journalctl --user -u ralph-firm-score -f'
```

Expected first-run-after-add behavior: scorer finds 0 unscored rows for the new firm (backfill covered them), skips quickly, reports `scored=0, errors=0`.

---

## Phase E — Document and close out

### E.1 Update the firm-comparison doc

Add a row to `docs/prop-farming/03-FIRM-COMPARISON.md`:
| Firm | Eval Cost | Activation | Monthly | Target | DD | DD Type | Consistency | Max Contracts | Notes |

### E.2 Update INDEX

If needed, add a link in `docs/prop-farming/00-INDEX.md`.

### E.3 Commit

```bash
git add engine/src/core/firm_configs.py \
        dashboard/src/app/prop-farm/page.tsx \
        engine/migrations/add_topstep_firm.sql \
        docs/prop-farming/firms/topstep.md \
        docs/prop-farming/03-FIRM-COMPARISON.md

git commit -m "feat: add TopStep as 6th prop firm"
```

---

## Rollback

If the firm config has a bug that's producing nonsense scores:

1. **Do NOT truncate `winner_firm_scores`** — other firms' rows are fine.
2. Delete only the buggy firm's rows:
   ```sql
   DELETE FROM winner_firm_scores WHERE firm = 'topstep';
   ```
3. Revert the code change: `git revert <commit>`.
4. Redeploy.
5. If the firm should stay but rules need fixing: fix the config, bump `CURRENT_SCORE_VERSION` so nightly sweep re-scores.

---

## Existing-account live deployment pattern

When adding a newly purchased eval account for an already-supported firm, do **not** create a new `sim_accounts` row if the operator says the account will copy-trade from an existing CrossTrade/NinjaTrader sim master. Reuse that `sim_accounts.id`, insert a new lifecycle row in `prop_farm_accounts`, and enable or upsert the selected winner in `live_strategies`.

Example: Bulenox account `BX103090-04` copy-trading from `SimCT-Bulenox-1`:

```sql
BEGIN;

-- Preserve historical blown/closed rows. Do not rewrite old account rows.
UPDATE sim_accounts
SET tradovate_account_id = 'BX103090-04!Bulenox!',
    updated_at = NOW()
WHERE name = 'SimCT-Bulenox-1';

INSERT INTO prop_farm_accounts
  (firm, account_name, account_size, drawdown_type, winner_id, sim_account_id,
   strategy_type, instrument, status, eval_cost, eval_start_date, current_balance,
   high_water_mark, notes)
VALUES
  ('bulenox', 'BX103090-04', 50000, 'trailing',
   '<winner_uuid>', <existing_sim_account_id>,
   '<strategy_type>', '<instrument_id>', 'eval', 43.00, CURRENT_DATE, 50000.00,
   50000.00,
   '<Winner Name> (<instrument> <strategy> <tf> <contracts>x). Copy-trades from SimCT-Bulenox-1.');

INSERT INTO live_strategies
  (winner_id, sim_account_id, is_enabled, contract_size, max_positions,
   trading_days, daily_loss_limit, max_drawdown)
VALUES
  ('<winner_uuid>', <existing_sim_account_id>, TRUE, <contract_size>, 1,
   'Mon,Tue,Wed,Thu,Fri', 500, 2000)
ON CONFLICT (winner_id, sim_account_id) DO UPDATE SET
  is_enabled = TRUE,
  contract_size = EXCLUDED.contract_size,
  max_positions = EXCLUDED.max_positions,
  trading_days = EXCLUDED.trading_days,
  daily_loss_limit = EXCLUDED.daily_loss_limit,
  max_drawdown = EXCLUDED.max_drawdown,
  orphan_quarantined_at = NULL,
  updated_at = NOW();

COMMIT;
```

Verification checklist after the transaction:

```bash
# Dashboard/API backing data
curl -s 'http://localhost:4000/api/live/status' | jq '.strategies[] | select(.account=="SimCT-Bulenox-1")'
curl -s 'http://localhost:4000/api/prop-farm/accounts?firm=bulenox' | jq '.[] | select(.account_name=="BX103090-04")'

# Executor hot-reload / follower wiring
journalctl -u ralph-live --since '5 minutes ago' --no-pager | grep -E 'strategy_change_detected|follower_accounts_loaded|strategies_loaded'
```

### Strategy attribution source of truth

For an active account, the current strategy is the enabled `live_strategies` row
on its `sim_account_id`; the similarly named columns on `prop_farm_accounts` are
denormalized lifecycle metadata and can drift after a seat rotation. Since #1381,
`GET /api/prop-farm/accounts` derives `winner_id`, `winner_name`, `strategy_type`,
and `instrument` from that enabled seat row. It falls back to the stored account
columns when no enabled row exists, and always preserves stored history for
`blown` and `closed` accounts because one sim seat can serve multiple account
generations.

When reconciling attribution, update active lifecycle rows only. Never bulk-copy
the current seat strategy into old rows, and never use a closed account's API
response as evidence for what the seat runs today.

Use `USD 43` rather than `$43` inside remote shell-transmitted SQL strings unless the here-doc is safely single-quoted on the remote host; otherwise shell expansion can silently drop the dollar sign and corrupt notes.

## Anti-patterns (things that have bitten us before)

- **Don't create a new sim account when the operator names an existing copy-trade master.** A new `SimCT-{firm}-N` row makes dashboards look right but the executor will trade the wrong NinjaTrader account.
- **Don't rewrite historical blown/closed prop-farm rows.** A new purchased eval gets a new `prop_farm_accounts` row even if it reuses the same sim master.
- **Don't trust API visibility alone.** Confirm `ralph-live` hot-reloaded and logged `follower_accounts_loaded` for the real account number.
- **Don't guess rule values.** Every field in `FirmConfig` that isn't explicitly documented by the firm should be flagged as an assumption in `docs/prop-farming/firms/{firm}.md`.
- **Don't add firm-specific logic inside `check_contract_compatibility()` as an `if firm == "x"` chain.** Add the firm rule to `FirmConfig` as a new field and branch on the field.
- **Don't score a firm before confirming algorithmic trading is allowed.** TopStep in 2024 had brief algo restrictions; scoring pre-verification wastes compute and builds a leaderboard for a firm we can't actually deploy to.
- **Don't use firm-specific sim account names in the scorer.** The scorer is pure simulation; sim accounts are a live-deployment concern (`prop_farm_accounts` table).
- **Don't forget 100K.** Our deployment strategy scales through account sizes; skipping 100K backfill creates an invisible capability gap.
- **Don't score metals during suspension.** Check `suspended_instruments` set; the sim should return `contract_compatible=false` for those.

---

## Checklist — copy this into the commit message / PR description

```
## New Firm: {firm_name}

### Research
- [ ] Account sizes documented
- [ ] Profit targets + drawdowns captured
- [ ] Consistency rules captured
- [ ] Payout structure captured
- [ ] Cost structure captured
- [ ] Algo + copy-trade policies verified
- [ ] Source snapshot in docs/prop-farming/firms/{firm}.md

### Code
- [ ] FirmConfig dicts added per account size
- [ ] Added to ALL_FIRM_CONFIGS
- [ ] Contract compatibility override (if needed)
- [ ] Dashboard FIRMS array + color
- [ ] Migration (if tables needed) applied on VPS

### Validation
- [ ] Backfill completed: scored == non-archived winner count
- [ ] Spot-check 5 known strategies — scores make sense
- [ ] Dashboard leaderboard renders + coverage near 100%
- [ ] Nightly sweep ran once, reports 0 unscored

### Docs
- [ ] 03-FIRM-COMPARISON.md updated
- [ ] 00-INDEX.md updated if needed
- [ ] CLAUDE.md gotcha added if firm has non-obvious rule
```
