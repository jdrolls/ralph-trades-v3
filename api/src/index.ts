/**
 * Ralph Trades V3 - Hono REST API
 */

import { Hono } from 'hono';
import { cors } from 'hono/cors';
import { logger } from 'hono/logger';
import { sql } from './db';

const app = new Hono();

// Middleware
const allowedOrigins = [
  'https://ralph.rhds.dev',
  ...(process.env.NODE_ENV !== 'production' ? ['http://localhost:3000'] : []),
];
app.use('*', cors({
  origin: allowedOrigins,
  credentials: true,
  allowMethods: ['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'],
}));
app.use('*', logger());

// ─── Issue #21 — bearer auth on mutating routes ────────────────────────────
// Defense-in-depth. Even if port 4000 leaks (UFW slip, SSRF, localhost compromise),
// callers without the shared secret can't enable strategies, mutate prop-farm
// accounting, or stop the engine. Read-only routes stay open — they're already
// fronted by the dashboard's CF Access boundary, and the blast radius of a leaked
// GET is bounded.
const INTERNAL_SECRET = process.env.RALPH_API_INTERNAL_SECRET ?? '';
const IS_PROD = process.env.NODE_ENV === 'production';

if (IS_PROD && INTERNAL_SECRET.length < 32) {
  console.error(
    '[ralph-api] FATAL: RALPH_API_INTERNAL_SECRET must be set to a value of >= 32 chars in production. Refusing to start.',
  );
  process.exit(1);
}

const AUTH_EXEMPT_PATHS = new Set(['/health', '/api/health']);
const MUTATING_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);

function timingSafeEqualStr(a: string, b: string): boolean {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

app.use('*', async (c, next) => {
  if (!MUTATING_METHODS.has(c.req.method)) return next();
  const path = new URL(c.req.url).pathname;
  if (AUTH_EXEMPT_PATHS.has(path)) return next();

  if (!INTERNAL_SECRET) {
    // Reachable in dev only (prod bails above). Loud-fail so devs notice.
    return c.json({ error: 'api-auth-not-configured' }, 503);
  }

  const header = c.req.header('authorization') ?? '';
  const expected = `Bearer ${INTERNAL_SECRET}`;
  if (!timingSafeEqualStr(header, expected)) {
    return c.json({ error: 'unauthorized' }, 401);
  }
  return next();
});

// Health check
const healthHandler = (c: any) => c.json({ status: 'ok', version: '5.1.1' });
app.get('/health', healthHandler);
app.get('/api/health', healthHandler);

// ═══════════════════════════════════════════════════════════════════════════
// STATS
// ═══════════════════════════════════════════════════════════════════════════

// V6: Databento data cutoff — the moment the bulk re-score on clean Databento
// bars completed. Top-card aggregates (Total Runs, Winners Found) filter at this
// timestamp so the dashboard reflects post-migration reality, not the contaminated
// NinjaTrader-era backfill from V5.1. Tier card uses the same cutoff (issue #2).
const FRESH_CUTOFF = '2026-04-26 15:11:00';

// Cache stats for 60s — the runs table is 46GB and grows constantly; hitting it with
// 6 independent sub-queries on every dashboard poll causes 12s+ timeouts under engine load.
let _statsCache: { data: Record<string, unknown>; ts: number } | null = null;
const STATS_CACHE_TTL = 60_000;

app.get('/api/stats', async (c) => {
  const now = Date.now();
  if (_statsCache && now - _statsCache.ts < STATS_CACHE_TTL) {
    return c.json(_statsCache.data);
  }

  // V6: Only count Databento-era runs and Databento-validated winners.
  const [runsRow, winnersRow] = await Promise.all([
    sql`
      SELECT
        COUNT(*)                                                              AS total_runs,
        COALESCE(MAX(phase1_score) FILTER (WHERE phase1_score > 0) / 100.0, 0) AS apex_phase1_pass_rate,
        COALESCE(MAX(phase2_score) FILTER (WHERE phase2_score > 0) / 100.0, 0) AS apex_phase2_pass_rate,
        COALESCE(MAX(phase3_score) FILTER (WHERE phase3_score > 0) / 100.0, 0) AS apex_phase3_pass_rate,
        COUNT(*) FILTER (WHERE passed_filter = true)                         AS total_winners,
        COUNT(*) FILTER (WHERE run_timestamp > NOW() - INTERVAL '24 hours') AS runs_today
      FROM runs
      WHERE run_timestamp >= ${FRESH_CUTOFF}::timestamp
    `,
    sql`
      SELECT COUNT(*) AS apex_winners
      FROM winners
      WHERE status NOT IN ('invalid_contract_size', 'archived')
        AND fresh_score IS NOT NULL
        AND fresh_score_at >= ${FRESH_CUTOFF}::timestamp
    `,
  ]);

  const data = { ...runsRow[0], ...winnersRow[0] };
  _statsCache = { data, ts: now };
  return c.json(data);
});

app.get('/api/trades/:runId', async (c) => {
  const runId = c.req.param('runId');
  
  // Try multiple possible locations for trades file
  const possiblePaths = [
    `../engine/data/trades/${runId}.csv`,
    `../engine/trades/${runId}.csv`,
    `../data/trades/${runId}.csv`,
  ];
  
  for (const filePath of possiblePaths) {
    try {
      const file = Bun.file(filePath);
      if (await file.exists()) {
        return new Response(file, {
          headers: {
            'Content-Type': 'text/csv',
            'Content-Disposition': `attachment; filename="trades_${runId}.csv"`,
          },
        });
      }
    } catch (e) {
      // Try next path
    }
  }
  
  // If no file found, generate trades from raw_results if available
  try {
    const runs = await sql`
      SELECT raw_results FROM runs WHERE id = ${runId}
    `;
    
    if (runs.length > 0 && runs[0].raw_results?.trades) {
      const trades = runs[0].raw_results.trades;
      const csv = generateTradesCSV(trades);
      return new Response(csv, {
        headers: {
          'Content-Type': 'text/csv',
          'Content-Disposition': `attachment; filename="trades_${runId}.csv"`,
        },
      });
    }
  } catch (e) {
    console.error('Error generating trades CSV:', e);
  }
  
  return c.json({ 
    error: 'Trades not available', 
    message: 'Trade data is not stored for this run. Try exporting the report instead.' 
  }, 404);
});

// Helper: Generate CSV from trades array
function generateTradesCSV(trades: Array<Record<string, unknown>>): string {
  if (!trades || trades.length === 0) {
    return 'No trades available';
  }
  
  const headers = Object.keys(trades[0]);
  const rows = trades.map(trade => 
    headers.map(h => {
      const val = trade[h];
      if (val === null || val === undefined) return '';
      if (typeof val === 'string' && val.includes(',')) return `"${val}"`;
      return String(val);
    }).join(',')
  );
  
  return [headers.join(','), ...rows].join('\n');
}

// ═══════════════════════════════════════════════════════════════════════════
// ENGINE CONTROL
// ═══════════════════════════════════════════════════════════════════════════

app.get('/api/engine/status', async (c) => {
  try {
    const statusFile = Bun.file('../engine/state/status.json');
    if (await statusFile.exists()) {
      const status = await statusFile.json();
      return c.json(status);
    }
    return c.json({ running: true, current_task: 'Unknown', last_update: '' });
  } catch (e) {
    return c.json({ running: false, error: String(e) });
  }
});

// ═══════════════════════════════════════════════════════════════════════════
// EXPORTS (V3.5.1 - Fixed and enhanced)
// ═══════════════════════════════════════════════════════════════════════════

// Export strategy report as JSON
app.get('/api/export/report/:id', async (c) => {
  const id = c.req.param('id');
  
  const winners = await sql`
    SELECT 
      w.*,
      r.parameters,
      r.net_profit,
      r.win_rate,
      r.profit_factor,
      r.max_drawdown,
      r.total_trades,
      r.sharpe_ratio,
      r.backtest_start,
      r.backtest_end,
      r.apex_phase1_pr90,
      r.apex_phase2_pr90,
      r.apex_phase3_pr365,
      r.apex_potential_score,
      r.raw_results
    FROM winners w
    JOIN runs r ON r.id = w.run_id
    WHERE w.id = ${id}
  `;
  
  if (winners.length === 0) {
    return c.json({ error: 'Winner not found' }, 404);
  }
  
  const row = winners[0];
  const apex = row.raw_results?.apex || {};
  
  const report = {
    // Strategy Identity
    id: row.id,
    name: row.name,
    strategy_type: row.strategy_type_id,
    instrument: row.instrument_id.replace('.v.0', ''),
    created_at: row.created_at,
    
    // Parameters
    parameters: row.parameters,
    
    // Performance Metrics
    performance: {
      net_profit: row.net_profit,
      sharpe_ratio: row.sharpe_ratio,
      deflated_sharpe: row.deflated_sharpe,
      profit_factor: row.profit_factor,
      win_rate: row.win_rate,
      total_trades: row.total_trades,
      max_drawdown: row.max_drawdown,
    },
    
    // Apex Phase Results
    apex: {
      potential_score: row.apex_potential_score,
      best_phase: row.apex_phase,
      best_pass_rate: row.apex_pass_rate,
      recommended_contracts: row.apex_contracts,
      avg_days_to_pass: row.apex_avg_days,
      phase1: {
        pass_rate_90d: row.apex_phase1_pr90,
        avg_days: apex.phase1?.avg_days ?? null,
      },
      phase2: {
        pass_rate_90d: row.apex_phase2_pr90,
        avg_days: apex.phase2?.avg_days ?? null,
      },
      phase3: {
        pass_rate_365d: row.apex_phase3_pr365,
        avg_days: apex.phase3?.avg_days ?? null,
      },
    },
    
    // Backtest Period
    backtest: {
      start: row.backtest_start,
      end: row.backtest_end,
    },
    
    // Validation Metrics
    validation: {
      dsr_confidence: row.dsr_confidence,
      trials_at_discovery: row.trials_at_discovery,
      robustness_score: row.robustness_score,
      refinement_status: row.refinement_status,
    },
    
    // Export Metadata
    export_metadata: {
      exported_at: new Date().toISOString(),
      ralph_version: '5.1.1',
    }
  };
  
  // Return as downloadable JSON
  return new Response(JSON.stringify(report, null, 2), {
    headers: {
      'Content-Type': 'application/json',
      'Content-Disposition': `attachment; filename="${row.name || row.id}_report.json"`,
    },
  });
});

// Export NinjaScript C# strategy code
app.get('/api/export/ninjascript/:id', async (c) => {
  const id = c.req.param('id');
  
  const winners = await sql`
    SELECT 
      w.*,
      r.parameters,
      st.parameter_schema
    FROM winners w
    JOIN runs r ON r.id = w.run_id
    JOIN strategy_types st ON st.id = w.strategy_type_id
    WHERE w.id = ${id}
  `;
  
  if (winners.length === 0) {
    return c.json({ error: 'Winner not found' }, 404);
  }
  
  const row = winners[0];
  const params = row.parameters || {};
  const strategyName = (row.name || `Ralph_${row.strategy_type_id}`).replace(/[^a-zA-Z0-9]/g, '');
  const instrument = row.instrument_id.replace('.v.0', '');
  
  // Generate NinjaScript C# code based on strategy type
  const ninjaScript = generateNinjaScript(
    strategyName,
    row.strategy_type_id,
    instrument,
    params,
    row.apex_contracts || 1
  );
  
  return new Response(ninjaScript, {
    headers: {
      'Content-Type': 'text/plain',
      'Content-Disposition': `attachment; filename="${strategyName}.cs"`,
    },
  });
});

// Export trades CSV for a winner (looks up run_id from winner)
app.get('/api/export/trades/:id', async (c) => {
  const id = c.req.param('id');
  
  // Get the winner's run_id and name
  const winners = await sql`
    SELECT w.run_id, w.name, w.id
    FROM winners w
    WHERE w.id = ${id}
  `;
  
  if (winners.length === 0) {
    return c.json({ error: 'Winner not found' }, 404);
  }
  
  const winner = winners[0];
  const runId = winner.run_id;
  const strategyName = (winner.name || winner.id).replace(/[^a-zA-Z0-9]/g, '');
  
  // Try multiple possible locations for trades file
  const possiblePaths = [
    `../engine/data/trades/${runId}.csv`,
    `../engine/trades/${runId}.csv`,
    `../data/trades/${runId}.csv`,
  ];
  
  for (const filePath of possiblePaths) {
    try {
      const file = Bun.file(filePath);
      if (await file.exists()) {
        return new Response(file, {
          headers: {
            'Content-Type': 'text/csv',
            'Content-Disposition': `attachment; filename="${strategyName}_trades.csv"`,
          },
        });
      }
    } catch (e) {
      // Try next path
    }
  }
  
  // If no file found, generate trades from raw_results if available
  try {
    const runs = await sql`
      SELECT raw_results FROM runs WHERE id = ${runId}
    `;
    
    if (runs.length > 0 && runs[0].raw_results?.trades) {
      const trades = runs[0].raw_results.trades;
      const csv = generateTradesCSV(trades);
      return new Response(csv, {
        headers: {
          'Content-Type': 'text/csv',
          'Content-Disposition': `attachment; filename="${strategyName}_trades.csv"`,
        },
      });
    }
  } catch (e) {
    console.error('Error generating trades CSV:', e);
  }
  
  return c.json({ 
    error: 'Trades not available', 
    message: 'Trade data is not stored for this strategy. The engine may not have saved individual trades for this backtest run.' 
  }, 404);
});

// Helper: Generate NinjaScript code
function generateNinjaScript(
  name: string,
  strategyType: string,
  instrument: string,
  params: Record<string, unknown>,
  contracts: number
): string {
  const tpTicks = params.tp_ticks || 40;
  const slTicks = params.sl_ticks || 20;
  
  // Strategy-specific parameter extraction with backward compatibility
  // VA: lookback (new) or default 50
  // Donchian: period (new) or window (old) or default 20
  // Trend: fast_period/slow_period (new) or fast/slow (old)
  // ORB: range_period (new) or orb_minutes (old) or default 30
  let period: number;
  if (strategyType === 'va') {
    period = Number(params.lookback) || 50;  // VA default is 50
  } else if (strategyType === 'orb') {
    period = Number(params.range_period) || Number(params.orb_minutes) || 30;
  } else {
    period = Number(params.period) || Number(params.window) || 20;
  }
  
  // VA-specific: std_mult for band width (default 2.0)
  const stdMult = Number(params.std_mult) || 2.0;
  
  // Trend-specific: fast/slow periods
  const fastPeriod = Number(params.fast_period) || Number(params.fast) || 9;
  const slowPeriod = Number(params.slow_period) || Number(params.slow) || 21;
  
  // Trend MTF-specific: higher timeframe EMA period
  const htfEmaPeriod = Number(params.htf_ema_period) || 20;
  
  // Sanitize name to valid C# identifier
  const safeName = name.replace(/[^a-zA-Z0-9_]/g, '');
  
  return `#region Using declarations
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.ComponentModel.DataAnnotations;
using System.Linq;
using System.Text;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Input;
using System.Windows.Media;
using System.Xml.Serialization;
using NinjaTrader.Cbi;
using NinjaTrader.Gui;
using NinjaTrader.Gui.Chart;
using NinjaTrader.Gui.SuperDom;
using NinjaTrader.Gui.Tools;
using NinjaTrader.Data;
using NinjaTrader.NinjaScript;
using NinjaTrader.Core.FloatingPoint;
using NinjaTrader.NinjaScript.Indicators;
using NinjaTrader.NinjaScript.DrawingTools;
#endregion

namespace NinjaTrader.NinjaScript.Strategies
{
    /// <summary>
    /// Ralph Trades V3.14 - Auto-Generated Strategy
    /// Strategy: ${strategyType}
    /// Instrument: ${instrument}
    /// Generated: ${new Date().toISOString()}
    /// 
    /// IMPORTANT: This is a template. Review and test before live trading.
    /// </summary>
    public class ${safeName} : Strategy
    {
        #region Variables
        private int tpTicks = ${tpTicks};
        private int slTicks = ${slTicks};
        private int period = ${period};
        private double stdMult = ${stdMult};
        private int fastPeriod = ${fastPeriod};
        private int slowPeriod = ${slowPeriod};
        private int contracts = ${contracts};
${strategyType === 'trend_mtf' ? `        private int htfEmaPeriod = ${htfEmaPeriod};\n` : ''}        // Apex Guardrail Variables
        private double sessionStartEquity = 0;
        private double dailyPnL = 0;
        private int apexDailyLossLimit = 1000;
        private bool apexDrawdownAlert = true;
        
        // Re-entry cooldown (match Python backtest behavior)
        private int lastExitBar = -1;
        #endregion
        
        protected override void OnStateChange()
        {
            if (State == State.SetDefaults)
            {
                Description = "Ralph Trades ${strategyType} strategy on ${instrument}";
                Name = "${safeName}";
                Calculate = Calculate.OnBarClose;
                EntriesPerDirection = 1;
                EntryHandling = EntryHandling.AllEntries;
                IsExitOnSessionCloseStrategy = true;
                ExitOnSessionCloseSeconds = 30;
                IsFillLimitOnTouch = false;
                MaximumBarsLookBack = MaximumBarsLookBack.TwoHundredFiftySix;
                OrderFillResolution = OrderFillResolution.Standard;
                Slippage = 2;
                StartBehavior = StartBehavior.WaitUntilFlat;
                TimeInForce = TimeInForce.Gtc;
                TraceOrders = false;
                RealtimeErrorHandling = RealtimeErrorHandling.StopCancelClose;
                StopTargetHandling = StopTargetHandling.PerEntryExecution;
                BarsRequiredToTrade = ${Number(period) + 5};
            }
            else if (State == State.Configure)
            {
                // CRITICAL: Force 1-minute bars to match Python backtest
                // Ralph uses 1-minute DataBento bars - this ensures parity
                AddDataSeries(BarsPeriodType.Minute, 1);
${strategyType === 'trend_mtf' ? `                // MTF: Add 15-minute data series for higher timeframe filter (BarsInProgress = 2)\n                AddDataSeries(BarsPeriodType.Minute, 15);\n` : ''}                
                // Set profit target and stop loss
                SetProfitTarget(CalculationMode.Ticks, TpTicks);
                SetStopLoss(CalculationMode.Ticks, SlTicks);
            }
            else if (State == State.DataLoaded)
            {
                // Initialize Apex guardrails
                sessionStartEquity = Account.Get(AccountItem.CashValue, Currency.UsDollar);
                dailyPnL = 0;
            }
        }
        
        protected override void OnExecutionUpdate(Execution execution, string executionId, double price, int quantity, MarketPosition marketPosition, string orderId, DateTime time)
        {
            // Track exits for re-entry cooldown
            if (execution.Order != null && (execution.Order.Name == "Stop loss" || execution.Order.Name == "Profit target"))
            {
                lastExitBar = CurrentBar;
            }
        }
        
        protected override void OnBarUpdate()
        {
            if (CurrentBar < BarsRequiredToTrade)
                return;
${strategyType === 'trend_mtf' ? `            \n            // MTF: Only process on primary (1-min) bars, skip secondary series updates\n            if (BarsInProgress != 0)\n                return;\n            \n            // Ensure 15-min series (BarsInProgress=2) has enough bars\n            if (CurrentBars[2] < HtfEmaPeriod + 1)\n                return;\n` : ''}
            
            // CRITICAL: Session filter - block entries at/after 4:59 PM ET
            // Python allows entries from midnight to 4:58 PM ET (blocks bar_hour >= 16 && bar_minute >= 59)
            int currentTime = ToTime(Time[0]);
            if (currentTime >= 165900)
                return;
            
            // CRITICAL: Re-entry cooldown - prevent same-bar re-entry after exit
            // Python advances to next bar after exit before checking new signals
            if (lastExitBar >= 0 && CurrentBar <= lastExitBar + 1)
                return;
            
            // Apex Daily Loss Limit Check
            if (ApexDailyLossLimit > 0)
            {
                double currentEquity = Account.Get(AccountItem.CashValue, Currency.UsDollar);
                dailyPnL = currentEquity - sessionStartEquity;
                
                if (dailyPnL <= -ApexDailyLossLimit)
                {
                    if (Position.MarketPosition != MarketPosition.Flat)
                    {
                        if (Position.MarketPosition == MarketPosition.Long)
                            ExitLong("Apex Loss Limit");
                        else if (Position.MarketPosition == MarketPosition.Short)
                            ExitShort("Apex Loss Limit");
                    }
                    return; // Stop trading for the day
                }
            }
            
${getStrategyLogic(strategyType, period)}
        }
        
        #region Properties
        [NinjaScriptProperty]
        [Range(1, int.MaxValue)]
        [Display(Name="Take Profit (Ticks)", Order=1, GroupName="Parameters")]
        public int TpTicks
        { get { return tpTicks; } set { tpTicks = Math.Max(1, value); } }
        
        [NinjaScriptProperty]
        [Range(1, int.MaxValue)]
        [Display(Name="Stop Loss (Ticks)", Order=2, GroupName="Parameters")]
        public int SlTicks
        { get { return slTicks; } set { slTicks = Math.Max(1, value); } }
        
        [NinjaScriptProperty]
        [Range(1, int.MaxValue)]
        [Display(Name="Period", Order=3, GroupName="Parameters")]
        public int Period
        { get { return period; } set { period = Math.Max(1, value); } }
        
        [NinjaScriptProperty]
        [Range(0.1, 5.0)]
        [Display(Name="Std Multiplier", Order=4, GroupName="Parameters")]
        public double StdMult
        { get { return stdMult; } set { stdMult = Math.Max(0.1, value); } }
        
        [NinjaScriptProperty]
        [Range(1, int.MaxValue)]
        [Display(Name="Fast Period", Order=5, GroupName="Parameters")]
        public int FastPeriod
        { get { return fastPeriod; } set { fastPeriod = Math.Max(1, value); } }
        
        [NinjaScriptProperty]
        [Range(1, int.MaxValue)]
        [Display(Name="Slow Period", Order=6, GroupName="Parameters")]
        public int SlowPeriod
        { get { return slowPeriod; } set { slowPeriod = Math.Max(1, value); } }
        
        [NinjaScriptProperty]
        [Range(1, int.MaxValue)]
        [Display(Name="Contracts", Order=7, GroupName="Parameters")]
        public int Contracts
        { get { return contracts; } set { contracts = Math.Max(1, value); } }
