/** Offline primitives for the Jev execution-fidelity shadow benchmark. No I/O occurs here. */
import { createHash } from 'node:crypto';

export const BOUNDARIES = [
  'no_counterfactual_signal', 'signal_not_emitted', 'expected_gate_block',
  'order_not_sent', 'broker_not_filled', 'fill_not_reconciled', 'fidelity_failed', 'unknown',
] as const;
export type Boundary = typeof BOUNDARIES[number];
export const MODEL = 'jev-1.13.0';
export const ENDPOINT = 'https://api.typesafe.ai/v1/systemone';
export const QUESTION_VERSION = 'jev-fidelity-boundary/v1';
export const DATASET_VERSION = 1;
export const THRESHOLD = 0.7;
export const PRICE_MICRO_USD = 2_688;
export const RESERVED_INPUT_TOKENS = 64_000;
export type Json = null | boolean | number | string | Json[] | { [key: string]: Json };
export type Split = 'train' | 'validation' | 'holdout';

export type Observation = {
  counterfactual_signal?: boolean;
  signal_emitted?: boolean;
  gate_blocked?: boolean;
  order_sent?: boolean;
  broker_filled?: boolean;
  fill_reconciled?: boolean;
  fidelity_checks_passed?: boolean;
  relative_delay?: 'none' | 'short' | 'long';
};

const CRITERIA: Record<Boundary, string> = Object.fromEntries(BOUNDARIES.map((boundary) => [
  boundary,
  boundary === 'unknown'
    ? 'Choose unknown only for insufficient minimized evidence.'
    : `Choose only when this is the earliest supported boundary: ${boundary}.`,
])) as Record<Boundary, string>;

/** The entire frozen request contract, excluding the per-case projected state. */
export const QUESTION_CONTRACT = {
  question_version: QUESTION_VERSION,
  projection_schema: 'jev-fidelity-observation/v1',
  model: MODEL,
  questions: {
    boundary: {
      type: 'choice',
      instructions: 'Select the earliest execution-fidelity boundary. Choose unknown when the minimized observations are insufficient.',
      choices: BOUNDARIES,
      criteria: CRITERIA,
    },
  },
} as const;
export const QUESTION = QUESTION_CONTRACT.questions.boundary.instructions;

export type LabelRecord = {
  boundary: Boundary;
  provenance: string;
  adjudication: 'synthetic_author_expectation' | 'human_adjudicated';
  critical: boolean;
};
export type Case = { ref: string; group: string; split: Split; evidence: Record<string, unknown>; label: LabelRecord };
export type Dataset = {
  manifest: {
    version: number;
    approval: { frozen: boolean; synthetic: boolean; id?: string };
    provenance?: Record<string, unknown>;
    file_hashes: Record<string, string>;
    cases: { ref: string; group: string; split: Split; evidence_sha256: string; labels_sha256: string }[];
  };
  evidence: { cases: Record<string, Record<string, unknown>> };
  labels: { version: number; adjudication: string; labels: Record<string, LabelRecord> };
  mocks: { responses: Record<string, unknown> };
};
export type ChoiceResponse = {
  model: typeof MODEL;
  answers: { boundary: { type: 'choice'; choice: Boundary; probabilities: Record<Boundary, number>; confidence: number } };
  usage: { input_tokens: number; output_tokens: number };
};
export type Disposition = 'classified' | 'unknown' | 'abstain' | 'unavailable';
export type ParsedPrediction = {
  rawChoice?: Boundary;
  probabilities?: Record<Boundary, number>;
  confidence?: number;
  disposition: Disposition;
  reason?: string;
};

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}
function safeInteger(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value);
}
function nonBlank(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0;
}
function hash(value: unknown): value is string {
  return typeof value === 'string' && /^[a-f0-9]{64}$/.test(value);
}
export function isBoundary(value: unknown): value is Boundary {
  return typeof value === 'string' && (BOUNDARIES as readonly string[]).includes(value);
}
export function sha256(value: string | Uint8Array): string {
  return createHash('sha256').update(value).digest('hex');
}
export function canonical(value: Json | unknown): string {
  if (value === null) return 'null';
  if (typeof value === 'string' || typeof value === 'boolean') return JSON.stringify(value);
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) throw new Error('canonical_non_finite_number');
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    return `[${value.map((item, index) => {
      if (item === undefined) throw new Error(`canonical_undefined_array:${index}`);
      return canonical(item);
    }).join(',')}]`;
  }
  if (!record(value)) throw new Error('canonical_non_json');
  return `{${Object.keys(value).sort().flatMap((key) => {
    return value[key] === undefined ? [] : [`${JSON.stringify(key)}:${canonical(value[key])}`];
  }).join(',')}}`;
}
function exactKeys(value: Record<string, unknown>, keys: readonly string[]): boolean {
  return Object.keys(value).length === keys.length && keys.every((key) => Object.hasOwn(value, key));
}

/** Field-by-field allowlist; omitted values intentionally remain omitted. */
export function projectObservation(evidence: unknown): Observation {
  if (!record(evidence)) throw new Error('evidence_not_object');
  const projected: Observation = {};
  const booleanKeys = [
    'counterfactual_signal', 'signal_emitted', 'gate_blocked', 'order_sent',
    'broker_filled', 'fill_reconciled', 'fidelity_checks_passed',
  ] as const;
  for (const key of booleanKeys) {
    if (!Object.hasOwn(evidence, key)) continue;
    const value = evidence[key];
    if (typeof value !== 'boolean') throw new Error(`invalid_observation:${key}`);
    projected[key] = value;
  }
  if (Object.hasOwn(evidence, 'relative_delay')) {
    const delay = evidence.relative_delay;
    if (delay !== 'none' && delay !== 'short' && delay !== 'long') throw new Error('invalid_observation:relative_delay');
    projected.relative_delay = delay;
  }
  return projected;
}
export function questionHash(): string {
  return sha256(canonical(QUESTION_CONTRACT));
}
/** Serialize only the researched Jev wire schema; local contract metadata is hash-only. */
function makeProjectedRequest(state: Observation): Json {
  const boundary = QUESTION_CONTRACT.questions.boundary;
  return {
    state,
    model: MODEL,
    questions: {
      boundary: {
        type: boundary.type,
        instructions: boundary.instructions,
        criteria: boundary.criteria,
      },
    },
  };
}
export function makeRequest(untrustedState: Observation | unknown): Json {
  return makeProjectedRequest(projectObservation(untrustedState));
}

