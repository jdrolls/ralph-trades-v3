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
