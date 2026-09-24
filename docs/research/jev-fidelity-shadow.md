# Jev execution-fidelity shadow benchmark (issue #2012)

This is opt-in, offline research tooling. It does not import production evaluation code, read production configuration, contact a database, or activate policy/deployment. The checked-in corpus is synthetic plumbing, not an empirical result or human-adjudicated truth set.

## Runnable offline verification

```sh
bun test scripts/__tests__/jev_fidelity_shadow.test.ts
bun scripts/jev_fidelity_shadow.ts --help
bun scripts/jev_fidelity_shadow.ts \
  --dataset scripts/__fixtures__/jev_fidelity_boundary/manifest.json \
  --out OUTPUT_DIRECTORY --dry-run
# Resume the same immutable campaign (no cases are sent again):
bun scripts/jev_fidelity_shadow.ts \
  --dataset scripts/__fixtures__/jev_fidelity_boundary \
  --out OUTPUT_DIRECTORY
```

The focused regression suite currently has **26 tests / 285 assertions**. It injects transports rather than using a network. Isolated child-process preloads actively reject global fetch/WebSocket, Node net/tls/http/https/dns, all listed child-process execution APIs, and Bun connection/listen/serve/spawn APIs before those surfaces can execute. CLI import, help, dry-run, and resume run under those preloads with sentinel configuration values; no sentinel value is printed. The orchestrator-owned Python regressions are outside this tool's verification scope.

`--dataset` accepts a dataset directory or its `manifest.json`. The output directory must be initially empty. An existing nonempty directory is accepted only when it is demonstrably this campaign's owned header, journal, content-addressed report snapshots, and optional pointer. A rename interruption may leave `.report.latest.<positive-PID>`: only while holding the campaign lock, after exact header identity and journal replay validation, the CLI removes it if it is a regular nonsymlink file containing exactly a digest-plus-newline for an existing immutable report whose content matches that digest. Malformed, unmatched, symlinked, or differently named prefix files reject resume; locks are never stolen. Dataset/output/baseline collisions and symlinks in paths or ancestors are rejected. Containment checks reject only actual `..` path segments: literal child names such as `..out` and `sub/..out` remain children and are therefore correctly rejected when they collide with the dataset or output, while an ordinary sibling is allowed. Source fixtures are read only.

A prospective live spelling remains fail-closed:

```sh
bun scripts/jev_fidelity_shadow.ts --dataset PATH --out EMPTY_DIRECTORY \
  --allow-live --approval-id APPROVED-ID --model jev-1.13.0 \
  --max-cost-usd 1 --max-requests 200 --max-input-tokens 12800000
```

It exits `live_blocked_unverified_billing_contract` before credentials or network use. There is no endpoint, provider, or model override and no implicit environment credential lookup. `--max-cost-usd` accepts only positive fixed-point decimal text with up to six fractional digits (including `.002688`); exponent syntax, zero/negative values, overprecision, and values above the safe integer micro-USD bound are rejected before output creation. The parsed micro-USD integer is stored directly in the header, without floating-point multiplication or upward rounding.

## Frozen inputs and validation

The fixture has manifest/provenance, evidence, labels, and local mock responses. It covers the eight boundary choices, incomplete evidence, competing causes, and injection distractors. All labels are `synthetic_author_expectation`; synthetic approval is required for those labels. No production corpus is reused and historical source/time evidence is absent, so time-aware empirical claims remain **BLOCKED**.

Validation occurs before output side effects. It rejects empty cases, blank IDs/groups, duplicate or orphan records, invalid/missing labels, missing mocks, malformed minimized observations, file/per-case hash mismatches, and groups spanning splits. Projection sends only optional booleans and bounded `relative_delay`; omitted is distinct from `false`. It deliberately excludes IDs, labels, categories, arbitrary strings/logs, strategy/broker data, outcomes, and `observed_stage_count` (an ordinal classifier hint).

