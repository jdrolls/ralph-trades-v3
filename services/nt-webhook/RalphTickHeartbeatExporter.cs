// RalphTickHeartbeatExporter.cs — NinjaTrader 8 AddOn (issue #571 Ask #2)
//
// SETUP (one time):
//   1. Set AUTH_TOKEN below to the value of RALPH_NT_WEBHOOK_TOKEN from
//      ralph-live:~/live/ralph-trades-v3/services/nt-webhook/.env
//   2. Copy this file to:
//      %USERPROFILE%\Documents\NinjaTrader 8\bin\Custom\AddOns\RalphTickHeartbeatExporter.cs
//   3. In NinjaScript Editor press F5 to compile, then restart NinjaTrader.
//      AddOns auto-load on startup — no Tools menu enable step required.
//
// WHAT IT DOES (stale-fill PREVENTION):
//   - Sibling of RalphFillsExporter.cs. Where that addon exports FILLS, this one
//     exports a per-instrument market-data LIVENESS heartbeat so the executor can
//     detect a FROZEN NT feed BEFORE a stale fill is booked.
//   - Subscribes to the current Ralph contract set immediately at startup, then
//     discovers additional instruments from each account's existing positions /
//     orders and from future ExecutionUpdate / OrderUpdate events. The startup
//     seeds are deliberate: after an NT restart there may be no open position or
//     new order for hours, and an empty subscription set would make the detector
//     silently blind during exactly that window.
//   - For each discovered instrument, subscribes to Level-1 market data and tracks
//     the timestamp of the most recent tick (last_tick_utc = the TICK'S OWN feed
//     time, not arrival time — a feed that replays a stale tick has a frozen tick
//     time even while updates keep arriving, so this catches BOTH "no updates" and
//     "stale-tick replay" freeze modes).
//   - Every HEARTBEAT_INTERVAL (15s) POSTs {instrument, last_tick_utc, tick_count,
//     source} to ralph-live:8900/tick_heartbeat over Tailscale (same Bearer secret
//     as /fills). Primary uses MagicDNS; falls back to the Tailscale IP.
//
// WHY (2026-06-10 / 2026-06-11 incidents): the NT sim-master GC feed froze while
//   the broker kept trading, so fills returned a stale frozen price. #564's
//   round-trip detector flags the SYMPTOM after booking and a corrupted booking
//   can even blind it (#577). The NT tick CLOCK is the signal a corrupted booking
//   cannot mask.
//
// OBSERVE-ONLY: this addon only EXPORTS liveness. The executor decides staleness
//   (NT tick old while IBKR live) and fires an observe-only alarm; nothing here or
//   in the first executor cut gates/disables a trade.
//
// DEPLOY NOTES:
//   - Do not commit AUTH_TOKEN to git. Fill in the token locally before saving to
//     the NT machine. After any code change: F5 in NinjaScript Editor, restart NT.
//   - DEFERRED VERIFICATION (#571 ISC-DV1): compile on nt-windows + confirm a live
//     stale event fires the executor alarm needs a Windows recompile + a live
//     market window. Until then nt_tick_heartbeats is empty and the executor's
//     fail-safe (missing heartbeat == unknown, never stale) means ZERO false alarms.

#region Using declarations
using System;
using System.Collections.Generic;
using System.Globalization;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using NinjaTrader.Cbi;
using NinjaTrader.Data;
using NinjaTrader.NinjaScript;
using Newtonsoft.Json;
#endregion

namespace NinjaTrader.NinjaScript.AddOns
{
    public class RalphTickHeartbeatExporter : AddOnBase
    {
        // ── Configuration ──────────────────────────────────────────────────────
        // Bump ADDON_VERSION on every recompile so the deploy step can visually
        // confirm the new DLL loaded (look for the version string in NT Output).
        private const string ADDON_VERSION = "v2026-07-14-issue571-restart-seeds";
        // TODO: replace with value of RALPH_NT_WEBHOOK_TOKEN from ralph-live .env
        private const string AUTH_TOKEN       = "REPLACE_WITH_RALPH_NT_WEBHOOK_TOKEN";
        private const string HEARTBEAT_PRIMARY  = "http://ralph-live:8900/tick_heartbeat";
        private const string HEARTBEAT_FALLBACK = "http://100.92.182.40:8900/tick_heartbeat";
        // ───────────────────────────────────────────────────────────────────────

