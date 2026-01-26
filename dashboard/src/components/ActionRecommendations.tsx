'use client';

import { Winner } from '@/lib/api';

interface ActionRecommendationsProps {
  winner: Winner;
  apiUrl: string;
}

export default function ActionRecommendations({ winner, apiUrl }: ActionRecommendationsProps) {
  // Determine the best action based on strategy state
  const getActions = () => {
    const passRate = winner.apex_pass_rate ?? 0;
    const robustness = winner.robustness_score ?? 0;
    const trades = winner.total_trades ?? 0;
    const refinementStatus = winner.refinement_status;

    // High confidence - ready for export
    if (passRate >= 0.7 && robustness >= 0.7 && trades >= 100) {
      return {
        primary: {
          type: 'export' as const,
          label: 'Export NinjaScript',
          description: 'Strategy is validated and ready for live trading',
          href: `${apiUrl}/api/export/ninjascript/${winner.id}`,
          variant: 'success' as const,
        },
        secondary: [
          {
            type: 'report' as const,
            label: 'Download Report',
            href: `${apiUrl}/api/export/report/${winner.id}`,
          },
          {
            type: 'trades' as const,
            label: 'Export Trades',
            href: `${apiUrl}/api/trades/${winner.run_id}`,
          },
        ],
      };
    }

    // Needs refinement
    if (refinementStatus === 'pending' || refinementStatus === null || robustness < 0.7) {
      return {
        primary: {
          type: 'refine' as const,
          label: 'Run Robustness Check',
          description: 'Test parameter stability before deployment',
          variant: 'warning' as const,
        },
        secondary: [
          {
            type: 'report' as const,
            label: 'Download Report',
            href: `${apiUrl}/api/export/report/${winner.id}`,
          },
        ],
      };
    }

    // Low confidence
    if (passRate < 0.5 || trades < 50) {
      return {
        primary: {
          type: 'review' as const,
          label: 'Review Strategy',
          description: 'This strategy needs more validation before use',
          variant: 'danger' as const,
        },
        secondary: [
          {
            type: 'report' as const,
            label: 'Download Report',
            href: `${apiUrl}/api/export/report/${winner.id}`,
          },
        ],
      };
    }

    // Default - moderate confidence
    return {
      primary: {
        type: 'export' as const,
        label: 'Export NinjaScript',
        description: 'Strategy is ready for paper trading validation',
        href: `${apiUrl}/api/export/ninjascript/${winner.id}`,
        variant: 'primary' as const,
      },
      secondary: [
        {
          type: 'report' as const,
          label: 'Download Report',
          href: `${apiUrl}/api/export/report/${winner.id}`,
        },
        {
          type: 'trades' as const,
          label: 'Export Trades',
          href: `${apiUrl}/api/trades/${winner.run_id}`,
        },
      ],
    };
  };

  const actions = getActions();

  const variantStyles = {
    success: 'bg-green-600 hover:bg-green-500 text-white',
    warning: 'bg-yellow-600 hover:bg-yellow-500 text-white',
    danger: 'bg-red-600 hover:bg-red-500 text-white',
    primary: 'bg-ralph-accent hover:bg-ralph-accent/80 text-white',
  };

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
      <h3 className="text-sm font-semibold text-ralph-text mb-3">Recommended Actions</h3>
      
      {/* Primary action */}
      <div className="mb-4">
        {actions.primary.href ? (
          <a
            href={actions.primary.href}
            className={`block w-full text-center py-3 px-4 rounded-lg font-medium ${variantStyles[actions.primary.variant]}`}
          >
            {actions.primary.label}
          </a>
        ) : (
          <button
            className={`w-full py-3 px-4 rounded-lg font-medium ${variantStyles[actions.primary.variant]}`}
            onClick={() => {
              // Handle refine action
              if (actions.primary.type === 'refine') {
                // This would call the refine API
                console.log('Refine clicked');
              }
            }}
          >
            {actions.primary.label}
          </button>
        )}
        <p className="text-xs text-ralph-muted mt-2 text-center">
          {actions.primary.description}
        </p>
      </div>

      {/* Secondary actions */}
      <div className="flex gap-2">
        {actions.secondary.map((action, i) => (
          <a
            key={i}
            href={action.href}
            className="flex-1 text-center py-2 px-3 bg-ralph-bg border border-ralph-border rounded-lg text-sm text-ralph-text hover:bg-ralph-card transition-colors"
          >
            {action.label}
          </a>
        ))}
      </div>

      {/* Warning if applicable */}
      {(winner.total_trades ?? 0) < 100 && (
        <div className="mt-3 p-2 bg-yellow-900/20 border border-yellow-500/30 rounded text-xs text-yellow-400">
          ⚠️ Low sample size ({winner.total_trades} trades). Results may not be statistically reliable.
        </div>
      )}
    </div>
  );
}
