'use client';

import { useEffect, useState, useCallback } from 'react';
import Link from 'next/link';
import { api, LivePosition, LiveOrderEntry } from '@/lib/api';

export default function PositionMonitor() {
  const [positions, setPositions] = useState<LivePosition[]>([]);
  const [orders, setOrders] = useState<LiveOrderEntry[]>([]);
  const [loading, setLoading] = useState(true);

  const fetchData = useCallback(async () => {
    try {
      const [pos, ord] = await Promise.all([
        api.livePositions(),
        api.liveOrders(50),
      ]);
      setPositions(pos);
      setOrders(ord);
    } catch (error) {
      console.error('Failed to fetch position data:', error);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchData();
    const interval = setInterval(fetchData, 5000);
    return () => clearInterval(interval);
  }, [fetchData]);

  const handleFlatten = async (positionId: number) => {
    if (!confirm('Flatten this position? This will close it at market.')) return;
    try {
      await api.liveFlattenPosition(positionId);
      await fetchData();
    } catch (error) {
      console.error('Failed to flatten:', error);
    }
  };

  if (loading) return <div className="text-ralph-muted">Loading positions...</div>;

  return (
    <div className="space-y-6">
      <div>
        <Link href="/live" className="text-sm text-ralph-muted hover:text-ralph-accent mb-1 inline-block">&larr; Back to Live</Link>
        <h1 className="text-2xl font-bold text-ralph-text">Position Monitor</h1>
      </div>

      {/* Open Positions */}
      <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <div className="px-4 py-3 border-b border-ralph-border">
          <h2 className="text-lg font-semibold text-ralph-text">Open Positions ({positions.length})</h2>
        </div>
        {positions.length === 0 ? (
          <div className="p-6 text-center text-ralph-muted">No open positions</div>
        ) : (
          <table className="w-full text-sm">
            <thead>
              <tr className="text-left text-ralph-muted border-b border-ralph-border">
                <th className="px-4 py-2">Strategy</th>
                <th className="px-4 py-2">Symbol</th>
                <th className="px-4 py-2 text-right">Qty</th>
                <th className="px-4 py-2 text-right">Entry</th>
                <th className="px-4 py-2 text-right">Current</th>
                <th className="px-4 py-2 text-right">Unrealized P&L</th>
                <th className="px-4 py-2">Opened</th>
                <th className="px-4 py-2 text-right">Actions</th>
              </tr>
            </thead>
            <tbody>
              {positions.map((p) => (
                <tr key={p.id} className="border-b border-ralph-border/50">
                  <td className="px-4 py-2 font-medium text-ralph-text">{p.winner_name}</td>
                  <td className="px-4 py-2 text-ralph-muted">{p.contract_symbol}</td>
                  <td className="px-4 py-2 text-right font-mono">
                    <span className={p.quantity > 0 ? 'text-ralph-success' : 'text-red-400'}>
                      {p.quantity > 0 ? `+${p.quantity}` : p.quantity}
                    </span>
                  </td>
                  <td className="px-4 py-2 text-right font-mono">{p.avg_entry_price?.toFixed(2)}</td>
                  <td className="px-4 py-2 text-right font-mono">{p.current_price?.toFixed(2) || '—'}</td>
                  <td className="px-4 py-2 text-right font-mono">
                    <span className={(p.unrealized_pnl || 0) >= 0 ? 'text-ralph-success' : 'text-red-400'}>
                      ${(p.unrealized_pnl || 0).toFixed(2)}
                    </span>
                  </td>
                  <td className="px-4 py-2 text-ralph-muted text-xs">
                    {new Date(p.opened_at).toLocaleString()}
                  </td>
                  <td className="px-4 py-2 text-right">
                    <button
                      onClick={() => handleFlatten(p.id)}
                      className="px-2 py-1 text-xs text-red-400 border border-red-400/30 rounded hover:bg-red-400/10"
                    >
                      Flatten
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

      {/* Order History */}
      <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <div className="px-4 py-3 border-b border-ralph-border">
          <h2 className="text-lg font-semibold text-ralph-text">Recent Orders</h2>
        </div>
        {orders.length === 0 ? (
          <div className="p-6 text-center text-ralph-muted">No orders yet</div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="text-left text-ralph-muted border-b border-ralph-border">
                  <th className="px-4 py-2">Time</th>
                  <th className="px-4 py-2">Strategy</th>
                  <th className="px-4 py-2">Symbol</th>
                  <th className="px-4 py-2">Action</th>
                  <th className="px-4 py-2 text-right">Qty</th>
                  <th className="px-4 py-2 text-right">Entry</th>
                  <th className="px-4 py-2 text-right">Exit</th>
                  <th className="px-4 py-2 text-center">TP/SL</th>
                  <th className="px-4 py-2 text-right">Trade P&L</th>
                  <th className="px-4 py-2">Status</th>
                </tr>
              </thead>
              <tbody>
                {orders.map((o) => (
                  <tr key={o.id} className="border-b border-ralph-border/50">
                    <td className="px-4 py-2 text-ralph-muted text-xs">{new Date(o.created_at).toLocaleString()}</td>
                    <td className="px-4 py-2 text-ralph-text">{o.winner_name}</td>
                    <td className="px-4 py-2 text-ralph-muted">{o.contract_symbol}</td>
                    <td className="px-4 py-2">
                      <span className={o.action === 'Buy' ? 'text-ralph-success' : 'text-red-400'}>
                        {o.action}
                      </span>
                    </td>
                    <td className="px-4 py-2 text-right font-mono">{o.quantity}</td>
                    <td className="px-4 py-2 text-right font-mono">{o.avg_fill_price ? Number(o.avg_fill_price).toFixed(2) : '—'}</td>
                    <td className="px-4 py-2 text-right font-mono">{o.exit_price ? Number(o.exit_price).toFixed(2) : '—'}</td>
                    <td className="px-4 py-2 text-center font-mono text-ralph-muted text-xs">
                      {o.tp_ticks || o.sl_ticks ? `${o.tp_ticks || '—'}/${o.sl_ticks || '—'}` : '—'}
                    </td>
                    <td className="px-4 py-2 text-right font-mono">
                      {o.trade_pnl != null ? (
                        <span className={Number(o.trade_pnl) >= 0 ? 'text-ralph-success' : 'text-red-400'}>
                          {Number(o.trade_pnl) >= 0 ? '+' : ''}${Number(o.trade_pnl).toFixed(2)}
                        </span>
                      ) : '—'}
                    </td>
                    <td className="px-4 py-2">
                      <span className={`text-xs px-2 py-0.5 rounded ${
                        o.status === 'Filled' ? 'bg-ralph-success/20 text-ralph-success' :
                        o.status === 'Rejected' || o.status === 'Failed' ? 'bg-red-400/20 text-red-400' :
                        o.status === 'Expired' ? 'bg-ralph-muted/20 text-ralph-muted' :
                        'bg-yellow-400/20 text-yellow-400'
                      }`}>
                        {o.status}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}