${strategyType === 'trend_mtf' ? `        
        [NinjaScriptProperty]
        [Range(1, int.MaxValue)]
        [Display(Name="HTF EMA Period", Order=8, GroupName="Parameters")]
        public int HtfEmaPeriod
        { get { return htfEmaPeriod; } set { htfEmaPeriod = Math.Max(1, value); } }
` : ''}
        
        [NinjaScriptProperty]
        [Range(0, int.MaxValue)]
        [Display(Name="Apex Daily Loss Limit ($)", Order=8, GroupName="Apex Rules")]
        public int ApexDailyLossLimit
        { get { return apexDailyLossLimit; } set { apexDailyLossLimit = Math.Max(0, value); } }
        
        [NinjaScriptProperty]
        [Display(Name="Apex Drawdown Alert", Order=6, GroupName="Apex Rules")]
        public bool ApexDrawdownAlert
        { get { return apexDrawdownAlert; } set { apexDrawdownAlert = value; } }
        #endregion
    }
}
`;
}

// Helper: Get strategy-specific logic template
function getStrategyLogic(strategyType: string, period: number): string {
  switch (strategyType) {
    case 'donchian':
      return `            // Donchian Channel Breakout
            double upperChannel = MAX(High, Period)[1];
            double lowerChannel = MIN(Low, Period)[1];
            
            if (Close[0] > upperChannel && Position.MarketPosition == MarketPosition.Flat)
                EnterLong(Contracts, "Long");
            else if (Close[0] < lowerChannel && Position.MarketPosition == MarketPosition.Flat)
                EnterShort(Contracts, "Short");`;
                
    case 'trend':
      return `            // Trend Crossover (EMA)
            // Using stored fast/slow periods from discovery
            double fastEMA = EMA(Close, FastPeriod)[0];
            double slowEMA = EMA(Close, SlowPeriod)[0];
            double prevFastEMA = EMA(Close, FastPeriod)[1];
            double prevSlowEMA = EMA(Close, SlowPeriod)[1];
            
            if (prevFastEMA <= prevSlowEMA && fastEMA > slowEMA && Position.MarketPosition == MarketPosition.Flat)
                EnterLong(Contracts, "Long");
            else if (prevFastEMA >= prevSlowEMA && fastEMA < slowEMA && Position.MarketPosition == MarketPosition.Flat)
                EnterShort(Contracts, "Short");`;
                
    case 'trend_mtf':
      return `            // Multi-Timeframe Trend (EMA Crossover + 15m HTF Filter)
            // Matches Python trend_mtf.py: 1m EMA crossover filtered by 15m trend
            // Data series: BarsInProgress 0=primary(1m), 1=1m(redundant), 2=15m
            
            // 1m EMA Crossover (primary series)
            double fastEMA = EMA(Close, FastPeriod)[0];
            double slowEMA = EMA(Close, SlowPeriod)[0];
            double prevFastEMA = EMA(Close, FastPeriod)[1];
            double prevSlowEMA = EMA(Close, SlowPeriod)[1];
            
            bool crossAbove = prevFastEMA <= prevSlowEMA && fastEMA > slowEMA;
            bool crossBelow = prevFastEMA >= prevSlowEMA && fastEMA < slowEMA;
            
            // 15m HTF Trend Filter (Closes[2] = 15-min series)
            // Python: htf_bullish = close_15m > ema_15m, forward-filled to 1m
            // NinjaTrader: Closes[2] auto-holds last 15m close, EMA computed on 15m series
            double htfClose = Closes[2][0];
            double htfEma = EMA(Closes[2], HtfEmaPeriod)[0];
            
            bool htfBullish = htfClose > htfEma;
            bool htfBearish = htfClose < htfEma;
            
            // Entry: EMA crossover + HTF trend confirmation
            if (crossAbove && htfBullish && Position.MarketPosition == MarketPosition.Flat)
                EnterLong(Contracts, "Long");
            else if (crossBelow && htfBearish && Position.MarketPosition == MarketPosition.Flat)
                EnterShort(Contracts, "Short");`;
                
    case 'mr':
      return `            // Mean Reversion (RSI)
            double rsi = RSI(Close, Period, 3)[0];
            
            if (rsi < 30 && Position.MarketPosition == MarketPosition.Flat)
                EnterLong(Contracts, "Long");
            else if (rsi > 70 && Position.MarketPosition == MarketPosition.Flat)
                EnterShort(Contracts, "Short");`;
                
    case 'orb':
      return `            // Opening Range Breakout
            // Note: Requires session time logic - this is a simplified template
            if (Bars.IsFirstBarOfSession)
            {
                // Store opening range high/low
            }
            
            // TODO: Implement full ORB logic with session handling
            // Entry on breakout above/below opening range`;
                
    case 'keltner':
      return `            // Keltner Channel Breakout
            double ema = EMA(Close, Period)[0];
            double atr = ATR(Period)[0];
            double upper = ema + (2.0 * atr);
            double lower = ema - (2.0 * atr);
            
            if (Close[0] > upper && Position.MarketPosition == MarketPosition.Flat)
                EnterLong(Contracts, "Long");
            else if (Close[0] < lower && Position.MarketPosition == MarketPosition.Flat)
                EnterShort(Contracts, "Short");`;
    
    case 'bb_squeeze':
      return `            // Bollinger Band Squeeze
            double bbUpper = Bollinger(Close, 2, Period).Upper[0];
            double bbLower = Bollinger(Close, 2, Period).Lower[0];
            double kcUpper = KeltnerChannel(Period, 1.5).Upper[0];
            double kcLower = KeltnerChannel(Period, 1.5).Lower[0];
            
            bool inSqueeze = bbLower > kcLower && bbUpper < kcUpper;
            bool squeezeReleased = bbLower <= kcLower || bbUpper >= kcUpper;
            
            if (squeezeReleased && Close[0] > Close[1] && Position.MarketPosition == MarketPosition.Flat)
                EnterLong(Contracts, "Long");
            else if (squeezeReleased && Close[0] < Close[1] && Position.MarketPosition == MarketPosition.Flat)
                EnterShort(Contracts, "Short");`;
    
    case 'stochastic_pop':
      return `            // Stochastic Pop
            double stochK = Stochastics(7, 3, 3).K[0];
            double stochD = Stochastics(7, 3, 3).D[0];
            double prevStochK = Stochastics(7, 3, 3).K[1];
            
            if (prevStochK < 20 && stochK > 20 && Position.MarketPosition == MarketPosition.Flat)
                EnterLong(Contracts, "Long");
            else if (prevStochK > 80 && stochK < 80 && Position.MarketPosition == MarketPosition.Flat)
                EnterShort(Contracts, "Short");`;
    
    case 'session_momentum':
      return `            // Session Momentum
            if (Bars.IsFirstBarOfSession)
            {
                // Reset session tracking
            }
            
            double sessionHigh = CurrentDayOHL().CurrentHigh[0];
            double sessionLow = CurrentDayOHL().CurrentLow[0];
            double momentum = Close[0] - Close[Period];
            
            if (momentum > 0 && Close[0] > sessionHigh && Position.MarketPosition == MarketPosition.Flat)
                EnterLong(Contracts, "Long");
            else if (momentum < 0 && Close[0] < sessionLow && Position.MarketPosition == MarketPosition.Flat)
                EnterShort(Contracts, "Short");`;
    
    case 'va':
      return `            // Value Area Reversion (matches Python va.py exactly)
            // Uses rolling mean +/- std dev as simplified value area
            double vaMid = SMA(Close, Period)[0];
            double vaStd = StdDev(Close, Period)[0];
            double vaHigh = vaMid + (StdMult * vaStd);
            double vaLow = vaMid - (StdMult * vaStd);
            
            double prevClose = Close[1];
            double prevVaMid = SMA(Close, Period)[1];
            double prevVaStd = StdDev(Close, Period)[1];
            double prevVaHigh = prevVaMid + (StdMult * prevVaStd);
            double prevVaLow = prevVaMid - (StdMult * prevVaStd);
            
            // Entry conditions matching Python exactly:
            // was_below = close.shift(1) < va_low.shift(1)  # Previous bar was below
            // entry_long = was_below & (close >= va_low)     # Current bar reverted up
            bool wasBelow = prevClose < prevVaLow;
            bool wasAbove = prevClose > prevVaHigh;
            bool revertedUp = Close[0] >= vaLow;
            bool revertedDown = Close[0] <= vaHigh;
            
            // CRITICAL: Signal logic IS the state - it only fires on the transition bar.
            // wasBelow checks PREVIOUS bar, naturally preventing re-entry.
            if (wasBelow && revertedUp && Position.MarketPosition == MarketPosition.Flat)
                EnterLong(Contracts, "Long");
            else if (wasAbove && revertedDown && Position.MarketPosition == MarketPosition.Flat)
                EnterShort(Contracts, "Short");`;
                
    default:
      return `            // Generic entry logic - customize for ${strategyType}
            // Add your signal conditions here`;
  }
}

app.get('/api/runs/:id', async (c) => {
  const id = c.req.param('id');
  
  const runs = await sql`
    SELECT * FROM runs WHERE id = ${id}
  `;
  
  if (runs.length === 0) {
    return c.json({ error: 'Run not found' }, 404);
  }
  
  return c.json(runs[0]);
});

// ═══════════════════════════════════════════════════════════════════════════
// BANDITS
// ═══════════════════════════════════════════════════════════════════════════

app.get('/api/bandits', async (c) => {
  // V5.1: Filter by mode ('eval' or 'pa')
  const mode = c.req.query('mode');

  // V3.14.4: Aggregate across regimes for heatmap display
  // Each strategy-instrument pair should show combined stats
  const bandits = await sql`
    SELECT
      b.strategy_type_id,
      b.instrument_id,
      SUM(b.alpha) as alpha,
      SUM(b.beta) as beta,
      SUM(b.total_trials) as total_trials,
      SUM(b.total_wins) as total_wins,
      CASE
        WHEN SUM(b.total_trials) > 0
        THEN SUM(b.total_wins)::numeric / SUM(b.total_trials) * 100
        ELSE 0
      END as win_rate,
      MAX(b.last_updated) as last_updated
    FROM bandit_weights b
    WHERE b.total_trials > 0
    ${mode ? sql`AND b.mode = ${mode}` : sql``}
    GROUP BY b.strategy_type_id, b.instrument_id
    ORDER BY total_wins DESC, total_trials DESC
  `;

  return c.json(bandits);
});

// ═══════════════════════════════════════════════════════════════════════════
// REGIMES
// ═══════════════════════════════════════════════════════════════════════════

app.get('/api/regimes', async (c) => {
  const regimes = await sql`SELECT * FROM regimes ORDER BY id`;
  return c.json(regimes);
});

app.get('/api/regimes/current', async (c) => {
  // Source: most recent run per instrument. The regime_history table is an
  // unpopulated cache layer (no writer ever shipped); runs.regime_id is what
  // the engine actually persists every cycle, so it's the authoritative
  // "current regime" signal. See issue #27.
  const current = await sql`
    SELECT DISTINCT ON (r.instrument_id)
      r.instrument_id,
      r.regime_id,
      r.run_timestamp AS detected_at,
      reg.name AS regime_name,
      reg.color
    FROM runs r
    JOIN regimes reg ON reg.id = r.regime_id
    WHERE r.regime_id IS NOT NULL
    ORDER BY r.instrument_id, r.run_timestamp DESC
  `;

  if (current.length === 0) {
    return c.json({
      status: 'no_data',
      message: 'No regime detections found. Engine may not be running, or no runs have completed yet.',
      data: [],
    });
  }

  return c.json({ status: 'ok', data: current });
});

// ═══════════════════════════════════════════════════════════════════════════
// HEATMAP
// ═══════════════════════════════════════════════════════════════════════════

app.get('/api/heatmap', async (c) => {
  const heatmap = await sql`
    SELECT 
      strategy_type_id,
      instrument_id,
      total_runs,
      wins,
      win_rate,
      avg_sharpe,
      best_sharpe
    FROM heatmap_data
    ORDER BY strategy_type_id, instrument_id
  `;
  
  return c.json(heatmap);
});

app.get('/api/heatmap/phase1', async (c) => {
  const heatmap = await sql`
    SELECT 
      strategy_type_id,
      instrument_id,
      total_runs,
      wins,
      win_rate,
      avg_pass_rate as avg_sharpe,
      best_pass_rate as best_sharpe
    FROM apex_heatmap_phase1
    ORDER BY strategy_type_id, instrument_id
  `;
  return c.json(heatmap);
});

app.get('/api/heatmap/phase2', async (c) => {
  const heatmap = await sql`
    SELECT 
      strategy_type_id,
      instrument_id,
      total_runs,
      wins,
      win_rate,
      avg_pass_rate as avg_sharpe,
      best_pass_rate as best_sharpe
    FROM apex_heatmap_phase2
    ORDER BY strategy_type_id, instrument_id
  `;
  return c.json(heatmap);
});

app.get('/api/heatmap/phase3', async (c) => {
  const heatmap = await sql`
    SELECT 
      strategy_type_id,
      instrument_id,
      total_runs,
      wins,
      win_rate,
      avg_pass_rate as avg_sharpe,
      best_pass_rate as best_sharpe
    FROM apex_heatmap_phase3
    ORDER BY strategy_type_id, instrument_id
  `;
  return c.json(heatmap);
});

// ═══════════════════════════════════════════════════════════════════════════
// WINNERS
// ═══════════════════════════════════════════════════════════════════════════

// Cache for 60s per (status, mode) combo. Same playbook as /api/stats:
// pulling r.raw_results for 100 winners detoasts 50–100MB of jsonb under
// the 10s statement_timeout — exceeding it returns 500 to /explorer.
// Fix: extract only the apex pr30/pr90/pr365 paths via SQL, no big jsonb
// transfer, and cache the result so the engine's parallel load doesn't
// retrigger the cold path on every dashboard poll.
const _winnersCache = new Map<string, { data: unknown[]; ts: number }>();
const WINNERS_CACHE_TTL = 60_000;

app.get('/api/winners', async (c) => {
  const status = c.req.query('status');
  const mode = c.req.query('mode');  // V5.1: Filter by winner_mode ('eval' or 'pa')

  const cacheKey = `${status ?? '*'}|${mode ?? '*'}`;
  const now = Date.now();
  const cached = _winnersCache.get(cacheKey);
  if (cached && now - cached.ts < WINNERS_CACHE_TTL) {
    return c.json(cached.data);
  }

  // Promoted columns only — touching r.raw_results detoasts ~1MB/row × 100 rows
  // (8.7s server-side, well past the 10s statement_timeout under engine load).
  // pr30/pr365 (phases 1/2) and pr30/pr90 (phase 3) live only in raw_results
  // jsonb; no current explorer/lib code reads them, so they're omitted here.
  // /api/winners/:id still returns the full raw_results-derived metrics.
  let query = sql`
    SELECT w.*,
           r.apex_potential_score,
           r.apex_phase1_pr90,
           r.apex_phase2_pr90,
           r.apex_phase3_pr365,
           COALESCE(w.base_timeframe, '1m') as base_timeframe,
           COALESCE(w.required_timeframes, ARRAY['1m']) as required_timeframes
    FROM winners w
    JOIN runs r ON r.id = w.run_id
  `;

  if (status) {
    query = sql`${query} WHERE w.status = ${status}`;
  } else {
    query = sql`${query} WHERE w.status != 'archived'`;
  }

  // V5.1: Filter by winner mode
  if (mode) {
    query = sql`${query} AND w.winner_mode = ${mode}`;
  }

  query = sql`${query} ORDER BY w.created_at DESC LIMIT 100`;

  const rows = await query;

  _winnersCache.set(cacheKey, { data: rows, ts: now });
  return c.json(rows);
});

app.get('/api/winners/:id', async (c) => {
  const id = c.req.param('id');
  
  // V3.5.1: Enhanced query with all metrics needed for strategy detail page
  // V3.8: Added base_timeframe, required_timeframes
  const winners = await sql`
    SELECT 
      w.*,
      r.parameters,
      r.raw_results,
      r.net_profit,
      r.sharpe_ratio as run_sharpe,
      r.profit_factor,
      r.max_drawdown,
      r.total_trades,
      r.win_rate,
      r.backtest_start,
      r.backtest_end,
      r.apex_phase1_pr90,
      r.apex_phase2_pr90,
      r.apex_phase3_pr365,
      r.apex_potential_score as run_apex_score,
      r.optimization_score as run_optimization_score,
      r.phase1_score as run_phase1_score,
      r.phase2_score as run_phase2_score,
      r.phase3_score as run_phase3_score,
      r.regime_id,
      COALESCE(w.base_timeframe, r.base_timeframe, '1m') as base_timeframe,
      COALESCE(w.required_timeframes, r.required_timeframes, ARRAY['1m']) as required_timeframes,
      reg.name as regime_name,
      st.parameter_schema,
      st.name as strategy_name,
      i.symbol as instrument_symbol,
      i.tick_size,
      i.tick_value,
      i.family
    FROM winners w
    JOIN runs r ON r.id = w.run_id
    LEFT JOIN regimes reg ON reg.id = r.regime_id
    LEFT JOIN strategy_types st ON st.id = w.strategy_type_id
    LEFT JOIN instruments i ON i.id = w.instrument_id
    WHERE w.id = ${id}
  `;
  
  if (winners.length === 0) {
    return c.json({ error: 'Winner not found' }, 404);
  }
  
  const row = winners[0];
  const apex = row.raw_results?.apex || {};
  
  // V3.5.1: Return enriched winner data with computed phase scores
  return c.json({
    ...row,
    // Override net_profit from runs if winner's is null
    net_profit: row.net_profit,
    // V5: Prefer run-level V5 scores, fall back to winner-level, then legacy
    phase1_score: row.run_phase1_score ?? row.phase1_score ?? (row.apex_phase1_pr90 ? row.apex_phase1_pr90 * 100 : null),
    phase2_score: row.run_phase2_score ?? row.phase2_score ?? (row.apex_phase2_pr90 ? row.apex_phase2_pr90 * 100 : null),
    phase3_score: row.run_phase3_score ?? row.phase3_score ?? (row.apex_phase3_pr365 ? row.apex_phase3_pr365 * 100 : null),
    optimization_score: row.run_optimization_score ?? row.optimization_score ?? row.run_apex_score ?? row.apex_potential_score,
    // Additional metrics from runs
    profit_factor: row.profit_factor,
    max_drawdown: row.max_drawdown,
    total_trades: row.total_trades,
    win_rate: row.win_rate,
    // Backtest period
    backtest_start: row.backtest_start,
    backtest_end: row.backtest_end,
    // Strategy context
    strategy_name: row.strategy_name,
    parameter_schema: row.parameter_schema,
    // Instrument context  
    instrument_symbol: row.instrument_symbol,
    instrument_family: row.family,
    tick_size: row.tick_size,
    tick_value: row.tick_value,
    // Regime context
    regime_name: row.regime_name,
    // Extended Apex metrics from raw_results
    apex_phase1_avg_days: apex.phase1?.avg_days ?? null,
    apex_phase2_avg_days: apex.phase2?.avg_days ?? null,
    apex_phase3_avg_days: apex.phase3?.avg_days ?? null,
    // Remove large raw object to save bandwidth
    raw_results: undefined,
  });
});

// ═══════════════════════════════════════════════════════════════════════════
// APEX
// ═══════════════════════════════════════════════════════════════════════════

async function getApexWinners(phase: number) {
  // V3.3: Lowered threshold to 30% to populate dashboard
  const rows = await sql`
    SELECT w.*, r.raw_results 
    FROM winners w
    JOIN runs r ON r.id = w.run_id
    WHERE w.apex_phase = ${phase} AND w.apex_pass_rate >= 0.30
      AND w.status NOT IN ('disqualified', 'invalid_contract_size', 'archived')
    ORDER BY w.apex_pass_rate DESC
    LIMIT 100
  `;
  
  return rows.map(row => {
    const apex = row.raw_results?.apex || {};
    return {
      ...row,
      apex_phase1_pr30: apex.phase1?.pr30 ?? null,
      apex_phase1_pr90: apex.phase1?.pr90 ?? null,
      apex_phase1_pr365: apex.phase1?.pr365 ?? null,
      apex_phase2_pr30: apex.phase2?.pr30 ?? null,
      apex_phase2_pr90: apex.phase2?.pr90 ?? null,
      apex_phase2_pr365: apex.phase2?.pr365 ?? null,
      apex_phase3_pr30: apex.phase3?.pr30 ?? null,
      apex_phase3_pr90: apex.phase3?.pr90 ?? null,
      apex_phase3_pr365: apex.phase3?.pr365 ?? null,
      raw_results: undefined
    };
  });
}

app.get('/api/apex/phase1', async (c) => {
  return c.json(await getApexWinners(1));
});

app.get('/api/apex/phase2', async (c) => {
  return c.json(await getApexWinners(2));
});

app.get('/api/apex/phase3', async (c) => {
  return c.json(await getApexWinners(3));
});

// ═══════════════════════════════════════════════════════════════════════════
// REFINEMENT (V3.4.1)
// ═══════════════════════════════════════════════════════════════════════════

// Queue a winner for refinement
app.post('/api/winners/:id/refine', async (c) => {
  const id = c.req.param('id');
  
  // Update winner refinement status
  const result = await sql`
    UPDATE winners 
    SET refinement_status = 'pending'
    WHERE id = ${id}
    RETURNING id, refinement_status
  `;
  
  if (result.length === 0) {
    return c.json({ error: 'Winner not found' }, 404);
  }
  
  return c.json({ 
    success: true, 
    message: 'Winner queued for refinement',
    winner_id: id,
    status: 'pending'
  });
});

// Get refinement status for a winner
app.get('/api/winners/:id/refinement', async (c) => {
  const id = c.req.param('id');
  
  // Get winner with refinement info
  const winners = await sql`
    SELECT 
      w.id,
      w.refinement_status,
      w.sensitivity_scores,
      w.robustness_score,
      w.critical_params,
      w.refined_run_id,
      w.refined_improvement_pct
    FROM winners w
    WHERE w.id = ${id}
  `;
  
  if (winners.length === 0) {
    return c.json({ error: 'Winner not found' }, 404);
  }
  
  const winner = winners[0];
  
  // Get refinement runs if any
  const refinementRuns = await sql`
    SELECT 
      r.id,
      r.parameters,
      r.optimization_score,
      r.phase1_score,
      r.phase2_score,
      r.phase3_score,
      r.sharpe_ratio,
      r.net_profit,
      r.run_timestamp
    FROM runs r
    WHERE r.refinement_parent_id = (
      SELECT run_id FROM winners WHERE id = ${id}
    )
    ORDER BY r.optimization_score DESC
    LIMIT 50
  `;
  
  return c.json({
    ...winner,
    refinement_runs: refinementRuns,
    total_refinement_runs: refinementRuns.length
  });
});

// Get all winners pending refinement
app.get('/api/refinement/queue', async (c) => {
  const winners = await sql`
    SELECT 
      w.id,
      w.name,
      w.strategy_type_id,
      w.instrument_id,
      w.apex_pass_rate,
      w.sharpe_ratio,
      w.refinement_status,
      w.created_at
    FROM winners w
    WHERE w.refinement_status = 'pending'
    ORDER BY w.apex_pass_rate DESC
    LIMIT 100
  `;
  
  return c.json(winners);
});

// Get refinement statistics
app.get('/api/refinement/stats', async (c) => {
  const stats = await sql`
    SELECT 
      (SELECT COUNT(*) FROM winners WHERE refinement_status = 'pending' AND status != 'archived') as pending,
      (SELECT COUNT(*) FROM winners WHERE refinement_status = 'in_progress' AND status != 'archived') as in_progress,
      (SELECT COUNT(*) FROM winners WHERE refinement_status = 'completed' AND status != 'archived') as completed,
      (SELECT COUNT(*) FROM winners WHERE refinement_status = 'skipped' AND status != 'archived') as skipped,
      (SELECT AVG(refined_improvement_pct) FROM winners WHERE refined_improvement_pct IS NOT NULL AND status != 'archived') as avg_improvement,
      (SELECT AVG(robustness_score) FROM winners WHERE robustness_score IS NOT NULL AND status != 'archived') as avg_robustness
  `;
  
  return c.json(stats[0]);
});

// ═══════════════════════════════════════════════════════════════════════════
// LEADERBOARD (V3.4.3)
// ═══════════════════════════════════════════════════════════════════════════

