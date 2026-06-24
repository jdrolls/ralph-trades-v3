'use client';

import { CandidateGates, GateStatus } from '@/lib/api';

// #774 (wave 4/5 of #769): render the strategy's journey through the CURRENT gate
// pipeline (session edge → daily frequency → forward-test → execution-verified →
// news-safe → contract-compatible), driven entirely by #772's structured `gates`
// object. This is the headline story; the legacy phase1/2/3 score bars are demoted
// to the "Discovery" stage on the detail page.
//
// Pure presentational component on the #772 contract — one `CandidateGates` in,
// no fetching. Reusable by the leaderboard list (#773) as well.

const STATUS_STYLES: Record<GateStatus, { dot: string; text: string; label: string }> = {
  passed: { dot: 'bg-green-500', text: 'text-green-400', label: 'Passed' },
  pending: { dot: 'bg-yellow-500', text: 'text-yellow-400', label: 'Pending' },
  failed: { dot: 'bg-red-500', text: 'text-red-400', label: 'Failed' },
  not_scored: { dot: 'bg-gray-600', text: 'text-ralph-muted/60', label: 'Not scored' },
};

function StatusPill({ status, overrideLabel }: { status: GateStatus; overrideLabel?: string }) {
  const s = STATUS_STYLES[status] ?? STATUS_STYLES.not_scored;
  return (
    <span className={`inline-flex items-center gap-1.5 text-xs font-medium ${s.text}`}>
      <span className={`w-2 h-2 rounded-full ${s.dot}`} />
      {overrideLabel ?? s.label}
    </span>
  );
}

// One pipeline stage: a left status dot/connector rail, a title + status pill, and
// a free-form detail row beneath.
function Stage({
  title,
  status,
  statusLabel,
  isLast,
  children,
}: {
  title: string;
  status: GateStatus;
  statusLabel?: string;
  isLast?: boolean;
  children?: React.ReactNode;
}) {
  return (
    <div className="flex gap-3">
      {/* Rail */}
      <div className="flex flex-col items-center">
        <span className={`w-3 h-3 rounded-full ${STATUS_STYLES[status]?.dot ?? STATUS_STYLES.not_scored.dot} ring-2 ring-ralph-card`} />
        {!isLast && <span className="w-px flex-1 bg-ralph-border/60 my-1" />}
      </div>
      {/* Body */}
      <div className={`flex-1 ${isLast ? '' : 'pb-4'}`}>
        <div className="flex items-center justify-between gap-2">
          <span className="text-sm font-medium text-ralph-text">{title}</span>
          <StatusPill status={status} overrideLabel={statusLabel} />
        </div>
        {children && <div className="mt-1.5 text-xs text-ralph-muted space-y-1">{children}</div>}
      </div>
    </div>
  );
}

// Small chip for a labelled metric inside a stage detail row.
function Chip({ label, value, tone }: { label: string; value: string; tone?: string }) {
  return (
    <span className="inline-flex items-center gap-1 px-2 py-0.5 bg-ralph-bg rounded mr-2 mb-1">
      <span className="text-ralph-muted/70">{label}</span>
      <span className={`font-mono ${tone ?? 'text-ralph-text'}`}>{value}</span>
    </span>
  );
}

function boolChip(label: string, value: boolean | null): React.ReactNode {
  if (value === null || value === undefined) {
    return <Chip label={label} value="—" tone="text-ralph-muted/60" />;
  }
  return <Chip label={label} value={value ? 'Yes' : 'No'} tone={value ? 'text-green-400' : 'text-red-400'} />;
}

// Execution-verified is tri-state by design (#772): null = never deployed
// (deployed-subset only), true = a verified seat exists, false = deployed but
// pending/failed. Map it to a pipeline status + label.
function execStatus(verified: boolean | null): { status: GateStatus; label: string } {
  if (verified === null || verified === undefined) return { status: 'not_scored', label: 'Not deployed' };
  if (verified === true) return { status: 'passed', label: 'Verified' };
  return { status: 'pending', label: 'Deployed · unverified' };
}

// news_safe / contract_compatible are firm-varying; map the (already aggregated)
// boolean to a pipeline status.
function boolGateStatus(value: boolean | null): GateStatus {
  if (value === null || value === undefined) return 'not_scored';
  return value ? 'passed' : 'failed';
}

