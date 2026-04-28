'use client';

import { useEffect, useState } from 'react';
import {
  BarChart, Bar, XAxis, YAxis, CartesianGrid, Tooltip, ResponsiveContainer,
  AreaChart, Area, Cell,
} from 'recharts';
import {
  api,
  RiskCorrelationResponse,
  RiskInstrumentConcentration,
  RiskStrategyTypeConcentration,
  RiskExposurePoint,
} from '@/lib/api';

// Colors graded from neutral → red as a strategy/instrument gets more concentrated.
// Heat scale tuned for 1–4 strategies; 5+ all clamp to deepest red.
function concentrationColor(count: number): string {
  if (count <= 1) return '#3b4252';
  if (count === 2) return '#d97706';
  if (count === 3) return '#dc2626';
  return '#7f1d1d';
}

// Pearson correlation cell color. Red = positively correlated (correlated risk).
// Blue = negatively correlated (hedged). Grey at 0 / null.
function correlationColor(value: number | null): string {
  if (value === null || Number.isNaN(value)) return '#1f2937';
  const v = Math.max(-1, Math.min(1, value));
  if (v >= 0) {
    const intensity = Math.round(v * 200);
    return `rgb(${120 + intensity / 2}, ${30}, ${30})`;
  } else {
    const intensity = Math.round(-v * 200);
    return `rgb(${30}, ${30}, ${120 + intensity / 2})`;
  }
}

function formatMinute(m: number): string {
  const h = Math.floor(m / 60);
  const mm = m % 60;
  return `${String(h).padStart(2, '0')}:${String(mm).padStart(2, '0')}`;
}

function shortInstrument(id: string): string {
  return id.replace('.v.0', '');
}

function shortStrategyType(id: string): string {
  return id.replace(/_/g, ' ');
}