// Unified leaderboard with phase scores, server-side sorting, and advanced filters
app.get('/api/leaderboard', async (c) => {
  const limit = parseInt(c.req.query('limit') || '25');
  const offset = parseInt(c.req.query('offset') || '0');
  const strategy = c.req.query('strategy');
  const instrument = c.req.query('instrument');
  const phase = c.req.query('phase'); // 1, 2, 3, or 'all'
  const status = c.req.query('status'); // refinement_status filter (pending, refining, refined)
  const winnerMode = c.req.query('mode'); // V5.1: 'eval' or 'pa'
  const includeLegacy = c.req.query('include_legacy') === 'true';
  const sort = c.req.query('sort') || 'optimization_score';
  const order = c.req.query('order') || 'desc';
  const profitPeriod = c.req.query('profit_period') || '90'; // 30, 90, or 365
  
  // Advanced filters (min/max ranges)
  const minPassRate = c.req.query('min_pass_rate') ? parseFloat(c.req.query('min_pass_rate')!) : null;
  const maxPassRate = c.req.query('max_pass_rate') ? parseFloat(c.req.query('max_pass_rate')!) : null;
  const minTradesPerDay = c.req.query('min_trades_per_day') ? parseFloat(c.req.query('min_trades_per_day')!) : null;
  const maxTradesPerDay = c.req.query('max_trades_per_day') ? parseFloat(c.req.query('max_trades_per_day')!) : null;
  const minScore = c.req.query('min_score') ? parseFloat(c.req.query('min_score')!) : null;
  const maxScore = c.req.query('max_score') ? parseFloat(c.req.query('max_score')!) : null;
  const minProfit = c.req.query('min_profit') ? parseFloat(c.req.query('min_profit')!) : null;
  const maxProfit = c.req.query('max_profit') ? parseFloat(c.req.query('max_profit')!) : null;
  const minDrawdown = c.req.query('min_drawdown') ? parseFloat(c.req.query('min_drawdown')!) : null;
  const maxDrawdown = c.req.query('max_drawdown') ? parseFloat(c.req.query('max_drawdown')!) : null;
  const minProfitFactor = c.req.query('min_profit_factor') ? parseFloat(c.req.query('min_profit_factor')!) : null;
  const maxProfitFactor = c.req.query('max_profit_factor') ? parseFloat(c.req.query('max_profit_factor')!) : null;
  const minAvgDays = c.req.query('min_avg_days') ? parseFloat(c.req.query('min_avg_days')!) : null;
  const maxAvgDays = c.req.query('max_avg_days') ? parseFloat(c.req.query('max_avg_days')!) : null;

  // V6: hide_stale=true filters to fresh_score_at >= Databento cutoff. Defaults OFF here;
  // the dashboard sets it ON by default. Stale = NULL fresh_score_at OR older than cutoff.
  const hideStale = c.req.query('hide_stale') === 'true';
  const FRESH_CUTOFF = '2026-04-26 15:11:00';

  // Whitelist valid sort columns to prevent SQL injection
  // Note: Column names must NOT have table prefixes (w., r.) because the
  // ORDER BY operates on the CTE result, not the inner tables
  const validSortColumns: Record<string, string> = {
    'optimization_score': 'optimization_score',
    'phase1_score': 'phase1_score',
    'phase2_score': 'phase2_score',
    'phase3_score': 'phase3_score',
    'net_profit': 'net_profit',
    'apex_pass_rate': 'apex_pass_rate',
    'profit_factor': 'profit_factor',
    'max_drawdown': 'max_drawdown',
    'trades_per_day': 'trades_per_day',
    'avg_days_to_pass': 'avg_days_to_pass',
    'name': 'name',
    'strategy_type_id': 'strategy_type_id',
    'instrument_id': 'instrument_id',
    'created_at': 'created_at',
    'refinement_status': 'refinement_status',
    'fresh_score': 'fresh_score',
    'fresh_score_at': 'fresh_score_at'
  };
  
  const sortColumn = validSortColumns[sort] || 'optimization_score';
  const sortOrder = order === 'asc' ? 'ASC' : 'DESC';
  
  // Map profit period to column
  const profitPeriodColumn: Record<string, string> = {
    '30': 'r.apex_phase1_pr30',
    '90': 'r.apex_phase1_pr90',
    '365': 'r.apex_phase1_pr365'
  };
  const profitColumn = profitPeriodColumn[profitPeriod] || 'r.apex_phase1_pr90';
  
  // Map profit period to avg_days columns (already exist in runs table)
  // V5: 30d = Eval pass rate, 90d = PA sustainability, 365d = Payout cycles
  const avgDaysColumn: Record<string, string> = {
    '30': 'r.apex_phase1_avg_days',
    '90': 'r.apex_phase2_avg_days',
    '365': 'r.apex_phase3_avg_days'
  };
  const avgDaysExpr = avgDaysColumn[profitPeriod] || avgDaysColumn['90'];
  
  try {
    // Build the query with dynamic sorting using raw SQL for ORDER BY
    // We use a CTE to compute derived columns, then sort
    // V3.8: Added base_timeframe, required_timeframes
    const winners = await sql.unsafe(`
      WITH leaderboard AS (
        SELECT 
          w.id,
          w.run_id,
          w.strategy_type_id,
          w.instrument_id,
          w.name,
          w.net_profit,
          w.sharpe_ratio,
          w.apex_phase,
          w.apex_pass_rate,
          COALESCE(w.refinement_status, 'pending') as refinement_status,
          w.winner_mode,
          w.created_at,
          r.regime_id,
          r.profit_factor,
          r.max_drawdown,
          r.total_trades,
          r.backtest_start,
          r.backtest_end,
          COALESCE(w.base_timeframe, r.base_timeframe, '1m') as base_timeframe,
          COALESCE(w.required_timeframes, r.required_timeframes, ARRAY['1m']) as required_timeframes,
          COALESCE(w.trades_per_tradeable_day, 
            CASE 
              WHEN r.backtest_end IS NOT NULL AND r.backtest_start IS NOT NULL 
                AND r.backtest_end > r.backtest_start 
              THEN r.total_trades::float / NULLIF(r.backtest_end - r.backtest_start, 0)
              ELSE NULL 
            END
          ) as trades_per_day,
          COALESCE(r.optimization_score, r.apex_potential_score) as optimization_score,
          COALESCE(r.phase1_score, r.apex_potential_score) as phase1_score,
          COALESCE(r.phase2_score, r.apex_potential_score * 0.9) as phase2_score,
          COALESCE(r.phase3_score, r.apex_potential_score * 0.8) as phase3_score,
          w.fresh_score,
          w.fresh_score_at,
          w.apex_potential_score as winner_apex_potential_score,
          w.live_enabled,
          ${profitColumn} as period_profit,
          ${avgDaysExpr} as avg_days_to_pass
        FROM winners w
        JOIN runs r ON r.id = w.run_id
        WHERE r.apex_potential_score IS NOT NULL
          AND w.status NOT IN ('disqualified', 'invalid_contract_size'${includeLegacy ? '' : ", 'archived'"})
        ${hideStale ? `AND w.fresh_score_at >= '${FRESH_CUTOFF}'::timestamp` : ''}
        ${strategy ? `AND w.strategy_type_id = '${strategy.replace(/'/g, "''")}'` : ''}
        ${instrument ? `AND w.instrument_id = '${instrument.replace(/'/g, "''")}'` : ''}
        ${status ? `AND w.refinement_status = '${status.replace(/'/g, "''")}'` : ''}
        ${phase && phase !== 'all' ? `AND w.apex_phase >= ${parseInt(phase)}` : ''}
        ${winnerMode ? `AND w.winner_mode = '${winnerMode.replace(/'/g, "''")}'` : ''}
        ${minPassRate !== null ? `AND w.apex_pass_rate >= ${minPassRate}` : ''}
        ${maxPassRate !== null ? `AND w.apex_pass_rate <= ${maxPassRate}` : ''}
        ${minScore !== null ? `AND r.apex_potential_score >= ${minScore}` : ''}
        ${maxScore !== null ? `AND r.apex_potential_score <= ${maxScore}` : ''}
        ${minProfit !== null ? `AND w.net_profit >= ${minProfit}` : ''}
        ${maxProfit !== null ? `AND w.net_profit <= ${maxProfit}` : ''}
        ${minDrawdown !== null ? `AND r.max_drawdown >= ${minDrawdown}` : ''}
        ${maxDrawdown !== null ? `AND r.max_drawdown <= ${maxDrawdown}` : ''}
        ${minProfitFactor !== null ? `AND r.profit_factor >= ${minProfitFactor}` : ''}
        ${maxProfitFactor !== null ? `AND r.profit_factor <= ${maxProfitFactor}` : ''}
      )
      SELECT * FROM leaderboard
      WHERE 1=1
      ${minTradesPerDay !== null ? `AND trades_per_day >= ${minTradesPerDay}` : ''}
      ${maxTradesPerDay !== null ? `AND trades_per_day <= ${maxTradesPerDay}` : ''}
      ${minAvgDays !== null ? `AND avg_days_to_pass >= ${minAvgDays}` : ''}
      ${maxAvgDays !== null ? `AND avg_days_to_pass <= ${maxAvgDays}` : ''}
      ORDER BY ${sortColumn} ${sortOrder} NULLS LAST
      LIMIT ${limit} OFFSET ${offset}
    `);
    
    // Get total count with same filters
    const countResult = await sql.unsafe(`
      WITH leaderboard AS (
        SELECT 
          w.id,
          w.apex_pass_rate,
          r.apex_potential_score,
          w.net_profit,
          r.max_drawdown,
          r.profit_factor,
          r.total_trades,
          r.backtest_start,
          r.backtest_end,
          COALESCE(w.trades_per_tradeable_day,
            CASE 
              WHEN r.backtest_end IS NOT NULL AND r.backtest_start IS NOT NULL 
                AND r.backtest_end > r.backtest_start 
              THEN r.total_trades::float / NULLIF(r.backtest_end - r.backtest_start, 0)
              ELSE NULL 
            END
          ) as trades_per_day,
          ${avgDaysExpr} as avg_days_to_pass
        FROM winners w
        JOIN runs r ON r.id = w.run_id
        WHERE r.apex_potential_score IS NOT NULL
          AND w.status NOT IN ('disqualified', 'invalid_contract_size'${includeLegacy ? '' : ", 'archived'"})
        ${hideStale ? `AND w.fresh_score_at >= '${FRESH_CUTOFF}'::timestamp` : ''}
        ${strategy ? `AND w.strategy_type_id = '${strategy.replace(/'/g, "''")}'` : ''}
        ${instrument ? `AND w.instrument_id = '${instrument.replace(/'/g, "''")}'` : ''}
        ${status ? `AND w.refinement_status = '${status.replace(/'/g, "''")}'` : ''}
        ${phase && phase !== 'all' ? `AND w.apex_phase >= ${parseInt(phase)}` : ''}
        ${winnerMode ? `AND w.winner_mode = '${winnerMode.replace(/'/g, "''")}'` : ''}
        ${minPassRate !== null ? `AND w.apex_pass_rate >= ${minPassRate}` : ''}
        ${maxPassRate !== null ? `AND w.apex_pass_rate <= ${maxPassRate}` : ''}
        ${minScore !== null ? `AND r.apex_potential_score >= ${minScore}` : ''}
        ${maxScore !== null ? `AND r.apex_potential_score <= ${maxScore}` : ''}
        ${minProfit !== null ? `AND w.net_profit >= ${minProfit}` : ''}
        ${maxProfit !== null ? `AND w.net_profit <= ${maxProfit}` : ''}
        ${minDrawdown !== null ? `AND r.max_drawdown >= ${minDrawdown}` : ''}
        ${maxDrawdown !== null ? `AND r.max_drawdown <= ${maxDrawdown}` : ''}
        ${minProfitFactor !== null ? `AND r.profit_factor >= ${minProfitFactor}` : ''}
        ${maxProfitFactor !== null ? `AND r.profit_factor <= ${maxProfitFactor}` : ''}
      )
      SELECT COUNT(*) as count FROM leaderboard
      WHERE 1=1
      ${minTradesPerDay !== null ? `AND trades_per_day >= ${minTradesPerDay}` : ''}
      ${maxTradesPerDay !== null ? `AND trades_per_day <= ${maxTradesPerDay}` : ''}
      ${minAvgDays !== null ? `AND avg_days_to_pass >= ${minAvgDays}` : ''}
      ${maxAvgDays !== null ? `AND avg_days_to_pass <= ${maxAvgDays}` : ''}
    `);
    const total = parseInt(countResult[0].count);
    
    return c.json({
      winners,
      pagination: {
        limit,
        offset,
        total,
        page: Math.floor(offset / limit) + 1,
        totalPages: Math.ceil(total / limit),
        hasMore: offset + winners.length < total
      }
    });
  } catch (error) {
    console.error('Leaderboard error:', error);
    return c.json({ winners: [], pagination: { limit, offset, total: 0, page: 1, totalPages: 0, hasMore: false } });
  }
});

// Phase-specific leaderboards using database views
app.get('/api/leaderboard/phase1', async (c) => {
  const limit = parseInt(c.req.query('limit') || '25');
  const offset = parseInt(c.req.query('offset') || '0');
  
  const runs = await sql`
    SELECT * FROM phase1_leaderboard
    LIMIT ${limit} OFFSET ${offset}
  `;
  
  const countResult = await sql`SELECT COUNT(*) as count FROM phase1_leaderboard`;
  
  return c.json({
    runs,
    pagination: {
      limit,
      offset,
      total: parseInt(countResult[0].count),
      hasMore: offset + runs.length < parseInt(countResult[0].count)
    }
  });
});

app.get('/api/leaderboard/phase2', async (c) => {
  const limit = parseInt(c.req.query('limit') || '25');
  const offset = parseInt(c.req.query('offset') || '0');
  
  const runs = await sql`
    SELECT * FROM phase2_leaderboard
    LIMIT ${limit} OFFSET ${offset}
  `;
  
  const countResult = await sql`SELECT COUNT(*) as count FROM phase2_leaderboard`;
  
  return c.json({
    runs,
    pagination: {
      limit,
      offset,
      total: parseInt(countResult[0].count),
      hasMore: offset + runs.length < parseInt(countResult[0].count)
    }
  });
});

app.get('/api/leaderboard/phase3', async (c) => {
  const limit = parseInt(c.req.query('limit') || '25');
  const offset = parseInt(c.req.query('offset') || '0');
  
  const runs = await sql`
    SELECT * FROM phase3_leaderboard
    LIMIT ${limit} OFFSET ${offset}
  `;
  
  const countResult = await sql`SELECT COUNT(*) as count FROM phase3_leaderboard`;
  
  return c.json({
    runs,
    pagination: {
      limit,
      offset,
      total: parseInt(countResult[0].count),
      hasMore: offset + runs.length < parseInt(countResult[0].count)
    }
  });
});

app.get('/api/leaderboard/overall', async (c) => {
  const limit = parseInt(c.req.query('limit') || '25');
  const offset = parseInt(c.req.query('offset') || '0');
  
  const runs = await sql`
    SELECT * FROM overall_leaderboard
    LIMIT ${limit} OFFSET ${offset}
  `;
  
  const countResult = await sql`SELECT COUNT(*) as count FROM overall_leaderboard`;
  
  return c.json({
    runs,
    pagination: {
      limit,
      offset,
      total: parseInt(countResult[0].count),
      hasMore: offset + runs.length < parseInt(countResult[0].count)
    }
  });
});

// ═══════════════════════════════════════════════════════════════════════════
// CATEGORY LEADERBOARD (V3.6)
// Groups strategies by (strategy_type, instrument, timeframe)
// ═══════════════════════════════════════════════════════════════════════════

// Get all categories with aggregated data
app.get('/api/categories', async (c) => {
  const limit = parseInt(c.req.query('limit') || '25');
  const offset = parseInt(c.req.query('offset') || '0');
  const strategy = c.req.query('strategy');
  const instrument = c.req.query('instrument');
  const minVariants = c.req.query('min_variants') ? parseInt(c.req.query('min_variants')!) : null;
  const minScore = c.req.query('min_score') ? parseFloat(c.req.query('min_score')!) : null;
  const sort = c.req.query('sort') || 'score';
  const order = c.req.query('order') || 'desc';
  const phase = c.req.query('phase') || 'combined'; // 'combined', '1', '2', '3'
  const includeLegacy = c.req.query('include_legacy') === 'true';
  const categoryView = includeLegacy ? sql`category_leaderboard_all` : sql`category_leaderboard`;

  // Map sort param to column based on phase
  const phaseScoreMap: Record<string, string> = {
    'combined': 'best_score',
    '1': 'phase1_score',
    '2': 'phase2_score',
    '3': 'phase3_score'
  };

  const sortMap: Record<string, string> = {
    'score': phaseScoreMap[phase] || 'best_score',
    'variants': 'variant_count',
    'newest': 'last_discovered',
    'name': 'strategy_type_id',
    'pass_rate': phase === '1' ? 'phase1_pass_rate' : phase === '2' ? 'phase2_pass_rate' : phase === '3' ? 'phase3_pass_rate' : 'phase1_pass_rate',
    'avg_days': phase === '1' ? 'phase1_avg_days' : phase === '2' ? 'phase2_avg_days' : phase === '3' ? 'phase3_avg_days' : 'phase1_avg_days'
  };

  const sortColumn = sortMap[sort] || phaseScoreMap[phase] || 'best_score';
  const sortOrder = order === 'asc' ? sql`ASC` : sql`DESC`;

  // V3.14.3: Filter by phase pass rate when phase tab selected
  // Only show categories that actually PASS the selected phase (>= 30%)
  const phasePassRateFilter: Record<string, ReturnType<typeof sql>> = {
    '1': sql`AND c.phase1_pass_rate >= 30`,
    '2': sql`AND c.phase2_pass_rate >= 30`,
    '3': sql`AND c.phase3_pass_rate >= 30`,
    'combined': sql``,
  };
  const passRateFilter = phasePassRateFilter[phase] || sql``;

  // V5.1: For PA phase, use PA-specific best winner and filter out categories with no PA winners
  const isPaPhase = phase === '2' || phase === '3';
  const paFilter = isPaPhase ? sql`AND c.phase2_score IS NOT NULL` : sql``;
  // For PA phase, override best_winner columns with PA winner data
  const winnerColumns = isPaPhase
    ? sql`COALESCE(c.best_pa_winner_id, c.best_winner_id) AS best_winner_id,
          COALESCE(c.best_pa_winner_name, c.best_winner_name) AS best_winner_name,
          c.best_winner_params,
          c.apex_pass_rate, c.apex_phase,
          COALESCE(c.pa_profit_factor, c.profit_factor) AS profit_factor,
          COALESCE(c.pa_max_drawdown, c.max_drawdown) AS max_drawdown`
    : sql`c.best_winner_id, c.best_winner_name, c.best_winner_params,
          c.apex_pass_rate, c.apex_phase, c.profit_factor, c.max_drawdown`;
  // V4.1.9: Join winner's fresh score (use best winner for the active phase)
  const bestWinnerIdExpr = isPaPhase
    ? sql`COALESCE(c.best_pa_winner_id, c.best_winner_id)`
    : sql`c.best_winner_id`;

  // User-controlled filters — fragments parameterize the value via tagged template
  const strategyFilter = strategy ? sql`AND c.strategy_type_id = ${strategy}` : sql``;
  const instrumentFilter = instrument ? sql`AND c.instrument_id = ${instrument}` : sql``;
  const minVariantsFilter = minVariants !== null && Number.isFinite(minVariants)
    ? sql`AND c.variant_count >= ${minVariants}` : sql``;
  const minScoreFilter = minScore !== null && Number.isFinite(minScore)
    ? sql`AND c.best_score >= ${minScore}` : sql``;

  try {
    const categories = await sql`
      SELECT
        c.strategy_type_id, c.instrument_id, c.timeframe, c.category_key,
        c.variant_count, c.refined_count, c.best_score, c.avg_score,
        c.phase1_score, c.phase1_pass_rate, c.phase1_avg_days,
        c.phase2_score, c.phase2_pass_rate, c.phase2_avg_days,
        c.phase3_score, c.phase3_pass_rate, c.phase3_avg_days,
        c.first_discovered, c.last_discovered,
        ${winnerColumns},
        c.refinement_status, c.confidence_tier,
        w.fresh_score, w.fresh_score_at, w.recent_score, w.forward_score
      FROM ${categoryView} c
      LEFT JOIN winners w ON w.id = ${bestWinnerIdExpr}
      WHERE 1=1
      ${strategyFilter}
      ${instrumentFilter}
      ${minVariantsFilter}
      ${minScoreFilter}
      ${passRateFilter}
      ${paFilter}
      ORDER BY c.${sql(sortColumn)} ${sortOrder} NULLS LAST
      LIMIT ${limit} OFFSET ${offset}
    `;

    const countResult = await sql`
      SELECT COUNT(*) as count FROM ${categoryView} c
      WHERE 1=1
      ${strategyFilter}
      ${instrumentFilter}
      ${minVariantsFilter}
      ${minScoreFilter}
      ${passRateFilter}
      ${paFilter}
    `;
    
    const total = parseInt(countResult[0].count);
    
    return c.json({
      categories,
      pagination: {
        limit,
        offset,
        total,
        page: Math.floor(offset / limit) + 1,
        totalPages: Math.ceil(total / limit),
        hasMore: offset + categories.length < total
      }
    });
  } catch (error) {
    console.error('Categories error:', error);
    return c.json({ 
      categories: [], 
      pagination: { limit, offset, total: 0, page: 1, totalPages: 0, hasMore: false },
      error: 'Category view may not exist yet. Run migrate_category_leaderboard.sql'
    });
  }
});

// Get all variants within a specific category
app.get('/api/categories/:strategy/:instrument/:timeframe/variants', async (c) => {
  const { strategy, instrument, timeframe } = c.req.param();
  const limit = parseInt(c.req.query('limit') || '50');
  
  try {
    const variants = await sql`
      SELECT 
        w.id,
        w.name,
        w.parameters,
        w.apex_pass_rate,
        w.apex_phase,
        COALESCE(w.refinement_status, 'pending') as refinement_status,
        w.created_at,
        r.optimization_score AS apex_potential_score,
        r.profit_factor,
        r.max_drawdown
      FROM winners w
      JOIN runs r ON r.id = w.run_id
      WHERE w.strategy_type_id = ${strategy}
        AND w.instrument_id = ${instrument}
        AND COALESCE(w.base_timeframe, extract_timeframe(w.parameters), '1m') = ${timeframe}
        AND w.status NOT IN ('disqualified', 'archived')
        AND COALESCE(r.optimization_score, r.apex_potential_score) IS NOT NULL
      ORDER BY COALESCE(r.optimization_score, r.apex_potential_score) DESC
      LIMIT ${limit}
    `;
    
    return c.json({ variants });
  } catch (error) {
    console.error('Category variants error:', error);
    return c.json({ variants: [], error: String(error) });
  }
});

// ═══════════════════════════════════════════════════════════════════════════
// LEARNING ANALYTICS (V3.4.2)
// ═══════════════════════════════════════════════════════════════════════════

// Score distribution for histogram (V5: uses optimization_score for V5 composite)
app.get('/api/learning/score-distribution', async (c) => {
  const timeFilter = c.req.query('period') || 'all'; // '7d', '30d', '90d', 'all'

  try {
    // Build time filter clause
    let timeClause = '';
    switch (timeFilter) {
      case '7d':
        timeClause = "AND run_timestamp > NOW() - INTERVAL '7 days'";
        break;
      case '30d':
        timeClause = "AND run_timestamp > NOW() - INTERVAL '30 days'";
        break;
      case '90d':
        timeClause = "AND run_timestamp > NOW() - INTERVAL '90 days'";
        break;
      default:
        timeClause = '';
    }

    // V5: Only use optimization_score, post-reset runs only
    const result = await sql.unsafe(`
      WITH filtered_runs AS (
        SELECT optimization_score as score
        FROM runs
        WHERE optimization_score IS NOT NULL AND optimization_score > 0
          AND run_timestamp >= '2026-03-12 17:26:00' ${timeClause}
      ),
      distribution AS (
        SELECT
          floor(score / 10) * 10 as bucket,
          count(*) as count
        FROM filtered_runs
        GROUP BY floor(score / 10) * 10
      )
      SELECT
        d.bucket,
        d.count,
        ROUND((d.count * 100.0 / NULLIF(t.total_count, 0))::numeric, 1) as percentage,
        t.total_count,
        ROUND(t.avg_score::numeric, 1) as avg_score,
        ROUND(t.median_score::numeric, 1) as median_score
      FROM distribution d
      CROSS JOIN (
        SELECT
          SUM(count) as total_count,
          (SELECT AVG(score) FROM filtered_runs) as avg_score,
          (SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY score) FROM filtered_runs) as median_score
        FROM distribution
      ) t
      ORDER BY d.bucket
    `);

    // Extract metadata from first row (all rows have same totals)
    const firstRow = result[0] || { total_count: 0, avg_score: 0, median_score: 0 };
    
    return c.json({
      distribution: result.map((r: { bucket: number; count: number; percentage: number }) => ({
        bucket: Number(r.bucket),
        count: Number(r.count),
        percentage: Number(r.percentage)
      })),
      metadata: {
        total_count: Number(firstRow.total_count) || 0,
        avg_score: Number(firstRow.avg_score) || 0,
        median_score: Number(firstRow.median_score) || 0,
        period: timeFilter
      }
    });
  } catch (error) {
    console.error('Score distribution error:', error);
    return c.json({ distribution: [], metadata: { total_count: 0, avg_score: 0, median_score: 0, period: timeFilter } });
  }
});

// Strategy performance by regime (V5: uses optimization_score)
app.get('/api/learning/regime-performance', async (c) => {
  try {
    const performance = await sql`
      SELECT
        r.strategy_type_id,
        r.regime_id,
        reg.name as regime_name,
        COUNT(*) as total_runs,
        SUM(CASE WHEN r.passed_filter = true THEN 1 ELSE 0 END) as wins,
        ROUND(AVG(COALESCE(r.optimization_score, r.apex_potential_score))::numeric, 2) as avg_optimization_score,
        ROUND((SUM(CASE WHEN r.passed_filter = true THEN 1 ELSE 0 END)::numeric / NULLIF(COUNT(*), 0) * 100)::numeric, 1) as win_rate
      FROM runs r
      LEFT JOIN regimes reg ON reg.id = r.regime_id
      WHERE r.apex_potential_score IS NOT NULL
      GROUP BY r.strategy_type_id, r.regime_id, reg.name
      ORDER BY avg_optimization_score DESC NULLS LAST
    `;
    return c.json(performance);
  } catch (error) {
    console.error('Regime performance error:', error);
    return c.json([]);
  }
});

// Recent activity feed
app.get('/api/learning/activity', async (c) => {
  const limit = parseInt(c.req.query('limit') || '20');
  
  // Use apex_potential_score for V3.3 compatibility
  try {
    const activity = await sql`
      SELECT 
        r.id as run_id,
        r.strategy_type_id,
        r.instrument_id,
        r.passed_filter as passed,
        r.apex_potential_score as score,
        r.run_timestamp as timestamp,
        r.failure_reason
      FROM runs r
      WHERE r.apex_potential_score IS NOT NULL
      ORDER BY r.run_timestamp DESC
      LIMIT ${limit}
    `;
    return c.json(activity);
  } catch (error) {
    console.error('Activity error:', error);
    return c.json([]);
  }
});

// Enhanced stats with score distribution (V3.4.5 - Enhanced histogram with percentages)
// Cache for 60s — the runs table is 46GB and was being scanned 11 times per request
// (9 sub-queries in stats + 2 in improvement), each independent full-table scan.
// Under engine load the 10s statement_timeout canceled them, so the catch block
// returned a stub with hard-coded `runs_today: 0`. Single-pass FILTER aggregation
// computes every metric in one scan.
let _enhancedStatsCache: { data: Record<string, unknown>; ts: number } | null = null;
const ENHANCED_STATS_CACHE_TTL = 60_000;

app.get('/api/stats/enhanced', async (c) => {
  const now = Date.now();
  if (_enhancedStatsCache && now - _enhancedStatsCache.ts < ENHANCED_STATS_CACHE_TTL) {
    return c.json(_enhancedStatsCache.data);
  }

  // V5_RESET retained for the 30-day score distribution sub-query below — that is a
  // secondary chart aggregating optimization_score across the V5.1 dual-mode regime.
  // V6 top-card aggregates (issue #2) filter on FRESH_CUTOFF (module scope) instead.
  const V5_RESET = '2026-03-15 13:46:00';
  try {
    const [statsRow, winnersRow, distribution, topPerformers, tierRow] = await Promise.all([
      sql`
        SELECT
          COUNT(*)                                                                            AS total_runs,
          COALESCE(MAX(phase1_score) FILTER (WHERE phase1_score > 0) / 100.0, 0)              AS apex_phase1_pass_rate,
          COALESCE(MAX(phase2_score) FILTER (WHERE phase2_score > 0) / 100.0, 0)              AS apex_phase2_pass_rate,
          COALESCE(MAX(phase3_score) FILTER (WHERE phase3_score > 0) / 100.0, 0)              AS apex_phase3_pass_rate,
          COUNT(*) FILTER (WHERE passed_filter = true)                                        AS total_winners,
          COUNT(*) FILTER (WHERE run_timestamp > NOW() - INTERVAL '24 hours')                 AS runs_today,
          AVG(optimization_score) FILTER (WHERE optimization_score > 0)                       AS avg_score,
          MAX(optimization_score)                                                             AS max_score,
          PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY optimization_score)
            FILTER (WHERE optimization_score > 0)                                             AS median_score,
          AVG(optimization_score) FILTER (
            WHERE optimization_score > 0 AND run_timestamp > NOW() - INTERVAL '30 days'
          )                                                                                   AS avg_30d
        FROM runs
        WHERE run_timestamp >= ${FRESH_CUTOFF}::timestamp
      `,
      sql`
        SELECT COUNT(*) AS apex_winners
        FROM winners
        WHERE status NOT IN ('invalid_contract_size', 'archived')
          AND fresh_score IS NOT NULL
          AND fresh_score_at >= ${FRESH_CUTOFF}::timestamp
      `,
      // V5: Score distribution using optimization_score (0-100), post-reset only
      sql`
        WITH total AS (
          SELECT COUNT(*) as cnt FROM runs
          WHERE optimization_score IS NOT NULL
            AND run_timestamp >= ${V5_RESET}::timestamp
            AND run_timestamp > NOW() - INTERVAL '30 days'
        )
        SELECT
          floor(LEAST(optimization_score, 100) / 10) * 10 as bucket,
          count(*) as count,
          ROUND((count(*) * 100.0 / NULLIF(t.cnt, 0))::numeric, 1) as percentage
        FROM runs, total t
        WHERE optimization_score IS NOT NULL
          AND run_timestamp >= ${V5_RESET}::timestamp
          AND run_timestamp > NOW() - INTERVAL '30 days'
        GROUP BY floor(LEAST(optimization_score, 100) / 10) * 10, t.cnt
        ORDER BY bucket
      `,
      sql`
        SELECT
          w.id,
          w.strategy_type_id,
          w.instrument_id,
          w.apex_phase,
          COALESCE(r.optimization_score, r.apex_potential_score) as optimization_score
        FROM winners w
        JOIN runs r ON r.id = w.run_id
        WHERE w.status NOT IN ('disqualified', 'invalid_contract_size', 'archived')
        ORDER BY COALESCE(r.optimization_score, r.apex_potential_score) DESC NULLS LAST
        LIMIT 5
      `,
      // V6: Score tiers based on Databento-era fresh_score, active winners only.
      // Stale = fresh_score_at older than FRESH_CUTOFF (or null) — counted separately.
      sql`
        SELECT
          COUNT(*) FILTER (WHERE fresh_score IS NOT NULL AND fresh_score_at >= ${FRESH_CUTOFF}::timestamp AND fresh_score < 30) AS critical,
          COUNT(*) FILTER (WHERE fresh_score IS NOT NULL AND fresh_score_at >= ${FRESH_CUTOFF}::timestamp AND fresh_score >= 30 AND fresh_score < 50) AS degraded,
          COUNT(*) FILTER (WHERE fresh_score IS NOT NULL AND fresh_score_at >= ${FRESH_CUTOFF}::timestamp AND fresh_score >= 50 AND fresh_score < 70) AS passing,
          COUNT(*) FILTER (WHERE fresh_score IS NOT NULL AND fresh_score_at >= ${FRESH_CUTOFF}::timestamp AND fresh_score >= 70) AS strong,
          COUNT(*) FILTER (WHERE fresh_score IS NULL OR fresh_score_at < ${FRESH_CUTOFF}::timestamp) AS stale,
          COUNT(*) AS total_active
        FROM winners
        WHERE status NOT IN ('disqualified', 'invalid_contract_size', 'archived')
      `,
    ]);

    const row = (statsRow[0] || {}) as Record<string, unknown>;
    const avgAllTime = Number(row.avg_score) || 0;
    const avg30d = Number(row.avg_30d) || 0;
    const improvementPct = avgAllTime > 0 ? ((avg30d - avgAllTime) / avgAllTime * 100) : 0;

    const tier = (tierRow[0] || {}) as Record<string, unknown>;
    const data = {
      ...row,
      ...winnersRow[0],
      score_distribution: distribution.map((r: { bucket: number; count: number; percentage: number }) => ({
        bucket: Number(r.bucket),
        count: Number(r.count),
        percentage: Number(r.percentage) || 0
      })),
      score_metadata: {
        median_score: Number(row.median_score) || 0,
        avg_30d: avg30d,
        avg_all_time: avgAllTime,
        improvement_pct: Math.round(improvementPct * 10) / 10,
        period: '30d'
      },
      top_performers: topPerformers,
      // V6: Databento-era score tiers across active winners. fresh_cutoff is the migration timestamp.
      score_tiers: {
        critical: Number(tier.critical) || 0,
        degraded: Number(tier.degraded) || 0,
        passing: Number(tier.passing) || 0,
        strong: Number(tier.strong) || 0,
        stale: Number(tier.stale) || 0,
        total_active: Number(tier.total_active) || 0,
        fresh_cutoff: FRESH_CUTOFF
      }
    };
    _enhancedStatsCache = { data, ts: now };
    return c.json(data);
  } catch (error) {
    console.error('Enhanced stats error:', error);
    // Fallback: use the same single-pass shape so runs_today is honest even when the
    // distribution/top-performers queries fail. Never hard-code runs_today to 0.
    // V6: matches the primary path — Databento-era runs only.
    const fallback = await sql`
      SELECT
        COUNT(*)                                                              AS total_runs,
        COUNT(*) FILTER (WHERE passed_filter = true)                          AS total_winners,
        COUNT(*) FILTER (WHERE run_timestamp > NOW() - INTERVAL '24 hours')   AS runs_today
      FROM runs
      WHERE run_timestamp >= ${FRESH_CUTOFF}::timestamp
    `;
    const winners = await sql`
      SELECT COUNT(*) AS apex_winners
      FROM winners
      WHERE status NOT IN ('invalid_contract_size', 'archived')
        AND fresh_score IS NOT NULL
        AND fresh_score_at >= ${FRESH_CUTOFF}::timestamp
    `;
    return c.json({ ...fallback[0], ...winners[0], score_distribution: [], score_metadata: null, top_performers: [] });
  }
});

// ═══════════════════════════════════════════════════════════════════════════
// REFINEMENT MODE CONTROL (V3.4.4)
// ═══════════════════════════════════════════════════════════════════════════

// V5.1: Get current engine mode (eval/PA/refinement worker allocation)
app.get('/api/engine/mode', async (c) => {
  try {
    const modeFile = Bun.file('../engine/state/mode.json');
    if (await modeFile.exists()) {
      const mode = await modeFile.json();
      return c.json(mode);
    }
    // V5.1 default
    return c.json({
      eval_workers: 6,
      pa_workers: 10,
      refinement_workers: 0,
      last_update: null
    });
  } catch (e) {
    return c.json({
      eval_workers: 6,
      pa_workers: 10,
      refinement_workers: 0,
      error: String(e)
    });
  }
});

// V5.1: Set engine worker allocation (eval/PA/refinement)
app.post('/api/engine/mode', async (c) => {
  try {
    const body = await c.req.json().catch(() => ({}));
    const evalWorkers = body.eval_workers ?? 6;
    const paWorkers = body.pa_workers ?? 10;
    const refinementWorkers = body.refinement_workers ?? 0;

    const modeData = {
      eval_workers: evalWorkers,
      pa_workers: paWorkers,
      refinement_workers: refinementWorkers,
      auto_robustness: body.auto_robustness ?? true,
      last_update: new Date().toISOString(),
      requested_by: 'dashboard'
    };

    await Bun.write('../engine/state/mode.json', JSON.stringify(modeData, null, 2));

    return c.json({
      success: true,
      message: `Worker allocation updated: ${evalWorkers} eval, ${paWorkers} PA, ${refinementWorkers} refinement. Coordinator will adjust on next cycle.`,
      mode: modeData
    });
  } catch (e) {
    return c.json({ success: false, error: String(e) }, 500);
  }
});

// Start refinement mode (reduces discovery workers, adds refinement workers)
app.post('/api/refinement/start', async (c) => {
  try {
    const body = await c.req.json().catch(() => ({}));
    const discoveryWorkers = body.discovery_workers ?? 4;  // Default: keep 4 discovery
    const refinementWorkers = body.refinement_workers ?? 12; // Default: 12 refinement (16 total)
    
    const modeData = {
      mode: 'refinement',
      discovery_workers: discoveryWorkers,
      refinement_workers: refinementWorkers,
      started_at: new Date().toISOString(),
      last_update: new Date().toISOString(),
      requested_by: 'dashboard'
    };
    
    await Bun.write('../engine/state/mode.json', JSON.stringify(modeData, null, 2));
    
    // V3.11.1: Reset any stale in_progress items from previous crashes
    // This ensures they'll be picked up fresh by the new refinement workers
    await sql`
      UPDATE winners 
      SET refinement_status = 'pending'
      WHERE refinement_status = 'in_progress'
    `;
    
    // Get queue stats
    const stats = await sql`
      SELECT 
        (SELECT COUNT(*) FROM winners WHERE refinement_status = 'pending') as pending,
        (SELECT COUNT(*) FROM winners WHERE refinement_status = 'in_progress') as in_progress,
        (SELECT COUNT(*) FROM winners WHERE refinement_status = 'completed') as completed
    `;
    
    return c.json({ 
      success: true, 
      message: 'Refinement mode started. Coordinator will adjust workers on next cycle.',
      mode: modeData,
      queue: stats[0]
    });
  } catch (e) {
    return c.json({ success: false, error: String(e) }, 500);
  }
});

// Stop refinement mode (return to full discovery)
app.post('/api/refinement/stop', async (c) => {
  try {
    const body = await c.req.json().catch(() => ({}));
    const discoveryWorkers = body.discovery_workers ?? 16;  // Default: back to 16
    
    // V3.14.3: Set auto_robustness: false to prevent engine from overriding manual stop
    const modeData = {
      mode: 'discovery',
      discovery_workers: discoveryWorkers,
      refinement_workers: 0,
      auto_robustness: false,  // Disable auto-switching when manually stopped
      stopped_at: new Date().toISOString(),
      last_update: new Date().toISOString(),
      requested_by: 'dashboard'
    };
    
    await Bun.write('../engine/state/mode.json', JSON.stringify(modeData, null, 2));
    
    // V3.11.1: Reset orphaned in_progress items back to pending
    // These were left stranded when refinement workers were terminated
    const resetResult = await sql`
      UPDATE winners 
      SET refinement_status = 'pending'
      WHERE refinement_status = 'in_progress'
      RETURNING id
    `;
    const resetCount = resetResult.length;
    
    return c.json({ 
      success: true, 
      message: `Discovery mode resumed. ${resetCount > 0 ? `Reset ${resetCount} orphaned in_progress items.` : ''} Coordinator will adjust workers on next cycle.`,
      mode: modeData,
      reset_count: resetCount
    });
  } catch (e) {
    return c.json({ success: false, error: String(e) }, 500);
  }
});

// ═══════════════════════════════════════════════════════════════════════════
// INSTRUMENTS & STRATEGIES
// ═══════════════════════════════════════════════════════════════════════════

app.get('/api/instruments', async (c) => {
  const instruments = await sql`
    SELECT * FROM instruments 
    WHERE active = true
    ORDER BY symbol
  `;
  return c.json(instruments);
});

app.get('/api/strategies', async (c) => {
  const strategies = await sql`
    SELECT * FROM strategy_types 
    WHERE active = true
    ORDER BY name
  `;
  return c.json(strategies);
});

// ═══════════════════════════════════════════════════════════════════════════
// V4.0: LIVE TRADING API
// ═══════════════════════════════════════════════════════════════════════════

// GET /api/live/status - Overall live trading status
app.get('/api/live/status', async (c) => {
  const strategies = await sql`
    SELECT ls.*, w.strategy_type_id, w.instrument_id, w.name as winner_name,
           sa.name as account_name
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
    WHERE ls.is_enabled = TRUE
  `;

  const totalPnl = strategies.reduce((sum: number, s: any) => sum + (Number(s.total_pnl) || 0), 0);
  const dailyPnl = strategies.reduce((sum: number, s: any) => sum + (Number(s.daily_pnl) || 0), 0);
  const openPositions = strategies.filter((s: any) => s.current_position !== 0).length;

  return c.json({
    active_strategies: strategies.length,
    open_positions: openPositions,
    daily_pnl: dailyPnl,
    total_pnl: totalPnl,
    strategies: strategies.map((s: any) => ({
      id: s.id,
      winner_name: s.winner_name,
      strategy_type: s.strategy_type_id,
      instrument: s.instrument_id,
      account: s.account_name,
      current_position: s.current_position,
      daily_pnl: Number(s.daily_pnl) || 0,
      total_pnl: Number(s.total_pnl) || 0,
      is_enabled: s.is_enabled,
    })),
  });
});

// GET /api/live/strategies - List all live-enabled strategies
// V4.1.9: Includes fresh_score / forward_score / recent_score for degradation tracking
app.get('/api/live/strategies', async (c) => {
  const strategies = await sql`
    SELECT ls.*, w.strategy_type_id, w.instrument_id, w.name as winner_name,
           w.parameters, w.sharpe_ratio, w.apex_potential_score,
           w.fresh_score, w.fresh_score_at, w.forward_score, w.recent_score,
           w.fresh_net_profit, w.fresh_total_trades, w.fresh_win_rate,
           w.fresh_profit_factor, w.fresh_max_drawdown,
           sa.name as account_name, sa.tradovate_account_id
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
    ORDER BY ls.is_enabled DESC, ls.created_at DESC
  `;
  return c.json(strategies);
});

// GET /api/live/strategies/:winnerId/score-history - Score trajectory over time
// V4.1.9: Returns history of fresh/forward/recent scores for trajectory analysis
app.get('/api/live/winners/:winnerId/score-history', async (c) => {
  const winnerId = c.req.param('winnerId');
  const history = await sql`
    SELECT computed_at, fresh_score, forward_score, recent_score,
           net_profit, total_trades, win_rate, profit_factor, max_drawdown,
           data_start, data_end, data_days, trigger_type
    FROM winner_score_history
    WHERE winner_id = ${winnerId}
    ORDER BY computed_at ASC
    LIMIT 100
  `;
  return c.json(history);
});

// V4.0.4: Instruments that have tradeable mini equivalents (10:1 ratio)
const HAS_MINI_INSTRUMENTS = new Set([
  'ES.v.0', 'NQ.v.0', 'YM.v.0', 'RTY.v.0', 'GC.v.0', 'CL.v.0', 'NG.v.0',
]);

// POST /api/live/strategies/:winnerId/enable - Enable a winner for live trading
app.post('/api/live/strategies/:winnerId/enable', async (c) => {
  const winnerId = c.req.param('winnerId');
  const body = await c.req.json();
  const { sim_account_id, contract_size = 1.0, max_positions = null, daily_loss_limit = null, max_drawdown = 2000 } = body;

  if (!sim_account_id) {
    return c.json({ error: 'sim_account_id is required' }, 400);
  }

  // Check for instrument conflict
  const winner = await sql`SELECT instrument_id FROM winners WHERE id = ${winnerId}`;
  if (!winner.length) {
    return c.json({ error: 'Winner not found' }, 404);
  }

  const instrumentId = winner[0].instrument_id;

  // V4.0.4: Validate contract_size against instrument type
  if (contract_size < 1.0 && !HAS_MINI_INSTRUMENTS.has(instrumentId)) {
    return c.json({
      error: `${instrumentId.replace('.v.0', '')} does not have a mini equivalent. Contract size must be >= 1.`
    }, 400);
  }
  if (contract_size < 1.0 && HAS_MINI_INSTRUMENTS.has(instrumentId)) {
    const miniQty = Math.round(contract_size * 10);
    if (miniQty <= 0) {
      return c.json({ error: `Contract size ${contract_size} translates to 0 mini contracts. Minimum is 0.1.` }, 400);
    }
  }

  const conflict = await sql`
    SELECT ls.id, w.name as winner_name
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    WHERE ls.sim_account_id = ${sim_account_id}
      AND ls.is_enabled = TRUE
      AND w.instrument_id = ${instrumentId}
  `;

  if (conflict.length > 0) {
    return c.json({
      error: `Conflict: ${conflict[0].winner_name} is already trading ${instrumentId} on this account`
    }, 409);
  }

  // Create or update live_strategy
  const result = await sql`
    INSERT INTO live_strategies (winner_id, sim_account_id, is_enabled, contract_size, max_positions, daily_loss_limit, max_drawdown)
    VALUES (${winnerId}, ${sim_account_id}, TRUE, ${contract_size}, ${max_positions}, ${daily_loss_limit}, ${max_drawdown})
    ON CONFLICT (winner_id, sim_account_id) DO UPDATE SET
      is_enabled = TRUE, contract_size = ${contract_size}, max_positions = ${max_positions},
      daily_loss_limit = ${daily_loss_limit}, max_drawdown = ${max_drawdown}, updated_at = NOW()
    RETURNING *
  `;

  // Also flag the winner as live_enabled
  await sql`UPDATE winners SET live_enabled = TRUE WHERE id = ${winnerId}`;

  return c.json(result[0]);
});

// POST /api/live/strategies/:id/disable - Disable a live strategy
app.post('/api/live/strategies/:id/disable', async (c) => {
  const id = c.req.param('id');
  // Get winner_id before disabling so we can clear live_enabled flag
  const ls = await sql`SELECT winner_id FROM live_strategies WHERE id = ${id}`;
  await sql`UPDATE live_strategies SET is_enabled = FALSE, updated_at = NOW() WHERE id = ${id}`;
  // Clear live_enabled flag on winner
  if (ls.length > 0) {
    await sql`UPDATE winners SET live_enabled = FALSE WHERE id = ${ls[0].winner_id}`;
  }
  return c.json({ ok: true });
});

// GET /api/live/diversification-check - Diversification analysis at deploy time
// Issue #41: warn before enabling a winner that's similar to one already live
//
// Two Apex blowouts (Golden Eagle 2026-04-16, Alpha Monk 2026-04-23) were both
// donchian-CL. Memory feedback_no_winner_concentration_across_pa.md exists but the
// dashboard doesn't enforce it — this endpoint surfaces the diversification picture
// to the modal so the human can see it before clicking "Enable Trading".
app.get('/api/live/diversification-check', async (c) => {
  const winnerId = c.req.query('winner_id');
  const accountIdRaw = c.req.query('account_id');
  if (!winnerId || !accountIdRaw) {
    return c.json({ error: 'winner_id and account_id are required' }, 400);
  }
  const accountId = parseInt(accountIdRaw, 10);
  if (!Number.isFinite(accountId)) {
    return c.json({ error: 'account_id must be an integer' }, 400);
  }
  // winner_id is a uuid — postgres throws on malformed input before we can return 404.
  if (!/^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/.test(winnerId)) {
    return c.json({ error: 'winner_id must be a uuid' }, 400);
  }

  const winnerRows = await sql`
    SELECT id, name, strategy_type_id, instrument_id
    FROM winners WHERE id = ${winnerId}
  `;
  if (winnerRows.length === 0) {
    return c.json({ error: 'Winner not found' }, 404);
  }
  const winner = winnerRows[0];

  const accountRows = await sql`SELECT id, name FROM sim_accounts WHERE id = ${accountId}`;
  const account = accountRows[0] ?? null;

  // Pull every currently-enabled live strategy with its winner + account info.
  // Set is small (active strategies usually <30) — no need for SQL-side filtering.
  // Includes the same winner if it's already live elsewhere — that's the case
  // the test plan exercises ("a winner that's already on an account").
  const enabled = await sql`
    SELECT ls.id AS live_strategy_id,
           ls.sim_account_id,
           ls.winner_id,
           w.name           AS winner_name,
           w.strategy_type_id,
           w.instrument_id,
           sa.name          AS account_name
    FROM live_strategies ls
    JOIN winners w     ON w.id  = ls.winner_id
    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
    WHERE ls.is_enabled = TRUE
  `;

  type Match = {
    live_strategy_id: number;
    sim_account_id: number;
    winner_id: string;
    winner_name: string;
    strategy_type: string;
    instrument: string;
    account_name: string;
    match_type: 'exact' | 'instrument' | 'strategy_type';
  };

  const matches: Match[] = [];
  for (const row of enabled) {
    const sameType = row.strategy_type_id === winner.strategy_type_id;
    const sameInstr = row.instrument_id === winner.instrument_id;
    if (!sameType && !sameInstr) continue;
    matches.push({
      live_strategy_id: row.live_strategy_id,
      sim_account_id: row.sim_account_id,
      winner_id: row.winner_id,
      winner_name: row.winner_name,
      strategy_type: row.strategy_type_id,
      instrument: row.instrument_id,
      account_name: row.account_name,
      match_type: sameType && sameInstr ? 'exact' : sameInstr ? 'instrument' : 'strategy_type',
    });
  }

  let level: 'exact' | 'high' | 'medium' | 'none' = 'none';
  if (matches.some((m) => m.match_type === 'exact')) level = 'exact';
  else if (matches.some((m) => m.match_type === 'instrument')) level = 'high';
  else if (matches.some((m) => m.match_type === 'strategy_type')) level = 'medium';

  // Account exposure — current state of the chosen account.
  const onAccount = enabled.filter((r: any) => r.sim_account_id === accountId);
  const account_exposure = account
    ? {
        account_id: account.id,
        account_name: account.name,
        enabled_count: onAccount.length,
        instruments: Array.from(new Set(onAccount.map((r: any) => r.instrument_id))),
        strategy_types: Array.from(new Set(onAccount.map((r: any) => r.strategy_type_id))),
      }
    : null;

  // Warnings — referencing past blowouts when the danger pattern is present.
  // KNOWN_BLOWOUTS captures incidents recorded in project memory; expand as new
  // ones happen so the dashboard always speaks from history, not abstraction.
  const KNOWN_BLOWOUTS: Array<{
    strategy_type: string;
    instrument: string;
    description: string;
  }> = [
    {
      strategy_type: 'donchian',
      instrument: 'CL.v.0',
      description:
        'donchian-CL caused 2 Apex blowouts (Golden Eagle 2026-04-16, Alpha Monk 2026-04-23) — same signal source on multiple PA accounts is correlated risk, not diversification',
    },
  ];

  type Warning = { severity: 'critical' | 'warning' | 'info'; message: string; reference?: string };
  const warnings: Warning[] = [];

  const exactOnAccount = matches.find(
    (m) => m.match_type === 'exact' && m.sim_account_id === accountId,
  );
  if (exactOnAccount) {
    warnings.push({
      severity: 'critical',
      message: `Already enabled: ${exactOnAccount.winner_name} on ${exactOnAccount.account_name} is the same strategy type and instrument. Enable will be blocked by /enable's per-account instrument conflict check.`,
    });
  }

  const exactElsewhere = matches.filter(
    (m) => m.match_type === 'exact' && m.sim_account_id !== accountId,
  );
  if (exactElsewhere.length > 0) {
    const names = exactElsewhere
      .map((m) => `${m.winner_name} on ${m.account_name}`)
      .join(', ');
    warnings.push({
      severity: 'critical',
      message: `Same strategy type + instrument already live elsewhere: ${names}. Identical signal source means correlated blowout risk across accounts.`,
      reference: 'feedback_no_winner_concentration_across_pa.md',
    });
  }

  for (const blowout of KNOWN_BLOWOUTS) {
    if (
      winner.strategy_type_id === blowout.strategy_type &&
      winner.instrument_id === blowout.instrument
    ) {
      warnings.push({
        severity: 'critical',
        message: blowout.description,
        reference: 'project_alpha_monk_apex_53.md',
      });
    }
  }

  if (warnings.length === 0 && level === 'high') {
    const m = matches.find((x) => x.match_type === 'instrument')!;
    warnings.push({
      severity: 'warning',
      message: `Same instrument already live: ${m.winner_name} (${m.strategy_type}) on ${m.account_name}. Consider whether two strategies on ${m.instrument} compounds correlated drawdown.`,
    });
  }
  if (warnings.length === 0 && level === 'medium') {
    const m = matches.find((x) => x.match_type === 'strategy_type')!;
    warnings.push({
      severity: 'info',
      message: `Same strategy type already live: ${m.winner_name} (${m.instrument}) on ${m.account_name}.`,
    });
  }

  if (account_exposure && account_exposure.enabled_count >= 3) {
    warnings.push({
      severity: 'warning',
      message: `${account_exposure.account_name} already runs ${account_exposure.enabled_count} enabled strategies (${account_exposure.instruments.join(', ')}). Adding another concentrates account exposure.`,
    });
  }

  return c.json({
    winner: {
      id: winner.id,
      name: winner.name,
      strategy_type: winner.strategy_type_id,
      instrument: winner.instrument_id,
    },
    similarity: { level, matches },
    account_exposure,
    warnings,
  });
});

