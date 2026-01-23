'use client';

import { useEffect, useState } from 'react';
import { api, Winner } from '@/lib/api';

function PhaseLeaderboard({ phase, winners, loading }: { phase: number; winners: Winner[]; loading: boolean }) {
  const phaseInfo = {
    1: { name: 'Phase 1', description: '$50K Account - 90 Day Pass Rate', color: 'text-blue-400' },
    2: { name: 'Phase 2', description: '$100K Account - 90 Day Pass Rate', color: 'text-purple-400' },
    3: { name: 'Phase 3', description: '$250K Account - 365 Day Pass Rate', color: 'text-green-400' },
  }[phase] || { name: `Phase ${phase}`, description: '', color: 'text-ralph-accent' };

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-6">
      <div className="flex items-center justify-between mb-4">
        <div>
          <h2 className={`text-xl font-bold ${phaseInfo.color}`}>{phaseInfo.name}</h2>
          <p className="text-ralph-muted text-sm mt-1">{phaseInfo.description}</p>
        </div>
        <div className="text-right">
          <div className="text-2xl font-bold text-ralph-text">{winners.length}</div>
          <div className="text-ralph-muted text-xs">Strategies</div>
        </div>
      </div>

      {loading ? (
        <div className="text-center py-8 text-ralph-muted">Loading...</div>
      ) : winners.length > 0 ? (
        <div className="space-y-2">
          {winners.slice(0, 10).map((winner, idx) => (
            <div key={winner.id} className="flex items-center justify-between p-3 bg-ralph-bg rounded border border-ralph-border hover:border-ralph-accent transition-colors">
              <div className="flex items-center space-x-3">
                <div className={`text-lg font-bold ${phaseInfo.color} w-6`}>#{idx + 1}</div>
                <div>
                  <div className="font-medium text-ralph-text">
                    {winner.strategy_type_id}
                    <span className="text-ralph-muted ml-2 text-sm">
                      {winner.instrument_id.replace('.v.0', '')}
                    </span>
                  </div>
                  <div className="text-xs text-ralph-muted mt-1">
                    Sharpe: {winner.sharpe_ratio.toFixed(2)} | 
                    Contracts: {winner.apex_contracts?.toFixed(1)} | 
                    Avg Days: {winner.apex_avg_days?.toFixed(0)}
                  </div>
                  <a 
                    href={`${process.env.NEXT_PUBLIC_API_URL || 'http://69.30.247.103:4000'}/api/trades/${winner.run_id}`}
                    className="text-ralph-accent hover:underline text-xs mt-2 flex items-center"
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    <svg className="w-3 h-3 mr-1" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 16v1a3 3 0 003 3h10a3 3 0 003-3v-1m-4-4l-4 4m0 0l-4-4m4 4V4" />
                    </svg>
                    Download Trades
                  </a>
                </div>
              </div>
              <div className="text-right">
                <div className={`text-xl font-bold ${phaseInfo.color}`}>
                  {winner.apex_pass_rate ? `${(winner.apex_pass_rate * 100).toFixed(1)}%` : 'N/A'}
                </div>
                <div className="text-xs text-ralph-muted">Pass Rate</div>
              </div>
            </div>
          ))}
        </div>
      ) : (
        <div className="text-center py-8 text-ralph-muted">
          No strategies passed Phase {phase} yet. Keep searching!
        </div>
      )}
    </div>
  );
}

export default function ApexPage() {
  const [phase1Winners, setPhase1Winners] = useState<Winner[]>([]);
  const [phase2Winners, setPhase2Winners] = useState<Winner[]>([]);
  const [phase3Winners, setPhase3Winners] = useState<Winner[]>([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    async function loadData() {
      try {
        const [p1, p2, p3] = await Promise.all([
          api.apexPhase1(),
          api.apexPhase2(),
          api.apexPhase3(),
        ]);
        setPhase1Winners(p1);
        setPhase2Winners(p2);
        setPhase3Winners(p3);
      } catch (error) {
        console.error('Failed to load Apex data:', error);
      } finally {
        setLoading(false);
      }
    }
    loadData();
    
    // Refresh every 30 seconds
    const interval = setInterval(loadData, 30000);
    return () => clearInterval(interval);
  }, []);

  return (
    <div className="space-y-8">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-3xl font-bold text-ralph-text">Apex Trader Funding Leaderboards</h1>
          <p className="text-ralph-muted mt-2">
            Strategies validated against Apex evaluation criteria. Sorted by pass rate.
          </p>
        </div>
        <img src="/ralph-trading.png" alt="Ralph Trading" className="h-20 w-20 object-contain" />
      </div>

      {/* Summary Stats */}
      <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
        <div className="bg-ralph-card border border-blue-500/30 rounded-lg p-4">
          <div className="text-blue-400 text-sm font-semibold">Phase 1 ($50K)</div>
          <div className="text-3xl font-bold text-ralph-text mt-2">{phase1Winners.length}</div>
          <div className="text-ralph-muted text-sm mt-1">Passing Strategies</div>
        </div>
        <div className="bg-ralph-card border border-purple-500/30 rounded-lg p-4">
          <div className="text-purple-400 text-sm font-semibold">Phase 2 ($100K)</div>
          <div className="text-3xl font-bold text-ralph-text mt-2">{phase2Winners.length}</div>
          <div className="text-ralph-muted text-sm mt-1">Passing Strategies</div>
        </div>
        <div className="bg-ralph-card border border-green-500/30 rounded-lg p-4">
          <div className="text-green-400 text-sm font-semibold">Phase 3 ($250K)</div>
          <div className="text-3xl font-bold text-ralph-text mt-2">{phase3Winners.length}</div>
          <div className="text-ralph-muted text-sm mt-1">Passing Strategies</div>
        </div>
      </div>

      {/* Leaderboards */}
      <div className="space-y-6">
        <PhaseLeaderboard phase={1} winners={phase1Winners} loading={loading} />
        <PhaseLeaderboard phase={2} winners={phase2Winners} loading={loading} />
        <PhaseLeaderboard phase={3} winners={phase3Winners} loading={loading} />
      </div>

      {/* Info Box */}
      <div className="bg-ralph-card border border-ralph-accent/30 rounded-lg p-6">
        <h3 className="text-lg font-semibold text-ralph-accent mb-3">About Apex Evaluation</h3>
        <div className="space-y-2 text-sm text-ralph-muted">
          <p>
            <strong className="text-ralph-text">Phase 1:</strong> $50K account evaluated over 90 days. 
            Strategies must meet profit targets and drawdown limits consistently.
          </p>
          <p>
            <strong className="text-ralph-text">Phase 2:</strong> $100K account evaluated over 90 days. 
            Higher profit targets with stricter risk management requirements.
          </p>
          <p>
            <strong className="text-ralph-text">Phase 3:</strong> $250K account evaluated over 365 days. 
            Long-term consistency and risk management are critical.
          </p>
          <p className="mt-4 text-ralph-accent">
            Pass Rate (PR) represents the percentage of evaluation attempts that would pass Apex criteria 
            based on historical backtest data.
          </p>
        </div>
      </div>
    </div>
  );
}
