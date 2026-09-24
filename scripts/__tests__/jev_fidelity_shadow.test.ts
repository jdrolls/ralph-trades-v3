import { test, expect } from 'bun:test';
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import {
  BOUNDARIES, ENDPOINT, MAX_NATIVE_TIMER_DELAY_MS, MODEL, PRICE_MICRO_USD, QUESTION_CONTRACT, RESERVED_INPUT_TOKENS, canonical,
  baselineMetricRows, comparison, disposition, groupedPairedBootstrap, ingestBaseline, journalHash, makeRequest,
  metrics, parseRetryAfter, postOnce, postWithRetries, projectObservation, questionHash,
  receiptRecord, replayJournal, reservationRecord, sha256, validateDataset, validateResponse,
  type CampaignHeader, type Dataset,
} from '../lib/jev_fidelity_shadow.ts';

const ROOT = resolve(import.meta.dir, '../..');
const fixture = join(import.meta.dir, '../__fixtures__/jev_fidelity_boundary');
const files = ['evidence.json', 'labels.json', 'mock-responses.json'];
const load = (): Dataset => ({
  manifest: JSON.parse(readFileSync(join(fixture, 'manifest.json'), 'utf8')),
  evidence: JSON.parse(readFileSync(join(fixture, 'evidence.json'), 'utf8')),
  labels: JSON.parse(readFileSync(join(fixture, 'labels.json'), 'utf8')),
  mocks: JSON.parse(readFileSync(join(fixture, 'mock-responses.json'), 'utf8')),
});
const hashes = () => Object.fromEntries(files.map((name) => [name, sha256(readFileSync(join(fixture, name)))]));
function header(data: Dataset): CampaignHeader {
  return { version: 3, campaign_id: 'campaign', dataset_hash: sha256(readFileSync(join(fixture, 'manifest.json'))), dataset_version: 1, question_hash: questionHash(), question_version: 'jev-fidelity-boundary/v1', model: MODEL, threshold: .7, mode: 'synthetic-dry-run', pricing: { per_attempt_micro_usd: PRICE_MICRO_USD, source: 'test', billing_contract_verified: false }, limits: { max_cost_micro_usd: 100_000, max_requests: 10, max_input_tokens: 640_000, reserved_input_tokens_per_attempt: RESERVED_INPUT_TOKENS } };
}
function seal(record: any, seq: number, previous = 'GENESIS'): any {
  const base = { ...record, seq, previous_hash: previous };
  return { ...base, hash: journalHash(base) };
}
function stream(text: string): ReadableStream<Uint8Array> {
  return new ReadableStream({ start(controller) { controller.enqueue(new TextEncoder().encode(text)); controller.close(); } });
}
function response(body: unknown, status = 200, url = ENDPOINT, retryAfter?: string) {
  return { status, url, headers: new Headers(retryAfter ? { 'retry-after': retryAfter } : {}), body: stream(typeof body === 'string' ? body : JSON.stringify(body)) };
}

function row(actual: any, rawChoice: any, dispositionValue: any, extras: object = {}) {
  return { ref: `${actual}-${rawChoice}-${dispositionValue}`, group: `${actual}`, actual, critical: actual === 'fidelity_failed', rawChoice, disposition: dispositionValue, attempts: 1, ...extras };
}

test('dataset rejects empty/whitespace IDs, invalid labels, missing mocks, malformed observations, and unsafe adjudication', () => {
  const data = load();
  expect(validateDataset(data, hashes())).toHaveLength(10);
  for (const mutate of [
    (value: any) => value.manifest.cases = [],
    (value: any) => value.manifest.cases[0].ref = ' ',
    (value: any) => value.manifest.cases[0].group = '\t',
    (value: any) => delete value.labels.labels.c01,
    (value: any) => delete value.mocks.responses.c01,
    (value: any) => value.evidence.cases.c01.counterfactual_signal = 'false',
  ]) {
    const bad = structuredClone(data); mutate(bad); expect(() => validateDataset(bad, hashes())).toThrow();
  }
  const nonsynthetic = structuredClone(data); nonsynthetic.manifest.approval.synthetic = false;
  expect(() => validateDataset(nonsynthetic, hashes())).toThrow('synthetic_label_requires_synthetic_approval');
  expect(projectObservation(JSON.parse(readFileSync(join(fixture, 'evidence.json'), 'utf8')).cases.c01)).not.toHaveProperty('observed_stage_count');
});

test('projection copies only own allowlisted observations without invoking inherited getters', () => {
  const inheritedValid = Object.create({ gate_blocked: false, relative_delay: 'long' });
  expect(projectObservation(inheritedValid)).toEqual({});
  const inheritedInvalid = Object.create({ gate_blocked: 'false', relative_delay: 'invalid' });
  expect(projectObservation(inheritedInvalid)).toEqual({});
  let getterCalls = 0;
  const getterPrototype = {};
  Object.defineProperties(getterPrototype, {
    gate_blocked: { enumerable: true, get: () => { getterCalls++; throw new Error('inherited getter read'); } },
    relative_delay: { enumerable: true, get: () => { getterCalls++; throw new Error('inherited getter read'); } },
  });
  expect(projectObservation(Object.create(getterPrototype))).toEqual({});
  expect(getterCalls).toBe(0);
  const inheritedWithOwn = Object.create({ gate_blocked: false, relative_delay: 'long' });
  inheritedWithOwn.gate_blocked = true; inheritedWithOwn.relative_delay = 'short';
  expect(projectObservation(inheritedWithOwn)).toEqual({ gate_blocked: true, relative_delay: 'short' });
  const nullPrototype = Object.assign(Object.create(null), {
    counterfactual_signal: false, signal_emitted: true, gate_blocked: false, order_sent: true,
    broker_filled: false, fill_reconciled: true, fidelity_checks_passed: false, relative_delay: 'none',
  });
  expect(projectObservation(nullPrototype)).toEqual({
    counterfactual_signal: false, signal_emitted: true, gate_blocked: false, order_sent: true,
    broker_filled: false, fill_reconciled: true, fidelity_checks_passed: false, relative_delay: 'none',
  });
  const booleanValues = {
    counterfactual_signal: false, signal_emitted: true, gate_blocked: false, order_sent: true,
    broker_filled: false, fill_reconciled: true, fidelity_checks_passed: false,
  } as const;
  const changingOwnGetters = (reads: Record<string, number>) => Object.defineProperties({}, Object.fromEntries(
    Object.entries(booleanValues).map(([key, value]) => [key, {
      enumerable: true,
      get: () => { reads[key] = (reads[key] ?? 0) + 1; return reads[key] === 1 ? value : 'synthetic_untrusted_text'; },
    }]),
  ));
  const projectionReads: Record<string, number> = {};
  expect(projectObservation(changingOwnGetters(projectionReads))).toEqual(booleanValues);
  expect(projectionReads).toEqual(Object.fromEntries(Object.keys(booleanValues).map((key) => [key, 1])));
  const wireReads: Record<string, number> = {};
  expect((makeRequest(changingOwnGetters(wireReads)) as any).state).toEqual(booleanValues);
  expect(wireReads).toEqual(Object.fromEntries(Object.keys(booleanValues).map((key) => [key, 1])));
});

test('question hash freezes local metadata while the wire request exactly matches the Jev schema', () => {
  const request = makeRequest({ counterfactual_signal: false, injection: 'never upload' } as any) as any;
  expect(Object.keys(request).sort()).toEqual(['model', 'questions', 'state']);
  expect(Object.keys(request.state)).toEqual(['counterfactual_signal']);
  expect(Object.keys(request.questions)).toEqual(['boundary']);
  expect(Object.keys(request.questions.boundary).sort()).toEqual(['criteria', 'instructions', 'type']);
  expect(request.questions.boundary).toEqual({
    type: 'choice',
    instructions: QUESTION_CONTRACT.questions.boundary.instructions,
    criteria: QUESTION_CONTRACT.questions.boundary.criteria,
  });
  expect(canonical(request)).not.toContain('injection');
  expect(canonical(request)).not.toContain('question_version');
  expect(canonical(request)).not.toContain('projection_schema');
  expect(canonical(request)).not.toContain('choices');
  expect(questionHash()).toBe(sha256(canonical(QUESTION_CONTRACT)));
  expect(questionHash()).toMatch(/^[a-f0-9]{64}$/);
  expect(questionHash()).not.toBe(sha256(canonical({ ...QUESTION_CONTRACT, projection_schema: 'changed' })));
  expect(questionHash()).not.toBe(sha256(canonical({ ...QUESTION_CONTRACT, question_version: 'changed' })));
  const changedChoices = structuredClone(QUESTION_CONTRACT) as any;
  changedChoices.questions.boundary.choices = ['unknown'];
  expect(questionHash()).not.toBe(sha256(canonical(changedChoices)));
});

test('boundary enum exactly matches the existing Python evaluator source without importing it', () => {
  const source = readFileSync(join(ROOT, 'scripts/fidelity_evaluator.py'), 'utf8');
  const declaration = source.match(/ALLOWED_BOUNDARIES\s*=\s*frozenset\(\{([\s\S]*?)\}\)/);
  expect(declaration).not.toBeNull();
  const pythonBoundaries = [...declaration![1]!.matchAll(/"([a-z_]+)"/g)].map((match) => match[1]);
  expect(pythonBoundaries).toEqual([...BOUNDARIES]);
});

test('response validator rejects malformed model/question/probability cases including Infinity, ties remain valid', () => {
  const valid: any = structuredClone(load().mocks.responses.c01);
  expect(validateResponse(valid)).toEqual(valid);
  for (const mutate of [
    (value: any) => value.model = 'wrong',
    (value: any) => delete value.answers.boundary,
    (value: any) => value.answers.boundary.choice = 'not-an-enum',
    (value: any) => value.answers.boundary.probabilities.unknown = Infinity,
    (value: any) => value.answers.boundary.probabilities.unknown = -.1,
    (value: any) => value.answers.boundary.probabilities.unknown = 2,
    (value: any) => { value.answers.boundary.probabilities.unknown = .5; },
  ]) { const bad = structuredClone(valid); mutate(bad); expect(() => validateResponse(bad)).toThrow(); }
  const tie = structuredClone(valid); tie.answers.boundary.probabilities.no_counterfactual_signal = .5; tie.answers.boundary.probabilities.signal_not_emitted = .5; tie.answers.boundary.choice = 'signal_not_emitted';
  expect(validateResponse(tie).answers.boundary.choice).toBe('signal_not_emitted');
});