// PATCH /api/live/strategies/:id - Update strategy config
app.patch('/api/live/strategies/:id', async (c) => {
  const id = parseInt(c.req.param('id'), 10);
  if (!Number.isFinite(id)) {
    return c.json({ error: 'Invalid strategy id' }, 400);
  }
  const body = await c.req.json();

  const allowed = ['contract_size', 'max_positions', 'daily_loss_limit', 'max_drawdown'] as const;
  const updates: Record<string, unknown> = {};
  for (const f of allowed) {
    if (body[f] !== undefined) updates[f] = body[f];
  }

  if (Object.keys(updates).length === 0) {
    return c.json({ error: 'No fields to update' }, 400);
  }

  await sql`UPDATE live_strategies SET ${sql(updates)}, updated_at = NOW() WHERE id = ${id}`;
  return c.json({ ok: true });
});

// GET /api/live/positions - Current open positions
app.get('/api/live/positions', async (c) => {
  const positions = await sql`
    SELECT lp.*, ls.id as strategy_id, w.name as winner_name, w.strategy_type_id
    FROM live_positions lp
    JOIN live_strategies ls ON ls.id = lp.live_strategy_id
    JOIN winners w ON w.id = ls.winner_id
    WHERE lp.closed_at IS NULL
    ORDER BY lp.opened_at DESC
  `;
  return c.json(positions);
});

// POST /api/live/positions/:id/flatten - DISABLED (issue #17)
// The previous implementation only updated the DB row (closed_at, quantity=0)
// without sending a flatten order to CrossTrade or NinjaTrader. The DB would
// show the position closed while the broker position remained open, leading
// to phantom flattens, P&L drift, and risk-limit miscalculation.
// Re-enable only after wiring this to the live executor's flatten path
// (engine/src/crosstrade/trading.py) with fill verification.
app.post('/api/live/positions/:id/flatten', async (c) => {
  return c.json(
    {
      error: 'disabled',
      message:
        'Flatten the broker position manually in NinjaTrader. The dashboard button was removed because it only closed the DB row, leaving the broker position open.',
    },
    410,
  );
});

