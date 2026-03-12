/**
 * Ralph V3.5 - Tooltip Definitions
 * 
 * Comprehensive descriptions for all dashboard elements.
 * Serves both human users AND AI agents needing context.
 * 
 * Tone: Informative with witty humor. We're not afraid to be sarcastic
 * because trading is serious business wrapped in absurdity.
 */

// =============================================================================
// STRATEGY DEFINITIONS
// =============================================================================

export interface StrategyTooltip {
  title: string;
  description: string;
  category: string;
  bestFor: string[];
  whatItDoes: string;
  whenItWorks: string;
  whenItFails: string;
}

export const STRATEGY_TOOLTIPS: Record<string, StrategyTooltip> = {
  orb: {
    title: "Opening Range Breakout (ORB)",
    description: "The 'early bird gets the worm' of trading strategies. Captures the first N minutes of price action and bets on continuation when price breaks out.",
    category: "Breakout",
    bestFor: ["ES", "NQ", "YM"],
    whatItDoes: "Defines a range from the first 5-60 minutes of the session. Goes long when price breaks above the high, short when it breaks below the low.",
    whenItWorks: "Trending days with clear directional conviction early in the session. News-driven moves. 'Follow-through' days.",
    whenItFails: "Choppy, range-bound markets. Days when the open fakes out in both directions (the dreaded 'headfake sandwich').",
  },
  trend: {
    title: "Trend Crossover",
    description: "The grandpa of technical analysis. Two moving averages walk into a bar... one crosses the other, and we make a trade. Simple, boring, and surprisingly effective.",
    category: "Trend Following",
    bestFor: ["CL", "GC", "NQ"],
    whatItDoes: "Uses fast and slow EMAs to identify trend changes. Long when fast crosses above slow, short when fast crosses below.",
    whenItWorks: "Strong trending markets. Commodities during supply shocks. Indices during Fed pivot narratives.",
    whenItFails: "Sideways chop. The strategy gets whipsawed like a flag in a hurricane when there's no trend.",
  },
  mr: {
    title: "Mean Reversion",
    description: "Bets that extreme moves are temporary tantrums, not permanent relocations. When price throws a fit, we fade it.",
    category: "Mean Reversion",
    bestFor: ["ES", "ZB", "GC"],
    whatItDoes: "Uses RSI to identify overbought/oversold conditions. Buys when oversold (RSI < 30), sells when overbought (RSI > 70).",
    whenItWorks: "Range-bound markets. Quiet consolidation phases. 'Reversion Wednesday' after trending Monday-Tuesday.",
    whenItFails: "Strong trends. Trying to catch a falling knife during a crash. 'But it HAS to bounce' famous last words.",
  },
  donchian: {
    title: "Donchian Breakout",
    description: "The Turtle Traders made this famous (and rich). Ride breakouts to new highs/lows like you're surfing a wave of FOMO.",
    category: "Breakout",
    bestFor: ["CL", "NG", "GC"],
    whatItDoes: "Tracks the highest high and lowest low over N periods. Goes long on new highs, short on new lows. Let it ride.",
    whenItWorks: "Volatile commodities. Geopolitical crises. Any market with genuine breakout potential.",
    whenItFails: "Choppy markets. False breakouts. When everyone's already piled into the breakout and there's no one left to buy.",
  },
  va: {
    title: "Value Area Reversion",
    description: "Market Profile's cooler cousin. Price spends 70% of its time in the 'value area' - so we fade moves that venture too far from home.",
    category: "Mean Reversion",
    bestFor: ["ES", "NQ", "YM"],
    whatItDoes: "Identifies the value area using volume distribution. Fades moves that extend beyond value area high/low, targeting a return to POC.",
    whenItWorks: "Balanced, rotational markets. Days when price is 'searching for value'. Low news environments.",
    whenItFails: "Trend days. When institutions are repositioning and old value becomes irrelevant. Initiative buying/selling days.",
  },
  keltner: {
    title: "Keltner Channel Breakout",
    description: "Like Bollinger Bands but with ATR instead of standard deviation. For traders who think volatility should be measured by actual range, not statistics class.",
    category: "Volatility Breakout",
    bestFor: ["ES", "NQ", "6E"],
    whatItDoes: "EMA with ATR-based bands. Breakout above upper band + EMA sloping up = long. Below lower band + EMA sloping down = short.",
    whenItWorks: "Volatility expansion after compression. Trend continuation setups. Markets with consistent ATR patterns.",
    whenItFails: "Extreme volatility spikes (bands widen too late). Low liquidity chopfests.",
  },
  bb_squeeze: {
    title: "Bollinger Band Squeeze",
    description: "Patience is a virtue, and this strategy has it in spades. Waits for volatility to contract into a tight squeeze, then pounces on the expansion.",
    category: "Volatility Contraction",
    bestFor: ["ES", "ZB", "GC"],
    whatItDoes: "Detects when Bollinger Bands contract (squeeze) for N bars. When price then breaks out of the bands, we enter with conviction.",
    whenItWorks: "Pre-breakout consolidation. Before major announcements. Markets coiling for their next move.",
    whenItFails: "False squeezes that don't lead to expansion. Markets that stay compressed forever (looking at you, summer doldrums).",
  },
  stoch_pop: {
    title: "Stochastic Pop Momentum",
    description: "Catches the 'pop' when momentum accelerates through neutral territory. It's like catching a wave just as it starts to form.",
    category: "Momentum",
    bestFor: ["CL", "NQ", "6E"],
    whatItDoes: "Watches Stochastic cross through 50 (neutral zone). When it 'pops' from below 50 to overbought territory with trend confirmation, we ride.",
    whenItWorks: "Momentum acceleration days. Fresh trend legs starting. Post-consolidation thrusts.",
    whenItFails: "Oscillating markets. When stochastic is whipsawing through 50 like a drunk pendulum.",
  },
  session_mom: {
    title: "Session Momentum",
    description: "Exploits the predictable handoff between Asian calm and London chaos. Like an alarm clock for institutional flow.",
    category: "Time-Based",
    bestFor: ["6E", "6B", "GC"],
    whatItDoes: "Calculates the Asian session range (22:00-03:00 UTC), then trades breakouts in the first hour of London open.",
    whenItWorks: "Trending days that start with London momentum. Currency markets. Gold during Asian accumulation/distribution.",
    whenItFails: "When London opens flat. Holidays when one session is dead. Asian sessions with unusually high volatility.",
  },
};