        // Heartbeat push cadence — POST every tracked instrument's latest tick time.
        private static readonly TimeSpan HEARTBEAT_INTERVAL = TimeSpan.FromSeconds(15);

        // Restart-safe early-subscribe list of the contracts used by currently
        // enabled Ralph live/bench seats. Keep these in NT FullName form and update
        // them during contract roll. Event + account-state discovery below remains
        // the fallback for newly enabled or newly rolled instruments, but it cannot
        // protect the pre-first-order window after a clean NT restart by itself.
        private static readonly string[] SEED_INSTRUMENTS = new string[]
        {
            "ES SEP26",
            "GC AUG26",
            "M2K SEP26",
            "MES SEP26",
            "MGC AUG26",
            "MNQ SEP26",
            "NQ SEP26",
            "PL OCT26",
            "RTY SEP26",
            "SI SEP26",
            "UB SEP26",
            "YM SEP26",
        };

        private HttpClient _http;
        private readonly HashSet<Account> _subscribed = new HashSet<Account>();

        // Per-instrument (FullName) tick liveness state.
        private class TickState
        {
            public DateTime LastTickUtc;   // the tick's OWN feed time (frozen-feed signal)
            public long CountSinceHeartbeat;
        }
        private readonly Dictionary<string, TickState> _ticks =
            new Dictionary<string, TickState>(StringComparer.OrdinalIgnoreCase);
        private readonly object _tickLock = new object();

        // Instruments whose MarketData.Update we've already hooked (FullName).
        private readonly HashSet<string> _mdSubscribed =
            new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        // Keep a reference to each subscribed Instrument so we can unhook on Terminate.
        private readonly Dictionary<string, Instrument> _mdInstruments =
            new Dictionary<string, Instrument>(StringComparer.OrdinalIgnoreCase);
        private readonly object _mdLock = new object();

        private Timer _heartbeatTimer;

        // ── AddOn lifecycle ────────────────────────────────────────────────────

        protected override void OnStateChange()
        {
            if (State == State.SetDefaults)
            {
                Name        = "RalphTickHeartbeatExporter";
                Description = "POSTs a per-instrument market-data liveness heartbeat to ralph-live:8900/tick_heartbeat (stale-fill prevention, #571)";
            }
            else if (State == State.Configure)
            {
                _http = new HttpClient { Timeout = TimeSpan.FromSeconds(10) };
                _http.DefaultRequestHeaders.Authorization =
                    new AuthenticationHeaderValue("Bearer", AUTH_TOKEN);

                // First heartbeat 30s after init so subscriptions can populate.
                _heartbeatTimer = new Timer(
                    _ => SafeFireHeartbeats(),
                    null,
                    TimeSpan.FromSeconds(30),
                    HEARTBEAT_INTERVAL);

                // Subscribe to accounts as they come online (mirrors RalphFillsExporter).
                Account.AccountStatusUpdate += OnAccountStatusUpdate;
                Log($"Configure complete version={ADDON_VERSION} — waiting for accounts");
            }
            else if (State == State.Active)
            {
                lock (Account.All)
                {
                    foreach (Account acct in Account.All)
                    {
                        TrySubscribeAccount(acct);
                        DiscoverExistingAccountInstruments(acct);
                    }
                }
                // Early-subscribe any seed instruments.
                foreach (string full in SEED_INSTRUMENTS)
                    TrySubscribeInstrumentByName(full);
                Log($"Active — subscribed to {_subscribed.Count} account(s), {_mdSubscribed.Count} market-data instrument(s)");
            }
            else if (State == State.Terminated)
            {
                Account.AccountStatusUpdate -= OnAccountStatusUpdate;
                lock (_subscribed)
                {
                    foreach (Account acct in _subscribed)
                    {
                        acct.ExecutionUpdate -= OnAccountExecution;
                        acct.OrderUpdate     -= OnAccountOrder;
                    }
                    _subscribed.Clear();
                }
                lock (_mdLock)
                {
                    foreach (var kv in _mdInstruments)
                    {
                        try { kv.Value.MarketData.Update -= OnMarketData; }
                        catch (Exception ex) { Log($"MD_UNSUB_FAILED instrument={kv.Key} err={ex.Message}"); }
                    }
                    _mdInstruments.Clear();
                    _mdSubscribed.Clear();
                }
                _heartbeatTimer?.Dispose();
                _heartbeatTimer = null;
                _http?.Dispose();
                _http = null;
                Log("Terminated — all subscriptions removed");
            }
        }

        // ── Account subscription (discovery source) ───────────────────────────