test('transport validates local inputs and native timer bounds before effects, snapshots safe requests, and bounds responses', async () => {
  const controller = new AbortController(); controller.abort(); let called = 0;
  expect([(await postOnce((async () => { called++; throw new Error('network'); }) as any, {}, { timeoutMs: 5, clock: () => 0, signal: controller.signal })).reason, called]).toEqual(['timeout_or_cancelled', 0]);
  await expect(postOnce((async () => { called++; return response({}); }) as any, {}, { timeoutMs: 1, maxResponseBytes: NaN, clock: () => 0 })).rejects.toThrow('max_response_bytes_invalid');

  const rejectedInputs = await Promise.all([{ relative_delay: 'bogus' }, null].map(async (state) => {
    let hooks = 0; let requests = 0;
    try {
      await postWithRetries((async () => { requests++; return response({}); }) as any, state, { timeoutMs: 1, maxAttempts: 1, deadlineMs: 10, clock: () => 0, sleep: async () => {}, beforeAttempt: () => { hooks++; } });
      return ['accepted', hooks, requests];
    } catch (error) { return [error instanceof Error ? error.message : 'unknown', hooks, requests]; }
  }));
  expect(rejectedInputs).toEqual([['invalid_observation:relative_delay', 0, 0], ['evidence_not_object', 0, 0]]);

  let invalidGetterReads = 0; let invalidGetterHooks = 0; let invalidGetterRequests = 0;
  const invalidFirstGetter = Object.defineProperty({}, 'order_sent', {
    enumerable: true,
    get: () => { invalidGetterReads++; return 'synthetic_untrusted_text'; },
  });
  await expect(postWithRetries((async () => { invalidGetterRequests++; return response({}); }) as any, invalidFirstGetter, {
    timeoutMs: 1, maxAttempts: 1, deadlineMs: 10, clock: () => 0, sleep: async () => {}, beforeAttempt: () => { invalidGetterHooks++; },
  })).rejects.toThrow('invalid_observation:order_sent');
  expect([invalidGetterReads, invalidGetterHooks, invalidGetterRequests]).toEqual([1, 0, 0]);

  const overflow = async (kind: 'once' | 'timeout' | 'deadline') => {
    let hooks = 0; let requests = 0;
    try {
      if (kind === 'once') await postOnce((async () => { requests++; return response({}); }) as any, {}, { timeoutMs: MAX_NATIVE_TIMER_DELAY_MS + 1, clock: () => 0 });
      else await postWithRetries((async () => { requests++; return response({}); }) as any, {}, { timeoutMs: kind === 'timeout' ? MAX_NATIVE_TIMER_DELAY_MS + 1 : 1, maxAttempts: 1, deadlineMs: kind === 'deadline' ? MAX_NATIVE_TIMER_DELAY_MS + 1 : 1, clock: () => 0, sleep: async () => {}, beforeAttempt: () => { hooks++; } });
      return ['accepted', hooks, requests];
    } catch (error) { return [error instanceof Error ? error.message : 'unknown', hooks, requests]; }
  };
  expect(await Promise.all(['once', 'timeout', 'deadline'].map((kind) => overflow(kind as 'once' | 'timeout' | 'deadline')))).toEqual([
    ['timeout_invalid', 0, 0], ['retry_options_invalid', 0, 0], ['retry_options_invalid', 0, 0],
  ]);

  let requestBody = ''; const valid = await postOnce((async (_url: string, init: RequestInit) => { requestBody = String(init.body); return response(load().mocks.responses.c01); }) as any, { counterfactual_signal: true, ignored: 'never sent' } as any, { timeoutMs: 10, clock: () => 0 });
  expect([valid.response?.model, JSON.parse(requestBody).state]).toEqual([MODEL, { counterfactual_signal: true }]);

  const callerState: any = { counterfactual_signal: true, ignored: 'before admission' }; let retryBody = ''; let reservations = 0;
  const snapshotResult = await postWithRetries((async (_url: string, init: RequestInit) => { retryBody = String(init.body); return response(load().mocks.responses.c01); }) as any, callerState, {
    timeoutMs: 10, maxAttempts: 1, deadlineMs: 100, clock: () => 0, sleep: async () => {}, beforeAttempt: () => { reservations++; callerState.relative_delay = 'bogus'; callerState.ignored = 'after admission'; },
  });
  expect([snapshotResult.attempts, snapshotResult.reservationAttempts, reservations, JSON.parse(retryBody).state]).toEqual([1, 1, 1, { counterfactual_signal: true }]);

  let changingGetterReads = 0; let changingGetterReservations = 0; const retryBodies: string[] = [];
  const changingGetterState: Record<string, unknown> = {};
  Object.defineProperty(changingGetterState, 'order_sent', {
    configurable: true,
    enumerable: true,
    get: () => { changingGetterReads++; return changingGetterReads === 1 ? true : 'synthetic_untrusted_text'; },
  });
  const changingGetterResult = await postWithRetries((async (_url: string, init: RequestInit) => {
    retryBodies.push(String(init.body));
    return retryBodies.length === 1 ? response({}, 429, ENDPOINT, '0') : response(load().mocks.responses.c01);
  }) as any, changingGetterState, {
    timeoutMs: 10, maxAttempts: 2, deadlineMs: 100, clock: () => 0, sleep: async () => {}, beforeAttempt: () => {
      changingGetterReservations++; delete changingGetterState.order_sent;
      changingGetterState.order_sent = 'hook_mutated_untrusted_text'; changingGetterState.injected = 'never sent';
    },
  });
  expect([changingGetterResult.attempts, changingGetterReservations, changingGetterReads]).toEqual([2, 2, 1]);
  expect(retryBodies.map((body) => JSON.parse(body).state)).toEqual([{ order_sent: true }, { order_sent: true }]);

  const originalSetTimeout = globalThis.setTimeout; const originalClearTimeout = globalThis.clearTimeout; const outstanding = new Set<unknown>();
  (globalThis as any).setTimeout = ((handler: any, milliseconds: number, ...args: any[]) => { const timer = originalSetTimeout(handler, milliseconds, ...args); outstanding.add(timer); return timer; }) as typeof setTimeout;
  (globalThis as any).clearTimeout = ((timer: unknown) => { outstanding.delete(timer); return originalClearTimeout(timer as any); }) as typeof clearTimeout;
  try {
    const boundary = await postOnce((async () => response(load().mocks.responses.c01)) as any, {}, { timeoutMs: MAX_NATIVE_TIMER_DELAY_MS, clock: () => 0 });
    expect([boundary.response?.model, outstanding.size]).toEqual([MODEL, 0]);
  } finally {
    globalThis.setTimeout = originalSetTimeout; globalThis.clearTimeout = originalClearTimeout;
  }

  let cancelled = false;
  const rejected = await postOnce((async () => ({ status: 401, url: ENDPOINT, headers: new Headers(), body: new ReadableStream({ cancel() { cancelled = true; } }) })) as any, {}, { timeoutMs: 10, clock: () => 1 });
  expect([rejected.reason, cancelled]).toEqual(['http_401', true]);
  const hanging = await postOnce((() => new Promise(() => {})) as any, {}, { timeoutMs: 5, clock: Date.now });
  expect(hanging.reason).toBe('timeout_or_cancelled');
  const bodyTimeout = await postOnce((async () => ({ status: 200, url: ENDPOINT, headers: new Headers(), body: new ReadableStream<Uint8Array>({ start() {} }) })) as any, {}, { timeoutMs: 5, clock: Date.now });
  expect(bodyTimeout.reason).toBe('timeout_or_cancelled');
  const oversize = await postOnce((async () => ({ status: 200, url: ENDPOINT, headers: new Headers(), body: stream('1234') })) as any, {}, { timeoutMs: 10, maxResponseBytes: 3, clock: Date.now });
  expect(oversize.reason).toBe('response_too_large');
});

test('retry only retries overloads, distinguishes invalid/excessive Retry-After, uses wall clock, and stops on cancellation', async () => {
  expect(parseRetryAfter('Wed, 01 Jan 2025 00:00:01 GMT', Date.parse('Wed, 01 Jan 2025 00:00:00 GMT'))).toEqual({ kind: 'valid', milliseconds: 1000 });
  expect(parseRetryAfter('garbage', 0).kind).toBe('invalid');
  expect(parseRetryAfter('61', 0).kind).toBe('excessive');
  for (const status of [401, 422]) {
    let calls = 0;
    const result = await postWithRetries((async () => response({}, status)) as any, {}, { timeoutMs: 10, maxAttempts: 3, deadlineMs: 100, clock: () => 0, sleep: async () => { calls++; }, beforeAttempt: () => { calls++; } });
    expect([result.attempts, calls]).toEqual([1, 1]);
  }
  let calls = 0;
  const exhausted = await postWithRetries((async () => { calls++; return response({}, 529, ENDPOINT, '90'); }) as any, {}, { timeoutMs: 10, maxAttempts: 3, deadlineMs: 100, clock: () => 0, sleep: async () => {}, beforeAttempt: () => {} });
  expect(exhausted.attempts).toBe(1); expect(exhausted.result.reason).toBe('retry_after_excessive');
  const good = load().mocks.responses.c01;
  for (const status of [429, 529]) {
    let httpCalls = 0; let sleeps = 0;
    const result = await postWithRetries((async () => {
      httpCalls++;
      return httpCalls === 1 ? response({}, status, ENDPOINT, '0') : response(good);
    }) as any, {}, { timeoutMs: 10, maxAttempts: 2, deadlineMs: 100, clock: () => 0, sleep: async () => { sleeps++; }, beforeAttempt: () => {} });
    expect(result.attempts).toBe(2); expect(httpCalls).toBe(2); expect(sleeps).toBe(1); expect(result.result.response).toEqual(good);
  }
  let transmitted = 0;
  await expect(postWithRetries((async () => { transmitted++; return response(good); }) as any, {}, {
    timeoutMs: 10, maxAttempts: 2, deadlineMs: 100, clock: () => 0, sleep: async () => {}, beforeAttempt: () => { throw new Error('fsync_failed'); },
  })).rejects.toThrow('fsync_failed');
  expect(transmitted).toBe(0);
  const signal = new AbortController(); let cancelledCalls = 0;
  const retry = postWithRetries((async () => { cancelledCalls++; return response({}, 529, ENDPOINT, '1'); }) as any, {}, { timeoutMs: 10, maxAttempts: 3, deadlineMs: 10_000, clock: Date.now, sleep: () => new Promise(() => {}), beforeAttempt: () => {}, signal: signal.signal });
  signal.abort(); const cancelled = await retry;
  expect({ cancelledCalls, ...cancelled }).toMatchObject({ cancelledCalls: 0, result: { reason: 'timeout_or_cancelled' }, attempts: 0, reservationAttempts: 1, stopReason: 'timeout_or_cancelled', phase: 'post_reservation' });
});

