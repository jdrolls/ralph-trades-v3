# Issue #1977 — QM tick-clock liveness, 2026-09-18

## Disposition

The post-market signal was real, but its original description was incomplete.
All four legs used the last heartbeat that had reached the database by fill time,
and that heartbeat carried a `last_tick_utc` more than five minutes old. The
affected contract was `QM OCT26`, exported by `source=nt_marketdata` from the
NinjaTrader connection `provider=IBKR`.

The source heartbeat payloads also carried current, valid bid/ask snapshots.
NinjaTrader and the exporter were therefore alive. Production webhook logs show
the downstream gap: the 15-second fleet burst repeatedly exceeded the telemetry
lane and returned HTTP 503 `telemetry_capacity`, while the exporter treated every
HTTP status as a successful post and did not retry.

## Exact affected fills and Last-trade intervals

| Sim master | Fill (UTC) | Last tick visible to the audit | Tick age at fill | Next source tick | Full no-Last interval |
|---|---:|---:|---:|---:|---:|
| `SimRalph-105` | 13:51:35.310801 | 13:45:42.600 | 352.711s | 13:51:14.375 | 331.775s |
| `SimRalph-105` | 14:16:14.732061 | 14:10:22.957 | 351.775s | 14:16:27.579 | 364.622s |
| `SimRalph-98` | 18:51:47.780104 | 18:44:05.750 | 462.030s | 18:51:46.809 | 461.059s |
| `SimRalph-105` | 20:01:13.838677 | 19:52:35.218 | 518.621s | 20:01:14.853 | 519.635s |

For the first and third rows, the source tick had already advanced before the
fill, but the heartbeat carrying it arrived after the fill (13:53:06 and
18:53:30 respectively). The other two fills occurred 12.847s and 1.014s before
the next Last trade. Fresh quote timestamps and nonzero quote counts continued
through every interval. This rules out a frozen NinjaTrader process or database
consumer and identifies a combination of naturally sparse QM Last trades and
lossy downstream heartbeat delivery.

Two additional QM fills were correctly left uncovered by the audit. They remain
uncertain; this fix does not reclassify them as clean.

## Fix and guardrail

- The addon sends each captured fleet heartbeat batch sequentially off the NT
  timer thread, avoiding the burst that overflowed the webhook telemetry lane.
- Non-2xx responses now fail the primary attempt and exercise the existing
  fallback path; a second failure is logged as a dropped heartbeat.
- Live stale-tick alerts and post-market findings name the exact contract,
  exporter source, and owning provider. Audit detail also shows heartbeat age
  and whether a valid quote snapshot was present.
- Detection thresholds, persistence, findings, and the armed entry-gate scope
  are unchanged. In particular, QM is not added to the blocking gate: sparse
  Last trades are normal for this contract, and widening that gate from its
  evidence-backed `GC,MGC` scope would create phantom entry suppression.

## Healthy-session evidence

The same 2026-09-18 QM session demonstrates recovery and an advancing source
clock: `last_tick_utc` advanced through 20:01:14, 20:08:22, 20:10:26 and later,
with current bid/ask snapshots throughout. After deployment, the operational
proof is a market-open session with near-15-second QM heartbeat receipts, no
`telemetry_capacity` drops attributable to the tick-heartbeat fleet burst, and
advancing `last_tick_utc` when QM Last trades occur.


## 2026-09-30 deployment re-evaluation

The issue remains relevant. The live source-parity probe against merged `origin/main`
reported exactly one drift: `RalphTickHeartbeatExporter.cs` was still
`v2026-08-17-issue1592-ibkr-quote-certification`. The fills exporter separately passed
source, compiled-assembly, and running-process checks. The Linux checkout matched main
and the live executor and user-level webhook services were active.

Read-only production telemetry at 13:12 UTC showed `QM NOV26`, `source=nt_marketdata`,
`provider=IBKR`, with 47 receipts and 44 distinct Last-trade clocks in the preceding hour
(the observed rows span 12:46:24–13:12:10 UTC). This demonstrates current advancement,
but cannot establish that the still-unloaded backpressure fix is live.

The deployment also had a credential/parity contradiction: the repo heartbeat source
contained a placeholder while the Windows copy contained a locally substituted credential.
Substitution during deployment would continue to fail exact source parity. The follow-up
moves heartbeat authentication to the Windows User environment, disables all exporter
subscriptions when configuration is missing, and adds `--addon tick-heartbeat` compiled
and running checks. The version is `v2026-09-30-issue1977-runtime-receipt`. A nonsecret startup receipt
binds readiness to the running NinjaTrader PID, start time, and successful AddOn
configuration; setting the User credential after process startup cannot satisfy it.

The documented typed lifecycle executor is still unavailable. This change adds no NT
lifecycle authority, deploy trigger, or unattended production DB writer. The required
terminal evidence remains the attended closed-market copy/compile/restart and subsequent
open-market heartbeat receipts described in `docs/NT_ADDON_DEPLOY.md`.