export default function GatePipeline({
  gates,
  firmCount,
}: {
  gates: CandidateGates;
  // Optional context: how many firm rows backed the winner-level aggregation, so
  // the firm-varying gates (news-safe / contract-compatible) can be honest about
  // their grain. Omit when rendering a single candidate row (e.g. #773 list).
  firmCount?: number;
}) {
  const { session, daily, forward_test } = gates;
  const exec = execStatus(gates.execution_verified);

  const fmtNum = (n: number | null, digits = 2): string =>
    n === null || n === undefined ? '—' : n.toFixed(digits);

  const verdictCertifies = session.verdict === 'discovered';
  const firmNote = firmCount && firmCount > 1 ? ` · across ${firmCount} firms` : '';

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-5">
      <div className="mb-4">
        <h3 className="text-sm font-semibold text-ralph-text">Gate Pipeline</h3>
        <p className="text-xs text-ralph-muted mt-0.5">
          The strategy's journey through the criteria we currently gate on — session edge,
          daily frequency, forward-test graduation, execution fidelity, and safety.
        </p>
      </div>

      <div className="flex flex-col">
        {/* 1 — Session edge */}
        <Stage title="Session Edge" status={session.status}>
          <div className="flex flex-wrap">
            <Chip label="Best session" value={session.best_session ?? '—'} tone="text-ralph-accent" />
            <Chip
              label="Verdict"
              value={session.verdict ?? '—'}
              tone={verdictCertifies ? 'text-green-400' : 'text-yellow-400'}
            />
            <Chip label="p-value" value={fmtNum(session.p_value, 4)} />
            <Chip label="OOS trades" value={session.oos_count != null ? String(session.oos_count) : '—'} />
            <Chip
              label="Grid"
              value={`v${session.grid_version ?? '?'}`}
              tone={session.stale ? 'text-orange-400' : 'text-ralph-text'}
            />
          </div>
          {!verdictCertifies && session.verdict != null && (
            <div className="text-[11px] text-yellow-400/80">
              Only a <span className="font-mono">discovered</span> verdict certifies the session edge.
            </div>
          )}
          {session.stale === true && (
            <div className="inline-flex items-center gap-1 text-[11px] text-orange-400 bg-orange-500/10 border border-orange-500/30 rounded px-2 py-0.5">
              ⚠ Stale validation — scored on grid v{session.grid_version ?? '?'}, no longer the current grid.
            </div>
          )}
        </Stage>

        {/* 2 — Daily frequency */}
        <Stage title="Daily Frequency" status={daily.status}>
          <div className="flex flex-wrap">
            <Chip
              label="Trades/day"
              value={fmtNum(daily.tpd, 1)}
              tone={daily.passes ? 'text-green-400' : 'text-ralph-text'}
            />
          </div>
        </Stage>

        {/* 3 — Forward test */}
        <Stage title="Forward-Test Graduation" status={forward_test.status}>
          <div className="flex flex-wrap">
            {boolChip('Eval', forward_test.graduated_eval)}
            {boolChip('PA', forward_test.graduated_pa)}
            <Chip label="FT score (eval)" value={fmtNum(forward_test.forward_score_eval, 1)} />
            <Chip label="FT score (PA)" value={fmtNum(forward_test.forward_score_pa, 1)} />
            <Chip
              label="Sim trades"
              value={forward_test.sim_trade_count != null ? String(forward_test.sim_trade_count) : '—'}
            />
          </div>
        </Stage>

        {/* 4 — Execution verified */}
        <Stage title="Execution-Verified" status={exec.status} statusLabel={exec.label}>
          {gates.execution_verified === null ? (
            <div className="text-[11px] text-ralph-muted/70">
              Deployed-subset only — this winner has no live seat yet.
            </div>
          ) : (
            <div className="text-[11px] text-ralph-muted/70">
              Live execution {gates.execution_verified ? 'matches' : 'has not yet been verified against'} the backtest.
            </div>
          )}
        </Stage>

        {/* 5 — News safe */}
        <Stage title="News-Safe" status={boolGateStatus(gates.news_safe)}>
          <div className="flex flex-wrap items-center">
            {boolChip('News-safe', gates.news_safe)}
            {firmNote && <span className="text-[11px] text-ralph-muted/60">{firmNote.replace(' · ', '')}</span>}
          </div>
        </Stage>

        {/* 6 — Contract compatible */}
        <Stage title="Contract-Compatible" status={boolGateStatus(gates.contract_compatible)} isLast>
          <div className="flex flex-wrap items-center">
            {boolChip('Compatible', gates.contract_compatible)}
            {firmNote && <span className="text-[11px] text-ralph-muted/60">{firmNote.replace(' · ', '')}</span>}
          </div>
        </Stage>
      </div>
    </div>
  );
}
