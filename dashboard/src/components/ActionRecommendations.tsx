'use client';

import { useState } from 'react';
import { Winner, api } from '@/lib/api';

interface ActionRecommendationsProps {
  winner: Winner;
  apiUrl: string;
  onRefineSuccess?: () => void;
}

export default function ActionRecommendations({ winner, apiUrl, onRefineSuccess }: ActionRecommendationsProps) {
  const [refineLoading, setRefineLoading] = useState(false);
  const [refineError, setRefineError] = useState<string | null>(null);
  const [refineSuccess, setRefineSuccess] = useState(false);

  // Determine validation state
  const refinementStatus = winner.refinement_status;
  const robustnessScore = winner.robustness_score ?? 0;
  const trades = winner.total_trades ?? 0;
  const passRate = winner.apex_pass_rate ?? 0;

  // Whether robustness check can/should be run
  const needsRobustness = !refinementStatus || refinementStatus === 'skipped' || refinementStatus === 'pending';
  const isRefining = refinementStatus === 'in_progress';
  const isRefined = refinementStatus === 'completed';

  async function handleRunRobustness() {
    setRefineLoading(true);
    setRefineError(null);
    try {
      await api.refineWinner(winner.id);
      setRefineSuccess(true);
      if (onRefineSuccess) {
        onRefineSuccess();
      }
    } catch (error) {
      setRefineError('Failed to queue robustness check. Please try again.');
      console.error('Failed to queue refinement:', error);
    } finally {
      setRefineLoading(false);
    }
  }

  // Get validation status display
  const getValidationStatus = () => {
    if (refineSuccess) {
      return {
        icon: '⏳',
        title: 'Queued for robustness check',
        description: 'The strategy has been added to the refinement queue. This page will update when complete.',
        color: 'blue',
      };
    }
    if (isRefining) {
      return {
        icon: '🔄',
        title: 'Robustness check in progress',
        description: 'Currently testing parameter stability. Results will appear when complete.',
        color: 'blue',
      };
    }
    if (isRefined && robustnessScore >= 0.7) {
      return {
        icon: '✅',
        title: 'Robustness validated',
        description: `Strategy passed with ${(robustnessScore * 100).toFixed(0)}% stability score.`,
        color: 'green',
      };
    }
    if (isRefined && robustnessScore < 0.7) {
      return {
        icon: '⚠️',
        title: 'Robustness concerns detected',
        description: `Strategy scored ${(robustnessScore * 100).toFixed(0)}% - may be sensitive to parameter changes.`,
        color: 'yellow',
      };
    }
    // Default: needs robustness check
    return {
      icon: '🔬',
      title: 'Robustness check recommended',
      description: 'Test parameter stability before deployment to help prevent curve-fitting.',
      color: 'amber',
    };
  };

  const validation = getValidationStatus();

  // Color mappings for validation status
  const colorMap = {
    amber: {
      bg: 'bg-amber-900/20',
      border: 'border-amber-600/30',
      text: 'text-amber-400',
      button: 'bg-amber-600 hover:bg-amber-500 text-white',
    },
    blue: {
      bg: 'bg-blue-900/20',
      border: 'border-blue-600/30',
      text: 'text-blue-400',
      button: 'bg-blue-600 hover:bg-blue-500 text-white',
    },
    green: {
      bg: 'bg-green-900/20',
      border: 'border-green-600/30',
      text: 'text-green-400',
      button: 'bg-green-600 hover:bg-green-500 text-white',
    },
    yellow: {
      bg: 'bg-yellow-900/20',
      border: 'border-yellow-600/30',
      text: 'text-yellow-400',
      button: 'bg-yellow-600 hover:bg-yellow-500 text-white',
    },
  };

  const colors = colorMap[validation.color as keyof typeof colorMap];

  return (
    <div className="space-y-4">
      {/* Strategy Actions - Always visible */}
      <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
        <h3 className="text-sm font-semibold text-ralph-text mb-3">Strategy Actions</h3>
        
        {/* Primary action row: Export NinjaScript */}
        <div className="flex gap-2 mb-2">
          <a
            href={`${apiUrl}/api/export/ninjascript/${winner.id}`}
            className="flex-1 flex items-center justify-center gap-2 py-2.5 px-4 bg-ralph-accent hover:bg-ralph-accent/80 text-white rounded-lg font-medium transition-colors"
          >
            <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 16v1a3 3 0 003 3h10a3 3 0 003-3v-1m-4-4l-4 4m0 0l-4-4m4 4V4" />
            </svg>
            Export NinjaScript
          </a>
        </div>
        
        {/* Secondary action row: Report + Trades CSV */}
        <div className="flex gap-2 mb-3">
          <a
            href={`${apiUrl}/api/export/report/${winner.id}`}
            className="flex-1 flex items-center justify-center gap-2 py-2 px-3 bg-ralph-bg border border-ralph-border hover:bg-ralph-card text-ralph-text rounded-lg text-sm font-medium transition-colors"
          >
            <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 12h6m-6 4h6m2 5H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z" />
            </svg>
            Report
          </a>
          <a
            href={`${apiUrl}/api/export/trades/${winner.id}`}
            className="flex-1 flex items-center justify-center gap-2 py-2 px-3 bg-ralph-bg border border-ralph-border hover:bg-ralph-card text-ralph-text rounded-lg text-sm font-medium transition-colors"
          >
            <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M3 10h18M3 14h18m-9-4v8m-7 0h14a2 2 0 002-2V8a2 2 0 00-2-2H5a2 2 0 00-2 2v8a2 2 0 002 2z" />
            </svg>
            Trades CSV
          </a>
        </div>

        {/* Confidence info */}
        {passRate >= 0.7 && robustnessScore >= 0.7 && trades >= 100 && (
          <div className="p-2 bg-green-900/20 border border-green-600/30 rounded text-xs text-green-400 text-center">
            High confidence strategy - validated and ready for live trading
          </div>
        )}
      </div>

      {/* Validation Status - Separate section */}
      <div className={`${colors.bg} border ${colors.border} rounded-lg p-4`}>
        <div className="flex items-start gap-3">
          <span className="text-xl">{validation.icon}</span>
          <div className="flex-1">
            <h4 className={`text-sm font-semibold ${colors.text}`}>{validation.title}</h4>
            <p className="text-xs text-ralph-muted mt-1">{validation.description}</p>
            
            {/* Robustness check button - only show if needed */}
            {needsRobustness && !refineSuccess && (
              <button
                onClick={handleRunRobustness}
                disabled={refineLoading}
                className={`mt-3 w-full flex items-center justify-center gap-2 py-2.5 px-4 ${colors.button} rounded-lg font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed`}
              >
                {refineLoading ? (
                  <>
                    <div className="w-4 h-4 border-2 border-white border-t-transparent rounded-full animate-spin" />
                    Queuing...
                  </>
                ) : (
                  <>
                    <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9.663 17h4.673M12 3v1m6.364 1.636l-.707.707M21 12h-1M4 12H3m3.343-5.657l-.707-.707m2.828 9.9a5 5 0 117.072 0l-.548.547A3.374 3.374 0 0014 18.469V19a2 2 0 11-4 0v-.531c0-.895-.356-1.754-.988-2.386l-.548-.547z" />
                    </svg>
                    Run Robustness Check
                  </>
                )}
              </button>
            )}

            {/* Error message */}
            {refineError && (
              <div className="mt-2 p-2 bg-red-900/30 border border-red-600/30 rounded text-xs text-red-400">
                {refineError}
              </div>
            )}

            {/* Show robustness score if refined */}
            {isRefined && (
              <div className="mt-3 flex items-center gap-2">
                <span className="text-xs text-ralph-muted">Robustness Score:</span>
                <div className="flex-1 h-2 bg-gray-800 rounded-full overflow-hidden">
                  <div
                    className={`h-full transition-all duration-500 ${
                      robustnessScore >= 0.7 ? 'bg-green-500' : robustnessScore >= 0.5 ? 'bg-yellow-500' : 'bg-red-500'
                    }`}
                    style={{ width: `${robustnessScore * 100}%` }}
                  />
                </div>
                <span className={`text-xs font-mono ${colors.text}`}>
                  {(robustnessScore * 100).toFixed(0)}%
                </span>
              </div>
            )}
          </div>
        </div>
      </div>

      {/* Warning if low sample size */}
      {trades < 100 && (
        <div className="p-2 bg-yellow-900/20 border border-yellow-500/30 rounded text-xs text-yellow-400">
          Low sample size ({trades} trades). Results may not be statistically reliable.
        </div>
      )}
    </div>
  );
}
