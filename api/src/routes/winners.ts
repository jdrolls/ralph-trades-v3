/**
 * /api/winners/*, /api/apex/*, /api/export/*, /api/performance/*
 * — winner discovery, refinement, exports, per-winner performance.
 *
 * Has mutations (POST /winners/:id/refine). Bearer-auth attached.
 *
 * Helpers (generateNinjaScript, getStrategyLogic, generateTradesCSV) are
 * private to this router — only the export endpoints use them.
 */

import { Hono } from 'hono';
import { sql } from '../db';
import { authMiddleware } from '../middleware/auth';
import { buildWinnerBacktestHistory } from './live-backtest-history';
import {
  buildDecisionBrief,
  buildDiscoveryDecisionEvidence,
  type DecisionSeatRow,
  type FirmCandidateRow,
  type FirmDecision,
  selectFirmCandidate,
  type WinnerDecisionRow,
} from './winner-decision-brief';
import { MODES, parseBoundedInt, parseEnum } from '../lib/query-params';
import { selectDiscoveryTrades, TradeArtifactError } from '../lib/run-trades';

const router = new Hono();
router.use('*', authMiddleware);

// ── Helpers ────────────────────────────────────────────────────────────────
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

router.get('/api/export/report/:id', async (c) => {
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
    JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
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
router.get('/api/export/ninjascript/:id', async (c) => {
  const id = c.req.param('id');
  
  const winners = await sql`
    SELECT 
      w.*,
      r.parameters,
      st.parameter_schema
    FROM winners w
    JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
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
router.get('/api/export/trades/:id', async (c) => {
  const id = c.req.param('id');
  
  // Get the winner's run_id and name
  const winners = await sql`
    SELECT w.run_id, w.name, w.id, w.winner_mode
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
  
  // Artifact table first (#1704); legacy raw_results.trades is fallback only.
  try {
    const runs = await sql`
      SELECT rta.payload AS artifact_payload,
             rta.checksum_sha256,
             rta.codec,
             rta.schema_version,
             r.raw_results->'trades' AS discovery_trades
      FROM runs r
      LEFT JOIN run_trade_artifacts rta ON rta.run_id = r.id
      WHERE r.id = ${runId}
        AND r.optimization_mode = ${winner.winner_mode}
    `;

    if (runs.length > 0) {
      const trades = selectDiscoveryTrades(runs[0]);
      if (Array.isArray(trades) && trades.length > 0) {
        const csv = generateTradesCSV(trades as Array<Record<string, unknown>>);
        return new Response(csv, {
          headers: {
            'Content-Type': 'text/csv',
            'Content-Disposition': `attachment; filename="${strategyName}_trades.csv"`,
          },
        });
      }
    }
  } catch (e) {
    if (e instanceof TradeArtifactError) {
      console.error('Trade artifact verification failed:', e);
      return c.json({ error: 'Trade artifact failed verification', message: e.message }, 500);
    }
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
      return `            // Opening Range Breakout — tracks session high/low over first Period bars
            if (Bars.IsFirstBarOfSession)
            {
                sessionBarCount = 0;
                orbHigh = double.MinValue;
                orbLow = double.MaxValue;
                orbSet = false;
            }

            if (!orbSet)
            {
                sessionBarCount++;
                if (High[0] > orbHigh) orbHigh = High[0];
                if (Low[0] < orbLow) orbLow = Low[0];
                if (sessionBarCount >= Period)
                    orbSet = true;
            }

            if (orbSet)
            {
                if (Close[0] > orbHigh && Position.MarketPosition == MarketPosition.Flat)
                    EnterLong(Contracts, "Long");
                else if (Close[0] < orbLow && Position.MarketPosition == MarketPosition.Flat)
                    EnterShort(Contracts, "Short");
            }`;
                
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

const _winnersCache = new Map<string, { data: unknown[]; ts: number }>();
const WINNERS_CACHE_TTL = 60_000;

function explorerExclusionReasons(row: Record<string, unknown>): string[] {
  const reasons: string[] = [];
  if (row.status === 'archived') reasons.push('Archived lifecycle record');
  if (row.sl_floor_status === 'fail') {
    reasons.push('Stop-loss floor validation failed');
  } else if (row.sl_floor_status !== 'pass') {
    reasons.push('Stop-loss floor validation is not passed');
  }
  if (row.edge_status === 'edge_rejected' || row.edge_status === 'edge_rejected_final') {
    reasons.push('Out-of-sample edge validation rejected');
  }
  return reasons;
}

router.get('/api/winners', async (c) => {
  const status = c.req.query('status');
  const modeParsed = c.req.query('mode')
    ? parseEnum(c.req.query('mode'), MODES, { name: 'mode' })
    : null;
  if (modeParsed && !modeParsed.ok) {
    return c.json({ error: modeParsed.error }, 400);
  }
  const mode = modeParsed?.ok ? modeParsed.value : undefined;
  // Fail closed by default: no persisted pass means a winner is not deployable.
  const includeSubfloor = c.req.query('include_subfloor') === 'true';
  // #1488: same fail-closed doctrine as sl_floor_status — L1-rejected winners
  // are not deployable and should not appear in the default listing.
  const includeRejected = c.req.query('include_rejected') === 'true';

  const cacheKey = `${status ?? '*'}|${mode ?? '*'}|${includeSubfloor}|${includeRejected}`;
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
    JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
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

  if (!includeSubfloor) {
    query = sql`${query} AND w.sl_floor_status = 'pass'`;
  }

  // #1488: exclude L1-rejected winners from the default listing. Same doctrine
  // as #1460's sl_floor_status gate — a rejected winner is not deployable.
  if (!includeRejected) {
    query = sql`${query} AND w.edge_status IS DISTINCT FROM 'edge_rejected' AND w.edge_status IS DISTINCT FROM 'edge_rejected_final'`;
  }

  query = sql`${query} ORDER BY w.created_at DESC LIMIT 100`;

  const rows = await query;

  _winnersCache.set(cacheKey, { data: rows, ts: now });
  return c.json(rows);
});

// Full-population Explorer search. The default card list remains fail-closed
// and capped at 100, while an explicit query can inspect any winner and returns
// lifecycle reasons so excluded candidates are never presented as deployable.
router.get('/api/winners/search', async (c) => {
  const query = c.req.query('q')?.trim();
  if (!query) return c.json({ error: 'q is required' }, 400);
  if (query.length > 200) return c.json({ error: 'q must be 200 characters or fewer' }, 400);
  const escapedQuery = query.replaceAll('!', '!!').replaceAll('%', '!%').replaceAll('_', '!_');

  const searchBy = (predicate: ReturnType<typeof sql>) => sql`
    SELECT w.*,
           r.apex_potential_score,
           r.apex_phase1_pr90,
           r.apex_phase2_pr90,
           r.apex_phase3_pr365,
           COALESCE(w.base_timeframe, '1m') AS base_timeframe,
           COALESCE(w.required_timeframes, ARRAY['1m']) AS required_timeframes
    FROM winners w
    JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
    WHERE ${predicate}
    ORDER BY CASE
               WHEN lower(w.name) = lower(${query}) THEN 0
               WHEN lower(w.name) LIKE (lower(${escapedQuery}) || '%') ESCAPE '!' THEN 1
               ELSE 2
             END,
             w.created_at DESC
    LIMIT 101
  `;

  const uuidPattern = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
  const isUuid = uuidPattern.test(query);
  const contains = `%${escapedQuery}%`;
  const rows = isUuid
    ? await searchBy(sql`w.id = ${query}::uuid`)
    : await searchBy(sql`
        w.id::text ILIKE ${contains} ESCAPE '!'
        OR COALESCE(w.name, '') ILIKE ${contains} ESCAPE '!'
        OR w.strategy_type_id ILIKE ${contains} ESCAPE '!'
        OR w.instrument_id ILIKE ${contains} ESCAPE '!'
      `);

  return c.json({
    matches: rows.slice(0, 100).map((row) => ({
      ...row,
      exclusion_reasons: explorerExclusionReasons(row),
    })),
    truncated: rows.length > 100,
  });
});

router.get('/api/winners/:id', async (c) => {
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
      i.family,
      COALESCE(w.sl_floor_status, 'unknown') AS sl_floor_status,
      CASE WHEN jsonb_typeof(r.parameters->'sl_ticks') = 'number'
           THEN (r.parameters->>'sl_ticks')::numeric
           ELSE NULL END AS sl_ticks,
      slf.min_sl_ticks
    FROM winners w
    JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
    LEFT JOIN regimes reg ON reg.id = r.regime_id
    LEFT JOIN strategy_types st ON st.id = w.strategy_type_id
    LEFT JOIN instruments i ON i.id = w.instrument_id
    LEFT JOIN instrument_sl_floor slf ON slf.instrument_id = w.instrument_id
    WHERE w.id = ${id}
      AND r.optimization_mode = w.winner_mode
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
    // Persisted current floor verdict plus the values that produced it. Both numbers
    // are nullable so consumers can render unknown floors without inventing a pass.
    sl_floor: {
      status: row.sl_floor_status,
      sl_ticks: row.sl_ticks == null ? null : Number(row.sl_ticks),
      min_sl_ticks: row.min_sl_ticks == null ? null : Number(row.min_sl_ticks),
    },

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
    JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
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

router.get('/api/apex/phase1', async (c) => {
  return c.json(await getApexWinners(1));
});

router.get('/api/apex/phase2', async (c) => {
  return c.json(await getApexWinners(2));
});

router.get('/api/apex/phase3', async (c) => {
  return c.json(await getApexWinners(3));
});

// ═══════════════════════════════════════════════════════════════════════════
// REFINEMENT (V3.4.1)
// ═══════════════════════════════════════════════════════════════════════════

// Queue a winner for refinement
router.post('/api/winners/:id/refine', async (c) => {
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
router.get('/api/winners/:id/refinement', async (c) => {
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
      AND r.optimization_mode = (
        SELECT winner_mode FROM winners WHERE id = ${id}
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

router.get('/api/performance/:winnerId', async (c) => {
  const winnerId = c.req.param('winnerId');
  const days = parseBoundedInt(c.req.query('days'), { default: 90, min: 1, max: 365 });

  const history = await sql`
    SELECT * FROM winner_performance
    WHERE winner_id = ${winnerId}
    ORDER BY eval_date DESC
    LIMIT ${days}
  `;
  return c.json(history);
});

// GET /api/performance/degraded - List degraded strategies
router.get('/api/performance/degraded', async (c) => {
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

router.get('/api/winners/:id/firm-scores', async (c) => {
  const id = c.req.param('id');
  const scores = await sql`
    SELECT wfs.*,
           w.apex_potential_score,
           w.apex_pass_rate,
           r.contract_size
    FROM winner_firm_scores_current wfs
    JOIN winners w ON w.id = wfs.winner_id
    JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
    WHERE wfs.winner_id = ${id}
      AND r.optimization_mode = w.winner_mode
      AND wfs.economic_optimization_mode = w.winner_mode
    ORDER BY wfs.firm
  `;
  return c.json(scores);
});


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

router.get('/api/winners/:id/best-firm', async (c) => {
  const id = c.req.param('id');
  if (!/^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/.test(id)) {
    return c.json({ error: 'winner id must be a uuid' }, 400);
  }

  const winnerRows = await sql`
    SELECT w.id, w.name, w.strategy_type_id, w.instrument_id,
           w.apex_potential_score, w.apex_pass_rate,
           w.phase1_score, w.phase2_score, w.phase3_score,
           r.apex_phase1_avg_days,
           r.contract_size, w.winner_mode
    FROM winners w
    JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
    WHERE w.id = ${id}
  `;
  if (winnerRows.length === 0) {
    return c.json({ error: 'Winner not found' }, 404);
  }
  const winner = winnerRows[0];

  // Pull every firm score for this winner, prefer 50K (default deployment size).
  const firmScoreRows = await sql`
    SELECT firm, account_size, eval_score, eval_pass_rate, eval_avg_days,
           pa_net_received_cash AS pa_score, pa_survival_rate, pa_avg_cycles, pa_avg_extracted,
           contract_compatible, error_message
    FROM winner_firm_scores_current
    WHERE winner_id = ${id}
      AND economic_optimization_mode = ${winner.winner_mode}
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
    ranking_contract: {
      status: 'legacy_analytics_only',
      recommendation_allowed: false,
      canonical_url: '/api/opportunities',
      reason: 'This legacy comparison uses firm scores and cannot authorize a purchase decision.',
    },
    purchase_recommendation: null,
    recommendation: {
      authoritative: false,
      contract_status: 'legacy_analytics_only',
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

const WINNER_UUID = /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/;

router.get('/api/winners/:id/backtest-history', async (c) => {
  const id = c.req.param('id');
  if (!WINNER_UUID.test(id)) return c.json({ error: 'winner id must be a uuid' }, 400);

  const rows = await sql`
    SELECT w.id,
           w.fresh_score_at::text AS fresh_score_at,
           wft.winner_id AS fresh_winner_id,
           wft.trades AS fresh_trades,
           wft.computed_at::text AS fresh_computed_at,
           wft.data_start::text AS fresh_data_start,
           wft.data_end::text AS fresh_backtest_end,
           wft.window_days AS fresh_window_days
    FROM winners w
    LEFT JOIN winner_fresh_trades wft ON wft.winner_id = w.id
    WHERE w.id = ${id}
  `;
  if (rows.length === 0) return c.json({ error: 'Winner not found' }, 404);
  return c.json(buildWinnerBacktestHistory(rows[0], id));
});

router.get('/api/winners/:id/decision-brief', async (c) => {
  const id = c.req.param('id');
  if (!WINNER_UUID.test(id)) return c.json({ error: 'winner id must be a uuid' }, 400);
  const requestedPublicationId = c.req.query('publication_id')?.trim() || null;
  if (requestedPublicationId && !/^[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}$/.test(requestedPublicationId)) return c.json({ error: 'invalid publication id' }, 400);

  try {
    const brief = await sql.begin('read only isolation level repeatable read', async (tx) => {
      // postgres.js's TransactionSql retains the runtime tag call signature, but
      // its TS 5.9 Omit<> declaration drops that signature. Keep one typed alias.
      const q = tx as unknown as typeof sql;
      const winnerRows = await q<WinnerDecisionRow[]>`
        SELECT id, name, strategy_type_id, instrument_id,
               COALESCE(base_timeframe, '1m') AS base_timeframe,
               winner_mode, edge_status, edge_validated_at::text AS edge_validated_at,
               oos_trade_count, oos_expectancy, oos_ci_low,
               discovery_data_end::text AS discovery_data_end,
               recent_score, recent_score_at::text AS recent_score_at,
               fresh_score, fresh_score_at::text AS fresh_score_at,
               fresh_data_end::text AS fresh_data_end,
               apex_potential_score, created_at::text AS created_at,
               COALESCE(sl_floor_status, 'unknown') AS sl_floor_status,
               CASE WHEN jsonb_typeof(parameters->'sl_ticks') = 'number'
                    THEN (parameters->>'sl_ticks')::numeric ELSE NULL END AS sl_ticks,
               (SELECT min_sl_ticks FROM instrument_sl_floor f WHERE f.instrument_id = winners.instrument_id) AS min_sl_ticks,
               (SELECT jsonb_build_object('publication_id', p.publication_id::text, 'payload', p.payload)
                  FROM discovery_evidence_publications p
                 WHERE p.publication_id::text = COALESCE(${requestedPublicationId}, (SELECT latest.publication_id::text FROM discovery_evidence_publications latest ORDER BY latest.published_at DESC, latest.publication_id DESC LIMIT 1))
                   AND ((p.payload->'items') @> jsonb_build_array(jsonb_build_object('winner_id', winners.id::text))
                    OR (p.payload->'items') @> jsonb_build_array(jsonb_build_object('candidate_id', winners.id::text))
                    OR (p.payload->'candidates') @> jsonb_build_array(jsonb_build_object('winner_id', winners.id::text))
                    OR (p.payload->'candidates') @> jsonb_build_array(jsonb_build_object('candidate_id', winners.id::text))
                   )
                 ORDER BY p.published_at DESC, p.publication_id DESC
                 LIMIT 1) AS discovery_publication
        FROM winners
        WHERE id = ${id}
      `;
      if (winnerRows.length === 0) return null;

      const seatRows = await q<DecisionSeatRow[]>`
        SELECT ls.id, ls.sim_account_id, sa.name AS account_name,
               ls.role, ls.is_enabled, sa.is_active AS account_active,
               ls.execution_status, ls.execution_verified_at,
               ls.matched_trades, ls.t0_count, ls.t1_count, ls.t2_count,
               ls.regime_buckets_covered, ls.pnl_gap, ls.fail_reason,
               ls.archetype_key, ls.archetype_status, ls.inherited_status,
               pfa.firm, pfa.account_size,
               CASE
                 WHEN ls.role = 'bench' AND ls.execution_status = 'execution_verified'
                   THEN promotion_cap_block_reason(ls.id)
                 ELSE NULL
               END AS promotion_cap_block_reason
        FROM live_strategies ls
        JOIN sim_accounts sa ON sa.id = ls.sim_account_id
        LEFT JOIN prop_farm_accounts pfa ON pfa.sim_account_id = ls.sim_account_id
        WHERE ls.winner_id = ${id}
          AND ls.role IN ('bench', 'live')
        ORDER BY ls.role DESC, ls.id
      `;

      const historyRows = await q`
        SELECT w.id, w.fresh_score_at::text AS fresh_score_at,
               wft.winner_id AS fresh_winner_id,
               wft.trades AS fresh_trades,
               wft.computed_at::text AS fresh_computed_at,
               wft.data_start::text AS fresh_data_start,
               wft.data_end::text AS fresh_backtest_end,
               wft.window_days AS fresh_window_days
        FROM winners w
        LEFT JOIN winner_fresh_trades wft ON wft.winner_id = w.id
        WHERE w.id = ${id}
      `;
      const history = buildWinnerBacktestHistory(historyRows[0], id);

      const configRows = await q`
        SELECT invariant_enforced
        FROM ft_pipeline_config
        WHERE id = TRUE
        LIMIT 1
      `;

      const winner = winnerRows[0];
      const winnerMode = winner.winner_mode;
      // Fail closed for historical/untyped winners. Keeping the score choice in
      // one SQL CASE also avoids interpolating a transaction-bound query object.
      const firmRows: FirmCandidateRow[] = winnerMode !== 'eval' && winnerMode !== 'pa' ? [] : await q<FirmCandidateRow[]>`
        SELECT wfs.firm, wfs.account_size, wfs.contract_compatible,
               CASE WHEN ${winnerMode} = 'pa'
                    THEN wfs.pa_net_received_cash
                    ELSE wfs.eval_score
                END AS decision_score
        FROM winner_firm_scores_current wfs
        WHERE wfs.winner_id = ${id}
          AND wfs.economic_optimization_mode = ${winnerMode}
        ORDER BY wfs.contract_compatible DESC NULLS LAST,
                 (wfs.account_size = 50000) DESC,
                 CASE WHEN ${winnerMode} = 'pa'
                      THEN wfs.pa_net_received_cash
                      ELSE wfs.eval_score
                  END DESC NULLS LAST,
                 wfs.firm
      `;

      const chosen = selectFirmCandidate(firmRows);
      const chosenSize = chosen == null ? null : Number(chosen.account_size);
      const accountRows = chosen == null || !Number.isFinite(chosenSize) ? [] : await q`
          SELECT pfa.sim_account_id, pfa.account_name, pfa.status
          FROM prop_farm_accounts pfa
          JOIN sim_accounts sa ON sa.id = pfa.sim_account_id
          JOIN live_strategies candidate_seat
            ON candidate_seat.sim_account_id = pfa.sim_account_id
           AND candidate_seat.winner_id = ${id}
           AND candidate_seat.role = 'bench'
           AND candidate_seat.execution_status = 'execution_verified'
          WHERE pfa.firm = ${chosen.firm}
            AND pfa.account_size = ${chosenSize}
            AND pfa.status NOT IN ('blown', 'closed', 'inactive')
            AND sa.is_active = TRUE
          ORDER BY pfa.id
        `;
      const cohortRows = chosen == null ? [{ enabled_strategy_count: 0 }] : await q`
          SELECT COUNT(*)::int AS enabled_strategy_count
          FROM live_strategies ls
          JOIN prop_farm_accounts pfa ON pfa.sim_account_id = ls.sim_account_id
          JOIN sim_accounts sa ON sa.id = ls.sim_account_id
          WHERE pfa.firm = ${chosen.firm}
            AND ls.role = 'live'
            AND ls.is_enabled = TRUE
            AND sa.is_active = TRUE
        `;
      const enabledStrategyCount = Math.max(0, Number(cohortRows[0]?.enabled_strategy_count) || 0);
      const impact = enabledStrategyCount === 0 ? 'none' as const
        : enabledStrategyCount < 3 ? 'loaded' as const : 'concentrated' as const;
      const accountSize = chosenSize;
      const cost = chosen && accountSize != null ? FIRM_COSTS[chosen.firm]?.[accountSize]?.total_to_funded ?? null : null;
      const firm: FirmDecision = chosen == null ? null : {
        firm: chosen.firm,
        account_size: accountSize != null && Number.isFinite(accountSize) ? accountSize : null,
        compatible: chosen.contract_compatible === true,
        available_account_count: accountRows.length,
        recommended_account: accountRows.length > 0 ? {
          sim_account_id: Number(accountRows[0].sim_account_id),
          account_name: accountRows[0].account_name ?? null,
          status: accountRows[0].status ?? null,
        } : null,
        estimated_cost_to_funded: cost,
        diversification_impact: {
          enabled_strategy_count: enabledStrategyCount,
          impact,
          message: enabledStrategyCount === 0
            ? `No active live strategies currently use ${chosen.firm}.`
            : `${enabledStrategyCount} active live ${enabledStrategyCount === 1 ? 'strategy' : 'strategies'} currently ${enabledStrategyCount === 1 ? 'uses' : 'use'} ${chosen.firm}.`,
        },
      };

      return buildDecisionBrief({
        winner,
        seats: seatRows,
        history: {
          synchronization: history.synchronization.status,
          recent_trade_count: history.aggregates.total_trades,
          recent_net_pnl: history.aggregates.net_pnl,
          recent_profit_factor: history.aggregates.profit_factor,
          recent_wins: history.aggregates.wins,
          recent_losses: history.aggregates.losses,
        },
        firm,
        invariantEnforced: configRows[0]?.invariant_enforced === true,
        discovery: buildDiscoveryDecisionEvidence(winner.discovery_publication, id),
      });
    });
    if (!brief) return c.json({ error: 'Winner not found' }, 404);
    if (requestedPublicationId && !brief.discovery) return c.json({ error: 'Pinned discovery evidence unavailable', publication_id: requestedPublicationId, deployment_eligible: false }, 503);
    return c.json(brief);
  } catch (error) {
    console.error(`decision brief unavailable for winner ${id}:`, error);
    return c.json({ error: 'Decision status unavailable', deployment_eligible: false }, 500);
  }
});


export default router;