// =============================================================================
// METRIC DEFINITIONS
// =============================================================================

export interface MetricTooltip {
  title: string;
  description: string;
  calculation?: string;
  goodValue?: string;
  warningValue?: string;
  typical?: string;
  warning?: string;
}

export const METRIC_TOOLTIPS: Record<string, MetricTooltip> = {
  sharpe_ratio: {
    title: "Sharpe Ratio",
    description: "The finance world's favorite flex. Measures return per unit of risk. Higher means you're getting more bang for your volatility buck.",
    calculation: "(Mean Return - Risk Free Rate) / Standard Deviation of Returns",
    goodValue: "> 1.5",
    warningValue: "< 1.0",
    warning: "A high Sharpe from few trades could just be luck wearing a suit. Beware the sample size trap.",
  },
  optimization_score: {
    title: "Optimization Score",
    description: "Ralph's unified ranking metric. Combines multiple factors into one 'how good is this strategy really?' number. The sorting hat of our leaderboard.",
    calculation: "Weighted combination of Sharpe, Apex pass rates, consistency, and robustness",
    goodValue: "> 80",
    warningValue: "< 50",
  },
  apex_potential_score: {
    title: "V5 Composite Score",
    description: "The V5 composite score: 60% market edge + 30% PA sustainability + 10% eval ease. Range 0-100. Higher = better all-around funded trading candidate.",
    calculation: "0.6 × Edge(Sharpe,Sortino,PF) + 0.3 × PA(survival,consistency) + 0.1 × Eval(pass rate)",
    goodValue: "> 50",
    warningValue: "< 20 (needs work)",
  },
  apex_pass_rate: {
    title: "Pass Rate",
    description: "The percentage of Monte Carlo simulations where this strategy would have passed the eval. Not a guarantee, but a damn good estimate.",
    goodValue: "> 70%",
    warningValue: "< 50%",
    warning: "This is backtested. Real trading adds slippage, emotions, and the universe's sense of humor.",
  },
  phase1_score: {
    title: "Eval Pass Rate",
    description: "How reliably does this strategy pass the evaluation? Checks profit target, EOD drawdown ($2,500), intraday trailing drawdown ($3,625), and daily loss limit ($1,100).",
    calculation: "Monte Carlo pass rate × 100",
    goodValue: "> 50",
    typical: "20-60 for most strategies",
  },
  phase2_score: {
    title: "PA Sustainability",
    description: "Can this strategy survive the PA account? Tests safety net drawdown, contract scaling requirements, 50% consistency rule, and payout cycle sustainability.",
    calculation: "PA survival rate × 100",
    goodValue: "> 30",
    warning: "The 50% consistency rule and contract scaling make PA much harder than eval.",
  },
  phase3_score: {
    title: "Payout Cycles",
    description: "How many payout cycles can this strategy complete? Each cycle requires 8 qualifying days and minimum daily profit. Stored as cycles × 10.",
    calculation: "Completed payout cycles × 10",
    goodValue: "> 10 (1+ cycles)",
    warning: "Most strategies that crush the eval struggle with sustained payouts.",
  },
  win_rate: {
    title: "Win Rate",
    description: "Percentage of trades that were profitable. But here's the thing - winning 40% of trades with a 3:1 reward:risk beats winning 80% with 1:3.",
    typical: "30-60% depending on strategy type",
    warning: "Don't chase high win rates. Trend followers often win only 35% and still print money.",
  },
  profit_factor: {
    title: "Profit Factor",
    description: "Gross profits divided by gross losses. Simple, elegant, telling. Above 1.0 = profitable. Above 2.0 = you might be onto something.",
    calculation: "Sum of Winning Trades / |Sum of Losing Trades|",
    goodValue: "> 1.5",
    warningValue: "< 1.2",
  },
  trades_per_day: {
    title: "Trades Per Day",
    description: "Average trades per day the market was open. Higher = more opportunities (and more commissions). Lower = better be right when you do trade.",
    typical: "0.5-3.0 for most day trading strategies",
    warning: "< 0.5 trades/day means very slow feedback. Might take months to accumulate 8 trading days.",
  },
  max_drawdown: {
    title: "Maximum Drawdown",
    description: "The deepest hole your equity dug before recovering. This is your 'oh crap' moment quantified. The smaller, the better for your sanity.",
    warning: "Apex uses trailing drawdown, not fixed. That $2,500 trailing DD resets as you profit.",
  },
  net_profit: {
    title: "Net Profit",
    description: "The bottom line. Total profits minus total losses, after all costs. What actually ends up in your pocket (before taxes come for their share).",
  },
  avg_days_to_pass: {
    title: "Average Days to Pass",
    description: "How long it typically takes this strategy to hit the profit target. Fewer days = faster eval completion = less time for Murphy's Law to strike.",
    goodValue: "< 15 days",
    warningValue: "> 30 days",
  },
  robustness_score: {
    title: "Robustness Score",
    description: "How stable is performance when parameters are jittered +/- 5%? A robust strategy works across a range, not just one lucky setting. The 'is this actually real?' test.",
    calculation: "Average performance across parameter perturbation tests",
    goodValue: "> 0.8 (robust)",
    warningValue: "< 0.6 (fragile, possibly overfit)",
  },
  consistency_margin: {
    title: "Consistency Margin",
    description: "How much room you have under the 30% consistency rule. If your best day is 25% of total profit, you have 5% margin. More margin = more safety.",
    goodValue: "> 10% margin",
    warning: "0% margin means you're exactly at the limit. One good day away from violation.",
  },
};

