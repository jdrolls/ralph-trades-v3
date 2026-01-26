'use client';

import { Winner } from '@/lib/api';

interface TrustBannerProps {
  winner: Winner;
}

interface TrustSignal {
  passed: boolean;
  label: string;
  detail?: string;
}

export default function TrustBanner({ winner }: TrustBannerProps) {
  // Calculate trust signals
  const signals: TrustSignal[] = [
    {
      passed: (winner.total_trades ?? 0) >= 100,
      label: `${winner.total_trades ?? 0} trades`,
      detail: winner.total_trades && winner.total_trades >= 100 ? 'Statistically significant' : 'Low sample size',
    },
    {
      passed: (winner.deflated_sharpe ?? 0) >= 1.0,
      label: `DSR ${winner.deflated_sharpe?.toFixed(2) ?? '-'}`,
      detail: winner.deflated_sharpe && winner.deflated_sharpe >= 1.0 ? 'Accounts for overfitting' : 'Weak edge signal',
    },
    {
      passed: (winner.robustness_score ?? 0) >= 0.7,
      label: `${((winner.robustness_score ?? 0) * 100).toFixed(0)}% robust`,
      detail: winner.robustness_score && winner.robustness_score >= 0.7 ? 'Parameters stable' : 'Potentially fragile',
    },
    {
      passed: (winner.apex_pass_rate ?? 0) >= 0.7,
      label: `${((winner.apex_pass_rate ?? 0) * 100).toFixed(0)}% pass rate`,
      detail: winner.apex_pass_rate && winner.apex_pass_rate >= 0.7 ? 'High reliability' : 'Moderate reliability',
    },
    {
      passed: (winner.profit_factor ?? 0) >= 1.5,
      label: `PF ${winner.profit_factor?.toFixed(2) ?? '-'}`,
      detail: winner.profit_factor && winner.profit_factor >= 1.5 ? 'Strong edge' : 'Marginal edge',
    },
  ];

  const passedCount = signals.filter(s => s.passed).length;
  const confidence = passedCount >= 4 ? 'HIGH' : passedCount >= 2 ? 'MODERATE' : 'LOW';
  
  const colorMap = {
    HIGH: {
      bg: 'bg-green-900/20',
      border: 'border-green-500/30',
      text: 'text-green-400',
      icon: '✓',
    },
    MODERATE: {
      bg: 'bg-yellow-900/20',
      border: 'border-yellow-500/30',
      text: 'text-yellow-400',
      icon: '◐',
    },
    LOW: {
      bg: 'bg-red-900/20',
      border: 'border-red-500/30',
      text: 'text-red-400',
      icon: '⚠',
    },
  };

  const colors = colorMap[confidence];

  // Determine recommendation
  const getRecommendation = () => {
    if (confidence === 'HIGH') {
      return {
        text: 'Ready for deployment. Strategy passes key validation checks.',
        action: 'Export NinjaScript',
      };
    }
    if (confidence === 'MODERATE') {
      return {
        text: 'Consider refinement. Some validation checks need attention.',
        action: 'Run Robustness Check',
      };
    }
    return {
      text: 'Not recommended for live trading. Multiple validation failures.',
      action: 'Review Issues',
    };
  };

  const recommendation = getRecommendation();

  return (
    <div className={`${colors.bg} ${colors.border} border rounded-lg p-4`}>
      <div className="flex flex-col md:flex-row md:items-center md:justify-between gap-3">
        <div className="flex items-start gap-3">
          <span className={`${colors.text} text-xl`}>{colors.icon}</span>
          <div>
            <div className="flex items-center gap-2">
              <span className={`${colors.text} font-semibold`}>
                {confidence} CONFIDENCE
              </span>
              <span className="text-ralph-muted text-sm">
                ({passedCount}/{signals.length} checks passed)
              </span>
            </div>
            <p className="text-sm text-ralph-muted mt-1">
              {recommendation.text}
            </p>
          </div>
        </div>
      </div>

      {/* Signal chips */}
      <div className="flex flex-wrap gap-2 mt-3">
        {signals.map((signal, i) => (
          <div
            key={i}
            className={`text-xs px-2 py-1 rounded ${
              signal.passed 
                ? 'bg-green-900/30 text-green-400' 
                : 'bg-gray-800 text-ralph-muted'
            }`}
            title={signal.detail}
          >
            {signal.passed ? '✓' : '○'} {signal.label}
          </div>
        ))}
      </div>
    </div>
  );
}

// Compact version for use in cards
export function TrustIndicator({ winner }: { winner: Winner }) {
  const passedChecks = [
    (winner.total_trades ?? 0) >= 100,
    (winner.deflated_sharpe ?? 0) >= 1.0,
    (winner.robustness_score ?? 0) >= 0.7,
    (winner.apex_pass_rate ?? 0) >= 0.7,
  ].filter(Boolean).length;

  const confidence = passedChecks >= 3 ? 'HIGH' : passedChecks >= 2 ? 'MOD' : 'LOW';
  const color = passedChecks >= 3 ? 'green' : passedChecks >= 2 ? 'yellow' : 'red';

  return (
    <span className={`text-xs px-2 py-0.5 rounded bg-${color}-900/30 text-${color}-400`}>
      {confidence}
    </span>
  );
}
