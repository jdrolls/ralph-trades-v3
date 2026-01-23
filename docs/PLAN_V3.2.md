# Ralph Trades V3.2 - Upgrade Plan

## 🎯 Objective
Upgrade Ralph Trades to V3.2 to align with real-world Apex Trader Funding workflows, improve dashboard usability, and add engine control capabilities.

## 🛠️ Phase 1: Core Engine Updates (Refining Apex Logic)

### 1.1 Redefine Apex Phases
Update `engine/src/core/apex.py` to match the "Sprint vs. Marathon" reality of Apex funded accounts.

*   **Phase 1 (Evaluation - The Sprint):**
    *   **Goal:** Hit $3,000 Profit.
    *   **Hard Rules:** Max Trailing Drawdown $2,500.
    *   **Changes:**
        *   **Remove Min Days:** Strategies are optimized to pass as fast as possible (even 1 day).
        *   **Metric:** "Pass Rate" (Percentage of attempts that hit $3k before trailing DD).

*   **Phase 2 (PA Builder - The First Payout):**
    *   **Goal:** Reach $3,000 Profit buffer (safe zone).
    *   **Hard Rules:** Max Trailing Drawdown $2,500.
    *   **Consistency:** 30% rule applied (no single day > 30% of total profit).
    *   **Constraint:** Min 8 trading days (required for payout eligibility).
    *   **Metric:** "Time to Payout" (Avg days to reach target satisfying all rules).

*   **Phase 3 (Income Mode - The Marathon):**
    *   **Goal:** Sustainable, low-risk income ("Base Hits").
    *   **Hard Rules:** Max Trailing Drawdown $2,500.
    *   **Risk Management:**
        *   Instead of hardcoding a max daily loss, the **Optimization Loop** itself will penalize strategies with high daily variance.
        *   Strategies that hit the full trailing drawdown in a single day will naturally fail the "Survival" metric.
    *   **Metric:** "Survival Rate" (Probability of surviving 365 days) and "Sharpe Ratio" (Risk-adjusted return).

### 1.2 Engine Control Mechanism
*   Implement file-based state management (`engine/state/status.json`).
*   The engine loop checks this file before every backtest.
*   **Status Fields:**
    *   `running` (bool): Master switch.
    *   `current_task`: Description of current action.
    *   `last_update`: Timestamp.

## 🔌 Phase 2: API & Export Capabilities

### 2.1 Engine Control Endpoints
*   `GET /api/engine/status`
*   `POST /api/engine/start`
*   `POST /api/engine/stop`

### 2.2 robust NinjaScript Export
Leverage existing best practices from `quant-analysis` and `prop-firm-success` to generate production-ready NinjaScript.

*   **Source:** Adapt `NinjaScriptGenerator.py` logic.
*   **Templates:** Use `NinjaScriptSnippets.md` patterns for:
    *   `OnStateChange`: Correct defaults (`Calculate.OnBarClose`, `Slippage=2`).
    *   `OnBarUpdate`: Proper entry/exit signal handling.
    *   **Apex Guardrails:** Auto-inject code for Trailing Drawdown alerts and Daily Loss limits (as parameterized properties).
*   **Endpoint:** `GET /api/export/ninjascript/:id` returns a `.cs` file ready for import into NT8.

## 🖥️ Phase 3: Dashboard Redesign

### 3.1 Navigation & Control
*   **Active Page Indicator:** Highlight the current page link in Blue.
*   **Engine Toggle:**
    *   Prominent "Engine On/Off" toggle in the nav bar.
    *   Shows a "Loading/Processing" spinner when active.

### 3.2 Dashboard Page Overhaul
*   **Remove:** Strategy x Instrument Heatmap (too generic).
*   **Add:** "Active Strategies" Monitor.
    *   Loading bar showing current strategies being tested.
*   **Add:** Interactive Performance Chart.
    *   Select a "Winner" from a dropdown.
    *   Visualize Equity Curve.
    *   Toggle between Phase 1 (Sprint), Phase 2 (Consistency), Phase 3 (Long-term) views.

### 3.3 Apex Page Improvements
*   **Sortable Leaderboard:**
    *   Clickable headers to sort by Pass Rate, Avg Days, Sharpe, Drawdown, Score.
*   **Download Options:**
    *   [📄 CSV] Trade Data
    *   [💻 CS] NinjaScript Strategy (Auto-generated)
    *   [📝 MD] Strategy Report
    *   [🐍 PY] Python Reproduction Script

## 📅 Execution Order
1.  **Engine Logic:** Update `apex.py` with new Phase definitions (removing Phase 1 day limit, refining Phase 3 logic).
2.  **API/Control:** Build the `status.json` control loop and API endpoints.
3.  **Generator:** Build the NinjaScript generation module using the researched templates.
4.  **Dashboard:** Implement the UI redesign (Nav, Toggle, Charts, Apex Table).