        private void OnAccountStatusUpdate(object sender, AccountStatusEventArgs e)
        {
            TrySubscribeAccount(e.Account);
            // Account collections are populated/refreshed as the broker connection
            // comes online. Re-scan on every status update even when event handlers
            // were already attached earlier in the AddOn lifecycle.
            DiscoverExistingAccountInstruments(e.Account);
        }

        private void TrySubscribeAccount(Account acct)
        {
            if (acct == null) return;
            lock (_subscribed)
            {
                if (_subscribed.Add(acct))
                {
                    // Discover the instruments Ralph trades from order + fill events.
                    acct.ExecutionUpdate += OnAccountExecution;
                    acct.OrderUpdate     += OnAccountOrder;
                    Log($"Subscribed account={acct.Name}");
                }
            }
        }

        private void OnAccountExecution(object sender, ExecutionEventArgs e)
        {
            try { TrySubscribeInstrument(e.Execution?.Instrument); }
            catch (Exception ex) { Log($"EXEC_DISCOVER_FAILED err={ex.Message}"); }
        }

        private void OnAccountOrder(object sender, OrderEventArgs e)
        {
            try { TrySubscribeInstrument(e.Order?.Instrument); }
            catch (Exception ex) { Log($"ORDER_DISCOVER_FAILED err={ex.Message}"); }
        }

        private void DiscoverExistingAccountInstruments(Account acct)
        {
            if (acct == null) return;

            int orderCount = 0;
            int positionCount = 0;
            try
            {
                lock (acct.Orders)
                {
                    foreach (Order order in acct.Orders)
                    {
                        if (order?.Instrument == null) continue;
                        TrySubscribeInstrument(order.Instrument);
                        orderCount++;
                    }
                }
            }
            catch (Exception ex)
            {
                Log($"ORDER_SNAPSHOT_DISCOVER_FAILED account={acct.Name} err={ex.Message}");
            }

            try
            {
                lock (acct.Positions)
                {
                    foreach (Position position in acct.Positions)
                    {
                        if (position?.Instrument == null) continue;
                        TrySubscribeInstrument(position.Instrument);
                        positionCount++;
                    }
                }
            }
            catch (Exception ex)
            {
                Log($"POSITION_SNAPSHOT_DISCOVER_FAILED account={acct.Name} err={ex.Message}");
            }

            if (orderCount > 0 || positionCount > 0)
            {
                Log($"ACCOUNT_SNAPSHOT_DISCOVERED account={acct.Name} orders={orderCount} positions={positionCount}");
            }
        }

        // ── Market-data subscription + tick tracking ──────────────────────────

        private void TrySubscribeInstrumentByName(string fullName)
        {
            if (string.IsNullOrWhiteSpace(fullName)) return;
            try
            {
                Instrument inst = Instrument.GetInstrument(fullName);
                if (inst == null)
                {
                    Log($"MD_SEED_UNRESOLVED instrument={fullName}");
                    return;
                }
                TrySubscribeInstrument(inst);
            }
            catch (Exception ex) { Log($"MD_SEED_FAILED instrument={fullName} err={ex.Message}"); }
        }

        private void TrySubscribeInstrument(Instrument inst)
        {
            if (inst == null) return;
            string full = inst.FullName;
            if (string.IsNullOrEmpty(full)) return;

            lock (_mdLock)
            {
                if (!_mdSubscribed.Add(full))
                    return;   // already subscribed
                try
                {
                    inst.MarketData.Update += OnMarketData;
                    _mdInstruments[full] = inst;
                    Log($"MD_SUBSCRIBED instrument={full}");
                }
                catch (Exception ex)
                {
                    _mdSubscribed.Remove(full);
                    Log($"MD_SUBSCRIBE_FAILED instrument={full} err={ex.Message}");
                }
            }
        }

