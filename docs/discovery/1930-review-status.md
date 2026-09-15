# Issue 1930 review and release status

## Implementation verification

Independent complete-diff and follow-up reviews used OpenCode
`zai-coding-plan/glm-5.3-flash` on 2026-09-15. The review chain covers Ralph
implementation through `e081ca00` (later changes are evidence documentation)
and Dora through `a0edbbad`. Code-correctness and dedicated-security reviews
passed with no unresolved P0/P1/P2 findings. The final historical report must
still confirm its recorded HTF entry setting and receive evidence review.
Review artifacts and their SHA-256 index are retained under
`/home/jdrolls/ralph-artifacts/1930/reviews` on Jarvis.

Verification completed during implementation:

- Full API suite at the current implementation: 547 passed.
- Dora consumer suite after bare/concise entry-point corrections: 75 tests /
  326 assertions passed; the final input-hardening delta passed independent review.
- Dora core consumer TypeScript compilation passed.
- Dashboard production build passed.
- Source-coverage and runner regression suite: 12 passed.
- Runner/cache, native and higher-timeframe execution/slippage checks: 44 passed.
  Five legacy HTF fixture failures reproduced on unchanged main and were
  corrected to assert the existing timezone-aware UTC timestamp contract.
- All eight required Ralph checks passed at `c52dac8b`. Both Dora checks
  passed at `a0edbbad`; recheck any subsequent head before merge.
- Two older synthetic refresh-fixture failures reproduce on unchanged main;
  they are not reported as passing.

## Evidence recovered and evaluated

Historical source evidence was recovered on Jarvis, Ralph Discovery, and Ralph
Live. The earlier archive audit is superseded where it claimed the evidence
was unavailable. See `1930-historical-results.md` for the bounded experiment,
source receipts, coverage limitations, and metric lineage.

A read-only production capture reconciled 46,922 inventory rows and 423 initial
candidates: 167 measured, 253 excluded for missing market sessions, and three
for no backtest trades. The resulting publication has been exercised only in
an isolated local PostgreSQL/API instance, explicitly marked unvalidated.
Actual Dora CLI checks covered bare discovery, evaluation discovery, and an
optional fee overlay. Stable pinned ranking and pagination were checked.
These local checks do not count as live deployment acceptance.

## Release gate remains unresolved

The initial 50-candidate NQ/MNQ experiment produced no qualifying calibration
or holdout shortlist. The 150-candidate broader replay also produced no
qualifying calibration shortlist; its raw output is retained and its trailing
source coverage audit excluded 16 rows and retained 155. A full supported-timeframe
extension is declared in `1930-validation-plan.md`. None of these facts
authorizes claiming calibrated recommendation quality.

No production migration, discovery publication, default promotion, merge, or
deployment has occurred. Ralph PR #1931 and Dora PR #1672 remain drafts.
Release requires a defensible policy-validation result, final independent
reviews and CI, git-only deployment, installation of the reviewed Dora skill,
and live ordinary-language acceptance. Preserve the existing immutable cash
publications throughout.
