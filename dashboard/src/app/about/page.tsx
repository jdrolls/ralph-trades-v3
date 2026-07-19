'use client';

import { useState } from 'react';
import Link from 'next/link';

// =============================================================================
// SVG ILLUSTRATIONS (Inline for performance)
// =============================================================================

function RalphConstellation({ className = '' }: { className?: string }) {
  // Abstract dog constellation made of connected dots
  const dots = [
    // Head
    { x: 150, y: 60, size: 4, glow: true },   // ear 1
    { x: 180, y: 50, size: 3 },                // top head
    { x: 210, y: 60, size: 4, glow: true },   // ear 2
    { x: 170, y: 80, size: 3 },                // eye 1
    { x: 195, y: 80, size: 3 },                // eye 2
    { x: 182, y: 100, size: 5, accent: true }, // nose
    // Body
    { x: 140, y: 130, size: 3 },               // neck
    { x: 120, y: 170, size: 4 },               // front chest
    { x: 100, y: 220, size: 3 },               // front leg 1
    { x: 140, y: 240, size: 3 },               // front paw
    { x: 180, y: 180, size: 4, glow: true },  // back
    { x: 220, y: 200, size: 3 },               // hip
    { x: 240, y: 250, size: 3 },               // back leg
    { x: 260, y: 220, size: 4, glow: true },  // tail base
    { x: 280, y: 190, size: 3 },               // tail tip
  ];

  const lines = [
    [0, 1], [1, 2], [1, 3], [1, 4], [3, 5], [4, 5], // head
    [0, 6], [2, 6], [6, 7], [7, 8], [8, 9], // front body
    [6, 10], [10, 11], [11, 12], [11, 13], [13, 14], // back body
  ];

  return (
    <svg viewBox="0 0 360 280" className={`${className}`} aria-label="Ralph the dog constellation">
      <defs>
        <filter id="glow">
          <feGaussianBlur stdDeviation="3" result="coloredBlur"/>
          <feMerge>
            <feMergeNode in="coloredBlur"/>
            <feMergeNode in="SourceGraphic"/>
          </feMerge>
        </filter>
      </defs>
      
      {/* Connection lines */}
      {lines.map(([from, to], i) => (
        <line
          key={`line-${i}`}
          x1={dots[from].x}
          y1={dots[from].y}
          x2={dots[to].x}
          y2={dots[to].y}
          stroke="currentColor"
          strokeWidth="1"
          className="text-gray-600 opacity-60"
          style={{
            animation: `fadeIn 0.8s ease-out ${i * 0.05}s both`
          }}
        />
      ))}
      
      {/* Dots */}
      {dots.map((dot, i) => (
        <circle
          key={`dot-${i}`}
          cx={dot.x}
          cy={dot.y}
          r={dot.size}
          fill={dot.accent ? '#22d3ee' : 'currentColor'}
          className={dot.accent ? '' : 'text-gray-400'}
          filter={dot.glow ? 'url(#glow)' : undefined}
          style={{
            animation: `pulse 3s ease-in-out ${i * 0.2}s infinite`
          }}
        />
      ))}
      
      <style>{`
        @keyframes pulse {
          0%, 100% { opacity: 0.7; }
          50% { opacity: 1; }
        }
        @keyframes fadeIn {
          from { opacity: 0; }
          to { opacity: 0.6; }
        }
      `}</style>
    </svg>
  );
}

function DiscoveryLoopDiagram({ className = '' }: { className?: string }) {
  const steps = [
    { icon: '🎯', label: 'Explore', angle: -90 },
    { icon: '📊', label: 'Backtest', angle: 0 },
    { icon: '✅', label: 'Validate', angle: 90 },
    { icon: '🧠', label: 'Learn', angle: 180 },
  ];

  return (
    <div className={`relative w-64 h-64 ${className}`}>
      {/* Circular path */}
      <svg className="absolute inset-0 w-full h-full">
        <circle 
          cx="50%" cy="50%" r="45%" 
          fill="none" 
          stroke="currentColor" 
          strokeWidth="2"
          strokeDasharray="8 4"
          className="text-gray-700"
        />
        {/* Animated flowing line */}
        <circle 
          cx="50%" cy="50%" r="45%" 
          fill="none" 
          stroke="#22d3ee" 
          strokeWidth="2"
          strokeDasharray="20 100"
          className="animate-spin"
          style={{ animationDuration: '8s' }}
        />
      </svg>
      
      {/* Nodes positioned around circle */}
      {steps.map((step) => {
        const angleRad = (step.angle) * (Math.PI / 180);
        const x = 50 + 40 * Math.cos(angleRad);
        const y = 50 + 40 * Math.sin(angleRad);
        
        return (
          <div
            key={step.label}
            className="absolute transform -translate-x-1/2 -translate-y-1/2 text-center"
            style={{ left: `${x}%`, top: `${y}%` }}
          >
            <div className="text-2xl bg-ralph-card border border-ralph-border rounded-full w-14 h-14 flex items-center justify-center shadow-lg">
              {step.icon}
            </div>
            <span className="text-xs text-ralph-muted mt-1 block font-medium">{step.label}</span>
          </div>
        );
      })}
    </div>
  );
}