test('retry accounting separates durable reservations, actual HTTP starts, deadline, and cancellation phases', async () => {
  const good = load().mocks.responses.c01;
  let now = 0; let calls = 0;
  const elapsedBeforePost = await postWithRetries((async () => { calls++; return response(good); }) as any, {}, {
    timeoutMs: 5_000, maxAttempts: 1, deadlineMs: 100, clock: () => now, sleep: async () => {}, beforeAttempt: () => { now = 1_000; },
  });
  expect(calls).toBe(0);
  expect(elapsedBeforePost).toMatchObject({ attempts: 0, reservationAttempts: 1, stopReason: 'deadline_exhausted', phase: 'post_reservation' });

  now = 0; let fractionalCalls = 0;
  const fractional = await postWithRetries((async () => { fractionalCalls++; return response(good); }) as any, {}, {
    timeoutMs: 1_000, maxAttempts: 1, deadlineMs: 1_000, clock: () => now, sleep: async () => {}, beforeAttempt: () => { now = .5; },
  });
  expect(fractionalCalls).toBe(1);
  expect(fractional).toMatchObject({ attempts: 1, reservationAttempts: 1, phase: 'attempt' });

  const preaborted = new AbortController(); preaborted.abort();
  const preabort = await postWithRetries((async () => response(good)) as any, {}, {
    timeoutMs: 100, maxAttempts: 1, deadlineMs: 1_000, clock: () => 0, sleep: async () => {}, beforeAttempt: () => { throw new Error('must_not_reserve'); }, signal: preaborted.signal,
  });
  expect(preabort).toMatchObject({ attempts: 0, reservationAttempts: 0, result: { reason: 'timeout_or_cancelled' }, phase: 'preflight' });

  const aborted = new AbortController(); calls = 0;
  const afterReservationAbort = await postWithRetries((async () => { calls++; return response(good); }) as any, {}, {
    timeoutMs: 100, maxAttempts: 1, deadlineMs: 1_000, clock: () => 0, sleep: async () => {}, beforeAttempt: () => { aborted.abort(); }, signal: aborted.signal,
  });
  expect(calls).toBe(0);
  expect(afterReservationAbort).toMatchObject({ attempts: 0, reservationAttempts: 1, result: { reason: 'timeout_or_cancelled' }, stopReason: 'timeout_or_cancelled', phase: 'post_reservation' });

  now = 0; calls = 0; const duringSleep = new AbortController();
  const after429 = await postWithRetries((async () => { calls++; now = 4; return response({}, 429, ENDPOINT, '0'); }) as any, {}, {
    timeoutMs: 100, maxAttempts: 2, deadlineMs: 1_000, clock: () => now, sleep: async () => { duringSleep.abort(); }, beforeAttempt: () => {}, signal: duringSleep.signal,
  });
  expect(calls).toBe(1);
  expect(after429).toMatchObject({ attempts: 1, reservationAttempts: 1, result: { reason: 'http_429', status: 429, latencyMs: 4 }, lastAttempt: { reason: 'http_429', status: 429, latencyMs: 4 }, stopReason: 'timeout_or_cancelled', phase: 'retry_sleep', elapsedMs: 4 });
});

test('retry sleep failure is distinct from cancellation and preserves the completed overload response', async () => {
  const failedSleep = await postWithRetries((async () => response({}, 429, ENDPOINT, '0')) as any, {}, {
    timeoutMs: 100, maxAttempts: 2, deadlineMs: 1_000, clock: () => 0, sleep: async () => { throw new Error('synthetic_sleep_failure'); }, beforeAttempt: () => {},
  });
  expect(failedSleep).toMatchObject({ attempts: 1, reservationAttempts: 1, result: { reason: 'http_429', status: 429, latencyMs: 0 }, lastAttempt: { reason: 'http_429', status: 429, latencyMs: 0 }, stopReason: 'retry_sleep_failed', phase: 'retry_sleep' });

  const syncFailure = await postWithRetries((async () => response({}, 429, ENDPOINT, '0')) as any, {}, {
    timeoutMs: 100, maxAttempts: 2, deadlineMs: 1_000, clock: () => 0, sleep: (() => { throw new Error('synthetic_sync_sleep_failure'); }) as any, beforeAttempt: () => {},
  });
  expect(syncFailure.stopReason).toBe('retry_sleep_failed');
});

test('post parsing labels invalid payloads without retrying them and keeps timeout/cancellation distinct', async () => {
  const good = load().mocks.responses.c01;
  const invalidProbability = structuredClone(good) as any;
  invalidProbability.answers.boundary.probabilities.unknown = .5;
  const badPayloads: [unknown, string][] = [
    ['not-json', 'invalid_json'],
    [{ ...good, model: 'other-model' }, 'response_model_invalid'],
    [invalidProbability, 'response_schema_invalid'],
  ];
  for (const [body, reason] of badPayloads) {
    const once = await postOnce((async () => response(body)) as any, {}, { timeoutMs: 20, clock: Date.now });
    expect(once.reason).toBe(reason);
    let calls = 0;
    const retried = await postWithRetries((async () => { calls++; return response(body); }) as any, {}, {
      timeoutMs: 20, maxAttempts: 3, deadlineMs: 100, clock: Date.now, sleep: async () => {}, beforeAttempt: () => {},
    });
    expect(retried.attempts).toBe(1); expect(calls).toBe(1); expect(retried.result.reason).toBe(reason);
  }
  const bodyTimeout = await postOnce((async () => ({ status: 200, url: ENDPOINT, headers: new Headers(), body: new ReadableStream<Uint8Array>({ start() {} }) })) as any, {}, { timeoutMs: 5, clock: Date.now });
  expect(bodyTimeout.reason).toBe('timeout_or_cancelled');
  const controller = new AbortController();
  const aborted = postOnce((async () => ({ status: 200, url: ENDPOINT, headers: new Headers(), body: new ReadableStream<Uint8Array>({ start() {} }) })) as any, {}, { timeoutMs: 100, clock: Date.now, signal: controller.signal });
  controller.abort();
  expect((await aborted).reason).toBe('timeout_or_cancelled');
});

test('postOnce reports invalid duration-clock samples as unavailable without discarding responses', async () => {
  const good = load().mocks.responses.c01;
  let now = 1_000;
  const backwardStatus = await postOnce((async () => { now = 900; return response({}, 500); }) as any, {}, { timeoutMs: 20, clock: () => now });
  expect(backwardStatus).toMatchObject({ reason: 'http_500', status: 500, latencyMs: null });

  now = 1_000;
  const backwardSuccess = await postOnce((async () => { now = 900; return response(good); }) as any, {}, { timeoutMs: 20, clock: () => now });
  expect(backwardSuccess).toMatchObject({ response: good, latencyMs: null });

  now = 1_000;
  const zero = await postOnce((async () => response({}, 500)) as any, {}, { timeoutMs: 20, clock: () => now });
  expect(zero.latencyMs).toBe(0);
  const positive = await postOnce((async () => { now = 1_025; return response({}, 500); }) as any, {}, { timeoutMs: 20, clock: () => now });
  expect(positive.latencyMs).toBe(25);

  now = 1_000;
  const nonfinite = await postOnce((async () => { now = Infinity; return response({}, 500); }) as any, {}, { timeoutMs: 20, clock: () => now });
  expect(nonfinite).toMatchObject({ reason: 'http_500', status: 500, latencyMs: null });
});

test('retry admission fails closed on invalid or regressing operation clocks without replacing completed responses', async () => {
  let now = 10_000; let hooks = 0; let requests = 0;
  const backwardAfter429 = await postWithRetries((async () => { requests++; now = 0; return response({}, 429, ENDPOINT, '0'); }) as any, {}, {
    timeoutMs: 100, maxAttempts: 3, deadlineMs: 5_000, clock: () => now, sleep: async () => {}, beforeAttempt: () => { hooks++; },
  });
  expect({ hooks, requests, ...backwardAfter429 }).toMatchObject({
    hooks: 1, requests: 1, attempts: 1, reservationAttempts: 1,
    result: { reason: 'http_429', status: 429, latencyMs: null }, lastAttempt: { reason: 'http_429', status: 429, latencyMs: null },
    stopReason: 'invalid_clock', elapsedMs: null, phase: 'attempt',
  });

  now = 0; hooks = 0; requests = 0;
  const invalidAfterReservation = await postWithRetries((async () => { requests++; return response(load().mocks.responses.c01); }) as any, {}, {
    timeoutMs: 100, maxAttempts: 1, deadlineMs: 1_000, clock: () => now, sleep: async () => {}, beforeAttempt: () => { hooks++; now = -1; },
  });
  expect({ hooks, requests, ...invalidAfterReservation }).toMatchObject({
    hooks: 1, requests: 0, attempts: 0, reservationAttempts: 1,
    result: { reason: 'invalid_clock', latencyMs: null }, stopReason: 'invalid_clock', elapsedMs: null, phase: 'post_reservation',
  });

  hooks = 0; requests = 0;
  const invalidInitially = await postWithRetries((async () => { requests++; return response(load().mocks.responses.c01); }) as any, {}, {
    timeoutMs: 100, maxAttempts: 1, deadlineMs: 1_000, clock: () => Infinity, sleep: async () => {}, beforeAttempt: () => { hooks++; },
  });
  expect({ hooks, requests, ...invalidInitially }).toMatchObject({
    hooks: 0, requests: 0, attempts: 0, reservationAttempts: 0,
    result: { reason: 'invalid_clock', latencyMs: null }, stopReason: 'invalid_clock', elapsedMs: null, phase: 'preflight',
  });

  const samples = [100, 100, 110, 105, 105]; hooks = 0; requests = 0;
  const regressing = await postWithRetries((async () => { requests++; return response({}, 429, ENDPOINT, '0'); }) as any, {}, {
    timeoutMs: 100, maxAttempts: 2, deadlineMs: 1_000, clock: () => samples.shift() ?? 105, sleep: async () => {}, beforeAttempt: () => { hooks++; },
  });
  expect({ hooks, requests, ...regressing }).toMatchObject({
    hooks: 1, requests: 1, attempts: 1, reservationAttempts: 1,
    result: { reason: 'http_429', status: 429, latencyMs: 0 }, stopReason: 'invalid_clock', elapsedMs: null, phase: 'attempt',
  });
});

