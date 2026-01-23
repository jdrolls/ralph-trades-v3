# AI Agent Onboarding - Ralph Trades V3
 
 **Purpose:** This document provides a complete briefing for an AI agent (like Claude, GPT-4, etc.) to understand the Ralph Trades V3 project and continue development from the current state.
 
 ---
 
 ## Project Context
 
 You are working on **Ralph Trades V3**, a self-learning strategy discovery engine for futures trading that uses machine learning to find profitable strategies and validates them against Apex Trader Funding evaluation criteria.
 
 ### Current Version
 **3.2.0 (Apex Edition)** - Apex Phase 1/2/3 Logic, Engine Control, Export Tools
 
 ### Your Role
 You are the Lead Developer/Architect. Your immediate tasks are:
 1.  Implement Phase 4: Real Backtest Integration (DataBento)
 2.  Maintain the production environment on VPS `dora`
 3.  Refine strategy logic based on performance metrics
 
 ---
 
 ## Quick Start (First 5 Minutes)
 
 ### 1. Read These Files (In Order)
 ```bash
 # Essential reading (15 minutes total)
 1. ~/live/ralph-trades-v3/docs/PROJECT_OVERVIEW.md    # 7 min - Architecture and concepts
 2. ~/live/ralph-trades-v3/docs/APEX_INTEGRATION.md    # 5 min - Apex logic details
 3. ~/live/ralph-trades-v3/README.md                   # 3 min - Quick reference
 ```
 
 ### 2. Understand Current State
 - **Code:** All in `~/live/ralph-trades-v3/`
 - **Status:** V3.2.0 deployed and running
 - **VPS:** Services controlled via Systemd (`ralph-api`, `ralph-dashboard`)
 - **Data:** Currently using **MOCK DATA** (random generation). Moving to REAL DATA is the next milestone.
 
 ### 3. Key Components
 - **Engine:** Python loop, file-based status control (`engine/state/status.json`)
 - **Apex Logic:** `engine/src/core/apex.py` (Phase 1=Sprint, Phase 2=PA, Phase 3=Survival)
 - **API:** Bun/Hono (`api/src/index.ts`)
 - **Dashboard:** Next.js (`dashboard/src/app/page.tsx`)
 
 ---
 
 ## System Architecture
 
 ```
 ┌─────────────────────────────────────────────────────────┐
 │  RALPH V3.2: ML-Powered Strategy Discovery Engine      │
 ├─────────────────────────────────────────────────────────┤
 │                                                         │
 │  ENGINE (Python)  →  API (Bun)  →  DASHBOARD (Next.js) │
 │       ↓                                                 │
 │  PostgreSQL (12 tables, 4 views)                       │
 │                                                         │
 │  KEY INNOVATION: Apex Phase Simulator                  │
 │  • Phase 1 (Sprint): 1-day pass, speed focus           │
 │  • Phase 2 (PA): Consistency, 8-day min                │
 │  • Phase 3 (Income): Survival, 365-day test            │
 │                                                         │
 └─────────────────────────────────────────────────────────┘
 ```
 
 ---
 
 ## Development Workflow
 
 ### 1. Make Changes Locally
 ```bash
 cd ~/live/ralph-trades-v3
 # Edit files
 ```
 
 ### 2. Test Locally
 ```bash
 # Engine
 cd engine
 source .venv/bin/activate
 python3 -m src.main
 
 # API
 cd api
 bun run src/index.ts
 
 # Dashboard
 cd dashboard
 npm run dev
 ```
 
 ### 3. Commit and Push
 ```bash
 git add .
 git commit -m "feat: description"
 git push
 ```
 
 ### 4. Deploy to VPS
 ```bash
 # Sync code
 rsync -avz --exclude 'node_modules' --exclude '.venv' --exclude '.next' ~/live/ralph-trades-v3/ dora:~/live/ralph-trades-v3/
 
 # Restart services
 ssh dora "cd ~/live/ralph-trades-v3 && bash scripts/restart_all.sh"
 ```
 
 ---
 
 ## Troubleshooting
 
 ### Engine Not Running
 ```bash
 tail -50 /tmp/ralph-engine.log
 # Check if paused
 curl http://localhost:4000/api/engine/status
 ```
 
 ### API Error 500
 ```bash
 tail -f /tmp/ralph-api.log
 ```
 
 ---
 
 ## Your First Prompt
 
 When you're ready to start Phase 4 (Real Data), use this prompt:
 
 ```
 I'm starting Phase 4 of Ralph Trades V3.
 
 Current state:
 - V3.2.0 (Apex Logic Complete)
 - Engine running on Mock Data
 
 Goal: Integrate DataBento for real historical backtesting.
 
 Please help me create a plan to:
 1. Set up DataBento client in `engine/src/data`
 2. Download historical tick data for NQ/ES
 3. Replace the mock generator in `run_backtest` with real data feed.
 ```
