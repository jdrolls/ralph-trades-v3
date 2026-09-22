import { describe, expect, test } from 'bun:test';
import { api, type FastActivationRequest } from './api';

const request: FastActivationRequest = {
  idempotency_key: 'attempt-1',
  winner_id: '550e8400-e29b-41d4-a716-446655440000',
  sim_account_id: 7,
  account: { kind: 'existing', prop_farm_account_id: 9 },
  config: { contract_size: 1, max_positions: 1 },
  mode: 'normal',
};

describe('livePropFarmActivate', () => {
  test('schema rejection is a known uncommitted receipt that permits correcting the input', async () => {
    const originalFetch = globalThis.fetch;
    globalThis.fetch = async () => new Response(JSON.stringify({ code: 'invalid_request', error: 'daily_loss_limit exceeds limit' }), { status: 422 });
    try {
      const result = await api.livePropFarmActivate(request);
      expect(result).toMatchObject({ outcome: 'invalid', committed: false, enabled: false });
      expect(result.detail).toContain('daily_loss_limit');
    } finally { globalThis.fetch = originalFetch; }
  });

  test('unexpected errors retain an unknown commit outcome rather than offering a new mutation', async () => {
    const originalFetch = globalThis.fetch;
    try {
      for (const status of [422, 500]) {
        globalThis.fetch = async () => new Response(JSON.stringify({ code: 'unexpected', error: 'receipt unavailable' }), { status });
        await expect(api.livePropFarmActivate(request)).rejects.toThrow();
      }
    } finally { globalThis.fetch = originalFetch; }
  });

  test('preserves a typed blocked receipt from the endpoint instead of throwing away its detail', async () => {
    const originalFetch = globalThis.fetch;
    let captured: RequestInit | undefined;
    globalThis.fetch = async (_input: Request | URL | string, init?: RequestInit) => {
      captured = init;
      return new Response(JSON.stringify({
        outcome: 'blocked', committed: false, enabled: false, replayed: false,
        assignment_id: null, prop_farm_account_id: null,
        authorization_revision: 0, configuration_fingerprint: null,
        runtime_state: 'not_loaded', detail: 'copier_topology_blocked: route unavailable',
      }), { status: 422, headers: { 'Content-Type': 'application/json' } });
    };
    try {
      const result = await api.livePropFarmActivate(request);
      expect(result.outcome).toBe('blocked');
      expect(result.detail).toContain('copier_topology_blocked');
      expect(JSON.parse(String(captured?.body))).toEqual(request);
    } finally {
      globalThis.fetch = originalFetch;
    }
  });
});