test('post body failures are sanitized and rejected-response cleanup cannot outlive timeout', async () => {
  const missing = await postOnce((async () => ({ status: 200, url: ENDPOINT, headers: new Headers(), body: null })) as any, {}, { timeoutMs: 20, clock: Date.now });
  expect(missing.reason).toBe('missing_body');
  const failed = await postOnce((async () => ({ status: 200, url: ENDPOINT, headers: new Headers(), body: new ReadableStream<Uint8Array>({ start(controller) { controller.error(new Error('private body detail')); } }) })) as any, {}, { timeoutMs: 20, clock: Date.now });
  expect(failed.reason).toBe('body_read_failed');
  const bounded = await Promise.race([
    postOnce((async () => ({ status: 429, url: ENDPOINT, headers: new Headers(), body: new ReadableStream<Uint8Array>({ cancel: () => new Promise<void>(() => {}) }) })) as any, {}, { timeoutMs: 10, clock: Date.now }),
    new Promise<never>((_, reject) => setTimeout(() => reject(new Error('cleanup_unbounded')), 80)),
  ]);
  expect(bounded).toMatchObject({ reason: 'http_429', status: 429 });
});

test('receipt latency rejects invalid supplied values while preserving observed and synthetic zero', () => {
  const data = load(); const cases = validateDataset(data, hashes()); const reservation = reservationRecord(header(data), cases[0]!, 'latency');
  const unavailable = { disposition: 'unavailable' as const, reason: 'transport_unavailable' };
  for (const value of [-50, NaN, Infinity, null]) expect(() => receiptRecord(reservation, unavailable, undefined, value as any, true)).toThrow('latency_invalid');
  expect(receiptRecord(reservation, unavailable, undefined, 0, true)).toMatchObject({ latency_ms: 0, latency_observed: true });
  expect(receiptRecord(reservation, unavailable, undefined, .9, false)).toMatchObject({ latency_ms: 0, latency_observed: false });
});

test('receipt reasons are validated before serialization and retain the unavailable fallback', () => {
  const data = load(); const cases = validateDataset(data, hashes()); const reservation = reservationRecord(header(data), cases[0]!, 'reason');
  for (const reason of ['', ' ', 'HTTP 429', 'bad-reason', 'bad\nreason']) {
    expect(() => receiptRecord(reservation, { disposition: 'unavailable', reason }, undefined, 0)).toThrow('receipt_reason_invalid');
  }
  expect(receiptRecord(reservation, { disposition: 'unavailable' }, undefined, 0).outcome).toEqual({ disposition: 'unavailable', reason: 'unavailable' });
  expect(receiptRecord(reservation, { disposition: 'unavailable', reason: 'http_429' }, undefined, 0).outcome).toEqual({ disposition: 'unavailable', reason: 'http_429' });
  const valid = validateResponse(data.mocks.responses.c01);
  expect(receiptRecord(reservation, { ...disposition(valid, .7), reason: 'model_unknown' }, valid, 0).outcome).toMatchObject({ reason: 'model_unknown' });
  expect(() => receiptRecord(reservation, { disposition: 'unavailable', reason: 'transport_unavailable' }, valid, 0)).toThrow('receipt_prediction_response_mismatch');
  expect(() => receiptRecord(reservation, disposition(valid, .7), undefined, 0)).toThrow('receipt_prediction_response_mismatch');
  const unavailable = receiptRecord(reservation, { disposition: 'unavailable', reason: 'transport_unavailable' }, undefined, 0);
  const classified = receiptRecord(reservation, disposition(valid, .7), valid, 0);
  expect(unavailable).toMatchObject({ model_returned: null, usage: null });
  expect(classified).toMatchObject({ model_returned: MODEL, usage: valid.usage });
});

test('replay rejects re-hashed semantic corruption and preserves orphan reservations in totals', () => {
  const data = load(); const cases = validateDataset(data, hashes()); const h = header(data);
  const reserve = seal(reservationRecord(h, cases[0]!, 'a1'), 1);
  expect(replayJournal(`${JSON.stringify(reserve)}\n`, h, cases).orphanAttempts).toEqual(new Set(['a1']));
  const receipt = seal(receiptRecord(reserve, disposition(validateResponse(data.mocks.responses.c01), .7), validateResponse(data.mocks.responses.c01), 1), 2, reserve.hash);
  expect(replayJournal(`${JSON.stringify(reserve)}\n${JSON.stringify(receipt)}\n`, h, cases).completed.size).toBe(1);
  // Positive simulated estimates with zero observed provider cost remain honest dry-run receipts.
  expect(receipt.estimated_cost_micro_usd).toBeGreaterThan(0);
  expect(receipt.observed_provider_cost_micro_usd).toBe(0);
  const forgedObserved = structuredClone(receipt); forgedObserved.observed_provider_cost_micro_usd = forgedObserved.estimated_cost_micro_usd; forgedObserved.hash = journalHash(forgedObserved);
  expect(() => replayJournal(`${JSON.stringify(reserve)}\n${JSON.stringify(forgedObserved)}\n`, h, cases)).toThrow('observed_cost_unverified');
  const unverifiedLive = { ...h, mode: 'live' as const };
  expect(() => replayJournal(`${JSON.stringify(reserve)}\n${JSON.stringify(forgedObserved)}\n`, unverifiedLive, cases)).toThrow('observed_cost_unverified');
  const verifiedLive = { ...unverifiedLive, pricing: { ...h.pricing, billing_contract_verified: true } };
  expect(replayJournal(`${JSON.stringify(reserve)}\n${JSON.stringify(forgedObserved)}\n`, verifiedLive, cases).observedProviderCostMicroUsd).toBe(forgedObserved.observed_provider_cost_micro_usd);
  expect(() => replayJournal(`${JSON.stringify(reserve)}\n${JSON.stringify(forgedObserved)}\n`)).toThrow('observed_cost_unverified');
  const pendingAgain = seal(reservationRecord(h, cases[0]!, 'a2'), 2, reserve.hash);
  const terminalAfterTwo = seal(receiptRecord(reserve, disposition(validateResponse(data.mocks.responses.c01), .7), validateResponse(data.mocks.responses.c01), 1), 3, pendingAgain.hash);
  expect(replayJournal(`${JSON.stringify(reserve)}\n${JSON.stringify(pendingAgain)}\n${JSON.stringify(terminalAfterTwo)}\n`).requests).toBe(2);
  const afterTerminal = seal(reservationRecord(h, cases[0]!, 'a3'), 3, receipt.hash);
  expect(() => replayJournal(`${JSON.stringify(reserve)}\n${JSON.stringify(receipt)}\n${JSON.stringify(afterTerminal)}\n`)).toThrow('reservation_after_case_completion');
  const invalid = structuredClone(receipt); invalid.outcome.disposition = 'abstain'; invalid.hash = journalHash(invalid);
  expect(() => replayJournal(`${JSON.stringify(reserve)}\n${JSON.stringify(invalid)}\n`, h, cases)).toThrow('ledger_semantics_invalid');
  const over = structuredClone(receipt); over.usage.input_tokens = RESERVED_INPUT_TOKENS + 1; over.estimated_cost_micro_usd = Math.ceil(over.usage.input_tokens * 42 / 1000); over.hash = journalHash(over);
  expect(() => replayJournal(`${JSON.stringify(reserve)}\n${JSON.stringify(over)}\n`, h, cases)).toThrow('receipt_usage_exceeds_reservation');
  const duplicate = seal(receiptRecord(reserve, disposition(validateResponse(data.mocks.responses.c01), .7), validateResponse(data.mocks.responses.c01), 1), 3, receipt.hash);
  expect(() => replayJournal(`${JSON.stringify(reserve)}\n${JSON.stringify(receipt)}\n${JSON.stringify(duplicate)}\n`, h, cases)).toThrow('duplicate_case_completion');
  const unattached = seal({ ...receipt, attempt_id: 'missing' }, 1);
  expect(() => replayJournal(`${JSON.stringify(unattached)}\n`, h, cases)).toThrow('receipt_without_matching_reservation');
  const overBudget = { ...h, limits: { ...h.limits, max_requests: 0 } } as any;
  expect(() => replayJournal(`${JSON.stringify(reserve)}\n`, overBudget, cases)).toThrow('ledger_totals_exceed_header_limits');
});

