import { z } from 'zod';

/**
 * Gate authority is owned by the database migration.  Keep this module free
 * of a second list of waivable literals: the API receives the current
 * projection and classifies it with these stable taxonomy values.
 */
export const ASSIGNMENT_GATE_CLASS = 'evidence_lifecycle_assignment' as const;
export const OPERATIONAL_GATE_CLASS = 'operational' as const;

export type AssignmentGateClass =
  | typeof ASSIGNMENT_GATE_CLASS
  | typeof OPERATIONAL_GATE_CLASS;

export type GateTaxonomyRow = {
  gate_code: string;
  gate_class: string | null;
  ordinary_override_allowed: boolean | null;
  operator_direct_allowed?: boolean | null;
  description?: string | null;
};

export type GateClassification = {
  waivable: string[];
  operational: string[];
  unclassified: string[];
};

/**
 * Classify only against the SQL-owned projection. Missing rows and unknown
 * classifications are deliberately fail-closed rather than treated as
 * waivable or silently discarded.
 */
export function classifyGateCodes(
  gateCodes: string[],
  taxonomy: GateTaxonomyRow[],
): GateClassification {
  const byCode = new Map(taxonomy.map((row) => [row.gate_code, row]));
  const result: GateClassification = { waivable: [], operational: [], unclassified: [] };
  for (const gate of [...new Set(gateCodes)]) {
    const taxonomyRow = byCode.get(gate);
    if (!taxonomyRow || !taxonomyRow.gate_class
        || typeof taxonomyRow.ordinary_override_allowed !== 'boolean') {
      result.unclassified.push(gate);
    } else if (taxonomyRow.gate_class === ASSIGNMENT_GATE_CLASS
               && taxonomyRow.ordinary_override_allowed === true) {
      result.waivable.push(gate);
    } else if (taxonomyRow.gate_class === OPERATIONAL_GATE_CLASS
               || taxonomyRow.ordinary_override_allowed === false) {
      // Evidence/lifecycle gates that are direct-only are intentionally
      // operational blockers for the ordinary dashboard/API path.
      result.operational.push(gate);
    } else {
      result.unclassified.push(gate);
    }
  }
  return result;
}

export type AssignmentMode = 'normal' | 'override';

export type AssignmentMutation = {
  mode: AssignmentMode;
  expected_updated_at: string | null;
  preview_fingerprint: string | null;
  idempotency_key: string;
  reason: string | null;
  gate_codes: string[];
  expires_at: string | null;
};

export type AssignmentParseError = {
  ok: false;
  status: 400 | 422;
  error: string;
  code: string;
};

export type AssignmentParseResult =
  | { ok: true; value: AssignmentMutation }
  | AssignmentParseError;

export type DisableMutation = {
  expected_updated_at: string | null;
  reason: string | null;
};

const bodySchema = z.object({}).passthrough();
const modeSchema = z.enum(['normal', 'override']).default('normal');

function fail(error: string, code: string, status: 400 | 422 = 422): AssignmentParseError {
  return { ok: false, status, error, code };
}

function optionalString(value: unknown, field: string, max = 512): string | null | undefined {
  if (value === undefined || value === null) return value === null ? null : undefined;
  if (typeof value !== 'string' || value.length === 0 || value.length > max) {
    return undefined;
  }
  return value;
}