// GET /api/live/orders - Order history
app.get('/api/live/orders', async (c) => {
  const limit = parseInt(c.req.query('limit') || '50', 10);
  const strategyIdRaw = c.req.query('strategy_id');
  const strategyId = strategyIdRaw !== undefined ? parseInt(strategyIdRaw, 10) : NaN;
  const hasStrategyFilter = Number.isFinite(strategyId);

  const orders = await sql`
    SELECT lo.*, w.name as winner_name, w.strategy_type_id,
           w.parameters->>'tp_ticks' as tp_ticks,
           w.parameters->>'sl_ticks' as sl_ticks,
           (SELECT lp.realized_pnl FROM live_positions lp
            WHERE lp.live_strategy_id = lo.live_strategy_id
            AND lp.opened_at BETWEEN lo.created_at - interval '10 seconds' AND lo.created_at + interval '120 seconds'
            AND lp.closed_at IS NOT NULL
            ORDER BY lp.opened_at LIMIT 1) as trade_pnl,
           (SELECT lp.current_price FROM live_positions lp
            WHERE lp.live_strategy_id = lo.live_strategy_id
            AND lp.opened_at BETWEEN lo.created_at - interval '10 seconds' AND lo.created_at + interval '120 seconds'
            AND lp.closed_at IS NOT NULL
            ORDER BY lp.opened_at LIMIT 1) as exit_price
    FROM live_orders lo
    JOIN live_strategies ls ON ls.id = lo.live_strategy_id
    JOIN winners w ON w.id = ls.winner_id
    ${hasStrategyFilter ? sql`WHERE lo.live_strategy_id = ${strategyId}` : sql``}
    ORDER BY lo.created_at DESC LIMIT ${Number.isFinite(limit) ? limit : 50}
  `;
  return c.json(orders);
});

// GET /api/live/strategies/:id/stats - Strategy detail with performance stats
app.get('/api/live/strategies/:id/stats', async (c) => {
  const id = c.req.param('id');

  // Fetch strategy with winner + account info
  const strategies = await sql`
    SELECT ls.*, w.strategy_type_id, w.instrument_id, w.name as winner_name,
           w.parameters, w.sharpe_ratio, w.apex_potential_score,
           sa.name as account_name, sa.tradovate_account_id
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
    WHERE ls.id = ${id}
  `;

  if (!strategies.length) {
    return c.json({ error: 'Strategy not found' }, 404);
  }

  const strategy = strategies[0];

  // Compute stats from closed positions
  const statsResult = await sql`
    SELECT
      COUNT(*)::int as total_trades,
      COUNT(*) FILTER (WHERE realized_pnl > 0)::int as wins,
      COUNT(*) FILTER (WHERE realized_pnl <= 0)::int as losses,
      COALESCE(SUM(realized_pnl), 0) as total_pnl,
      COALESCE(AVG(realized_pnl) FILTER (WHERE realized_pnl > 0), 0) as avg_win,
      COALESCE(AVG(realized_pnl) FILTER (WHERE realized_pnl <= 0), 0) as avg_loss,
      COALESCE(SUM(realized_pnl) FILTER (WHERE realized_pnl > 0), 0) as gross_wins,
      COALESCE(ABS(SUM(realized_pnl) FILTER (WHERE realized_pnl <= 0)), 0) as gross_losses,
      COALESCE(MAX(realized_pnl), 0) as best_trade,
      COALESCE(MIN(realized_pnl), 0) as worst_trade
    FROM live_positions
    WHERE live_strategy_id = ${id} AND closed_at IS NOT NULL
      AND opened_at >= '2026-03-25'
  `;

  const raw = statsResult[0];
  const totalTrades = Number(raw.total_trades);
  const wins = Number(raw.wins);
  const losses = Number(raw.losses);
  const winRate = totalTrades > 0 ? wins / totalTrades : 0;
  const avgWin = Number(raw.avg_win);
  const avgLoss = Number(raw.avg_loss);
  const grossWins = Number(raw.gross_wins);
  const grossLosses = Number(raw.gross_losses);
  const profitFactor = grossLosses > 0 ? grossWins / grossLosses : grossWins > 0 ? Infinity : 0;
  const expectancy = totalTrades > 0 ? (winRate * avgWin) + ((1 - winRate) * avgLoss) : 0;

  // Daily breakdown
  const dailyBreakdown = await sql`
    SELECT
      DATE(closed_at) as trade_date,
      COUNT(*)::int as trades,
      COALESCE(SUM(realized_pnl), 0) as pnl,
      COUNT(*) FILTER (WHERE realized_pnl > 0)::int as wins,
      COUNT(*) FILTER (WHERE realized_pnl <= 0)::int as losses
    FROM live_positions
    WHERE live_strategy_id = ${id} AND closed_at IS NOT NULL
      AND opened_at >= '2026-03-25'
    GROUP BY DATE(closed_at)
    ORDER BY trade_date DESC
  `;

  // Trade history from closed positions (authoritative source for P&L)
  const trades = await sql`
    SELECT id, contract_symbol, quantity, avg_entry_price, current_price,
           realized_pnl, opened_at, closed_at
    FROM live_positions
    WHERE live_strategy_id = ${id} AND closed_at IS NOT NULL
      AND opened_at >= '2026-03-25'
    ORDER BY opened_at DESC
  `;

  return c.json({
    strategy,
    stats: {
      total_trades: totalTrades,
      wins,
      losses,
      win_rate: winRate,
      wl_ratio: `${wins}:${losses}`,
      total_pnl: Number(strategy.total_pnl) || 0,
      daily_pnl: Number(strategy.daily_pnl) || 0,
      avg_win: avgWin,
      avg_loss: avgLoss,
      profit_factor: profitFactor,
      best_trade: Number(raw.best_trade),
      worst_trade: Number(raw.worst_trade),
      expectancy,
    },
    daily_breakdown: dailyBreakdown.map((d: any) => ({
      trade_date: d.trade_date,
      trades: Number(d.trades),
      pnl: Number(d.pnl),
      wins: Number(d.wins),
      losses: Number(d.losses),
    })),
    trades: trades.map((t: any) => ({
      id: t.id,
      contract_symbol: t.contract_symbol,
      quantity: t.quantity,
      entry_price: Number(t.avg_entry_price),
      exit_price: Number(t.current_price),
      pnl: Number(t.realized_pnl),
      opened_at: t.opened_at,
      closed_at: t.closed_at,
    })),
  });
});

// GET /api/live/accounts - List sim accounts
app.get('/api/live/accounts', async (c) => {
  const accounts = await sql`
    SELECT sa.*,
           (SELECT COUNT(*) FROM live_strategies ls WHERE ls.sim_account_id = sa.id AND ls.is_enabled = TRUE) as active_strategies,
           (SELECT COALESCE(SUM(ls.total_pnl), 0) FROM live_strategies ls WHERE ls.sim_account_id = sa.id) as total_pnl
    FROM sim_accounts sa
    ORDER BY sa.created_at DESC
  `;
  return c.json(accounts);
});

// POST /api/live/accounts - Add a sim account
app.post('/api/live/accounts', async (c) => {
  const body = await c.req.json();
  const { name, tradovate_account_id, environment = 'demo' } = body;

  if (!name || !tradovate_account_id) {
    return c.json({ error: 'name and tradovate_account_id are required' }, 400);
  }

  const result = await sql`
    INSERT INTO sim_accounts (name, tradovate_account_id, environment)
    VALUES (${name}, ${tradovate_account_id}, ${environment})
    RETURNING *
  `;
  return c.json(result[0]);
});

// GET /api/live/pnl - P&L summary
app.get('/api/live/pnl', async (c) => {
  const strategies = await sql`
    SELECT ls.id, w.name as winner_name, w.strategy_type_id, w.instrument_id,
           sa.name as account_name,
           ls.daily_pnl, ls.total_pnl, ls.current_position
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
    WHERE ls.is_enabled = TRUE
    ORDER BY ls.total_pnl DESC
  `;

  const totalPnl = strategies.reduce((sum: number, s: any) => sum + (Number(s.total_pnl) || 0), 0);
  const dailyPnl = strategies.reduce((sum: number, s: any) => sum + (Number(s.daily_pnl) || 0), 0);

  return c.json({
    total_pnl: totalPnl,
    daily_pnl: dailyPnl,
    strategies,
  });
});

// ═══════════════════════════════════════════════════════════════════════════
// V4.0: PERFORMANCE MONITORING API
// ═══════════════════════════════════════════════════════════════════════════

// GET /api/performance/:winnerId - Performance history for a winner
app.get('/api/performance/:winnerId', async (c) => {
  const winnerId = c.req.param('winnerId');
  const days = parseInt(c.req.query('days') || '90');

  const history = await sql`
    SELECT * FROM winner_performance
    WHERE winner_id = ${winnerId}
    ORDER BY eval_date DESC
    LIMIT ${days}
  `;
  return c.json(history);
});

// GET /api/performance/degraded - List degraded strategies
app.get('/api/performance/degraded', async (c) => {
  const degraded = await sql`
    SELECT wp.*, w.name as winner_name, w.strategy_type_id, w.instrument_id
    FROM winner_performance wp
    JOIN winners w ON w.id = wp.winner_id
    WHERE wp.degradation_flag = TRUE
      AND wp.eval_date = (SELECT MAX(eval_date) FROM winner_performance WHERE winner_id = wp.winner_id)
    ORDER BY wp.eval_date DESC
  `;
  return c.json(degraded);
});

// GET /api/live/winners-available - Winners available to enable for live trading
app.get('/api/live/winners-available', async (c) => {
  const winners = await sql`
    SELECT w.id, w.name, w.strategy_type_id, w.instrument_id, w.parameters,
           w.sharpe_ratio, w.apex_potential_score, w.profit_factor,
           w.apex_phase, w.apex_pass_rate, w.live_enabled,
           r.optimization_score, r.base_timeframe, r.contract_size, r.max_drawdown,
           CASE WHEN ls.id IS NOT NULL THEN TRUE ELSE FALSE END as is_live
    FROM winners w
    JOIN runs r ON r.id = w.run_id
    LEFT JOIN live_strategies ls ON ls.winner_id = w.id AND ls.is_enabled = TRUE
    WHERE w.status IN ('discovered', 'validated')
    ORDER BY r.optimization_score DESC
  `;
  return c.json(winners);
});

// ═══════════════════════════════════════════════════════════════════════════
// HOME / TODAY ROLLUP (issues #40 + #37)
// ═══════════════════════════════════════════════════════════════════════════

// GET /api/home/today - Single-call rollup for the dashboard's "Today" card.
//
// Closes #40 (full Today card) and #37 (3-card subset row — today's P&L, open
// positions, active strategies). Aggregates across live_positions /
// live_strategies / prop_farm_accounts so the home page doesn't have to fan out
// to /api/live/{status,positions,pnl,prop-farm/accounts} per render.
//
// Time-zone notes:
//   - Trading day boundaries are in America/New_York (session is ET).
//   - Returned ISO timestamps are absolute (UTC); the dashboard re-renders in MST.
//
// Excluded data:
//   - prop_farm_accounts.id IN (1,2) — pre-Ralph PA blowouts, not representative.
//   - live_positions.opened_at < '2026-03-25' — pre-V4.0.6 TP/SL bug data
//     (matches the Strategy Detail page's exclusion in /api/live/strategies/:id/stats).
app.get('/api/home/today', async (c) => {
  // Single round-trip to Postgres for everything that is keyed off "today" / "yesterday"
  // in the trading-session timezone. Using FILTER clauses keeps it to one pass over
  // live_positions rather than the N sub-queries that bit /api/stats under engine load.
  const tradeRows = await sql`
    WITH bounds AS (
      SELECT
        ((NOW() AT TIME ZONE 'America/New_York')::date) AS today_et,
        ((NOW() AT TIME ZONE 'America/New_York')::date - INTERVAL '1 day')::date AS yesterday_et
    ),
    closed AS (
      SELECT lp.realized_pnl,
             lp.closed_at,
             ls.sim_account_id,
             sa.name AS account_name,
             ((lp.closed_at AT TIME ZONE 'America/New_York')::date) AS closed_et
      FROM live_positions lp
      JOIN live_strategies ls ON ls.id = lp.live_strategy_id
      JOIN sim_accounts sa    ON sa.id = ls.sim_account_id
      WHERE lp.closed_at IS NOT NULL
        AND lp.opened_at >= '2026-03-25'
    )
    SELECT
      (SELECT today_et FROM bounds)     AS today_et,
      (SELECT yesterday_et FROM bounds) AS yesterday_et,
      -- Yesterday rollups
      COALESCE(SUM(realized_pnl) FILTER (WHERE closed_et = (SELECT yesterday_et FROM bounds)), 0) AS yesterday_total_pnl,
      COUNT(*) FILTER (WHERE closed_et = (SELECT yesterday_et FROM bounds))::int AS yesterday_trade_count,
      COUNT(*) FILTER (WHERE closed_et = (SELECT yesterday_et FROM bounds) AND realized_pnl > 0)::int AS yesterday_wins,
      COUNT(*) FILTER (WHERE closed_et = (SELECT yesterday_et FROM bounds) AND realized_pnl <= 0)::int AS yesterday_losses,
      -- Today rollups (realized only — unrealized comes from open positions below)
      COALESCE(SUM(realized_pnl) FILTER (WHERE closed_et = (SELECT today_et FROM bounds)), 0) AS today_realized_pnl,
      COUNT(*) FILTER (WHERE closed_et = (SELECT today_et FROM bounds))::int AS today_trade_count
    FROM closed
  `;

  const yesterdayPerAccount = await sql`
    WITH bounds AS (
      SELECT ((NOW() AT TIME ZONE 'America/New_York')::date - INTERVAL '1 day')::date AS yesterday_et
    )
    SELECT sa.name AS account_name,
           COALESCE(SUM(lp.realized_pnl), 0) AS pnl,
           COUNT(*)::int                    AS trades
    FROM live_positions lp
    JOIN live_strategies ls ON ls.id = lp.live_strategy_id
    JOIN sim_accounts sa    ON sa.id = ls.sim_account_id
    WHERE lp.closed_at IS NOT NULL
      AND lp.opened_at >= '2026-03-25'
      AND ((lp.closed_at AT TIME ZONE 'America/New_York')::date) = (SELECT yesterday_et FROM bounds)
    GROUP BY sa.name
    ORDER BY pnl DESC
  `;

  // Open positions — count, notional, unrealized P&L. instruments.point_value is the
  // dollar-per-point multiplier (e.g. ES = $50, MES = $5), NULL fallback to 1 just so a
  // missing row doesn't NaN the whole sum (instrument list is hand-curated, missing rows
  // are surfaced as "$? notional" not as a 500).
  const openRows = await sql`
    SELECT
      COUNT(*)::int AS open_count,
      COALESCE(SUM(ABS(lp.quantity) * lp.avg_entry_price * COALESCE(i.point_value, 1)), 0) AS notional,
      COALESCE(SUM(lp.unrealized_pnl), 0) AS unrealized_pnl
    FROM live_positions lp
    JOIN live_strategies ls ON ls.id = lp.live_strategy_id
    JOIN winners w          ON w.id  = ls.winner_id
    LEFT JOIN instruments i ON i.id  = w.instrument_id
    WHERE lp.closed_at IS NULL
  `;

  const activeStrategiesRows = await sql`
    SELECT COUNT(*)::int AS active FROM live_strategies WHERE is_enabled = TRUE
  `;

  // Accounts in eval — excluding the pre-Ralph PA accounts (1,2). This is the
  // "what needs babysitting tomorrow" count.
  const evalAccountsRows = await sql`
    SELECT COUNT(*)::int AS eval_count
    FROM prop_farm_accounts
    WHERE id NOT IN (1, 2) AND status = 'eval'
  `;

  // Alerts (last 24h) — sourced from observable persistent state since Telegram alerts
  // aren't in the DB. Two definite signals:
  //   - prop_farm_accounts blown in the last 24h
  //   - closed positions with realized_pnl <= -0.9 * daily_loss_limit (near-blow events)
  const alertRows = await sql`
    SELECT
      (SELECT COUNT(*)::int
         FROM prop_farm_accounts
         WHERE id NOT IN (1, 2)
           AND blown_date IS NOT NULL
           AND blown_date >= NOW() - INTERVAL '24 hours') AS blown_24h,
      (SELECT COUNT(*)::int
         FROM live_positions lp
         JOIN live_strategies ls ON ls.id = lp.live_strategy_id
         WHERE lp.closed_at IS NOT NULL
           AND lp.closed_at >= NOW() - INTERVAL '24 hours'
           AND ls.daily_loss_limit IS NOT NULL
           AND lp.realized_pnl <= -0.9 * ls.daily_loss_limit) AS near_blow_24h
  `;

  // Session window: pick the most common (start_time, end_time) across enabled
  // strategies, falling back to standard ET RTH (09:30 → 16:00). Returned as
  // absolute ISO timestamps anchored to today's ET date.
  const sessionRows = await sql`
    SELECT session_start, session_end, COUNT(*)::int AS n
    FROM live_strategies
    WHERE is_enabled = TRUE
    GROUP BY session_start, session_end
    ORDER BY n DESC
    LIMIT 1
  `;

  const todayEt: string = String(tradeRows[0]?.today_et ?? '');
  const startTime: string = sessionRows[0]?.session_start ?? '09:30:00';
  const endTime: string = sessionRows[0]?.session_end ?? '16:00:00';

  // Build absolute timestamps. Postgres handles the TZ math — we ask for the moment
  // that "<today_et> <hh:mm:ss>" represents in America/New_York and get a UTC timestamp back.
  const sessionTsRows = await sql`
    SELECT
      ((${todayEt}::date + ${startTime}::time) AT TIME ZONE 'America/New_York') AS start_ts,
      ((${todayEt}::date + ${endTime}::time)   AT TIME ZONE 'America/New_York') AS end_ts,
      EXTRACT(EPOCH FROM (
        ((${todayEt}::date + ${endTime}::time) AT TIME ZONE 'America/New_York') - NOW()
      ))::int AS seconds_to_close,
      (
        NOW() >= ((${todayEt}::date + ${startTime}::time) AT TIME ZONE 'America/New_York')
        AND NOW() < ((${todayEt}::date + ${endTime}::time) AT TIME ZONE 'America/New_York')
      ) AS is_open
  `;

  // Pre-market check status isn't persisted to a table yet — surface that explicitly
  // so the UI can render "Not run today / configure source" rather than show "OK"
  // when nothing actually verified the pipeline. When/if a pre_market_checks table
  // ships, swap this stub for the real query.
  const preMarketCheck = {
    status: 'not_persisted' as const,
    last_run_at: null as string | null,
    note: 'Pre-market check results are not persisted to the database — run scripts/pre-market-check.sh manually.',
  };

  const trade = tradeRows[0] ?? {};
  const open = openRows[0] ?? {};
  const session = sessionTsRows[0] ?? {};
  const alerts = alertRows[0] ?? {};

  const todayRealized = Number(trade.today_realized_pnl ?? 0);
  const openUnrealized = Number(open.unrealized_pnl ?? 0);

  return c.json({
    generated_at: new Date().toISOString(),
    yesterday: {
      date: String(trade.yesterday_et ?? ''),
      total_pnl: Number(trade.yesterday_total_pnl ?? 0),
      trade_count: Number(trade.yesterday_trade_count ?? 0),
      wins: Number(trade.yesterday_wins ?? 0),
      losses: Number(trade.yesterday_losses ?? 0),
      per_account: yesterdayPerAccount.map((row: any) => ({
        account_name: row.account_name,
        pnl: Number(row.pnl ?? 0),
        trades: Number(row.trades ?? 0),
      })),
    },
    open: {
      count: Number(open.open_count ?? 0),
      notional: Number(open.notional ?? 0),
      unrealized_pnl: openUnrealized,
    },
    today: {
      date: String(trade.today_et ?? ''),
      // The "today's P&L" the user wants on the home subset row is realized + open uPnL.
      pnl: todayRealized + openUnrealized,
      realized_pnl: todayRealized,
      unrealized_pnl: openUnrealized,
      trade_count: Number(trade.today_trade_count ?? 0),
      active_strategies: Number(activeStrategiesRows[0]?.active ?? 0),
    },
    session: {
      start: session.start_ts ? new Date(session.start_ts as string | Date).toISOString() : null,
      end: session.end_ts ? new Date(session.end_ts as string | Date).toISOString() : null,
      seconds_to_close: Number(session.seconds_to_close ?? 0),
      is_open: Boolean(session.is_open ?? false),
      timezone: 'America/New_York',
      pre_market_check: preMarketCheck,
    },
    alerts: {
      last_24h: Number(alerts.blown_24h ?? 0) + Number(alerts.near_blow_24h ?? 0),
      blown_accounts_24h: Number(alerts.blown_24h ?? 0),
      near_blow_24h: Number(alerts.near_blow_24h ?? 0),
      source: 'derived',
      note:
        'Telegram alert log is not persisted; this counts blown PA accounts and trades that closed at >=90% of daily loss limit in the last 24h.',
    },
    tomorrow: {
      // Same set of strategies will run tomorrow (no scheduled changes UI exists).
      active_strategies: Number(activeStrategiesRows[0]?.active ?? 0),
      accounts_in_eval: Number(evalAccountsRows[0]?.eval_count ?? 0),
    },
  });
});

// ═══════════════════════════════════════════════════════════════════════════
// PROP FARM TRACKING
// ═══════════════════════════════════════════════════════════════════════════

// GET /api/prop-farm/accounts - List all prop farm accounts
// Excludes ids 1,2 (PA-APEX-257369-08/09): evals passed pre-Ralph, PA failures
// were pre-fix system bugs — not representative of Ralph prop-farming performance.
app.get('/api/prop-farm/accounts', async (c) => {
  const status = c.req.query('status');
  const firm = c.req.query('firm');

  let query;
  if (status && firm) {
    query = sql`
      SELECT pfa.*, w.name as winner_name, sa.name as sim_account_name
      FROM prop_farm_accounts pfa
      LEFT JOIN winners w ON w.id = pfa.winner_id
      LEFT JOIN sim_accounts sa ON sa.id = pfa.sim_account_id
      WHERE pfa.id NOT IN (1, 2) AND pfa.status = ${status} AND pfa.firm = ${firm}
      ORDER BY pfa.created_at DESC
    `;
  } else if (status) {
    query = sql`
      SELECT pfa.*, w.name as winner_name, sa.name as sim_account_name
      FROM prop_farm_accounts pfa
      LEFT JOIN winners w ON w.id = pfa.winner_id
      LEFT JOIN sim_accounts sa ON sa.id = pfa.sim_account_id
      WHERE pfa.id NOT IN (1, 2) AND pfa.status = ${status}
      ORDER BY pfa.created_at DESC
    `;
  } else if (firm) {
    query = sql`
      SELECT pfa.*, w.name as winner_name, sa.name as sim_account_name
      FROM prop_farm_accounts pfa
      LEFT JOIN winners w ON w.id = pfa.winner_id
      LEFT JOIN sim_accounts sa ON sa.id = pfa.sim_account_id
      WHERE pfa.id NOT IN (1, 2) AND pfa.firm = ${firm}
      ORDER BY pfa.created_at DESC
    `;
  } else {
    query = sql`
      SELECT pfa.*, w.name as winner_name, sa.name as sim_account_name
      FROM prop_farm_accounts pfa
      LEFT JOIN winners w ON w.id = pfa.winner_id
      LEFT JOIN sim_accounts sa ON sa.id = pfa.sim_account_id
      WHERE pfa.id NOT IN (1, 2)
      ORDER BY pfa.created_at DESC
    `;
  }

  const accounts = await query;
  return c.json(accounts);
});

// POST /api/prop-farm/accounts - Create new prop farm account
app.post('/api/prop-farm/accounts', async (c) => {
  const body = await c.req.json();
  const {
    firm, account_name, account_size, drawdown_type, winner_id,
    sim_account_id, strategy_type, instrument, status = 'eval',
    eval_cost, activation_cost, eval_start_date, current_balance, notes
  } = body;

  if (!firm || !account_size) {
    return c.json({ error: 'firm and account_size are required' }, 400);
  }

  const result = await sql`
    INSERT INTO prop_farm_accounts (
      firm, account_name, account_size, drawdown_type, winner_id,
      sim_account_id, strategy_type, instrument, status,
      eval_cost, activation_cost, eval_start_date, current_balance, notes
    ) VALUES (
      ${firm}, ${account_name || null}, ${account_size}, ${drawdown_type || null}, ${winner_id || null},
      ${sim_account_id || null}, ${strategy_type || null}, ${instrument || null}, ${status},
      ${eval_cost || null}, ${activation_cost || null}, ${eval_start_date || null}, ${current_balance || null}, ${notes || null}
    )
    RETURNING *
  `;
  return c.json(result[0]);
});