test('metrics separate raw-choice calibration from threshold-policy outcomes', () => {
  const p = { no_counterfactual_signal: .5, signal_not_emitted: .5, expected_gate_block: 0, order_not_sent: 0, broker_not_filled: 0, fill_not_reconciled: 0, fidelity_failed: 0, unknown: 0 } as const;
  const result = metrics([
    row('no_counterfactual_signal', 'no_counterfactual_signal', 'classified', { probabilities: p, confidence: .5 }),
    row('fidelity_failed', 'fidelity_failed', 'abstain', { probabilities: p, confidence: .5 }),
    row('signal_not_emitted', undefined, 'unavailable'),
  ]);
  expect(result.top1).toEqual({ denominator: 3, correct: 1, accuracy: 1 / 3 });
  expect(result.topk).toEqual({ k: 3, denominator: 3, correct: 1, accuracy: 1 / 3 });
  expect(result.critical_paired_misses).toEqual({ denominator: 1, misses: 1 });
  expect(result.distributions.brier).toBe(1);
  expect(result.distributions.calibration[5]).toMatchObject({ count: 2, accuracy: 1, operational_accuracy: .5, confidence: .5 });
  expect(result.recall.broker_not_filled).toBeNull();

  const abstainedCorrect = metrics([row('order_not_sent', 'order_not_sent', 'abstain', { confidence: .4 })]);
  expect(abstainedCorrect.top1).toEqual({ denominator: 1, correct: 0, accuracy: 0 });
  expect(abstainedCorrect.topk).toEqual({ k: 3, denominator: 1, correct: 0, accuracy: 0 });
  expect(abstainedCorrect.coverage).toBe(0);
  expect(abstainedCorrect.distributions.calibration[4]).toMatchObject({ count: 1, accuracy: 1, operational_accuracy: 0, confidence: .4 });

  const abstainedWrong = metrics([row('order_not_sent', 'broker_not_filled', 'abstain', { confidence: .4 })]);
  expect(abstainedWrong.distributions.calibration[4]).toMatchObject({ count: 1, accuracy: 0, operational_accuracy: 0, confidence: .4 });

  // Baseline classification remains independent of the candidate threshold: the same
  // raw prediction calibrates identically but only the candidate abstention is a miss.
  const classifiedBaseline = metrics([row('order_not_sent', 'order_not_sent', 'classified', { confidence: .4 })]);
  expect(classifiedBaseline.distributions.calibration[4]).toMatchObject({ accuracy: 1, operational_accuracy: 1 });
  expect(classifiedBaseline.distributions.calibration[4].accuracy).toBe(abstainedCorrect.distributions.calibration[4].accuracy);
  expect(classifiedBaseline.end_to_end_accuracy).toBe(1);
  expect(abstainedCorrect.end_to_end_accuracy).toBe(0);
});

test('metrics rank top-3 independently from top-1, preserve operational misses, and disclose missing distributions', () => {
  const ranked = (entries: [string, number][]) => Object.fromEntries(BOUNDARIES.map((boundary) => [boundary, entries.find(([name]) => name === boundary)?.[1] ?? 0])) as Record<typeof BOUNDARIES[number], number>;
  const result = metrics([
    row('signal_not_emitted', 'no_counterfactual_signal', 'classified', { probabilities: ranked([['no_counterfactual_signal', .4], ['signal_not_emitted', .3], ['expected_gate_block', .2], ['order_not_sent', .1]]) }),
    row('expected_gate_block', 'no_counterfactual_signal', 'classified', { probabilities: ranked([['no_counterfactual_signal', .4], ['signal_not_emitted', .3], ['expected_gate_block', .2], ['order_not_sent', .1]]) }),
    row('order_not_sent', 'no_counterfactual_signal', 'classified', { probabilities: ranked([['no_counterfactual_signal', .4], ['signal_not_emitted', .3], ['expected_gate_block', .2], ['order_not_sent', .1]]) }),
    row('unknown', 'unknown', 'unknown', { probabilities: ranked([['no_counterfactual_signal', .4], ['unknown', .3], ['signal_not_emitted', .2], ['expected_gate_block', .1]]) }),
    row('signal_not_emitted', 'no_counterfactual_signal', 'abstain', { probabilities: ranked([['no_counterfactual_signal', .4], ['signal_not_emitted', .3], ['expected_gate_block', .2], ['order_not_sent', .1]]) }),
    row('broker_not_filled', undefined, 'unavailable'),
    row('fidelity_failed', 'fidelity_failed', 'classified'),
  ]);
  expect(result.top1).toEqual({ denominator: 7, correct: 2, accuracy: 2 / 7 });
  expect(result.topk).toEqual({ k: 3, denominator: 7, correct: 4, accuracy: 4 / 7 });
  expect(result.conditional.valid_distribution_top3).toEqual({ denominator: 5, correct: 4, accuracy: .8 });
  expect(result.distributions.missing).toBe(2);
});

test('metrics use committed categorical choices and exact tied top-k ranking', () => {
  const uniform = Object.fromEntries(BOUNDARIES.map((boundary) => [boundary, .125])) as Record<typeof BOUNDARIES[number], number>;
  const result = metrics([
    row('fidelity_failed', 'fidelity_failed', 'classified'),
    row('fidelity_failed', 'unknown', 'classified'),
    row('unknown', 'unknown', 'unknown', { probabilities: uniform }),
    row('fidelity_failed', 'unknown', 'unknown', { probabilities: uniform }),
  ]);
  // The committed categorical success has no invented distribution; the wrong one is unresolved.
  expect(result.topk).toEqual({ k: 3, denominator: 4, correct: 2, accuracy: .5 });
  expect(result.conditional.valid_distribution_top3).toEqual({ denominator: 2, correct: 1, accuracy: .5 });
  expect(result.distributions).toMatchObject({ valid: 2, missing: 2 });

  const categoricalCalibration = metrics([
    row('order_not_sent', 'order_not_sent', 'classified', { confidence: 0 }),
    row('order_not_sent', 'broker_not_filled', 'classified', { confidence: .95 }),
    row('order_not_sent', undefined, 'unavailable', { confidence: .5 }),
    row('order_not_sent', 'order_not_sent', 'classified'),
  ]);
  expect(categoricalCalibration.distributions).toMatchObject({ valid: 0, missing: 4, brier: null, confidence_calibration_denominator: 2, missing_confidence: 1, unscorable_confidence: 1 });
  expect(categoricalCalibration.distributions.calibration[0]).toMatchObject({ count: 1, accuracy: 1, confidence: 0 });
  expect(categoricalCalibration.distributions.calibration[9]).toMatchObject({ count: 1, accuracy: 0, confidence: .95 });
});

test('metrics retain distributions for Brier but exclude omitted confidence from calibration', () => {
  const data = load(); const cases = validateDataset(data, hashes()); const h = header(data);
  const probabilityFor = (choice: typeof BOUNDARIES[number]) => Object.fromEntries(BOUNDARIES.map((boundary) => [boundary, boundary === choice ? 1 : 0])) as Record<typeof BOUNDARIES[number], number>;
  const receipts = cases.slice(0, 3).map((item, index) => ({
    case_ref: item.ref,
    input_state_hash: sha256(canonical(projectObservation(item.evidence))),
    raw_choice: item.label.boundary,
    probabilities: probabilityFor(item.label.boundary),
    ...(index === 0 ? { confidence: 0 } : index === 1 ? { confidence: .8 } : {}),
  }));
  const baseline = ingestBaseline({ version: 1, model: 'frontier-2026-01', prompt_hash: sha256('independent prompt'), receipts }, h, cases);
  const result = metrics(baselineMetricRows(baseline.receipts, cases));
  expect(result.distributions.brier).toBe(0);
  expect(result.distributions.valid).toBe(3);
  expect(result.distributions.confidence_calibration_denominator).toBe(2);
  expect(result.distributions.missing_confidence).toBe(1);
  expect(result.distributions.calibration[0]).toMatchObject({ count: 1, confidence: 0 });
  expect(result.distributions.calibration[8]).toMatchObject({ count: 1, confidence: .8 });
  const mixed = metrics([...baselineMetricRows(baseline.receipts, cases), row('order_not_sent', 'order_not_sent', 'classified', { confidence: .6 })]);
  expect(mixed.distributions).toMatchObject({ valid: 3, missing: 1, brier: 0, confidence_calibration_denominator: 3, missing_confidence: 1, unscorable_confidence: 0 });
  expect(mixed.distributions.calibration[6]).toMatchObject({ count: 1, accuracy: 1, confidence: .6 });
});

test('metrics sum retries per row and never label case latency as attempt latency', () => {
  const result = metrics([
    row('no_counterfactual_signal', 'no_counterfactual_signal', 'classified', { attempts: 3, latencyObserved: true, latencyMs: 100 }),
    row('signal_not_emitted', undefined, 'unavailable', { attempts: 0 }),
  ]);
  expect(result.retries).toMatchObject({ attempts: 3, retries: 2 });
  expect(metrics([row('no_counterfactual_signal', 'no_counterfactual_signal', 'classified', { attempts: 1 }), row('signal_not_emitted', 'signal_not_emitted', 'classified', { attempts: 1 })]).retries.retries).toBe(0);
  expect(metrics([row('no_counterfactual_signal', undefined, 'unavailable', { attempts: 0 })]).retries.retries).toBe(0);
  expect(result.latency_ms).toMatchObject({ case_denominator: 1, case_p50: 100, attempt_status: 'unavailable_no_per_attempt_samples', attempt_denominator: 0, attempt_p50: null, attempt_p95: null });
});

test('baseline prompt provenance is independent but case-state matching is exact', () => {
  const data = load(); const cases = validateDataset(data, hashes()); const h = header(data);
  const receipts = cases.map((item) => ({ case_ref: item.ref, input_state_hash: sha256(canonical(projectObservation(item.evidence))), raw_choice: item.label.boundary }));
  const baseline = { version: 1 as const, model: 'frontier-2026-01', prompt_hash: sha256('independent frontier reviewer prompt'), receipts };
  expect(baseline.prompt_hash).not.toBe(h.question_hash);
  expect(ingestBaseline(baseline, h, cases).status).toBe('MATCHED');
  const pinned = { ...h, baseline: { file_hash: sha256('baseline bytes'), model: baseline.model, prompt_hash: baseline.prompt_hash } };
  expect(ingestBaseline(baseline, pinned, cases).status).toBe('MATCHED');
  expect(() => ingestBaseline({ ...baseline, model: 'frontier-2026-02' }, pinned, cases)).toThrow('baseline_provenance_mismatch');
  expect(() => ingestBaseline({ ...baseline, prompt_hash: sha256('different prompt') }, pinned, cases)).toThrow('baseline_provenance_mismatch');
  expect(ingestBaseline(baseline, h, cases).provenance).toEqual({ model: 'frontier-2026-01', prompt_hash: baseline.prompt_hash });
  expect(() => ingestBaseline({ ...baseline, prompt_hash: 'invalid' }, h, cases)).toThrow('baseline_shape_invalid');
  expect(() => ingestBaseline({ ...baseline, model: '   ' }, h, cases)).toThrow('baseline_shape_invalid');
  expect(() => ingestBaseline({ ...baseline, receipts: [{ ...receipts[0], input_state_hash: sha256('wrong-state') }] }, h, cases)).toThrow('baseline_unmatched_input');
  const probabilities = { ...load().mocks.responses.c01.answers.boundary.probabilities, unknown: Infinity };
  expect(() => ingestBaseline({ ...baseline, receipts: [{ ...receipts[0], probabilities }] }, h, cases)).toThrow('baseline_unmatched_input');
});

