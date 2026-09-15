'use client';

import { useEffect, useState, useCallback, useRef } from 'react';
import { useRouter } from 'next/navigation';
import { api, LeaderboardEntry, FirmCategory, PropFirm, PropFarmCandidate, FirmScoreCoverage, CandidateEntry, OpportunityCatalogOption, OpportunityEvidenceTier, OpportunityResponse, RiskInstrumentConcentration, RiskStrategyTypeConcentration } from '@/lib/api';
import DataTable, { Column } from '@/components/DataTable';
import StatusBadge, { RefinementStatus } from '@/components/StatusBadge';
import CategoryLeaderboard from '@/components/CategoryLeaderboard';
import CandidateLeaderboard from '@/components/CandidateLeaderboard';
import ScoreAgeBadge from '@/components/ScoreAgeBadge';
import { RequestEpoch } from '@/lib/request-epoch';
import OpportunityLeaderboard from '@/components/OpportunityLeaderboard';

type PhaseTab = 'all' | '1' | '2' | '3';
type ProfitPeriod = '30' | '90' | '365';
// #773: 'candidate' surfaces the #772 candidate endpoint (one row per winner×firm,
// gate-aware) alongside the legacy category-best and individual views.
type ViewMode = 'category' | 'individual' | 'candidate' | 'opportunity';

// #773 per-gate filter state for the candidate view. Maps 1:1 onto the
// CandidateLeaderboardParams gate filters added in #772.
interface CandidateGateFilters {
  ny_validated_only?: boolean;
  execution_verified_only?: boolean;
  graduated_only?: boolean;
  news_safe_only?: boolean;
  contract_compatible_only?: boolean;
  min_tpd?: number;
}

// Candidate-endpoint sort whitelist (#772). The shared sortConfig may hold a
// category/individual key (e.g. optimization_score) that the candidate endpoint
// rejects — fall back to pa_score when the active key is not candidate-valid.
const CANDIDATE_SORT_KEYS = new Set([
  'pa_score',
  'eval_score',
  'profit_factor',
  'max_drawdown',
  'trades_per_tradeable_day',
  'tpd',
  'session_oos_pvalue',
  'oos_trade_count',
  'live_seat_count',
  'winner_name',
]);
type CategoryPhase = '1' | '2' | '3'; // V3.14.3: Removed 'combined'

interface AdvancedFilters {
  min_pass_rate?: number;
  max_pass_rate?: number;
  min_trades_per_day?: number;
  max_trades_per_day?: number;
  min_score?: number;
  max_score?: number;
  min_profit?: number;
  max_profit?: number;
  min_drawdown?: number;
  max_drawdown?: number;
  min_profit_factor?: number;
  max_profit_factor?: number;
  min_avg_days?: number;
  max_avg_days?: number;
}

function opportunityKey(option: OpportunityCatalogOption): string {
  return [option.snapshot_id, option.snapshot_hash, option.firm, option.product, option.plan,
    option.account_size, option.stage, option.horizon_days, option.currency,
    option.model_version, option.cost_model_version, option.fill_model_version,
    option.rule_version, option.source_revisions.join(','), option.strategy_scope_fingerprint].join('|');
}

function RangeInput({
  label,
  minValue,
  maxValue,
  onMinChange,
  onMaxChange,
  minPlaceholder = 'Min',
  maxPlaceholder = 'Max',
  prefix = '',
  step = 1,
}: {
  label: string;
  minValue?: number;
  maxValue?: number;
  onMinChange: (val?: number) => void;
  onMaxChange: (val?: number) => void;
  minPlaceholder?: string;
  maxPlaceholder?: string;
  prefix?: string;
  step?: number;
}) {
  return (
    <div className="flex flex-col gap-1">
      <label className="text-xs text-ralph-muted uppercase tracking-wide">{label}</label>
      <div className="flex gap-1 items-center">
        {prefix && <span className="text-ralph-muted text-sm">{prefix}</span>}
        <input
          type="number"
          value={minValue ?? ''}
          onChange={(e) => onMinChange(e.target.value ? parseFloat(e.target.value) : undefined)}
          placeholder={minPlaceholder}
          step={step}
          className="w-20 bg-ralph-bg border border-ralph-border rounded px-2 py-1 text-sm text-ralph-text focus:outline-none focus:ring-1 focus:ring-ralph-accent"
        />
        <span className="text-ralph-muted">-</span>
        <input
          type="number"
          value={maxValue ?? ''}
          onChange={(e) => onMaxChange(e.target.value ? parseFloat(e.target.value) : undefined)}
          placeholder={maxPlaceholder}
          step={step}
          className="w-20 bg-ralph-bg border border-ralph-border rounded px-2 py-1 text-sm text-ralph-text focus:outline-none focus:ring-1 focus:ring-ralph-accent"
        />
      </div>
    </div>
  );
}

