# Ralph Trades V4 - Future Enhancements

**Created:** 2026-01-21  
**Updated:** 2026-02-09  
**Status:** PARTIALLY IMPLEMENTED - V4.0 live trading deployed, remaining items are future enhancements

---

## Completed from Original Roadmap

The following items from the original V4 roadmap have been implemented:

| Feature | Completed In | Notes |
|---------|--------------|-------|
| **Multi-timeframe analysis** | V3.7.0 | On-the-fly resampling, 7 timeframes (1m-60m) |
| **Timeframe exploration** | V3.8.0 | `base_timeframe` as Bayesian hyperparameter |
| **Performance optimization** | V3.8.2-V3.10 | Parquet cache, Numba JIT, early-exit Apex |
| **Parallel workers** | V3.4+ | 16-worker coordinator with systemd |
| **Dashboard filtering/sorting** | V3.6+ | Category leaderboard, phase toggle, sortable columns |
| **NinjaScript code generation** | V3.5.1 | Template-based for 10 of 15 strategies |
| **Exploration/exploitation balance** | V3.11.0 | Epsilon-greedy, UCB, phase gating, exploration floor |
| **Fractional contract sizing** | V3.14.0 | `contract_size` as Bayesian hyperparameter |
| **Per-strategy slippage model** | V3.15.0 | Aggressive/standard/pessimistic tiers |
| **Live trading via Tradovate** | V4.0 | REST API client, dashboard pages, SIM accounts, position monitoring |
| **Performance monitoring** | V4.0 | Nightly winner re-evaluation with degradation detection |
| **Data refresh automation** | V4.0 | Nightly systemd timer for market data updates |

---

---

## Overview

Ralph Trades V4 will add notifications, research automation, and production hardening to the V3 learning engine.

---

## Phase 6: Notifications & Integrations

### 6.1 Telegram Bot Integration

**Purpose:** Real-time winner notifications to mobile

**Implementation:**
- Create `engine/src/notifications/telegram.py`
- Use `python-telegram-bot` library
- Send formatted message when winner is saved
- Include: Strategy, Instrument, Sharpe, Deflated Sharpe, Parameters

**Message Format:**
```
🎉 WINNER FOUND

Strategy: TrendCrossover
Instrument: CL (Crude Oil)
Sharpe: 2.15
Deflated Sharpe: 1.55
Trials: 47

Parameters:
- fast: 21
- slow: 100
- tp_ticks: 400
- sl_ticks: 200

View: http://38.247.148.8:3000/leaderboard
```

**Configuration:**
- Add `TELEGRAM_BOT_TOKEN` to `.env`
- Add `TELEGRAM_CHAT_ID` to `.env`
- Update `winners` table: `notified_telegram` flag

### 6.2 Google Sheets Integration (Legacy Bridge)

**Purpose:** Maintain compatibility with existing leaderboard during transition

**Implementation:**
- Reuse existing `sheets_client.py` from prop-firm-success skill
- Add `engine/src/notifications/sheets.py` wrapper
- Append winner to Google Sheets when saved
- Mark `notified_sheets = TRUE` in database

**Transition Plan:**
- Keep both leaderboards running for 30 days
- Compare data quality
- Deprecate Google Sheets when dashboard is proven stable

### 6.3 Dashboard Leaderboard Enhancement

**Features to Add:**
- Export to CSV button
- Filter by instrument/strategy
- Sort by Sharpe, Deflated Sharpe, Profit
- "Deploy" button to mark winners as deployed
- NinjaScript code viewer (when generated)

---

## Phase 7: Research Module (LLM-Powered)

### 7.1 Exhaustion Detection

**Trigger Logic:**
```python
# Check if research should be triggered
exhaustion_pct = count_exhausted_spaces() / total_spaces * 100

if exhaustion_pct > RESEARCH_EXHAUSTION_THRESHOLD:
    trigger_research_module()
```

**Exhaustion Criteria:**
- Bayesian optimizer has >500 observations
- No improvement in best score for 50 consecutive trials
- Coverage of parameter space >90%