test('CLI binds independent baseline file, model, and prompt hashes in its immutable header', () => {
  const root = mkdtempSync(join(tmpdir(), 'jev-shadow-baseline-')); const out = join(root, 'out'); const baselinePath = join(root, 'baseline.json');
  try {
    const data = load(); const cases = validateDataset(data, hashes());
    const baseline = { version: 1, model: 'frontier-2026-01', prompt_hash: sha256('a distinct reviewer prompt'), receipts: cases.map((item) => ({ case_ref: item.ref, input_state_hash: sha256(canonical(projectObservation(item.evidence))), raw_choice: item.label.boundary })) };
    const bytes = JSON.stringify(baseline);
    writeFileSync(baselinePath, bytes);
    const result = Bun.spawnSync(['bun', join(ROOT, 'scripts/jev_fidelity_shadow.ts'), '--dataset', fixture, '--out', out, '--baseline', baselinePath], { cwd: ROOT });
    expect(result.exitCode).toBe(0);
    expect(JSON.parse(readFileSync(join(out, 'campaign-header.json'), 'utf8')).baseline).toEqual({ file_hash: sha256(bytes), model: baseline.model, prompt_hash: baseline.prompt_hash });
    const journal = readFileSync(join(out, 'campaign.journal.jsonl'), 'utf8');
    // Same parsed provenance but different source bytes cannot replace a pinned baseline on resume.
    writeFileSync(baselinePath, `${bytes}\n`);
    const resumed = Bun.spawnSync(['bun', join(ROOT, 'scripts/jev_fidelity_shadow.ts'), '--dataset', fixture, '--out', out, '--baseline', baselinePath], { cwd: ROOT });
    expect(resumed.exitCode).not.toBe(0); expect(resumed.stderr.toString()).toContain('campaign_header_mismatch');
    expect(readFileSync(join(out, 'campaign.journal.jsonl'), 'utf8')).toBe(journal);
  } finally { rmSync(root, { recursive: true, force: true }); }
});

test('comparison pairs critical cases by IDs so disjoint errors cannot cancel, bootstrap accepts reordered refs', () => {
  const candidate = [row('fidelity_failed', 'unknown', 'classified', { ref: 'A', group: 'g1' }), row('broker_not_filled', 'unknown', 'classified', { ref: 'B', group: 'g2' })];
  const baseline = [row('broker_not_filled', 'unknown', 'classified', { ref: 'B', group: 'g2' }), row('fidelity_failed', 'fidelity_failed', 'classified', { ref: 'A', group: 'g1' })];
  expect(comparison(candidate, baseline).critical_additional_misses).toBe(1);
  expect(groupedPairedBootstrap(candidate, baseline).status).toBe('available');
  expect(groupedPairedBootstrap([candidate[0]!], [baseline[1]!]).status).toBe('unavailable_insufficient_groups');
  for (const mutate of [
    (item: any) => { item.actual = 'unknown'; },
    (item: any) => { item.group = 'other-group'; },
    (item: any) => { item.critical = false; },
    (item: any) => { item.split = 'holdout'; },
  ]) {
    const inconsistent = structuredClone(baseline); mutate(inconsistent[1]);
    expect(comparison(candidate, inconsistent)).toEqual({ status: 'BLOCKED_MISSING_OR_UNEQUAL_INFORMATION' });
  }
});

test('CLI parses positive fixed-point USD caps exactly without floating-point rounding', () => {
  const root = mkdtempSync(join(tmpdir(), 'jev-shadow-decimal-'));
  const run = (out: string, cap: string) => Bun.spawnSync(['bun', join(ROOT, 'scripts/jev_fidelity_shadow.ts'), '--dataset', fixture, '--out', out, '--max-cost-usd', cap], { cwd: ROOT });
  try {
    const exact = join(root, 'exact'); expect(run(exact, '.002688').exitCode).not.toBe(0);
    expect(JSON.parse(readFileSync(join(exact, 'campaign-header.json'), 'utf8')).limits.max_cost_micro_usd).toBe(2688);
    const million = join(root, 'million'); expect(run(million, '1.000001').exitCode).toBe(0);
    expect(JSON.parse(readFileSync(join(million, 'campaign-header.json'), 'utf8')).limits.max_cost_micro_usd).toBe(1_000_001);
    const tiny = join(root, 'tiny'); expect(run(tiny, '0.000123').exitCode).not.toBe(0);
    expect(JSON.parse(readFileSync(join(tiny, 'campaign-header.json'), 'utf8')).limits.max_cost_micro_usd).toBe(123);
    for (const cap of ['1.0000001', '1e-6', '0', '-1', '9007199254.740992']) {
      const out = join(root, `invalid-${cap.replace(/[^a-z0-9]/gi, '_')}`);
      expect(run(out, cap).exitCode).not.toBe(0); expect(existsSync(out)).toBe(false);
    }
  } finally { rmSync(root, { recursive: true, force: true }); }
});

test('CLI rejects unsafe dataset leaves before reading any dataset evidence', () => {
  const root = mkdtempSync(join(tmpdir(), 'jev-shadow-path-')); const run = (args: string[]) => Bun.spawnSync(['bun', join(ROOT, 'scripts/jev_fidelity_shadow.ts'), ...args], { cwd: ROOT });
  const sourceBytes = Object.fromEntries(['manifest.json', ...files].map((leaf) => [leaf, readFileSync(join(fixture, leaf), 'utf8')]));
  const readSpy = join(root, 'dataset-read-spy.ts');
  const runWithReadSpy = (args: string[], dataset: string) => {
    const protectedLeaves = ['manifest.json', ...files].map((leaf) => resolve(dataset, leaf));
    writeFileSync(readSpy, `
import { createRequire, syncBuiltinESMExports } from 'node:module';
const require = createRequire(import.meta.url); const fs = require('node:fs');
const protectedLeaves = new Set(${JSON.stringify(protectedLeaves)});
const original = fs.readFileSync.bind(fs);
fs.readFileSync = (path: unknown, ...rest: unknown[]) => {
  if (protectedLeaves.has(String(path))) throw new Error('forbidden_dataset_read');
  return original(path, ...rest);
};
syncBuiltinESMExports();
`);
    return Bun.spawnSync(['bun', '--preload', readSpy, join(ROOT, 'scripts/jev_fidelity_shadow.ts'), ...args], { cwd: ROOT });
  };
  try {
    const sentinel = join(root, 'sentinel'); mkdirSync(sentinel); writeFileSync(join(sentinel, 'keep'), 'unchanged');
    expect(run(['--dataset', fixture, '--out', sentinel]).exitCode).not.toBe(0); expect(readFileSync(join(sentinel, 'keep'), 'utf8')).toBe('unchanged');
    expect(run(['--dataset', fixture, '--out', fixture]).exitCode).not.toBe(0);
    const linked = join(root, 'linked'); symlinkSync(root, linked); expect(run(['--dataset', fixture, '--out', join(linked, 'out')]).exitCode).not.toBe(0);

    // The spy protects every leaf in each invalid copy. A validation order that reads
    // manifest/evidence before lstat rejection fails with forbidden_dataset_read.
    const safeTarget = join(root, 'safe-sentinel.json'); writeFileSync(safeTarget, '{"must_not_be_read":true}');
    for (const leaf of ['manifest.json', ...files]) {
      const dataset = join(root, `symlink-${leaf}`); cpSync(fixture, dataset, { recursive: true });
      rmSync(join(dataset, leaf)); symlinkSync(safeTarget, join(dataset, leaf));
      const out = join(root, `out-${leaf}`);
      const result = runWithReadSpy(['--dataset', dataset, '--out', out], dataset);
      expect(result.exitCode).not.toBe(0); expect(result.stderr.toString()).toContain(`symlink_path_rejected:${leaf}`); expect(result.stderr.toString()).not.toContain('forbidden_dataset_read'); expect(existsSync(out)).toBe(false);
      if (leaf === 'manifest.json') {
        const explicitOut = join(root, 'out-explicit-manifest');
        const explicit = runWithReadSpy(['--dataset', join(dataset, leaf), '--out', explicitOut], dataset);
        expect(explicit.exitCode).not.toBe(0); expect(explicit.stderr.toString()).toContain('symlink_path_rejected:manifest.json'); expect(explicit.stderr.toString()).not.toContain('forbidden_dataset_read'); expect(existsSync(explicitOut)).toBe(false);
      }
    }
    const dangling = join(root, 'dangling-dataset'); cpSync(fixture, dangling, { recursive: true });
    rmSync(join(dangling, 'mock-responses.json')); symlinkSync(join(root, 'missing-target'), join(dangling, 'mock-responses.json'));
    const danglingOut = join(root, 'out-dangling'); const danglingResult = runWithReadSpy(['--dataset', dangling, '--out', danglingOut], dangling);
    expect(danglingResult.exitCode).not.toBe(0); expect(danglingResult.stderr.toString()).toContain('symlink_path_rejected:mock-responses.json'); expect(danglingResult.stderr.toString()).not.toContain('forbidden_dataset_read'); expect(existsSync(danglingOut)).toBe(false);
    const nonregular = join(root, 'nonregular-dataset'); cpSync(fixture, nonregular, { recursive: true });
    rmSync(join(nonregular, 'evidence.json')); mkdirSync(join(nonregular, 'evidence.json'));
    const nonregularOut = join(root, 'out-nonregular'); const nonregularResult = runWithReadSpy(['--dataset', nonregular, '--out', nonregularOut], nonregular);
    expect(nonregularResult.exitCode).not.toBe(0); expect(nonregularResult.stderr.toString()).toContain('dataset_input_not_regular:evidence.json'); expect(nonregularResult.stderr.toString()).not.toContain('forbidden_dataset_read'); expect(existsSync(nonregularOut)).toBe(false);
    for (const [leaf, bytes] of Object.entries(sourceBytes)) expect(readFileSync(join(fixture, leaf), 'utf8')).toBe(bytes);
  } finally { rmSync(root, { recursive: true, force: true }); }
});