export function parseAssignmentMutation(body: unknown): AssignmentParseResult {
  if (body === null || typeof body !== 'object' || Array.isArray(body)) {
    return fail('Body must be a JSON object', 'invalid_type');
  }
  const parsedBody = bodySchema.safeParse(body);
  if (!parsedBody.success) return fail('Body must be a JSON object', 'invalid_type');
  const value = parsedBody.data as Record<string, unknown>;

  const mode = modeSchema.safeParse(value.mode ?? 'normal');
  if (!mode.success) return fail('mode must be normal or override', 'invalid_mode');

  const idempotency = optionalString(value.idempotency_key, 'idempotency_key');
  if (!idempotency) return fail('idempotency_key is required', 'missing_idempotency_key');

  const fingerprintInput = value.preview_fingerprint ?? value.expected_fingerprint;
  const expectedFingerprint = optionalString(fingerprintInput, 'preview_fingerprint', 256);
  if (fingerprintInput !== undefined && expectedFingerprint === undefined) {
    return fail('preview_fingerprint must be a non-empty string', 'invalid_preview_fingerprint');
  }
  const expectedUpdatedAt = optionalString(value.expected_updated_at, 'expected_updated_at', 128);
  if (value.expected_updated_at !== undefined && expectedUpdatedAt === undefined) {
    return fail('expected_updated_at must be an ISO timestamp', 'invalid_expected_updated_at');
  }
  if (expectedUpdatedAt !== null && expectedUpdatedAt !== undefined && Number.isNaN(Date.parse(expectedUpdatedAt))) {
    return fail('expected_updated_at must be an ISO timestamp', 'invalid_expected_updated_at');
  }

  const reason = optionalString(value.reason, 'reason', 2000);
  if (value.reason !== undefined && value.reason !== null && reason === undefined) {
    return fail('reason must be a non-empty string of at most 2000 characters', 'invalid_reason');
  }

  const rawGates = value.gate_codes === undefined ? [] : value.gate_codes;
  if (!Array.isArray(rawGates) || rawGates.some((gate) => typeof gate !== 'string')) {
    return fail('gate_codes must be an array of strings', 'invalid_gate_codes');
  }
  const gateCodes = [...new Set(rawGates as string[])];
  if (mode.data === 'override' && (!reason || gateCodes.length === 0)) {
    return fail('override activation requires a reason and at least one supported gate', 'override_requirements');
  }
  if (mode.data === 'normal' && gateCodes.length > 0) {
    return fail('gate_codes are only valid for override activation', 'unexpected_gate_codes');
  }

  const expiresAt = optionalString(value.expires_at, 'expires_at', 128);
  if (value.expires_at !== undefined && expiresAt === undefined) {
    return fail('expires_at must be an ISO timestamp', 'invalid_expires_at');
  }
  if (expiresAt && Number.isNaN(Date.parse(expiresAt))) {
    return fail('expires_at must be an ISO timestamp', 'invalid_expires_at');
  }
  if (expiresAt && Date.parse(expiresAt) <= Date.now()) {
    return fail('expires_at must be in the future', 'invalid_expires_at');
  }
  if (mode.data === 'normal' && expiresAt !== null && expiresAt !== undefined) {
    return fail('expires_at is only valid for override activation', 'unexpected_expires_at');
  }

  return {
    ok: true,
    value: {
      mode: mode.data,
      expected_updated_at: expectedUpdatedAt ?? null,
      preview_fingerprint: expectedFingerprint ?? null,
      idempotency_key: idempotency,
      reason: reason ?? null,
      gate_codes: gateCodes,
      expires_at: expiresAt ?? null,
    },
  };
}

export function parseDisableMutation(body: unknown): { ok: true; value: DisableMutation } | AssignmentParseError {
  if (body === undefined || body === null) return { ok: true, value: { expected_updated_at: null, reason: null } };
  if (typeof body !== 'object' || Array.isArray(body)) return fail('Body must be a JSON object', 'invalid_type');
  const value = body as Record<string, unknown>;
  const expected = optionalString(value.expected_updated_at, 'expected_updated_at', 128);
  if (value.expected_updated_at !== undefined && expected === undefined) return fail('expected_updated_at must be an ISO timestamp', 'invalid_expected_updated_at');
  if (expected && Number.isNaN(Date.parse(expected))) return fail('expected_updated_at must be an ISO timestamp', 'invalid_expected_updated_at');
  const reason = optionalString(value.reason, 'reason', 2000);
  if (value.reason !== undefined && value.reason !== null && reason === undefined) return fail('reason must be a non-empty string of at most 2000 characters', 'invalid_reason');
  return { ok: true, value: { expected_updated_at: expected ?? null, reason: reason ?? null } };
}

export function canonicalAssignmentAuthorizationPayload(input: {
  liveStrategyId: number;
  winnerId: string;
  simAccountId: number;
  fingerprint: string;
  gateCodes: string[];
  reason: string;
  expiresAt: string | null;
}): string {
  return JSON.stringify({
    expires_at: input.expiresAt,
    fingerprint: input.fingerprint,
    gate_codes: [...input.gateCodes].sort(),
    live_strategy_id: input.liveStrategyId,
    reason: input.reason,
    sim_account_id: input.simAccountId,
    winner_id: input.winnerId,
  });
}
