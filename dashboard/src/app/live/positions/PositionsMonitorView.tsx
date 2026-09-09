import Link from 'next/link';
import { LiveOrderEntry, LivePosition } from '@/lib/api';
import { ObservationPanel, classify } from '@/lib/observation-panel';
import { formatInstrumentPrice, formatUsdPnl } from '@/lib/formatInstrumentPrice';

function formatClock(ms: number | null): string {
  if (ms == null) return '—';
  return new Date(ms).toLocaleString();
}

function PanelFreshness<T>({ panel }: { panel: ObservationPanel<T> }) {
  return (
    <div className="text-xs text-ralph-muted space-x-3">
      <span>Last observation {formatClock(panel.lastSuccessAt)}</span>
      <span>Last poll attempt {formatClock(panel.lastAttemptAt)}</span>
    </div>
  );
}

function StatusBanner({ message, tone }: { message: string; tone: 'alert' | 'status' }) {
  const classes = tone === 'alert'
    ? 'text-red-400 border-red-500/40 bg-red-900/20'
    : 'text-yellow-400 border-yellow-500/40 bg-yellow-900/20';
  return (
    <div role={tone === 'alert' ? 'alert' : 'status'} className={`px-4 py-2 text-sm border-b ${classes}`}>
      {message}
    </div>
  );
}

function PositionsTable({ positions }: { positions: LivePosition[] }) {
  return (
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
            <td className="px-4 py-2 text-right font-mono">{formatInstrumentPrice(p.avg_entry_price, p.tick_size, p.instrument_family)}</td>
            <td className="px-4 py-2 text-right font-mono">{formatInstrumentPrice(p.current_price, p.tick_size, p.instrument_family)}</td>
            <td className="px-4 py-2 text-right font-mono">
              <span className={Number(p.unrealized_pnl || 0) >= 0 ? 'text-ralph-success' : 'text-red-400'}>
                {formatUsdPnl(p.unrealized_pnl)}
              </span>
            </td>
            <td className="px-4 py-2 text-ralph-muted text-xs">
              {new Date(p.opened_at).toLocaleString()}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function OrdersTable({ orders }: { orders: LiveOrderEntry[] }) {
  return (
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
              <td className="px-4 py-2 text-right font-mono">{formatInstrumentPrice(o.avg_fill_price, o.tick_size, o.instrument_family)}</td>
              <td className="px-4 py-2 text-right font-mono">{formatInstrumentPrice(o.exit_price, o.tick_size, o.instrument_family)}</td>
              <td className="px-4 py-2 text-center font-mono text-ralph-muted text-xs">
                {o.tp_ticks || o.sl_ticks ? `${o.tp_ticks || '—'}/${o.sl_ticks || '—'}` : '—'}
              </td>
              <td className="px-4 py-2 text-right font-mono">
                {o.trade_pnl != null ? (
                  <span className={Number(o.trade_pnl) >= 0 ? 'text-ralph-success' : 'text-red-400'}>
                    {formatUsdPnl(o.trade_pnl, { sign: 'always' })}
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
  );
}

function PositionsBody({ panel }: { panel: ObservationPanel<LivePosition> }) {
  const status = classify(panel);
  if (status === 'loading') {
    return <div className="p-6 text-center text-ralph-muted">Loading positions...</div>;
  }
  if (status === 'failed') {
    return (
      <>
        <StatusBanner message="Positions unavailable" tone="alert" />
        <div className="p-6 text-center text-ralph-muted">Current position status could not be verified.</div>
      </>
    );
  }
  const items = panel.items ?? [];
  const stale = status === 'stale';
  return (
    <>
      {stale && (
        <StatusBanner
          message="Positions unavailable — showing last observation"
          tone="status"
        />
      )}
      {items.length === 0 ? (
        <div className="p-6 text-center text-ralph-muted">No open positions</div>
      ) : (
        <PositionsTable positions={items} />
      )}
    </>
  );
}

function OrdersBody({ panel }: { panel: ObservationPanel<LiveOrderEntry> }) {
  const status = classify(panel);
  if (status === 'loading') {
    return <div className="p-6 text-center text-ralph-muted">Loading orders...</div>;
  }
  if (status === 'failed') {
    return (
      <>
        <StatusBanner message="Orders unavailable" tone="alert" />
        <div className="p-6 text-center text-ralph-muted">Current order history could not be verified.</div>
      </>
    );
  }
  const items = panel.items ?? [];
  const stale = status === 'stale';
  return (
    <>
      {stale && (
        <StatusBanner
          message="Orders unavailable — showing last observation"
          tone="status"
        />
      )}
      {items.length === 0 ? (
        <div className="p-6 text-center text-ralph-muted">No orders yet</div>
      ) : (
        <OrdersTable orders={items} />
      )}
    </>
  );
}

export function PositionsMonitorView({
  positions,
  orders,
}: {
  positions: ObservationPanel<LivePosition>;
  orders: ObservationPanel<LiveOrderEntry>;
}) {
  const positionCount = positions.items?.length ?? 0;

  return (
    <div className="space-y-6">
      <div>
        <Link href="/live" className="text-sm text-ralph-muted hover:text-ralph-accent mb-1 inline-block">&larr; Back to Live</Link>
        <h1 className="text-2xl font-bold text-ralph-text">Position Monitor</h1>
      </div>

      <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <div className="px-4 py-3 border-b border-ralph-border flex items-baseline justify-between gap-3">
          <h2 className="text-lg font-semibold text-ralph-text">
            Open Positions {positions.items !== null ? `(${positionCount})` : ''}
          </h2>
          <span className="text-xs text-ralph-muted">
            To flatten, close the position in NinjaTrader.
          </span>
        </div>
        {positions.lastAttemptAt !== null && (
          <div className="px-4 py-2 border-b border-ralph-border">
            <PanelFreshness panel={positions} />
          </div>
        )}
        <PositionsBody panel={positions} />
      </div>

      <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
        <div className="px-4 py-3 border-b border-ralph-border">
          <h2 className="text-lg font-semibold text-ralph-text">Recent Orders</h2>
        </div>
        {orders.lastAttemptAt !== null && (
          <div className="px-4 py-2 border-b border-ralph-border">
            <PanelFreshness panel={orders} />
          </div>
        )}
        <OrdersBody panel={orders} />
      </div>
    </div>
  );
}