// =============================================================================
// PHASE CARD COMPONENT
// =============================================================================

interface PhaseCardProps {
  phase: 1 | 2 | 3;
  icon: string;
  title: string;
  tagline: string;
  difficulty: number;
  description: string;
  rules: string[];
}

function PhaseCard({ phase, icon, title, tagline, difficulty, description, rules }: PhaseCardProps) {
  const [expanded, setExpanded] = useState(false);
  
  const difficultyColor = difficulty <= 3 
    ? 'bg-green-400' 
    : difficulty === 4 
      ? 'bg-yellow-400' 
      : 'bg-red-400';

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-6 hover:border-ralph-accent/50 transition-all flex-1">
      <div className="text-4xl mb-3">{icon}</div>
      <div className="text-xs text-ralph-muted uppercase tracking-wide">Phase {phase}</div>
      <h3 className="text-lg font-bold text-ralph-text mt-1">{title}</h3>
      <p className="text-sm text-ralph-muted mt-2 italic">&ldquo;{tagline}&rdquo;</p>
      
      {/* Difficulty meter */}
      <div className="flex gap-1 mt-4">
        {[1,2,3,4,5].map(i => (
          <div 
            key={i}
            className={`w-2 h-4 rounded-sm ${i <= difficulty ? difficultyColor : 'bg-gray-700'}`}
          />
        ))}
      </div>
      <span className="text-xs text-ralph-muted">Difficulty</span>
      
      {/* Expand trigger */}
      <button 
        onClick={() => setExpanded(!expanded)} 
        className="mt-4 text-sm text-ralph-accent hover:underline block"
      >
        {expanded ? 'Less ↑' : 'More ↓'}
      </button>
      
      {expanded && (
        <div className="mt-4 pt-4 border-t border-ralph-border/50">
          <p className="text-sm text-ralph-muted">{description}</p>
          <ul className="mt-3 space-y-1">
            {rules.map((rule, i) => (
              <li key={i} className="text-xs text-ralph-muted flex items-start gap-2">
                <span className="text-ralph-accent">•</span>
                {rule}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

// =============================================================================
// STRATEGY CARD COMPONENT
// =============================================================================

interface StrategyCardProps {
  id: string;
  title: string;
  category: 'Breakout' | 'Trend' | 'Reversion';
  description: string;
}

const categoryColors: Record<string, string> = {
  Breakout: 'bg-blue-400/10 text-blue-400 border-blue-400/30',
  Trend: 'bg-green-400/10 text-green-400 border-green-400/30',
  Reversion: 'bg-purple-400/10 text-purple-400 border-purple-400/30',
};

function StrategyCard({ id, title, category, description }: StrategyCardProps) {
  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg p-4 hover:border-ralph-accent/30 transition-colors">
      <div className="flex items-center justify-between mb-3">
        <span className="text-xs font-mono text-ralph-muted uppercase">{id}</span>
        <span className={`text-xs px-2 py-0.5 rounded border ${categoryColors[category]}`}>
          {category}
        </span>
      </div>
      <h4 className="text-sm font-semibold text-ralph-text">{title}</h4>
      <p className="text-xs text-ralph-muted mt-2">{description}</p>
    </div>
  );
}

// =============================================================================
// MAIN PAGE COMPONENT
// =============================================================================

export default function AboutPage() {
  const strategies: StrategyCardProps[] = [
    { id: 'orb', title: 'Opening Range Breakout', category: 'Breakout', description: "The early bird. Captures opening range, bets on continuation." },
    { id: 'donchian', title: 'Donchian Breakout', category: 'Breakout', description: "The Turtle Traders made this famous. Ride the FOMO wave." },
    { id: 'keltner', title: 'Keltner Channel', category: 'Breakout', description: "Bollinger with ATR. For volatility purists." },
    { id: 'trend', title: 'Trend Crossover', category: 'Trend', description: "Grandpa of TA. Two EMAs walk into a bar..." },
    { id: 'stoch_pop', title: 'Stochastic Pop', category: 'Trend', description: "Catch the pop through neutral. Momentum acceleration." },
    { id: 'session_mom', title: 'Session Momentum', category: 'Trend', description: "Asian calm → London chaos. The alarm clock of institutional flow." },
    { id: 'mr', title: 'Mean Reversion', category: 'Reversion', description: "When price throws a tantrum, fade it." },
    { id: 'va', title: 'Value Area', category: 'Reversion', description: "Market Profile's cooler cousin. 70% time in value." },
    { id: 'bb_squeeze', title: 'BB Squeeze', category: 'Reversion', description: "Patience is a virtue. Wait for the squeeze, pounce on expansion." },
  ];

  const disclaimers = [
    { title: 'Guarantee profits', detail: "If we could, we'd be on a beach, not writing code." },
    { title: 'Replace your judgment', detail: "Ralph finds candidates. You make decisions." },
    { title: 'Trade live money', detail: "Ralph backtests only. Execution is your adventure." },
    { title: 'Predict the future', detail: "Neither can anyone else, no matter what their Twitter bio says." },
    { title: "Account for slippage, emotions, or the universe's sense of humor", detail: "Markets have more tricks than a street magician." },
  ];

  return (
    <div className="space-y-0">
      {/* ===== HERO SECTION ===== */}
      <section className="min-h-[70vh] flex flex-col items-center justify-center relative -mt-8 mb-16">
        <div className="absolute inset-0 bg-gradient-to-b from-ralph-bg via-ralph-card/20 to-ralph-bg pointer-events-none" />
        
        <div className="relative z-10 text-center max-w-3xl mx-auto px-4">
          <RalphConstellation className="w-48 h-36 mx-auto mb-8 text-white" />
          
          <h1 className="text-3xl md:text-4xl lg:text-5xl font-bold text-ralph-text mb-4 leading-tight">
            Meet Ralph. He sniffs out winning trades<br className="hidden md:block" /> so you don&apos;t have to.
          </h1>
          <p className="text-lg md:text-xl text-ralph-muted">
            A self-learning strategy discovery engine for Apex Trader Funding evaluations.
          </p>
        </div>
        
        {/* Scroll indicator */}
        <div className="absolute bottom-8 animate-bounce text-ralph-muted">
          <span className="text-sm">↓ Scroll to learn more</span>
        </div>
      </section>

      {/* ===== WHAT IS RALPH? ===== */}
      <section className="py-16 px-4">
        <div className="max-w-3xl mx-auto">
          <h2 className="text-2xl font-bold text-ralph-text mb-8 flex items-center gap-3">
            <span className="text-3xl">🔍</span>
            What is Ralph?
          </h2>
          <div className="space-y-6 text-ralph-text leading-relaxed">
            <p>
              Trading strategies are like restaurant menus—there are thousands to choose from, most are mediocre, 
              and the good ones are usually in a language you don&apos;t speak. Ralph is your translator. And your 
              taste-tester. And your Yelp reviewer who actually knows what they&apos;re talking about.
            </p>
            <p>
              Ralph explores the vast universe of trading strategies, backtests them against years of real market 
              data, and figures out which ones might actually survive an Apex Trader Funding evaluation. No crystal 
              balls. No &ldquo;trust me bro&rdquo; indicators. Just Bayesian statistics doing what Bayesian statistics does 
              best: learning from experience.
            </p>
            <p>
              Most strategy finders throw spaghetti at the wall. Ralph is more like a bloodhound with a PhD—systematically 
              sniffing out combinations that work, remembering what doesn&apos;t, and getting smarter with every backtest. 
              It&apos;s Thompson Sampling meets practical trading, and yes, we named it after a dog because dogs are loyal, 
              persistent, and occasionally dig up treasure.
            </p>
            <p>
              The result? A continuously-updated leaderboard with two winner categories: Eval Winners
              (optimized for fast, reliable evaluation passes) and PA Winners (optimized for maximum dollar
              extraction from funded accounts). The dual-mode engine decouples these because you can use different strategies
              for eval vs PA—so each gets its own optimization engine with independent Thompson Sampling and Bayesian optimization.
            </p>
          </div>
        </div>
      </section>

      {/* ===== APEX 4.0 SCORING ===== */}
      <section className="py-16 px-4 bg-ralph-card/30">
        <div className="max-w-5xl mx-auto">
          <h2 className="text-2xl font-bold text-ralph-text mb-2 flex items-center gap-3">
            <span className="text-3xl">🎯</span>
            The Dual-Mode Scoring System
          </h2>
          <p className="text-ralph-muted mb-8">Apex 4.0 rules (March 2026). Separate optimization for eval pass speed and PA dollar extraction.</p>

          <div className="flex flex-col md:flex-row gap-4 md:gap-6">
            <PhaseCard
              phase={1}
              icon="📊"
              title="Market Edge (60%)"
              tagline="Sharpe ratio is king. Everything else is noise."
              difficulty={4}
              description="The primary scoring component. Ralph optimizes for risk-adjusted returns first—Sharpe ratio, Sortino ratio, profit factor, and maximum drawdown. A strategy with a Sharpe of 2.5 that barely passes Apex is worth more than a Sharpe of 0.5 that passes easily."
              rules={[
                'Sharpe ratio (primary weight)',
                'Sortino ratio (downside risk)',
                'Profit factor (gross profits / gross losses)',
                'Maximum drawdown (worst peak-to-trough)',
              ]}
            />

            <div className="hidden md:flex items-center justify-center">
              <div className="w-8 h-0.5 bg-ralph-border" />
              <div className="w-0 h-0 border-t-4 border-b-4 border-l-4 border-transparent border-l-ralph-border" />
            </div>
            <div className="md:hidden flex justify-center">
              <div className="w-0.5 h-8 bg-ralph-border" />
            </div>

            <PhaseCard
              phase={2}
              icon="🛡️"
              title="PA Sustainability (30%)"
              tagline="Can you survive the funded account?"
              difficulty={5}
              description="Simulates 180 days of funded account trading. Tracks safety net floor, contract scaling (half → full), 50% consistency rule, and payout withdrawal cycles. A strategy that survives with multiple payouts is worth more than one that barely hangs on."
              rules={[
                'Safety net floor (account minimum)',
                'Contract scaling: start at half, earn full size',
                '50% consistency rule (no day > 50% of total)',
                'Payout cycles: $250+/day qualifying, 5-day minimum',
              ]}
            />

            <div className="hidden md:flex items-center justify-center">
              <div className="w-8 h-0.5 bg-ralph-border" />
              <div className="w-0 h-0 border-t-4 border-b-4 border-l-4 border-transparent border-l-ralph-border" />
            </div>
            <div className="md:hidden flex justify-center">
              <div className="w-0.5 h-8 bg-ralph-border" />
            </div>

            <PhaseCard
              phase={3}
              icon="✅"
              title="Eval Filter (10%)"
              tagline="Pass the eval or score zero. Binary."
              difficulty={3}
              description="Apex evaluation is now a boolean filter—pass or fail. Hit the profit target without breaching the trailing drawdown (EOD or intraday). If you fail, your score is zero regardless of market edge. But it's only 10% of the composite because passing is table stakes."
              rules={[
                'Profit target (e.g., $6,000 for 100K account)',
                'Trailing drawdown ($3,000 for 100K)',
                'EOD or intraday drawdown mode',
                'Daily loss limit pauses session (doesn\'t fail)',
              ]}
            />
          </div>
        </div>
      </section>

      {/* ===== THE DISCOVERY LOOP ===== */}
      <section className="py-16 px-4">
        <div className="max-w-5xl mx-auto">
          <h2 className="text-2xl font-bold text-ralph-text mb-8 flex items-center gap-3">
            <span className="text-3xl">🔄</span>
            The Discovery Loop
          </h2>
          
          <div className="flex flex-col lg:flex-row items-center gap-12">
            <DiscoveryLoopDiagram className="flex-shrink-0" />
            
            <div className="space-y-4">
              <p className="text-xl font-semibold text-ralph-text">
                Ralph doesn&apos;t guess. He learns.
              </p>
              <p className="text-ralph-muted leading-relaxed">
                Every cycle, Thompson Sampling balances exploration (trying new things) with exploitation 
                (doubling down on what works). It&apos;s the same algorithm that powers online ad optimization, 
                clinical trials, and yes—your Netflix recommendations.
              </p>
              <p className="text-ralph-muted leading-relaxed">
                The result? Early on, Ralph explores widely. Over time, he focuses on proven combinations 
                while still occasionally trying wild cards. Like a poker player who&apos;s counted cards but 
                isn&apos;t above a gut feeling.
              </p>
              <div className="flex flex-wrap gap-3 pt-4">
                <span className="text-xs px-3 py-1 bg-ralph-card border border-ralph-border rounded-full text-ralph-muted">
                  Thompson Sampling
                </span>
                <span className="text-xs px-3 py-1 bg-ralph-card border border-ralph-border rounded-full text-ralph-muted">
                  Bayesian Optimization
                </span>
                <span className="text-xs px-3 py-1 bg-ralph-card border border-ralph-border rounded-full text-ralph-muted">
                  Deflated Sharpe Ratio
                </span>
              </div>
            </div>
          </div>
        </div>
      </section>

      {/* ===== STRATEGY ARSENAL ===== */}
      <section className="py-16 px-4 bg-ralph-card/30">
        <div className="max-w-5xl mx-auto">
          <h2 className="text-2xl font-bold text-ralph-text mb-2 flex items-center gap-3">
            <span className="text-3xl">⚔️</span>
            The Strategy Arsenal
          </h2>
          <p className="text-ralph-muted mb-8">9 strategy types, each with its own personality.</p>
          
          <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
            {strategies.map((strategy) => (
              <StrategyCard key={strategy.id} {...strategy} />
            ))}
          </div>
          
          <div className="mt-8 text-center">
            <Link 
              href="/leaderboard" 
              className="inline-flex items-center gap-2 text-ralph-accent hover:underline"
            >
              See which strategies are winning →
            </Link>
          </div>
        </div>
      </section>

      {/* ===== WHAT RALPH DOESN'T DO ===== */}
      <section className="py-16 px-4">
        <div className="max-w-3xl mx-auto">
          <h2 className="text-2xl font-bold text-ralph-text mb-2 flex items-center gap-3">
            <span className="text-3xl">⚠️</span>
            What Ralph Doesn&apos;t Do
          </h2>
          <p className="text-ralph-muted mb-8">Because honesty is the best legal policy.</p>
          
          <ul className="space-y-4 mb-8">
            {disclaimers.map((item, i) => (
              <li key={i} className="flex items-start gap-3">
                <span className="text-red-400 mt-1">✕</span>
                <div>
                  <span className="text-ralph-text font-medium">{item.title}</span>
                  <span className="text-ralph-muted"> — {item.detail}</span>
                </div>
              </li>
            ))}
          </ul>
          
          {/* Disclaimer box */}
          <div className="bg-yellow-900/20 border border-yellow-600/30 rounded-lg p-4">
            <div className="flex items-start gap-3">
              <span className="text-2xl">🐕</span>
              <div>
                <h4 className="text-sm font-semibold text-yellow-500">The Fine Print</h4>
                <p className="text-xs text-ralph-muted mt-1">
                  Past performance does not guarantee future results. Ralph is a research tool, 
                  not financial advice. Backtests don&apos;t include slippage, commissions may vary, 
                  and real money trades different than paper. Please trade responsibly—your capital is at risk.
                </p>
              </div>
            </div>
          </div>
        </div>
      </section>

      {/* ===== CTA ===== */}
      <section className="py-16 px-4 text-center">
        <h2 className="text-2xl font-bold text-ralph-text mb-4">Ready to explore?</h2>
        <div className="flex flex-wrap justify-center gap-4">
          <Link
            href="/leaderboard"
            className="px-6 py-3 bg-ralph-accent text-ralph-bg font-semibold rounded-lg hover:bg-ralph-accent/90 transition-colors"
          >
            View Leaderboard
          </Link>
          <Link
            href="/learning"
            className="px-6 py-3 bg-ralph-card border border-ralph-border text-ralph-text font-semibold rounded-lg hover:border-ralph-accent/50 transition-colors"
          >
            See What Ralph Learned
          </Link>
        </div>
      </section>
    </div>
  );
}