export default function RiskPage() {
  const [correlation, setCorrelation] = useState<RiskCorrelationResponse | null>(null);
  const [instrumentConc, setInstrumentConc] = useState<RiskInstrumentConcentration[]>([]);
  const [typeConc, setTypeConc] = useState<RiskStrategyTypeConcentration[]>([]);
  const [exposure, setExposure] = useState<RiskExposurePoint[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    Promise.all([
      api.riskCorrelation(),
      api.riskInstrumentConcentration(),
      api.riskStrategyTypeConcentration(),
      api.riskExposureTimeline(),
    ])
      .then(([c, i, t, e]) => {
        if (cancelled) return;
        setCorrelation(c);
        setInstrumentConc(i);
        setTypeConc(t);
        setExposure(e);
        setLoading(false);
      })
      .catch((err) => {
        if (cancelled) return;
        setError(String(err));
        setLoading(false);
      });
    return () => { cancelled = true; };
  }, []);

  if (loading) {
    return <div className="text-ralph-muted">Loading risk dashboard…</div>;
  }
  if (error) {
    return <div className="text-red-400">Failed to load risk data: {error}</div>;
  }

  const peakInstrument = instrumentConc[0];
  const peakType = typeConc[0];
  const peakExposure = exposure.reduce(
    (acc, p) => (p.avg_positions > acc.avg_positions ? p : acc),
    { minute_of_day: 0, avg_positions: 0, max_positions: 0 } as RiskExposurePoint,
  );

  // Highest off-diagonal correlation pair — the headline number.
  let topCorr: { i: number; j: number; value: number } | null = null;
  if (correlation) {
    for (let i = 0; i < correlation.matrix.length; i++) {
      for (let j = i + 1; j < correlation.matrix.length; j++) {
        const v = correlation.matrix[i][j];
        if (v === null) continue;
        if (!topCorr || v > topCorr.value) topCorr = { i, j, value: v };
      }
    }
  }

  return (
    <div className="space-y-8">
      <div>
        <h1 className="text-2xl font-bold text-ralph-text">Risk &amp; Concentration</h1>
        <p className="text-ralph-muted text-sm mt-1">
          Cross-strategy correlation, deploy concentration, and intraday exposure over the last 30 days.
          Built in response to the 2026-04-23 Alpha Monk blowout — second donchian-CL Apex blowout in 8 days.
        </p>
      </div>

      {/* Summary cards */}
      <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
        <SummaryCard
          label="Top Correlated Pair"
          value={topCorr ? topCorr.value.toFixed(2) : 'n/a'}
          sub={
            topCorr && correlation
              ? `${correlation.strategies[topCorr.i].winner_name} ↔ ${correlation.strategies[topCorr.j].winner_name}`
              : '—'
          }
          warn={topCorr !== null && topCorr.value >= 0.5}
        />
        <SummaryCard
          label="Peak Instrument"
          value={peakInstrument ? `${peakInstrument.enabled_count}` : '0'}
          sub={peakInstrument ? `enabled on ${shortInstrument(peakInstrument.instrument)}` : 'none enabled'}
          warn={!!peakInstrument && peakInstrument.enabled_count >= 2}
        />
        <SummaryCard
          label="Peak Strategy Type"
          value={peakType ? `${peakType.enabled_count}` : '0'}
          sub={peakType ? `enabled in ${shortStrategyType(peakType.strategy_type)}` : 'none enabled'}
          warn={!!peakType && peakType.enabled_count >= 3}
        />
        <SummaryCard
          label="Peak Exposure"
          value={peakExposure.avg_positions.toFixed(2)}
          sub={`avg open at ${formatMinute(peakExposure.minute_of_day)} UTC`}
        />
      </div>

      {/* Correlation Matrix */}
      <section className="bg-ralph-card border border-ralph-border rounded-lg p-4">
        <div className="flex items-center justify-between mb-3">
          <div>
            <h2 className="text-lg font-semibold text-ralph-text">Strategy Correlation Matrix</h2>
            <p className="text-ralph-muted text-xs mt-1">
              Pearson correlation of daily realised P&amp;L. Red = correlated (concentrated risk).
              Blue = anti-correlated. Includes any strategy with closed positions in the window —
              disabled rows show why a recent blowout pair was correlated.
            </p>
          </div>
          <div className="flex items-center gap-2 text-xs text-ralph-muted">
            <span>{correlation?.days.length ?? 0} days</span>
            <span>·</span>
            <span>{correlation?.strategies.length ?? 0} strategies</span>
          </div>
        </div>
        <CorrelationMatrix data={correlation} />
      </section>

      {/* Instrument concentration */}
      <section className="bg-ralph-card border border-ralph-border rounded-lg p-4">
        <h2 className="text-lg font-semibold text-ralph-text">Instrument Concentration</h2>
        <p className="text-ralph-muted text-xs mt-1 mb-3">
          Enabled-strategy count per instrument. ≥2 strategies on one instrument is a correlated-risk warning
          (the 2026-04-23 incident: 2 enabled donchian-CL strategies on different accounts looked diversified).
        </p>
        <ConcentrationBars
          data={instrumentConc.map((d) => ({
            label: shortInstrument(d.instrument),
            count: d.enabled_count,
            details: d.strategies.map((s) => `${s.winner_name} · ${s.strategy_type} · ${s.account}`),
          }))}
        />
      </section>

      {/* Strategy-type concentration */}
      <section className="bg-ralph-card border border-ralph-border rounded-lg p-4">
        <h2 className="text-lg font-semibold text-ralph-text">Strategy-Type Concentration</h2>
        <p className="text-ralph-muted text-xs mt-1 mb-3">
          Enabled-strategy count per strategy type. Different instruments, same logic family, same regime risk.
        </p>
        <ConcentrationBars
          data={typeConc.map((d) => ({
            label: shortStrategyType(d.strategy_type),
            count: d.enabled_count,
            details: d.strategies.map((s) => `${s.winner_name} · ${s.instrument} · ${s.account}`),
          }))}
        />
      </section>

      {/* Exposure timeline */}
      <section className="bg-ralph-card border border-ralph-border rounded-lg p-4">
        <h2 className="text-lg font-semibold text-ralph-text">Daily Exposure Timeline</h2>
        <p className="text-ralph-muted text-xs mt-1 mb-3">
          Positions open per minute, averaged across the last 30 days (UTC). Tall stretches are clusters
          where many strategies are simultaneously in the market.
        </p>
        <ExposureChart data={exposure} />
      </section>
    </div>
  );
}