export function validateResponse(raw: unknown): ChoiceResponse {
  if (!record(raw) || !exactKeys(raw, ['model', 'answers', 'usage']) || raw.model !== MODEL || !record(raw.answers) || !exactKeys(raw.answers, ['boundary']) || !record(raw.usage)) {
    throw new Error('response_shape_invalid');
  }
  const answer = raw.answers.boundary;
  if (!record(answer) || !exactKeys(answer, ['type', 'choice', 'probabilities', 'confidence']) || answer.type !== 'choice' || !isBoundary(answer.choice) || !record(answer.probabilities)) {
    throw new Error('response_answer_invalid');
  }
  if (typeof answer.confidence !== 'number' || !Number.isFinite(answer.confidence) || answer.confidence < 0 || answer.confidence > 1) {
    throw new Error('response_answer_invalid');
  }
  if (!exactKeys(raw.usage, ['input_tokens', 'output_tokens']) || !safeInteger(raw.usage.input_tokens) || raw.usage.input_tokens < 0 || !safeInteger(raw.usage.output_tokens) || raw.usage.output_tokens < 0) {
    throw new Error('response_usage_invalid');
  }
  if (!exactKeys(answer.probabilities, BOUNDARIES)) throw new Error('response_probabilities_invalid');
  const values = BOUNDARIES.map((boundary) => answer.probabilities[boundary]);
  if (values.some((value) => typeof value !== 'number' || !Number.isFinite(value) || value < 0 || value > 1)) {
    throw new Error('response_probabilities_invalid');
  }
  if (Math.abs(values.reduce((total, value) => total + value, 0) - 1) > 1e-6) throw new Error('response_probability_sum_invalid');
  if (answer.probabilities[answer.choice] !== Math.max(...values)) throw new Error('response_choice_not_maximum');
  return raw as unknown as ChoiceResponse;
}
export function disposition(response: ChoiceResponse, threshold: number): ParsedPrediction {
  if (!Number.isFinite(threshold) || threshold < 0 || threshold > 1) throw new Error('threshold_invalid');
  const answer = response.answers.boundary;
  if (answer.choice === 'unknown') return { rawChoice: answer.choice, probabilities: answer.probabilities, confidence: answer.confidence, disposition: 'unknown', reason: 'model_unknown' };
  if (answer.confidence < threshold) return { rawChoice: answer.choice, probabilities: answer.probabilities, confidence: answer.confidence, disposition: 'abstain', reason: 'confidence_below_threshold' };
  return { rawChoice: answer.choice, probabilities: answer.probabilities, confidence: answer.confidence, disposition: 'classified' };
}

export function validateDataset(data: Dataset, sourceHashes: Record<string, string>): Case[] {
  const manifest = data.manifest;
  if (!record(manifest) || manifest.version !== DATASET_VERSION || !record(manifest.approval) || manifest.approval.frozen !== true || typeof manifest.approval.synthetic !== 'boolean') throw new Error('manifest_not_frozen');
  if (!Array.isArray(manifest.cases) || manifest.cases.length === 0 || !record(data.evidence) || !record(data.evidence.cases) || !record(data.labels) || data.labels.version !== DATASET_VERSION || !record(data.labels.labels) || !record(data.mocks) || !record(data.mocks.responses)) throw new Error('dataset_shape_invalid');
  if (manifest.approval.synthetic && data.labels.adjudication !== 'synthetic_author_expectations_only') throw new Error('dataset_adjudication_invalid');
  if (!manifest.approval.synthetic && Object.values(data.labels.labels).some((label) => label?.adjudication === 'synthetic_author_expectation')) throw new Error('synthetic_label_requires_synthetic_approval');
  for (const file of ['evidence.json', 'labels.json', 'mock-responses.json']) {
    if (!hash(sourceHashes[file])) throw new Error(`source_hash_missing:${file}`);
    if (manifest.file_hashes?.[file] !== sourceHashes[file]) throw new Error(`source_hash_mismatch:${file}`);
  }
  const refs = new Set<string>();
  const groupSplits = new Map<string, Split>();
  const cases: Case[] = [];
  for (const entry of manifest.cases) {
    if (!record(entry) || !nonBlank(entry.ref) || !nonBlank(entry.group) || !['train', 'validation', 'holdout'].includes(entry.split as string) || !hash(entry.evidence_sha256) || !hash(entry.labels_sha256)) throw new Error('manifest_case_invalid');
    if (refs.has(entry.ref)) throw new Error(`duplicate_case:${entry.ref}`);
    refs.add(entry.ref);
    const split = entry.split as Split;
    const priorSplit = groupSplits.get(entry.group);
    if (priorSplit !== undefined && priorSplit !== split) throw new Error(`group_split_contamination:${entry.group}`);
    groupSplits.set(entry.group, split);
    const evidence = data.evidence.cases[entry.ref];
    const label = data.labels.labels[entry.ref];
    if (!record(evidence)) throw new Error(`missing_evidence:${entry.ref}`);
    projectObservation(evidence);
    if (!record(label) || !isBoundary(label.boundary) || !nonBlank(label.provenance) || !['synthetic_author_expectation', 'human_adjudicated'].includes(label.adjudication as string) || typeof label.critical !== 'boolean') throw new Error(`missing_or_invalid_label:${entry.ref}`);
    if (manifest.approval.synthetic !== (label.adjudication === 'synthetic_author_expectation')) throw new Error(`label_approval_mismatch:${entry.ref}`);
    if (sha256(canonical(evidence)) !== entry.evidence_sha256) throw new Error(`evidence_hash_mismatch:${entry.ref}`);
    if (sha256(canonical(label)) !== entry.labels_sha256) throw new Error(`label_hash_mismatch:${entry.ref}`);
    if (!Object.hasOwn(data.mocks.responses, entry.ref)) throw new Error(`missing_mock:${entry.ref}`);
    cases.push({ ref: entry.ref, group: entry.group, split, evidence, label: label as LabelRecord });
  }
  for (const ref of Object.keys(data.evidence.cases)) if (!refs.has(ref)) throw new Error(`orphan_evidence:${ref}`);
  for (const ref of Object.keys(data.labels.labels)) if (!refs.has(ref)) throw new Error(`orphan_label:${ref}`);
  for (const ref of Object.keys(data.mocks.responses)) if (!refs.has(ref)) throw new Error(`orphan_mock:${ref}`);
  return cases;
}

