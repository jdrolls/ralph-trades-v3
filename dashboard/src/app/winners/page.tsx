'use client';

import { useEffect, useState } from 'react';
import { api, Winner } from '@/lib/api';

export default function WinnersPage() {
  const [winners, setWinners] = useState<Winner[]>([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    async function loadWinners() {
      try {
        const data = await api.winners();
        setWinners(data);
      } catch (error) {
        console.error('Failed to load winners:', error);
      } finally {
        setLoading(false);
      }
    }
    loadWinners();
    
    const interval = setInterval(loadWinners, 30000);
    return () => clearInterval(interval);
  }, []);

  if (loading) {
    return <div className="text-ralph-muted">Loading winners...</div>;
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-ralph-text">Winners Leaderboard</h1>
        <p className="text-ralph-muted mt-1">Strategies that passed Deflated Sharpe Ratio validation</p>
      </div>

      <div className="grid gap-4">
        {winners.length > 0 ? (
          winners.map(winner => (
            <div key={winner.id} className="bg-ralph-card border border-ralph-border rounded-lg p-6">
              <div className="flex items-start justify-between">
                <div className="flex-1">
                  <div className="flex items-center space-x-3">
                    <span className="text-xl font-bold text-ralph-text">
                      {winner.strategy_type_id}
                    </span>
                    <span className="text-ralph-muted">on</span>
                    <span className="text-lg text-ralph-accent">
                      {winner.instrument_id.replace('.v.0', '')}
                    </span>
                    <span className={`text-xs px-2 py-1 rounded ${
                      winner.status === 'deployed' ? 'bg-ralph-success/20 text-ralph-success' :
                      winner.status === 'validated' ? 'bg-ralph-accent/20 text-ralph-accent' :
                      'bg-ralph-muted/20 text-ralph-muted'
                    }`}>
                      {winner.status}
                    </span>
                  </div>
                  
                  <div className="mt-4 grid grid-cols-2 md:grid-cols-4 gap-4">
                    <div>
                      <div className="text-ralph-muted text-xs">Sharpe Ratio</div>
                      <div className="text-ralph-text text-lg font-mono">
                        {winner.sharpe_ratio.toFixed(2)}
                      </div>
                    </div>
                    <div>
                      <div className="text-ralph-muted text-xs">Deflated Sharpe</div>
                      <div className="text-ralph-accent text-lg font-mono">
                        {winner.deflated_sharpe.toFixed(2)}
                      </div>
                    </div>
                    <div>
                      <div className="text-ralph-muted text-xs">Net Profit</div>
                      <div className={`text-lg font-mono ${
                        winner.net_profit >= 0 ? 'text-ralph-success' : 'text-ralph-error'
                      }`}>
                        ${winner.net_profit.toFixed(0)}
                      </div>
                    </div>
                    <div>
                      <div className="text-ralph-muted text-xs">Trials at Discovery</div>
                      <div className="text-ralph-text text-lg font-mono">
                        {winner.trials_at_discovery}
                      </div>
                    </div>
                  </div>
                  
                  {/* Apex Metrics */}
                  {winner.apex_phase && winner.apex_pass_rate !== null && (
                    <div className="mt-4 pt-4 border-t border-ralph-border">
                      <div className="text-ralph-muted text-xs mb-2">Apex Trader Funding</div>
                      <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
                        <div>
                          <div className="text-ralph-muted text-xs">Phase</div>
                          <div className={`text-lg font-mono ${
                            winner.apex_phase === 1 ? 'text-blue-400' :
                            winner.apex_phase === 2 ? 'text-green-400' :
                            'text-purple-400'
                          }`}>
                            Phase {winner.apex_phase}
                          </div>
                        </div>
                        <div>
                          <div className="text-ralph-muted text-xs">Pass Rate</div>
                          <div className="text-ralph-accent text-lg font-mono">
                            {winner.apex_pass_rate.toFixed(1)}%
                          </div>
                        </div>
                        <div>
                          <div className="text-ralph-muted text-xs">Contracts</div>
                          <div className="text-ralph-text text-lg font-mono">
                            {winner.apex_contracts}
                          </div>
                        </div>
                        <div>
                          <div className="text-ralph-muted text-xs">Avg Days</div>
                          <div className="text-ralph-text text-lg font-mono">
                            {winner.apex_avg_days?.toFixed(1) || 'N/A'}
                          </div>
                        </div>
                      </div>
                    </div>
                  )}
                  
                  <div className="mt-4 flex items-center justify-between">
                    <details>
                      <summary className="text-ralph-muted text-sm cursor-pointer hover:text-ralph-text">
                        View Parameters
                      </summary>
                      <pre className="mt-2 text-xs text-ralph-muted bg-ralph-bg p-3 rounded overflow-x-auto">
                        {JSON.stringify(winner.parameters, null, 2)}
                      </pre>
                    </details>
                    
                    <a 
                      href={`${process.env.NEXT_PUBLIC_API_URL || 'http://69.30.247.103:4000'}/api/trades/${winner.run_id}`}
                      className="text-ralph-accent hover:text-ralph-text text-sm flex items-center bg-ralph-accent/10 px-3 py-1.5 rounded transition-colors"
                      target="_blank"
                      rel="noopener noreferrer"
                    >
                      <svg className="w-4 h-4 mr-2" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                        <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 16v1a3 3 0 003 3h10a3 3 0 003-3v-1m-4-4l-4 4m0 0l-4-4m4 4V4" />
                      </svg>
                      Download Trades (CSV)
                    </a>
                  </div>
                </div>
                
                <div className="text-ralph-muted text-xs">
                  {new Date(winner.created_at).toLocaleString()}
                </div>
              </div>
            </div>
          ))
        ) : (
          <div className="bg-ralph-card border border-ralph-border rounded-lg p-12 text-center">
            <div className="text-ralph-muted">No winners yet. Keep searching!</div>
          </div>
        )}
      </div>
    </div>
  );
}