function SummaryCard({ label, value, sub, warn }: { label: string; value: string; sub: string; warn?: boolean }) {
  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
      <div className="text-ralph-muted text-xs uppercase tracking-wide">{label}</div>
      <div className={`text-2xl font-bold mt-1 ${warn ? 'text-red-400' : 'text-ralph-text'}`}>{value}</div>
      <div className="text-ralph-muted text-xs mt-1 truncate" title={sub}>{sub}</div>
    </div>
  );
}

function CorrelationMatrix({ data }: { data: RiskCorrelationResponse | null }) {
  if (!data || data.strategies.length === 0) {
    return <div className="text-ralph-muted text-sm py-4">No closed positions in the last 30 days.</div>;
  }

  const labelWidth = 200;
  const cellSize = 36;
  const total = data.strategies.length;

  return (
    <div className="overflow-x-auto">
      <div style={{ minWidth: labelWidth + cellSize * total }}>
        <div className="flex" style={{ paddingLeft: labelWidth }}>
          {data.strategies.map((s) => (
            <div
              key={s.id}
              className="text-[10px] text-ralph-muted text-center origin-bottom-left"
              style={{ width: cellSize, height: 80, transform: 'rotate(-60deg) translate(0, 50px)' }}
              title={`${s.winner_name} (${s.strategy_type} · ${shortInstrument(s.instrument)} · ${s.account})`}
            >
              {s.winner_name.slice(0, 16)}
            </div>
          ))}
        </div>

        {data.matrix.map((row, i) => {
          const s = data.strategies[i];
          return (
            <div key={s.id} className="flex items-center">
              <div
                className="text-xs pr-2 truncate"
                style={{ width: labelWidth }}
                title={`${s.winner_name} (${s.strategy_type} · ${shortInstrument(s.instrument)} · ${s.account})${s.is_enabled ? '' : ' · disabled'}`}
              >
                <span className={s.is_enabled ? 'text-ralph-text' : 'text-ralph-muted line-through'}>
                  {s.winner_name}
                </span>
                <span className="text-ralph-muted ml-1">
                  {shortInstrument(s.instrument)}
                </span>
              </div>
              {row.map((value, j) => (
                <div
                  key={j}
                  className="flex items-center justify-center text-[10px] font-mono border border-ralph-bg"
                  style={{
                    width: cellSize,
                    height: cellSize,
                    backgroundColor: correlationColor(value),
                    color: value !== null && Math.abs(value) > 0.4 ? '#fff' : '#9ca3af',
                  }}
                  title={
                    value === null
                      ? `${s.winner_name} ↔ ${data.strategies[j].winner_name}: n/a`
                      : `${s.winner_name} ↔ ${data.strategies[j].winner_name}: ${value.toFixed(3)}`
                  }
                >
                  {value === null ? '·' : value.toFixed(2)}
                </div>
              ))}
            </div>
          );
        })}

        <div className="flex items-center gap-3 mt-4 text-xs text-ralph-muted">
          <span>−1.0</span>
          <div className="flex">
            {[-1, -0.5, -0.25, 0, 0.25, 0.5, 1].map((v) => (
              <div key={v} style={{ width: 24, height: 12, backgroundColor: correlationColor(v) }} />
            ))}
          </div>
          <span>+1.0</span>
          <span className="ml-4">red = correlated risk · blue = hedged</span>
        </div>
      </div>
    </div>
  );
}

