#!/usr/bin/env bun
/** Opt-in CLI. Live inference remains deliberately blocked. */
import { closeSync, existsSync, fsyncSync, lstatSync, mkdirSync, openSync, readFileSync, readdirSync, realpathSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import { basename, dirname, isAbsolute, join, parse, relative, resolve, sep } from 'node:path';
import {
  DATASET_VERSION, MODEL, PRICE_MICRO_USD, RESERVED_INPUT_TOKENS, THRESHOLD,
  baselineMetricRows, canonical, comparison, disposition, ingestBaseline, journalHash,
  metrics, projectObservation, questionHash, receiptRecord, replayJournal, reservationRecord,
  sha256, validateDataset, validateResponse, type CampaignHeader, type Case, type Dataset, type JournalRecord,
} from './lib/jev_fidelity_shadow.ts';

const HELP = `jev_fidelity_shadow — offline-first Jev fidelity benchmark
Usage: bun scripts/jev_fidelity_shadow.ts --dataset PATH --out DIRECTORY [--dry-run]
       bun scripts/jev_fidelity_shadow.ts --dataset PATH --out DIRECTORY --allow-live --approval-id ID --model jev-1.13.0 --max-cost-usd 1 --max-requests 200 --max-input-tokens 12800000

Dry-run reads only local mock-responses.json. --baseline PATH is a local receipt file.
Live inference is intentionally blocked before credential or network use. No endpoint/model override exists.
`;
type Args = { dataset?: string; out?: string; baseline?: string; dry: boolean; live: boolean; approval?: string; model: string; maxCostMicroUsd: number; maxRequests: number; maxInputTokens: number; help: boolean };
function fail(message: string): never { throw new Error(message); }
/** Positive fixed-point USD, with up to six fractional digits and no exponent syntax. */
function parseMicroUsd(value: string): number {
  const match = value.match(/^(?:(0|[1-9]\d*)(?:\.(\d{1,6}))?|\.(\d{1,6}))$/);
  if (!match) fail('--max-cost-usd must be positive with at most six decimals');
  const whole = match[1] ?? '0';
  const fractional = (match[2] ?? match[3] ?? '').padEnd(6, '0');
  const micro = BigInt(whole) * 1_000_000n + BigInt(fractional);
  if (micro <= 0n || micro > BigInt(Number.MAX_SAFE_INTEGER)) fail('--max-cost-usd must be positive with at most six decimals');
  return Number(micro);
}
function parseArgs(argv: string[]): Args {
  const parsed: Args = { dry: true, live: false, model: MODEL, maxCostMicroUsd: 1_000_000, maxRequests: 200, maxInputTokens: 200 * RESERVED_INPUT_TOKENS, help: false };
  const values = new Set(['--dataset', '--out', '--baseline', '--approval-id', '--model', '--max-cost-usd', '--max-requests', '--max-input-tokens']);
  const seen = new Set<string>();
  for (let index = 0; index < argv.length; index++) {
    const flag = argv[index]!;
    if (!flag.startsWith('--') || seen.has(flag)) fail(`${seen.has(flag) ? 'duplicate' : 'unknown'} argument: ${flag}`);
    seen.add(flag);
    if (flag === '--help') { parsed.help = true; continue; }
    if (flag === '--dry-run') { if (parsed.live) fail('--dry-run conflicts with --allow-live'); continue; }
    if (flag === '--allow-live') { if (seen.has('--dry-run')) fail('--dry-run conflicts with --allow-live'); parsed.live = true; parsed.dry = false; continue; }
    if (!values.has(flag)) fail(`unknown argument: ${flag}`);
    const value = argv[++index];
    if (!value || value.startsWith('--')) fail(`${flag} requires a value`);
    if (flag === '--dataset') parsed.dataset = value;
    else if (flag === '--out') parsed.out = value;
    else if (flag === '--baseline') parsed.baseline = value;
    else if (flag === '--approval-id') parsed.approval = value;
    else if (flag === '--model') parsed.model = value;
    else if (flag === '--max-cost-usd') parsed.maxCostMicroUsd = parseMicroUsd(value);
    else if (flag === '--max-requests') parsed.maxRequests = Number(value);
    else parsed.maxInputTokens = Number(value);
  }
  if (parsed.help) return parsed;
  if (!parsed.dataset || !parsed.out) fail('--dataset and --out are required');
  if (parsed.model !== MODEL) fail(`--model must be ${MODEL}`);
  if (!Number.isSafeInteger(parsed.maxCostMicroUsd) || parsed.maxCostMicroUsd < 1) fail('--max-cost-usd must be positive with at most six decimals');
  if (!Number.isSafeInteger(parsed.maxRequests) || parsed.maxRequests < 1) fail('--max-requests must be a positive safe integer');
  if (!Number.isSafeInteger(parsed.maxInputTokens) || parsed.maxInputTokens < RESERVED_INPUT_TOKENS) fail(`--max-input-tokens must be a safe integer >= ${RESERVED_INPUT_TOKENS}`);
  if (parsed.live && !parsed.approval) fail('--allow-live requires --approval-id');
  return parsed;
}
function parseJson(bytes: string | Uint8Array, name: string): unknown {
  try { return JSON.parse(typeof bytes === 'string' ? bytes : new TextDecoder().decode(bytes)); }
  catch { fail(`invalid_json:${name}`); }
}
function assertNoSymlink(path: string, required = false): void {
  try {
    if (lstatSync(path).isSymbolicLink()) fail(`symlink_path_rejected:${basename(path)}`);
  } catch (error) {
    if (error instanceof Error && error.message.startsWith('symlink_path_rejected:')) throw error;
    if (required) fail(`missing_path:${basename(path)}`);
  }
}
/** Reject every existing component: resolve() alone does not protect parent symlink traversal. */
function assertNoSymlinkAncestors(path: string): void {
  const resolved = resolve(path);
  const root = parse(resolved).root;
  let current = root;
  for (const part of relative(root, resolved).split('/').filter(Boolean)) {
    current = join(current, part);
    assertNoSymlink(current);
  }
}
function writeFsync(path: string, content: string, mode: 'w' | 'a' | 'wx' = 'w'): void {
  assertNoSymlinkAncestors(dirname(path));
  assertNoSymlink(path);
  const descriptor = openSync(path, mode);
  try { writeFileSync(descriptor, content); fsyncSync(descriptor); }
  finally { closeSync(descriptor); }
}
function fsyncDirectory(path: string): void {
  const descriptor = openSync(path, 'r');
  try { fsyncSync(descriptor); } finally { closeSync(descriptor); }
}
function createEmptyOutput(path: string): void {
  assertNoSymlinkAncestors(path);
  if (!existsSync(path)) {
    mkdirSync(path, { recursive: true });
    fsyncDirectory(dirname(path));
    return;
  }
  assertNoSymlink(path, true);
  if (!lstatSync(path).isDirectory()) fail('output_not_directory');
}
function appendRecord(path: string, record: JournalRecord): void { writeFsync(path, `${canonical(record)}\n`, 'a'); }
function acquireLock(directory: string): () => void {
  const lock = join(directory, '.campaign.lock');
  assertNoSymlink(lock);
  let descriptor: number;
  try { descriptor = openSync(lock, 'wx'); writeFileSync(descriptor, `${process.pid}\n`); fsyncSync(descriptor); fsyncDirectory(directory); }
  catch { fail('campaign_lock_unavailable'); }
  return () => { try { closeSync(descriptor); } finally { rmSync(lock, { force: true }); fsyncDirectory(directory); } };
}
function datasetDirectory(value: string): string {
  const input = resolve(value);
  assertNoSymlinkAncestors(input);
  assertNoSymlink(input, true);
  const directory = basename(input) === 'manifest.json' ? dirname(input) : input;
  assertNoSymlink(directory, true);
  if (!lstatSync(directory).isDirectory()) fail('dataset_not_directory');
  return realpathSync(directory);
}
const DATASET_FILES = ['manifest.json', 'evidence.json', 'labels.json', 'mock-responses.json'] as const;
type DatasetFile = typeof DATASET_FILES[number];
type DatasetSnapshot = Record<DatasetFile, Uint8Array>;
/** Validate every leaf with lstat before reading any dataset content. */
function readDatasetSnapshot(directory: string): DatasetSnapshot {
  const paths = DATASET_FILES.map((file) => [file, join(directory, file)] as const);
  for (const [file, path] of paths) {
    assertNoSymlink(path, true);
    if (!lstatSync(path).isFile()) fail(`dataset_input_not_regular:${file}`);
  }
  return Object.fromEntries(paths.map(([file, path]) => [file, readFileSync(path)])) as DatasetSnapshot;
}
function sourceHashes(snapshot: DatasetSnapshot): Record<string, string> {
  return Object.fromEntries(['evidence.json', 'labels.json', 'mock-responses.json'].map((file) => [file, sha256(snapshot[file])]));
}
function nested(parent: string, child: string): boolean {
  const rel = relative(parent, child);
  // Only path segments escape: literal names such as "..out" are children.
  return rel === '' || (!isAbsolute(rel) && rel !== '..' && !rel.startsWith(`..${sep}`));
}
function headerFor(args: Args, manifestBytes: Uint8Array, baseline?: { fileHash: string; model: string; promptHash: string }): CampaignHeader {
  return {
    version: 3,
    campaign_id: sha256(resolve(args.out!)),
    dataset_hash: sha256(manifestBytes),
    dataset_version: DATASET_VERSION,
    question_hash: questionHash(),
    question_version: 'jev-fidelity-boundary/v1',
    model: MODEL,
    threshold: THRESHOLD,
    mode: 'synthetic-dry-run',
    pricing: { per_attempt_micro_usd: PRICE_MICRO_USD, source: 'documented_conservative_64000_input_tokens', billing_contract_verified: false },
    limits: { max_cost_micro_usd: args.maxCostMicroUsd, max_requests: args.maxRequests, max_input_tokens: args.maxInputTokens, reserved_input_tokens_per_attempt: RESERVED_INPUT_TOKENS },
    ...(baseline ? { baseline: { file_hash: baseline.fileHash, model: baseline.model, prompt_hash: baseline.promptHash } } : {}),
  };
}
function recordWithChain(record: Omit<JournalRecord, 'seq' | 'previous_hash'>, sequence: number, previousHash: string): JournalRecord {
  const base = { ...record, seq: sequence, previous_hash: previousHash } as JournalRecord;
  return { ...base, hash: journalHash(base) } as JournalRecord;
}
function temporaryReportPointerName(entry: string): boolean {
  return /^\.report\.latest\.[1-9]\d*$/.test(entry);
}
function assertExistingCampaignOwnership(output: string, holdingCampaignLock = false): boolean {
  const entries = readdirSync(output);
  const permitted = new Set(['campaign-header.json', 'campaign.journal.jsonl', 'reports', 'report.latest']);
  // This is called only after successful exclusive acquisition; no foreign lock can
  // occupy this name, so the one lock entry is necessarily ours.
  if (holdingCampaignLock) permitted.add('.campaign.lock');
  if (entries.length === (holdingCampaignLock ? 1 : 0) && (!holdingCampaignLock || entries[0] === '.campaign.lock')) return false;
  // Temporary pointers are not trusted here: they can only be recovered after the
  // campaign header and journal have been validated while the campaign lock is held.
  if (entries.some((entry) => !permitted.has(entry) && !temporaryReportPointerName(entry))) fail('output_not_empty_or_owned_campaign');
  const header = join(output, 'campaign-header.json');
  const journal = join(output, 'campaign.journal.jsonl');
  const reports = join(output, 'reports');
  // Header and journal are the durable campaign boundary. Reports are produced only
  // after all cases complete, so their absence is valid after a crash or budget stop.
  if (!existsSync(header) || !existsSync(journal)) fail('output_not_empty_or_owned_campaign');
  for (const path of [header, journal]) assertNoSymlink(path, true);
  if (!lstatSync(header).isFile() || !lstatSync(journal).isFile()) fail('output_not_empty_or_owned_campaign');
  const hasReports = existsSync(reports);
  if (hasReports) {
    assertNoSymlink(reports, true);
    if (!lstatSync(reports).isDirectory()) fail('output_not_empty_or_owned_campaign');
    for (const file of readdirSync(reports)) {
      if (!/^[a-f0-9]{64}\.json$/.test(file)) fail('output_not_empty_or_owned_campaign');
      const path = join(reports, file);
      assertNoSymlink(path, true);
      const content = readFileSync(path, 'utf8');
      if (!content.endsWith('\n') || sha256(content) !== file.slice(0, -5)) fail('report_snapshot_ownership_invalid');
    }
  }
  const latest = join(output, 'report.latest');
  if (existsSync(latest)) {
    if (!hasReports) fail('report_pointer_ownership_invalid');
    assertNoSymlink(latest, true);
    const digest = readFileSync(latest, 'utf8').trim();
    if (!/^[a-f0-9]{64}$/.test(digest) || !existsSync(join(reports, `${digest}.json`))) fail('report_pointer_ownership_invalid');
  }
  return true;
}
/** Remove only a complete, verifiable pointer left between its fsync and rename. */
function recoverTemporaryReportPointers(output: string): void {
  const temporary = readdirSync(output).filter(temporaryReportPointerName).map((entry) => join(output, entry));
  if (temporary.length === 0) return;
  const reports = join(output, 'reports');
  if (!existsSync(reports)) fail('report_temporary_pointer_ownership_invalid');
  assertNoSymlink(reports, true);
  if (!lstatSync(reports).isDirectory()) fail('report_temporary_pointer_ownership_invalid');
  for (const pointer of temporary) {
    assertNoSymlink(pointer, true);
    if (!lstatSync(pointer).isFile()) fail('report_temporary_pointer_ownership_invalid');
    const payload = readFileSync(pointer, 'utf8');
    if (!/^[a-f0-9]{64}\n$/.test(payload)) fail('report_temporary_pointer_ownership_invalid');
    const digest = payload.slice(0, -1);
    const snapshot = join(reports, `${digest}.json`);
    if (!existsSync(snapshot)) fail('report_temporary_pointer_ownership_invalid');
    assertNoSymlink(snapshot, true);
    if (!lstatSync(snapshot).isFile() || sha256(readFileSync(snapshot, 'utf8')) !== digest) fail('report_temporary_pointer_ownership_invalid');
  }
  for (const pointer of temporary) rmSync(pointer);
  fsyncDirectory(output);
}
function ensureHeader(path: string, header: CampaignHeader, output: string, existing: boolean): void {
  const expected = `${canonical(header)}\n`;
  if (existing) {
    if (readFileSync(path, 'utf8') !== expected) fail('campaign_header_mismatch');
    return;
  }
  writeFsync(path, expected, 'wx');
  fsyncDirectory(output);
}
function rowsFromReplay(cases: Case[], replay: ReturnType<typeof replayJournal>) {
  const attempts = new Map<string, number>();
  const orphanCaseRefs = new Set<string>();
  for (const record of replay.records) {
    if (record.kind !== 'reservation') continue;
    attempts.set(record.case_ref, (attempts.get(record.case_ref) ?? 0) + 1);
    if (replay.orphanAttempts.has(record.attempt_id)) orphanCaseRefs.add(record.case_ref);
  }
  // The manifest, rather than terminal receipts, defines the scored population.
  // A durable reservation without a receipt is charged but has no model output to copy.
  return cases.map((item) => {
    const receipt = replay.completed.get(item.ref);
    if (!receipt) {
      return {
        ref: item.ref, group: item.group, split: item.split, actual: item.label.boundary,
        critical: item.label.critical, disposition: 'unavailable' as const,
        attempts: attempts.get(item.ref) ?? 0,
        reason: orphanCaseRefs.has(item.ref) ? 'orphaned_attempt' : 'unresolved_case',
      };
    }
    const outcome = receipt.outcome;
    return { ref: item.ref, group: item.group, split: item.split, actual: item.label.boundary, critical: item.label.critical, rawChoice: outcome.raw_choice, probabilities: outcome.probabilities, confidence: outcome.confidence, disposition: outcome.disposition, latencyMs: receipt.latency_ms, latencyObserved: receipt.latency_observed, attempts: attempts.get(item.ref) ?? 0, ...(outcome.reason === undefined ? {} : { reason: outcome.reason }) };
  });
}
function immutableReport(output: string, report: unknown): string {
  const payload = `${canonical(report)}\n`;
  const digest = sha256(payload);
  const reports = join(output, 'reports');
  if (!existsSync(reports)) { mkdirSync(reports); fsyncDirectory(output); }
  assertNoSymlink(reports, true);
  const snapshot = join(reports, `${digest}.json`);
  if (existsSync(snapshot)) {
    assertNoSymlink(snapshot, true);
    if (readFileSync(snapshot, 'utf8') !== payload) fail('report_hash_collision');
  } else { writeFsync(snapshot, payload); fsyncDirectory(reports); }
  const latest = join(output, 'report.latest');
  assertNoSymlink(latest);
  const temporary = join(output, `.report.latest.${process.pid}`);
  writeFsync(temporary, `${digest}\n`);
  renameSync(temporary, latest);
  fsyncDirectory(output);
  return snapshot;
}
function splitMetrics(rows: ReturnType<typeof rowsFromReplay>) {
  return Object.fromEntries((['train', 'validation', 'holdout'] as const).map((split) => [split, metrics(rows.filter((row) => row.split === split))]));
}
function main(): void {
  const args = parseArgs(process.argv.slice(2));
  if (args.help) { process.stdout.write(HELP); return; }
  if (args.live) fail('live_blocked_unverified_billing_contract');
  const dataset = datasetDirectory(args.dataset!);
  const output = resolve(args.out!);
  assertNoSymlinkAncestors(output);
  if (nested(dataset, output) || nested(output, dataset)) fail('dataset_output_path_collision');
  const datasetSnapshot = readDatasetSnapshot(dataset);
  const raw = {
    manifest: parseJson(datasetSnapshot['manifest.json'], 'manifest.json'),
    evidence: parseJson(datasetSnapshot['evidence.json'], 'evidence.json'),
    labels: parseJson(datasetSnapshot['labels.json'], 'labels.json'),
    mocks: parseJson(datasetSnapshot['mock-responses.json'], 'mock-responses.json'),
  } as Dataset;
  const datasetSourceHashes = sourceHashes(datasetSnapshot);
  const cases = validateDataset(raw, datasetSourceHashes);
  if (!raw.manifest.approval.synthetic) fail('dry_run_requires_synthetic_dataset');
  let baselineRaw: unknown;
  let baselineInput: { fileHash: string; model: string; promptHash: string } | undefined;
  if (args.baseline) {
    const path = resolve(args.baseline);
    assertNoSymlinkAncestors(path);
    assertNoSymlink(path, true);
    if (nested(output, path) || nested(path, output)) fail('baseline_output_path_collision');
    const bytes = readFileSync(path);
    baselineRaw = parseJson(bytes, basename(path));
    if (!baselineRaw || typeof baselineRaw !== 'object' || Array.isArray(baselineRaw) || typeof (baselineRaw as Record<string, unknown>).model !== 'string' || typeof (baselineRaw as Record<string, unknown>).prompt_hash !== 'string') fail('baseline_shape_invalid');
    baselineInput = { fileHash: sha256(bytes), model: (baselineRaw as Record<string, string>).model, promptHash: (baselineRaw as Record<string, string>).prompt_hash };
  }
  // Validate the optional external baseline before creating any campaign artifact.
  const preparedHeader = headerFor(args, datasetSnapshot['manifest.json'], baselineInput);
  const preparedBaseline = args.baseline ? ingestBaseline(baselineRaw, preparedHeader, cases) : undefined;
  createEmptyOutput(output);
  const release = acquireLock(output);
  try {
    // Ownership and the creation/resume decision must be derived after acquiring the
    // campaign lock; a pre-lock directory listing is only a stale observation.
    const existing = assertExistingCampaignOwnership(output, true);
    const header = preparedHeader;
    const headerPath = join(output, 'campaign-header.json');
    const journalPath = join(output, 'campaign.journal.jsonl');
    ensureHeader(headerPath, header, output, existing);
    if (!existsSync(journalPath)) { writeFsync(journalPath, '', 'wx'); fsyncDirectory(output); }
    let replay = replayJournal(readFileSync(journalPath, 'utf8'), header, cases);
    // Header identity and durable journal semantics are now proven under the lock.
    recoverTemporaryReportPointers(output);
    let sequence = replay.records.length;
    let previousHash = sequence ? (replay.records.at(-1)! as Record<string, string>).hash : 'GENESIS';
    const orphanCaseRefs = new Set(replay.records
      .filter((record) => record.kind === 'reservation' && replay.orphanAttempts.has(record.attempt_id))
      .map((record) => record.case_ref));
    for (const item of cases) {
      // A crash after fsyncing a reservation leaves request/budget ownership uncertain.
      // Keep it charged and never replay it; process only the remaining cases.
      if (replay.completed.has(item.ref) || orphanCaseRefs.has(item.ref)) continue;
      if (replay.requests >= header.limits.max_requests) fail('request_limit_exhausted');
      if (replay.reservedMicroUsd > header.limits.max_cost_micro_usd - PRICE_MICRO_USD) fail('cost_limit_exhausted');
      if (replay.reservedInputTokens > header.limits.max_input_tokens - RESERVED_INPUT_TOKENS) fail('input_token_limit_exhausted');
      const reservation = recordWithChain(reservationRecord(header, item, `attempt-${sequence + 1}`), ++sequence, previousHash);
      appendRecord(journalPath, reservation);
      previousHash = (reservation as Record<string, string>).hash;
      let response: ReturnType<typeof validateResponse> | undefined;
      let outcome;
      try { response = validateResponse(raw.mocks.responses[item.ref]); outcome = disposition(response, header.threshold); }
      catch { outcome = { disposition: 'unavailable' as const, reason: 'mock_malformed' }; }
      const receipt = recordWithChain(receiptRecord(reservation as any, outcome, response, 0, false), ++sequence, previousHash);
      appendRecord(journalPath, receipt);
      previousHash = (receipt as Record<string, string>).hash;
      replay = replayJournal(readFileSync(journalPath, 'utf8'), header, cases);
    }
    const rows = rowsFromReplay(cases, replay);
    const baseline = preparedBaseline ?? { status: 'BLOCKED_MISSING_MATCHED_INPUT_BASELINE', receipts: [] };
    const baselineRows = baseline.status === 'MATCHED' ? baselineMetricRows(baseline.receipts, cases) : [];
    const candidateMetrics = metrics(rows);
    const report = {
      schema_version: 'jev-fidelity-shadow/v3',
      synthetic: true,
      decision: 'BLOCKED_SYNTHETIC_FEASIBILITY_ONLY',
      dataset: raw.manifest.approval,
      source_hashes: datasetSourceHashes,
      canonical_projection_hashes: Object.fromEntries(cases.map((item) => [item.ref, sha256(canonical(projectObservation(item.evidence)))])),
      metrics: { overall_descriptive: candidateMetrics, by_split: splitMetrics(rows), feasibility_claim: 'BLOCKED_SYNTHETIC_VALIDATION_AND_HOLDOUT' },
      baseline: { status: baseline.status, receipts: baseline.receipts.length, provenance: baseline.provenance ?? null, metrics: baseline.status === 'MATCHED' ? metrics(baselineRows) : null, comparison: baseline.status === 'MATCHED' ? comparison(rows, baselineRows) : { status: 'BLOCKED_MISSING_OR_UNEQUAL_INFORMATION' } },
      ledger: { reservations_micro_usd: replay.reservedMicroUsd, observed_usage_tokens: replay.observedInputTokens, simulated_usage_estimate_micro_usd: replay.estimatedCostMicroUsd, observed_provider_cost_micro_usd: replay.observedProviderCostMicroUsd, observed_provider_cost_note: 'dry-run mock: $0 actual provider spend; usage-derived estimate is simulated', requests: replay.requests, reserved_input_tokens: replay.reservedInputTokens, orphan_reservations: replay.orphanAttempts.size },
      rows,
    };
    const snapshot = immutableReport(output, report);
    process.stdout.write(JSON.stringify({ out: output, report: snapshot, decision: report.decision, cases: rows.length }, null, 2) + '\n');
  } finally { release(); }
}
if (import.meta.main) {
  try { main(); }
  catch (error) { process.stderr.write(`jev_fidelity_shadow: ${(error as Error).message}\n`); process.exitCode = 1; }
}