// PUT /api/prop-farm/accounts/:id - Update prop farm account
app.put('/api/prop-farm/accounts/:id', async (c) => {
  const id = parseInt(c.req.param('id'));
  const body = await c.req.json();

  const allowedFields = [
    'firm', 'account_name', 'account_size', 'drawdown_type', 'winner_id',
    'sim_account_id', 'strategy_type', 'instrument', 'status',
    'eval_cost', 'activation_cost', 'eval_start_date', 'eval_pass_date',
    'pa_activation_date', 'first_payout_date', 'blown_date',
    'current_balance', 'total_payouts', 'notes'
  ];

  const updates: Record<string, unknown> = {};
  for (const field of allowedFields) {
    if (field in body) {
      updates[field] = body[field];
    }
  }

  if (Object.keys(updates).length === 0) {
    return c.json({ error: 'No fields to update' }, 400);
  }

  const result = await sql`
    UPDATE prop_farm_accounts
    SET ${sql(updates as Record<string, string | number | boolean | null>, ...Object.keys(updates))},
        updated_at = NOW()
    WHERE id = ${id}
    RETURNING *
  `;

  if (result.length === 0) {
    return c.json({ error: 'Account not found' }, 404);
  }

  return c.json(result[0]);
});

// GET /api/prop-farm/summary - Portfolio summary
// Excludes ids 1,2 (PA-APEX-257369-08/09): evals passed pre-Ralph, PA failures
// were pre-fix system bugs — not representative of Ralph prop-farming performance.
app.get('/api/prop-farm/summary', async (c) => {
  const summary = await sql`
    SELECT
      COALESCE(SUM(COALESCE(eval_cost, 0) + COALESCE(activation_cost, 0)), 0) as total_invested,
      COALESCE(SUM(total_payouts), 0) as total_payouts,
      COUNT(*) as total_accounts,
      COUNT(*) FILTER (WHERE status NOT IN ('blown', 'closed')) as active_accounts,
      COUNT(*) FILTER (WHERE status = 'eval') as eval_accounts,
      COUNT(*) FILTER (WHERE status IN ('pa_active', 'pa_pending')) as pa_accounts,
      COUNT(*) FILTER (WHERE status = 'funded') as funded_accounts,
      COUNT(*) FILTER (WHERE status = 'blown') as blown_accounts
    FROM prop_farm_accounts
    WHERE id NOT IN (1, 2)
  `;

  const firmBreakdown = await sql`
    SELECT
      firm,
      COALESCE(SUM(COALESCE(eval_cost, 0) + COALESCE(activation_cost, 0)), 0) as invested,
      COALESCE(SUM(total_payouts), 0) as payouts,
      COUNT(*) as total_accounts,
      COUNT(*) FILTER (WHERE status NOT IN ('blown', 'closed')) as active_accounts
    FROM prop_farm_accounts
    WHERE id NOT IN (1, 2)
    GROUP BY firm
    ORDER BY firm
  `;

  const row = summary[0];
  const totalInvested = Number(row.total_invested);
  const totalPayouts = Number(row.total_payouts);
  const netPnl = totalPayouts - totalInvested;
  const roi = totalInvested > 0 ? (netPnl / totalInvested) * 100 : 0;

  return c.json({
    total_invested: totalInvested,
    total_payouts: totalPayouts,
    net_pnl: netPnl,
    roi_pct: roi,
    total_accounts: Number(row.total_accounts),
    active_accounts: Number(row.active_accounts),
    eval_accounts: Number(row.eval_accounts),
    pa_accounts: Number(row.pa_accounts),
    funded_accounts: Number(row.funded_accounts),
    blown_accounts: Number(row.blown_accounts),
    firm_breakdown: firmBreakdown.map((f: any) => ({
      firm: f.firm,
      invested: Number(f.invested),
      payouts: Number(f.payouts),
      net_pnl: Number(f.payouts) - Number(f.invested),
      total_accounts: Number(f.total_accounts),
      active_accounts: Number(f.active_accounts),
    })),
  });
});

// GET /api/prop-farm/payouts - List all payouts
app.get('/api/prop-farm/payouts', async (c) => {
  const payouts = await sql`
    SELECT p.*, pfa.account_name, pfa.firm
    FROM prop_farm_payouts p
    JOIN prop_farm_accounts pfa ON pfa.id = p.account_id
    ORDER BY p.payout_date DESC
  `;
  return c.json(payouts);
});

// POST /api/prop-farm/payouts - Record new payout
app.post('/api/prop-farm/payouts', async (c) => {
  const body = await c.req.json();
  const { account_id, amount, payout_date, processing_days, notes } = body;

  if (!account_id || !amount || !payout_date) {
    return c.json({ error: 'account_id, amount, and payout_date are required' }, 400);
  }

  const payout = await sql`
    INSERT INTO prop_farm_payouts (account_id, amount, payout_date, processing_days, notes)
    VALUES (${account_id}, ${amount}, ${payout_date}, ${processing_days || null}, ${notes || null})
    RETURNING *
  `;

  await sql`
    UPDATE prop_farm_accounts
    SET total_payouts = COALESCE(total_payouts, 0) + ${amount},
        updated_at = NOW()
    WHERE id = ${account_id}
  `;

  return c.json(payout[0]);
});

// GET /api/prop-farm/decisions - List weekly decisions
app.get('/api/prop-farm/decisions', async (c) => {
  const decisions = await sql`
    SELECT * FROM prop_farm_decisions
    ORDER BY decision_date DESC
    LIMIT 50
  `;
  return c.json(decisions);
});

// POST /api/prop-farm/decisions - Log new decision
app.post('/api/prop-farm/decisions', async (c) => {
  const body = await c.req.json();
  const { decision_date, accounts_purchased, total_spent, strategies_selected, rationale, portfolio_status } = body;

  if (!decision_date) {
    return c.json({ error: 'decision_date is required' }, 400);
  }

  const result = await sql`
    INSERT INTO prop_farm_decisions (
      decision_date, accounts_purchased, total_spent,
      strategies_selected, rationale, portfolio_status
    ) VALUES (
      ${decision_date}, ${accounts_purchased || 0}, ${total_spent || 0},
      ${JSON.stringify(strategies_selected) || null}, ${rationale || null},
      ${JSON.stringify(portfolio_status) || null}
    )
    RETURNING *
  `;
  return c.json(result[0]);
});

// GET /api/prop-farm/candidates - Candidates sorted by firm-specific scores
app.get('/api/prop-farm/candidates', async (c) => {
  const firm = c.req.query('firm');
  const phase = c.req.query('phase') || 'eval';
  const limit = parseInt(c.req.query('limit') || '50');
  const offset = parseInt(c.req.query('offset') || '0');

  if (firm && firm !== 'apex') {
    // Firm-specific scoring: LEFT JOIN winner_firm_scores so unscored
    // winners stay visible with firm_score_status='pending' instead of
    // silently disappearing.
    const scoreCol = phase === 'pa' ? sql`wfs.pa_score` : sql`wfs.eval_score`;
    const candidates = await sql`
      WITH latest_data AS (
        SELECT MAX(data_end_timestamp) AS latest
        FROM winner_firm_scores
        WHERE firm = ${firm}
          AND error_message IS NULL
      )
      SELECT w.id, w.name, w.strategy_type_id, w.instrument_id,
             w.apex_potential_score, w.apex_pass_rate,
             r.base_timeframe, r.contract_size, r.max_drawdown,
             ${firm} as firm,
             wfs.eval_score as firm_eval_score, wfs.eval_pass_rate as firm_eval_pass_rate,
             wfs.eval_avg_days as firm_eval_avg_days, wfs.pa_score as firm_pa_score,
             wfs.pa_survival_rate as firm_pa_survival_rate, wfs.pa_avg_cycles as firm_pa_avg_cycles,
             wfs.contract_compatible as firm_compatible, wfs.scored_at as firm_scored_at,
             wfs.data_end_timestamp as firm_data_end, wfs.error_message as firm_error,
             CASE
               WHEN wfs.id IS NULL                        THEN 'pending'
               WHEN wfs.error_message IS NOT NULL         THEN 'error'
               WHEN wfs.contract_compatible = false       THEN 'incompatible'
               WHEN (SELECT latest FROM latest_data) IS NOT NULL
                    AND wfs.data_end_timestamp IS NOT NULL
                    AND wfs.data_end_timestamp < (SELECT latest FROM latest_data) - interval '1 day'
                                                          THEN 'stale'
               ELSE 'scored'
             END as firm_score_status
      FROM winners w
      JOIN runs r ON r.id = w.run_id
      LEFT JOIN winner_firm_scores wfs
        ON wfs.winner_id = w.id
       AND wfs.firm = ${firm}
       AND wfs.account_size = 50000
      WHERE w.status IN ('discovered', 'validated')
      ORDER BY ${scoreCol} DESC NULLS LAST, w.apex_potential_score DESC NULLS LAST
      LIMIT ${limit} OFFSET ${offset}
    `;
    return c.json({ candidates, pagination: { total: candidates.length, limit, offset, hasMore: false } });
  }

  // Default Apex scoring (backwards compatible)
  const candidates = await sql`
    SELECT w.id, w.name, w.strategy_type_id, w.instrument_id,
           w.apex_pass_rate, w.apex_potential_score, w.apex_phase,
           w.fresh_score, w.fresh_score_at, w.forward_score, w.recent_score,
           r.base_timeframe, r.contract_size,
           r.net_profit, r.max_drawdown, r.win_rate, r.profit_factor
    FROM winners w
    JOIN runs r ON r.id = w.run_id
    WHERE w.status IN ('discovered', 'validated')
      AND w.apex_pass_rate >= 0.70
      AND w.fresh_score_at >= NOW() - INTERVAL '14 days'
    ORDER BY w.apex_potential_score DESC
    LIMIT ${limit} OFFSET ${offset}
  `;
  return c.json({ candidates, pagination: { total: candidates.length, limit, offset, hasMore: false } });
});

// ═══════════════════════════════════════════════════════════════════════════
// MULTI-FIRM SCORING
// ═══════════════════════════════════════════════════════════════════════════

// GET /api/categories/firm/:firm - Categories aggregated from firm scores
// Apex is special-cased: it is the native discovery target and has zero rows
// in winner_firm_scores. Apex categories are aggregated from winners.apex_*.
app.get('/api/categories/firm/:firm', async (c) => {
  const firm = c.req.param('firm');
  const phase = c.req.query('phase') || 'eval';
  const sort = c.req.query('sort') || 'score';
  const order = c.req.query('order') || 'desc';
  const limit = parseInt(c.req.query('limit') || '25');
  const offset = parseInt(c.req.query('offset') || '0');

  if (firm === 'apex') {
    const winnerMode = phase === 'pa' ? 'pa' : 'eval';
    const apexScoreCol = sql`w.apex_potential_score`;
    const apexPassRateCol = sql`w.apex_pass_rate`;
    const apexDaysCol = sql`w.apex_avg_days`;

    const apexSortExprMap: Record<string, ReturnType<typeof sql>> = {
      'score': sql`MAX(${apexScoreCol})`,
      'pass_rate': sql`AVG(${apexPassRateCol})`,
      'variants': sql`COUNT(*)`,
    };
    const apexSortExpr = apexSortExprMap[sort] || apexSortExprMap['score'];
    const apexSortOrder = order === 'asc' ? sql`ASC` : sql`DESC`;

    try {
      const categories = await sql`
        SELECT
          w.strategy_type_id,
          w.instrument_id,
          r.base_timeframe as timeframe,
          COUNT(*) as variant_count,
          MAX(${apexScoreCol}) as best_score,
          AVG(${apexScoreCol}) as avg_score,
          AVG(${apexPassRateCol}) as avg_pass_rate,
          MAX(${apexPassRateCol}) as best_pass_rate,
          AVG(${apexDaysCol}) as avg_days,
          (ARRAY_AGG(w.name ORDER BY ${apexScoreCol} DESC NULLS LAST))[1] as best_winner_name,
          (ARRAY_AGG(w.id ORDER BY ${apexScoreCol} DESC NULLS LAST))[1]::text as best_winner_id,
          MAX(w.fresh_score_at) as last_scored,
          COUNT(*) as compatible_count
        FROM winners w
        JOIN runs r ON r.id = w.run_id
        WHERE w.winner_mode = ${winnerMode}
          AND w.status IN ('discovered', 'validated')
        GROUP BY w.strategy_type_id, w.instrument_id, r.base_timeframe
        HAVING MAX(${apexScoreCol}) > 0
        ORDER BY ${apexSortExpr} ${apexSortOrder} NULLS LAST
        LIMIT ${limit} OFFSET ${offset}
      `;

      const countResult = await sql`
        SELECT COUNT(*) as count FROM (
          SELECT w.strategy_type_id, w.instrument_id, r.base_timeframe
          FROM winners w
          JOIN runs r ON r.id = w.run_id
          WHERE w.winner_mode = ${winnerMode}
            AND w.status IN ('discovered', 'validated')
          GROUP BY w.strategy_type_id, w.instrument_id, r.base_timeframe
          HAVING MAX(${apexScoreCol}) > 0
        ) sub
      `;

      const total = parseInt(countResult[0].count);

      return c.json({
        categories,
        firm,
        phase,
        pagination: { limit, offset, total, page: Math.floor(offset / limit) + 1, totalPages: Math.ceil(total / limit), hasMore: offset + categories.length < total }
      });
    } catch (error) {
      console.error('Firm categories error (apex):', error);
      return c.json({ categories: [], firm, phase, pagination: { limit, offset, total: 0, page: 1, totalPages: 0, hasMore: false } });
    }
  }

  const scoreCol = phase === 'pa' ? sql`wfs.pa_score` : sql`wfs.eval_score`;
  const passRateCol = phase === 'pa' ? sql`wfs.pa_survival_rate` : sql`wfs.eval_pass_rate`;
  const daysCol = sql`wfs.eval_avg_days`;

  const sortExprMap: Record<string, ReturnType<typeof sql>> = {
    'score': sql`MAX(${scoreCol})`,
    'pass_rate': sql`AVG(${passRateCol})`,
    'variants': sql`COUNT(*)`,
  };
  const sortExpr = sortExprMap[sort] || sortExprMap['score'];
  const sortOrder = order === 'asc' ? sql`ASC` : sql`DESC`;

  try {
    const categories = await sql`
      SELECT
        w.strategy_type_id,
        w.instrument_id,
        r.base_timeframe as timeframe,
        COUNT(*) as variant_count,
        MAX(${scoreCol}) as best_score,
        AVG(${scoreCol}) as avg_score,
        AVG(${passRateCol}) as avg_pass_rate,
        MAX(${passRateCol}) as best_pass_rate,
        AVG(${daysCol}) as avg_days,
        (ARRAY_AGG(w.name ORDER BY ${scoreCol} DESC NULLS LAST))[1] as best_winner_name,
        (ARRAY_AGG(w.id ORDER BY ${scoreCol} DESC NULLS LAST))[1]::text as best_winner_id,
        MAX(wfs.scored_at) as last_scored,
        COUNT(*) FILTER (WHERE wfs.contract_compatible = true) as compatible_count
      FROM winner_firm_scores wfs
      JOIN winners w ON w.id = wfs.winner_id
      JOIN runs r ON r.id = w.run_id
      WHERE wfs.firm = ${firm}
        AND wfs.account_size = 50000
        AND w.status IN ('discovered', 'validated')
      GROUP BY w.strategy_type_id, w.instrument_id, r.base_timeframe
      HAVING MAX(${scoreCol}) > 0
      ORDER BY ${sortExpr} ${sortOrder} NULLS LAST
      LIMIT ${limit} OFFSET ${offset}
    `;

    const countResult = await sql`
      SELECT COUNT(*) as count FROM (
        SELECT w.strategy_type_id, w.instrument_id, r.base_timeframe
        FROM winner_firm_scores wfs
        JOIN winners w ON w.id = wfs.winner_id
        JOIN runs r ON r.id = w.run_id
        WHERE wfs.firm = ${firm}
          AND wfs.account_size = 50000
          AND w.status IN ('discovered', 'validated')
        GROUP BY w.strategy_type_id, w.instrument_id, r.base_timeframe
        HAVING MAX(${scoreCol}) > 0
      ) sub
    `;

    const total = parseInt(countResult[0].count);

    return c.json({
      categories,
      firm,
      phase,
      pagination: { limit, offset, total, page: Math.floor(offset / limit) + 1, totalPages: Math.ceil(total / limit), hasMore: offset + categories.length < total }
    });
  } catch (error) {
    console.error('Firm categories error:', error);
    return c.json({ categories: [], firm, phase, pagination: { limit, offset, total: 0, page: 1, totalPages: 0, hasMore: false } });
  }
});

// GET /api/firm-score/coverage - Coverage stats + last run telemetry
// Used by dashboard header: "Scored X of Y winners (Z%)"
app.get('/api/firm-score/coverage', async (c) => {
  const totalRow = await sql`
    SELECT COUNT(*)::int as total
    FROM winners
    WHERE status != 'archived' AND winner_mode IS NOT NULL
  `;
  const total = totalRow[0]?.total || 0;

  const byFirm = await sql`
    WITH latest_data AS (
      SELECT firm, MAX(data_end_timestamp) AS latest
      FROM winner_firm_scores
      WHERE error_message IS NULL
      GROUP BY firm
    )
    SELECT
      wfs.firm,
      wfs.account_size,
      COUNT(*)::int as scored,
      COUNT(*) FILTER (WHERE wfs.error_message IS NOT NULL)::int as errors,
      COUNT(*) FILTER (WHERE wfs.contract_compatible = false)::int as incompatible,
      COUNT(*) FILTER (
        WHERE ld.latest IS NOT NULL
          AND wfs.data_end_timestamp IS NOT NULL
          AND wfs.data_end_timestamp < ld.latest - interval '1 day'
      )::int as stale,
      MAX(wfs.scored_at) as last_scored
    FROM winner_firm_scores wfs
    LEFT JOIN latest_data ld ON ld.firm = wfs.firm
    GROUP BY wfs.firm, wfs.account_size
    ORDER BY wfs.firm, wfs.account_size
  `;

  const lastRun = await sql`
    SELECT id, started_at, finished_at, scored, errors, skipped,
           time_budget_hit, unscored_remaining, run_mode,
           EXTRACT(EPOCH FROM (finished_at - started_at))/60 as duration_min
    FROM firm_score_runs
    WHERE finished_at IS NOT NULL
    ORDER BY started_at DESC
    LIMIT 1
  `;

  const recentRuns = await sql`
    SELECT started_at, scored, errors, unscored_remaining, run_mode
    FROM firm_score_runs
    WHERE finished_at IS NOT NULL
    ORDER BY started_at DESC
    LIMIT 14
  `;

  return c.json({
    total_active_winners: total,
    by_firm: byFirm.map((r: any) => ({
      firm: r.firm,
      account_size: r.account_size,
      scored: r.scored,
      errors: r.errors,
      incompatible: r.incompatible,
      stale: r.stale,
      pending: Math.max(total - r.scored, 0),
      coverage_pct: total > 0 ? +(r.scored * 100 / total).toFixed(1) : 0,
      last_scored: r.last_scored,
    })),
    last_run: lastRun[0] || null,
    recent_runs: recentRuns,
  });
});

// GET /api/winners/:id/firm-scores - All firm scores for a winner
app.get('/api/winners/:id/firm-scores', async (c) => {
  const id = c.req.param('id');
  const scores = await sql`
    SELECT wfs.*,
           w.apex_potential_score,
           w.apex_pass_rate,
           r.contract_size
    FROM winner_firm_scores wfs
    JOIN winners w ON w.id = wfs.winner_id
    JOIN runs r ON r.id = w.run_id
    WHERE wfs.winner_id = ${id}
    ORDER BY wfs.firm
  `;
  return c.json(scores);
});

// GET /api/winners/:id/best-firm — synthesizes "best firm to deploy this winner on"
// Issue #42: cross-references winner_firm_scores + diversification headroom + cost matrix
// so the operator doesn't have to mentally join three tables before clicking Enable.
//
// Apex baseline comes from the winner row directly (it's the discovery target, not a
// re-simulation). Other firms come from winner_firm_scores. Headroom is computed by
// counting currently-enabled live_strategies whose sim_account is mapped to that firm
// via prop_farm_accounts. A firm with active strategies gets a diversification
// penalty so the recommendation pivots — matches feedback_no_winner_concentration_across_pa.md.
const FIRM_COSTS: Record<string, Record<number, {
  eval: number; activation: number; monthly: number;
  first_payout_cap: number; total_to_funded: number; structure: 'one-time' | 'monthly';
}>> = {
  apex:         { 50000: { eval: 35,    activation: 140, monthly: 85,    first_payout_cap: 2500,  total_to_funded: 175,    structure: 'monthly'  },
                  100000:{ eval: 85,    activation: 220, monthly: 85,    first_payout_cap: 4000,  total_to_funded: 305,    structure: 'monthly'  } },
  tradeify:     { 50000: { eval: 99,    activation: 0,   monthly: 0,     first_payout_cap: 1250,  total_to_funded: 99,     structure: 'one-time' },
                  100000:{ eval: 199,   activation: 0,   monthly: 0,     first_payout_cap: 2500,  total_to_funded: 199,    structure: 'one-time' } },
  bulenox:      { 50000: { eval: 175,   activation: 148, monthly: 175,   first_payout_cap: 1500,  total_to_funded: 323,    structure: 'monthly'  },
                  100000:{ eval: 275,   activation: 248, monthly: 275,   first_payout_cap: 4000,  total_to_funded: 523,    structure: 'monthly'  } },
  mffu:         { 50000: { eval: 77,    activation: 0,   monthly: 77,    first_payout_cap: 5000,  total_to_funded: 77,     structure: 'monthly'  } },
  lucid:        { 50000: { eval: 130,   activation: 0,   monthly: 0,     first_payout_cap: 2000,  total_to_funded: 130,    structure: 'one-time' },
                  100000:{ eval: 225,   activation: 0,   monthly: 0,     first_payout_cap: 2500,  total_to_funded: 225,    structure: 'one-time' } },
  blusky:       { 50000: { eval: 80,    activation: 0,   monthly: 80,    first_payout_cap: 400,   total_to_funded: 80,     structure: 'monthly'  },
                  100000:{ eval: 160,   activation: 0,   monthly: 160,   first_payout_cap: 800,   total_to_funded: 160,    structure: 'monthly'  } },
  goat:         { 50000: { eval: 59,    activation: 0,   monthly: 0,     first_payout_cap: 10000, total_to_funded: 59,     structure: 'one-time' },
                  100000:{ eval: 119,   activation: 0,   monthly: 0,     first_payout_cap: 10000, total_to_funded: 119,    structure: 'one-time' } },
  tradeday:     { 50000: { eval: 122.5, activation: 0,   monthly: 122.5, first_payout_cap: 50000, total_to_funded: 122.5,  structure: 'monthly'  },
                  100000:{ eval: 175,   activation: 0,   monthly: 175,   first_payout_cap: 50000, total_to_funded: 175,    structure: 'monthly'  } },
  blueguardian: { 50000: { eval: 55,    activation: 30,  monthly: 0,     first_payout_cap: 15000, total_to_funded: 85,     structure: 'one-time' },
                  100000:{ eval: 85,    activation: 30,  monthly: 0,     first_payout_cap: 15000, total_to_funded: 115,    structure: 'one-time' } },
};

const FIRM_LABELS: Record<string, string> = {
  apex: 'Apex', tradeify: 'Tradeify', bulenox: 'Bulenox', mffu: 'MFFU',
  lucid: 'Lucid', blusky: 'BluSky', goat: 'Goat Funded Futures',
  tradeday: 'Trade Day', blueguardian: 'Blue Guardian',
};

// Why-this-firm reasoning — derived from engine/src/core/firm_configs.py FirmConfig fields.
// Pulled out as a function so the test suite can pin it without spinning up the API.
function buildFirmReasons(
  firm: string,
  pass: number | null,
  paSurv: number | null,
  hasConsistency: boolean,
): string[] {
  const reasons: string[] = [];
  switch (firm) {
    case 'apex':
      reasons.push('Native discovery target — original signal, not re-simulated');
      reasons.push('100% split on first $25K then 90/10 (best first-tier among standard firms)');
      reasons.push('Trailing intraday drawdown (strictest); scaling unlocks at start + DD + $100');
      break;
    case 'tradeify':
      if (hasConsistency) reasons.push('Passes Tradeify 40% eval consistency rule');
      reasons.push('$99 one-time eval, $0 activation, EOD drawdown (no time pressure)');
      reasons.push('Cannot run mini AND micro of same instrument simultaneously');
      break;
    case 'mffu':
      reasons.push('No PA consistency rule — simplest funded rules in the set');
      reasons.push('$77/mo eval, $0 activation, 80/20 split from $1');
      reasons.push('Requires Tradovate live-data agreement (one-time signup)');
      break;
    case 'bulenox':
      if (paSurv != null && paSurv >= 0.4) {
        reasons.push('Survives Bulenox 40% PA consistency rule (stricter than Apex 50%)');
      }
      reasons.push('11-account limit allows portfolio-style diversification');
      reasons.push('Rithmic-only — diversifies broker risk away from Tradovate');
      break;
    case 'lucid':
      reasons.push('NO daily loss limit (LucidFlex USP)');
      reasons.push('90/10 split from dollar one, $0 activation fee');
      reasons.push('5 funded accounts cap, ~15 min payout processing');
      break;
    case 'blusky':
      reasons.push('Eval → BluLive → real brokerage at 90/10 from $1');
      reasons.push('Daily payouts available, automated trading explicitly allowed');
      break;
    case 'goat':
      reasons.push('100% split on first $10K, $18M+ paid out historically');
      reasons.push('Twice-monthly payout windows (5–8th, 20–23rd)');
      reasons.push('30% PA consistency (stricter than most)');
      break;
    case 'tradeday':
      reasons.push('Day-1 funded payout eligibility, EOD drawdown freezes at start');
      reasons.push('100% split on first $50K — exceptional first-tier');
      reasons.push('CrossTrade bridge requires written approval from support');
      break;
    case 'blueguardian':
      reasons.push('100% split on first $15K — best mid-tier ratio');
      reasons.push('TradeDay LLC infrastructure, $2,500 trailing DD (tighter)');
      reasons.push('Tradovate-only platform (no NinjaTrader)');
      break;
  }
  if (pass != null) {
    reasons.unshift(`Eval pass rate: ${(pass * 100).toFixed(0)}% on this winner`);
  }
  return reasons;
}