// =============================================================================
// INSTRUMENT FAMILY DEFINITIONS
// =============================================================================

export interface FamilyTooltip {
  title: string;
  description: string;
  instruments: string[];
  characteristics: string;
  tradingHours: string;
  volatilityProfile: string;
}

export const FAMILY_TOOLTIPS: Record<string, FamilyTooltip> = {
  indices: {
    title: "Equity Index Futures",
    description: "The big boys: S&P 500, Nasdaq, Dow, Russell. Where institutional money flows and retail traders dream. Most liquid, most watched, most humbling.",
    instruments: ["ES", "MES", "NQ", "MNQ", "YM", "MYM", "RTY", "M2K"],
    characteristics: "High correlation to equity markets, sensitive to Fed policy, earnings, and economic data. ES and NQ are the kings.",
    tradingHours: "Nearly 24/5 (Sunday 5pm - Friday 4pm CT, with daily halt 4-5pm)",
    volatilityProfile: "Moderate to high. Spikes during FOMC, NFP, CPI. Can be eerily quiet otherwise.",
  },
  metals: {
    title: "Precious Metals",
    description: "Gold, Silver, Copper, Platinum. The 'oh crap, the world is ending' trade. Safe havens during chaos, boring during calm.",
    instruments: ["GC", "MGC", "SI", "SIL", "HG", "PL"],
    characteristics: "Inverse correlation to USD. Safe haven during geopolitical stress. Gold (GC) is the liquid star, Silver (SI) is the volatile sidekick.",
    tradingHours: "Nearly 24/5 (similar to indices)",
    volatilityProfile: "Gold: moderate. Silver: high (the 'devil's metal'). Copper: economic indicator.",
  },
  energy: {
    title: "Energy Futures",
    description: "Crude Oil and Natural Gas. Where fortunes are made and lost on inventory reports and OPEC tweets. Not for the faint of heart.",
    instruments: ["CL", "MCL", "NG", "MNG", "QM"],
    characteristics: "Extremely sensitive to supply/demand, geopolitics, and weather. CL can move 3-5% in a day without breaking a sweat.",
    tradingHours: "CL: Nearly 24/5. NG: 6pm-5pm CT (with breaks)",
    volatilityProfile: "High to extreme. Inventory day (Wednesdays) is wild. Natural Gas in winter = chaos.",
  },
  currencies: {
    title: "Currency Futures",
    description: "Euro, Pound, Yen, and friends. Trade around central bank poetry and economic data. Very small tick sizes mean you need volume or patience.",
    instruments: ["6E", "M6E", "6B", "M6B", "6J", "6A", "6C"],
    characteristics: "Driven by interest rate differentials, central bank policy, and carry trade flows. 6E (Euro) is most liquid.",
    tradingHours: "Nearly 24/5, with peak activity during London/NY overlap",
    volatilityProfile: "Moderate. Spikes on central bank decisions. Can trend for days or chop for weeks.",
  },
  rates: {
    title: "Interest Rate Futures",
    description: "Treasury Bonds and Notes. The 'adult in the room' of futures. Lower volatility, but when the Fed speaks, these move with conviction.",
    instruments: ["ZB", "ZN", "ZF", "ZT", "UB", "SR3"],
    characteristics: "Inverse to interest rates. When rates drop, bond prices rise. The bond vigilantes' playground.",
    tradingHours: "Nearly 24/5 (7pm-4pm CT with breaks)",
    volatilityProfile: "Low to moderate normally. High during Fed decisions and Treasury auctions.",
  },
};