        private void OnMarketData(object sender, MarketDataEventArgs e)
        {
            try
            {
                // Only trade ticks (Last) move the liveness clock. Bid/Ask churn can
                // continue on a stale feed; a printed trade is the true liveness proof.
                if (e.MarketDataType != MarketDataType.Last) return;

                string full = e.Instrument?.FullName;
                if (string.IsNullOrEmpty(full)) return;

                // The tick's OWN feed time (NT clock = UTC, per RalphFillsExporter).
                // Using the tick time (not arrival time) catches a feed that replays
                // a stale tick — arrival advances but the tick time stays frozen.
                DateTime tickUtc = DateTime.SpecifyKind(e.Time, DateTimeKind.Utc);

                lock (_tickLock)
                {
                    if (!_ticks.TryGetValue(full, out TickState st))
                    {
                        st = new TickState();
                        _ticks[full] = st;
                    }
                    // Monotonic: never move the clock backward on an out-of-order tick.
                    if (tickUtc > st.LastTickUtc)
                        st.LastTickUtc = tickUtc;
                    st.CountSinceHeartbeat += 1;
                }
            }
            catch (Exception ex)
            {
                // Never let a market-data error propagate onto NT's event thread.
                Log($"MD_HANDLER_FAILED err={ex.Message}");
            }
        }

        // ── Heartbeat push (runs on timer thread) ─────────────────────────────

        private void SafeFireHeartbeats()
        {
            try { FireHeartbeats(); }
            catch (Exception ex) { Log($"HEARTBEAT_TICK_FAILED err={ex.Message}"); }
        }

        private void FireHeartbeats()
        {
            // Snapshot + reset the per-heartbeat tick counter under lock.
            List<KeyValuePair<string, TickState>> rows;
            lock (_tickLock)
            {
                rows = new List<KeyValuePair<string, TickState>>(_ticks.Count);
                foreach (var kv in _ticks)
                {
                    rows.Add(new KeyValuePair<string, TickState>(
                        kv.Key,
                        new TickState
                        {
                            LastTickUtc          = kv.Value.LastTickUtc,
                            CountSinceHeartbeat  = kv.Value.CountSinceHeartbeat,
                        }));
                    kv.Value.CountSinceHeartbeat = 0;  // reset window count
                }
            }

            if (rows.Count == 0)
            {
                Log("HEARTBEAT_TICK no_instruments_tracked");
                return;
            }

            int posted = 0;
            foreach (var kv in rows)
            {
                string full = kv.Key;
                TickState st = kv.Value;

                // Skip instruments that have never produced a Last tick — no
                // liveness clock to report (LastTickUtc == default/MinValue). The
                // executor's fail-safe treats a missing heartbeat as unknown, so
                // withholding it is correct (don't ship a MinValue timestamp).
                if (st.LastTickUtc == DateTime.MinValue)
                    continue;

                string lastTickIso = DateTime.SpecifyKind(st.LastTickUtc, DateTimeKind.Utc)
                    .ToString("o", CultureInfo.InvariantCulture);

                var payload = JsonConvert.SerializeObject(new Dictionary<string, object>
                {
                    ["instrument"]    = full,
                    ["last_tick_utc"] = lastTickIso,
                    ["tick_count"]    = st.CountSinceHeartbeat,
                    ["source"]        = "nt_marketdata",
                });

                long startMs = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
                Task.Run(async () => await PostHeartbeatAsync(payload, full, startMs).ConfigureAwait(false));
                posted++;
            }

            Log($"HEARTBEAT_TICK posted={posted} tracked={rows.Count} version={ADDON_VERSION}");
        }

        private async Task PostHeartbeatAsync(string json, string instrument, long startMs)
        {
            string url = HEARTBEAT_PRIMARY;
            try
            {
                var content  = new StringContent(json, Encoding.UTF8, "application/json");
                var response = await _http.PostAsync(url, content).ConfigureAwait(false);
                long ms      = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() - startMs;
                Log($"HEARTBEAT_POSTED instrument={instrument} status={(int)response.StatusCode} latency={ms}ms url={url}");
                return;
            }
            catch (Exception ex)
            {
                Log($"HEARTBEAT_POST_RETRY instrument={instrument} primary_err={ex.Message} trying fallback");
            }

            url = HEARTBEAT_FALLBACK;
            try
            {
                var content  = new StringContent(json, Encoding.UTF8, "application/json");
                var response = await _http.PostAsync(url, content).ConfigureAwait(false);
                long ms      = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() - startMs;
                Log($"HEARTBEAT_POSTED(fallback) instrument={instrument} status={(int)response.StatusCode} latency={ms}ms url={url}");
            }
            catch (Exception ex)
            {
                Log($"HEARTBEAT_POST_FAILED instrument={instrument} err={ex.Message} — heartbeat dropped");
            }
        }

        // ── Helpers ───────────────────────────────────────────────────────────

        private static void Log(string msg) =>
            NinjaTrader.Code.Output.Process($"[RalphTickHeartbeatExporter] {msg}", PrintTo.OutputTab1);
    }
}
