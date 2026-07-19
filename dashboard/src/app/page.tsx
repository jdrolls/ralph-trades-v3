'use client';

import Link from 'next/link';
import { useEffect, useState } from 'react';
import TodayCard from '@/components/TodayCard';

type EngineStatus = {
  running: boolean;
  current_task: string | null;
  last_update: string | null;
};

function relativeTime(value: string | null): string {
  if (!value) return '—';
  const timestamp = new Date(value).getTime();
  if (!Number.isFinite(timestamp)) return '—';
  const seconds = Math.max(0, Math.floor((Date.now() - timestamp) / 1000));
  if (seconds < 60) return 'just now';
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  return `${Math.floor(seconds / 86400)}d ago`;
}

export default function HomePage() {
  const [engine, setEngine] = useState<EngineStatus | null>(null);

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      try {
        const response = await fetch('/api/engine/status');
        const data: unknown = await response.json();
        if (!response.ok || !data || typeof data !== 'object') throw new Error('Invalid engine status');
        const status = data as Partial<EngineStatus>;
        if (typeof status.running !== 'boolean') throw new Error('Invalid engine status');
        if (!cancelled) setEngine({
          running: status.running,
          current_task: typeof status.current_task === 'string' ? status.current_task : null,
          last_update: typeof status.last_update === 'string' ? status.last_update : null,
        });
      } catch (error) {
        console.error('Failed to load engine status:', error);
      }
    };

    load();
    const interval = setInterval(load, 30_000);
    return () => {
      cancelled = true;
      clearInterval(interval);
    };
  }, []);

  const groups = [
    { title: 'Backtesting', href: '/discovery', subtitle: 'Discovery engine, leaderboard, learning' },
    { title: 'Live', href: '/live', subtitle: 'Positions, accounts, prop farm, risk' },
  ];

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold text-ralph-text">Home</h1>
          <p className="text-sm text-ralph-muted mt-1">Trading operations at a glance.</p>
        </div>
        <div className={`flex items-center gap-2 rounded-full border px-3 py-1.5 text-sm ${
          engine?.running ? 'border-ralph-success/40 text-ralph-success bg-ralph-success/10' : 'border-red-500/40 text-red-400 bg-red-500/10'
        }`}>
          <span className={`h-2 w-2 rounded-full ${engine?.running ? 'bg-ralph-success animate-pulse' : 'bg-red-400'}`} />
          <span>Engine: {engine?.current_task || 'Idle'}</span>
          <span className="text-ralph-muted">· {relativeTime(engine?.last_update ?? null)}</span>
        </div>
      </div>

      <TodayCard />

      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        {groups.map((group) => (
          <Link key={group.title} href={group.href} className="bg-ralph-card border border-ralph-border rounded-lg p-6 hover:border-ralph-accent/50 transition-colors group">
            <div className="text-xl font-semibold text-ralph-text group-hover:text-ralph-accent transition-colors">{group.title} →</div>
            <div className="text-sm text-ralph-muted mt-2">{group.subtitle}</div>
          </Link>
        ))}
      </div>
    </div>
  );
}
