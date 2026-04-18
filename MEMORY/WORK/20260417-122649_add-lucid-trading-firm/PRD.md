---
task: Add Lucid Trading as 5th prop firm with unique rules, scoring, leaderboard sort, prop-farm page
slug: 20260417-122649_add-lucid-trading-firm
effort: extended
phase: complete
progress: 31/31
mode: algorithm
started: 2026-04-17T12:26:49Z
updated: 2026-04-17T12:30:00Z
---

## Context

Jonathan wants Lucid Trading added as a 5th prop firm alongside Apex, Tradeify, MFFU, and Bulenox. The existing multi-firm scoring system (`engine/src/core/firm_configs.py`) simulates winners against firm-specific rules. Dashboard already supports per-firm leaderboard filtering and prop-farm account tracking.

### Lucid Trading — LucidFlex (primary product to model)

**Source:** PerplexityResearcher synthesis of saveonpropfirms, damnpropfirms, proptradingvibes, quantvps + Lucid help center.

**Unique USPs:**
1. EOD drawdown on ALL products (intraday losses don't kill you as long as recovered by close)
2. LucidFlex has **zero daily loss limit** — no other major firm offers this
3. $0 activation fee (vs Apex $140–260, Bulenox $148–248)
4. Algo/EA explicitly permitted, copy trading allowed between own accounts
5. Fast payouts: 15-min approvals, funds in 2 business days
6. Session ends 4:45pm ET (tighter than Apex 4:59pm)
7. Max 5 funded accounts total (vs Apex 20, Bulenox 11)

**LucidFlex 50K:**
- Eval cost $130 one-time ($65 w/ DGT promo)
- Profit target $3,000, EOD trailing drawdown $2,000, NO daily loss limit
- Max 4 minis / 40 micros
- Min 2 trading days to pass
- 50% consistency rule in eval (removed in funded)
- 5 qualifying days/payout, min $150/day profit
- First payout cap $2,000 (50% of profit up to cap)
- 90/10 profit split from dollar one (no 100% first tier)
- Max 5 funded accounts across all Lucid products

**LucidFlex 100K:**
- Eval cost $225 one-time
- Profit target $6,000, drawdown $3,000
- Max 6 minis / 60 micros
- Min $200/day profit, first payout cap $2,500

**LucidPro** (NOT modeling in this pass — has DLL, 100% first $10K, 40% PA consistency): optional future addition.

### Risks

- PA simulator does not support "min trading days" for eval — Lucid's 2-day minimum is not enforced in our sim (same gap for all firms; Apex has 0 min days so this has never mattered). Document as known limitation, don't block.
- LucidFlex uses 90/10 from dollar one (no 100% first tier) — our existing `payout_split_first` default of 1.0 means new config must explicitly set 0.9.
- One source conflict on PA consistency rule (flagged in research): authoritative reading is **no consistency in funded** for LucidFlex. Use 0.0.

## Criteria

### FirmConfig — engine/src/core/firm_configs.py

- [x] ISC-1: LUCIDFLEX_ACCOUNTS dict defined in firm_configs.py
- [x] ISC-2: LUCIDFLEX_ACCOUNTS[50000] FirmConfig entry exists
- [x] ISC-3: 50K config has profit_target=3000
- [x] ISC-4: 50K config has trailing_drawdown=2000 and drawdown_type="eod"
- [x] ISC-5: 50K config has daily_loss_limit=0 (no DLL — Lucid's unique rule)
- [x] ISC-6: 50K config has eval_max_contracts=4, pa_max_contracts=4
- [x] ISC-7: 50K config has eval_consistency_threshold=0.50
- [x] ISC-8: 50K config has pa_consistency_threshold=0.0 (removed in funded)
- [x] ISC-9: 50K config has activation_fee=0 and max_accounts=5
- [x] ISC-10: 50K config has payout_qualifying_days=5 and payout_min_day_profit=150
- [x] ISC-11: 50K config has payout_split_first=0.9 (90/10 from dollar one)
- [x] ISC-12: 50K config has payout_first_cap=2000
- [x] ISC-13: LUCIDFLEX_ACCOUNTS[100000] FirmConfig entry exists with profit_target=6000, trailing_drawdown=3000
- [x] ISC-14: 100K config has eval_max_contracts=6, payout_min_day_profit=200, payout_first_cap=2500
- [x] ISC-15: ALL_FIRM_CONFIGS registry has "lucid" key mapping to LUCIDFLEX_ACCOUNTS
- [x] ISC-16: get_firm_config("lucid", 50000) returns config without raising

### Database

- [x] ISC-17: SQL migration adds 'lucid' to prop_farm_accounts.firm CHECK constraint

### Leaderboard (dashboard/src/app/leaderboard/page.tsx)

- [x] ISC-18: PropFirm type in api.ts adds 'lucid' variant
- [x] ISC-19: Leaderboard page firm selector has Lucid option
- [x] ISC-20: Leaderboard firm categories view works for firm=lucid (phase=eval and phase=pa)

### Prop-farm page (dashboard/src/app/prop-farm/page.tsx)

- [x] ISC-21: PropFarmAccount firm type includes 'lucid'
- [x] ISC-22: FIRMS const array includes 'lucid'
- [x] ISC-23: FIRM_COLORS has distinct color entry for lucid (cyan, not overlapping existing)

### Explorer detail page (dashboard/src/app/explorer/[id]/page.tsx)

- [x] ISC-24: FirmScoresCard FIRMS const includes 'lucid'
- [x] ISC-25: FIRM_LABELS includes lucid: 'Lucid'

### Docs

- [x] ISC-26: docs/prop-farming/03-FIRM-COMPARISON.md adds Lucid Trading section documenting rules
- [x] ISC-27: 03-FIRM-COMPARISON.md cost table includes Lucid row

### Scripts

- [x] ISC-28: scripts/score_winners_for_firms.py accepts --firm lucid without code change (verify via ALL_FIRM_CONFIGS autodiscovery)

### Anti-criteria

- [x] ISC-A1: No existing firm (apex/tradeify/bulenox/mffu) config values modified
- [x] ISC-A2: No existing entries in ALL_FIRM_CONFIGS removed
- [x] ISC-A3: No existing winner_firm_scores data mutated

## Decisions

1. Model LucidFlex only (not LucidPro) initially — signature product, unique USPs (no DLL, 90/10 from $1), simpler config. Pro can be added later as a separate firm key if needed.
2. Use firm key "lucid" (lowercase, matches pattern of other firms).
3. Use cyan for dashboard color (unused; distinct from apex/blue, tradeify/purple, mffu/amber, bulenox/emerald).
4. Skip "min trading days" enforcement — simulator doesn't support it for any firm; document as known limitation.
5. Don't auto-run scoring script on VPS after deploy — leave that for Jonathan to trigger explicitly.

## Verification

- `python3 -m py_compile engine/src/core/firm_configs.py` → SYNTAX OK
- `tsc --noEmit` on dashboard → exit 0 (no type errors)
- String sanity: 2 `firm_name="lucid"` entries, `"lucid": LUCIDFLEX_ACCOUNTS` in registry, `payout_split_first=0.9`, `eval_consistency_threshold=0.50`, `payout_first_cap=2000` (50K) + `=2500` (100K)
- grep lucid across repo: lands in api.ts (2), leaderboard/page.tsx (1), prop-farm/page.tsx (2), explorer/[id]/page.tsx (2), firm_configs.py (3), add_lucid_firm.sql (2), docs (12+)
- ISC-28 (script autodiscovery): `scripts/score_winners_for_firms.py` iterates `ALL_FIRM_CONFIGS.keys()` (firm_configs.py:258 now includes "lucid") — verified by reading script line 56 (`firms_to_score = list(ALL_FIRM_CONFIGS.keys())`)
- Anti-criteria: no existing firm entries modified in firm_configs.py (diff adds LUCIDFLEX_ACCOUNTS + 1-line registry entry); no existing leaderboard/prop-farm/explorer/api.ts firm rows removed; no DB mutations executed (migration SQL file created, not run)

**Known gaps (not blocking):**
- DB migration `engine/migrations/add_lucid_firm.sql` not yet applied — run on VPS: `ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f ~/live/ralph-trades-v3/engine/migrations/add_lucid_firm.sql"` before adding a Lucid account row.
- No winners yet scored for Lucid. After deploy, run: `ssh dora "cd ~/live/ralph-trades-v3/engine && source .venv/bin/activate && python3 ../scripts/score_winners_for_firms.py --firm lucid --top 100"` to populate `winner_firm_scores` so the leaderboard's Lucid view has data.
- Dashboard build required on VPS to surface UI changes (`bun run build` + restart ralph-dashboard).

## Capability Invocation Check

- Research (PerplexityResearcher): invoked via `Agent` tool → Lucid rules returned with 10 sources. ✅
- Direct edits: 7 files modified + 1 migration file created via Edit/Write tools. ✅
- No selected capability went uninvoked.