export default function LeaderboardPage() {
  const router = useRouter();
  const [urlState, setUrlState] = useState(() => new URLSearchParams());
  
  // View mode state
  const [viewMode, setViewMode] = useState<ViewMode>('category');

  // Firm selector state
  const [selectedFirm, setSelectedFirm] = useState<PropFirm>('apex');
  const [firmCandidates, setFirmCandidates] = useState<PropFarmCandidate[]>([]);
  const [firmTotal, setFirmTotal] = useState(0);
  const [firmCategories, setFirmCategories] = useState<FirmCategory[]>([]);
  const [categoryError, setCategoryError] = useState(false);
  const [firmCoverage, setFirmCoverage] = useState<FirmScoreCoverage | null>(null);

  // Individual view state
  const [winners, setWinners] = useState<LeaderboardEntry[]>([]);
  
  // Category view state
  const [expandedCategory, setExpandedCategory] = useState<string | null>(null);
  const [categoryPhase, setCategoryPhase] = useState<CategoryPhase>('1'); // V3.14.3: Default to P1

  // #773 Candidate view state — gate-aware, backed by #772's candidate endpoint.
  const [candidates, setCandidates] = useState<CandidateEntry[]>([]);
  const [candidateFilters, setCandidateFilters] = useState<CandidateGateFilters>({});
  // A failed candidate fetch must be visible, not render stale gate verdicts as current.
  const [candidateError, setCandidateError] = useState(false);
  const [opportunityOptions, setOpportunityOptions] = useState<OpportunityCatalogOption[]>([]);
  const [opportunityOptionKey, setOpportunityOptionKey] = useState('');
  const [opportunityTier, setOpportunityTier] = useState<OpportunityEvidenceTier>('actionable');
  const [opportunityResponse, setOpportunityResponse] = useState<OpportunityResponse | null>(null);
  const [opportunityError, setOpportunityError] = useState<string | null>(null);
  const [opportunityCursors, setOpportunityCursors] = useState<Array<string | null>>([null]);
  const [opportunityPortfolio, setOpportunityPortfolio] = useState<{ fetchedAt: string; instruments: RiskInstrumentConcentration[]; strategyTypes: RiskStrategyTypeConcentration[] } | null>(null);
  
  // Shared state
  const [loading, setLoading] = useState(true);
  const [activeTab, setActiveTab] = useState<PhaseTab>('all');
  const [page, setPage] = useState(1);
  const [total, setTotal] = useState(0);
  const [strategies, setStrategies] = useState<Array<{ id: string; name: string }>>([]);
  const [instruments, setInstruments] = useState<Array<{ id: string; symbol: string }>>([]);
  const [filters, setFilters] = useState({ strategy: '', instrument: '', status: '' });
  const [showLegacy, setShowLegacy] = useState(false);
  // V6: Default ON — pre-Databento (NT-era) scores were contaminated. The data-truth
  // posture is to show only post-2026-04-26 fresh-scored winners by default.
  const [hideStale, setHideStale] = useState(true);
  const [eligibleOnly, setEligibleOnly] = useState(false);
  // #1489: verdict filter — orthogonal to eligibility (#1460). Default excludes
  // edge-rejected representatives so the Categories/Individual tabs never front a
  // rejected winner. The Candidates view already excludes rejected at the view level.
  const [verdictFilter, setVerdictFilter] = useState<'all' | 'validated_only' | 'exclude_rejected'>('exclude_rejected');
  const [advancedFilters, setAdvancedFilters] = useState<AdvancedFilters>({});
  const [profitPeriod, setProfitPeriod] = useState<ProfitPeriod>('90');
  const [sortConfig, setSortConfig] = useState<{ key: string; order: 'asc' | 'desc' }>({
    key: 'optimization_score',
    order: 'desc',
  });
  const loadEpoch = useRef(new RequestEpoch());
  const initialOpportunityReplay = useRef(false);
  const pageSize = 25;

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    setUrlState(params);
    if (params.get('view') === 'opportunities') {
      initialOpportunityReplay.current = true;
      setViewMode('opportunity');
      const tier = params.get('tier');
      if (tier === 'actionable' || tier === 'experimental' || tier === 'all') setOpportunityTier(tier);
      const sharedPage = Number(params.get('page'));
      const sharedCursor = params.get('cursor');
      if (Number.isSafeInteger(sharedPage) && sharedPage > 1 && sharedCursor) {
        setPage(sharedPage);
        const cursors: Array<string | null> = Array(sharedPage).fill(null);
        cursors[sharedPage - 1] = sharedCursor;
        setOpportunityCursors(cursors);
      }
    }
  }, []);

  useEffect(() => {
    Promise.all([api.strategies(), api.instruments()]).then(([s, i]) => {
      setStrategies(s);
      setInstruments(i);
    });
  }, []);

  useEffect(() => {
    if (viewMode !== 'opportunity') return;
    Promise.all([api.riskInstrumentConcentration(), api.riskStrategyTypeConcentration()])
      .then(([instruments, strategyTypes]) => setOpportunityPortfolio({
        fetchedAt: new Date().toISOString(), instruments, strategyTypes,
      }))
      .catch(() => setOpportunityPortfolio(null));
  }, [viewMode]);

  useEffect(() => {
    if (viewMode !== 'opportunity') return;
    const requestEpoch = loadEpoch.current.begin();
    setLoading(true);
    setOpportunityError(null);
    setOpportunityResponse(null);
    api.opportunityCatalog().then((catalog) => {
      if (!loadEpoch.current.isCurrent(requestEpoch)) return;
      setOpportunityOptions(catalog.options);
      const hasSharedIdentity = [
        'snapshot', 'firm', 'product', 'plan', 'size', 'stage', 'horizon',
        'snapshot_hash', 'currency', 'model', 'cost_model', 'fill_model', 'rule', 'revision',
      ].some((field) => urlState.has(field));
      const requested = hasSharedIdentity ? catalog.options.find((option) =>
        (!urlState.get('snapshot') || option.snapshot_id === urlState.get('snapshot'))
        && (!urlState.get('firm') || option.firm === urlState.get('firm'))
        && (!urlState.get('product') || option.product === urlState.get('product'))
        && (!urlState.get('plan') || option.plan === urlState.get('plan'))
        && (!urlState.get('size') || option.account_size === Number(urlState.get('size')))
        && (!urlState.get('stage') || option.stage === urlState.get('stage'))
        && (!urlState.get('horizon') || option.horizon_days === Number(urlState.get('horizon')))
        && (!urlState.get('snapshot_hash') || option.snapshot_hash === urlState.get('snapshot_hash'))
        && (!urlState.get('currency') || option.currency === urlState.get('currency'))
        && (!urlState.get('model') || option.model_version === urlState.get('model'))
        && (!urlState.get('cost_model') || option.cost_model_version === urlState.get('cost_model'))
        && (!urlState.get('fill_model') || option.fill_model_version === urlState.get('fill_model'))
        && (!urlState.get('rule') || option.rule_version === urlState.get('rule'))
        && (!urlState.get('revision') || option.source_revisions.join(',') === urlState.get('revision'))
      ) : catalog.options[0];
      setOpportunityOptionKey(requested ? opportunityKey(requested) : '');
      if (!requested) {
        setOpportunityError(hasSharedIdentity
          ? 'This shared opportunity identity is no longer published. Select a current snapshot to continue.'
          : null);
        setLoading(false);
      }
    }).catch((error) => {
      if (!loadEpoch.current.isCurrent(requestEpoch)) return;
      setOpportunityOptions([]);
      setOpportunityResponse(null);
      setOpportunityError(error instanceof Error ? error.message : 'Opportunity catalog unavailable');
      setLoading(false);
    });
    // URL state is intentionally read only when entering this mode. Subsequent
    // changes are driven by the selectors below and written back after loading.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [viewMode]);

  useEffect(() => {
    if (viewMode !== 'opportunity' || !opportunityOptionKey) return;
    const option = opportunityOptions.find((entry) => opportunityKey(entry) === opportunityOptionKey);
    if (!option) return;
    const requestEpoch = loadEpoch.current.begin();
    const controller = new AbortController();
    setLoading(true);
    setOpportunityError(null);

    const load = async () => {
      const sharedAsOf = urlState.get('as_of');
      const requestedAsOf = urlState.get('snapshot') === option.snapshot_id
        && sharedAsOf && /^\d{4}-\d{2}-\d{2}T.*Z$/.test(sharedAsOf)
        ? sharedAsOf : option.as_of;
      const requestedFingerprint = urlState.get('snapshot') === option.snapshot_id
        && urlState.get('scope')?.match(/^[a-f0-9]{64}$/)
        ? urlState.get('scope')!
        : option.strategy_scope_fingerprint;
      const request = {
        ...option,
        as_of: requestedAsOf,
        ranking_policy_version: 'net-received-cash/v1' as const,
        strategy_scope_version: 'published-strategy-session-sizing/v1' as const,
        strategy_scope_fingerprint: requestedFingerprint,
        evidence_tier: opportunityTier,
        max_data_age_days: 7,
        limit: pageSize,
        cursor: opportunityCursors[page - 1] ?? null,
      };
      let result = await api.opportunities(request, { signal: controller.signal });
      if (result.availability.status === 'strategy_scope_fingerprint_mismatch') {
        result = await api.opportunities({
          ...request,
          strategy_scope_fingerprint: result.snapshot.strategy_scope_fingerprint,
        }, { signal: controller.signal });
      }
      if (!loadEpoch.current.isCurrent(requestEpoch)) return;
      setOpportunityResponse(result);
      setTotal(result.pagination.total);
      if (result.pagination.next_cursor) {
        setOpportunityCursors((current) => {
          const next = [...current];
          next[page] = result.pagination.next_cursor;
          return next;
        });
      }
      const url = new URLSearchParams({
        view: 'opportunities', tier: opportunityTier, firm: option.firm,
        product: option.product, plan: option.plan, size: String(option.account_size),
        stage: option.stage, horizon: String(option.horizon_days), snapshot: option.snapshot_id,
        snapshot_hash: option.snapshot_hash, currency: option.currency,
        model: option.model_version, cost_model: option.cost_model_version,
        fill_model: option.fill_model_version, rule: option.rule_version,
        revision: option.source_revisions.join(','),
        scope: result.snapshot.strategy_scope_fingerprint, as_of: result.snapshot.as_of,
      });
      if (page > 1 && opportunityCursors[page - 1]) {
        url.set('page', String(page));
        url.set('cursor', opportunityCursors[page - 1]!);
      }
      setUrlState(url);
      router.replace(`/leaderboard?${url}`, { scroll: false });
    };

    load().catch((error) => {
      if (!loadEpoch.current.isCurrent(requestEpoch) || error?.name === 'AbortError') return;
      setOpportunityResponse(null);
      setTotal(0);
      setOpportunityError(error instanceof Error ? error.message : 'Opportunity ranking unavailable');
    }).finally(() => {
      if (loadEpoch.current.isCurrent(requestEpoch)) setLoading(false);
    });
    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [viewMode, opportunityOptionKey, opportunityOptions, opportunityTier, page]);

  // Load data based on view mode
  const loadData = useCallback(async () => {
    if (viewMode === 'opportunity') return;
    const requestEpoch = loadEpoch.current.begin();
    setLoading(true);
    try {
      // Map sort key for category view
      const categorySortMap: Record<string, 'score' | 'variants' | 'newest' | 'name' | 'pass_rate' | 'avg_days' | 'recent' | 'forward'> = {
        'optimization_score': 'score',
        'variant_count': 'variants',
        'last_discovered': 'newest',
        'strategy_type_id': 'name',
        'pass_rate': 'pass_rate',
        'avg_days': 'avg_days',
        'recent_score': 'recent',
        'forward_score': 'forward',
      };

      if (viewMode === 'candidate') {
        // #773 Candidate view — one row per (winner_id, firm), gate-aware.
        // Sort key must be candidate-valid (#772 whitelist); fall back to pa_score.
        const candSort = CANDIDATE_SORT_KEYS.has(sortConfig.key)
          ? (sortConfig.key as NonNullable<Parameters<typeof api.candidateLeaderboard>[0]>['sort'])
          : 'pa_score';
        const result = await api.candidateLeaderboard({
          limit: pageSize,
          offset: (page - 1) * pageSize,
          strategy: filters.strategy || undefined,
          instrument: filters.instrument || undefined,
          firm: selectedFirm === 'apex' ? undefined : selectedFirm,
          sort: candSort,
          order: sortConfig.order,
          ...candidateFilters,
        });
        if (!loadEpoch.current.isCurrent(requestEpoch)) return;
        setCandidates(result.candidates);
        setTotal(result.pagination.total);
        setCandidateError(false);
      } else if (viewMode === 'category') {
        // One canonical category product for Apex and every firm.
        const phaseForFirm = categoryPhase === '2' ? 'pa' : 'eval';
        const result = await api.firmCategories({
          firm: selectedFirm,
          phase: phaseForFirm,
          limit: pageSize,
          offset: (page - 1) * pageSize,
          sort: categorySortMap[sortConfig.key] || 'score',
          order: sortConfig.order,
          strategy: filters.strategy || undefined,
          instrument: filters.instrument || undefined,
          hide_stale: hideStale,
          eligible_only: eligibleOnly,
          verdict: verdictFilter,
        });
        if (!loadEpoch.current.isCurrent(requestEpoch)) return;
        setFirmCategories(result.categories || []);
        setTotal(result.pagination?.total || 0);
        setCategoryError(false);
      } else if (selectedFirm !== 'apex') {
        // Firm-specific view - use prop-farm/candidates endpoint
        const phaseForFirm = activeTab === '2' ? 'pa' : 'eval';
        const result = await api.propFarmCandidates({
          firm: selectedFirm,
          phase: phaseForFirm,
          limit: pageSize,
          offset: (page - 1) * pageSize,
        });
        if (!loadEpoch.current.isCurrent(requestEpoch)) return;
        setFirmCandidates(result.candidates);
        setFirmTotal(result.pagination.total);
        setTotal(result.pagination.total);
        setWinners([]); // clear individual winners
      } else {
        // Individual view - existing Apex logic
        setFirmCandidates([]); // clear firm candidates
        const result = await api.leaderboard({
          limit: pageSize,
          offset: (page - 1) * pageSize,
          phase: activeTab === 'all' ? undefined : activeTab,
          strategy: filters.strategy || undefined,
          instrument: filters.instrument || undefined,
          status: filters.status || undefined,
          sort: sortConfig.key,
          order: sortConfig.order,
          profit_period: profitPeriod,
          ...advancedFilters,
          ...(showLegacy ? { include_legacy: 'true' } : {}),
          hide_stale: hideStale,
          verdict: verdictFilter,
        });
        if (!loadEpoch.current.isCurrent(requestEpoch)) return;
        setWinners(result.winners);
        setTotal(result.pagination.total);
      }
    } catch (error) {
      if (!loadEpoch.current.isCurrent(requestEpoch)) return;
      console.error('Failed to load leaderboard:', error);
      // Don't leave a stale candidate table looking current — a stale gate
      // verdict is more misleading than a stale score. Clear + flag for a banner.
      if (viewMode === 'candidate') {
        setCandidates([]);
        setCandidateError(true);
      } else if (viewMode === 'category') {
        setFirmCategories([]);
        setTotal(0);
        setCategoryError(true);
      }
    } finally {
      if (loadEpoch.current.isCurrent(requestEpoch)) setLoading(false);
    }
  }, [viewMode, activeTab, page, filters, advancedFilters, sortConfig, profitPeriod, categoryPhase, showLegacy, hideStale, eligibleOnly, verdictFilter, selectedFirm, candidateFilters]);

  useEffect(() => {
    loadData();
  }, [loadData]);

  // Fetch firm-score coverage when a non-Apex firm is selected
  useEffect(() => {
    if (selectedFirm === 'apex') {
      setFirmCoverage(null);
      return;
    }
    api.firmScoreCoverage().then(setFirmCoverage).catch((err) => {
      console.error('firm coverage failed', err);
      setFirmCoverage(null);
    });
  }, [selectedFirm]);

  // Reset page when view mode changes
  useEffect(() => {
    if (initialOpportunityReplay.current) {
      // The mount URL effect runs before this effect. Skip both the initial
      // category pass and the ensuing opportunity-mode pass so its page/cursor
      // replay cannot be overwritten by React's effect ordering.
      if (viewMode === 'opportunity') initialOpportunityReplay.current = false;
      setExpandedCategory(null);
      return;
    }
    setPage(1);
    setExpandedCategory(null);
  }, [viewMode]);

  const handleSort = (key: string) => {
    setSortConfig((prev) => {
      if (prev.key === key) {
        return { key, order: prev.order === 'asc' ? 'desc' : 'asc' };
      }
      return { key, order: 'desc' };
    });
    setPage(1);
  };

  // #773 toggle a boolean per-gate filter for the candidate view.
  const toggleCandidateFilter = (key: keyof CandidateGateFilters) => {
    setCandidateFilters((prev) => ({ ...prev, [key]: prev[key] ? undefined : true }));
    setPage(1);
  };
  const hasCandidateFilters = Object.values(candidateFilters).some((v) => v !== undefined);

  const changeViewMode = (mode: ViewMode) => {
    setViewMode(mode);
    if (mode !== 'opportunity') {
      setUrlState(new URLSearchParams());
      if (window.location.search) router.replace('/leaderboard', { scroll: false });
    }
  };

  const handleAdvancedFilterChange = <K extends keyof AdvancedFilters>(
    key: K,
    value: AdvancedFilters[K]
  ) => {
    setAdvancedFilters((prev) => ({ ...prev, [key]: value }));
    setPage(1);
  };

  const clearAdvancedFilters = () => {
    setAdvancedFilters({});
    setPage(1);
  };

  const hasAdvancedFilters = Object.values(advancedFilters).some((v) => v !== undefined);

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
      key: 'name',
      label: 'Name',
      render: (value, row) => (
        <span className="font-medium text-ralph-text">
          {value ? String(value) : row.strategy_type_id}
        </span>
      ),
    },
    {
      key: 'strategy_type_id',
      label: 'Strategy',
      render: (value) => (
        <span className="text-ralph-muted">{String(value)}</span>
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
      key: 'base_timeframe',
      label: 'TF',
      render: (value, row) => {
        const tf = row.required_timeframes?.length > 1 
          ? row.required_timeframes.join('+') 
          : String(value || '1m');
        return (
          <span className={`font-mono text-xs px-1.5 py-0.5 rounded ${
            tf.includes('+') ? 'bg-purple-500/20 text-purple-400' : 'bg-ralph-bg text-ralph-muted'
          }`}>
            {tf}
          </span>
        );
      },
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
      key: 'fresh_score',
      label: 'Fresh',
      align: 'right',
      render: (value, row) => {
        const v = value as number | null | undefined;
        return (
          <div className="flex items-center justify-end gap-2">
            <span className={`font-mono ${
              v == null ? 'text-ralph-muted/40'
                : v < 30 ? 'text-red-400'
                : v < 50 ? 'text-orange-400'
                : v < 70 ? 'text-yellow-400'
                : 'text-green-400'
            }`}>
              {v != null ? Number(v).toFixed(1) : '-'}
            </span>
            <ScoreAgeBadge freshScoreAt={row.fresh_score_at} size="xs" showLabel={false} />
          </div>
        );
      },
    },
    {
      key: 'apex_pass_rate',
      label: 'Pass Rate',
      align: 'right',
      render: (value) => {
        const pct = Number(value) * 100;
        return (
          <span className={`font-mono ${pct >= 70 ? 'text-ralph-success' : pct >= 50 ? 'text-ralph-warning' : 'text-ralph-error'}`}>
            {value !== null && value !== undefined ? `${pct.toFixed(0)}%` : '-'}
          </span>
        );
      },
    },
    {
      key: 'phase1_score',
      label: 'Eval',
      align: 'right',
      render: (value) => (
        <span className="font-mono text-blue-400">
          {Number(value)?.toFixed(0) || '-'}%
        </span>
      ),
    },
    {
      key: 'phase2_score',
      label: 'PA',
      align: 'right',
      render: (value) => (
        <span className="font-mono text-green-400">
          {Number(value)?.toFixed(0) || '-'}%
        </span>
      ),
    },
    {
      key: 'phase3_score',
      label: 'Payout',
      align: 'right',
      render: (value) => (
        <span className="font-mono text-purple-400">
          {value != null ? (Number(value) / 10).toFixed(1) : '-'}
        </span>
      ),
    },
    {
      key: 'profit_factor',
      label: 'PF',
      align: 'right',
      render: (value) => (
        <span className={`font-mono ${Number(value) >= 2 ? 'text-ralph-success' : Number(value) >= 1.5 ? 'text-ralph-warning' : 'text-ralph-muted'}`}>
          {value !== null && value !== undefined ? Number(value).toFixed(2) : '-'}
        </span>
      ),
    },
    {
      key: 'avg_days_to_pass',
      label: `Avg Days (${profitPeriod}d)`,
      align: 'right',
      render: (value) => (
        <span className={`font-mono ${Number(value) <= 10 ? 'text-ralph-success' : Number(value) <= 20 ? 'text-ralph-warning' : 'text-ralph-muted'}`}>
          {value !== null && value !== undefined ? Number(value).toFixed(1) : '-'}
        </span>
      ),
    },
    {
      key: 'trades_per_day',
      label: 'Trades/Day',
      align: 'right',
      render: (value) => (
        <span className="font-mono text-ralph-muted">
          {value !== null && value !== undefined ? Number(value).toFixed(1) : '-'}
        </span>
      ),
    },
    {
      key: 'max_drawdown',
      label: 'Max DD',
      align: 'right',
      render: (value) => (
        <span className="font-mono text-ralph-error">
          {value !== null && value !== undefined ? `$${Math.abs(Number(value)).toLocaleString(undefined, { maximumFractionDigits: 0 })}` : '-'}
        </span>
      ),
    },
    {
      key: 'net_profit',
      label: `Profit (${profitPeriod}d)`,
      align: 'right',
      render: (value) => (
        <span className={`font-mono ${Number(value) >= 0 ? 'text-ralph-success' : 'text-ralph-error'}`}>
          ${Number(value)?.toLocaleString(undefined, { maximumFractionDigits: 0 }) || '-'}
        </span>
      ),
    },
    {
      // #596: honest live-RTH-realizable net, shown NEXT TO the 24/5 figures (not replacing them).
      key: 'rth_realizable_net',
      label: 'RTH Net (live)',
      align: 'right',
      render: (value, row) => {
        const v = value as number | null | undefined;
        const ratio = (row.rth_net_ratio ?? null) as number | null;
        if (v == null) return <span className="font-mono text-ralph-muted/40">-</span>;
        return (
          <div className="flex flex-col items-end leading-tight">
            <span className={`font-mono ${v >= 0 ? 'text-ralph-success' : 'text-ralph-error'}`}>
              ${Number(v).toLocaleString(undefined, { maximumFractionDigits: 0 })}
            </span>
            {ratio != null && (
              <span className="font-mono text-[10px] text-ralph-muted">
                {(Number(ratio) * 100).toFixed(0)}% of 24/5
              </span>
            )}
          </div>
        );
      },
    },
    {
      // #726 Session Grid: which session window the backtest re-ranked best. This is a
      // TUNING/research attribute (written by the non-blocking nightly session_grid_score
      // job), NOT a promotion signal — it optimizes against the same backtest whose realism
      // is on trial, so it is display-only and never gates promotion.
      key: 'best_session',
      label: 'Best Session',
      align: 'center',
      sortable: false,
      render: (value) => {
        const s = value as string | null | undefined;
        if (!s) {
          return (
            <span
              title="Not yet session-grid-scored (nightly tuning backlog)"
              className="font-mono text-ralph-muted/40"
            >
              -
            </span>
          );
        }
        const palette: Record<string, string> = {
          RTH: 'bg-blue-500/20 text-blue-300 border-blue-500/30',
          GLOBEX: 'bg-purple-500/20 text-purple-300 border-purple-500/30',
          OVERLAP: 'bg-teal-500/20 text-teal-300 border-teal-500/30',
          NY_EXT: 'bg-cyan-500/20 text-cyan-300 border-cyan-500/30',
          LONDON: 'bg-amber-500/20 text-amber-300 border-amber-500/30',
          ASIA: 'bg-rose-500/20 text-rose-300 border-rose-500/30',
        };
        const cls = palette[s] || 'bg-gray-500/20 text-gray-300 border-gray-500/30';
        return (
          <span
            title="Session-grid tuning hint (research only — not a promotion gate)"
            className={`inline-block px-2 py-0.5 text-xs font-medium rounded border ${cls}`}
          >
            {s}
          </span>
        );
      },
    },
    {
      key: 'refinement_status',
      label: 'Status',
      align: 'center',
      render: (value) => <StatusBadge status={value as RefinementStatus} />,
    },
  ];

  // V5.1: Mode-based tabs instead of phase tabs
  const tabs: { id: PhaseTab; label: string }[] = [
    { id: 'all', label: 'All' },
    { id: '1', label: 'Eval Winners' },
    { id: '2', label: 'PA Winners' },
  ];

  const categoryPhaseTabs: { id: CategoryPhase; label: string; tooltip: string }[] = [
    { id: '1', label: 'Eval', tooltip: 'Eval Winners: Strategies optimized for fast, reliable evaluation pass' },
    { id: '2', label: 'PA', tooltip: 'PA Winners: Strategies optimized for dollar extraction in funded accounts' },
  ];

  const totalPages = Math.ceil(total / pageSize);

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between flex-wrap gap-4">
        <div>
          <h1 className="text-2xl font-bold text-ralph-text">Leaderboard</h1>
          <p className="text-ralph-muted mt-1">
            {viewMode === 'opportunity'
              ? 'Canonical firm/product ranking by expected net received cash'
              : viewMode === 'category'
              ? 'Strategy categories grouped by type, instrument & timeframe'
              : 'Individual strategy ranking by V5.1 score'
            }
          </p>
        </div>
        
        <div className="flex items-center gap-4 flex-wrap">
        {viewMode !== 'candidate' && viewMode !== 'opportunity' && <div className="flex items-center gap-2" title="Hide rows whose current data cutoff is older than five days or unknown.">
          <span className="text-xs text-ralph-muted">Hide Stale</span>
          <button type="button" role="switch" aria-checked={hideStale} aria-label="Hide stale leaderboard rows"
            onClick={() => { setHideStale(!hideStale); setPage(1); }}
            className={`w-9 h-5 rounded-full transition-colors relative ${hideStale ? 'bg-ralph-accent' : 'bg-ralph-border'}`}
          >
            <div className={`w-3.5 h-3.5 bg-white rounded-full absolute top-0.5 transition-transform ${hideStale ? 'translate-x-4' : 'translate-x-0.5'}`} />
          </button>
        </div>}

        {viewMode === 'category' && <div className="flex items-center gap-2" title="Show only categories currently eligible under the selected firm's scoring lens.">
          <span className="text-xs text-ralph-muted">Eligible only</span>
          <button type="button" role="switch" aria-checked={eligibleOnly} aria-label="Show eligible categories only"
            onClick={() => { setEligibleOnly(!eligibleOnly); setPage(1); }}
            className={`w-9 h-5 rounded-full transition-colors relative ${eligibleOnly ? 'bg-ralph-accent' : 'bg-ralph-border'}`}
          >
            <div className={`w-3.5 h-3.5 bg-white rounded-full absolute top-0.5 transition-transform ${eligibleOnly ? 'translate-x-4' : 'translate-x-0.5'}`} />
          </button>
        </div>}

        {viewMode !== 'candidate' && viewMode !== 'opportunity' && (
        <div className="flex items-center gap-2" title="Filter by L1 edge verdict. Exclude rejected hides edge-rejected representatives; validated only shows just edge-validated winners.">
          <span className="text-xs text-ralph-muted">Verdict</span>
          <select
            value={verdictFilter}
            onChange={(e) => { setVerdictFilter(e.target.value as 'all' | 'validated_only' | 'exclude_rejected'); setPage(1); }}
            className="bg-ralph-bg border border-ralph-border rounded-md px-2 py-1 text-xs text-ralph-text focus:outline-none focus:border-ralph-accent"
          >
            <option value="exclude_rejected">Exclude rejected</option>
            <option value="validated_only">Validated only</option>
            <option value="all">All</option>
          </select>
        </div>
        )}

        {viewMode === 'individual' && <label className="flex items-center gap-2 cursor-pointer" title="Show archived winners from the pre-V5 engine">
          <span className="text-xs text-ralph-muted">Show Legacy</span>
          <div
            onClick={() => { setShowLegacy(!showLegacy); setPage(1); }}
            className={`w-9 h-5 rounded-full transition-colors relative ${showLegacy ? 'bg-ralph-accent' : 'bg-ralph-border'}`}
          >
            <div className={`w-3.5 h-3.5 bg-white rounded-full absolute top-0.5 transition-transform ${showLegacy ? 'translate-x-4' : 'translate-x-0.5'}`} />
          </div>
        </label>}

        {/* View Mode Toggle */}
        <div className="flex bg-ralph-bg rounded-lg p-1 border border-ralph-border">
          <button
            onClick={() => changeViewMode('category')}
            className={`px-4 py-2 text-sm rounded-md transition-colors flex items-center gap-2 ${
              viewMode === 'category'
                ? 'bg-ralph-card text-ralph-accent font-medium shadow-sm'
                : 'text-ralph-muted hover:text-ralph-text'
            }`}
          >
            <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 11H5m14 0a2 2 0 012 2v6a2 2 0 01-2 2H5a2 2 0 01-2-2v-6a2 2 0 012-2m14 0V9a2 2 0 00-2-2M5 11V9a2 2 0 012-2m0 0V5a2 2 0 012-2h6a2 2 0 012 2v2M7 7h10" />
            </svg>
            Categories
          </button>
          <button
            onClick={() => changeViewMode('individual')}
            className={`px-4 py-2 text-sm rounded-md transition-colors flex items-center gap-2 ${
              viewMode === 'individual'
                ? 'bg-ralph-card text-ralph-accent font-medium shadow-sm'
                : 'text-ralph-muted hover:text-ralph-text'
            }`}
          >
            <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 6h16M4 10h16M4 14h16M4 18h16" />
            </svg>
            Individual
          </button>
          {/* #773 Candidate view — gate-aware, shows non-leaders the category collapse hid */}
          <button
            onClick={() => changeViewMode('candidate')}
            className={`px-4 py-2 text-sm rounded-md transition-colors flex items-center gap-2 ${
              viewMode === 'candidate'
                ? 'bg-ralph-card text-ralph-accent font-medium shadow-sm'
                : 'text-ralph-muted hover:text-ralph-text'
            }`}
          >
            <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z" />
            </svg>
            Candidates
          </button>
          <button
            onClick={() => changeViewMode('opportunity')}
            className={`px-4 py-2 text-sm rounded-md transition-colors flex items-center gap-2 ${
              viewMode === 'opportunity'
                ? 'bg-ralph-card text-ralph-accent font-medium shadow-sm'
                : 'text-ralph-muted hover:text-ralph-text'
            }`}
          >
            <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 8c-2.2 0-4 1.1-4 2.5S9.8 13 12 13s4 1.1 4 2.5S14.2 18 12 18m0-10V6m0 12v2m9-8a9 9 0 11-18 0 9 9 0 0118 0z" />
            </svg>
            Opportunities
          </button>
        </div>
        </div>
      </div>

      {/* Tabs and Basic Filters */}
      {viewMode !== 'opportunity' && <div className="flex items-center gap-4 flex-wrap">
        {/* Phase tabs - show for both views with appropriate options */}
        {viewMode === 'category' ? (
          <div className="flex bg-ralph-bg rounded-lg p-1">
            {categoryPhaseTabs.map((tab) => (
              <button
                key={tab.id}
                onClick={() => {
                  setCategoryPhase(tab.id);
                  setPage(1);
                }}
                title={tab.tooltip}
                className={`px-4 py-2 text-sm rounded-md transition-colors ${
                  categoryPhase === tab.id
                    ? 'bg-ralph-card text-ralph-accent font-medium'
                    : 'text-ralph-muted hover:text-ralph-text'
                }`}
              >
                {tab.label}
              </button>
            ))}
          </div>
        ) : (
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
        )}

        {/* Firm Selector */}
        <div className="flex items-center gap-2">
          <select
              value={selectedFirm}
              onChange={(e) => {
                setSelectedFirm(e.target.value as PropFirm);
                setPage(1);
                setExpandedCategory(null);
              }}
              className="bg-ralph-bg border border-ralph-border rounded px-3 py-1.5 text-sm text-ralph-text focus:outline-none focus:ring-1 focus:ring-ralph-accent"
            >
              <option value="apex">Apex (Default)</option>
              <option value="tradeify">Tradeify</option>
              <option value="bulenox">Bulenox</option>
              <option value="mffu">MFFU</option>
              <option value="lucid">Lucid</option>
            </select>
            {selectedFirm !== 'apex' && (
              <span className="text-xs px-2 py-0.5 bg-yellow-500/20 text-yellow-400 rounded font-medium">
                {selectedFirm.charAt(0).toUpperCase() + selectedFirm.slice(1)} Scores
              </span>
            )}
          </div>

        {/* Basic Filters */}
        <div className="flex gap-2 ml-auto flex-wrap">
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

          {viewMode === 'individual' && (
            <select
              value={filters.status}
              onChange={(e) => {
                setFilters((f) => ({ ...f, status: e.target.value }));
                setPage(1);
              }}
              className="bg-ralph-bg border border-ralph-border rounded px-3 py-1.5 text-sm text-ralph-text focus:outline-none focus:ring-1 focus:ring-ralph-accent"
            >
              <option value="">All Statuses</option>
              <option value="pending">Pending</option>
              <option value="in_progress">Refining</option>
              <option value="completed">Refined</option>
            </select>
          )}
        </div>
      </div>}

      {viewMode === 'opportunity' && (
        <div className="bg-ralph-card border border-ralph-border rounded-lg p-4 space-y-3">
          <div className="flex flex-wrap items-end gap-3">
            <label className="flex min-w-[280px] flex-1 flex-col gap-1 text-xs uppercase tracking-wide text-ralph-muted">
              Firm, product and immutable snapshot
              <select
                aria-label="Opportunity product and snapshot"
                value={opportunityOptionKey}
                onChange={(event) => {
                  setUrlState(new URLSearchParams());
                  setOpportunityOptionKey(event.target.value);
                  setOpportunityCursors([null]);
                  setOpportunityResponse(null);
                  setPage(1);
                }}
                className="bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-sm normal-case tracking-normal text-ralph-text focus:outline-none focus:ring-1 focus:ring-ralph-accent"
              >
                {!opportunityOptions.length && <option value="">No published opportunity scopes</option>}
                {opportunityOptions.map((option) => (
                  <option key={opportunityKey(option)} value={opportunityKey(option)}>
                    {option.firm.toUpperCase()} · {option.plan} · ${option.account_size.toLocaleString()} · {option.stage === 'fresh_pa_conditional' ? 'fresh PA (prior costs sunk)' : 'new eval'} · {option.horizon_days}d
                  </option>
                ))}
              </select>
            </label>
            <label className="flex flex-col gap-1 text-xs uppercase tracking-wide text-ralph-muted">
              Evidence tier
              <select
                aria-label="Opportunity evidence tier"
                value={opportunityTier}
                onChange={(event) => {
                  setOpportunityTier(event.target.value as OpportunityEvidenceTier);
                  setOpportunityCursors([null]);
                  setOpportunityResponse(null);
                  setPage(1);
                }}
                className="bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-sm normal-case tracking-normal text-ralph-text focus:outline-none focus:ring-1 focus:ring-ralph-accent"
              >
                <option value="actionable">Actionable recommendation eligibility — exact execution proof</option>
                <option value="experimental">Experimental recommendation eligibility — valid economics</option>
                <option value="all">All — informational and exclusions</option>
              </select>
            </label>
          </div>
          <p className="text-xs text-ralph-muted">
            Server-ranked expected cash actually received minus complete incremental fees. This view is read-only and never changes an existing account assignment.
          </p>
        </div>
      )}

      {/* #773 Per-gate filters — only for candidate view. Generalises the old
          min/max trades-per-day + hide-stale block into gate-aware toggles. */}
      {viewMode === 'candidate' && (
        <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
          <div className="flex items-center justify-between mb-3">
            <h3 className="text-sm font-semibold text-ralph-text">Gate Filters</h3>
            {hasCandidateFilters && (
              <button
                onClick={() => { setCandidateFilters({}); setPage(1); }}
                className="text-xs text-ralph-accent hover:text-ralph-text"
              >
                Clear All
              </button>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {([
              { key: 'ny_validated_only', label: 'NY-validated', tip: 'session_verdict_kind=discovered AND best_session=RTH AND not stale — the gate-validated winners the category-best view hides' },
              { key: 'execution_verified_only', label: 'Execution-verified', tip: 'A live seat that passed execution verification exists' },
              { key: 'graduated_only', label: 'Graduated', tip: 'Graduated forward-test (eval or PA)' },
              { key: 'news_safe_only', label: 'News-safe', tip: 'Passes the news-safety gate' },
              { key: 'contract_compatible_only', label: 'Contract-compatible', tip: 'Passes the contract-compatibility gate' },
            ] as const).map((f) => {
              const active = !!candidateFilters[f.key];
              return (
                <button
                  key={f.key}
                  onClick={() => toggleCandidateFilter(f.key)}
                  title={f.tip}
                  className={`px-3 py-1.5 text-xs rounded-full border transition-colors ${
                    active
                      ? 'bg-ralph-accent/20 text-ralph-accent border-ralph-accent/40 font-medium'
                      : 'bg-ralph-bg text-ralph-muted border-ralph-border hover:text-ralph-text'
                  }`}
                >
                  {active ? '✓ ' : ''}{f.label}
                </button>
              );
            })}
            <label className="flex items-center gap-1.5 text-xs text-ralph-muted ml-2">
              <span className="uppercase tracking-wide">Min TPD</span>
              <input
                type="number"
                min={0}
                step={0.5}
                value={candidateFilters.min_tpd ?? ''}
                onChange={(e) => {
                  const v = e.target.value ? parseFloat(e.target.value) : undefined;
                  setCandidateFilters((prev) => ({ ...prev, min_tpd: Number.isFinite(v as number) ? v : undefined }));
                  setPage(1);
                }}
                placeholder="0"
                className="w-16 bg-ralph-bg border border-ralph-border rounded px-2 py-1 text-xs text-ralph-text focus:outline-none focus:ring-1 focus:ring-ralph-accent"
              />
            </label>
          </div>
        </div>
      )}

      {/* Advanced Filters - only for individual view */}
      {viewMode === 'individual' && (
        <div className="bg-ralph-card border border-ralph-border rounded-lg p-4">
          <div className="flex items-center justify-between mb-3">
            <h3 className="text-sm font-semibold text-ralph-text">Advanced Filters</h3>
            {hasAdvancedFilters && (
              <button
                onClick={clearAdvancedFilters}
                className="text-xs text-ralph-accent hover:text-ralph-text"
              >
                Clear All
              </button>
            )}
          </div>
          <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-4">
            <RangeInput
              label="Pass Rate %"
              minValue={advancedFilters.min_pass_rate}
              maxValue={advancedFilters.max_pass_rate}
              onMinChange={(v) => handleAdvancedFilterChange('min_pass_rate', v)}
              onMaxChange={(v) => handleAdvancedFilterChange('max_pass_rate', v)}
              minPlaceholder="0"
              maxPlaceholder="100"
              step={5}
            />
            <RangeInput
              label="Score"
              minValue={advancedFilters.min_score}
              maxValue={advancedFilters.max_score}
              onMinChange={(v) => handleAdvancedFilterChange('min_score', v)}
              onMaxChange={(v) => handleAdvancedFilterChange('max_score', v)}
              step={10}
            />
            <RangeInput
              label="Profit"
              minValue={advancedFilters.min_profit}
              maxValue={advancedFilters.max_profit}
              onMinChange={(v) => handleAdvancedFilterChange('min_profit', v)}
              onMaxChange={(v) => handleAdvancedFilterChange('max_profit', v)}
              prefix="$"
              step={1000}
            />
            <RangeInput
              label="Trades/Day"
              minValue={advancedFilters.min_trades_per_day}
              maxValue={advancedFilters.max_trades_per_day}
              onMinChange={(v) => handleAdvancedFilterChange('min_trades_per_day', v)}
              onMaxChange={(v) => handleAdvancedFilterChange('max_trades_per_day', v)}
              step={0.5}
            />
            <RangeInput
              label="Max Drawdown"
              minValue={advancedFilters.min_drawdown}
              maxValue={advancedFilters.max_drawdown}
              onMinChange={(v) => handleAdvancedFilterChange('min_drawdown', v)}
              onMaxChange={(v) => handleAdvancedFilterChange('max_drawdown', v)}
              prefix="$"
              step={500}
            />
            <RangeInput
              label="Profit Factor"
              minValue={advancedFilters.min_profit_factor}
              maxValue={advancedFilters.max_profit_factor}
              onMinChange={(v) => handleAdvancedFilterChange('min_profit_factor', v)}
              onMaxChange={(v) => handleAdvancedFilterChange('max_profit_factor', v)}
              step={0.1}
            />
            <RangeInput
              label="Avg Days"
              minValue={advancedFilters.min_avg_days}
              maxValue={advancedFilters.max_avg_days}
              onMinChange={(v) => handleAdvancedFilterChange('min_avg_days', v)}
              onMaxChange={(v) => handleAdvancedFilterChange('max_avg_days', v)}
              step={1}
            />
          </div>
        </div>
      )}

      {/* Table / Category View */}
      {viewMode === 'opportunity' ? (
        <>
          <OpportunityLeaderboard response={opportunityResponse} loading={loading} error={opportunityError} portfolioContext={opportunityPortfolio} />
          {opportunityResponse && opportunityResponse.pagination.total > pageSize && (
            <div className="flex items-center justify-between px-4 py-3 bg-ralph-card border border-ralph-border rounded-lg">
              <div className="text-sm text-ralph-muted">
                Showing {(page - 1) * pageSize + 1} - {Math.min(page * pageSize, opportunityResponse.pagination.total)} of {opportunityResponse.pagination.total} canonical rows
              </div>
              <div className="flex items-center gap-2">
                <button
                  onClick={() => setPage((current) => current - 1)}
                  disabled={page <= 1 || loading}
                  className="px-3 py-1 text-sm border border-ralph-border rounded hover:bg-ralph-bg disabled:opacity-50 disabled:cursor-not-allowed"
                >Previous</button>
                <span className="text-sm text-ralph-muted">Page {page}</span>
                <button
                  onClick={() => setPage((current) => current + 1)}
                  disabled={!opportunityResponse.pagination.has_more || !opportunityCursors[page] || loading}
                  className="px-3 py-1 text-sm border border-ralph-border rounded hover:bg-ralph-bg disabled:opacity-50 disabled:cursor-not-allowed"
                >Next</button>
              </div>
            </div>
          )}
        </>
      ) : viewMode === 'candidate' ? (
        /* #773 Candidate view — gate-aware, one row per (winner_id, firm) */
        <>
          {candidateError && !loading && (
            <div className="bg-red-500/10 border border-red-500/30 text-red-400 rounded-lg px-4 py-3 text-sm">
              Failed to load candidates — the gate data shown may be out of date. Retry by changing a filter or refreshing.
            </div>
          )}
          <CandidateLeaderboard
            candidates={candidates}
            loading={loading}
            page={page}
            pageSize={pageSize}
            sortConfig={sortConfig}
            onSort={handleSort}
          />
          {totalPages > 1 && (
            <div className="flex items-center justify-between px-4 py-3 bg-ralph-card border border-ralph-border rounded-lg">
              <div className="text-sm text-ralph-muted">
                Showing {(page - 1) * pageSize + 1} - {Math.min(page * pageSize, total)} of {total} candidates
              </div>
              <div className="flex items-center gap-2">
                <button
                  onClick={() => setPage(page - 1)}
                  disabled={page <= 1}
                  className="px-3 py-1 text-sm border border-ralph-border rounded hover:bg-ralph-bg disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  Previous
                </button>
                <span className="text-sm text-ralph-muted">Page {page} of {totalPages}</span>
                <button
                  onClick={() => setPage(page + 1)}
                  disabled={page >= totalPages}
                  className="px-3 py-1 text-sm border border-ralph-border rounded hover:bg-ralph-bg disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  Next
                </button>
              </div>
            </div>
          )}
        </>
      ) : viewMode === 'category' ? (
        <>
          {categoryError && !loading && (
            <div className="bg-red-500/10 border border-red-500/30 text-red-400 rounded-lg px-4 py-3 text-sm">
              Failed to load current category evidence. No cached ranking is being shown.
            </div>
          )}
          <CategoryLeaderboard
            categories={firmCategories}
            loading={loading}
            expandedKey={expandedCategory}
            onToggle={(key) => setExpandedCategory(expandedCategory === key ? null : key)}
            page={page}
            pageSize={pageSize}
            sortConfig={sortConfig}
            onSort={handleSort}
          />
          
          {/* Pagination for categories */}
          {totalPages > 1 && (
            <div className="flex items-center justify-between px-4 py-3 bg-ralph-card border border-ralph-border rounded-lg">
              <div className="text-sm text-ralph-muted">
                Showing {(page - 1) * pageSize + 1} - {Math.min(page * pageSize, total)} of {total} categories
              </div>
              <div className="flex items-center gap-2">
                <button
                  onClick={() => setPage(page - 1)}
                  disabled={page <= 1}
                  className="px-3 py-1 text-sm border border-ralph-border rounded hover:bg-ralph-bg disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  Previous
                </button>
                <span className="text-sm text-ralph-muted">
                  Page {page} of {totalPages}
                </span>
                <button
                  onClick={() => setPage(page + 1)}
                  disabled={page >= totalPages}
                  className="px-3 py-1 text-sm border border-ralph-border rounded hover:bg-ralph-bg disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  Next
                </button>
              </div>
            </div>
          )}
        </>
      ) : selectedFirm !== 'apex' ? (
        /* Firm-specific candidates table */
        <>
        {/* Coverage header — shows how much of the winner universe has been
            scored for this firm at each account size. */}
        {firmCoverage && (
          (() => {
            const rows = firmCoverage.by_firm.filter((r) => r.firm === selectedFirm);
            if (rows.length === 0) return (
              <div className="bg-ralph-card border border-ralph-border rounded-lg px-4 py-3 text-sm text-ralph-muted">
                No {selectedFirm.toUpperCase()} scores yet — backfill in progress. Unscored winners appear below with status <b className="text-yellow-400">Pending</b>.
              </div>
            );
            const total = firmCoverage.total_active_winners;
            const lr = firmCoverage.last_run;
            return (
              <div className="bg-ralph-card border border-ralph-border rounded-lg px-4 py-3 flex flex-wrap items-center gap-4">
                <span className="text-sm text-ralph-muted">
                  <span className="text-ralph-text font-medium">{selectedFirm.toUpperCase()}</span> coverage across <span className="font-mono">{total.toLocaleString()}</span> active winners:
                </span>
                {rows.map((r) => (
                  <span key={`${r.firm}-${r.account_size}`} className="text-sm">
                    <span className="text-ralph-muted">${r.account_size.toLocaleString()}:</span>{' '}
                    <span className="font-mono text-ralph-text">{r.scored.toLocaleString()}</span>
                    <span className="text-ralph-muted">/</span>
                    <span className="font-mono text-ralph-muted">{total.toLocaleString()}</span>{' '}
                    <span className={r.coverage_pct >= 95 ? 'text-green-400' : r.coverage_pct >= 50 ? 'text-yellow-400' : 'text-red-400'}>
                      ({r.coverage_pct}%)
                    </span>
                    {r.stale > 0 && <span className="text-orange-400 ml-1">· {r.stale} stale</span>}
                    {r.errors > 0 && <span className="text-red-400 ml-1">· {r.errors} err</span>}
                  </span>
                ))}
                {lr && (
                  <span className="text-xs text-ralph-muted ml-auto">
                    Last sweep: {new Date(lr.started_at).toLocaleString()} ·{' '}
                    {lr.scored} scored · {lr.unscored_remaining?.toLocaleString() ?? '?'} remaining
                    {lr.time_budget_hit && <span className="text-yellow-400 ml-1">(time cap hit)</span>}
                  </span>
                )}
              </div>
            );
          })()
        )}
        <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
          {/* Desktop table — hidden below lg */}
          <div className="hidden lg:block overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-ralph-border bg-ralph-bg/50">
                  <th className="text-left px-4 py-3 text-xs text-ralph-muted uppercase tracking-wide">#</th>
                  <th className="text-left px-4 py-3 text-xs text-ralph-muted uppercase tracking-wide">Name</th>
                  <th className="text-left px-4 py-3 text-xs text-ralph-muted uppercase tracking-wide">Strategy</th>
                  <th className="text-left px-4 py-3 text-xs text-ralph-muted uppercase tracking-wide">Instrument</th>
                  <th className="text-right px-4 py-3 text-xs text-ralph-muted uppercase tracking-wide">Apex Score</th>
                  <th className="text-right px-4 py-3 text-xs text-ralph-muted uppercase tracking-wide">
                    {selectedFirm.charAt(0).toUpperCase() + selectedFirm.slice(1)} Eval
                  </th>
                  <th className="text-right px-4 py-3 text-xs text-ralph-muted uppercase tracking-wide">
                    {selectedFirm.charAt(0).toUpperCase() + selectedFirm.slice(1)} PA
                  </th>
                  <th className="text-right px-4 py-3 text-xs text-ralph-muted uppercase tracking-wide">Pass Rate</th>
                  <th className="text-right px-4 py-3 text-xs text-ralph-muted uppercase tracking-wide">Avg Days</th>
                  <th className="text-center px-4 py-3 text-xs text-ralph-muted uppercase tracking-wide">Compatible</th>
                  <th className="text-center px-4 py-3 text-xs text-ralph-muted uppercase tracking-wide">Status</th>
                </tr>
              </thead>
              <tbody>
                {loading ? (
                  <tr>
                    <td colSpan={11} className="text-center py-12 text-ralph-muted">
                      <div className="flex items-center justify-center gap-2">
                        <div className="w-4 h-4 border-2 border-ralph-accent border-t-transparent rounded-full animate-spin" />
                        Loading firm scores...
                      </div>
                    </td>
                  </tr>
                ) : firmCandidates.length === 0 ? (
                  <tr>
                    <td colSpan={11} className="text-center py-12 text-ralph-muted">
                      No winners found
                    </td>
                  </tr>
                ) : (
                  firmCandidates.map((c, idx) => (
                    <tr
                      key={c.id}
                      onClick={() => router.push(`/explorer/${c.id}`)}
                      className="border-b border-ralph-border/30 hover:bg-ralph-bg/50 cursor-pointer transition-colors"
                    >
                      <td className="px-4 py-3 text-ralph-muted font-mono">
                        {(page - 1) * pageSize + idx + 1}
                      </td>
                      <td className="px-4 py-3 font-medium text-ralph-text">
                        {c.name || c.strategy_type_id}
                      </td>
                      <td className="px-4 py-3 text-ralph-muted">{c.strategy_type_id}</td>
                      <td className="px-4 py-3 text-ralph-muted">{c.instrument_id.replace('.v.0', '')}</td>
                      <td className="px-4 py-3 text-right font-mono text-ralph-accent">
                        {c.optimization_score?.toFixed(1) || '-'}
                      </td>
                      <td className="px-4 py-3 text-right font-mono">
                        {c.firm_eval_score != null ? (
                          <span className={c.firm_eval_score >= (c.phase1_score || 0) ? 'text-green-400' : 'text-red-400'}>
                            {Number(c.firm_eval_score).toFixed(1)}
                          </span>
                        ) : (
                          <span className="text-ralph-muted/50">Not scored</span>
                        )}
                      </td>
                      <td className="px-4 py-3 text-right font-mono">
                        {c.firm_pa_score != null ? (
                          <span className={c.firm_pa_score >= (c.phase2_score || 0) ? 'text-green-400' : 'text-red-400'}>
                            {Number(c.firm_pa_score).toFixed(1)}
                          </span>
                        ) : (
                          <span className="text-ralph-muted/50">Not scored</span>
                        )}
                      </td>
                      <td className="px-4 py-3 text-right font-mono">
                        {c.firm_eval_pass_rate != null ? (
                          <span className={Number(c.firm_eval_pass_rate) >= 0.7 ? 'text-green-400' : Number(c.firm_eval_pass_rate) >= 0.5 ? 'text-yellow-400' : 'text-red-400'}>
                            {(Number(c.firm_eval_pass_rate) * 100).toFixed(0)}%
                          </span>
                        ) : '-'}
                      </td>
                      <td className="px-4 py-3 text-right font-mono text-ralph-muted">
                        {c.firm_eval_avg_days != null ? Number(c.firm_eval_avg_days).toFixed(1) : '-'}
                      </td>
                      <td className="px-4 py-3 text-center">
                        {c.firm_compatible === true ? (
                          <span className="text-green-400">Yes</span>
                        ) : c.firm_compatible === false ? (
                          <span className="text-red-400">No</span>
                        ) : (
                          <span className="text-ralph-muted/50">-</span>
                        )}
                      </td>
                      <td className="px-4 py-3 text-center">
                        {(() => {
                          const s = c.firm_score_status ?? 'pending';
                          const classes: Record<string, string> = {
                            scored: 'bg-green-500/20 text-green-400 border-green-500/30',
                            pending: 'bg-yellow-500/20 text-yellow-400 border-yellow-500/30',
                            stale: 'bg-orange-500/20 text-orange-400 border-orange-500/30',
                            error: 'bg-red-500/20 text-red-400 border-red-500/30',
                            incompatible: 'bg-gray-500/20 text-gray-400 border-gray-500/30',
                          };
                          const label = s.charAt(0).toUpperCase() + s.slice(1);
                          return (
                            <span
                              title={c.firm_error || (s === 'stale' ? 'Scored against older data' : '')}
                              className={`inline-block px-2 py-0.5 text-xs font-medium rounded border ${classes[s] || classes.pending}`}
                            >
                              {label}
                            </span>
                          );
                        })()}
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>

          {/* Mobile cards — every desktop column present as a labeled row.
              Whole card tappable; navigates to /explorer/{id} like the desktop row. */}
          <div className="lg:hidden">
            {loading ? (
              <div className="px-4 py-12 text-center text-ralph-muted">
                <div className="flex items-center justify-center gap-2">
                  <div className="w-4 h-4 border-2 border-ralph-accent border-t-transparent rounded-full animate-spin" />
                  Loading firm scores...
                </div>
              </div>
            ) : firmCandidates.length === 0 ? (
              <div className="px-4 py-12 text-center text-ralph-muted">No winners found</div>
            ) : (
              <div className="divide-y divide-ralph-border">
                {firmCandidates.map((c, idx) => {
                  const firmName = selectedFirm.charAt(0).toUpperCase() + selectedFirm.slice(1);
                  const status = c.firm_score_status ?? 'pending';
                  const statusClasses: Record<string, string> = {
                    scored: 'bg-green-500/20 text-green-400 border-green-500/30',
                    pending: 'bg-yellow-500/20 text-yellow-400 border-yellow-500/30',
                    stale: 'bg-orange-500/20 text-orange-400 border-orange-500/30',
                    error: 'bg-red-500/20 text-red-400 border-red-500/30',
                    incompatible: 'bg-gray-500/20 text-gray-400 border-gray-500/30',
                  };
                  const statusLabel = status.charAt(0).toUpperCase() + status.slice(1);
                  return (
                    <div
                      key={c.id}
                      onClick={() => router.push(`/explorer/${c.id}`)}
                      className="p-4 space-y-2 cursor-pointer active:bg-ralph-bg transition-colors"
                    >
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">#</div>
                        <div className="text-sm text-right text-ralph-muted font-mono">
                          {(page - 1) * pageSize + idx + 1}
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Name</div>
                        <div className="text-sm text-right font-medium text-ralph-text min-w-0 break-words">
                          {c.name || c.strategy_type_id}
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Strategy</div>
                        <div className="text-sm text-right text-ralph-muted">{c.strategy_type_id}</div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Instrument</div>
                        <div className="text-sm text-right text-ralph-muted">
                          {c.instrument_id.replace('.v.0', '')}
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Apex Score</div>
                        <div className="text-sm text-right font-mono text-ralph-accent">
                          {c.optimization_score?.toFixed(1) || '-'}
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">{firmName} Eval</div>
                        <div className="text-sm text-right font-mono">
                          {c.firm_eval_score != null ? (
                            <span className={c.firm_eval_score >= (c.phase1_score || 0) ? 'text-green-400' : 'text-red-400'}>
                              {Number(c.firm_eval_score).toFixed(1)}
                            </span>
                          ) : (
                            <span className="text-ralph-muted/50">Not scored</span>
                          )}
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">{firmName} PA</div>
                        <div className="text-sm text-right font-mono">
                          {c.firm_pa_score != null ? (
                            <span className={c.firm_pa_score >= (c.phase2_score || 0) ? 'text-green-400' : 'text-red-400'}>
                              {Number(c.firm_pa_score).toFixed(1)}
                            </span>
                          ) : (
                            <span className="text-ralph-muted/50">Not scored</span>
                          )}
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Pass Rate</div>
                        <div className="text-sm text-right font-mono">
                          {c.firm_eval_pass_rate != null ? (
                            <span className={Number(c.firm_eval_pass_rate) >= 0.7 ? 'text-green-400' : Number(c.firm_eval_pass_rate) >= 0.5 ? 'text-yellow-400' : 'text-red-400'}>
                              {(Number(c.firm_eval_pass_rate) * 100).toFixed(0)}%
                            </span>
                          ) : (
                            '-'
                          )}
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Avg Days</div>
                        <div className="text-sm text-right font-mono text-ralph-muted">
                          {c.firm_eval_avg_days != null ? Number(c.firm_eval_avg_days).toFixed(1) : '-'}
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Compatible</div>
                        <div className="text-sm text-right">
                          {c.firm_compatible === true ? (
                            <span className="text-green-400">Yes</span>
                          ) : c.firm_compatible === false ? (
                            <span className="text-red-400">No</span>
                          ) : (
                            <span className="text-ralph-muted/50">-</span>
                          )}
                        </div>
                      </div>
                      <div className="flex items-start justify-between gap-3">
                        <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">Status</div>
                        <div className="text-sm text-right">
                          <span
                            title={c.firm_error || (status === 'stale' ? 'Scored against older data' : '')}
                            className={`inline-block px-2 py-0.5 text-xs font-medium rounded border ${statusClasses[status] || statusClasses.pending}`}
                          >
                            {statusLabel}
                          </span>
                        </div>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
          {/* Pagination */}
          {totalPages > 1 && (
            <div className="flex items-center justify-between px-4 py-3 border-t border-ralph-border">
              <div className="text-sm text-ralph-muted">
                Showing {(page - 1) * pageSize + 1} - {Math.min(page * pageSize, firmTotal)} of {firmTotal}
              </div>
              <div className="flex items-center gap-2">
                <button
                  onClick={() => setPage(page - 1)}
                  disabled={page <= 1}
                  className="px-3 py-1 text-sm border border-ralph-border rounded hover:bg-ralph-bg disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  Previous
                </button>
                <span className="text-sm text-ralph-muted">Page {page} of {totalPages}</span>
                <button
                  onClick={() => setPage(page + 1)}
                  disabled={page >= totalPages}
                  className="px-3 py-1 text-sm border border-ralph-border rounded hover:bg-ralph-bg disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  Next
                </button>
              </div>
            </div>
          )}
        </div>
        </>
      ) : (
        <DataTable
          data={winners}
          columns={columns}
          loading={loading}
          sortable={true}
          defaultSort={sortConfig}
          onSort={handleSort}
          pagination={{
            total,
            page,
            pageSize,
          }}
          onPageChange={setPage}
          onRowClick={(row) => router.push(`/explorer/${row.id}`)}
          emptyMessage="No strategies found matching your criteria"
        />
      )}
    </div>
  );
}
