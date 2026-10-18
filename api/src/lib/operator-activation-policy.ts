import { createHash } from 'node:crypto';

export type DirectGateTaxonomyRow = { gate_code: string; gate_class: string; operator_direct_allowed: boolean };

export function canonicalJson(value: unknown): string {
  if (value === null || typeof value !== 'object') return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(',')}]`;
  return `{${Object.entries(value as Record<string, unknown>).sort(([a], [b]) => a.localeCompare(b))
    .map(([key, item]) => `${JSON.stringify(key)}:${canonicalJson(item)}`).join(',')}}`;
}

export function sha256Fingerprint(value: unknown): string {
  return `sha256:${createHash('sha256').update(canonicalJson(value)).digest('hex')}`;
}

/** SQL taxonomy is the sole direct-authorization waiver authority. */
export function classifyDirectGates(gates: readonly string[], taxonomyRows: readonly DirectGateTaxonomyRow[]): {
  warnings: string[]; operationalState: string[]; authorizableGates: string[];
} {
  const taxonomy = new Map(taxonomyRows.map((row) => [row.gate_code, row]));
  const warnings: string[] = [];
  const operationalState: string[] = [];
  const authorizableGates: string[] = [];
  for (const gate of [...new Set(gates.map((value) => String(value).trim()).filter(Boolean))]) {
    const row = taxonomy.get(gate);
    if (row?.gate_class === 'evidence_lifecycle_assignment' && row.operator_direct_allowed === true) {
      warnings.push(gate); authorizableGates.push(gate);
    } else operationalState.push(row ? gate : `unclassified_gate:${gate}`);
  }
  return { warnings: warnings.sort(), operationalState: operationalState.sort(), authorizableGates: authorizableGates.sort() };
}

/** #2200: SQL-owned, non-waivable entitlement gate (follower firm/account cannot trade the product). */
export const PRODUCT_NOT_PERMISSIONED = 'product_not_permissioned';

/**
 * #2200: returns a human-readable refusal when the SQL
 * `live_strategy_product_permission_denials(winner_id, sim_account_id)` result
 * (a JSON array of denied active followers) is non-empty, else null. The gate is
 * enforced only at activation edges — never inside the eligibility functions the
 * continuation guard calls on every executor write. A non-array value is treated
 * as "no denial" because the DB trigger remains the fail-closed backstop.
 */
export function productPermissionRefusal(denials: unknown): string | null {
  if (!Array.isArray(denials) || denials.length === 0) return null;
  const named = denials.map((raw) => {
    const item = raw && typeof raw === 'object' ? raw as Record<string, unknown> : {};
    const account = typeof item.account_name === 'string' && item.account_name.trim() ? item.account_name.trim() : `pfa#${String(item.prop_farm_account_id ?? '?')}`;
    return `${String(item.firm ?? '?')}/${account} cannot trade ${String(item.product_root ?? '?')} (${String(item.scope ?? '?')}:${String(item.source ?? '?')})`;
  });
  return `follower not entitled to this product — ${named.join('; ')}`;
}
