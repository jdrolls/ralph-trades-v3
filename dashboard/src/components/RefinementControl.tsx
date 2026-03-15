'use client';

import { useEffect, useState } from 'react';
import { api } from '@/lib/api';

interface RefinementStats {
  pending: number;
  in_progress: number;
  completed: number;
  skipped: number;
  avg_improvement: number;
  avg_robustness: number;
}

interface EngineMode {
  mode?: 'discovery' | 'refinement';
  eval_workers: number;
  pa_workers: number;
  discovery_workers?: number;
  refinement_workers: number;
  last_update: string | null;
  started_at?: string;
}

export default function RefinementControl() {
  const [stats, setStats] = useState<RefinementStats | null>(null);
  const [mode, setMode] = useState<EngineMode | null>(null);
  const [loading, setLoading] = useState(true);
  const [actionLoading, setActionLoading] = useState(false);
  const [message, setMessage] = useState<{ type: 'success' | 'error'; text: string } | null>(null);

  const loadData = async () => {
    try {
      const [statsData, modeData] = await Promise.all([
        api.refinementStats(),
        api.getEngineMode(),
      ]);
      setStats(statsData);
      setMode(modeData);
    } catch (error) {
      console.error('Failed to load refinement data:', error);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    loadData();
    const interval = setInterval(loadData, 10000); // Refresh every 10s
    return () => clearInterval(interval);
  }, []);

  const handleStartRefinement = async () => {
    setActionLoading(true);
    setMessage(null);
    try {
      // Let the API use its defaults (4 discovery + 12 refinement = 16 total)
      const result = await api.startRefinement({});
      if (result.success) {
        setMessage({ type: 'success', text: 'Refinement mode started. Workers adjusting...' });
        await loadData();
      } else {
        setMessage({ type: 'error', text: 'Failed to start refinement' });
      }
    } catch (error) {
      setMessage({ type: 'error', text: String(error) });
    } finally {
      setActionLoading(false);
    }
  };

  const handleStopRefinement = async () => {
    setActionLoading(true);
    setMessage(null);
    try {
      // Let the API use its default (16 discovery workers)
      const result = await api.stopRefinement({});
      if (result.success) {
        setMessage({ type: 'success', text: 'Discovery mode resumed. Workers adjusting...' });
        await loadData();
      } else {
        setMessage({ type: 'error', text: 'Failed to stop refinement' });
      }
    } catch (error) {
      setMessage({ type: 'error', text: String(error) });
    } finally {
      setActionLoading(false);
    }
  };

  if (loading) {
    return (
      <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
        <div className="text-ralph-muted text-sm">Loading refinement status...</div>
      </div>
    );
  }

  const isRefinementMode = mode?.mode === 'refinement';
  const total = (stats?.pending || 0) + (stats?.in_progress || 0) + (stats?.completed || 0);
  const progressPct = total > 0 ? ((stats?.completed || 0) / total) * 100 : 0;

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
      <div className="flex items-center justify-between mb-4">
        <div className="flex items-center gap-3">
          <h2 className="text-lg font-semibold text-ralph-text">Robustness Validation</h2>
          <span className={`px-2 py-0.5 rounded text-xs font-medium ${
            isRefinementMode 
              ? 'bg-purple-900/50 text-purple-300' 
              : 'bg-blue-900/50 text-blue-300'
          }`}>
            {isRefinementMode ? 'Refinement Mode' : 'Discovery Mode'}
          </span>
        </div>
        
        {isRefinementMode ? (
          <button
            onClick={handleStopRefinement}
            disabled={actionLoading}
            className="px-4 py-2 bg-gray-700 hover:bg-gray-600 disabled:bg-gray-800 
                     text-white text-sm rounded transition-colors disabled:cursor-not-allowed"
          >
            {actionLoading ? 'Stopping...' : 'Stop Refinement'}
          </button>
        ) : (
          <button
            onClick={handleStartRefinement}
            disabled={actionLoading || (stats?.pending || 0) === 0}
            className="px-4 py-2 bg-purple-600 hover:bg-purple-500 disabled:bg-gray-700 
                     text-white text-sm rounded transition-colors disabled:cursor-not-allowed"
          >
            {actionLoading ? 'Starting...' : `Start Refinement (${stats?.pending || 0} pending)`}
          </button>
        )}
      </div>

      {/* Stats Grid */}
      <div className="grid grid-cols-4 gap-4 mb-4">
        <div className="text-center">
          <div className="text-2xl font-bold text-yellow-400">{stats?.pending || 0}</div>
          <div className="text-xs text-ralph-muted">Pending</div>
        </div>
        <div className="text-center">
          <div className="text-2xl font-bold text-blue-400">{stats?.in_progress || 0}</div>
          <div className="text-xs text-ralph-muted">In Progress</div>
        </div>
        <div className="text-center">
          <div className="text-2xl font-bold text-green-400">{stats?.completed || 0}</div>
          <div className="text-xs text-ralph-muted">Completed</div>
        </div>
        <div className="text-center">
          <div className="text-2xl font-bold text-ralph-accent">
            {stats?.avg_robustness ? `${(stats.avg_robustness * 100).toFixed(0)}%` : '-'}
          </div>
          <div className="text-xs text-ralph-muted">Avg Robustness</div>
        </div>
      </div>

      {/* Progress Bar */}
      {total > 0 && (
        <div className="mb-4">
          <div className="flex justify-between text-xs text-ralph-muted mb-1">
            <span>Progress</span>
            <span>{progressPct.toFixed(1)}% complete</span>
          </div>
          <div className="h-2 bg-ralph-bg rounded-full overflow-hidden">
            <div 
              className="h-full bg-gradient-to-r from-green-500 to-green-400 transition-all duration-500"
              style={{ width: `${progressPct}%` }}
            />
          </div>
        </div>
      )}

      {/* Worker Status */}
      {mode && (
        <div className="flex items-center gap-4 text-xs text-ralph-muted">
          <span>Workers:</span>
          <span className="flex items-center gap-1">
            <span className="w-2 h-2 rounded-full bg-blue-400"></span>
            {mode.eval_workers ?? mode.discovery_workers ?? 0} Eval
          </span>
          <span className="flex items-center gap-1">
            <span className="w-2 h-2 rounded-full bg-green-400"></span>
            {mode.pa_workers ?? 0} PA
          </span>
          <span className="flex items-center gap-1">
            <span className="w-2 h-2 rounded-full bg-purple-400"></span>
            {mode.refinement_workers} Ref
          </span>
        </div>
      )}

      {/* Message */}
      {message && (
        <div className={`mt-3 p-2 rounded text-sm ${
          message.type === 'success' 
            ? 'bg-green-900/30 text-green-400' 
            : 'bg-red-900/30 text-red-400'
        }`}>
          {message.text}
        </div>
      )}

      {/* Info Text */}
      <div className="mt-4 text-xs text-ralph-muted">
        <p>
          <strong>Refinement mode</strong> validates pending winners by testing parameter sensitivity.
          Discovery workers are reduced to 4 to free CPU for refinement.
        </p>
      </div>
    </div>
  );
}
