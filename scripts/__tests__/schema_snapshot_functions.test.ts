import { describe, expect, test } from 'bun:test';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  diffFunctions,
  diffSnapshots,
  formatDriftMessage,
  parseSnapshot,
  type FunctionRow,
} from '../schema-snapshot-refresh.ts';

const __dirname = dirname(fileURLToPath(import.meta.url));
const FIXTURE_PATH = join(__dirname, 'fixtures', 'dora_schema_snapshot.txt');
const fixture = readFileSync(FIXTURE_PATH, 'utf8');
const real = parseSnapshot(fixture);

// #1100 migration schema contract. Keep this independent from the migration so the
// weekly snapshot cannot silently omit an activation-control table or function.
const CAMPAIGN_ACTIVATION_DRILL_COLUMNS = [
  ['campaign_activation_controller_runs', 'acquired_at', 'timestamp with time zone'],
  ['campaign_activation_controller_runs', 'expires_at', 'timestamp with time zone'],
  ['campaign_activation_controller_runs', 'lease_token', 'text'],
  ['campaign_activation_controller_runs', 'mode', 'text'],
  ['campaign_activation_controller_runs', 'plan_id', 'bigint'],
  ['campaign_activation_controller_runs', 'released_at', 'timestamp with time zone'],
  ['campaign_activation_controller_runs', 'run_id', 'text'],
  ['campaign_activation_controller_state', 'pause_token', 'text'],
  ['campaign_activation_controller_state', 'paused', 'boolean'],
  ['campaign_activation_controller_state', 'paused_at', 'timestamp with time zone'],
  ['campaign_activation_controller_state', 'paused_backend_pid', 'integer'],
  ['campaign_activation_controller_state', 'paused_by', 'text'],
  ['campaign_activation_controller_state', 'paused_reason', 'text'],
  ['campaign_activation_controller_state', 'singleton', 'boolean'],
  ['campaign_activation_drill_runs', 'actor', 'text'],
  ['campaign_activation_drill_runs', 'baseline_states', 'jsonb'],
  ['campaign_activation_drill_runs', 'canary_evidence', 'jsonb'],
  ['campaign_activation_drill_runs', 'drilled_mode', 'text'],
  ['campaign_activation_drill_runs', 'drilled_stage', 'smallint'],
  ['campaign_activation_drill_runs', 'enable_transition_id', 'bigint'],
  ['campaign_activation_drill_runs', 'failure_reason', 'text'],
  ['campaign_activation_drill_runs', 'final_states', 'jsonb'],
  ['campaign_activation_drill_runs', 'finished_at', 'timestamp with time zone'],
  ['campaign_activation_drill_runs', 'git_head', 'text'],
  ['campaign_activation_drill_runs', 'id', 'bigint'],
  ['campaign_activation_drill_runs', 'outcome', 'text'],
  ['campaign_activation_drill_runs', 'rollback_transition_id', 'bigint'],
  ['campaign_activation_drill_runs', 'started_at', 'timestamp with time zone'],
  ['campaign_activation_drill_runs', 'steps', 'jsonb'],
  ['campaign_activation_drill_sessions', 'actor', 'text'],
  ['campaign_activation_drill_sessions', 'baseline_states', 'jsonb'],
  ['campaign_activation_drill_sessions', 'drilled_mode', 'text'],
  ['campaign_activation_drill_sessions', 'drilled_stage', 'smallint'],
  ['campaign_activation_drill_sessions', 'finalized_at', 'timestamp with time zone'],
  ['campaign_activation_drill_sessions', 'opened_at', 'timestamp with time zone'],
  ['campaign_activation_drill_sessions', 'origin_backend_pid', 'integer'],
  ['campaign_activation_drill_sessions', 'pause_backend_pid', 'integer'],
  ['campaign_activation_drill_sessions', 'pause_token', 'text'],
  ['campaign_activation_drill_sessions', 'session_token', 'text'],
  ['campaign_activation_drill_sessions', 'transition_floor_id', 'bigint'],
] as const;