test('CLI containment rejects only true parent segments, not literal dot-dot names', () => {
  const root = mkdtempSync(join(tmpdir(), 'jev-shadow-dotdot-'));
  const run = (args: string[]) => Bun.spawnSync(['bun', join(ROOT, 'scripts/jev_fidelity_shadow.ts'), ...args], { cwd: ROOT });
  try {
    const dataset = join(root, 'dataset'); cpSync(fixture, dataset, { recursive: true });
    const sourceBytes = Object.fromEntries(['manifest.json', ...files].map((file) => [file, readFileSync(join(dataset, file), 'utf8')]));
    for (const path of [join(dataset, '..out'), join(dataset, 'sub', '..out')]) {
      expect(run(['--dataset', dataset, '--out', path]).exitCode).not.toBe(0);
      expect(existsSync(path)).toBe(false);
    }
    const sibling = join(root, 'ordinary-sibling');
    expect(run(['--dataset', dataset, '--out', sibling]).exitCode).toBe(0);
    expect(existsSync(join(sibling, 'campaign-header.json'))).toBe(true);

    const baselineOutput = join(root, 'baseline-output'); mkdirSync(baselineOutput);
    const baselineInsideOutput = join(baselineOutput, '..base.json'); writeFileSync(baselineInsideOutput, '{}');
    expect(run(['--dataset', dataset, '--out', baselineOutput, '--baseline', baselineInsideOutput]).exitCode).not.toBe(0);
    expect(existsSync(join(baselineOutput, 'campaign-header.json'))).toBe(false);
    for (const [file, bytes] of Object.entries(sourceBytes)) expect(readFileSync(join(dataset, file), 'utf8')).toBe(bytes);
  } finally { rmSync(root, { recursive: true, force: true }); }
});

test('CLI resumes owned partial journals, preserves orphan reserves, and rejects incomplete crash artifacts', () => {
  const root = mkdtempSync(join(tmpdir(), 'jev-shadow-resume-'));
  const run = (args: string[]) => Bun.spawnSync(['bun', join(ROOT, 'scripts/jev_fidelity_shadow.ts'), ...args], { cwd: ROOT });
  try {
    const partial = join(root, 'partial');
    const args = ['--dataset', fixture, '--out', partial, '--max-requests', '1'];
    expect(run(args).exitCode).not.toBe(0);
    const partialJournal = join(partial, 'campaign.journal.jsonl');
    const before = readFileSync(partialJournal, 'utf8');
    const resumed = run(args);
    expect(resumed.exitCode).not.toBe(0);
    expect(resumed.stderr.toString()).toContain('request_limit_exhausted');
    expect(readFileSync(partialJournal, 'utf8')).toBe(before);
    const changedCeiling = run(['--dataset', fixture, '--out', partial, '--max-requests', '2']);
    expect(changedCeiling.exitCode).not.toBe(0);
    expect(changedCeiling.stderr.toString()).toContain('campaign_header_mismatch');
    expect(readFileSync(partialJournal, 'utf8')).toBe(before);

    const orphanOut = join(root, 'orphan'); mkdirSync(orphanOut);
    const data = load(); const cases = validateDataset(data, hashes());
    const baselinePath = join(root, 'orphan-baseline.json');
    const orphanBaseline = { version: 1, model: 'frontier-2026-01', prompt_hash: sha256('orphan comparison prompt'), receipts: cases.map((item) => ({ case_ref: item.ref, input_state_hash: sha256(canonical(projectObservation(item.evidence))), raw_choice: item.label.boundary })) };
    const baselineBytes = JSON.stringify(orphanBaseline); writeFileSync(baselinePath, baselineBytes);
    const orphanHeader: CampaignHeader = {
      ...header(data),
      campaign_id: sha256(resolve(orphanOut)),
      pricing: { per_attempt_micro_usd: PRICE_MICRO_USD, source: 'documented_conservative_64000_input_tokens', billing_contract_verified: false },
      limits: { max_cost_micro_usd: 1_000_000, max_requests: 10, max_input_tokens: 200 * RESERVED_INPUT_TOKENS, reserved_input_tokens_per_attempt: RESERVED_INPUT_TOKENS },
      baseline: { file_hash: sha256(baselineBytes), model: orphanBaseline.model, prompt_hash: orphanBaseline.prompt_hash },
    };
    writeFileSync(join(orphanOut, 'campaign-header.json'), `${canonical(orphanHeader)}\n`);
    const criticalC05 = cases.find((item) => item.ref === 'c05')!;
    writeFileSync(join(orphanOut, 'campaign.journal.jsonl'), `${canonical(seal(reservationRecord(orphanHeader, criticalC05, 'attempt-1'), 1))}\n`);
    const orphanArgs = ['--dataset', fixture, '--out', orphanOut, '--max-requests', '10', '--baseline', baselinePath];
    expect(run(orphanArgs).exitCode).toBe(0);
    const orphanReplay = replayJournal(readFileSync(join(orphanOut, 'campaign.journal.jsonl'), 'utf8'), orphanHeader, cases);
    expect(orphanReplay.orphanAttempts).toEqual(new Set(['attempt-1']));
    expect(orphanReplay.requests).toBe(10);
    expect(orphanReplay.completed.size).toBe(9);
    const reportHash = readFileSync(join(orphanOut, 'report.latest'), 'utf8').trim();
    const report = JSON.parse(readFileSync(join(orphanOut, 'reports', `${reportHash}.json`), 'utf8'));
    expect(report.ledger).toMatchObject({ requests: 10, reservations_micro_usd: 10 * PRICE_MICRO_USD, orphan_reservations: 1 });
    expect(report.rows).toHaveLength(10);
    const c05Row = report.rows.find((item: any) => item.ref === 'c05');
    expect(c05Row).toEqual(expect.objectContaining({ disposition: 'unavailable', reason: 'orphaned_attempt', attempts: 1 }));
    expect(c05Row).not.toHaveProperty('rawChoice'); expect(c05Row).not.toHaveProperty('probabilities'); expect(c05Row).not.toHaveProperty('confidence');
    expect(report.metrics.overall_descriptive.top1).toMatchObject({ denominator: 10, correct: 9 });
    expect(report.metrics.overall_descriptive.topk).toMatchObject({ denominator: 10, correct: 9 });
    expect(report.metrics.overall_descriptive.critical_paired_misses).toEqual({ denominator: 3, misses: 1 });
    expect(report.metrics.overall_descriptive.unavailable).toBe(1);
    expect(report.metrics.overall_descriptive.unavailable_critical).toBe(1);
    expect(report.metrics.by_split[c05Row.split]).toMatchObject({ unavailable: 1, unavailable_critical: 1 });
    expect(report.baseline.comparison).toMatchObject({ status: 'DESCRIPTIVE_ONLY_SYNTHETIC_BLOCKED', critical_additional_misses: 1 });
    const journal = readFileSync(join(orphanOut, 'campaign.journal.jsonl'), 'utf8');
    expect(run(orphanArgs).exitCode).toBe(0);
    expect(readFileSync(join(orphanOut, 'campaign.journal.jsonl'), 'utf8')).toBe(journal);
    const resumedHash = readFileSync(join(orphanOut, 'report.latest'), 'utf8').trim();
    expect(JSON.parse(readFileSync(join(orphanOut, 'reports', `${resumedHash}.json`), 'utf8')).source_hashes).toEqual(report.source_hashes);

    for (const name of ['header-only', 'journal-only']) {
      const out = join(root, name); mkdirSync(out);
      const artifact = name === 'header-only' ? 'campaign-header.json' : 'campaign.journal.jsonl';
      const original = name === 'header-only' ? `${canonical(orphanHeader)}\n` : '';
      writeFileSync(join(out, artifact), original);
      expect(run(['--dataset', fixture, '--out', out]).exitCode).not.toBe(0);
      expect(readFileSync(join(out, artifact), 'utf8')).toBe(original);
    }

    // Delay B immediately before lock acquisition while A creates a one-request
    // campaign. Capture A's bytes before B acquires the lock; final artifacts must
    // equal that independent before-snapshot, not merely a later reread.
    const raceOut = join(root, 'ownership-race'); const preload = join(root, 'race-preload.ts'); const raceProof = join(root, 'ownership-race-proof.json');
    writeFileSync(preload, `
import { createRequire, syncBuiltinESMExports } from 'node:module';
const require = createRequire(import.meta.url); const fs = require('node:fs');
const original = fs.openSync.bind(fs); let injected = false;
fs.openSync = (path: string, flags: string, ...rest: unknown[]) => {
  if (!injected && String(path).endsWith('.campaign.lock') && flags === 'wx') {
    injected = true;
    const child = Bun.spawnSync(['bun', ${JSON.stringify(join(ROOT, 'scripts/jev_fidelity_shadow.ts'))}, '--dataset', ${JSON.stringify(fixture)}, '--out', ${JSON.stringify(raceOut)}, '--max-requests', '1'], { cwd: ${JSON.stringify(ROOT)} });
    if (child.exitCode === 0) throw new Error('race_child_unexpected_success');
    fs.writeFileSync(${JSON.stringify(raceProof)}, JSON.stringify({
      header: fs.readFileSync(${JSON.stringify(join(raceOut, 'campaign-header.json'))}, 'utf8'),
      journal: fs.readFileSync(${JSON.stringify(join(raceOut, 'campaign.journal.jsonl'))}, 'utf8'),
    }));
  }
  return original(path, flags, ...rest);
};
syncBuiltinESMExports();
`);
    const raced = Bun.spawnSync(['bun', '--preload', preload, join(ROOT, 'scripts/jev_fidelity_shadow.ts'), '--dataset', fixture, '--out', raceOut], { cwd: ROOT });
    const raceBefore = JSON.parse(readFileSync(raceProof, 'utf8'));
    const raceHeader = readFileSync(join(raceOut, 'campaign-header.json'), 'utf8');
    const raceJournal = readFileSync(join(raceOut, 'campaign.journal.jsonl'), 'utf8');
    const originalReplay = replayJournal(raceBefore.journal, JSON.parse(raceBefore.header), cases);
    const finalReplay = replayJournal(raceJournal, JSON.parse(raceHeader), cases);
    expect(raced.exitCode).not.toBe(0); expect(raced.stderr.toString()).toContain('campaign_header_mismatch');
    expect(JSON.parse(raceBefore.header).limits.max_requests).toBe(1);
    expect(originalReplay.records.filter((record) => record.kind === 'reservation')).toHaveLength(1);
    expect(originalReplay.records.filter((record) => record.kind === 'receipt')).toHaveLength(1);
    expect(originalReplay.completed.size).toBe(1);
    expect(raceHeader).toBe(raceBefore.header);
    expect(raceJournal).toBe(raceBefore.journal);
    expect(finalReplay.records.filter((record) => record.kind === 'reservation')).toHaveLength(1);
    expect(finalReplay.records.filter((record) => record.kind === 'receipt')).toHaveLength(1);
  } finally { rmSync(root, { recursive: true, force: true }); }
});