### 7.2 Paper Crawler

**Sources:**
- ArXiv (quantitative finance category)
- SSRN (working papers)
- QuantConnect forums
- Elite Trader forums

**Implementation:**
```python
# research/crawler.py

class PaperCrawler:
    async def fetch_arxiv(self, query: str, max_results: int = 50):
        """Fetch papers from ArXiv API."""
        
    async def fetch_ssrn(self, keywords: list[str]):
        """Scrape SSRN for working papers."""
        
    async def save_to_db(self, paper: dict):
        """Save paper to research_papers table."""
```

### 7.3 Strategy Extraction (LLM)

**Prompt Template:**
```markdown
You are analyzing a quantitative trading paper to extract implementable strategies.

CRITICAL: Do NOT extract strategies that already exist in our database:
{existing_strategies}

Paper Title: {title}
Abstract: {abstract}
Full Text: {full_text}

Extract:
1. **Strategy Name:** Short identifier
2. **Category:** trend, reversion, breakout, momentum, volatility
3. **Entry Logic:** Step-by-step conditions
4. **Exit Logic:** How positions are closed
5. **Parameters:** What can be tuned (with suggested ranges)
6. **Suitable Markets:** Which instruments this applies to
7. **Claimed Edge:** What advantage does the author claim?

Output as JSON.
```

**Implementation:**
```python
# research/extractor.py

import anthropic

class StrategyExtractor:
    def __init__(self, api_key: str):
        self.client = anthropic.Anthropic(api_key=api_key)
    
    async def extract_from_paper(self, paper_id: int) -> list[dict]:
        """Extract strategies from a paper using Claude."""
        
        # Load paper from DB
        paper = load_paper(paper_id)
        
        # Get existing strategies to avoid duplicates
        existing = get_existing_strategies()
        
        # Build prompt
        prompt = build_extraction_prompt(paper, existing)
        
        # Call Claude
        response = self.client.messages.create(
            model="claude-3-5-sonnet-20241022",
            max_tokens=4000,
            messages=[{"role": "user", "content": prompt}]
        )
        
        # Parse and save
        strategies = parse_extraction_response(response.content)
        save_strategy_ideas(strategies, paper_id)
        
        return strategies
```

### 7.4 Strategy Idea Generator

**Purpose:** When papers are exhausted, generate novel ideas

**Prompt Template:**
```markdown
You are a quantitative researcher generating novel trading strategy ideas.

CRITICAL: Do NOT suggest strategies that already exist:
{existing_strategies}

Context:
- We trade futures (indices, commodities, currencies, bonds)
- We use pessimistic execution (2-4 ticks slippage)
- We need Sharpe > 1.5 after Deflated Sharpe Ratio correction
- We have tested {n_trials} strategies so far

Generate 5 novel strategy ideas that:
1. Are NOT in the existing list
2. Are feasible for retail futures trading
3. Have clear, testable entry/exit rules
4. Can be parameterized for Bayesian optimization

Focus on underexplored areas:
- Weekly/monthly patterns
- Cross-asset relationships
- Seasonality and calendar effects
- Microstructure edges
- Regime-specific strategies

Output as JSON array.
```

### 7.5 Implementation Pipeline

**Workflow:**
1. **Idea Review:** Human reviews generated ideas in dashboard
2. **Approval:** Mark idea as "approved for implementation"
3. **Code Generation:** LLM generates Python strategy code
4. **Testing:** Run on small dataset to verify logic
5. **Deployment:** Add to `strategy_types` table and activate

**Dashboard Integration:**
- `/research` page shows papers and ideas
- "Approve" button for ideas
- "Generate Code" button
- Code editor for manual refinement

---

## Phase 8: Production Hardening

### 8.1 Monitoring & Alerting

**Metrics to Track:**
- Runs per minute
- Pass rate over time
- Bayesian optimizer convergence
- Database size growth
- API latency

