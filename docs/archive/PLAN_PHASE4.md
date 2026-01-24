# Phase 4: Real Backtest Integration (DataBento)

## 🎯 Objective
Replace the current mock data generator in `RalphEngine` with a high-fidelity historical backtesting engine using existing DataBento parquet files.

## 🧹 Step 0: Data Audit & Cleanup (IMMEDIATE)

### 0.1 Cleanup Junk Data
*   **Stop Engine:** Ensure `RalphEngine` is not running.
*   **Database Truncate:** Clear `runs`, `winners`, `heatmap_data` tables (all current data is random noise).
*   **Filesystem Cleanup:** Delete all CSVs in `engine/data/trades/`.

### 0.2 Data Audit
*   **Source:** `~/vault/Trading/data/cache/`
*   **Existing Files:**
    *   `NQ.c.0.parquet`, `MNQ.c.0.parquet` (NASDAQ)
    *   `ES.c.0.parquet`, `MES.c.0.parquet` (S&P 500)
    *   `CL.c.0.parquet` (Crude Oil)
    *   `GC.c.0.parquet` (Gold)
    *   `YM.c.0.parquet` (Dow)
    *   `RTY.HOT.parquet` (Russell 2000)
*   **Action:** Verify these files contain `ohlcv-1m` data and are loadable.

## 🛠️ Step 1: Data Infrastructure

### 1.1 Data Loader
*   **Location:** `engine/src/data/loader.py`
*   **Purpose:** Load and normalize parquet files from the Vault cache.
*   **Logic:**
    *   Read parquet file.
    *   Normalize columns (Open, High, Low, Close, Volume).
    *   Handle timezone (UTC).
    *   Return `pd.DataFrame` ready for backtesting.

### 1.2 DataBento Client (Gap Filling)
*   **Location:** `engine/src/data/databento_client.py`
*   **Purpose:** Fetch new data if cache is stale or missing.
*   **Config:** Use `env_loader.py` logic to find API key and cache path.

## ⚙️ Step 2: Backtest Engine Core

### 2.1 Vectorized Backtester (Fast Mode)
*   **Location:** `engine/src/backtest/vectorized.py`
*   **Library:** Custom NumPy/Pandas implementation (faster than vectorbt for our specific needs).
*   **Logic:**
    *   Take `OHLCV` DataFrame and `Strategy` parameters.
    *   Compute indicators (RSI, EMA, etc.) using `pandas-ta` or `numba`.
    *   Generate entry/exit signals.
    *   Simulate trades with fixed slippage/fees.
    *   Return trade list for Apex Simulator.

## 🔄 Step 3: Engine Integration

### 3.1 Modify `run_backtest`
*   **Update `engine/src/main.py`**:
    *   **Load Data:** Call `DataLoader.get_data(instrument)`.
    *   **Execute:** Call `VectorizedBacktester.run(data, params)`.
    *   **Result:** Pass real trade list to `ApexPhaseSimulator`.

## 📅 Execution Order

1.  **Cleanup:** Execute `scripts/cleanup_mock_data.sh`.
2.  **Data Loader:** Implement `engine/src/data/loader.py`.
3.  **Backtester:** Implement `engine/src/backtest/vectorized.py`.
4.  **Integration:** Wire it all up in `engine/src/main.py`.
5.  **Restart:** Start the engine and watch it learn from *real* history.