// =============================================================================
// APEX PHASE DEFINITIONS
// =============================================================================

export interface PhaseTooltip {
  title: string;
  shortName: string;
  description: string;
  rules: string[];
  target: string;
  duration: string;
  difficulty: string;
  tips: string[];
}

export const PHASE_TOOLTIPS: Record<string, PhaseTooltip> = {
  phase1: {
    title: "Eval Pass Rate",
    shortName: "Eval",
    description: "Apex evaluation simulation. Hit the profit target without breaching the trailing drawdown. EOD mode only updates the drawdown threshold at session close. Daily loss limit pauses trading but doesn't fail.",
    rules: [
      "Profit target (e.g., $6,000 for 100K account)",
      "Trailing drawdown (e.g., $3,000 for 100K)",
      "EOD or intraday drawdown mode",
      "Daily loss limit pauses session (doesn't fail)",
    ],
    target: "Pass Apex evaluation",
    duration: "Varies by strategy (typically 5-30 days)",
    difficulty: "Moderate - serves as a boolean filter",
    tips: [
      "Eval is a filter, not the optimization target",
      "A strategy with high Sharpe will naturally pass eval",
      "EOD mode is more forgiving for intraday dips",
    ],
  },
  phase2: {
    title: "PA Sustainability",
    shortName: "PA Survival",
    description: "Funded account sustainability simulation over 180 days. Tracks safety net floor, contract scaling (start at half size, earn full), 50% consistency rule, and payout withdrawal cycles.",
    rules: [
      "Safety net floor (account can't drop below minimum)",
      "Contract scaling: start at half, unlock full after buffer",
      "50% consistency rule (no day > 50% of total profit)",
      "Payout cycles: 5+ qualifying days at $250+/day each",
    ],
    target: "Survive PA with payout cycles",
    duration: "180-day simulation",
    difficulty: "Hard - contract scaling limits early profits",
    tips: [
      "Consistent daily profits unlock full contract size faster",
      "Avoid big single-day spikes that trigger consistency violations",
      "Multiple payout cycles = higher PA score",
    ],
  },
  phase3: {
    title: "Payout Cycles",
    shortName: "Payouts",
    description: "Number of completed payout withdrawal cycles during PA simulation. Each cycle requires 5+ qualifying trading days with $250+ daily profit. More cycles = more sustainable income extraction.",
    rules: [
      "5 qualifying trading days per cycle",
      "$250 minimum daily profit to qualify",
      "Consistency must be maintained during cycle",
      "Higher cycles = better PA sustainability score",
    ],
    target: "Complete multiple payout cycles",
    duration: "Within 180-day PA simulation",
    difficulty: "Very Hard - requires sustained consistency",
    tips: [
      "Focus on steady daily profits over big wins",
      "Each payout cycle proves the strategy can generate income",
      "3+ cycles is a strong signal of viability",
    ],
  },
};

