'use client';

import { useState } from 'react';
import { Winner } from '@/lib/api';
import { 
  STRATEGY_TOOLTIPS, 
  FAMILY_TOOLTIPS, 
  PHASE_TOOLTIPS,
  METRIC_TOOLTIPS,
  StrategyTooltip,
  FamilyTooltip 
} from '@/lib/tooltips';
import Tooltip from './Tooltip';

interface AboutStrategyProps {
  winner: Winner;
}

// Parameter descriptions for common trading parameters
const PARAMETER_DESCRIPTIONS: Record<string, { name: string; description: string; unit?: string }> = {
  tp_ticks: {
    name: 'Take Profit',
    description: 'Number of ticks from entry to target profit. Higher = larger wins but fewer hits.',
    unit: 'ticks',
  },
  sl_ticks: {
    name: 'Stop Loss',
    description: 'Number of ticks from entry before cutting losses. Lower = tighter risk management.',
    unit: 'ticks',
  },
  period: {
    name: 'Lookback Period',
    description: 'Number of bars used to calculate indicators. Longer = smoother signals, more lag.',
    unit: 'bars',
  },
  window: {
    name: 'Window Size',
    description: 'Analysis window for pattern detection. Affects signal frequency and quality.',
    unit: 'bars',
  },
  orb_minutes: {
    name: 'Opening Range',
    description: 'Minutes after market open to establish the breakout range.',
    unit: 'minutes',
  },
  fast_period: {
    name: 'Fast Period',
    description: 'Shorter moving average period. Reacts quickly to price changes.',
    unit: 'bars',
  },
  slow_period: {
    name: 'Slow Period', 
    description: 'Longer moving average period. Filters noise, shows trend.',
    unit: 'bars',
  },
  rsi_period: {
    name: 'RSI Period',
    description: 'Lookback for Relative Strength Index. Standard is 14.',
    unit: 'bars',
  },
  rsi_oversold: {
    name: 'RSI Oversold',
    description: 'Threshold for oversold condition. Below this = potential long entry.',
  },
  rsi_overbought: {
    name: 'RSI Overbought',
    description: 'Threshold for overbought condition. Above this = potential short entry.',
  },
  atr_multiplier: {
    name: 'ATR Multiplier',
    description: 'Multiplier for Average True Range in channel/band calculations.',
  },
  squeeze_length: {
    name: 'Squeeze Length',
    description: 'Minimum bars in squeeze before breakout signal is valid.',
    unit: 'bars',
  },
};

// Map instrument symbols to families
function getInstrumentFamily(symbol: string): string {
  const familyMap: Record<string, string> = {
    // Indices
    ES: 'indices', MES: 'indices', NQ: 'indices', MNQ: 'indices',
    YM: 'indices', MYM: 'indices', RTY: 'indices', M2K: 'indices',
    // Metals
    GC: 'metals', MGC: 'metals', SI: 'metals', SIL: 'metals',
    HG: 'metals', PL: 'metals',
    // Energy
    CL: 'energy', MCL: 'energy', NG: 'energy', MNG: 'energy', QM: 'energy',
    // Currencies
    '6E': 'currencies', M6E: 'currencies', '6B': 'currencies', M6B: 'currencies',
    '6J': 'currencies', '6A': 'currencies', '6C': 'currencies',
    // Rates
    ZB: 'rates', ZN: 'rates', ZF: 'rates', ZT: 'rates', UB: 'rates', SR3: 'rates',
  };
  return familyMap[symbol] || 'indices';
}