const CAMPAIGN_ACTIVATION_DRILL_FUNCTIONS = [
  'acquire_campaign_activation_controller_run(p_mode text, p_run_id text, p_lease_token text)',
  'begin_campaign_activation_drill(p_actor text, p_drilled_mode text)',
  'bind_campaign_activation_controller_run(p_lease_token text, p_plan_id bigint)',
  'campaign_activation_applied_action_lease_guard()',
  'campaign_activation_drill_runs_immutable()',
  'campaign_activation_transition_pause_guard()',
  'pause_campaign_activation_controller(p_actor text, p_reason text)',
  'record_campaign_activation_drill_run(p_session_token text, p_steps jsonb, p_enable_transition_id bigint, p_rollback_transition_id bigint, p_canary_receipt_id bigint)',
  'recover_abandoned_campaign_activation_pause(p_actor text, p_reason text)',
  'release_campaign_activation_controller_run(p_lease_token text)',
  'resume_campaign_activation_controller(p_pause_token text, p_actor text)',
] as const;

function removeLine(blob: string, lineToRemove: string): string {
  return blob.split('\n').filter((line) => line !== lineToRemove).join('\n');
}

describe('schema snapshot function identities (#1303)', () => {
  test('fixture carries functions', () => {
    const functionLineCount = fixture.split('\n').filter((line) => line.startsWith('FUNCTION|')).length;
    expect(functionLineCount).toBeGreaterThanOrEqual(90);
    expect(real.functions.size).toBe(functionLineCount);
  });

  test('#1100 campaign activation drill migration is fully represented', () => {
    for (const [table, column, type] of CAMPAIGN_ACTIVATION_DRILL_COLUMNS) {
      expect(real.columns.get(`${table}|${column}`)?.type).toBe(type);
    }
    for (const functionIdentity of CAMPAIGN_ACTIVATION_DRILL_FUNCTIONS) {
      expect(real.functions.has(functionIdentity)).toBe(true);
    }
  });

  test('demote_inherited_bench_strategy is represented', () => {
    expect([...real.functions.keys()].some((key) => key.startsWith('demote_inherited_bench_strategy('))).toBe(true);
  });

  test('columns and functions do not contaminate each other', () => {
    expect([...real.columns.keys()].some((key) => key.startsWith('FUNCTION|'))).toBe(false);
    expect(real.columns.size).toBeGreaterThan(1000);
    expect(real.columns.has('alert_dedup|alert_type')).toBe(true);
  });

  test('MUTATION: a dropped function is loud', () => {
    const dropped = [...real.functions.values()].find((row) => row.proname === 'demote_inherited_bench_strategy');
    expect(dropped).toBeDefined();
    if (!dropped) throw new Error('fixture is missing demote_inherited_bench_strategy');

    const mutatedLive = parseSnapshot(removeLine(fixture, dropped.raw));
    const diff = diffFunctions(mutatedLive.functions, real.functions);
    const message = formatDriftMessage([], [], [], diff.added, diff.removed);

    expect(diff.removed).toHaveLength(1);
    expect(diff.removed[0].proname).toBe('demote_inherited_bench_strategy');
    expect(diff.added).toHaveLength(0);
    expect(message).toContain('demote_inherited_bench_strategy');
    expect(message).toContain('REMOVED');
  });

  test('MUTATION: a dropped overload is loud', () => {
    const byName = new Map<string, FunctionRow[]>();
    for (const row of real.functions.values()) {
      const rows = byName.get(row.proname) ?? [];
      rows.push(row);
      byName.set(row.proname, rows);
    }
    const overloads = [...byName.values()].find((rows) => rows.length >= 2);
    expect(overloads).toBeDefined();
    if (!overloads) throw new Error('fixture has no overloaded functions');

    const diff = diffFunctions(parseSnapshot(removeLine(fixture, overloads[0].raw)).functions, real.functions);
    expect(diff.removed).toHaveLength(1);
    expect(diff.removed[0].raw).toBe(overloads[0].raw);
    expect(diff.added).toHaveLength(0);
  });

  test('signature change is a removed function plus an added function', () => {
    const original = [...real.functions.values()][0];
    const changed = `${original.raw}, p_signature_change integer`;
    const mutated = parseSnapshot(fixture.replace(original.raw, changed));
    const diff = diffFunctions(mutated.functions, real.functions);

    expect(diff.removed).toHaveLength(1);
    expect(diff.added).toHaveLength(1);
  });

  test('zero-arg function round-trips', () => {
    expect(parseSnapshot('FUNCTION|foo|').functions.has('foo()')).toBe(true);
  });

  test('no false drift for the committed fixture', () => {
    expect(diffFunctions(real.functions, real.functions)).toEqual({ added: [], removed: [] });
    expect(diffSnapshots(real.columns, real.columns)).toEqual({ added: [], removed: [], changed: [] });
  });
});
