# Bench Seed Log — Heartbeat Audit Trail

**Purpose:** Per design ISA ISC-48, every bench seat (existing dark `SimRalph-N` OR newly-provisioned `SimRalph-21..30`) must pass a 24h heartbeat probe before the bench pipeline is allowed to consume it. This log records the probe outcome per seat.

**Update protocol:** append a section per seat; do NOT delete. Heartbeat-fail outcomes flip `sim_accounts.role` from `bench` to `retired` (recorded here for traceability).

---

## Currently-Dark SimRalph-N — Historical Investigation Required

These were dark as of probe 2026-05-15. Before F2 enrolls any of them, investigate WHY they were dark.

### SimRalph-2
- **History:** _TO INVESTIGATE_ — `git log -p engine/migrations/ | grep -A5 -B5 'SimRalph-2'` + `SELECT * FROM live_strategies WHERE sim_account_id = 2`
- **Status:** PENDING heartbeat
- **Heartbeat outcome:** _not yet probed_

### SimRalph-12
- **History:** _TO INVESTIGATE_
- **Status:** PENDING heartbeat
- **Heartbeat outcome:** _not yet probed_

### SimRalph-13
- **History:** _TO INVESTIGATE_
- **Status:** PENDING heartbeat
- **Heartbeat outcome:** _not yet probed_

### SimRalph-14
- **History:** _TO INVESTIGATE_
- **Status:** PENDING heartbeat
- **Heartbeat outcome:** _not yet probed_

### SimRalph-15
- **History:** _TO INVESTIGATE_
- **Status:** PENDING heartbeat
- **Heartbeat outcome:** _not yet probed_

### SimRalph-16
- **History:** _TO INVESTIGATE_
- **Status:** PENDING heartbeat
- **Heartbeat outcome:** _not yet probed_

### SimRalph-17
- **History:** _TO INVESTIGATE_
- **Status:** PENDING heartbeat
- **Heartbeat outcome:** _not yet probed_

### SimRalph-18
- **History:** _TO INVESTIGATE_
- **Status:** PENDING heartbeat
- **Heartbeat outcome:** _not yet probed_

### SimRalph-19
- **History:** _TO INVESTIGATE_
- **Status:** PENDING heartbeat
- **Heartbeat outcome:** _not yet probed_

---

## New SimRalph-21..30 — Awaiting Jonathan Provisioning + 24h Heartbeat

Will be populated AFTER Jonathan completes F8-RUNBOOK.md steps and provides CSV.

### SimRalph-21
- **Provisioned:** _pending_
- **tradovate_account_id:** _pending_
- **Heartbeat strategy:** _e.g., donchian CL 15m_
- **Heartbeat window:** _T → T+24h_
- **Heartbeat outcome:** _not yet probed_

### SimRalph-22
- Same skeleton — populate on provisioning.

### SimRalph-23
- Same skeleton — populate on provisioning.

### SimRalph-24
- Same skeleton — populate on provisioning.

### SimRalph-25
- Same skeleton — populate on provisioning.

### SimRalph-26
- Same skeleton — populate on provisioning.

### SimRalph-27
- Same skeleton — populate on provisioning.

### SimRalph-28
- Same skeleton — populate on provisioning.

### SimRalph-29
- Same skeleton — populate on provisioning.

### SimRalph-30
- Same skeleton — populate on provisioning.

---

## Hard-Stop Triggers

- ≥3 of 10 new seats fail heartbeat in same window → STOP F8, escalate to Jonathan (CrossTrade/NT API issue).
- Any seat exhibits quarantine events during heartbeat → flip `role='retired'`, record here, surface to Jonathan.
- Any seat shows zero fills despite enabled strategy → likely CT pipe broken; STOP that seat, investigate.