app.get('/api/winners/:id/best-firm', async (c) => {
  const id = c.req.param('id');
  if (!/^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/.test(id)) {
    return c.json({ error: 'winner id must be a uuid' }, 400);
  }

  const winnerRows = await sql`
    SELECT w.id, w.name, w.strategy_type_id, w.instrument_id,
           w.apex_potential_score, w.apex_pass_rate,
           w.phase1_score, w.phase2_score, w.phase3_score,
           r.apex_phase1_avg_days,
           r.contract_size
    FROM winners w
    JOIN runs r ON r.id = w.run_id
    WHERE w.id = ${id}
  `;
  if (winnerRows.length === 0) {
    return c.json({ error: 'Winner not found' }, 404);
  }
  const winner = winnerRows[0];

  // Pull every firm score for this winner, prefer 50K (default deployment size).
  const firmScoreRows = await sql`
    SELECT firm, account_size, eval_score, eval_pass_rate, eval_avg_days,
           pa_score, pa_survival_rate, pa_avg_cycles, pa_avg_extracted,
           contract_compatible, error_message
    FROM winner_firm_scores
    WHERE winner_id = ${id}
    ORDER BY firm, account_size
  `;

  // Headroom: how many strategies this winner's potential firm already runs.
  const headroomRows = await sql`
    SELECT pfa.firm,
           COUNT(*) FILTER (WHERE ls.is_enabled = TRUE) AS enabled_count,
           COUNT(*) FILTER (WHERE pfa.status NOT IN ('blown', 'closed')) AS open_account_count
    FROM prop_farm_accounts pfa
    LEFT JOIN sim_accounts sa ON sa.id = pfa.sim_account_id
    LEFT JOIN live_strategies ls ON ls.sim_account_id = sa.id
    GROUP BY pfa.firm
  `;
  const headroom: Record<string, { enabled: number; openAccounts: number }> = {};
  for (const r of headroomRows as any[]) {
    headroom[r.firm] = {
      enabled: parseInt(r.enabled_count ?? 0, 10) || 0,
      openAccounts: parseInt(r.open_account_count ?? 0, 10) || 0,
    };
  }

  // Account suggestions: prefer non-blown, non-closed prop-farm accounts per firm.
  const accountRows = await sql`
    SELECT sa.id AS sim_account_id, sa.name AS sim_account_name,
           pfa.firm, pfa.account_name, pfa.status, pfa.account_size
    FROM sim_accounts sa
    JOIN prop_farm_accounts pfa ON pfa.sim_account_id = sa.id
    WHERE sa.is_active = TRUE
    ORDER BY pfa.firm, pfa.id
  `;
  const accountsByFirm: Record<string, Array<{
    sim_account_id: number; sim_account_name: string;
    account_name: string; status: string; account_size: number;
  }>> = {};
  for (const a of accountRows as any[]) {
    if (a.status === 'blown' || a.status === 'closed') continue;
    if (!accountsByFirm[a.firm]) accountsByFirm[a.firm] = [];
    accountsByFirm[a.firm].push({
      sim_account_id: a.sim_account_id,
      sim_account_name: a.sim_account_name,
      account_name: a.account_name,
      status: a.status,
      account_size: a.account_size,
    });
  }

  // Build the candidate list.
  type Candidate = {
    firm: string;
    firm_label: string;
    account_size: number;
    score: number;            // composite used for ranking
    eval_pass_rate: number | null;
    eval_avg_days: number | null;
    pa_survival_rate: number | null;
    pa_avg_cycles: number | null;
    compatible: boolean;
    cost: typeof FIRM_COSTS[string][number] | null;
    headroom_enabled: number;
    open_account_count: number;
    available_accounts: Array<{
      sim_account_id: number; sim_account_name: string;
      account_name: string; status: string;
    }>;
    reasons: string[];
    ranking_score: number;    // score with diversification penalty applied
    blocked_reason: string | null;
  };

  const candidates: Candidate[] = [];

  // Apex baseline candidate — synthesized from the winner row.
  const apexSize = 50000;
  const apexCost = FIRM_COSTS.apex[apexSize];
  const apexHead = headroom.apex ?? { enabled: 0, openAccounts: 0 };
  const apexEvalPass = winner.phase1_score != null ? Number(winner.phase1_score) / 100 : null;
  const apexPaSurv = winner.phase2_score != null ? Number(winner.phase2_score) / 100 : null;
  const apexScore = winner.apex_potential_score != null ? Number(winner.apex_potential_score) : 0;
  candidates.push({
    firm: 'apex',
    firm_label: FIRM_LABELS.apex,
    account_size: apexSize,
    score: apexScore,
    eval_pass_rate: apexEvalPass,
    eval_avg_days: winner.apex_phase1_avg_days != null ? Number(winner.apex_phase1_avg_days) : null,
    pa_survival_rate: apexPaSurv,
    pa_avg_cycles: winner.phase3_score != null ? Number(winner.phase3_score) / 10 : null,
    compatible: true,
    cost: apexCost,
    headroom_enabled: apexHead.enabled,
    open_account_count: apexHead.openAccounts,
    available_accounts: accountsByFirm.apex ?? [],
    reasons: buildFirmReasons('apex', apexEvalPass, apexPaSurv, false),
    ranking_score: 0,           // filled below
    blocked_reason: null,       // filled below
  });

  // One row per (firm, account_size) from winner_firm_scores. Keep 50K when both exist
  // (most deployments), but include 100K as alternates.
  const seenFirmSize = new Set<string>();
  for (const r of firmScoreRows as any[]) {
    const firm = r.firm;
    const size: number = parseInt(r.account_size, 10);
    const key = `${firm}:${size}`;
    if (seenFirmSize.has(key)) continue;
    seenFirmSize.add(key);

    const cost = FIRM_COSTS[firm]?.[size] ?? null;
    const evalPass = r.eval_pass_rate != null ? Number(r.eval_pass_rate) : null;
    const paSurv = r.pa_survival_rate != null ? Number(r.pa_survival_rate) : null;
    const evalScore = r.eval_score != null ? Number(r.eval_score) : 0;
    const compatible = r.contract_compatible !== false;
    const head = headroom[firm] ?? { enabled: 0, openAccounts: 0 };

    // Tradeify/Lucid eval consistency thresholds — already baked into eval_pass_rate
    // (firm_configs.py applies the post-check) so a non-zero pass rate means rule passed.
    const hasConsistency = (firm === 'tradeify' || firm === 'lucid' || firm === 'mffu')
      && evalPass != null && evalPass > 0;

    candidates.push({
      firm,
      firm_label: FIRM_LABELS[firm] ?? firm,
      account_size: size,
      score: evalScore,
      eval_pass_rate: evalPass,
      eval_avg_days: r.eval_avg_days != null ? Number(r.eval_avg_days) : null,
      pa_survival_rate: paSurv,
      pa_avg_cycles: r.pa_avg_cycles != null ? Number(r.pa_avg_cycles) : null,
      compatible,
      cost,
      headroom_enabled: head.enabled,
      open_account_count: head.openAccounts,
      available_accounts: accountsByFirm[firm] ?? [],
      reasons: buildFirmReasons(firm, evalPass, paSurv, hasConsistency),
      ranking_score: 0,
      blocked_reason: r.error_message ?? null,
    });
  }

  // Apply diversification penalty + compatibility filter.
  // Penalty: each existing enabled strategy on that firm reduces ranking_score by 10%,
  // floored at 50% of base. This pivots the recommendation away from already-loaded firms
  // without erasing genuinely-better matches.
  for (const cand of candidates) {
    const penalty = Math.max(0.5, 1 - 0.1 * cand.headroom_enabled);
    cand.ranking_score = cand.score * penalty;
    if (!cand.compatible) {
      cand.blocked_reason = cand.blocked_reason ?? 'Contract size or instrument incompatible with firm limits';
      cand.ranking_score = 0;
    }
    if (cand.score === 0 && cand.firm !== 'apex') {
      // Unscored or zero-score firm — exclude from ranking but keep in payload.
      cand.blocked_reason = cand.blocked_reason ?? 'Not yet scored against this firm';
    }
  }

  // Rank: highest ranking_score wins. Ties broken by lower total_to_funded.
  const ranked = [...candidates].sort((a, b) => {
    if (b.ranking_score !== a.ranking_score) return b.ranking_score - a.ranking_score;
    const aCost = a.cost?.total_to_funded ?? Infinity;
    const bCost = b.cost?.total_to_funded ?? Infinity;
    return aCost - bCost;
  });

  // Track raw-score leader (pre-penalty) so we can explain "we pivoted because…"
  // when the diversification penalty rerouted the recommendation.
  const rawLeader = [...candidates]
    .filter((c) => c.compatible && c.score > 0)
    .sort((a, b) => b.score - a.score)[0];

  const top = ranked.find((c) => c.ranking_score > 0 && c.compatible) ?? ranked[0];

  // Recommendation account: prefer an open prop-farm account on that firm; if none,
  // signal that one needs to be purchased.
  const recommendedAccount = top.available_accounts.find(
    (a) => a.status === 'eval' || a.status === 'pa_pending' || a.status === 'pa_active' || a.status === 'eval_passed',
  ) ?? top.available_accounts[0] ?? null;

  return c.json({
    winner: {
      id: winner.id,
      name: winner.name,
      strategy_type: winner.strategy_type_id,
      instrument: winner.instrument_id,
      contract_size: winner.contract_size != null ? Number(winner.contract_size) : null,
    },
    recommendation: {
      firm: top.firm,
      firm_label: top.firm_label,
      account_size: top.account_size,
      score: top.score,
      ranking_score: top.ranking_score,
      eval_pass_rate: top.eval_pass_rate,
      eval_avg_days: top.eval_avg_days,
      pa_survival_rate: top.pa_survival_rate,
      pa_avg_cycles: top.pa_avg_cycles,
      cost: top.cost,
      reasons: top.reasons,
      diversification: {
        enabled_count: top.headroom_enabled,
        open_account_count: top.open_account_count,
        recommended_account: recommendedAccount,
        all_available_accounts: top.available_accounts,
        pivot_reason: (() => {
          // Only call it a pivot when the diversification penalty actually moved the
          // recommendation off the raw-score leader. Cost tie-breaks aren't pivots.
          if (
            rawLeader && rawLeader.firm !== top.firm &&
            rawLeader.headroom_enabled > 0 &&
            rawLeader.score > top.score
          ) {
            return `Highest raw score was ${rawLeader.firm_label} (${rawLeader.score.toFixed(0)}) but it already runs ${rawLeader.headroom_enabled} live ${rawLeader.headroom_enabled === 1 ? 'strategy' : 'strategies'} — diversifying to ${top.firm_label} (raw ${top.score.toFixed(0)}) avoids correlated blowout risk.`;
          }
          if (top.headroom_enabled > 0) {
            return `Already running ${top.headroom_enabled} live ${top.headroom_enabled === 1 ? 'strategy' : 'strategies'} on ${top.firm_label} — still ranks first after penalty, but consider a less-loaded firm.`;
          }
          return null;
        })(),
      },
      blocked_reason: top.blocked_reason,
    },
    ranking: ranked.map((c) => ({
      firm: c.firm,
      firm_label: c.firm_label,
      account_size: c.account_size,
      score: c.score,
      ranking_score: c.ranking_score,
      eval_pass_rate: c.eval_pass_rate,
      eval_avg_days: c.eval_avg_days,
      pa_survival_rate: c.pa_survival_rate,
      compatible: c.compatible,
      headroom_enabled: c.headroom_enabled,
      open_account_count: c.open_account_count,
      cost: c.cost,
      blocked_reason: c.blocked_reason,
    })),
  });
});

// ═══════════════════════════════════════════════════════════════════════════
// NOTIFICATIONS — Issue #43
// ═══════════════════════════════════════════════════════════════════════════
// Web-push subscription endpoint. Stub for now: validates the payload shape
// (Push API spec) and persists to push_subscriptions if the table exists, else
// 503. Real fan-out (sending payloads via web-push) is a follow-up — Telegram
// already covers the critical path via scripts/notification_dispatcher.py.

interface PushKeys {
  p256dh: string;
  auth: string;
}
interface PushSubscriptionPayload {
  endpoint: string;
  keys: PushKeys;
  expirationTime?: number | null;
}

function isValidPushSubscription(value: unknown): value is PushSubscriptionPayload {
  if (!value || typeof value !== 'object') return false;
  const v = value as Record<string, unknown>;
  if (typeof v.endpoint !== 'string' || !v.endpoint.startsWith('https://')) return false;
  const keys = v.keys as Record<string, unknown> | undefined;
  if (!keys || typeof keys !== 'object') return false;
  if (typeof keys.p256dh !== 'string' || typeof keys.auth !== 'string') return false;
  return true;
}

app.post('/api/notifications/subscribe', async (c) => {
  let body: unknown;
  try {
    body = await c.req.json();
  } catch {
    return c.json({ error: 'invalid-json' }, 400);
  }

  if (!isValidPushSubscription(body)) {
    return c.json(
      { error: 'invalid-subscription', detail: 'expected { endpoint, keys: { p256dh, auth } }' },
      400,
    );
  }

  const sub = body as PushSubscriptionPayload;
  try {
    // Best-effort persistence. If the table doesn't exist yet we don't fail
    // the subscribe — Telegram remains the primary delivery channel.
    await sql`
      CREATE TABLE IF NOT EXISTS push_subscriptions (
        endpoint TEXT PRIMARY KEY,
        p256dh TEXT NOT NULL,
        auth TEXT NOT NULL,
        expiration_time BIGINT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
      )
    `;
    await sql`
      INSERT INTO push_subscriptions (endpoint, p256dh, auth, expiration_time)
      VALUES (${sub.endpoint}, ${sub.keys.p256dh}, ${sub.keys.auth}, ${sub.expirationTime ?? null})
      ON CONFLICT (endpoint) DO UPDATE
        SET p256dh = EXCLUDED.p256dh,
            auth = EXCLUDED.auth,
            expiration_time = EXCLUDED.expiration_time,
            updated_at = NOW()
    `;
    return c.json({ ok: true, status: 'subscribed' });
  } catch (err) {
    console.error('[notifications/subscribe] persistence failed:', err);
    // Caller still gets a 202 — subscription was accepted at the wire, just
    // not stored. Avoids a hard failure for an opt-in feature.
    return c.json({ ok: true, status: 'accepted-not-persisted' }, 202);
  }
});

app.delete('/api/notifications/subscribe', async (c) => {
  let body: unknown;
  try {
    body = await c.req.json();
  } catch {
    return c.json({ error: 'invalid-json' }, 400);
  }
  const endpoint = (body as { endpoint?: unknown })?.endpoint;
  if (typeof endpoint !== 'string' || !endpoint.startsWith('https://')) {
    return c.json({ error: 'invalid-endpoint' }, 400);
  }
  try {
    await sql`DELETE FROM push_subscriptions WHERE endpoint = ${endpoint}`;
    return c.json({ ok: true });
  } catch (err) {
    console.error('[notifications/subscribe DELETE] failed:', err);
    return c.json({ ok: true, status: 'no-op' });
  }
});

// ═══════════════════════════════════════════════════════════════════════════
// HEALTH PAGE (issue #39)
// ═══════════════════════════════════════════════════════════════════════════
// API runs on dora as ralph-api.service (Bun under user@1000), so we can
// probe systemd directly via Bun.spawn. ralph-engine/api/dashboard are
// user-level services in the same session; ralph-live is system-level
// (read-only `systemctl show` works without sudo).
//
// IBKR data freshness: there's no `bars` DB table — the engine consumes
// parquet files at engine/data/nt_exports/cache/{SYM}_stitched.parquet,
// so file mtime is the truth. Verified live on dora 2026-04-27.
//
// Pre/Post-MarketCheck skills are operator-invoked (Claude skills, no DB
// artifact). We surface what we can: the post_market_audit.py script's
// mtime as a "last invoked" hint, and a UI prompt to run the skill.

const ENGINE_DIR = process.env.RALPH_ENGINE_DIR ?? '/home/administrator/live/ralph-trades-v3/engine';
const REPO_DIR = process.env.RALPH_REPO_DIR ?? '/home/administrator/live/ralph-trades-v3';

async function probeService(name: string, scope: 'user' | 'system'): Promise<{
  name: string;
  scope: string;
  active_state: string;
  sub_state: string;
  active_enter_ts: string | null;
  uptime_seconds: number | null;
  main_pid: number;
  error: string | null;
}> {
  // `systemctl show` is read-only and works without sudo for system services.
  const args = scope === 'user'
    ? ['--user', 'show', name, '--property=ActiveState,SubState,ActiveEnterTimestamp,MainPID']
    : ['show', name, '--property=ActiveState,SubState,ActiveEnterTimestamp,MainPID'];
  try {
    const proc = Bun.spawn(['systemctl', ...args], {
      stdout: 'pipe',
      stderr: 'pipe',
      env: { ...process.env, XDG_RUNTIME_DIR: process.env.XDG_RUNTIME_DIR ?? '/run/user/1000' },
    });
    // 2s timeout — systemctl show should be sub-second
    const timeout = setTimeout(() => proc.kill(), 2000);
    const output = await new Response(proc.stdout).text();
    clearTimeout(timeout);
    await proc.exited;

    const props: Record<string, string> = {};
    for (const line of output.split('\n')) {
      const eq = line.indexOf('=');
      if (eq > 0) props[line.slice(0, eq)] = line.slice(eq + 1);
    }
    const enterStr = props.ActiveEnterTimestamp || '';
    let enterTs: string | null = null;
    let uptime: number | null = null;
    if (enterStr && enterStr !== 'n/a') {
      const parsed = new Date(enterStr);
      if (!isNaN(parsed.getTime())) {
        enterTs = parsed.toISOString();
        uptime = Math.max(0, Math.floor((Date.now() - parsed.getTime()) / 1000));
      }
    }
    return {
      name,
      scope,
      active_state: props.ActiveState || 'unknown',
      sub_state: props.SubState || 'unknown',
      active_enter_ts: enterTs,
      uptime_seconds: uptime,
      main_pid: parseInt(props.MainPID || '0', 10),
      error: null,
    };
  } catch (e) {
    return {
      name,
      scope,
      active_state: 'unknown',
      sub_state: 'probe_failed',
      active_enter_ts: null,
      uptime_seconds: null,
      main_pid: 0,
      error: String(e),
    };
  }
}

app.get('/api/health/services', async (c) => {
  const services = await Promise.all([
    probeService('ralph-engine', 'user'),
    probeService('ralph-api', 'user'),
    probeService('ralph-dashboard', 'user'),
    probeService('ralph-live', 'system'),
  ]);
  return c.json({ services, checked_at: new Date().toISOString() });
});

app.get('/api/health/checks', async (c) => {
  // No formal artifact mechanism for pre/post-market checks (skills run interactively).
  // Best signal: mtime of post_market_audit.py output if a known artifact path exists.
  // We also surface live-trading-check.sh activity via the executor log mtime.
  const probes: Array<{ name: string; path: string; last_run: string | null; age_hours: number | null; note: string }> = [];

  const audits: Array<{ name: string; path: string; note: string }> = [
    {
      name: 'post_market_audit (script)',
      path: `${REPO_DIR}/scripts/post_market_audit.py`,
      note: 'Source script mtime — invoke via /post-market-check skill to run audit.',
    },
    {
      name: 'live_executor_log',
      path: `${ENGINE_DIR}/live-executor.log`,
      note: 'Executor log file mtime — heartbeat proxy if executor active.',
    },
    {
      name: 'ibkr_backfill_log',
      path: `${ENGINE_DIR}/ibkr_backfill.log`,
      note: 'Sunday IBKR backfill cron output (rolls weekly).',
    },
  ];

  for (const a of audits) {
    try {
      const file = Bun.file(a.path);
      const exists = await file.exists();
      if (!exists) {
        probes.push({ name: a.name, path: a.path, last_run: null, age_hours: null, note: `${a.note} (file not found)` });
        continue;
      }
      const mtime = file.lastModified;
      const ageH = mtime > 0 ? (Date.now() - mtime) / 3_600_000 : null;
      probes.push({
        name: a.name,
        path: a.path,
        last_run: mtime > 0 ? new Date(mtime).toISOString() : null,
        age_hours: ageH !== null ? +ageH.toFixed(2) : null,
        note: a.note,
      });
    } catch (e) {
      probes.push({ name: a.name, path: a.path, last_run: null, age_hours: null, note: `error: ${String(e)}` });
    }
  }

  return c.json({
    probes,
    checked_at: new Date().toISOString(),
    notice: 'Pre/Post-MarketCheck skills are operator-invoked (Claude Code). No structured artifact yet — see issue #39.',
  });
});

app.get('/api/health/ibkr-freshness', async (c) => {
  const STALE_HOURS = 240; // 10 days
  const cacheDir = `${ENGINE_DIR}/data/nt_exports/cache`;

  // Live-traded instruments only (strip .v.0 suffix to match parquet basename)
  let liveInstruments: string[] = [];
  try {
    const rows = await sql`
      SELECT DISTINCT split_part(w.instrument_id, '.', 1) AS sym
      FROM live_strategies ls
      JOIN winners w ON ls.winner_id = w.id
      WHERE ls.is_enabled = true
    `;
    liveInstruments = rows.map((r: any) => r.sym).filter(Boolean);
  } catch (e) {
    return c.json({ instruments: [], error: `db: ${String(e)}` }, 200);
  }

  // Also surface MAX(backtest_end) per instrument as a DB cross-check
  let dbFreshness: Record<string, string> = {};
  try {
    const rows = await sql`
      SELECT split_part(instrument_id, '.', 1) AS sym,
             MAX(backtest_end)::text AS latest_bt
      FROM runs
      WHERE run_timestamp > NOW() - INTERVAL '7 days'
        AND instrument_id IS NOT NULL
      GROUP BY split_part(instrument_id, '.', 1)
    `;
    for (const r of rows as any[]) dbFreshness[r.sym] = r.latest_bt;
  } catch {
    // non-fatal
  }

  const instruments: Array<{
    instrument: string;
    parquet_path: string;
    parquet_exists: boolean;
    parquet_mtime: string | null;
    age_hours: number | null;
    is_stale: boolean;
    db_latest_backtest_end: string | null;
  }> = [];

  for (const sym of liveInstruments) {
    const path = `${cacheDir}/${sym}_stitched.parquet`;
    try {
      const file = Bun.file(path);
      const exists = await file.exists();
      if (!exists) {
        instruments.push({
          instrument: sym,
          parquet_path: path,
          parquet_exists: false,
          parquet_mtime: null,
          age_hours: null,
          is_stale: true,
          db_latest_backtest_end: dbFreshness[sym] || null,
        });
        continue;
      }
      const mtime = file.lastModified;
      const ageH = mtime > 0 ? (Date.now() - mtime) / 3_600_000 : null;
      instruments.push({
        instrument: sym,
        parquet_path: path,
        parquet_exists: true,
        parquet_mtime: mtime > 0 ? new Date(mtime).toISOString() : null,
        age_hours: ageH !== null ? +ageH.toFixed(2) : null,
        is_stale: ageH !== null ? ageH > STALE_HOURS : true,
        db_latest_backtest_end: dbFreshness[sym] || null,
      });
    } catch (e) {
      instruments.push({
        instrument: sym,
        parquet_path: path,
        parquet_exists: false,
        parquet_mtime: null,
        age_hours: null,
        is_stale: true,
        db_latest_backtest_end: dbFreshness[sym] || null,
      });
    }
  }

  // Sort: stale first, then by age
  instruments.sort((a, b) => {
    if (a.is_stale !== b.is_stale) return a.is_stale ? -1 : 1;
    return (b.age_hours ?? 0) - (a.age_hours ?? 0);
  });

  return c.json({
    instruments,
    stale_threshold_hours: STALE_HOURS,
    checked_at: new Date().toISOString(),
  });
});

app.get('/api/health/rejections', async (c) => {
  // CrossTrade-side rejections + any other Rejected status. Last 30 in last 7 days.
  try {
    const rows = await sql`
      SELECT lo.id,
             lo.created_at,
             lo.action,
             lo.contract_symbol,
             lo.quantity,
             lo.status,
             lo.error_message,
             lo.signal_reason,
             ls.id AS live_strategy_id,
             st.name AS strategy_name,
             w.instrument_id,
             sa.name AS account_name
      FROM live_orders lo
      LEFT JOIN live_strategies ls ON ls.id = lo.live_strategy_id
      LEFT JOIN winners w ON w.id = ls.winner_id
      LEFT JOIN strategy_types st ON st.id = w.strategy_type_id
      LEFT JOIN sim_accounts sa ON sa.id = ls.sim_account_id
      WHERE lo.status = 'Rejected'
        AND lo.created_at > NOW() - INTERVAL '7 days'
      ORDER BY lo.created_at DESC
      LIMIT 30
    `;

    const counts = await sql`
      SELECT COUNT(*)::int AS rejections_24h
      FROM live_orders
      WHERE status = 'Rejected'
        AND created_at > NOW() - INTERVAL '24 hours'
    `;

    return c.json({
      rejections: rows,
      rejections_24h: counts[0]?.rejections_24h ?? 0,
      checked_at: new Date().toISOString(),
    });
  } catch (e) {
    return c.json({ rejections: [], rejections_24h: 0, error: String(e) }, 200);
  }
});

