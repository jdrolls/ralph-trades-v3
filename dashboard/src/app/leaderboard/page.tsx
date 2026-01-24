'use client';

import { useEffect, useState } from 'react';
import { useRouter } from 'next/navigation';
import { api, LeaderboardEntry, Winner } from '@/lib/api';
import DataTable, { Column } from '@/components/DataTable';
import { PhaseIndicatorsCompact } from '@/components/PhaseIndicators';
import StatusBadge, { RefinementStatus } from '@/components/StatusBadge';

type PhaseTab = 'all' | '1' | '2' | '3';

export default function LeaderboardPage() {
  const router = useRouter();
  const [winners, setWinners] = useState<LeaderboardEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [activeTab, setActiveTab] = useState<PhaseTab>('all');
  const [page, setPage] = useState(1);
  const [total, setTotal] = useState(0);
  const [strategies, setStrategies] = useState<Array<{ id: string; name: string }>>([]);
  const [instruments, setInstruments] = useState<Array<{ id: string; symbol: string }>>([]);
  const [filters, setFilters] = useState({ strategy: '', instrument: '' });
  const pageSize = 25;

  useEffect(() => {
    Promise.all([api.strategies(), api.instruments()]).then(([s, i]) => {
      setStrategies(s);
      setInstruments(i);
    });
  }, []);

  useEffect(() => {
    loadData();
  }, [activeTab, page, filters]);

  async function loadData() {
    setLoading(true);
    try {
      const result = await api.leaderboard({
        limit: pageSize,
        offset: (page - 1) * pageSize,
        phase: activeTab === 'all' ? undefined : activeTab,
        strategy: filters.strategy || undefined,
        instrument: filters.instrument || undefined,
        sort: 'optimization_score',
        order: 'desc',
      });
      setWinners(result.winners);
      setTotal(result.pagination.total);
    } catch (error) {
      console.error('Failed to load leaderboard:', error);
    } finally {
      setLoading(false);
    }
  }

  const columns: Column<LeaderboardEntry>[] = [
    {
      key: 'rank',
      label: '#',
      width: '50px',
      sortable: false,
      render: (_, row) => {
        const idx = winners.indexOf(row);
        return (
          <span className="text-ralph-muted font-mono">
            {(page - 1) * pageSize + idx + 1}
          </span>
        );
      },
    },
    {
      key: 'strategy_type_id',
      label: 'Strategy',
      render: (value) => (
        <span className="font-medium text-ralph-text">{String(value)}</span>
      ),
    },
    {
      key: 'instrument_id',
      label: 'Instrument',
      render: (value) => (
        <span className="text-ralph-muted">{String(value).replace('.v.0', '')}</span>
      ),
    },
    {
      key: 'optimization_score',
      label: 'Score',
      align: 'right',
      render: (value) => (
        <span className="font-mono text-ralph-accent font-bold">
          {Number(value)?.toFixed(1) || '-'}
        </span>
      ),
    },
    {
      key: 'phase1_score',
      label: 'P1',
      align: 'right',
      render: (value) => (
        <span className="font-mono text-blue-400">
          {Number(value)?.toFixed(0) || '-'}
        </span>
      ),
    },
    {
      key: 'phase2_score',
      label: 'P2',
      align: 'right',
      render: (value) => (
        <span className="font-mono text-green-400">
          {Number(value)?.toFixed(0) || '-'}
        </span>
      ),
    },
    {
      key: 'phase3_score',
      label: 'P3',
      align: 'right',
      render: (value) => (
        <span className="font-mono text-purple-400">
          {Number(value)?.toFixed(0) || '-'}
        </span>
      ),
    },
    {
      key: 'apex_phase',
      label: 'Phase',
      align: 'center',
      render: (_, row) => (
        <PhaseIndicatorsCompact
          phase1={(row.apex_phase ?? 0) >= 1}
          phase2={(row.apex_phase ?? 0) >= 2}
          phase3={(row.apex_phase ?? 0) >= 3}
        />
      ),
    },
    {
      key: 'net_profit',
      label: 'Profit',
      align: 'right',
      render: (value) => (
        <span className={`font-mono ${Number(value) >= 0 ? 'text-ralph-success' : 'text-ralph-error'}`}>
          ${Number(value)?.toLocaleString(undefined, { maximumFractionDigits: 0 }) || '-'}
        </span>
      ),
    },
    {
      key: 'refinement_status',
      label: 'Status',
      align: 'center',
      render: (value) => <StatusBadge status={value as RefinementStatus} />,
    },
  ];

  const tabs: { id: PhaseTab; label: string }[] = [
    { id: 'all', label: 'All' },
    { id: '1', label: 'Phase 1+' },
    { id: '2', label: 'Phase 2+' },
    { id: '3', label: 'Phase 3' },
  ];

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold text-ralph-text">Leaderboard</h1>
        <p className="text-ralph-muted mt-1">
          Unified strategy ranking by optimization score
        </p>
      </div>

      {/* Tabs */}
      <div className="flex items-center gap-4">
        <div className="flex bg-ralph-bg rounded-lg p-1">
          {tabs.map((tab) => (
            <button
              key={tab.id}
              onClick={() => {
                setActiveTab(tab.id);
                setPage(1);
              }}
              className={`px-4 py-2 text-sm rounded-md transition-colors ${
                activeTab === tab.id
                  ? 'bg-ralph-card text-ralph-accent font-medium'
                  : 'text-ralph-muted hover:text-ralph-text'
              }`}
            >
              {tab.label}
            </button>
          ))}
        </div>

        {/* Filters */}
        <div className="flex gap-2 ml-auto">
          <select
            value={filters.strategy}
            onChange={(e) => {
              setFilters((f) => ({ ...f, strategy: e.target.value }));
              setPage(1);
            }}
            className="bg-ralph-bg border border-ralph-border rounded px-3 py-1.5 text-sm text-ralph-text focus:outline-none focus:ring-1 focus:ring-ralph-accent"
          >
            <option value="">All Strategies</option>
            {strategies.map((s) => (
              <option key={s.id} value={s.id}>
                {s.name}
              </option>
            ))}
          </select>

          <select
            value={filters.instrument}
            onChange={(e) => {
              setFilters((f) => ({ ...f, instrument: e.target.value }));
              setPage(1);
            }}
            className="bg-ralph-bg border border-ralph-border rounded px-3 py-1.5 text-sm text-ralph-text focus:outline-none focus:ring-1 focus:ring-ralph-accent"
          >
            <option value="">All Instruments</option>
            {instruments.map((i) => (
              <option key={i.id} value={i.id}>
                {i.symbol}
              </option>
            ))}
          </select>
        </div>
      </div>

      {/* Table */}
      <DataTable
        data={winners}
        columns={columns}
        loading={loading}
        pagination={{
          total,
          page,
          pageSize,
        }}
        onPageChange={setPage}
        onRowClick={(row) => router.push(`/explorer/${row.id}`)}
        emptyMessage="No strategies found matching your criteria"
      />
    </div>
  );
}