function ConcentrationBars({ data }: { data: Array<{ label: string; count: number; details: string[] }> }) {
  if (data.length === 0) {
    return <div className="text-ralph-muted text-sm py-4">No enabled strategies.</div>;
  }

  return (
    <div className="space-y-3">
      <ResponsiveContainer width="100%" height={Math.max(120, data.length * 28 + 40)}>
        <BarChart data={data} layout="vertical" margin={{ top: 8, right: 32, bottom: 8, left: 16 }}>
          <CartesianGrid strokeDasharray="3 3" stroke="#374151" horizontal={false} />
          <XAxis type="number" allowDecimals={false} stroke="#9ca3af" tick={{ fontSize: 11 }} />
          <YAxis type="category" dataKey="label" stroke="#9ca3af" tick={{ fontSize: 11 }} width={100} />
          <Tooltip
            contentStyle={{ backgroundColor: '#1f2937', border: '1px solid #374151', fontSize: 12 }}
            formatter={(value: number) => [`${value} enabled`, 'count']}
          />
          <Bar dataKey="count" radius={[0, 4, 4, 0]}>
            {data.map((d, i) => (
              <Cell key={i} fill={concentrationColor(d.count)} />
            ))}
          </Bar>
        </BarChart>
      </ResponsiveContainer>

      <div className="border-t border-ralph-border pt-3 space-y-2 text-xs">
        {data.filter((d) => d.count >= 2).map((d) => (
          <div key={d.label} className="flex flex-wrap gap-2 items-baseline">
            <span className="font-semibold text-ralph-text">{d.label}</span>
            <span className="text-ralph-muted">×{d.count}</span>
            <span className="text-ralph-muted">→</span>
            <span className="text-ralph-muted">{d.details.join(' · ')}</span>
          </div>
        ))}
        {data.filter((d) => d.count >= 2).length === 0 && (
          <div className="text-ralph-muted">No concentrations of 2 or more — currently diversified.</div>
        )}
      </div>
    </div>
  );
}

function ExposureChart({ data }: { data: RiskExposurePoint[] }) {
  if (data.length === 0) {
    return <div className="text-ralph-muted text-sm py-4">No exposure data in the last 30 days.</div>;
  }

  // Backfill missing minutes with 0 so the chart x-axis renders the full 24h.
  const filled: RiskExposurePoint[] = [];
  const byMin = new Map(data.map((d) => [d.minute_of_day, d]));
  for (let m = 0; m < 1440; m++) {
    filled.push(byMin.get(m) ?? { minute_of_day: m, avg_positions: 0, max_positions: 0 });
  }

  // Tick every 2h so the axis stays readable.
  const ticks = Array.from({ length: 13 }, (_, i) => i * 120);

  return (
    <ResponsiveContainer width="100%" height={260}>
      <AreaChart data={filled} margin={{ top: 8, right: 16, bottom: 8, left: 0 }}>
        <CartesianGrid strokeDasharray="3 3" stroke="#374151" />
        <XAxis
          dataKey="minute_of_day"
          ticks={ticks}
          tickFormatter={formatMinute}
          stroke="#9ca3af"
          tick={{ fontSize: 11 }}
        />
        <YAxis stroke="#9ca3af" tick={{ fontSize: 11 }} />
        <Tooltip
          contentStyle={{ backgroundColor: '#1f2937', border: '1px solid #374151', fontSize: 12 }}
          labelFormatter={(m: number) => `${formatMinute(m)} UTC`}
          formatter={(v: number, name: string) => [v.toFixed(2), name === 'avg_positions' ? 'avg open' : 'peak open']}
        />
        <Area
          type="monotone"
          dataKey="avg_positions"
          stroke="#60a5fa"
          fill="#60a5fa"
          fillOpacity={0.35}
          isAnimationActive={false}
        />
        <Area
          type="monotone"
          dataKey="max_positions"
          stroke="#fbbf24"
          fill="transparent"
          isAnimationActive={false}
        />
      </AreaChart>
    </ResponsiveContainer>
  );
}