The local frozen question contract—question text, criteria, choices, model, projection schema, and question version—is hashed together. The wire request is deliberately narrower and exactly `{state, model, questions:{boundary:{type, instructions, criteria}}}`; local contract metadata is not sent as unsupported root/question fields. The campaign header stores the local question hash/version, dataset version, threshold, and limits. Thus a changed criterion, question, projection, model, threshold, or version rejects resume rather than silently reusing a journal.

## Responses, transport, and durable ledger

The sole prospective endpoint is pinned to `POST https://api.typesafe.ai/v1/systemone`; redirects and unexpected URLs are rejected. Responses need exact keys, the pinned model, all eight finite probabilities in `[0,1]` summing to one, a max-consistent selected choice (ties allowed), finite confidence in `[0,1]`, and nonnegative safe-integer usage. A bounded bad payload is classified without exposing raw content as `invalid_json`, `response_model_invalid`, `response_schema_invalid`, `missing_body`, or `body_read_failed`; these outcomes do not retry. Timeout/cancellation, oversized bodies, and transport failures remain distinct. A caller-aborted signal is checked before transport, response headers and bodies share a whole-operation timeout, bodies are size bounded, and rejected status/URL cleanup is nonblocking so a hanging stream cancellation cannot outlive that operation. Only 429/529 are retry candidates; invalid/excessive `Retry-After` and waits past deadline stop rather than falling back to a shorter retry. HTTP-date parsing uses an injected wall clock distinct from the duration clock.

Reservations are fsync'd before every potentially admitted attempt. Retry results separately expose `reservationAttempts` (reservation-hook invocations, including an admission cancelled immediately after the hook) and `attempts` (HTTP requests actually started); a pre-aborted operation has zero of both. A post-hook deadline/cancellation recheck prevents an HTTP call when no whole milliseconds remain. When retry sleep is cancelled after a completed attempt, `lastAttempt` retains that attempt's status and latency while operation-level `stopReason`, `phase`, and `elapsedMs` describe the later cancellation; no latency is fabricated for an unstarted request. Receipts reject non-finite or negative supplied latency before integer truncation, while valid fractional durations truncate and synthetic unobserved zero remains intentional. Receipt reasons are validated before serialization with the replay-safe lowercase `[a-z0-9_]+` syntax; unavailable defaults to `unavailable`, but raw provider text is never sanitized into a receipt. Receipts are append-only, newline-terminated, sequenced, hash-linked records. Replay also validates exact nested keys, input/config identity, reservation price/token values, threshold-consistent terminal disposition, duplicate completion, usage/cost against reservation, usage-derived estimate, and aggregate ceilings. Any nonzero observed provider cost is rejected for a synthetic-dry-run header or for a header whose billing contract is unverified; simulated positive usage estimates with zero observed cost remain valid. Header plus journal is an owned resumable partial campaign even before reports exist. A case may have multiple conservative reservations while pending, but it has exactly one terminal receipt; a completed or orphaned case is never resent. Intermediate transport attempts have no persistent per-attempt telemetry in this synthetic-only ledger. Orphan reservations remain charged in the ledger and budget totals, and their cases are not replayed; no lock is stolen. Reports derive their rows from the validated manifest, not only terminal receipts: an unresolved durable reservation becomes an `unavailable` row with `orphaned_attempt`, preserving its labeled split, critical count, attempt count, primary denominator, and matched-baseline comparison while fabricating no choice, distribution, confidence, model return, usage, or terminal receipt. Header-only or journal-only crash artifacts fail without overwrite.

The documented conservative reservation is 64,000 input tokens × `$0.042/million` = **2,688 micro-USD ($0.002688) per attempt**. Dry-run mock provider spend is **$0 observed**. The report labels reservations and usage-derived costs as simulated estimates; it does not call an unknown provider invoice a real charge. Mock timings are synthetic/not observed provider latency, so latency percentiles are unavailable rather than fabricated.

## Metrics and baseline