// =============================================================================
// HELPER FUNCTIONS
// =============================================================================

export type TooltipCategory = 'strategies' | 'metrics' | 'families' | 'phases';

export function getTooltip(category: TooltipCategory, key: string): string {
  switch (category) {
    case 'strategies':
      return STRATEGY_TOOLTIPS[key]?.description || '';
    case 'metrics':
      return METRIC_TOOLTIPS[key]?.description || '';
    case 'families':
      return FAMILY_TOOLTIPS[key]?.description || '';
    case 'phases':
      return PHASE_TOOLTIPS[key]?.description || '';
    default:
      return '';
  }
}

export function getFullTooltip(category: TooltipCategory, key: string) {
  switch (category) {
    case 'strategies':
      return STRATEGY_TOOLTIPS[key];
    case 'metrics':
      return METRIC_TOOLTIPS[key];
    case 'families':
      return FAMILY_TOOLTIPS[key];
    case 'phases':
      return PHASE_TOOLTIPS[key];
    default:
      return null;
  }
}

// Column key to tooltip mapping for the leaderboard
export const COLUMN_TOOLTIPS: Record<string, { category: TooltipCategory; key: string }> = {
  strategy_type_id: { category: 'strategies', key: '' }, // Dynamic based on value
  optimization_score: { category: 'metrics', key: 'optimization_score' },
  apex_pass_rate: { category: 'metrics', key: 'apex_pass_rate' },
  phase1_score: { category: 'metrics', key: 'phase1_score' },
  phase2_score: { category: 'metrics', key: 'phase2_score' },
  phase3_score: { category: 'metrics', key: 'phase3_score' },
  sharpe_ratio: { category: 'metrics', key: 'sharpe_ratio' },
  profit_factor: { category: 'metrics', key: 'profit_factor' },
  win_rate: { category: 'metrics', key: 'win_rate' },
  trades_per_day: { category: 'metrics', key: 'trades_per_day' },
  max_drawdown: { category: 'metrics', key: 'max_drawdown' },
  net_profit: { category: 'metrics', key: 'net_profit' },
  avg_days_to_pass: { category: 'metrics', key: 'avg_days_to_pass' },
};
