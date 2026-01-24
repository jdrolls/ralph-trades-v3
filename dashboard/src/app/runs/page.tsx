'use client';

import { useEffect, useState } from 'react';
import { api, Run } from '@/lib/api';

export default function RunsPage() {
  const [runs, setRuns] = useState<Run[]>([]);
  const [loading, setLoading] = useState(true);
  const [filter, setFilter] = useState<'all' | 'passed' | 'failed'>('all');

  useEffect(() => {
    async function loadRuns() {
      try {
        const data = await api.runs({ limit: 100 });
        setRuns(data.runs);
      } catch (error) {
        console.error('Failed to load runs:', error);
      } finally {
        setLoading(false);
      }
    }
    loadRuns();
  }, []);

  const filteredRuns = runs.filter(run => {
    if (filter === 'passed') return run.passed_filter;
    if (filter === 'failed') return !run.passed_filter;
    return true;
  });

  if (loading) {
    return <div className="text-ralph-muted">Loading runs...</div>;
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-ralph-text">Run History</h1>
          <p className="text-ralph-muted mt-1">All backtest executions</p>
        </div>
        
        <div className="flex space-x-2">
          <button
            onClick={() => setFilter('all')}
            className={`px-4 py-2 rounded text-sm ${
              filter === 'all' 
                ? 'bg-ralph-accent text-white' 
                : 'bg-ralph-card text-ralph-muted border border-ralph-border'
            }`}
          >
            All ({runs.length})
          </button>
          <button
            onClick={() => setFilter('passed')}
            className={`px-4 py-2 rounded text-sm ${
              filter === 'passed' 
                ? 'bg-ralph-success text-white' 
                : 'bg-ralph-card text-ralph-muted border border-ralph-border'
            }`}
          >
            Passed ({runs.filter(r => r.passed_filter).length})
          </button>
          <button
            onClick={() => setFilter('failed')}
            className={`px-4 py-2 rounded text-sm ${
              filter === 'failed' 
                ? 'bg-ralph-error text-white' 
                : 'bg-ralph-card text-ralph-muted border border-ralph-border'
            }`}
          >
            Failed ({runs.filter(r => !r.passed_filter).length})
          </button>
        </div>
      </div>

      <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <table className="w-full text-sm">
          <thead className="border-b border-ralph-border">
            <tr className="text-left text-ralph-muted">
              <th className="px-4 py-3">Time</th>
              <th className="px-4 py-3">Strategy</th>
              <th className="px-4 py-3">Instrument</th>
              <th className="px-4 py-3 text-right">Score</th>
              <th className="px-4 py-3 text-right">Sharpe</th>
              <th className="px-4 py-3 text-right">Profit</th>
              <th className="px-4 py-3 text-right">Trades</th>
              <th className="px-4 py-3">Status</th>
            </tr>
          </thead>
          <tbody>
            {filteredRuns.map(run => (
              <tr key={run.id} className="border-b border-ralph-border/50 hover:bg-ralph-border/20">
                <td className="px-4 py-3 text-ralph-muted">
                  {new Date(run.run_timestamp).toLocaleTimeString()}
                </td>
                <td className="px-4 py-3 text-ralph-text font-mono">{run.strategy_type_id}</td>
                <td className="px-4 py-3 text-ralph-text">{run.instrument_id.replace('.v.0', '')}</td>
                <td className="px-4 py-3 text-right font-mono text-ralph-accent">
                  {run.apex_potential_score?.toFixed(1) || '-'}
                </td>
                <td className={`px-4 py-3 text-right font-mono ${
                  run.sharpe_ratio >= 1.5 ? 'text-ralph-success' : 
                  run.sharpe_ratio >= 0 ? 'text-ralph-text' : 'text-ralph-error'
                }`}>
                  {run.sharpe_ratio.toFixed(2)}
                </td>
                <td className={`px-4 py-3 text-right font-mono ${
                  run.net_profit >= 0 ? 'text-ralph-success' : 'text-ralph-error'
                }`}>
                  ${run.net_profit.toFixed(0)}
                </td>
                <td className="px-4 py-3 text-right text-ralph-text font-mono">
                  {run.total_trades}
                </td>
                <td className="px-4 py-3">
                  {run.passed_filter ? (
                    <span className="text-ralph-success text-xs">✓ PASSED</span>
                  ) : (
                    <span className="text-ralph-muted text-xs">{run.failure_reason}</span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