Primary top-1 and top-3 use every labeled case. Top-3 tests whether the actual label is among an exact three-label ranking: probabilities descend; equal probabilities first prefer the reported raw choice, then use stable `BOUNDARIES` order. Thus ties never expand the set beyond three labels. A committed correct classified/unknown categorical choice is rank-1 and therefore a primary top-3 hit even if it has no distribution; a wrong categorical choice without a distribution remains an unresolved top-3 miss. Abstentions and unavailable cases remain primary misses even if a raw choice matches. Missing distributions remain in the whole-case denominator rather than being dropped. The all-valid-distribution top-3 metric uses the same exact tie ranking and reports its own denominator; conditional classified/unknown top-1 is separate. Brier retains every valid probability distribution (including abstentions), regardless of whether confidence is present. Confidence calibration uses only explicit confidence observations: `0` is an observed value, omitted confidence is counted as missing and never imputed into bin zero. Macro recall excludes only absent classes while listing defined support and the exclusion rule.

Retries are summed per row as `max(0, attempts - 1)`, so a zero-attempt unresolved row cannot cancel a different row's retries. Case latency percentiles use only observed case samples. Per-attempt latency percentiles are explicitly unavailable (zero attempt samples) because the ledger stores no real per-attempt latency observations; they are not copied from case percentiles. Reports separate train, validation, and holdout metrics plus an explicitly descriptive overall summary; unavailable and unavailable-critical counts are included in each applicable split. Synthetic validation/holdout feasibility is **BLOCKED**; no aggregate-all-splits feasibility claim is made.

A local baseline receipt file is not inferred by this CLI. It must have exact root fields (`version`, nonempty versioned `model`, a valid SHA-256 `prompt_hash`, and receipts), exact matching projected state hashes, and valid finite optional distributions/confidence/latency/usage/cost. The baseline prompt hash is independent provenance and must not be forced to equal the Jev question hash; matched inputs are established by each state hash and the exact case set. Its model identity is its own provenance and need not equal Jev. If the campaign header already pins a baseline, helper ingestion requires the raw baseline model and prompt hash to equal that pin before it can return `MATCHED`; this still does not compare either field to Jev provenance. The CLI reads baseline bytes once, parses those same bytes, and binds their actual byte SHA-256 plus model/prompt provenance into the immutable header. On resume, full header equality rejects any changed baseline bytes, including formatting-only changes. Categorical-only receipts are allowed without invented probabilities or latency. Missing, incomplete, or unequal baseline input is named **BLOCKED**.

Candidate/baseline comparison fails closed as `BLOCKED_MISSING_OR_UNEQUAL_INFORMATION` unless each case ID has matching actual label, group, critical flag, and split when present; this check occurs before metrics or deltas. Critical additional misses are then paired by case ID: a candidate critical failure counts only when that same baseline case succeeded. Grouped bootstrap likewise pairs reordered complete ledgers by ID and group, and is unavailable with one group.

## Preregistration and adoption boundary

Synthetic results are always **BLOCKED** from operational adoption. A matched-input, non-synthetic comparison can only justify consideration of a larger shadow pilot when all of these preregistered conditions hold: no additional sampled critical misses against the baseline; macro recall at least baseline minus 0.05; and either at least 30% lower observed median latency or a demonstrated measured cost/capacity benefit. Passing those conditions does not authorize operational adoption.

## Provider sources and retention boundary

The wire-schema and model assumptions must be checked against the provider's [API documentation](https://typesafe.ai/docs), [model documentation](https://typesafe.ai/docs/models), and [privacy policy](https://typesafe.ai/privacy) before any approved live work. A provider statement that inputs are not used for training is not a statement that inputs are not retained; retention, access, and deletion terms require separate evidence.

## Current empirical blockers

* **AC1/AC3/AC4 tooling:** locally tested only with synthetic fixtures/injected transports.
* **AC2:** BLOCKED — no independently human-adjudicated corpus is supplied.
* **AC5/AC6:** BLOCKED — no approved live experiment, provider tokenizer guarantee, failed-request billing bound, provider invoice evidence, or historical time-aware corpus exists.
* **AC7:** PENDING — Grok 4.7 independent review has been requested; this repository currently contains only the local regression checks described above.

No approval, retention guarantee, current security audit, live spend, or empirical performance result is claimed.
