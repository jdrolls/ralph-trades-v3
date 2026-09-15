# Issue 1930 review and release status

## Implementation verification

Independent complete-diff and follow-up reviews used OpenCode
`zai-coding-plan/glm-5.3-flash` on 2026-09-15. The review chain covers Ralph
implementation through `e15a3419`
and Dora through `a0edbbad`. Code-correctness and dedicated-security reviews
passed with no unresolved P0/P1/P2 findings. The final historical report must
still confirm its recorded HTF entry setting and receive evidence review.
Review artifacts and their SHA-256 index are retained under
`/home/jdrolls/ralph-artifacts/1930/reviews` on Jarvis.

Verification completed during implementation:

- Full API suite after report-identity hardening: 548 passed (2,420 assertions).
- Publisher identity-partition and promotion regressions: 14 passed.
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

## Recommendation promotion remains unresolved

The initial 50-candidate NQ/MNQ experiment produced no qualifying calibration
or holdout shortlist. The 150-candidate broader replay also produced no
qualifying calibration shortlist; its raw output is retained and its trailing
source coverage audit excluded 16 rows and retained 155. A full supported-timeframe
extension is declared in `1930-validation-plan.md`. None of these facts
authorizes claiming calibrated recommendation quality.

No production migration, discovery publication, default promotion, merge, or
deployment has occurred. Ralph PR #1931 and Dora PR #1672 remain drafts.
Recommendation promotion requires a defensible policy-validation result.
An infrastructure release may expose explicitly unvalidated research while
returning no endorsed picks; this is the original issue's supported abstention
case, not a ranking-efficacy claim. Such a release still requires final independent
reviews and CI, git-only deployment, installation of the reviewed Dora skill,
and live ordinary-language acceptance. Preserve the existing immutable cash
publications throughout.

## Research-only release boundary

The original issue explicitly requires honest negative results and fewer or no
qualifying options when evidence is insufficient. It does not require a positive
shortlist or superiority over the legacy policy. Completing the historical
comparison and verifying abstention is distinct from validating useful ranking
efficacy. The latter remains unestablished and must never be described as passed.

The prepared release publication is `bfea84da-3c75-5cde-ac4f-9204a228ecb8`,
with 167 research candidates and zero recommendation-eligible candidates. Its
policy remains `requires_historical_validation`, its report hash is null, and
its thresholds are unvalidated research diagnostics. No promotion receipt is
created. The API and consumer must keep this distinction visible, and the
strict publisher promotion guard remains unchanged.

The final release-interpretation review found two additional trust-boundary
issues. The publisher now rejects duplicate or overlapping winner identities;
the API and schema require a SHA-256 report identity before accepting a policy
claiming validation. Those changes passed independent GLM code/security delta review with no
unresolved P0/P1/P2 findings.
