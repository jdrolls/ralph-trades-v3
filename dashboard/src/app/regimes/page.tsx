'use client';

import { useEffect, useState } from 'react';
import { api, Regime } from '@/lib/api';

export default function RegimesPage() {
  const [regimes, setRegimes] = useState<Regime[]>([]);
  const [current, setCurrent] = useState<any[]>([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    async function loadData() {
      try {
        const [regimesData, currentData] = await Promise.all([
          api.regimes(),
          api.regimesCurrent(),
        ]);
        setRegimes(regimesData);
        setCurrent(currentData);
      } catch (error) {
        console.error('Failed to load regimes:', error);
      } finally {
        setLoading(false);
      }
    }
    loadData();
  }, []);

  if (loading) {
    return <div className="text-ralph-muted">Loading regimes...</div>;
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-ralph-text">Market Regimes</h1>
        <p className="text-ralph-muted mt-1">Current market state classifications</p>
      </div>

      <div className="grid md:grid-cols-2 gap-6">
        <div className="bg-ralph-card border border-ralph-border rounded-lg p-6">
          <h2 className="text-lg font-semibold text-ralph-text mb-4">Regime Definitions</h2>
          <div className="space-y-3">
            {regimes.map(regime => (
              <div key={regime.id} className="flex items-start space-x-3">
                <div 
                  className="w-4 h-4 rounded mt-1" 
                  style={{ backgroundColor: regime.color }}
                ></div>
                <div>
                  <div className="text-ralph-text font-medium">{regime.name}</div>
                  <div className="text-ralph-muted text-sm">{regime.description}</div>
                </div>
              </div>
            ))}
          </div>
        </div>

        <div className="bg-ralph-card border border-ralph-border rounded-lg p-6">
          <h2 className="text-lg font-semibold text-ralph-text mb-4">Current Regimes</h2>
          {current.length > 0 ? (
            <div className="space-y-2">
              {current.map(c => (
                <div key={c.instrument_id} className="flex items-center justify-between py-2 border-b border-ralph-border/50">
                  <span className="text-ralph-text">{c.instrument_id.replace('.v.0', '')}</span>
                  <div className="flex items-center space-x-2">
                    <div 
                      className="w-3 h-3 rounded" 
                      style={{ backgroundColor: c.color }}
                    ></div>
                    <span className="text-ralph-muted text-sm">{c.regime_name}</span>
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <div className="text-ralph-muted text-center py-8">
              No regime data yet
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
