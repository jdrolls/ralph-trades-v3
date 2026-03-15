'use client';

import { useEffect, useState } from 'react';
import { api } from '@/lib/api';

interface WorkerAllocation {
  eval_workers: number;
  pa_workers: number;
  refinement_workers: number;
  last_update: string | null;
}

const TOTAL_WORKERS = 16;

const PRESETS = [
  { name: 'Balanced', eval: 6, pa: 10, ref: 0 },
  { name: 'All Eval', eval: 16, pa: 0, ref: 0 },
  { name: 'All PA', eval: 0, pa: 16, ref: 0 },
  { name: 'PA Focus', eval: 2, pa: 14, ref: 0 },
  { name: 'Refinement', eval: 4, pa: 4, ref: 8 },
];

export default function WorkerControl() {
  const [allocation, setAllocation] = useState<WorkerAllocation | null>(null);
  const [evalWorkers, setEvalWorkers] = useState(6);
  const [paWorkers, setPaWorkers] = useState(10);
  const [refWorkers, setRefWorkers] = useState(0);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState<{ type: 'success' | 'error'; text: string } | null>(null);

  const loadData = async () => {
    try {
      const data = await api.getEngineMode();
      setAllocation(data);
      setEvalWorkers(data.eval_workers ?? 6);
      setPaWorkers(data.pa_workers ?? 10);
      setRefWorkers(data.refinement_workers ?? 0);
    } catch (error) {
      console.error('Failed to load worker allocation:', error);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    loadData();
    const interval = setInterval(loadData, 15000);
    return () => clearInterval(interval);
  }, []);

  const handleSliderChange = (type: 'eval' | 'pa' | 'ref', value: number) => {
    const current = { eval: evalWorkers, pa: paWorkers, ref: refWorkers };
    const others = Object.keys(current).filter(k => k !== type) as ('eval' | 'pa' | 'ref')[];
    const remaining = TOTAL_WORKERS - value;
    const otherTotal = others.reduce((sum, k) => sum + current[k], 0);

    if (otherTotal === 0) {
      // Distribute remaining evenly
      const each = Math.floor(remaining / 2);
      const setters = { eval: setEvalWorkers, pa: setPaWorkers, ref: setRefWorkers };
      setters[others[0]](each);
      setters[others[1]](remaining - each);
    } else {
      // Scale others proportionally
      const ratio = remaining / otherTotal;
      const setters = { eval: setEvalWorkers, pa: setPaWorkers, ref: setRefWorkers };
      let assigned = 0;
      for (let i = 0; i < others.length - 1; i++) {
        const scaled = Math.round(current[others[i]] * ratio);
        setters[others[i]](scaled);
        assigned += scaled;
      }
      setters[others[others.length - 1]](remaining - assigned);
    }

    const setters = { eval: setEvalWorkers, pa: setPaWorkers, ref: setRefWorkers };
    setters[type](value);
  };

  const applyPreset = (preset: typeof PRESETS[number]) => {
    setEvalWorkers(preset.eval);
    setPaWorkers(preset.pa);
    setRefWorkers(preset.ref);
  };

  const handleSave = async () => {
    setSaving(true);
    setMessage(null);
    try {
      await api.setWorkerAllocation({
        eval_workers: evalWorkers,
        pa_workers: paWorkers,
        refinement_workers: refWorkers,
      });
      setMessage({ type: 'success', text: `Updated: ${evalWorkers} eval, ${paWorkers} PA, ${refWorkers} refinement` });
      loadData();
    } catch (error) {
      setMessage({ type: 'error', text: 'Failed to update worker allocation' });
    } finally {
      setSaving(false);
    }
  };

  const hasChanges = allocation && (
    evalWorkers !== (allocation.eval_workers ?? 6) ||
    paWorkers !== (allocation.pa_workers ?? 10) ||
    refWorkers !== (allocation.refinement_workers ?? 0)
  );

  if (loading) {
    return <div className="bg-ralph-card rounded-lg p-4 border border-ralph-border animate-pulse h-48" />;
  }

  return (
    <div className="bg-ralph-card rounded-lg p-4 border border-ralph-border">
      <div className="flex items-center justify-between mb-4">
        <h3 className="text-sm font-semibold text-ralph-text">Worker Allocation</h3>
        <span className="text-xs text-ralph-muted">{TOTAL_WORKERS} total workers</span>
      </div>

      {/* Sliders */}
      <div className="space-y-3 mb-4">
        <div>
          <div className="flex justify-between text-xs mb-1">
            <span className="text-blue-400">Eval Discovery</span>
            <span className="text-ralph-text font-mono">{evalWorkers}</span>
          </div>
          <input
            type="range"
            min={0}
            max={TOTAL_WORKERS}
            value={evalWorkers}
            onChange={(e) => handleSliderChange('eval', parseInt(e.target.value))}
            className="w-full h-1.5 bg-ralph-border rounded-lg appearance-none cursor-pointer accent-blue-500"
          />
        </div>
        <div>
          <div className="flex justify-between text-xs mb-1">
            <span className="text-green-400">PA Discovery</span>
            <span className="text-ralph-text font-mono">{paWorkers}</span>
          </div>
          <input
            type="range"
            min={0}
            max={TOTAL_WORKERS}
            value={paWorkers}
            onChange={(e) => handleSliderChange('pa', parseInt(e.target.value))}
            className="w-full h-1.5 bg-ralph-border rounded-lg appearance-none cursor-pointer accent-green-500"
          />
        </div>
        <div>
          <div className="flex justify-between text-xs mb-1">
            <span className="text-purple-400">Refinement</span>
            <span className="text-ralph-text font-mono">{refWorkers}</span>
          </div>
          <input
            type="range"
            min={0}
            max={TOTAL_WORKERS}
            value={refWorkers}
            onChange={(e) => handleSliderChange('ref', parseInt(e.target.value))}
            className="w-full h-1.5 bg-ralph-border rounded-lg appearance-none cursor-pointer accent-purple-500"
          />
        </div>
      </div>

      {/* Visual bar */}
      <div className="flex h-3 rounded-full overflow-hidden mb-3">
        {evalWorkers > 0 && (
          <div className="bg-blue-500" style={{ width: `${(evalWorkers / TOTAL_WORKERS) * 100}%` }} />
        )}
        {paWorkers > 0 && (
          <div className="bg-green-500" style={{ width: `${(paWorkers / TOTAL_WORKERS) * 100}%` }} />
        )}
        {refWorkers > 0 && (
          <div className="bg-purple-500" style={{ width: `${(refWorkers / TOTAL_WORKERS) * 100}%` }} />
        )}
      </div>

      {/* Presets */}
      <div className="flex flex-wrap gap-1.5 mb-3">
        {PRESETS.map((preset) => (
          <button
            key={preset.name}
            onClick={() => applyPreset(preset)}
            className="px-2 py-0.5 text-xs rounded bg-ralph-border text-ralph-muted hover:bg-ralph-accent hover:text-white transition-colors"
          >
            {preset.name}
          </button>
        ))}
      </div>

      {/* Apply button */}
      {hasChanges && (
        <button
          onClick={handleSave}
          disabled={saving}
          className="w-full py-1.5 text-xs font-medium rounded bg-ralph-accent text-white hover:bg-ralph-accent/80 transition-colors disabled:opacity-50"
        >
          {saving ? 'Applying...' : 'Apply Changes'}
        </button>
      )}

      {/* Status message */}
      {message && (
        <div className={`mt-2 text-xs ${message.type === 'success' ? 'text-green-400' : 'text-red-400'}`}>
          {message.text}
        </div>
      )}
    </div>
  );
}
