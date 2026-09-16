import Link from 'next/link';
import type { WinnerIdentityMatch } from '@/lib/api';

export function partitionExplorerResults(matches: WinnerIdentityMatch[]) {
  return {
    eligible: matches.filter((match) => match.exclusion_reasons.length === 0),
    excluded: matches.filter((match) => match.exclusion_reasons.length > 0),
  };
}

export function ExplorerSearchState({
  query,
  pending,
  failed,
  empty,
}: {
  query: string;
  pending: boolean;
  failed: boolean;
  empty: boolean;
}) {
  if (!query) return null;
  if (pending) return <div className="text-center py-12 text-ralph-muted">Searching all strategies…</div>;
  if (failed) {
    return <div role="alert" className="text-center py-12 text-red-300">Strategy search is unavailable. Try again.</div>;
  }
  if (empty) {
    return <div className="text-center py-12 text-ralph-muted">No strategies found matching &quot;{query}&quot;</div>;
  }
  return null;
}

export default function ExplorerIdentityMatches({ matches }: { matches: WinnerIdentityMatch[] }) {
  if (matches.length === 0) return null;

  return (
    <section className="space-y-3" aria-label="Strategies excluded from the default Explorer list">
      {matches.map((match) => (
        <div key={match.id} className="rounded-lg border border-amber-500/50 bg-amber-950/20 p-4">
          <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
            <div>
              <div className="text-xs font-semibold uppercase tracking-wide text-amber-300">
                Excluded from the default Explorer list
              </div>
              <h2 className="mt-1 font-semibold text-ralph-text">
                {match.name || `${match.strategy_type_id}-${match.instrument_id.replace('.v.0', '')}`}
              </h2>
              <p className="mt-1 text-sm text-ralph-muted">
                {match.strategy_type_id} on {match.instrument_id.replace('.v.0', '')} · {match.id}
              </p>
              {match.exclusion_reasons.length > 0 && (
                <ul className="mt-2 list-disc space-y-1 pl-5 text-sm text-amber-200">
                  {match.exclusion_reasons.map((reason) => <li key={reason}>{reason}</li>)}
                </ul>
              )}
              <p className="mt-2 text-xs text-ralph-muted">
                Inspection result only. Open the decision page for the authoritative lifecycle and deployment status.
              </p>
            </div>
            <Link
              href={`/explorer/${match.id}`}
              className="shrink-0 rounded border border-ralph-accent/60 px-3 py-2 text-sm text-ralph-accent hover:bg-ralph-accent/10"
            >
              Open decision details
            </Link>
          </div>
        </div>
      ))}
    </section>
  );
}
