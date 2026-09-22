import { z } from 'zod';
import { MAX_LIMIT } from './live-strategy-config';
import { canonicalJson, sha256Fingerprint } from './operator-activation-policy';

export { canonicalJson };

const text = (max: number) => z.string().trim().min(1).max(max);
const optionalText = (max: number) => text(max).optional();

const accountNew = z.object({
  kind: z.literal('new'),
  firm: text(80),
  account_name: text(160),
  account_size: z.number().positive().finite(),
  drawdown_type: text(80),
  status: z.enum(['eval', 'eval_passed', 'pa_pending', 'pa_active', 'funded', 'payout_received']),
  eval_cost: z.number().nonnegative().finite().optional(),
  activation_cost: z.number().nonnegative().finite().optional(),
  eval_start_date: z.string().datetime().optional(),
  eval_pass_date: z.string().datetime().optional(),
  pa_activation_date: z.string().datetime().optional(),
  first_payout_date: z.string().datetime().optional(),
  notes: optionalText(2000),
}).strict();
const accountExisting = z.object({ kind: z.literal('existing'), prop_farm_account_id: z.number().int().positive() }).strict();

export const fastActivationSchema = z.object({
  idempotency_key: text(256),
  winner_id: z.string().uuid(),
  sim_account_id: z.number().int().positive(),
  account: z.discriminatedUnion('kind', [accountNew, accountExisting]),
  config: z.object({
    // Contract-size semantics are instrument-dependent and are applied only
    // after the server locks the winner. Do not reject fractional mini sizes
    // here; validateContractSize() remains the shared authority.
    contract_size: z.number().positive().finite(),
    max_positions: z.number().int().positive().max(10),
    daily_loss_limit: z.number().positive().finite().max(MAX_LIMIT).optional(),
    max_drawdown: z.number().positive().finite().max(MAX_LIMIT).optional(),
  }).strict(),
  mode: z.enum(['normal', 'operator_direct']),
  reason: optionalText(2000),
  direct_confirmation: z.literal(true).optional(),
}).strict().superRefine((value, ctx) => {
  if (value.account.kind === 'new' && value.account.firm.toLowerCase() === 'apex' && !['eod', 'intraday', 'trailing'].includes(value.account.drawdown_type.toLowerCase())) {
    ctx.addIssue({ code: z.ZodIssueCode.custom, path: ['account', 'drawdown_type'], message: 'Apex requires eod, intraday, or trailing' });
  }
  if (value.mode === 'operator_direct' && (!value.reason || value.direct_confirmation !== true)) {
    ctx.addIssue({ code: z.ZodIssueCode.custom, path: ['direct_confirmation'], message: 'operator_direct requires reason and direct_confirmation: true' });
  }
  if (value.mode === 'normal' && (value.direct_confirmation !== undefined || value.reason !== undefined)) {
    ctx.addIssue({ code: z.ZodIssueCode.custom, path: ['mode'], message: 'normal activation cannot include direct confirmation or reason' });
  }
});

export type FastActivationRequest = z.infer<typeof fastActivationSchema>;
export type FastActivationParse = { ok: true; value: FastActivationRequest } | { ok: false; code: 'invalid_request'; error: string };

export function parseFastActivation(value: unknown): FastActivationParse {
  const parsed = fastActivationSchema.safeParse(value);
  if (parsed.success) return { ok: true, value: parsed.data };
  return { ok: false, code: 'invalid_request', error: parsed.error.issues.map((issue) => `${issue.path.join('.') || 'body'}: ${issue.message}`).join('; ') };
}

/** Stable JSON digest shared with the direct CLI; object key order never changes it. */
export function canonicalRequestDigest(request: FastActivationRequest): string {
  return sha256Fingerprint(request);
}

export type IdempotencyClassification = 'new' | 'replay' | 'conflict';
export function classifyIdempotency(prior: { actor: string; payload?: unknown } | null, actor: string, digest: string): IdempotencyClassification {
  if (!prior) return 'new';
  const payload = prior.payload && typeof prior.payload === 'object' ? prior.payload as Record<string, unknown> : {};
  return prior.actor === actor && payload.request_digest === digest ? 'replay' : 'conflict';
}
