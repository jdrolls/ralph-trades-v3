'use client';

/**
 * GateChips — #773 (wave 3/5 of #769).
 *
 * Renders at-a-glance gate-status chips from the #772 `CandidateGates` object.
 * One chip per gate in the live pipeline (session / daily / forward-test /
 * execution-verified / news / contract), each coloured by its `GateStatus`.
 *
 * The four-state vocabulary mirrors the API (`GateStatus` in lib/api.ts):
 *   passed     → green  (the gate certifies this candidate)
 *   pending    → yellow (scored, in progress / deployed-but-unverified)
 *   failed     → red    (scored and rejected)
 *   not_scored → gray   (no evidence yet)
 *
 * Reused by the leaderboard candidate view, the category surfaces, and (compact)
 * the explorer cards. Renders nothing when `gates` is absent so the existing
 * category/firm views never regress (the /api/categories endpoint does not emit
 * gates today — the dashboard join populates them in #769-C/#769-D).
 */

import type { CandidateGates, GateStatus } from '@/lib/api';

// Tri-state boolean (news_safe, contract_compatible) → GateStatus.
// null = no evidence yet → not_scored; true = passed; false = scored-and-failed.
export function gateBoolStatus(v: boolean | null | undefined): GateStatus {
  if (v === null || v === undefined) return 'not_scored';
  return v ? 'passed' : 'failed';
}

// execution_verified is tri-state with a different meaning for false:
// null = never deployed (not_scored); true = a verified seat exists (passed);
// false = deployed but pending/failed verification (pending — it IS in flight).
export function execVerifiedStatus(v: boolean | null | undefined): GateStatus {
  if (v === null || v === undefined) return 'not_scored';
  return v ? 'passed' : 'pending';
}

const STATUS_STYLE: Record<GateStatus, { bg: string; text: string; border: string; dot: string; word: string }> = {
  passed: { bg: 'bg-green-500/15', text: 'text-green-400', border: 'border-green-500/30', dot: 'bg-green-400', word: 'passed' },
  pending: { bg: 'bg-yellow-500/10', text: 'text-yellow-400/90', border: 'border-yellow-500/25', dot: 'bg-yellow-400', word: 'pending' },
  failed: { bg: 'bg-red-500/15', text: 'text-red-400', border: 'border-red-500/30', dot: 'bg-red-400', word: 'failed' },
  not_scored: { bg: 'bg-gray-500/10', text: 'text-gray-500', border: 'border-gray-600/30', dot: 'bg-gray-600', word: 'not scored' },
};

interface GateDescriptor {
  key: string;
  label: string;
  status: GateStatus;
  tooltip: string;
}

// Build the ordered chip descriptors from a CandidateGates object. Exported so
// callers can drive their own layout (e.g. the leaderboard mobile card) without
// re-deriving the status mapping.
export function describeGates(gates: CandidateGates): GateDescriptor[] {
  const sessionLabel =
    gates.session.best_session && gates.session.status === 'passed'
      ? gates.session.best_session
      : 'Session';
  const sessionTip = (() => {
    const parts: string[] = [];
    if (gates.session.verdict) parts.push(`verdict: ${gates.session.verdict}`);
    if (gates.session.best_session) parts.push(`best: ${gates.session.best_session}`);
    if (gates.session.p_value != null) parts.push(`p=${gates.session.p_value.toFixed(3)}`);
    if (gates.session.oos_count != null) parts.push(`OOS n=${gates.session.oos_count}`);
    if (gates.session.stale) parts.push('stale grid');
    return `Session gate (${STATUS_STYLE[gates.session.status].word})${parts.length ? ' — ' + parts.join(', ') : ''}`;
  })();

  const dailyTip = `Daily TPD gate (${STATUS_STYLE[gates.daily.status].word})${
    gates.daily.tpd != null ? ` — ${gates.daily.tpd.toFixed(2)} trades/day` : ''
  }`;

  const ft = gates.forward_test;
  const ftTip = (() => {
    const parts: string[] = [];
    if (ft.graduated_eval) parts.push('graduated eval');
    if (ft.graduated_pa) parts.push('graduated PA');
    if (ft.forward_score_eval != null) parts.push(`eval ${ft.forward_score_eval.toFixed(1)}`);
    if (ft.forward_score_pa != null) parts.push(`PA ${ft.forward_score_pa.toFixed(1)}`);
    if (ft.sim_trade_count != null) parts.push(`${ft.sim_trade_count} sim trades`);
    return `Forward-test gate (${STATUS_STYLE[ft.status].word})${parts.length ? ' — ' + parts.join(', ') : ''}`;
  })();

  const execStatus = execVerifiedStatus(gates.execution_verified);
  const execTip = `Execution-verified (${STATUS_STYLE[execStatus].word}) — ${
    gates.execution_verified === null
      ? 'never deployed live'
      : gates.execution_verified
      ? 'a verified live seat exists'
      : 'deployed, verification pending'
  }`;

  const newsStatus = gateBoolStatus(gates.news_safe);
  const contractStatus = gateBoolStatus(gates.contract_compatible);

  return [
    { key: 'session', label: sessionLabel, status: gates.session.status, tooltip: sessionTip },
    { key: 'daily', label: 'TPD', status: gates.daily.status, tooltip: dailyTip },
    { key: 'forward_test', label: 'FT', status: ft.status, tooltip: ftTip },
    { key: 'execution_verified', label: 'Exec', status: execStatus, tooltip: execTip },
    { key: 'news_safe', label: 'News', status: newsStatus, tooltip: `News-safe gate (${STATUS_STYLE[newsStatus].word})` },
    { key: 'contract_compatible', label: 'Contract', status: contractStatus, tooltip: `Contract-compatible gate (${STATUS_STYLE[contractStatus].word})` },
  ];
}