export default function AboutStrategy({ winner }: AboutStrategyProps) {
  const [expandedSection, setExpandedSection] = useState<string | null>('strategy');
  
  const strategyType = winner.strategy_type_id;
  const strategy = STRATEGY_TOOLTIPS[strategyType] as StrategyTooltip | undefined;
  const symbol = winner.instrument_symbol || winner.instrument_id.split('.')[0];
  const family = winner.instrument_family || getInstrumentFamily(symbol);
  const familyInfo = FAMILY_TOOLTIPS[family] as FamilyTooltip | undefined;
  
  const toggleSection = (section: string) => {
    setExpandedSection(expandedSection === section ? null : section);
  };

  return (
    <div className="space-y-4">
      {/* Strategy Description */}
      <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <button
          onClick={() => toggleSection('strategy')}
          className="w-full flex items-center justify-between p-4 hover:bg-ralph-bg/50 transition-colors"
        >
          <h3 className="text-sm font-semibold text-ralph-text flex items-center gap-2">
            <span className="text-ralph-accent">Strategy:</span>
            {strategy?.title || strategyType}
          </h3>
          <span className="text-ralph-muted text-xs">
            {expandedSection === 'strategy' ? '−' : '+'}
          </span>
        </button>
        
        {expandedSection === 'strategy' && (
          <div className="px-4 pb-4 border-t border-ralph-border/30">
            {strategy ? (
              <>
                <p className="text-sm text-ralph-muted mt-3 mb-4">{strategy.description}</p>

                <div className="grid grid-cols-1 md:grid-cols-2 gap-4 text-xs">
                  <div>
                    <span className="text-ralph-muted block mb-1">Category</span>
                    <span className="text-ralph-text font-medium">{strategy.category}</span>
                  </div>
                  <div>
                    <span className="text-ralph-muted block mb-1">Best For</span>
                    <span className="text-ralph-text font-medium">{strategy.bestFor.join(', ')}</span>
                  </div>
                </div>

                <div className="mt-4 space-y-3">
                  <div>
                    <span className="text-green-400 text-xs font-medium">When It Works</span>
                    <p className="text-xs text-ralph-muted mt-1">{strategy.whenItWorks}</p>
                  </div>
                  <div>
                    <span className="text-red-400 text-xs font-medium">When It Fails</span>
                    <p className="text-xs text-ralph-muted mt-1">{strategy.whenItFails}</p>
                  </div>
                </div>
              </>
            ) : (
              <p className="text-sm text-ralph-muted mt-3">
                Strategy type: <span className="text-ralph-text font-mono">{strategyType}</span>
              </p>
            )}
          </div>
        )}
      </div>

      {/* Instrument Description */}
      <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <button
          onClick={() => toggleSection('instrument')}
          className="w-full flex items-center justify-between p-4 hover:bg-ralph-bg/50 transition-colors"
        >
          <h3 className="text-sm font-semibold text-ralph-text flex items-center gap-2">
            <span className="text-ralph-accent">Instrument:</span>
            {symbol} ({familyInfo?.title || family})
          </h3>
          <span className="text-ralph-muted text-xs">
            {expandedSection === 'instrument' ? '−' : '+'}
          </span>
        </button>
        
        {expandedSection === 'instrument' && (
          <div className="px-4 pb-4 border-t border-ralph-border/30">
            <div className="grid grid-cols-2 gap-4 text-xs mt-3 mb-4">
              {winner.tick_size && (
                <div>
                  <span className="text-ralph-muted block mb-1">Tick Size</span>
                  <span className="text-ralph-text font-mono">{winner.tick_size}</span>
                </div>
              )}
              {winner.tick_value && (
                <div>
                  <span className="text-ralph-muted block mb-1">Tick Value</span>
                  <span className="text-ralph-text font-mono">${winner.tick_value}</span>
                </div>
              )}
            </div>

            {familyInfo && (
              <>
                <p className="text-sm text-ralph-muted mb-4">{familyInfo.description}</p>
                <div className="space-y-2 text-xs">
                  <div>
                    <span className="text-ralph-muted">Characteristics: </span>
                    <span className="text-ralph-text">{familyInfo.characteristics}</span>
                  </div>
                  <div>
                    <span className="text-ralph-muted">Volatility: </span>
                    <span className="text-ralph-text">{familyInfo.volatilityProfile}</span>
                  </div>
                  <div>
                    <span className="text-ralph-muted">Trading Hours: </span>
                    <span className="text-ralph-text">{familyInfo.tradingHours}</span>
                  </div>
                </div>
              </>
            )}
          </div>
        )}
      </div>

      {/* Parameters Explained */}
      <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <button
          onClick={() => toggleSection('parameters')}
          className="w-full flex items-center justify-between p-4 hover:bg-ralph-bg/50 transition-colors"
        >
          <h3 className="text-sm font-semibold text-ralph-text">
            Parameters Explained
          </h3>
          <span className="text-ralph-muted text-xs">
            {expandedSection === 'parameters' ? '−' : '+'}
          </span>
        </button>
        
        {expandedSection === 'parameters' && winner.parameters && (
          <div className="px-4 pb-4 border-t border-ralph-border/30">
            <div className="mt-3 space-y-3">
              {Object.entries(winner.parameters).map(([key, value]) => {
                const paramInfo = PARAMETER_DESCRIPTIONS[key];
                const schemaInfo = winner.parameter_schema?.[key];
                
                return (
                  <div key={key} className="border-b border-ralph-border/20 pb-2 last:border-0">
                    <div className="flex justify-between items-start">
                      <div className="flex-1">
                        <div className="flex items-center gap-2">
                          <span className="text-sm text-ralph-text font-medium">
                            {paramInfo?.name || key}
                          </span>
                          <span className="text-sm text-ralph-accent font-mono font-bold">
                            {String(value)}{paramInfo?.unit ? ` ${paramInfo.unit}` : ''}
                          </span>
                        </div>
                        {paramInfo && (
                          <p className="text-xs text-ralph-muted mt-1">{paramInfo.description}</p>
                        )}
                        {schemaInfo && (
                          <p className="text-xs text-ralph-muted/70 mt-1">
                            Range: {schemaInfo.min} - {schemaInfo.max}
                          </p>
                        )}
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        )}
      </div>

      {/* V5 Scoring Breakdown — #774: framed as the discovery stage of the gate
          pipeline, not the strategy's whole story. */}
      <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <button
          onClick={() => toggleSection('apex')}
          className="w-full flex items-center justify-between p-4 hover:bg-ralph-bg/50 transition-colors"
        >
          <div className="flex flex-col items-start">
            <h3 className="text-sm font-semibold text-ralph-text">
              Discovery Scoring (V5)
            </h3>
            <span className="text-[11px] text-ralph-muted/70">
              How this strategy was first surfaced — one stage of the gate pipeline.
            </span>
          </div>
          <span className="text-ralph-muted text-xs">
            {expandedSection === 'apex' ? '−' : '+'}
          </span>
        </button>

        {expandedSection === 'apex' && (
          <div className="px-4 pb-4 border-t border-ralph-border/30">
            <div className="mt-3 space-y-4">
              {/* V5 Formula */}
              <div className="bg-ralph-bg rounded-lg p-3 text-center">
                <span className="text-xs text-ralph-muted">V5 Score = </span>
                <span className="text-xs text-blue-400 font-mono">60% Edge</span>
                <span className="text-xs text-ralph-muted"> + </span>
                <span className="text-xs text-green-400 font-mono">30% PA</span>
                <span className="text-xs text-ralph-muted"> + </span>
                <span className="text-xs text-purple-400 font-mono">10% Eval</span>
                <span className="text-xs text-ralph-muted"> (× Apex filter)</span>
              </div>

              {([
                {
                  key: 'phase1' as const,
                  label: 'Eval Pass Rate',
                  getScore: () => winner.phase1_score,
                  getAvgDays: () => winner.apex_phase1_avg_days,
                  threshold: 50,
                  format: (s: number) => `${s.toFixed(0)}%`,
                },
                {
                  key: 'phase2' as const,
                  label: 'PA Survival Rate',
                  getScore: () => winner.phase2_score,
                  getAvgDays: () => winner.apex_phase2_avg_days,
                  threshold: 30,
                  format: (s: number) => `${s.toFixed(1)}%`,
                },
                {
                  key: 'phase3' as const,
                  label: 'Payout Cycles',
                  getScore: () => winner.phase3_score,
                  getAvgDays: () => winner.apex_phase3_avg_days,
                  threshold: 10,
                  format: (s: number) => `${(s / 10).toFixed(1)} cycles`,
                },
              ]).map(({ key, label, getScore, getAvgDays, threshold, format }) => {
                const phase = PHASE_TOOLTIPS[key];
                const score = getScore();
                const avgDays = getAvgDays();
                const passed = score !== null && score !== undefined && score >= threshold;

                return (
                  <div key={key} className="border-b border-ralph-border/20 pb-3 last:border-0">
                    <div className="flex items-center justify-between mb-2">
                      <span className={`text-sm font-medium ${passed ? 'text-green-400' : 'text-ralph-muted'}`}>
                        {passed ? '✓' : '○'} {label}
                      </span>
                      <span className={`text-sm font-mono ${passed ? 'text-green-400' : 'text-ralph-muted'}`}>
                        {score != null ? format(score) : '-'}
                      </span>
                    </div>
                    <p className="text-xs text-ralph-muted mb-2">{phase.description}</p>
                    <div className="flex flex-wrap gap-2 text-xs">
                      <span className="px-2 py-0.5 bg-ralph-bg rounded text-ralph-muted">
                        {phase.target}
                      </span>
                      {avgDays != null && (
                        <span className="px-2 py-0.5 bg-ralph-bg rounded text-ralph-muted">
                          Avg: {avgDays.toFixed(0)} days
                        </span>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