export type HttpResponse = { status: number; url: string; headers: { get(name: string): string | null }; body?: ReadableStream<Uint8Array> | null };
export type Http = (url: string, init: RequestInit & { signal: AbortSignal }) => Promise<HttpResponse>;
export type Clock = () => number;
/** Largest delay accepted by Node/Bun native timers without overflow clamping. */
export const MAX_NATIVE_TIMER_DELAY_MS = 2_147_483_647;
function nativeTimerDelay(value: unknown): value is number {
  return safeInteger(value) && value >= 1 && value <= MAX_NATIVE_TIMER_DELAY_MS;
}
function abortPromise(signal: AbortSignal): Promise<never> {
  return new Promise((_, reject) => {
    if (signal.aborted) reject(new Error('aborted'));
    else signal.addEventListener('abort', () => reject(new Error('aborted')), { once: true });
  });
}
function linkedSignal(external: AbortSignal | undefined, timeoutMs: number): { signal: AbortSignal; close: () => void } {
  const controller = new AbortController();
  const abort = () => controller.abort();
  if (external?.aborted) controller.abort();
  else external?.addEventListener('abort', abort, { once: true });
  const timer = setTimeout(abort, timeoutMs);
  return { signal: controller.signal, close: () => { clearTimeout(timer); external?.removeEventListener('abort', abort); } };
}
/** Rejection cleanup must never outlive the operation deadline. */
function closeResponse(response: HttpResponse): void {
  try { void Promise.resolve(response.body?.cancel()).catch(() => undefined); }
  catch { /* cancellation is best effort after rejection */ }
}
async function boundedBody(body: ReadableStream<Uint8Array> | null | undefined, signal: AbortSignal, maxBytes: number): Promise<string> {
  if (!body) throw new Error('missing_body');
  const reader = body.getReader();
  const chunks: Uint8Array[] = [];
  let size = 0;
  try {
    while (true) {
      const next = await Promise.race([reader.read(), abortPromise(signal)]);
      if (next.done) break;
      size += next.value.byteLength;
      if (size > maxBytes) throw new Error('response_too_large');
      chunks.push(next.value);
    }
  } finally {
    if (signal.aborted || size > maxBytes) void reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
  const bytes = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
  return new TextDecoder().decode(bytes);
}
export type PostOptions = { timeoutMs: number; clock: Clock; signal?: AbortSignal; maxResponseBytes?: number; bearerToken?: string };
export type PostResult = { response?: ChoiceResponse; reason?: string; status?: number; retryAfter?: string | null; /** Null when the duration-clock sample is invalid. */ latencyMs: number | null };
export async function postOnce(http: Http, state: Observation | unknown, options: PostOptions): Promise<PostResult> {
  if (!nativeTimerDelay(options.timeoutMs)) throw new Error('timeout_invalid');
  const maxBytes = options.maxResponseBytes ?? 1_000_000;
  if (!Number.isSafeInteger(maxBytes) || maxBytes < 1) throw new Error('max_response_bytes_invalid');
  if (options.signal?.aborted) return { reason: 'timeout_or_cancelled', latencyMs: 0 };
  return postOnceProjected(http, projectObservation(state), options, maxBytes);
}
/** State has been projected before any caller-visible admission effects. */
async function postOnceProjected(http: Http, state: Observation, options: PostOptions, maxBytes: number): Promise<PostResult> {
  const request = canonical(makeProjectedRequest(state));
  const started = options.clock();
  // Duration clocks should be monotonic. Invalid injected/host samples are unavailable,
  // rather than being coerced into a fabricated zero-duration observation.
  const elapsedSample = (): number | null => {
    const duration = options.clock() - started;
    return Number.isFinite(duration) && duration >= 0 ? duration : null;
  };
  const linked = linkedSignal(options.signal, options.timeoutMs);
  try {
    if (linked.signal.aborted) return { reason: 'timeout_or_cancelled', latencyMs: elapsedSample() };
    const headers: Record<string, string> = { 'content-type': 'application/json' };
    if (options.bearerToken !== undefined) headers.authorization = `Bearer ${options.bearerToken}`;
    const response = await Promise.race([http(ENDPOINT, { method: 'POST', redirect: 'error', signal: linked.signal, headers, body: request }), abortPromise(linked.signal)]);
    if (response.url !== ENDPOINT) {
      closeResponse(response);
      return { reason: 'unexpected_endpoint', latencyMs: elapsedSample() };
    }
    if (response.status !== 200) {
      const retryAfter = response.headers.get('retry-after');
      closeResponse(response);
      return { reason: `http_${response.status}`, status: response.status, retryAfter, latencyMs: elapsedSample() };
    }
    try {
      const text = await boundedBody(response.body, linked.signal, maxBytes);
      let parsed: unknown;
      try { parsed = JSON.parse(text); }
      catch { return { reason: 'invalid_json', latencyMs: elapsedSample() }; }
      if (!record(parsed) || parsed.model !== MODEL) return { reason: 'response_model_invalid', latencyMs: elapsedSample() };
      try { return { response: validateResponse(parsed), latencyMs: elapsedSample() }; }
      catch { return { reason: 'response_schema_invalid', latencyMs: elapsedSample() }; }
    } catch (error) {
      const message = error instanceof Error ? error.message : '';
      const reason = message === 'response_too_large'
        ? 'response_too_large'
        : message === 'missing_body'
          ? 'missing_body'
          : linked.signal.aborted
            ? 'timeout_or_cancelled'
            : 'body_read_failed';
      return { reason, latencyMs: elapsedSample() };
    }
  } catch {
    return { reason: linked.signal.aborted ? 'timeout_or_cancelled' : 'transport_unavailable', latencyMs: elapsedSample() };
  } finally {
    linked.close();
  }
}
export type RetryAfter = { kind: 'missing' | 'invalid' | 'excessive' } | { kind: 'valid'; milliseconds: number };
export function parseRetryAfter(value: string | null, wallNow: number, maxWaitMs = 60_000): RetryAfter {
  if (value === null) return { kind: 'missing' };
  const numeric = /^\s*(?:\d+(?:\.\d*)?|\.\d+)\s*$/.test(value) ? Number(value) * 1_000 : NaN;
  const delay = Number.isFinite(numeric) ? numeric : Date.parse(value) - wallNow;
  if (!Number.isFinite(delay) || delay < 0) return { kind: 'invalid' };
  if (delay > maxWaitMs) return { kind: 'excessive' };
  return { kind: 'valid', milliseconds: delay };
}
/** Compatibility helper; callers needing invalid/excessive distinction use parseRetryAfter. */
export function retryAfterMs(value: string | null, now: number): number | null {
  const parsed = parseRetryAfter(value, now);
  return parsed.kind === 'valid' ? parsed.milliseconds : null;
}
async function abortableSleep(sleep: (ms: number) => Promise<void>, milliseconds: number, signal: AbortSignal): Promise<void> {
  await Promise.race([sleep(milliseconds), abortPromise(signal)]);
  // A synchronous sleep callback can abort before abortPromise is constructed; do not
  // let its resolved promise mask that cancellation and start another reservation.
  if (signal.aborted) throw new Error('aborted');
}
export type RetryOptions = { timeoutMs: number; maxAttempts: number; deadlineMs: number; clock: Clock; wallClock?: Clock; sleep: (ms: number) => Promise<void>; beforeAttempt: () => void | Promise<void>; signal?: AbortSignal; bearerToken?: string; maxResponseBytes?: number };
type PostAttempt = Awaited<ReturnType<typeof postOnce>>;
export type RetryResult = {
  /** The last started HTTP attempt, or the operation stop result when none started. */
  result: PostAttempt;
  /** HTTP requests actually started; reservations are deliberately counted separately. */
  attempts: number;
  /** Reservation-hook invocations, including an admission cancelled immediately after fsync. */
  reservationAttempts: number;
  lastAttempt?: PostAttempt;
  stopReason?: string;
  /** Whole-operation duration, or null when the duration clock becomes invalid. */
  elapsedMs: number | null;
  phase: 'preflight' | 'reservation' | 'post_reservation' | 'attempt' | 'retry_sleep' | 'deadline';
};
export async function postWithRetries(http: Http, state: Observation | unknown, options: RetryOptions): Promise<RetryResult> {
  if (!nativeTimerDelay(options.timeoutMs) || !safeInteger(options.maxAttempts) || options.maxAttempts < 1 || !nativeTimerDelay(options.deadlineMs)) throw new Error('retry_options_invalid');
  if (options.maxResponseBytes !== undefined && (!safeInteger(options.maxResponseBytes) || options.maxResponseBytes < 1)) throw new Error('max_response_bytes_invalid');
  if (options.signal?.aborted) return { result: { reason: 'timeout_or_cancelled', latencyMs: 0 }, attempts: 0, reservationAttempts: 0, stopReason: 'timeout_or_cancelled', elapsedMs: 0, phase: 'preflight' };
  // Projection copies every allowed scalar before durable admission begins. Later hooks
  // cannot mutate the caller-owned object into a different wire payload.
  const stateSnapshot = projectObservation(state);
  const maxBytes = options.maxResponseBytes ?? 1_000_000;
  const began = options.clock();
  let clockInvalid = !Number.isFinite(began);
  let lastElapsed = 0;
  /** A duration clock is an admission control, not a best-effort display value. */
  const elapsedSample = (): number | null => {
    if (clockInvalid) return null;
    const value = options.clock() - began;
    if (!Number.isFinite(value) || value < 0 || value < lastElapsed) {
      clockInvalid = true;
      return null;
    }
    lastElapsed = value;
    return value;
  };
  let attempts = 0;
  let reservationAttempts = 0;
  let lastAttempt: PostAttempt | undefined;
  const finish = (stopReason: string, phase: RetryResult['phase'], resultOverride?: PostAttempt): RetryResult => {
    const elapsedMs = elapsedSample();
    const finalStopReason = elapsedMs === null ? 'invalid_clock' : stopReason;
    return {
      result: resultOverride ?? lastAttempt ?? { reason: finalStopReason, latencyMs: elapsedMs === null ? null : 0 },
      attempts,
      reservationAttempts,
      ...(lastAttempt === undefined ? {} : { lastAttempt }),
      stopReason: finalStopReason,
      elapsedMs,
      phase,
    };
  };
  if (clockInvalid) return finish('invalid_clock', 'preflight');
  const total = linkedSignal(options.signal, options.deadlineMs);
  try {
    for (let ordinal = 1; ordinal <= options.maxAttempts; ordinal++) {
      if (total.signal.aborted) return finish('timeout_or_cancelled', 'deadline');
      const atAdmission = elapsedSample();
      if (atAdmission === null) return finish('invalid_clock', 'deadline');
      if (atAdmission >= options.deadlineMs) return finish('deadline_exhausted', 'deadline');
      reservationAttempts++;
      try {
        await Promise.race([Promise.resolve(options.beforeAttempt()), abortPromise(total.signal)]);
      } catch (error) {
        if (total.signal.aborted) return finish('timeout_or_cancelled', 'reservation');
        throw error;
      }
      // A reservation may consume time or synchronously abort the external signal.
      // Recheck both conditions before counting or starting a request.
      if (total.signal.aborted) return finish('timeout_or_cancelled', 'post_reservation');
      const afterReservation = elapsedSample();
      if (afterReservation === null) return finish('invalid_clock', 'post_reservation');
      const remaining = options.deadlineMs - afterReservation;
      if (remaining < 1) return finish('deadline_exhausted', 'post_reservation');
      const attemptTimeout = Math.min(options.timeoutMs, Math.floor(remaining));
      if (attemptTimeout < 1) return finish('deadline_exhausted', 'post_reservation');
      attempts++;
      lastAttempt = await postOnceProjected(http, stateSnapshot, { timeoutMs: attemptTimeout, clock: options.clock, signal: total.signal, bearerToken: options.bearerToken, maxResponseBytes: options.maxResponseBytes }, maxBytes);
      // Never replace a completed response when its following time sample is invalid.
      const beforeBackoff = elapsedSample();
      if (beforeBackoff === null) return finish('invalid_clock', 'attempt');
      if ((lastAttempt.status !== 429 && lastAttempt.status !== 529) || ordinal === options.maxAttempts) return finish('completed', 'attempt');
      const parsed = parseRetryAfter(lastAttempt.retryAfter ?? null, (options.wallClock ?? Date.now)());
      if (parsed.kind === 'invalid' || parsed.kind === 'excessive') return finish(`retry_after_${parsed.kind}`, 'attempt', { ...lastAttempt, reason: `retry_after_${parsed.kind}` });
      const wait = parsed.kind === 'valid' ? parsed.milliseconds : Math.min(1_000 * 2 ** (ordinal - 1), 10_000);
      if (beforeBackoff + wait >= options.deadlineMs) return finish('retry_deadline_exhausted', 'attempt', { ...lastAttempt, reason: 'retry_deadline_exhausted' });
      try { await abortableSleep(options.sleep, wait, total.signal); }
      catch { return finish(total.signal.aborted ? 'timeout_or_cancelled' : 'retry_sleep_failed', 'retry_sleep'); }
    }
    return finish('max_attempts_exhausted', 'attempt');
  } finally {
    total.close();
  }
}

export type CampaignHeader = {
  version: 3;
  campaign_id: string;
  dataset_hash: string;
  dataset_version: number;
  question_hash: string;
  question_version: string;
  model: typeof MODEL;
  threshold: number;
  mode: 'synthetic-dry-run' | 'live';
  pricing: { per_attempt_micro_usd: number; source: string; billing_contract_verified: boolean };
  limits: { max_cost_micro_usd: number; max_requests: number; max_input_tokens: number; reserved_input_tokens_per_attempt: number };
  baseline?: { file_hash: string; model: string; prompt_hash: string };
};
type Reservation = { seq: number; previous_hash: string; kind: 'reservation'; attempt_id: string; case_ref: string; group: string; split: Split; input_state_hash: string; dataset_hash: string; dataset_version: number; question_hash: string; question_version: string; threshold: number; model: typeof MODEL; reserve_micro_usd: number; request_tokens: number };
type ReceiptOutcome = { disposition: Disposition; raw_choice?: Boundary; probabilities?: Record<Boundary, number>; confidence?: number; reason?: string };
type Receipt = { seq: number; previous_hash: string; kind: 'receipt'; attempt_id: string; case_ref: string; group: string; split: Split; input_state_hash: string; dataset_hash: string; dataset_version: number; question_hash: string; question_version: string; threshold: number; model_requested: typeof MODEL; outcome: ReceiptOutcome; model_returned: typeof MODEL | null; usage: { input_tokens: number; output_tokens: number } | null; estimated_cost_micro_usd: number; observed_provider_cost_micro_usd: number; latency_ms: number; latency_observed: boolean };
export type JournalRecord = Reservation | Receipt;
export type Replay = { reservedMicroUsd: number; requests: number; reservedInputTokens: number; observedInputTokens: number; estimatedCostMicroUsd: number; observedProviderCostMicroUsd: number; completed: Map<string, Receipt>; orphanAttempts: Set<string>; records: JournalRecord[] };
export function journalHash(record: Omit<JournalRecord, 'hash'> | JournalRecord): string {
  const copy = { ...record } as Record<string, unknown>;
  delete copy.hash;
  return sha256(canonical(copy));
}
function estimatedCost(inputTokens: number): number {
  return Math.ceil(inputTokens * 42 / 1_000);
}
function safeReason(value: unknown): value is string {
  return typeof value === 'string' && /^[a-z0-9_]+$/.test(value);
}
function validOutcome(outcome: Record<string, unknown>, receipt: Record<string, unknown>, header: CampaignHeader | undefined): boolean {
  const dispositionValue = outcome.disposition;
  if (!['classified', 'unknown', 'abstain', 'unavailable'].includes(dispositionValue as string)) return false;
  if (dispositionValue === 'unavailable') return exactKeys(outcome, ['disposition', 'reason']) && safeReason(outcome.reason) && receipt.model_returned === null && receipt.usage === null;
  if (!isBoundary(outcome.raw_choice) || !record(outcome.probabilities) || !exactKeys(outcome.probabilities, BOUNDARIES) || typeof outcome.confidence !== 'number' || !Number.isFinite(outcome.confidence) || outcome.confidence < 0 || outcome.confidence > 1 || receipt.model_returned !== MODEL || !record(receipt.usage)) return false;
  const values = BOUNDARIES.map((boundary) => outcome.probabilities[boundary]);
  if (values.some((value) => typeof value !== 'number' || !Number.isFinite(value) || value < 0 || value > 1) || Math.abs(values.reduce((sum, value) => sum + value, 0) - 1) > 1e-6 || outcome.probabilities[outcome.raw_choice] !== Math.max(...values)) return false;
  if (Object.keys(outcome).some((key) => !['disposition', 'raw_choice', 'probabilities', 'confidence', 'reason'].includes(key))) return false;
  if (outcome.reason !== undefined && !safeReason(outcome.reason)) return false;
  if (header) {
    if (dispositionValue === 'classified' && (outcome.raw_choice === 'unknown' || outcome.confidence < header.threshold)) return false;
    if (dispositionValue === 'unknown' && outcome.raw_choice !== 'unknown') return false;
    if (dispositionValue === 'abstain' && (outcome.raw_choice === 'unknown' || outcome.confidence >= header.threshold)) return false;
  }
  return true;
}
function ledgerRecord(raw: unknown, index: number, previous: string, header?: CampaignHeader): JournalRecord {
  if (!record(raw) || raw.seq !== index + 1 || raw.previous_hash !== previous || !hash(raw.hash)) throw new Error('ledger_chain_invalid');
  const reservationKeys = ['seq', 'previous_hash', 'kind', 'attempt_id', 'case_ref', 'group', 'split', 'input_state_hash', 'dataset_hash', 'dataset_version', 'question_hash', 'question_version', 'threshold', 'model', 'reserve_micro_usd', 'request_tokens', 'hash'];
  const receiptKeys = ['seq', 'previous_hash', 'kind', 'attempt_id', 'case_ref', 'group', 'split', 'input_state_hash', 'dataset_hash', 'dataset_version', 'question_hash', 'question_version', 'threshold', 'model_requested', 'outcome', 'model_returned', 'usage', 'estimated_cost_micro_usd', 'observed_provider_cost_micro_usd', 'latency_ms', 'latency_observed', 'hash'];
  if ((raw.kind !== 'reservation' && raw.kind !== 'receipt') || !exactKeys(raw, raw.kind === 'reservation' ? reservationKeys : receiptKeys) || raw.hash !== journalHash(raw as JournalRecord)) throw new Error('ledger_chain_invalid');
  if (!safeInteger(raw.seq) || !nonBlank(raw.attempt_id) || !nonBlank(raw.case_ref) || !nonBlank(raw.group) || !['train', 'validation', 'holdout'].includes(raw.split as string) || !hash(raw.input_state_hash) || !hash(raw.dataset_hash) || !safeInteger(raw.dataset_version) || raw.dataset_version < 1 || !hash(raw.question_hash) || !nonBlank(raw.question_version) || typeof raw.threshold !== 'number' || !Number.isFinite(raw.threshold) || raw.threshold < 0 || raw.threshold > 1) throw new Error('ledger_semantics_invalid');
  if (raw.kind === 'reservation') {
    if (raw.model !== MODEL || !safeInteger(raw.reserve_micro_usd) || raw.reserve_micro_usd <= 0 || !safeInteger(raw.request_tokens) || raw.request_tokens <= 0) throw new Error('ledger_semantics_invalid');
  } else {
    if (raw.model_requested !== MODEL || !record(raw.outcome) || !safeInteger(raw.estimated_cost_micro_usd) || raw.estimated_cost_micro_usd < 0 || !safeInteger(raw.observed_provider_cost_micro_usd) || raw.observed_provider_cost_micro_usd < 0 || !safeInteger(raw.latency_ms) || raw.latency_ms < 0 || typeof raw.latency_observed !== 'boolean' || !validOutcome(raw.outcome, raw, header)) throw new Error('ledger_semantics_invalid');
    if (raw.usage !== null && (!exactKeys(raw.usage, ['input_tokens', 'output_tokens']) || !safeInteger(raw.usage.input_tokens) || raw.usage.input_tokens < 0 || !safeInteger(raw.usage.output_tokens) || raw.usage.output_tokens < 0 || raw.estimated_cost_micro_usd !== estimatedCost(raw.usage.input_tokens))) throw new Error('ledger_semantics_invalid');
    if (raw.usage === null && raw.estimated_cost_micro_usd !== 0) throw new Error('ledger_semantics_invalid');
    if (raw.observed_provider_cost_micro_usd !== 0 && (header?.mode !== 'live' || header.pricing.billing_contract_verified !== true)) throw new Error('observed_cost_unverified');
    if (raw.observed_provider_cost_micro_usd !== 0 && raw.observed_provider_cost_micro_usd !== raw.estimated_cost_micro_usd) throw new Error('observed_cost_not_usage_derived');
  }
  return raw as JournalRecord;
}
export function replayJournal(text: string, header?: CampaignHeader, cases?: Case[]): Replay {
  if (text !== '' && !text.endsWith('\n')) throw new Error('ledger_missing_terminal_newline');
  const caseByRef = new Map((cases ?? []).map((item) => [item.ref, item]));
  const reservations = new Map<string, Reservation>();
  const completed = new Map<string, Receipt>();
  const records: JournalRecord[] = [];
  let previous = 'GENESIS';
  let reserved = 0;
  let requests = 0;
  let reservedTokens = 0;
  let observedTokens = 0;
  let estimated = 0;
  let observed = 0;
  const lines = text === '' ? [] : text.slice(0, -1).split('\n');
  for (const [index, line] of lines.entries()) {
    let parsed: unknown;
    try { parsed = JSON.parse(line); } catch { throw new Error('ledger_torn_or_invalid_json'); }
    const item = ledgerRecord(parsed, index, previous, header);
    previous = (parsed as Record<string, string>).hash;
    records.push(item);
    if (item.kind === 'reservation') {
      if (reservations.has(item.attempt_id)) throw new Error('duplicate_attempt_reservation');
      const expected = header ? caseByRef.get(item.case_ref) : undefined;
      if (header && (!expected || expected.group !== item.group || expected.split !== item.split || item.dataset_hash !== header.dataset_hash || item.dataset_version !== header.dataset_version || item.question_hash !== header.question_hash || item.question_version !== header.question_version || item.threshold !== header.threshold || item.model !== header.model || item.reserve_micro_usd !== header.pricing.per_attempt_micro_usd || item.request_tokens !== header.limits.reserved_input_tokens_per_attempt || item.input_state_hash !== sha256(canonical(projectObservation(expected.evidence))))) throw new Error('ledger_header_or_case_mismatch');
      // Headerless replay remains conservative: a case terminal receipt closes it.
      if (completed.has(item.case_ref)) throw new Error('reservation_after_case_completion');
      reserved = checkedAdd(reserved, item.reserve_micro_usd);
      requests = checkedAdd(requests, 1);
      reservedTokens = checkedAdd(reservedTokens, item.request_tokens);
      reservations.set(item.attempt_id, item);
    } else {
      const reservation = reservations.get(item.attempt_id);
      if (!reservation || reservation.case_ref !== item.case_ref || reservation.group !== item.group || reservation.split !== item.split || reservation.input_state_hash !== item.input_state_hash || reservation.dataset_hash !== item.dataset_hash || reservation.dataset_version !== item.dataset_version || reservation.question_hash !== item.question_hash || reservation.question_version !== item.question_version || reservation.threshold !== item.threshold || reservation.model !== item.model_requested) throw new Error('receipt_without_matching_reservation');
      if (completed.has(item.case_ref)) throw new Error(`duplicate_case_completion:${item.case_ref}`);
      if (item.usage && item.usage.input_tokens > reservation.request_tokens) throw new Error('receipt_usage_exceeds_reservation');
      if (item.estimated_cost_micro_usd > reservation.reserve_micro_usd || item.observed_provider_cost_micro_usd > reservation.reserve_micro_usd) throw new Error('receipt_cost_exceeds_reservation');
      observedTokens = checkedAdd(observedTokens, item.usage?.input_tokens ?? 0);
      estimated = checkedAdd(estimated, item.estimated_cost_micro_usd);
      observed = checkedAdd(observed, item.observed_provider_cost_micro_usd);
      completed.set(item.case_ref, item);
    }
    if (header && (reserved > header.limits.max_cost_micro_usd || requests > header.limits.max_requests || reservedTokens > header.limits.max_input_tokens || observed > header.limits.max_cost_micro_usd || observedTokens > header.limits.max_input_tokens)) throw new Error('ledger_totals_exceed_header_limits');
  }
  const terminalAttempts = new Set([...completed.values()].map((receipt) => receipt.attempt_id));
  return { reservedMicroUsd: reserved, requests, reservedInputTokens: reservedTokens, observedInputTokens: observedTokens, estimatedCostMicroUsd: estimated, observedProviderCostMicroUsd: observed, completed, orphanAttempts: new Set([...reservations.keys()].filter((id) => !terminalAttempts.has(id))), records };
}
function checkedAdd(left: number, right: number): number {
  const sum = left + right;
  if (!Number.isSafeInteger(sum)) throw new Error('ledger_total_overflow');
  return sum;
}
export function reservationRecord(header: CampaignHeader, item: Case, attemptId: string): Reservation {
  return { seq: 0, previous_hash: '', kind: 'reservation', attempt_id: attemptId, case_ref: item.ref, group: item.group, split: item.split, input_state_hash: sha256(canonical(projectObservation(item.evidence))), dataset_hash: header.dataset_hash, dataset_version: header.dataset_version, question_hash: header.question_hash, question_version: header.question_version, threshold: header.threshold, model: MODEL, reserve_micro_usd: header.pricing.per_attempt_micro_usd, request_tokens: header.limits.reserved_input_tokens_per_attempt };
}
export function receiptRecord(attempt: Reservation, prediction: ParsedPrediction, response: ChoiceResponse | undefined, latencyMs: number, latencyObserved = false): Omit<Receipt, 'seq' | 'previous_hash'> {
  if (!Number.isFinite(latencyMs) || latencyMs < 0) throw new Error('latency_invalid');
  if ((prediction.disposition === 'unavailable') !== (response === undefined)) throw new Error('receipt_prediction_response_mismatch');
  const reason = prediction.disposition === 'unavailable' ? prediction.reason ?? 'unavailable' : prediction.reason;
  if (reason !== undefined && !safeReason(reason)) throw new Error('receipt_reason_invalid');
  const outcome: ReceiptOutcome = prediction.disposition === 'unavailable'
    ? { disposition: 'unavailable', reason: reason! }
    : { disposition: prediction.disposition, raw_choice: prediction.rawChoice!, probabilities: prediction.probabilities!, confidence: prediction.confidence!, ...(reason === undefined ? {} : { reason }) };
  const inputTokens = response?.usage.input_tokens ?? 0;
  return { kind: 'receipt', attempt_id: attempt.attempt_id, case_ref: attempt.case_ref, group: attempt.group, split: attempt.split, input_state_hash: attempt.input_state_hash, dataset_hash: attempt.dataset_hash, dataset_version: attempt.dataset_version, question_hash: attempt.question_hash, question_version: attempt.question_version, threshold: attempt.threshold, model_requested: attempt.model, outcome, model_returned: response?.model ?? null, usage: response?.usage ?? null, estimated_cost_micro_usd: estimatedCost(inputTokens), observed_provider_cost_micro_usd: 0, latency_ms: Math.max(0, Math.trunc(latencyMs)), latency_observed: latencyObserved };
}

export type MetricRow = { ref?: string; group?: string; split?: Split; actual?: Boundary; critical?: boolean; rawChoice?: Boundary; probabilities?: Record<Boundary, number>; confidence?: number; disposition: Disposition; latencyMs?: number; latencyObserved?: boolean; attempts: number; reason?: string };
function percentile(values: number[], percentileValue: number): number | null {
  if (values.length === 0) return null;
  const sorted = [...values].sort((left, right) => left - right);
  return sorted[Math.min(sorted.length - 1, Math.max(0, Math.ceil(percentileValue * sorted.length) - 1))]!;
}
function predictionColumn(row: MetricRow): Boundary | 'abstain' | 'unavailable' {
  if (row.disposition === 'abstain') return 'abstain';
  if (row.disposition === 'unavailable') return 'unavailable';
  return row.rawChoice ?? 'unavailable';
}
function operationalSuccess(row: MetricRow): boolean {
  return (row.disposition === 'classified' || row.disposition === 'unknown') && row.actual === row.rawChoice;
}
/** Primary accuracy denominators include every labeled case; gated outcomes are misses. */
export function metrics(rows: MetricRow[]) {
  const labeled = rows.filter((row) => row.actual !== undefined);
  const scored = labeled.filter((row) => row.disposition === 'classified' || row.disposition === 'unknown');
  const correct = labeled.filter(operationalSuccess).length;
  const conditionalCorrect = scored.filter(operationalSuccess).length;
  const columns: (Boundary | 'abstain' | 'unavailable')[] = [...BOUNDARIES, 'abstain', 'unavailable'];
  const support = Object.fromEntries(BOUNDARIES.map((boundary) => [boundary, labeled.filter((row) => row.actual === boundary).length])) as Record<Boundary, number>;
  const confusion = Object.fromEntries(BOUNDARIES.map((actual) => [actual, Object.fromEntries(columns.map((predicted) => [predicted, labeled.filter((row) => row.actual === actual && predictionColumn(row) === predicted).length]))])) as Record<Boundary, Record<Boundary | 'abstain' | 'unavailable', number>>;
  const recall = Object.fromEntries(BOUNDARIES.map((boundary) => [boundary, support[boundary] === 0 ? null : confusion[boundary][boundary] / support[boundary]])) as Record<Boundary, number | null>;
  const precision = Object.fromEntries(BOUNDARIES.map((boundary) => {
    const denominator = labeled.filter((row) => predictionColumn(row) === boundary).length;
    return [boundary, denominator === 0 ? null : confusion[boundary][boundary] / denominator];
  })) as Record<Boundary, number | null>;
  const distributions = labeled.filter((row) => row.probabilities !== undefined);
  const brierValues = distributions.map((row) => BOUNDARIES.reduce((sum, boundary) => sum + (row.probabilities![boundary] - (row.actual === boundary ? 1 : 0)) ** 2, 0));
  // Exact-k ranking: ties first prefer the provider's committed choice, then frozen enum order.
  // This keeps a top-3 set at three labels rather than expanding it to every tied label.
  const topChoices = (row: MetricRow) => [...BOUNDARIES].sort((left, right) => {
    const probabilityDifference = row.probabilities![right] - row.probabilities![left];
    if (probabilityDifference !== 0) return probabilityDifference;
    if (row.rawChoice === left) return -1;
    if (row.rawChoice === right) return 1;
    return BOUNDARIES.indexOf(left) - BOUNDARIES.indexOf(right);
  }).slice(0, 3);
  const committedCategoricalHit = (row: MetricRow) => (row.disposition === 'classified' || row.disposition === 'unknown') && row.actual === row.rawChoice;
  // Primary top-3 retains every labeled case. A committed correct categorical choice is
  // rank-1 (and therefore top-3) even when no distribution was recorded; an incorrect
  // unranked choice remains a miss, while abstain/unavailable remain operational misses.
  const topKCorrect = labeled.filter((row) => committedCategoricalHit(row) || ((row.disposition === 'classified' || row.disposition === 'unknown') && row.probabilities !== undefined && topChoices(row).includes(row.actual!))).length;
  const validTopK = distributions.filter((row) => topChoices(row).includes(row.actual!)).length;
  // Calibration attaches confidence to the provider's raw choice, independently of
  // threshold policy. Operational accuracy remains separately visible for abstentions.
  const hasConfidence = (row: MetricRow) => typeof row.confidence === 'number' && Number.isFinite(row.confidence) && row.confidence >= 0 && row.confidence <= 1;
  const confidencePresent = labeled.filter(hasConfidence);
  const confidenceRows = confidencePresent.filter((row) => isBoundary(row.rawChoice));
  const unscorableConfidence = confidencePresent.length - confidenceRows.length;
  const bins = Array.from({ length: 10 }, (_, index) => ({ lower: index / 10, upper: (index + 1) / 10, count: 0, rawAccuracySum: 0, operationalAccuracySum: 0, confidenceSum: 0 }));
  for (const row of confidenceRows) {
    const confidence = row.confidence!;
    const bin = bins[Math.min(9, Math.floor(confidence * 10))]!;
    bin.count++;
    bin.confidenceSum += confidence;
    bin.rawAccuracySum += row.rawChoice === row.actual ? 1 : 0;
    bin.operationalAccuracySum += operationalSuccess(row) ? 1 : 0;
  }
  const macroValues = Object.values(recall).filter((value): value is number => value !== null);
  const observedLatencies = rows.filter((row) => row.latencyObserved && row.latencyMs !== undefined).map((row) => row.latencyMs!);
  const attempts = rows.reduce((total, row) => total + row.attempts, 0);
  return {
    total: rows.length,
    input_invalid: rows.filter((row) => row.reason === 'input_invalid').length,
    unlabeled: rows.length - labeled.length,
    labeled: labeled.length,
    unknown: rows.filter((row) => row.disposition === 'unknown').length,
    abstain: rows.filter((row) => row.disposition === 'abstain').length,
    unavailable: rows.filter((row) => row.disposition === 'unavailable').length,
    unavailable_critical: rows.filter((row) => row.critical && row.disposition === 'unavailable').length,
    support,
    defined_class_support: Object.fromEntries(BOUNDARIES.filter((boundary) => support[boundary] > 0).map((boundary) => [boundary, support[boundary]])),
    absent_class_macro_handling: 'excluded_from_macro_recall',
    confusion,
    precision,
    recall,
    macro_recall: macroValues.length ? macroValues.reduce((sum, value) => sum + value, 0) / macroValues.length : null,
    top1: { denominator: labeled.length, correct, accuracy: labeled.length ? correct / labeled.length : null },
    topk: { k: 3, denominator: labeled.length, correct: topKCorrect, accuracy: labeled.length ? topKCorrect / labeled.length : null },
    conditional: { denominator: scored.length, correct: conditionalCorrect, accuracy: scored.length ? conditionalCorrect / scored.length : null, valid_distribution_top3: { denominator: distributions.length, correct: validTopK, accuracy: distributions.length ? validTopK / distributions.length : null } },
    coverage: labeled.length ? scored.length / labeled.length : null,
    end_to_end_accuracy: labeled.length ? correct / labeled.length : null,
    critical_paired_misses: { denominator: labeled.filter((row) => row.critical).length, misses: labeled.filter((row) => row.critical && !operationalSuccess(row)).length },
    latency_ms: {
      status: observedLatencies.length ? 'observed_provider' : 'unavailable_not_observed',
      case_denominator: observedLatencies.length,
      case_p50: percentile(observedLatencies, 0.5),
      case_p95: percentile(observedLatencies, 0.95),
      attempt_status: 'unavailable_no_per_attempt_samples',
      attempt_denominator: 0,
      attempt_p50: null,
      attempt_p95: null,
    },
    retries: { attempts, retries: rows.reduce((total, row) => total + Math.max(0, row.attempts - 1), 0), error_rate: labeled.length ? labeled.filter((row) => row.disposition === 'unavailable').length / labeled.length : null },
    distributions: {
      valid: distributions.length,
      missing: labeled.length - distributions.length,
      brier: brierValues.length ? brierValues.reduce((sum, value) => sum + value, 0) / brierValues.length : null,
      confidence_calibration_denominator: confidenceRows.length,
      missing_confidence: labeled.length - confidencePresent.length,
      unscorable_confidence: unscorableConfidence,
      calibration: bins.map((bin) => ({ range: [bin.lower, bin.upper], count: bin.count, accuracy: bin.count ? bin.rawAccuracySum / bin.count : null, operational_accuracy: bin.count ? bin.operationalAccuracySum / bin.count : null, confidence: bin.count ? bin.confidenceSum / bin.count : null })),
    },
    grouped_paired_bootstrap: { status: 'unavailable_without_matched_baseline', seed: 2012 },
  };
}

export type BaselineReceipt = { case_ref: string; input_state_hash: string; raw_choice?: Boundary; probabilities?: Record<Boundary, number>; confidence?: number; latency_ms?: number; usage?: { input_tokens: number; output_tokens: number }; observed_cost_micro_usd?: number };
export type Baseline = { version: 1; model: string; prompt_hash: string; receipts: BaselineReceipt[] };
function validateBaselineReceipt(item: Record<string, unknown>): item is BaselineReceipt {
  const keys = ['case_ref', 'input_state_hash', 'raw_choice', 'probabilities', 'confidence', 'latency_ms', 'usage', 'observed_cost_micro_usd'];
  if (Object.keys(item).some((key) => !keys.includes(key)) || !nonBlank(item.case_ref) || !hash(item.input_state_hash)) return false;
  if (item.raw_choice !== undefined && !isBoundary(item.raw_choice)) return false;
  if (item.probabilities !== undefined) {
    if (!record(item.probabilities) || !exactKeys(item.probabilities, BOUNDARIES)) return false;
    const values = BOUNDARIES.map((boundary) => item.probabilities[boundary]);
    if (values.some((value) => typeof value !== 'number' || !Number.isFinite(value) || value < 0 || value > 1) || Math.abs(values.reduce((sum, value) => sum + value, 0) - 1) > 1e-6) return false;
    if (!item.raw_choice || item.probabilities[item.raw_choice] !== Math.max(...values)) return false;
  }
  if (item.confidence !== undefined && (typeof item.confidence !== 'number' || !Number.isFinite(item.confidence) || item.confidence < 0 || item.confidence > 1)) return false;
  if (item.latency_ms !== undefined && (typeof item.latency_ms !== 'number' || !Number.isFinite(item.latency_ms) || item.latency_ms < 0)) return false;
  if (item.usage !== undefined && (!record(item.usage) || !exactKeys(item.usage, ['input_tokens', 'output_tokens']) || !safeInteger(item.usage.input_tokens) || item.usage.input_tokens < 0 || !safeInteger(item.usage.output_tokens) || item.usage.output_tokens < 0)) return false;
  return item.observed_cost_micro_usd === undefined || (typeof item.observed_cost_micro_usd === 'number' && Number.isFinite(item.observed_cost_micro_usd) && item.observed_cost_micro_usd >= 0);
}
export function ingestBaseline(raw: unknown, header: CampaignHeader, cases: Case[]): { status: string; receipts: BaselineReceipt[]; provenance?: { model: string; prompt_hash: string } } {
  if (!record(raw) || !exactKeys(raw, ['version', 'model', 'prompt_hash', 'receipts']) || raw.version !== 1 || !nonBlank(raw.model) || !hash(raw.prompt_hash) || !Array.isArray(raw.receipts)) throw new Error('baseline_shape_invalid');
  if (header.baseline && (raw.model !== header.baseline.model || raw.prompt_hash !== header.baseline.prompt_hash)) throw new Error('baseline_provenance_mismatch');
  // A frontier baseline has independent prompt provenance. Exact projected states, not
  // an identical prompt, establish the matched-input comparison contract.
  const expected = new Map(cases.map((item) => [item.ref, sha256(canonical(projectObservation(item.evidence)))]));
  const seen = new Set<string>();
  const receipts: BaselineReceipt[] = [];
  for (const item of raw.receipts) {
    if (!record(item) || !validateBaselineReceipt(item) || expected.get(item.case_ref) !== item.input_state_hash || seen.has(item.case_ref)) throw new Error('baseline_unmatched_input');
    seen.add(item.case_ref);
    receipts.push(item);
  }
  const status = receipts.length === cases.length ? 'MATCHED' : 'BLOCKED_INCOMPLETE_MATCHED_INPUT';
  return { status, receipts, provenance: { model: raw.model, prompt_hash: raw.prompt_hash } };
}
export function baselineMetricRows(receipts: BaselineReceipt[], cases: Case[]): MetricRow[] {
  const byRef = new Map(cases.map((item) => [item.ref, item]));
  return receipts.map((receipt) => {
    const item = byRef.get(receipt.case_ref)!;
    return { ref: item.ref, group: item.group, split: item.split, actual: item.label.boundary, critical: item.label.critical, rawChoice: receipt.raw_choice, probabilities: receipt.probabilities, confidence: receipt.confidence, disposition: receipt.raw_choice === 'unknown' ? 'unknown' : receipt.raw_choice ? 'classified' : 'unavailable', latencyMs: receipt.latency_ms, latencyObserved: receipt.latency_ms !== undefined, attempts: 1, ...(receipt.raw_choice ? {} : { reason: 'baseline_categorical_missing_choice' }) };
  });
}
export function comparison(candidate: MetricRow[], baseline: MetricRow[]) {
  const candidateByRef = new Map(candidate.filter((row) => row.ref).map((row) => [row.ref!, row]));
  const baselineByRef = new Map(baseline.filter((row) => row.ref).map((row) => [row.ref!, row]));
  if (candidateByRef.size !== candidate.length || baselineByRef.size !== baseline.length || candidateByRef.size !== baselineByRef.size || [...candidateByRef.keys()].some((ref) => {
    const candidateRow = candidateByRef.get(ref)!;
    const baselineRow = baselineByRef.get(ref);
    return !baselineRow
      || candidateRow.actual !== baselineRow.actual
      || candidateRow.group !== baselineRow.group
      || candidateRow.critical !== baselineRow.critical
      || ((candidateRow.split !== undefined || baselineRow.split !== undefined) && candidateRow.split !== baselineRow.split);
  })) return { status: 'BLOCKED_MISSING_OR_UNEQUAL_INFORMATION' as const };
  const candidateMetrics = metrics(candidate);
  const baselineMetrics = metrics(baseline);
  let criticalAdditionalMisses = 0;
  for (const [ref, candidateRow] of candidateByRef) {
    const baselineRow = baselineByRef.get(ref)!;
    if (candidateRow.critical && !operationalSuccess(candidateRow) && operationalSuccess(baselineRow)) criticalAdditionalMisses++;
  }
  return { status: 'DESCRIPTIVE_ONLY_SYNTHETIC_BLOCKED' as const, macro_recall_delta: candidateMetrics.macro_recall === null || baselineMetrics.macro_recall === null ? null : candidateMetrics.macro_recall - baselineMetrics.macro_recall, critical_additional_misses: criticalAdditionalMisses, grouped_interval: groupedPairedBootstrap(candidate, baseline) };
}
/** Deterministic group-resampled paired interval; pairs are keyed by case ID, never array order. */
export function groupedPairedBootstrap(candidate: MetricRow[], baseline: MetricRow[], seed = 2012, iterations = 400) {
  const candidateByRef = new Map(candidate.filter((row) => row.ref).map((row) => [row.ref!, row]));
  const baselineByRef = new Map(baseline.filter((row) => row.ref).map((row) => [row.ref!, row]));
  if (candidateByRef.size !== candidate.length || baselineByRef.size !== baseline.length || candidateByRef.size !== baselineByRef.size || [...candidateByRef.keys()].some((ref) => !baselineByRef.has(ref) || candidateByRef.get(ref)!.group !== baselineByRef.get(ref)!.group)) return { status: 'unavailable_unmatched_rows', seed, iterations: 0 };
  const groups = [...new Set(candidate.map((row) => row.group ?? row.ref ?? 'ungrouped'))];
  if (groups.length < 2) return { status: 'unavailable_insufficient_groups', seed, iterations: 0 };
  const byGroup = (rows: MetricRow[]) => new Map(groups.map((group) => [group, rows.filter((row) => (row.group ?? row.ref ?? 'ungrouped') === group)]));
  const candidates = byGroup(candidate);
  const baselines = byGroup(baseline);
  let state = seed >>> 0;
  const random = () => ((state = (Math.imul(state, 1664525) + 1013904223) >>> 0) / 2 ** 32);
  const deltas: number[] = [];
  for (let run = 0; run < iterations; run++) {
    const selected = Array.from({ length: groups.length }, () => groups[Math.floor(random() * groups.length)]!);
    const left = metrics(selected.flatMap((group) => candidates.get(group)!)).end_to_end_accuracy;
    const right = metrics(selected.flatMap((group) => baselines.get(group)!)).end_to_end_accuracy;
    if (left !== null && right !== null) deltas.push(left - right);
  }
  deltas.sort((left, right) => left - right);
  return { status: deltas.length ? 'available' : 'unavailable_no_labeled_rows', seed, iterations: deltas.length, end_to_end_accuracy_delta: { p025: percentile(deltas, 0.025), p50: percentile(deltas, 0.5), p975: percentile(deltas, 0.975) } };
}