function Chip({ label, status, tooltip, size }: { label: string; status: GateStatus; tooltip: string; size: 'xs' | 'sm' }) {
  // Defensive: a malformed #772 join could deliver an unknown status string; render
  // it gray (not_scored) rather than crashing the whole chip strip on `s.bg`.
  const s = STATUS_STYLE[status] ?? STATUS_STYLE.not_scored;
  const sizing = size === 'xs' ? 'px-1.5 py-0.5 text-[10px] gap-1' : 'px-2 py-0.5 text-xs gap-1.5';
  return (
    <span
      className={`inline-flex items-center rounded border font-medium whitespace-nowrap ${sizing} ${s.bg} ${s.text} ${s.border}`}
      title={tooltip}
    >
      <span className={`inline-block w-1.5 h-1.5 rounded-full ${s.dot}`} />
      {label}
    </span>
  );
}

interface GateChipsProps {
  gates?: CandidateGates | null;
  size?: 'xs' | 'sm';
  // When set, only chips whose key is included are rendered (e.g. explorer wants
  // only the session hint). Default = all six.
  only?: string[];
  className?: string;
}

export default function GateChips({ gates, size = 'xs', only, className = '' }: GateChipsProps) {
  if (!gates) return null;
  const chips = describeGates(gates).filter((g) => !only || only.includes(g.key));
  if (chips.length === 0) return null;
  return (
    <div className={`flex flex-wrap items-center gap-1 ${className}`}>
      {chips.map((g) => (
        <Chip key={g.key} label={g.label} status={g.status} tooltip={g.tooltip} size={size} />
      ))}
    </div>
  );
}

/**
 * SessionHint — a single compact chip summarising just the session/NY-validation
 * state, for surfaces (explorer cards, category accent) that derive a session
 * signal from raw winner columns rather than a full CandidateGates object.
 * Renders nothing when there is no session evidence.
 */
export function SessionHint({
  bestSession,
  sessionVerdict,
  size = 'xs',
}: {
  bestSession?: string | null;
  sessionVerdict?: string | null;
  size?: 'xs' | 'sm';
}) {
  if (!bestSession && !sessionVerdict) return null;
  // 'discovered' is the only verdict that certifies (per #771 grounding); RTH +
  // discovered === NY-validated, the first-class signal the category-best
  // collapse used to hide.
  const validated = sessionVerdict === 'discovered';
  const isRth = bestSession === 'RTH';
  const status: GateStatus = validated ? 'passed' : sessionVerdict ? 'pending' : 'not_scored';
  const label = bestSession ? (isRth && validated ? 'NY ✓' : bestSession) : 'Session';
  const tip = `Session: ${sessionVerdict ?? 'unscored'}${bestSession ? ` · best ${bestSession}` : ''}`;
  return <Chip label={label} status={status} tooltip={tip} size={size} />;
}