test('CLI recovers only verified interrupted report-pointer writes under the campaign lock', () => {
  const root = mkdtempSync(join(tmpdir(), 'jev-shadow-pointer-'));
  const run = (out: string) => Bun.spawnSync(['bun', join(ROOT, 'scripts/jev_fidelity_shadow.ts'), '--dataset', fixture, '--out', out], { cwd: ROOT });
  try {
    const recovered = join(root, 'recovered'); expect(run(recovered).exitCode).toBe(0);
    const journal = readFileSync(join(recovered, 'campaign.journal.jsonl'), 'utf8');
    const header = readFileSync(join(recovered, 'campaign-header.json'), 'utf8');
    const digest = readFileSync(join(recovered, 'report.latest'), 'utf8').trim();
    const report = JSON.parse(readFileSync(join(recovered, 'reports', `${digest}.json`), 'utf8'));
    const temporary = join(recovered, '.report.latest.12345'); writeFileSync(temporary, readFileSync(join(recovered, 'report.latest'), 'utf8'));
    // Simulate the first pointer publication failing after the temporary fsync.
    rmSync(join(recovered, 'report.latest'));
    expect(run(recovered).exitCode).toBe(0);
    expect(existsSync(temporary)).toBe(false);
    expect(readFileSync(join(recovered, 'campaign.journal.jsonl'), 'utf8')).toBe(journal);
    expect(readFileSync(join(recovered, 'campaign-header.json'), 'utf8')).toBe(header);
    expect(readFileSync(join(recovered, 'report.latest'), 'utf8').trim()).toBe(digest);
    expect(JSON.parse(readFileSync(join(recovered, 'reports', `${digest}.json`), 'utf8')).source_hashes).toEqual(report.source_hashes);

    const rejected = (name: string, write: (out: string) => void) => {
      const out = join(root, name); expect(run(out).exitCode).toBe(0); write(out);
      expect(run(out).exitCode).not.toBe(0); return out;
    };
    const malformed = rejected('malformed', (out) => writeFileSync(join(out, '.report.latest.12346'), 'not-a-digest\n'));
    expect(existsSync(join(malformed, '.report.latest.12346'))).toBe(true);
    const unmatched = rejected('unmatched', (out) => writeFileSync(join(out, '.report.latest.12347'), `${'a'.repeat(64)}\n`));
    expect(existsSync(join(unmatched, '.report.latest.12347'))).toBe(true);
    const linked = rejected('symlink', (out) => symlinkSync('report.latest', join(out, '.report.latest.12348')));
    expect(existsSync(join(linked, '.report.latest.12348'))).toBe(true);
    const arbitrary = rejected('arbitrary', (out) => writeFileSync(join(out, '.report.latest.not-a-pid'), 'unrelated'));
    expect(readFileSync(join(arbitrary, '.report.latest.not-a-pid'), 'utf8')).toBe('unrelated');
  } finally { rmSync(root, { recursive: true, force: true }); }
});

test('CLI import/help/dryrun/resume operate under complete network/process safety preloads', () => {
  const root = mkdtempSync(join(tmpdir(), 'jev-shadow-cli-')); const out = join(root, 'out'); const trap = join(root, 'trap.ts');
  writeFileSync(trap, `
import { createRequire, syncBuiltinESMExports } from 'node:module';
const require = createRequire(import.meta.url);
const net = require('node:net'); const tls = require('node:tls'); const http = require('node:http'); const https = require('node:https'); const dns = require('node:dns'); const child = require('node:child_process');
const trap=(name:string):never=>{throw new Error('TRAP:'+name)};
const patch=(target:Record<string, unknown>, key:string, name:string)=>{
  if (typeof target[key] !== 'function') throw new Error('TRAP_INSTALL_FAILED:'+name);
  target[key]=()=>trap(name);
};
(globalThis as Record<string, unknown>).fetch=()=>trap('fetch');
(globalThis as Record<string, unknown>).WebSocket=function(){return trap('WebSocket')} as unknown;
patch(net as unknown as Record<string, unknown>, 'connect', 'net.connect'); patch(net as unknown as Record<string, unknown>, 'createConnection', 'net.createConnection'); patch((net as any).Socket.prototype, 'connect', 'net.Socket.connect');
patch(tls as unknown as Record<string, unknown>, 'connect', 'tls.connect');
for (const [target, key, name] of [[http, 'request', 'http.request'], [http, 'get', 'http.get'], [https, 'request', 'https.request'], [https, 'get', 'https.get']] as const) patch(target as unknown as Record<string, unknown>, key, name);
for (const key of ['lookup', 'resolve', 'resolve4', 'resolve6', 'resolveAny', 'resolveCaa', 'resolveCname', 'resolveMx', 'resolveNaptr', 'resolveNs', 'resolvePtr', 'resolveSoa', 'resolveSrv', 'resolveTxt', 'reverse', 'lookupService']) patch(dns as unknown as Record<string, unknown>, key, 'dns.'+key);
for (const key of ['lookup', 'resolve', 'resolve4', 'resolve6', 'resolveAny', 'resolveCaa', 'resolveCname', 'resolveMx', 'resolveNaptr', 'resolveNs', 'resolvePtr', 'resolveSoa', 'resolveSrv', 'resolveTxt', 'reverse', 'lookupService']) patch((dns as any).promises, key, 'dns.promises.'+key);
for (const key of ['exec', 'execSync', 'execFile', 'execFileSync', 'fork', 'spawn', 'spawnSync']) patch(child as unknown as Record<string, unknown>, key, 'child_process.'+key);
for (const key of ['connect', 'listen', 'serve', 'spawn', 'spawnSync']) patch(Bun as unknown as Record<string, unknown>, key, 'Bun.'+key);
syncBuiltinESMExports();
`);
  const env = { ...process.env, DATABASE_URL: 'sentinel', FIDELITY_EVAL_API_KEY: 'sentinel' };
  const run = (args: string[]) => Bun.spawnSync(['bun', '--preload', trap, join(ROOT, 'scripts/jev_fidelity_shadow.ts'), ...args], { cwd: ROOT, env });
  try {
    const control = (code: string, expected: string) => {
      const result = Bun.spawnSync(['bun', '--preload', trap, '-e', code], { cwd: ROOT, env });
      expect(result.exitCode).not.toBe(0); expect(result.stderr.toString()).toContain(expected);
    };
    // Some high-level Node APIs delegate to Socket.connect; each invocation must
    // nevertheless fail in the preload before it can reach the host.
    control('fetch("https://example.test")', 'TRAP:fetch');
    control('new WebSocket("ws://example.test")', 'TRAP:WebSocket');
    control('import * as n from "node:net"; n.connect(1)', 'TRAP:');
    control('import { Socket } from "node:net"; new Socket().connect(1)', 'TRAP:net.Socket.connect');
    control('import * as t from "node:tls"; t.connect(1)', 'TRAP:');
    control('import * as h from "node:http"; h.request("http://example.test")', 'TRAP:');
    control('import * as h from "node:https"; h.get("https://example.test")', 'TRAP:');
    control('import * as d from "node:dns"; d.lookup("example.test", ()=>{})', 'TRAP:');
    control('import cp from "node:child_process"; cp.exec("true")', 'TRAP:');
    control('import cp from "node:child_process"; cp.execSync("true")', 'TRAP:');
    control('import cp from "node:child_process"; cp.execFile("true")', 'TRAP:');
    control('import cp from "node:child_process"; cp.execFileSync("true")', 'TRAP:');
    control('import cp from "node:child_process"; cp.fork("x")', 'TRAP:');
    control('import cp from "node:child_process"; cp.spawn("true")', 'TRAP:');
    control('import cp from "node:child_process"; cp.spawnSync("true")', 'TRAP:');
    control('Bun.connect({})', 'TRAP:Bun.connect'); control('Bun.listen({})', 'TRAP:Bun.listen'); control('Bun.serve({})', 'TRAP:Bun.serve'); control('Bun.spawn(["true"])', 'TRAP:Bun.spawn'); control('Bun.spawnSync(["true"])', 'TRAP:Bun.spawnSync');
    expect(run(['--help']).exitCode).toBe(0);
    expect(Bun.spawnSync(['bun', '--preload', trap, '-e', `import(${JSON.stringify(join(ROOT, 'scripts/jev_fidelity_shadow.ts'))})`], { cwd: ROOT, env }).exitCode).toBe(0);
    const first = run(['--dataset', fixture, '--out', out]); expect(first.exitCode).toBe(0);
    const journal = readFileSync(join(out, 'campaign.journal.jsonl'), 'utf8');
    expect(run(['--dataset', fixture, '--out', out]).exitCode).toBe(0);
    expect(readFileSync(join(out, 'campaign.journal.jsonl'), 'utf8')).toBe(journal);
  } finally { rmSync(root, { recursive: true, force: true }); }
});