**Alerts:**
- Engine stopped unexpectedly
- Database connection lost
- Pass rate drops below 5%
- Disk space low

### 8.2 Backup & Recovery

**Database Backups:**
```bash
# Daily backup script
pg_dump -h localhost -U ralph ralph | gzip > /backup/ralph_$(date +%Y%m%d).sql.gz

# Retention: 30 days
find /backup -name "ralph_*.sql.gz" -mtime +30 -delete
```

**Code Backups:**
- Already handled by Syncthing + GitHub

### 8.3 Performance Optimization

**Database:**
- Add materialized views for heatmap
- Partition `runs` table by month
- Archive old runs to separate table

**Engine:**
- Parallel backtest execution (multiprocessing)
- Cache regime calculations
- Batch database writes

### 8.4 Security

**API Authentication:**
- Add API key requirement
- Rate limiting
- IP whitelist

**Database:**
- Restrict PostgreSQL to localhost + Tailscale IPs
- Rotate passwords quarterly

---

## Phase 9: Advanced Learning

### 9.1 Ensemble Methods

**Concept:** Combine multiple strategies into a portfolio

**Implementation:**
- Track correlation between winners
- Build portfolios with low correlation
- Optimize portfolio weights
- Backtest portfolio as a whole

### 9.2 Reinforcement Learning

**Concept:** Use RL to learn optimal strategy selection policy

**Implementation:**
- Replace Thompson Sampling with Deep Q-Network
- State: Current regime, recent performance, market features
- Action: Which strategy/instrument to test next
- Reward: Deflated Sharpe of discovered strategies

### 9.3 Meta-Learning

**Concept:** Learn which parameter ranges work across instruments

**Implementation:**
- Train a neural network to predict optimal parameters
- Input: Instrument features (volatility, trend, correlation)
- Output: Suggested parameter ranges
- Use predictions to initialize Bayesian optimizer

---

## Phase 10: NinjaTrader Integration

### 10.1 Automated Code Generation

**Purpose:** Convert winners to NinjaScript automatically

**Implementation:**
- Template-based code generation
- Use existing NinjaScriptSnippets.md
- Store generated code in `winners.ninja_script`
- Validate syntax before saving

### 10.2 Automated Deployment

**Purpose:** Deploy winners to NinjaTrader for live simulation

**Implementation:**
- SSH to Windows VPS
- Copy .cs file to NinjaTrader strategies folder
- Trigger NinjaTrader compile via API
- Start strategy in Playback mode
- Monitor P&L divergence from Python backtest

### 10.3 Live Validation

**Purpose:** Verify Python backtest matches NinjaTrader execution

**Acceptance Criteria:**
- P&L divergence <15%
- Trade count matches ±10%
- Drawdown within 20%

**If validation fails:**
- Mark winner as "failed_validation"
- Log divergence details
- Use as training data for code generator

---

## Estimated Timeline

| Phase | Duration | Dependencies |
|-------|----------|--------------|
| Phase 6: Notifications | 2 days | V3 stable |
| Phase 7: Research | 4 days | V3 running for 2+ weeks |
| Phase 8: Hardening | 3 days | V3 in production |
| Phase 9: Advanced Learning | 2 weeks | Large dataset (10k+ runs) |
| Phase 10: NinjaTrader | 1 week | Winners validated |

**Total: ~4 weeks**

---

## Success Metrics

| Metric | V3 Baseline | V4 Target |
|--------|-------------|-----------|
| Discovery Rate | 1 winner / 10k runs | 1 winner / 5k runs |
| False Positive Rate | <5% | <1% |
| Research Quality | N/A | 50%+ ideas implementable |
| NinjaTrader Match | N/A | <15% P&L divergence |
| Uptime | 95% | 99.5% |

---

## Notes

- **Do not start Phase 6-7 until V3 has run for at least 1 week**
- **Collect at least 10,000 runs before implementing advanced learning**
- **Validate all LLM-generated code manually before deployment**

---

**Status: Planned for future implementation**