app.get('/api/health/throughput', async (c) => {
  try {
    const byMode = await sql`
      SELECT COALESCE(optimization_mode, 'unknown') AS mode,
             COUNT(*)::int AS runs_24h
      FROM runs
      WHERE run_timestamp > NOW() - INTERVAL '24 hours'
      GROUP BY optimization_mode
    `;
    const last1h = await sql`
      SELECT COUNT(*)::int AS runs_1h
      FROM runs
      WHERE run_timestamp > NOW() - INTERVAL '1 hour'
    `;
    const refinementQueue = await sql`
      SELECT COUNT(*) FILTER (WHERE refinement_status = 'pending')::int AS pending,
             COUNT(*) FILTER (WHERE refinement_status = 'in_progress')::int AS in_progress
      FROM winners
    `.catch(() => [{ pending: 0, in_progress: 0 }]);

    const evalCount = (byMode as any[]).find((r) => r.mode === 'eval')?.runs_24h ?? 0;
    const paCount = (byMode as any[]).find((r) => r.mode === 'pa')?.runs_24h ?? 0;
    const otherCount = (byMode as any[])
      .filter((r) => r.mode !== 'eval' && r.mode !== 'pa')
      .reduce((s, r) => s + (r.runs_24h ?? 0), 0);

    return c.json({
      runs_24h: {
        eval: evalCount,
        pa: paCount,
        other: otherCount,
        total: evalCount + paCount + otherCount,
      },
      runs_1h: last1h[0]?.runs_1h ?? 0,
      refinement_queue: refinementQueue[0] ?? { pending: 0, in_progress: 0 },
      checked_at: new Date().toISOString(),
    });
  } catch (e) {
    return c.json({
      runs_24h: { eval: 0, pa: 0, other: 0, total: 0 },
      runs_1h: 0,
      refinement_queue: { pending: 0, in_progress: 0 },
      error: String(e),
    }, 200);
  }
});

// ═══════════════════════════════════════════════════════════════════════════
// RISK / CONCENTRATION (issue #38)
// ═══════════════════════════════════════════════════════════════════════════
//
// Surfaces cross-strategy correlation, instrument & strategy-type concentration,
// and average intraday exposure. Driver: 2026-04-23 Alpha Monk blowout — second
// donchian-CL Apex blowout in 8 days — was a correlated deploy that this view
// would have caught before the second eval started. See memory:
// feedback_no_winner_concentration_across_pa.md.

// GET /api/risk/correlation
// Pairwise Pearson correlation of daily realized P&L over the last 30 days.
// Includes any strategy that had at least one closed position in the window
// (not just currently-enabled ones) so blown / disabled strategies still show
// up in the matrix and explain past correlated outcomes.
app.get('/api/risk/correlation', async (c) => {
  // Pre-filter to strategies that are currently enabled OR had ≥3 closed
  // positions in the window. Drops one-shot test strategies (1–2 trades) from
  // the matrix, which would otherwise add zero signal but inflate the grid
  // from ~15 to 50+ rows. Keeps recently-blown strategies (e.g. Alpha Monk
  // with 24 trades) visible so the matrix explains correlated outcomes.
  const rows = await sql`
    WITH eligible AS (
      SELECT ls.id
      FROM live_strategies ls
      WHERE ls.is_enabled = TRUE
         OR (
           SELECT COUNT(*) FROM live_positions lp
           WHERE lp.live_strategy_id = ls.id
             AND lp.closed_at > NOW() - INTERVAL '30 days'
             AND lp.realized_pnl IS NOT NULL
         ) >= 3
    )
    SELECT
      ls.id AS strategy_id,
      COALESCE(w.name, 'Winner ' || substr(w.id::text, 1, 8)) AS winner_name,
      w.strategy_type_id,
      w.instrument_id,
      sa.name AS account_name,
      ls.is_enabled,
      DATE(lp.closed_at) AS day,
      SUM(lp.realized_pnl)::float AS daily_pnl,
      COUNT(*)::int AS trade_count
    FROM live_positions lp
    JOIN live_strategies ls ON ls.id = lp.live_strategy_id
    JOIN winners w ON w.id = ls.winner_id
    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
    WHERE lp.closed_at IS NOT NULL
      AND lp.closed_at > NOW() - INTERVAL '30 days'
      AND lp.realized_pnl IS NOT NULL
      AND ls.id IN (SELECT id FROM eligible)
    GROUP BY ls.id, w.id, w.name, w.strategy_type_id, w.instrument_id, sa.name, ls.is_enabled, DATE(lp.closed_at)
    ORDER BY ls.id, day
  `;

  // Build per-strategy daily P&L series keyed by ISO day, plus the union of days.
  const seriesByStrategy = new Map<number, {
    id: number;
    winner_name: string;
    strategy_type: string;
    instrument: string;
    account: string;
    is_enabled: boolean;
    daily: Map<string, number>;
    trade_count: number;
  }>();
  const allDays = new Set<string>();

  for (const r of rows as any[]) {
    const id = Number(r.strategy_id);
    const day = (r.day as Date).toISOString().slice(0, 10);
    allDays.add(day);
    let s = seriesByStrategy.get(id);
    if (!s) {
      s = {
        id,
        winner_name: r.winner_name,
        strategy_type: r.strategy_type_id,
        instrument: r.instrument_id,
        account: r.account_name,
        is_enabled: r.is_enabled,
        daily: new Map(),
        trade_count: 0,
      };
      seriesByStrategy.set(id, s);
    }
    s.daily.set(day, Number(r.daily_pnl));
    s.trade_count += Number(r.trade_count);
  }

  const days = Array.from(allDays).sort();
  const strategies = Array.from(seriesByStrategy.values()).sort((a, b) => a.id - b.id);

  // Materialise each strategy's series aligned across the union of days.
  // Missing days = 0 P&L (strategy was idle that day, not "no data").
  const aligned = strategies.map((s) => ({
    ...s,
    series: days.map((d) => s.daily.get(d) ?? 0),
  }));

  // Pearson correlation. Returns null when either series has zero variance —
  // typically a strategy that was flat every day in the window. NaN would render
  // as a ghost cell; null lets the dashboard label it n/a explicitly.
  function pearson(a: number[], b: number[]): number | null {
    const n = a.length;
    if (n < 2) return null;
    let sumA = 0, sumB = 0;
    for (let i = 0; i < n; i++) { sumA += a[i]; sumB += b[i]; }
    const meanA = sumA / n;
    const meanB = sumB / n;
    let cov = 0, varA = 0, varB = 0;
    for (let i = 0; i < n; i++) {
      const da = a[i] - meanA;
      const db = b[i] - meanB;
      cov += da * db;
      varA += da * da;
      varB += db * db;
    }
    if (varA === 0 || varB === 0) return null;
    return cov / Math.sqrt(varA * varB);
  }

  const matrix: (number | null)[][] = aligned.map((row) =>
    aligned.map((col) => (row.id === col.id ? 1 : pearson(row.series, col.series))),
  );

  return c.json({
    days,
    strategies: aligned.map(({ series, daily, ...rest }) => rest),
    matrix,
  });
});

// GET /api/risk/instrument-concentration
// How many enabled strategies touch each instrument. Issue #38's smoking gun:
// two enabled donchian-CL strategies on different accounts looked diversified
// in the live tab but were the same signal source on the same instrument.
app.get('/api/risk/instrument-concentration', async (c) => {
  const rows = await sql`
    SELECT
      w.instrument_id,
      w.strategy_type_id,
      COALESCE(w.name, 'Winner ' || substr(w.id::text, 1, 8)) AS winner_name,
      sa.name AS account_name,
      ls.id AS strategy_id,
      ls.is_enabled
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
    WHERE ls.is_enabled = TRUE
    ORDER BY w.instrument_id, w.strategy_type_id
  `;

  const byInstrument = new Map<string, {
    instrument: string;
    enabled_count: number;
    strategies: Array<{ strategy_id: number; winner_name: string; strategy_type: string; account: string }>;
  }>();

  for (const r of rows as any[]) {
    const inst = r.instrument_id as string;
    let bucket = byInstrument.get(inst);
    if (!bucket) {
      bucket = { instrument: inst, enabled_count: 0, strategies: [] };
      byInstrument.set(inst, bucket);
    }
    bucket.enabled_count += 1;
    bucket.strategies.push({
      strategy_id: Number(r.strategy_id),
      winner_name: r.winner_name,
      strategy_type: r.strategy_type_id,
      account: r.account_name,
    });
  }

  const result = Array.from(byInstrument.values()).sort((a, b) => b.enabled_count - a.enabled_count);
  return c.json(result);
});

// GET /api/risk/strategy-type-concentration
// Same as instrument concentration, bucketed by strategy_type_id. Catches the
// case where 4 enabled strategies are all donchian — different instruments,
// but same logic family, so the same regime shift hits all of them.
app.get('/api/risk/strategy-type-concentration', async (c) => {
  const rows = await sql`
    SELECT
      w.strategy_type_id,
      w.instrument_id,
      COALESCE(w.name, 'Winner ' || substr(w.id::text, 1, 8)) AS winner_name,
      sa.name AS account_name,
      ls.id AS strategy_id
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
    WHERE ls.is_enabled = TRUE
    ORDER BY w.strategy_type_id, w.instrument_id
  `;

  const byType = new Map<string, {
    strategy_type: string;
    enabled_count: number;
    strategies: Array<{ strategy_id: number; winner_name: string; instrument: string; account: string }>;
  }>();

  for (const r of rows as any[]) {
    const t = r.strategy_type_id as string;
    let bucket = byType.get(t);
    if (!bucket) {
      bucket = { strategy_type: t, enabled_count: 0, strategies: [] };
      byType.set(t, bucket);
    }
    bucket.enabled_count += 1;
    bucket.strategies.push({
      strategy_id: Number(r.strategy_id),
      winner_name: r.winner_name,
      instrument: r.instrument_id,
      account: r.account_name,
    });
  }

  const result = Array.from(byType.values()).sort((a, b) => b.enabled_count - a.enabled_count);
  return c.json(result);
});

// GET /api/risk/exposure-timeline
// For each minute of the 24h day, average count of positions open (across the
// last 30 days). LATERAL generate_series expands each position's [open, close]
// interval into per-minute rows; we then SUM by (day, minute) and divide by
// the day count to get the per-minute average.
app.get('/api/risk/exposure-timeline', async (c) => {
  const rows = await sql`
    WITH expanded AS (
      SELECT
        moment::date AS day,
        EXTRACT(HOUR FROM moment)::int * 60 + EXTRACT(MINUTE FROM moment)::int AS minute_of_day
      FROM live_positions lp,
      LATERAL generate_series(
        date_trunc('minute', lp.opened_at),
        COALESCE(date_trunc('minute', lp.closed_at), NOW()),
        INTERVAL '1 minute'
      ) AS moment
      WHERE lp.opened_at > NOW() - INTERVAL '30 days'
        AND moment > NOW() - INTERVAL '30 days'
        AND moment <= NOW()
    ),
    per_day AS (
      SELECT day, minute_of_day, COUNT(*)::float AS positions_open
      FROM expanded
      GROUP BY day, minute_of_day
    ),
    day_count AS (
      SELECT GREATEST(COUNT(DISTINCT day), 1)::float AS n FROM per_day
    )
    SELECT
      pd.minute_of_day,
      ROUND((SUM(pd.positions_open) / dc.n)::numeric, 3)::float AS avg_positions,
      MAX(pd.positions_open)::int AS max_positions
    FROM per_day pd CROSS JOIN day_count dc
    GROUP BY pd.minute_of_day, dc.n
    ORDER BY pd.minute_of_day
  `;

  return c.json(
    (rows as any[]).map((r) => ({
      minute_of_day: Number(r.minute_of_day),
      avg_positions: Number(r.avg_positions),
      max_positions: Number(r.max_positions),
    })),
  );
});

// ═══════════════════════════════════════════════════════════════════════════
// SCALING PLANNER (issue #36)
// ═══════════════════════════════════════════════════════════════════════════

// Firm cost matrix — sourced from docs/prop-farming/03-FIRM-COMPARISON.md.
// `eval_cost` is the per-cycle cost (one-time OR monthly). `is_monthly` flags
// subscription firms — for those, cost-to-funded scales with avg eval days.
// Promo prices are noted in `promo_eval_cost` so the UI can show both.
type FirmCostRow = {
  firm: string;
  account_size: 50000 | 100000;
  eval_cost: number;
  promo_eval_cost?: number;
  is_monthly: boolean;
  activation_fee: number;
};

const FIRM_COST_MATRIX: FirmCostRow[] = [
  // Apex — eval is one-time-on-sale, activation Tradovate tier
  { firm: 'apex', account_size: 50000,  eval_cost: 35,  is_monthly: false, activation_fee: 160 },
  { firm: 'apex', account_size: 100000, eval_cost: 40,  is_monthly: false, activation_fee: 240 },
  // Tradeify — one-time, no activation
  { firm: 'tradeify', account_size: 50000,  eval_cost: 99,  is_monthly: false, activation_fee: 0 },
  { firm: 'tradeify', account_size: 100000, eval_cost: 199, is_monthly: false, activation_fee: 0 },
  // MFFU Core — monthly subscription, no activation
  { firm: 'mffu', account_size: 50000,  eval_cost: 77,  is_monthly: true,  activation_fee: 0 },
  // Bulenox — monthly + activation
  { firm: 'bulenox', account_size: 50000,  eval_cost: 175, is_monthly: true, activation_fee: 148 },
  { firm: 'bulenox', account_size: 100000, eval_cost: 275, is_monthly: true, activation_fee: 248 },
  // LucidFlex — one-time, no activation
  { firm: 'lucid', account_size: 50000,  eval_cost: 130, promo_eval_cost: 65,  is_monthly: false, activation_fee: 0 },
  { firm: 'lucid', account_size: 100000, eval_cost: 225, promo_eval_cost: 158, is_monthly: false, activation_fee: 0 },
  // BluSky Premium — monthly, no activation
  { firm: 'blusky', account_size: 50000,  eval_cost: 160, promo_eval_cost: 80, is_monthly: true, activation_fee: 0 },
  { firm: 'blusky', account_size: 100000, eval_cost: 260, is_monthly: true, activation_fee: 0 },
  // Goat Funded Futures — promo one-time
  { firm: 'goat', account_size: 50000,  eval_cost: 59,  is_monthly: false, activation_fee: 0 },
  { firm: 'goat', account_size: 100000, eval_cost: 119, is_monthly: false, activation_fee: 0 },
  // Trade Day EOD — monthly (SAVE30 promo)
  { firm: 'tradeday', account_size: 50000,  eval_cost: 122.50, is_monthly: true, activation_fee: 0 },
  { firm: 'tradeday', account_size: 100000, eval_cost: 175,    is_monthly: true, activation_fee: 0 },
  // Blue Guardian — one-time
  { firm: 'blueguardian', account_size: 50000,  eval_cost: 55, is_monthly: false, activation_fee: 0 },
  { firm: 'blueguardian', account_size: 100000, eval_cost: 85, is_monthly: false, activation_fee: 0 },
];

// GET /api/scaling/burn — current monthly burn from active subscription accounts.
// Only counts accounts that are still in eval/pa_pending phases (subscription active).
// Funded accounts on monthly firms keep paying? Per docs: "no monthly fees after
// funded" for tradeify/mffu/bulenox/lucid — so funded accts contribute $0 burn.
app.get('/api/scaling/burn', async (c) => {
  const accounts = await sql`
    SELECT firm, account_size, status, COUNT(*) AS cnt
    FROM prop_farm_accounts
    WHERE id NOT IN (1, 2)
      AND status IN ('eval', 'eval_passed', 'pa_pending')
    GROUP BY firm, account_size, status
    ORDER BY firm, account_size
  `;

  const breakdown: Array<{ firm: string; account_size: number; count: number; monthly_cost: number }> = [];
  let totalBurn = 0;
  for (const row of accounts as any[]) {
    const matrix = FIRM_COST_MATRIX.find(
      (m) => m.firm === row.firm && m.account_size === Number(row.account_size),
    );
    if (!matrix || !matrix.is_monthly) continue;
    const cnt = Number(row.cnt);
    const monthly = matrix.eval_cost * cnt;
    totalBurn += monthly;
    breakdown.push({
      firm: row.firm,
      account_size: Number(row.account_size),
      count: cnt,
      monthly_cost: monthly,
    });
  }

  return c.json({
    monthly_burn: Number(totalBurn.toFixed(2)),
    breakdown,
    note: 'Sums monthly subscription fees for accounts still in eval/eval_passed/pa_pending. Funded accounts no longer pay subscription on most firms.',
  });
});

// GET /api/scaling/runrate — 60-day rolling payout average, projected monthly.
app.get('/api/scaling/runrate', async (c) => {
  const result = await sql`
    SELECT
      COALESCE(SUM(amount), 0) AS total_60d,
      COUNT(*) AS payout_count,
      COUNT(DISTINCT account_id) AS distinct_accounts
    FROM prop_farm_payouts
    WHERE payout_date >= CURRENT_DATE - INTERVAL '60 days'
  `;
  const total60d = Number((result as any[])[0].total_60d);
  const monthlyRunRate = total60d / 2;

  return c.json({
    window_days: 60,
    total_60d: total60d,
    monthly_run_rate: Number(monthlyRunRate.toFixed(2)),
    payout_count: Number((result as any[])[0].payout_count),
    distinct_accounts: Number((result as any[])[0].distinct_accounts),
  });
});

// GET /api/scaling/cashflow — net = runrate - burn.
app.get('/api/scaling/cashflow', async (c) => {
  const [burnRes, rateRes] = await Promise.all([
    sql`
      SELECT firm, account_size, status, COUNT(*) AS cnt
      FROM prop_farm_accounts
      WHERE id NOT IN (1, 2)
        AND status IN ('eval', 'eval_passed', 'pa_pending')
      GROUP BY firm, account_size, status
    `,
    sql`
      SELECT COALESCE(SUM(amount), 0) AS total_60d
      FROM prop_farm_payouts
      WHERE payout_date >= CURRENT_DATE - INTERVAL '60 days'
    `,
  ]);

  let totalBurn = 0;
  for (const row of burnRes as any[]) {
    const matrix = FIRM_COST_MATRIX.find(
      (m) => m.firm === row.firm && m.account_size === Number(row.account_size),
    );
    if (matrix && matrix.is_monthly) {
      totalBurn += matrix.eval_cost * Number(row.cnt);
    }
  }

  const monthlyRunRate = Number((rateRes as any[])[0].total_60d) / 2;
  const netMonthly = monthlyRunRate - totalBurn;

  return c.json({
    monthly_burn: Number(totalBurn.toFixed(2)),
    monthly_run_rate: Number(monthlyRunRate.toFixed(2)),
    net_monthly_cashflow: Number(netMonthly.toFixed(2)),
    months_to_breakeven: monthlyRunRate > 0
      ? Number((totalBurn / monthlyRunRate).toFixed(2))
      : null,
  });
});

// GET /api/scaling/scenarios — cost-to-funded matrix per firm × account size.
// Joins firm cost matrix with avg eval days from winner_firm_scores (where data exists).
app.get('/api/scaling/scenarios', async (c) => {
  const promo = c.req.query('promo') === '1';

  // Pull avg_eval_days per (firm, size) for high-quality candidates only (eval_score>=80).
  // Drives the monthly-firm cost-to-funded math.
  const dayRows = await sql`
    SELECT firm, account_size,
           ROUND(AVG(eval_avg_days)::numeric, 1) AS avg_days,
           COUNT(*) AS scored_count
    FROM winner_firm_scores
    WHERE eval_score >= 80
      AND error_message IS NULL
      AND eval_avg_days IS NOT NULL
      AND eval_avg_days > 0
    GROUP BY firm, account_size
  `;
  const daysIndex = new Map<string, { avg_days: number; scored_count: number }>();
  for (const r of dayRows as any[]) {
    daysIndex.set(`${r.firm}-${Number(r.account_size)}`, {
      avg_days: Number(r.avg_days),
      scored_count: Number(r.scored_count),
    });
  }

  const scenarios = FIRM_COST_MATRIX.map((row) => {
    const key = `${row.firm}-${row.account_size}`;
    const dayInfo = daysIndex.get(key);
    // Apex isn't scored against winner_firm_scores (it's the discovery target)
    // — fall back to a 14-day estimate.
    const avgDays = dayInfo?.avg_days ?? (row.firm === 'apex' ? 14 : 14);
    const evalCost = promo && row.promo_eval_cost ? row.promo_eval_cost : row.eval_cost;
    const months = row.is_monthly ? Math.max(1, Math.ceil(avgDays / 30)) : 1;
    const totalCost = row.is_monthly
      ? evalCost * months + row.activation_fee
      : evalCost + row.activation_fee;

    return {
      firm: row.firm,
      account_size: row.account_size,
      eval_cost: evalCost,
      eval_cost_list: row.eval_cost,
      promo_eval_cost: row.promo_eval_cost ?? null,
      is_monthly: row.is_monthly,
      activation_fee: row.activation_fee,
      avg_eval_days: avgDays,
      avg_days_source: dayInfo ? 'winner_firm_scores' : 'estimate',
      scored_count: dayInfo?.scored_count ?? 0,
      months_to_funded: months,
      cost_to_funded: Number(totalCost.toFixed(2)),
    };
  });

  return c.json({ scenarios, promo });
});

// GET /api/scaling/optimize?budget=N — given budget cap, recommend firm/size combo
// that minimizes time-to-funded. Greedy: sort by avg_eval_days asc, then cost-to-funded
// asc, fit within budget. Allows multiple of same firm up to firm.max_accounts.
app.get('/api/scaling/optimize', async (c) => {
  const budget = parseFloat(c.req.query('budget') ?? '500');
  if (!isFinite(budget) || budget <= 0) {
    return c.json({ error: 'budget must be a positive number' }, 400);
  }
  const promo = c.req.query('promo') === '1';

  // Same data prep as /scenarios
  const dayRows = await sql`
    SELECT firm, account_size,
           ROUND(AVG(eval_avg_days)::numeric, 1) AS avg_days
    FROM winner_firm_scores
    WHERE eval_score >= 80
      AND error_message IS NULL
      AND eval_avg_days IS NOT NULL
      AND eval_avg_days > 0
    GROUP BY firm, account_size
  `;
  const daysIndex = new Map<string, number>();
  for (const r of dayRows as any[]) {
    daysIndex.set(`${r.firm}-${Number(r.account_size)}`, Number(r.avg_days));
  }

  const options = FIRM_COST_MATRIX.map((row) => {
    const avgDays = daysIndex.get(`${row.firm}-${row.account_size}`)
      ?? (row.firm === 'apex' ? 14 : 14);
    const evalCost = promo && row.promo_eval_cost ? row.promo_eval_cost : row.eval_cost;
    const months = row.is_monthly ? Math.max(1, Math.ceil(avgDays / 30)) : 1;
    const cost = row.is_monthly ? evalCost * months + row.activation_fee : evalCost + row.activation_fee;
    return {
      firm: row.firm,
      account_size: row.account_size,
      cost_to_funded: Number(cost.toFixed(2)),
      avg_eval_days: avgDays,
      is_monthly: row.is_monthly,
    };
  });

  // Sort by (avg_eval_days ASC, cost ASC) — fastest-to-funded wins ties broken by cheapest.
  options.sort((a, b) => {
    if (a.avg_eval_days !== b.avg_eval_days) return a.avg_eval_days - b.avg_eval_days;
    return a.cost_to_funded - b.cost_to_funded;
  });

  // Greedy selection — allow each option to be picked multiple times until budget runs out.
  // Cap each firm at 5 picks to avoid degenerate "16 Goat 50K" recommendations.
  const FIRM_PICK_CAP = 5;
  const picks: Array<{ firm: string; account_size: number; cost: number; avg_eval_days: number }> = [];
  const firmCounts = new Map<string, number>();
  let remaining = budget;

  // Multiple passes — within each pass, pick the cheapest+fastest combo that fits.
  // Continue until no option fits or all firms hit cap.
  let progress = true;
  while (progress && remaining > 0) {
    progress = false;
    for (const opt of options) {
      const firmCount = firmCounts.get(opt.firm) ?? 0;
      if (firmCount >= FIRM_PICK_CAP) continue;
      if (opt.cost_to_funded > remaining) continue;
      picks.push({
        firm: opt.firm,
        account_size: opt.account_size,
        cost: opt.cost_to_funded,
        avg_eval_days: opt.avg_eval_days,
      });
      firmCounts.set(opt.firm, firmCount + 1);
      remaining -= opt.cost_to_funded;
      progress = true;
      break;
    }
  }

  const totalCost = picks.reduce((s, p) => s + p.cost, 0);
  const avgDaysWeighted = picks.length > 0
    ? picks.reduce((s, p) => s + p.avg_eval_days, 0) / picks.length
    : 0;

  return c.json({
    budget,
    promo,
    total_allocated: Number(totalCost.toFixed(2)),
    remaining: Number(remaining.toFixed(2)),
    pick_count: picks.length,
    expected_avg_days_to_pass: Number(avgDaysWeighted.toFixed(1)),
    picks,
    note: 'Greedy: sorted by avg_eval_days ASC then cost ASC, capped at 5 picks per firm. Apex avg_days defaults to 14 (not in winner_firm_scores).',
  });
});

// ═══════════════════════════════════════════════════════════════════════════
// START SERVER
// ═══════════════════════════════════════════════════════════════════════════

const port = parseInt(process.env.PORT || '4000');

console.log(`Ralph API starting on 127.0.0.1:${port}`);
console.log(`DB URL set: ${!!process.env.DATABASE_URL}`);

export default {
  port,
  hostname: '127.0.0.1',
  fetch: app.fetch,
};
