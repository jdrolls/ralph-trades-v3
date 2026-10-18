import type { SQL } from '../db';
import { PRODUCT_NOT_PERMISSIONED } from './operator-activation-policy';

/**
 * #2200: prop-farm attach / re-point / revival guard.
 *
 * Runs INSIDE the caller's transaction AFTER the prop_farm_accounts write, so it
 * evaluates the post-write values through the single SQL resolver
 * (live_strategy_product_permission_denials). If the written account is an active
 * follower of a master with an enabled live seat whose product it is not entitled
 * to, it throws and the caller's transaction rolls back. Any query error also
 * throws, so the write fails closed. Deliberately not a DB trigger: money-path
 * code writes account status on this table.
 */
export class ProductNotPermittedError extends Error {
  readonly code = PRODUCT_NOT_PERMISSIONED;
}

/** Fields whose change can attach, re-point, or revive a follower. */
export const FOLLOWER_ROUTING_FIELDS = ['firm', 'account_name', 'sim_account_id', 'status'] as const;

export function touchesFollowerRouting(fields: Iterable<string>): boolean {
  const routing = new Set<string>(FOLLOWER_ROUTING_FIELDS);
  for (const field of fields) if (routing.has(field)) return true;
  return false;
}

export async function assertFollowerProductPermitted(q: SQL, propFarmAccountId: number): Promise<void> {
  const rows = await q`
    SELECT ls.id AS live_strategy_id, d->>'product_root' AS product_root,
           d->>'scope' AS scope, d->>'source' AS source,
           pfa.account_name, lower(btrim(pfa.firm)) AS firm
      FROM prop_farm_accounts pfa
      JOIN live_strategies ls
        ON ls.sim_account_id = pfa.sim_account_id AND ls.is_enabled = TRUE AND ls.role = 'live'
     CROSS JOIN LATERAL jsonb_array_elements(
           live_strategy_product_permission_denials(ls.winner_id, ls.sim_account_id)) AS d
     WHERE pfa.id = ${propFarmAccountId}
       AND pfa.status NOT IN ('blown', 'closed')
       AND (d->>'prop_farm_account_id')::int = pfa.id
     ORDER BY ls.id
  ` as Array<Record<string, unknown>>;
  if (!Array.isArray(rows) || rows.length === 0) return;
  const named = rows.map((row) => `seat ${String(row.live_strategy_id)}: ${String(row.firm)}/${String(row.account_name)} cannot trade ${String(row.product_root)} (${String(row.scope)}:${String(row.source)})`);
  throw new ProductNotPermittedError(`follower not entitled to an enabled live seat's product — ${named.join('; ')}`);
}
