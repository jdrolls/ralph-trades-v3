'use client';

import { useEffect, useState } from 'react';
import { api, Stats, Winner } from '@/lib/api';
import PerformanceChart from '@/components/PerformanceChart';

function StatCard({ label, value, subValue }: { label: string; value: string | number; subValue?: string }) {
  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
      <div className="text-ralph-muted text-xs uppercase tracking-wide">{label}</div>
      <div className="text-2xl font-bold text-ralph-text mt-1">{value}</div>
      {subValue && <div className="text-ralph-muted text-sm mt-1">{subValue}</div>}
    </div>
  );
}

export default function Dashboard() {
  const [stats, setStats] = useState<Stats | null>(null);
  const [winners, setWinners] = useState<Winner[]>([]);
  const [engineStatus, setEngineStatus] = useState<{ running: boolean; current_task?: string }>({ running: false });
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    async function loadData() {
      try {
        const results = await Promise.allSettled([
          api.stats(),
          api.winners(),
          fetch(`${process.env.NEXT_PUBLIC_API_URL || 'http://localhost:4000'}/api/engine/status`).then(r => r.json())
        ]);
        
        if (results[0].status === 'fulfilled') setStats(results[0].value);
        if (results[1].status === 'fulfilled') setWinners(results[1].value.slice(0, 5));
        if (results[2].status === 'fulfilled') setEngineStatus(results[2].value);
      } catch (error) {
        console.error('Failed to load data:', error);
      } finally {
        setLoading(false);
      }
    }
    loadData();
    
    // Refresh every 5 seconds for status updates
    const interval = setInterval(loadData, 5000);
    return () => clearInterval(interval);
  }, []);

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="text-ralph-muted">Loading...</div>
      </div>
    );
  }

  return (
    <div className="space-y-8">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-ralph-text">Dashboard</h1>
          <p className="text-ralph-muted mt-1">Real-time Strategy Discovery & Validation</p>
        </div>
      </div>

      {/* Stats Grid */}
      <div className="grid grid-cols-2 md:grid-cols-5 gap-4">
        <StatCard 
          label="Total Runs" 
          value={parseInt(String(stats?.total_runs || 0)).toLocaleString()}
          subValue={`+${stats?.runs_today || 0} today`}
        />
        <StatCard 
          label="Phase 1 (Sprint)" 
          value={stats?.apex_phase1_pass_rate ? `${(stats.apex_phase1_pass_rate * 100).toFixed(1)}%` : 'N/A'}
          subValue="Pass Rate"
        />
        <StatCard 
          label="Phase 2 (PA)" 
          value={stats?.apex_phase2_pass_rate ? `${(stats.apex_phase2_pass_rate * 100).toFixed(1)}%` : 'N/A'}
          subValue="Pass Rate"
        />
        <StatCard 
          label="Phase 3 (Income)" 
          value={stats?.apex_phase3_pass_rate ? `${(stats.apex_phase3_pass_rate * 100).toFixed(1)}%` : 'N/A'}
          subValue="Survival Rate"
        />
        <StatCard 
          label="Winners Found" 
          value={parseInt(String(stats?.apex_winners || 0)).toLocaleString()}
          subValue="Apex Validated"
        />
      </div>

      {/* Main Content */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-8">
        {/* Performance Chart */}
        <div className="lg:col-span-2">
          <PerformanceChart />
        </div>

        {/* Right Column: Engine Status & Recent Winners */}
        <div className="space-y-6">
          {/* Active Strategies */}
          <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
            <h2 className="text-lg font-semibold text-ralph-text mb-4">Engine Activity</h2>
            
            <div className="space-y-3">
              <div>
                <div className="flex justify-between text-sm mb-1">
                  <span className="text-ralph-text">Status</span>
                  <span className={engineStatus.running ? "text-ralph-success" : "text-ralph-error"}>
                    {engineStatus.running ? "Running" : "Stopped"}
                  </span>
                </div>
                {engineStatus.running && (
                  <div className="w-full bg-gray-700 rounded-full h-2 overflow-hidden relative">
                    <div className="bg-ralph-accent h-2 rounded-full absolute w-1/3 animate-[shimmer_1.5s_infinite]"></div>
                  </div>
                )}
              </div>
              
              <div className="bg-ralph-bg p-3 rounded text-xs font-mono text-ralph-muted break-all">
                {engineStatus.current_task || "Idle"}
              </div>
            </div>
          </div>

          {/* Recent Winners */}
          <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
            <h2 className="text-lg font-semibold text-ralph-text mb-4">Recent Winners</h2>
            
            {winners.length > 0 ? (
              <div className="space-y-3">
                {winners.map(winner => (
                  <div key={winner.id} className="border border-ralph-border rounded p-3 hover:bg-ralph-bg transition-colors">
                    <div className="flex justify-between items-start">
                      <div>
                        <div className="text-ralph-text font-medium text-sm">
                          {winner.strategy_type_id}
                        </div>
                        <div className="text-ralph-muted text-xs">
                          {winner.instrument_id.replace('.v.0', '')}
                        </div>
                      </div>
                      {winner.apex_phase && (
                        <span className={`text-xs px-2 py-0.5 rounded font-mono ${
                          winner.apex_phase === 1 ? 'bg-blue-900/30 text-blue-400' :
                          winner.apex_phase === 2 ? 'bg-green-900/30 text-green-400' :
                          'bg-purple-900/30 text-purple-400'
                        }`}>
                          P{winner.apex_phase}
                        </span>
                      )}
                    </div>
                    <div className="mt-2 flex justify-between text-xs">
                      <div className="flex space-x-3">
                        <span className="text-ralph-muted">Score: <span className="text-ralph-accent">{winner.apex_potential_score?.toFixed(0) || '-'}</span></span>
                        <span className="text-ralph-muted">Pass: <span className="text-ralph-text">{(winner.apex_pass_rate! * 100).toFixed(0)}%</span></span>
                      </div>
                      <span className="text-ralph-success font-mono">+${winner.net_profit?.toLocaleString(undefined, {maximumFractionDigits: 0})}</span>
                    </div>
                  </div>
                ))}
              </div>
            ) : (
              <div className="text-ralph-muted text-center py-4 text-sm">
                No winners yet
              </div>
            )}
            
            <a href="/winners" className="block text-center text-ralph-accent text-sm mt-4 hover:underline">
              View Leaderboard →
            </a>
          </div>
        </div>
      </div>
    </div>
  );
}
