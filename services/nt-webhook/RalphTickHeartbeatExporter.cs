// RalphTickHeartbeatExporter.cs — NinjaTrader 8 AddOn (issue #571 Ask #2)
//
// SETUP (one time):
//   1. Set the Windows User environment variable RALPH_NT_WEBHOOK_TOKEN to the
//      value of ralph-live:~/live/ralph-trades-v3/services/nt-webhook/.env.
//      NinjaTrader must be restarted after provisioning so it sees the value.
//   2. Copy this file to:
//      %USERPROFILE%\Documents\NinjaTrader 8\bin\Custom\AddOns\RalphTickHeartbeatExporter.cs
//   3. In NinjaScript Editor press F5 to compile, then restart NinjaTrader.
//      AddOns auto-load on startup — no Tools menu enable step required.
//
// WHAT IT DOES (stale-fill PREVENTION):
//   - Sibling of RalphFillsExporter.cs. Where that addon exports FILLS, this one
//     exports a per-instrument market-data LIVENESS heartbeat so the executor can
//     detect a FROZEN NT feed BEFORE a stale fill is booked.
//   - Discovers the instruments Ralph actually trades from ExecutionUpdate and
//     OrderUpdate (config-free — an instrument appears the moment its first order
//     is placed), plus each SEED_ROOTS root's current front contract (resolved
//     via NT's rollover table at startup and every heartbeat) and the
//     FALLBACK_FRONT_CONTRACTS list. The root list is also extended from
//     ralph-live:8900/tracked_roots (enabled live_strategies roots plus the
//     executor's exact contract for each), fetched off the NT thread at startup
//     and every 15 min; a failed fetch keeps the last-known set (#2156 item 8).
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
// BOUNDED SELF-HEAL (#2115 v2): when a green IBKR connection's active fronts go
//   silent together (a dead-subscription cluster) while a peer still ticks, the
//   addon reconnects that IBKR connection. Decisions live in the pure, unit-tested
//   RalphFeedSelfHeal.HealCore at the bottom of this file. A reconnect obligation
//   is persisted to %LOCALAPPDATA%\RalphNT\feed-self-heal.json BEFORE Disconnect
//   and is honored until the connection is verified green, across reloads.
//   IBKR-only, at most 2 heals per UTC day, main-thread only, events also logged
//   to %LOCALAPPDATA%\RalphNT\feed-self-heal-events.log. Kill switch
//   RALPH_NT_FEED_SELF_HEAL (0/false/off/no) stops NEW heals only.
//
// DEPLOY NOTES:
//   - The token is read only from the Windows User environment at startup. Do not
//     put it in this source file or log it. If it is absent or a placeholder, the
//     exporter logs a configuration error and remains inactive.
//   - After any code change: F5 in NinjaScript Editor, restart NT.
//   - DEFERRED VERIFICATION (#571 ISC-DV1): compile on nt-windows + confirm a live
//     stale event fires the executor alarm needs a Windows recompile + a live
//     market window. Until then nt_tick_heartbeats is empty and the executor's
//     fail-safe (missing heartbeat == unknown, never stale) means ZERO false alarms.

#region Using declarations
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Text;
using System.Text.RegularExpressions;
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
        private const string ADDON_VERSION = "v2026-10-09-issue2115-feed-self-heal-v2";
        private const string AUTH_TOKEN_ENV = "RALPH_NT_WEBHOOK_TOKEN";
        private const bool FEED_SELF_HEAL_ENABLED = true;
        private const string FEED_SELF_HEAL_ENV = "RALPH_NT_FEED_SELF_HEAL";
        private const string HEARTBEAT_PRIMARY  = "http://ralph-live:8900/tick_heartbeat";
        private const string HEARTBEAT_FALLBACK = "http://100.92.182.40:8900/tick_heartbeat";
        // Read-only root list (#2156 item 8): same host, port and Bearer secret.
        private const string TRACKED_ROOTS_PRIMARY  = "http://ralph-live:8900/tracked_roots";
        private const string TRACKED_ROOTS_FALLBACK = "http://100.92.182.40:8900/tracked_roots";
        // ───────────────────────────────────────────────────────────────────────

        // Tracked-roots refresh: every 15 min after a good fetch, 1 min after a
        // failed one, each request bounded to 5s. Never on NT's main thread.
        private static readonly TimeSpan TRACKED_ROOTS_REFRESH_INTERVAL = TimeSpan.FromMinutes(15);
        private static readonly TimeSpan TRACKED_ROOTS_RETRY_INTERVAL = TimeSpan.FromMinutes(1);
        private static readonly TimeSpan TRACKED_ROOTS_TIMEOUT = TimeSpan.FromSeconds(5);
        private const int TRACKED_ROOTS_MAX = 64;
        private const int TRACKED_ROOTS_MAX_BODY_CHARS = 65536;
        // \z, not $: .NET's $ also matches before a trailing newline.
        private static readonly Regex TRACKED_ROOT_RE = new Regex("^[A-Z0-9]{1,4}\\z");
        private static readonly Regex TRACKED_CONTRACT_RE = new Regex("^([A-Z0-9]{1,4}) (0[1-9]|1[0-2])-[0-9]{2}\\z");

        // Heartbeat push cadence — POST every tracked instrument's latest tick time.
        private static readonly TimeSpan HEARTBEAT_INTERVAL = TimeSpan.FromSeconds(15);

        // Self-heal evidence windows: an in-session active front with no
        // Last/Bid/Ask arrival for DEAD_FEED_THRESHOLD is dead; one with an arrival
        // inside FRESH_PEER_MAX_AGE is a fresh peer proving the connection works.
        private static readonly TimeSpan DEAD_FEED_THRESHOLD = TimeSpan.FromMinutes(10);
        private static readonly TimeSpan FRESH_PEER_MAX_AGE = TimeSpan.FromMinutes(2);
        // Every other self-heal threshold (cluster window, cap, retry pacing,
        // verification, obligation age) lives in RalphFeedSelfHeal.HealCore.
        private static readonly HashSet<string> FEED_SELF_HEAL_PROVIDERS =
            new HashSet<string>(new string[] { "IBKR" }, StringComparer.OrdinalIgnoreCase);

        // Restart-safe early-subscribe coverage (#2115, #1977). After a clean NT
        // restart nothing else hooks a contract until an order/position exists,
        // and the executor's stale-tick + fleet-freeze gates then block the very
        // entries that would discover it. So every traded ROOT is resolved to its
        // CURRENT front contract through NT's rollover table at startup and on
        // every heartbeat tick (TrySubscribeInstrument dedups by FullName), which
        // makes each roll self-healing. A hardcoded seed list went stale and left
        // only GC/MGC hooked (2026-10-08: tracked=16 scheduled=2).
        // This list is the floor; /tracked_roots adds any other enabled root at
        // runtime. ZT added 2026-10-09: its bench seats were enabled with no ZT
        // seed, so only ZT SEP26 heartbeated (coverage guard roll_mismatch, #2156).
        private static readonly string[] SEED_ROOTS = new string[]
        {
            "CL", "ES", "GC", "HG", "M2K", "MCL", "MES", "MGC", "MNQ", "MYM", "NG",
            "NQ", "PL", "QM", "RTY", "SI", "UB", "YM", "ZB", "ZF", "ZS", "ZT",
        };

        // Static fallback: the contracts the executor trades as of 2026-10-09, in
        // NT FullName form "ROOT MM-YY". Also used to obtain each root's
        // MasterInstrument for front resolution. Hooked too, so a resolver failure
        // cannot recreate the 2026-10-08 state. A fallback NT's rollover table has
        // already rolled past is skipped at runtime (never seed an expired contract).
        private static readonly string[] FALLBACK_FRONT_CONTRACTS = new string[]
        {
            "CL 11-26", "ES 12-26", "GC 12-26", "HG 12-26", "M2K 12-26",
            "MCL 11-26", "MES 12-26", "MGC 12-26", "MNQ 12-26", "MYM 12-26",
            "NG 11-26", "NQ 12-26", "PL 01-27", "QM 11-26", "RTY 12-26",
            "SI 12-26", "UB 12-26", "YM 12-26", "ZB 12-26", "ZF 12-26",
            "ZS 11-26", "ZT 12-26",
        };

        // Per-root failure keys already logged, so a persistent resolver failure
        // logs once per (root, reason) instead of every 15 seconds.
        private readonly HashSet<string> _seedFailuresLogged =
            new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        private readonly object _seedLock = new object();

        // Last-known /tracked_roots result. Both arrays are replaced wholesale,
        // only by a fully valid response, and never mutated in place. A failed
        // or malformed fetch keeps them; nothing here ever removes a hook.
        private string[] _trackedRoots = new string[0];
        private string[] _trackedContracts = new string[0];
        private double _trackedRootsNextFetchMono;   // MonotonicSeconds(); 0 = due now
        private readonly object _trackedLock = new object();
        private int _trackedRootsFetchInFlight;

        private class TrackedRootsResponse
        {
            public List<TrackedRootEntry> roots;
        }

        private class TrackedRootEntry
        {
            public string root;
            public string nt_contract;
        }

        private HttpClient _http;
        private bool _configured;
        private readonly HashSet<Account> _subscribed = new HashSet<Account>();

        // Per-instrument (FullName) tick liveness state.
        private class TickState
        {
            public DateTime LastTickUtc;   // the Last tick's OWN feed time (frozen-feed signal)
            // Local wall-clock arrival time for any Last/Bid/Ask event. This is
            // intentionally independent of LastTickUtc: self-heal detects a
            // missing subscription, while heartbeat liveness also detects a
            // replayed stale feed timestamp.
            public DateTime LastMarketDataArrivalUtc;
            // Same arrival on the self-heal MONOTONIC clock (seconds, -1 = never).
            // Self-heal detection and verification use only this, so a Windows
            // clock correction cannot fake a dead cluster or a failed recovery.
            public double LastArrivalMono = -1;
            public long CountSinceHeartbeat;

            // Quote evidence is deliberately independent from Last. Thin contracts
            // can have an old Last while their two-sided market remains current.
            public double Bid;
            public double Ask;
            public DateTime BidUtc;
            public DateTime AskUtc;
            public long QuoteCountSinceHeartbeat;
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
        // At most one fleet heartbeat batch may own the send loop. Timer ticks
        // that arrive while it is busy leave the live TickState counters intact;
        // the next snapshot therefore coalesces all intervening ticks instead of
        // queuing stale batches. Per-window counters remain best-effort after a
        // network failure (restoring them after an ambiguous timeout could double
        // count a request the server committed); LastTickUtc remains monotonic and
        // is retained independently in TickState (#1977).
        private int _heartbeatBatchInFlight;
        private int _feedSelfHealEvaluationInFlight;
        private bool _feedSelfHealEnabled;
        private volatile bool _isTerminating;

        private class FeedInstrumentSnapshot
        {
            public string FullName;
            public Instrument Instrument;
            public double LastArrivalMono = -1;   // monotonic seconds, -1 = never
        }

        // #2115 v2 self-heal adapter state. Read and written only on NT's main
        // thread inside EvaluateFeedSelfHeal (serialized by
        // _feedSelfHealEvaluationInFlight); Terminated only sets _isTerminating.
        private RalphFeedSelfHeal.HealMemory _healMemory = new RalphFeedSelfHeal.HealMemory();
        private bool _healStateReadable = true;
        private double _healStartupMono;
        private ConnectOptions _healCapturedOptions;
        private HashSet<string> _healDeadSet;
        private DateTime _healLastOutstandingLogUtc = DateTime.MinValue;
        private DateTime _healLastSuppressLogDay = DateTime.MinValue;
        // Durable-state retry: a failed write stays dirty and is retried every
        // tick; an unreadable file is re-read every tick (#2115 v2 review).
        private bool _healStateDirty;
        private DateTime _healLastStateWriteFailLogUtc = DateTime.MinValue;
        private DateTime _healLastStateReadFailLogUtc = DateTime.MinValue;
        // Monotonic clock for every self-heal duration (wall-clock steps can
        // neither skip nor shorten a deadline).
        private static readonly Stopwatch FEED_SELF_HEAL_MONO = Stopwatch.StartNew();
        // Shared monotonic seconds (also used by the #2156 tracked-roots refresh).
        private static double MonotonicSeconds()
        {
            return FEED_SELF_HEAL_MONO.Elapsed.TotalSeconds;
        }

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
                WriteConfigReceipt(false);

                // The self-heal watchdog, and any reconnect obligation persisted by
                // a previous instance, must run even when the heartbeat exporter is
                // inactive, so its state and timer are set up before the token gate.
                _isTerminating = false;
                _healStartupMono = FEED_SELF_HEAL_MONO.Elapsed.TotalSeconds;
                _healStateReadable = true;
                LoadFeedSelfHealState(); // false => paused; EvaluateFeedSelfHeal retries every tick
                _feedSelfHealEnabled = ReadFeedSelfHealEnabled();
                // First tick 30s after init so subscriptions can populate.
                _heartbeatTimer = new Timer(
                    _ => SafeFireHeartbeats(),
                    null,
                    TimeSpan.FromSeconds(30),
                    HEARTBEAT_INTERVAL);

                string authToken = ReadUserAuthToken();
                if (authToken == null)
                {
                    Log($"Configure blocked version={ADDON_VERSION} — {AUTH_TOKEN_ENV} is absent, empty, or a placeholder in the Windows User environment; exporter inactive");
                    return;
                }

                _http = new HttpClient { Timeout = TimeSpan.FromSeconds(10) };
                _http.DefaultRequestHeaders.Authorization =
                    new AuthenticationHeaderValue("Bearer", authToken);

                // Subscribe to accounts as they come online (mirrors RalphFillsExporter).
                Account.AccountStatusUpdate += OnAccountStatusUpdate;
                _configured = true;
                WriteConfigReceipt(true);
                Log($"Configure complete version={ADDON_VERSION} feed_self_heal_enabled={_feedSelfHealEnabled} — waiting for accounts");
            }
            else if (State == State.Active)
            {
                if (!_configured)
                {
                    Log($"Active blocked version={ADDON_VERSION} — exporter remains inactive because {AUTH_TOKEN_ENV} was not configured");
                    return;
                }

                lock (Account.All)
                {
                    foreach (Account acct in Account.All)
                    {
                        TrySubscribeAccount(acct);
                        DiscoverExistingAccountInstruments(acct);
                    }
                }
                // Early-subscribe every traded root's current front contract.
                EnsureFrontContractSeeds();
                // Start the first /tracked_roots fetch now (background task);
                // the next heartbeat tick hooks whatever it returns.
                MaybeRefreshTrackedRoots();
                Log($"Active — subscribed to {_subscribed.Count} account(s), {_mdSubscribed.Count} market-data instrument(s)");
            }
            else if (State == State.Terminated)
            {
                _isTerminating = true;
                _configured = false;
                _feedSelfHealEnabled = false;
                // Never call a connection API during teardown. A persisted
                // reconnect obligation is resumed by the next AddOn instance.
                if (_healMemory != null && _healMemory.ObligationActive)
                    LogHealEvent($"FEED_SELF_HEAL_TERMINATING obligation_active=true name={_healMemory.ObligationName} resumes_next_instance=true");
                WriteConfigReceipt(false);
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
            DiscoverExistingAccountInstruments(e.Account);
        }

        // On startup or account reconnect, existing orders and positions may already
        // be present before this AddOn can receive a new OrderUpdate/ExecutionUpdate.
        // Subscribe their instruments from independent snapshots so one unavailable
        // collection cannot prevent the other from restoring liveness coverage.
        private void DiscoverExistingAccountInstruments(Account acct)
        {
            if (acct == null) return;

            int orderInstrumentCount = 0;
            int positionInstrumentCount = 0;

            try
            {
                lock (acct.Orders)
                {
                    foreach (Order order in acct.Orders)
                    {
                        if (order?.Instrument == null) continue;
                        TrySubscribeInstrument(order.Instrument);
                        orderInstrumentCount++;
                    }
                }
            }
            catch (Exception ex)
            {
                Log($"ACCOUNT_ORDER_SNAPSHOT_FAILED account={acct.Name} err={ex.Message}");
            }

            try
            {
                lock (acct.Positions)
                {
                    foreach (Position position in acct.Positions)
                    {
                        if (position?.Instrument == null) continue;
                        TrySubscribeInstrument(position.Instrument);
                        positionInstrumentCount++;
                    }
                }
            }
            catch (Exception ex)
            {
                Log($"ACCOUNT_POSITION_SNAPSHOT_FAILED account={acct.Name} err={ex.Message}");
            }

            if (orderInstrumentCount > 0 || positionInstrumentCount > 0)
            {
                Log($"ACCOUNT_SNAPSHOT_DISCOVERED account={acct.Name} orders={orderInstrumentCount} positions={positionInstrumentCount}");
            }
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

        // ── Market-data subscription + tick tracking ──────────────────────────

        // Resolve and hook each root's front contract. Per-root failures are
        // logged once and never stop the remaining roots.
        //
        // NT8 APIs relied on:
        //   Instrument.GetInstrument("ROOT MM-YY")      -> Instrument (null if unknown)
        //   instrument.MasterInstrument                  -> the root's MasterInstrument
        //   MasterInstrument.GetNextExpiry(DateTime.Now) -> contract-month DateTime of
        //       the current front per NT's rollover table (same call the self-heal
        //       uses to decide which contract is the active front)
        // The front FullName is then built as "ROOT MM-YY" from that DateTime.
        //
        // Roots are SEED_ROOTS plus the last-known /tracked_roots set. A root's
        // MasterInstrument comes from its static fallback when it has one, else
        // from the executor contract /tracked_roots returned for it.
        private void EnsureFrontContractSeeds()
        {
            DateTime now = DateTime.Now;
            DateTime currentMonth = new DateTime(now.Year, now.Month, 1);
            string[] trackedRoots;
            string[] trackedContracts;
            lock (_trackedLock)
            {
                trackedRoots = _trackedRoots;
                trackedContracts = _trackedContracts;
            }

            var roots = new List<string>(SEED_ROOTS);
            foreach (string tracked in trackedRoots)
                if (!roots.Contains(tracked))
                    roots.Add(tracked);

            for (int i = 0; i < roots.Count; i++)
            {
                string root = roots[i];
                string fallbackName = FindFallbackContract(root);
                string anchorName = fallbackName ?? FindContractForRoot(trackedContracts, root);
                try
                {
                    Instrument anchor = anchorName == null ? null : Instrument.GetInstrument(anchorName);
                    if (anchor == null || anchor.MasterInstrument == null)
                    {
                        LogSeedFailureOnce(root, "fallback_unresolved", $"MD_SEED_UNRESOLVED root={root} instrument={anchorName}");
                        continue;
                    }

                    // frontExpiry stays MinValue unless NT's rollover table yields
                    // a front. The month check below only rejects a malformed or
                    // stale table; the table itself is the liveness authority.
                    DateTime frontExpiry = DateTime.MinValue;
                    string frontName = null;
                    try
                    {
                        DateTime nextExpiry = anchor.MasterInstrument.GetNextExpiry(now);
                        if (nextExpiry != DateTime.MinValue && nextExpiry >= currentMonth)
                        {
                            frontExpiry = nextExpiry;
                            frontName = root + " " + frontExpiry.ToString("MM-yy", CultureInfo.InvariantCulture);
                        }
                        else
                            LogSeedFailureOnce(root, "no_front_expiry", $"MD_FRONT_RESOLVE_FAILED root={root} err=no_next_expiry");
                    }
                    catch (Exception ex)
                    {
                        LogSeedFailureOnce(root, "front_exception", $"MD_FRONT_RESOLVE_FAILED root={root} err={ex.Message}");
                    }

                    if (frontName != null)
                    {
                        Instrument front = Instrument.GetInstrument(frontName);
                        if (front != null)
                            TrySubscribeInstrument(front);
                        else
                            LogSeedFailureOnce(root, "front_unresolved:" + frontName, $"MD_FRONT_UNRESOLVED root={root} instrument={frontName}");
                    }

                    // Never seed an expired contract (#2156 item 5). A month check
                    // let a fallback through between its last trading day and month
                    // end. NT rolls before the last trading day, so a fallback is
                    // live only if it is not before NT's front: Expiry is the same
                    // value IsActiveFrontInstrument compares with GetNextExpiry.
                    // Only when the rollover table yields nothing does the coarse
                    // month check remain: losing every hook blocks entries (the
                    // 2026-10-08 state), while an expired hook only sits idle.
                    if (fallbackName != null)
                    {
                        bool fallbackLive = frontExpiry != DateTime.MinValue
                            ? anchor.Expiry >= frontExpiry
                            : anchor.Expiry >= currentMonth;
                        if (fallbackLive)
                            TrySubscribeInstrument(anchor);
                        else
                            LogSeedFailureOnce(root, "fallback_expired", $"MD_SEED_SKIPPED_EXPIRED root={root} instrument={fallbackName}");
                    }
                }
                catch (Exception ex)
                {
                    LogSeedFailureOnce(root, "seed_exception", $"MD_SEED_FAILED root={root} err={ex.Message}");
                }
            }

            HookTrackedContracts(trackedContracts);
        }

        // The executor's exact contracts from /tracked_roots. Hooked as well as
        // NT's front, so an NT-vs-executor roll-date disagreement still leaves the
        // contract that actually trades heartbeating (#2156 item 8).
        private void HookTrackedContracts(string[] contracts)
        {
            for (int i = 0; i < contracts.Length; i++)
            {
                string contract = contracts[i];
                try
                {
                    Instrument inst = Instrument.GetInstrument(contract);
                    if (inst != null)
                        TrySubscribeInstrument(inst);
                    else
                        LogSeedFailureOnce(contract, "tracked_unresolved", $"MD_TRACKED_UNRESOLVED instrument={contract}");
                }
                catch (Exception ex)
                {
                    LogSeedFailureOnce(contract, "tracked_exception", $"MD_TRACKED_FAILED instrument={contract} err={ex.Message}");
                }
            }
        }

        private static string FindContractForRoot(string[] contracts, string root)
        {
            string prefix = root + " ";
            foreach (string name in contracts)
                if (name.StartsWith(prefix, StringComparison.Ordinal))
                    return name;
            return null;
        }

        // ── /tracked_roots refresh (#2156 item 8) ─────────────────────────────

        // Called from NT's Active transition and the heartbeat timer. Never
        // blocks: the HTTP request runs on a background task, single-flight.
        private void MaybeRefreshTrackedRoots()
        {
            if (!_configured || _isTerminating || _http == null)
                return;
            lock (_trackedLock)
            {
                if (MonotonicSeconds() < _trackedRootsNextFetchMono)
                    return;
            }
            if (Interlocked.CompareExchange(ref _trackedRootsFetchInFlight, 1, 0) != 0)
                return;

            try
            {
                Task.Run(async () =>
                {
                    bool ok = false;
                    try { ok = await FetchTrackedRootsAsync().ConfigureAwait(false); }
                    catch (Exception ex) { Log($"TRACKED_ROOTS_FETCH_FAILED err={ex.Message} kept_last_known=true"); }
                    finally
                    {
                        TimeSpan wait = ok ? TRACKED_ROOTS_REFRESH_INTERVAL : TRACKED_ROOTS_RETRY_INTERVAL;
                        lock (_trackedLock)
                            _trackedRootsNextFetchMono = MonotonicSeconds() + wait.TotalSeconds;
                        Interlocked.Exchange(ref _trackedRootsFetchInFlight, 0);
                    }
                });
            }
            catch (Exception ex)
            {
                Interlocked.Exchange(ref _trackedRootsFetchInFlight, 0);
                Log($"TRACKED_ROOTS_SCHEDULE_FAILED err={ex.Message}");
            }
        }

        // Primary then fallback URL. Returns true only when a fully valid list
        // replaced the last-known set; every failure keeps it and logs.
        private async Task<bool> FetchTrackedRootsAsync()
        {
            string[] urls = new string[] { TRACKED_ROOTS_PRIMARY, TRACKED_ROOTS_FALLBACK };
            for (int i = 0; i < urls.Length; i++)
            {
                string url = urls[i];
                HttpClient http = _http;
                if (http == null || _isTerminating)
                    return false;
                try
                {
                    // GetAsync buffers the whole body before it completes, so the
                    // 5s token bounds the read as well as the connect.
                    using (var cts = new CancellationTokenSource(TRACKED_ROOTS_TIMEOUT))
                    using (var response = await http.GetAsync(url, cts.Token).ConfigureAwait(false))
                    {
                        response.EnsureSuccessStatusCode();
                        string body = await response.Content.ReadAsStringAsync().ConfigureAwait(false);
                        string[] roots;
                        string[] contracts;
                        string reason;
                        if (!TryParseTrackedRoots(body, out roots, out contracts, out reason))
                        {
                            Log($"TRACKED_ROOTS_REJECTED url={url} reason={reason} kept_last_known=true");
                            return false;
                        }
                        lock (_trackedLock)
                        {
                            _trackedRoots = roots;
                            _trackedContracts = contracts;
                        }
                        Log($"TRACKED_ROOTS_UPDATED roots={roots.Length} contracts={string.Join(",", contracts)} url={url}");
                        return true;
                    }
                }
                catch (Exception ex)
                {
                    Log($"TRACKED_ROOTS_FETCH_RETRY url={url} err={ex.Message} kept_last_known=true");
                }
            }
            return false;
        }

        // All-or-nothing: one invalid entry rejects the whole response, so a
        // partial list is never applied. Roots are A-Z0-9 (1-4 chars); a contract
        // must be "ROOT MM-YY" for its own root.
        private static bool TryParseTrackedRoots(string body, out string[] roots, out string[] contracts, out string reason)
        {
            roots = null;
            contracts = null;
            if (string.IsNullOrEmpty(body) || body.Length > TRACKED_ROOTS_MAX_BODY_CHARS)
            {
                reason = "bad_body_length";
                return false;
            }
            TrackedRootsResponse parsed;
            try { parsed = JsonConvert.DeserializeObject<TrackedRootsResponse>(body); }
            catch (Exception)
            {
                reason = "bad_json";
                return false;
            }
            if (parsed == null || parsed.roots == null || parsed.roots.Count > TRACKED_ROOTS_MAX)
            {
                reason = "bad_roots_field";
                return false;
            }
            var rootList = new List<string>();
            var contractList = new List<string>();
            foreach (TrackedRootEntry entry in parsed.roots)
            {
                if (entry == null || entry.root == null || entry.nt_contract == null)
                {
                    reason = "missing_entry_field";
                    return false;
                }
                if (!TRACKED_ROOT_RE.IsMatch(entry.root))
                {
                    reason = "bad_root";
                    return false;
                }
                Match m = TRACKED_CONTRACT_RE.Match(entry.nt_contract);
                if (!m.Success || m.Groups[1].Value != entry.root)
                {
                    reason = "bad_contract";
                    return false;
                }
                if (!rootList.Contains(entry.root))
                    rootList.Add(entry.root);
                if (!contractList.Contains(entry.nt_contract))
                    contractList.Add(entry.nt_contract);
            }
            roots = rootList.ToArray();
            contracts = contractList.ToArray();
            reason = null;
            return true;
        }

        private static string FindFallbackContract(string root)
        {
            string prefix = root + " ";
            foreach (string name in FALLBACK_FRONT_CONTRACTS)
                if (name.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
                    return name;
            return null;
        }

        private void LogSeedFailureOnce(string root, string reason, string message)
        {
            bool first;
            lock (_seedLock)
                first = _seedFailuresLogged.Add(root + "|" + reason);
            if (first)
                Log(message);
        }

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
                string full = e.Instrument?.FullName;
                if (string.IsNullOrEmpty(full)) return;

                // The event's OWN feed time (NT clock = UTC, per RalphFillsExporter).
                // Using feed time rather than arrival time catches replayed stale data.
                DateTime tickUtc = DateTime.SpecifyKind(e.Time, DateTimeKind.Utc);
                DateTime arrivalUtc = DateTime.UtcNow;

                lock (_tickLock)
                {
                    if (!_ticks.TryGetValue(full, out TickState st))
                    {
                        st = new TickState();
                        _ticks[full] = st;
                    }

                    // Self-heal needs local receipt time, not feed time, and it
                    // treats valid Last/Bid/Ask events alike. Do this even when a
                    // quote fails payload validation: it still proves the stream
                    // is delivering market-data events.
                    if (e.MarketDataType == MarketDataType.Last ||
                        e.MarketDataType == MarketDataType.Bid ||
                        e.MarketDataType == MarketDataType.Ask)
                    {
                        st.LastMarketDataArrivalUtc = arrivalUtc;
                        st.LastArrivalMono = FEED_SELF_HEAL_MONO.Elapsed.TotalSeconds;
                    }

                    // Last remains the sole liveness clock. Bid/Ask must never
                    // advance it: quote churn can continue while trades are frozen.
                    if (e.MarketDataType == MarketDataType.Last)
                    {
                        if (tickUtc > st.LastTickUtc)
                            st.LastTickUtc = tickUtc;
                        st.CountSinceHeartbeat += 1;
                    }
                    else if (e.MarketDataType == MarketDataType.Bid)
                    {
                        if (IsPositiveFinite(e.Price) && tickUtc >= st.BidUtc)
                        {
                            st.Bid = e.Price;
                            st.BidUtc = tickUtc;
                            st.QuoteCountSinceHeartbeat += 1;
                        }
                    }
                    else if (e.MarketDataType == MarketDataType.Ask)
                    {
                        if (IsPositiveFinite(e.Price) && tickUtc >= st.AskUtc)
                        {
                            st.Ask = e.Price;
                            st.AskUtc = tickUtc;
                            st.QuoteCountSinceHeartbeat += 1;
                        }
                    }
                }
            }
            catch (Exception ex)
            {
                // Never let a market-data error propagate onto NT's event thread.
                Log($"MD_HANDLER_FAILED err={ex.Message}");
            }
        }

        // ── Heartbeat push (runs on timer thread) ─────────────────────────────

        private static bool IsPositiveFinite(double value)
        {
            return value > 0.0 && !double.IsNaN(value) && !double.IsInfinity(value);
        }

        private void SafeFireHeartbeats()
        {
            // The timer is not an NT thread. Post at most one watchdog evaluation;
            // its callback performs every NT API read and recovery action on the
            // main thread, with no dispatcher waits that could later run abandoned.
            if (Interlocked.CompareExchange(ref _feedSelfHealEvaluationInFlight, 1, 0) == 0)
            {
                try
                {
                    NinjaTrader.Core.Globals.MainThreadDispatcher.InvokeAsync(() =>
                    {
                        // Re-resolve front contracts every heartbeat tick on NT's
                        // main thread, independent of the self-heal kill switch.
                        try
                        {
                            if (_configured && !_isTerminating)
                                EnsureFrontContractSeeds();
                        }
                        catch (Exception ex) { Log($"MD_FRONT_SEED_TICK_FAILED err={ex.Message}"); }

                        // An exception leaves the persisted obligation intact; the
                        // next tick re-evaluates from the same durable state.
                        try { EvaluateFeedSelfHeal(); }
                        catch (Exception ex) { LogHealEvent($"FEED_SELF_HEAL_WATCHDOG_FAILED err={ex.Message}"); }
                        finally { Interlocked.Exchange(ref _feedSelfHealEvaluationInFlight, 0); }
                    });
                }
                catch (Exception ex)
                {
                    Interlocked.Exchange(ref _feedSelfHealEvaluationInFlight, 0);
                    Log($"FEED_SELF_HEAL_WATCHDOG_POST_FAILED err={ex.Message}");
                }
            }

            if (!_configured)
                return; // no token: self-heal still runs above; tracked roots and heartbeats need _http

            try { MaybeRefreshTrackedRoots(); }
            catch (Exception ex) { Log($"TRACKED_ROOTS_SCHEDULE_FAILED err={ex.Message}"); }

            try { FireHeartbeats(); }
            catch (Exception ex) { Log($"HEARTBEAT_TICK_FAILED err={ex.Message}"); }
        }

        private void FireHeartbeats()
        {
            if (Interlocked.CompareExchange(ref _heartbeatBatchInFlight, 1, 0) != 0)
            {
                Log("HEARTBEAT_TICK_SKIPPED reason=batch_in_flight counters_preserved=true");
                return;
            }

            bool handedOff = false;
            try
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
                                LastTickUtc           = kv.Value.LastTickUtc,
                                LastMarketDataArrivalUtc = kv.Value.LastMarketDataArrivalUtc,
                                CountSinceHeartbeat   = kv.Value.CountSinceHeartbeat,
                                Bid                   = kv.Value.Bid,
                                Ask                   = kv.Value.Ask,
                                BidUtc                = kv.Value.BidUtc,
                                AskUtc                = kv.Value.AskUtc,
                                QuoteCountSinceHeartbeat = kv.Value.QuoteCountSinceHeartbeat,
                            }));
                        kv.Value.CountSinceHeartbeat = 0;       // reset Last window count
                        kv.Value.QuoteCountSinceHeartbeat = 0;  // reset quote window count
                    }
                }

                if (rows.Count == 0)
                {
                    Log("HEARTBEAT_TICK no_instruments_tracked");
                    return;
                }

                // The webhook reserves execution capacity by accepting only a bounded
                // number of concurrent telemetry requests. Launching one Task per
                // instrument made every 15-second fleet heartbeat arrive as a burst;
                // the server correctly returned 503 for the overflow, but the old
                // client treated those responses as success. Send this captured batch
                // sequentially on one background task instead. NT's timer thread never
                // blocks, every eligible row remains scheduled, and fills/order events
                // keep their reserved server capacity (#1977).
                var posts = new List<KeyValuePair<string, string>>();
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

                    // Issue #1590 ISC-18: include explicit provider attribution
                    // so heartbeat evidence identifies the data source (IBKR,
                    // Rithmic, Provider31, etc.) rather than generic "nt_marketdata".
                    string provider = ResolveProvider(full);
                    bool quoteSnapshotOk =
                        IsPositiveFinite(st.Bid) &&
                        IsPositiveFinite(st.Ask) &&
                        st.Bid <= st.Ask &&
                        st.BidUtc != DateTime.MinValue &&
                        st.AskUtc != DateTime.MinValue;
                    string bidIso = st.BidUtc == DateTime.MinValue ? null :
                        DateTime.SpecifyKind(st.BidUtc, DateTimeKind.Utc).ToString("o", CultureInfo.InvariantCulture);
                    string askIso = st.AskUtc == DateTime.MinValue ? null :
                        DateTime.SpecifyKind(st.AskUtc, DateTimeKind.Utc).ToString("o", CultureInfo.InvariantCulture);

                    var payload = JsonConvert.SerializeObject(new Dictionary<string, object>
                    {
                        ["instrument"]       = full,
                        ["last_tick_utc"]    = lastTickIso,
                        ["tick_count"]       = st.CountSinceHeartbeat,
                        ["bid"]              = IsPositiveFinite(st.Bid) ? (object)st.Bid : null,
                        ["ask"]              = IsPositiveFinite(st.Ask) ? (object)st.Ask : null,
                        ["bid_utc"]          = bidIso,
                        ["ask_utc"]          = askIso,
                        ["quote_count"]      = st.QuoteCountSinceHeartbeat,
                        ["quote_snapshot_ok"] = quoteSnapshotOk,
                        ["source"]           = "nt_marketdata",
                        ["provider"]         = provider,
                    });

                    posts.Add(new KeyValuePair<string, string>(full, payload));
                }

                Task.Run(async () =>
                {
                    try
                    {
                        foreach (var post in posts)
                        {
                            long startMs = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
                            await PostHeartbeatAsync(post.Value, post.Key, startMs).ConfigureAwait(false);
                        }
                    }
                    finally
                    {
                        Interlocked.Exchange(ref _heartbeatBatchInFlight, 0);
                    }
                });
                handedOff = true;

                Log($"HEARTBEAT_TICK scheduled={posts.Count} tracked={rows.Count} version={ADDON_VERSION}");
            }
            finally
            {
                // Build/scheduling failures must not wedge heartbeat publication.
                // Once handed off, the sender task owns releasing the guard.
                if (!handedOff)
                    Interlocked.Exchange(ref _heartbeatBatchInFlight, 0);
            }
        }

        // ── IBKR dead-subscription self-heal adapter (#2115 v2) ───────────────
        //
        // Every decision lives in RalphFeedSelfHeal.HealCore at the bottom of this
        // file (pure, no NT types, unit-tested with mono). This adapter only:
        //   1. gathers one observation on NT's main thread,
        //   2. calls HealCore.Step exactly once,
        //   3. applies the single returned action (Disconnect only after the
        //      durable obligation is on disk; Connect only for that obligation),
        //   4. persists memory and records events to the Output tab AND to
        //      %LOCALAPPDATA%\RalphNT\feed-self-heal-events.log (Output is not saved).
        // EvaluateFeedSelfHeal runs only from Globals.MainThreadDispatcher and is
        // serialized by _feedSelfHealEvaluationInFlight, so adapter state needs no
        // lock. Termination never calls a connection API: a persisted obligation
        // makes the next AddOn instance resume the reconnect.

        private sealed class PersistedHealState
        {
            public int version;
            public string utc_day;
            public int heals_today;
            public string lockout_utc_day;
            public string obligation_name;
            public string obligation_since_utc;
        }

        private sealed class FeedConnectionGroup
        {
            public Connection Connection;
            public readonly List<FeedInstrumentSnapshot> Instruments = new List<FeedInstrumentSnapshot>();
        }

        private void EvaluateFeedSelfHeal()
        {
            if (_isTerminating)
                return;

            DateTime nowUtc = DateTime.UtcNow;

            // An unreadable state file may hold a reconnect obligation. Never
            // act (no heal, no Connect, no write) until it reads; retry every tick
            // so a transient lock or I/O error cannot abandon the obligation.
            if (!_healStateReadable && !LoadFeedSelfHealState())
                return;

            // A previously failed write (e.g. clearing a completed obligation) is
            // retried before anything else, so disk never lags memory for long.
            if (_healStateDirty && WriteFeedSelfHealState())
                _healStateDirty = false;

            RalphFeedSelfHeal.HealMemory memory = _healMemory;
            var obs = new RalphFeedSelfHeal.HealObservation
            {
                NowUtc = nowUtc,
                MonoSeconds = FEED_SELF_HEAL_MONO.Elapsed.TotalSeconds,
                SecondsSinceStartup = Math.Max(0, FEED_SELF_HEAL_MONO.Elapsed.TotalSeconds - _healStartupMono),
                Terminating = _isTerminating,
                HealEnabled = _feedSelfHealEnabled,
                StateReadable = _healStateReadable,
            };

            List<FeedInstrumentSnapshot> snapshots = SnapshotFeedInstruments();
            double nowMono = obs.MonoSeconds;
            Connection candidate = null;
            List<string> candidateDead = null;
            if (memory.Phase == RalphFeedSelfHeal.HealPhase.Idle)
            {
                if (!memory.ObligationActive && _healStateReadable && _feedSelfHealEnabled)
                    candidate = ObserveDetection(snapshots, nowMono, obs, out candidateDead);
            }
            else
            {
                RalphFeedSelfHeal.LinkState link;
                bool priceConnected;
                ObserveTarget(memory.ObligationName, out link, out priceConnected);
                obs.TargetLink = link;
                obs.TargetPriceConnected = priceConnected;
                if (memory.Phase == RalphFeedSelfHeal.HealPhase.Verifying)
                    ObserveVerification(snapshots, memory.GreenSinceMono, obs);
            }

            RalphFeedSelfHeal.HealMemory before = memory.Clone();
            RalphFeedSelfHeal.HealDecision decision = RalphFeedSelfHeal.HealCore.Step(memory, obs);

            if (decision.Action == RalphFeedSelfHeal.HealAction.PersistAndDisconnect)
            {
                StartHeal(before, candidate, candidateDead, obs);
                return;
            }

            if (decision.PersistNeeded || _healStateDirty)
                _healStateDirty = !WriteFeedSelfHealState();
            if (decision.Action == RalphFeedSelfHeal.HealAction.Connect)
                ConnectObligationTarget(memory.ObligationName, memory.ConnectAttempts);
            LogHealDecision(decision, memory, obs, nowUtc);
            LogObligationOutstandingIfDue(memory, nowUtc);
            if (memory.Phase == RalphFeedSelfHeal.HealPhase.Idle && !memory.ObligationActive)
            {
                _healDeadSet = null;
                _healCapturedOptions = null;
            }
        }

        // The obligation is written BEFORE Disconnect. If it cannot be written the
        // heal is abandoned with the connection untouched.
        private void StartHeal(RalphFeedSelfHeal.HealMemory before, Connection candidate,
            List<string> dead, RalphFeedSelfHeal.HealObservation obs)
        {
            ConnectOptions options = null;
            try { options = candidate == null ? null : candidate.Options; }
            catch (Exception) { options = null; }

            if (candidate == null || options == null || !WriteFeedSelfHealState())
            {
                _healMemory = before;
                _healMemory.SuspectKey = null;
                _healMemory.SuspectCount = 0;
                LogHealEvent($"FEED_SELF_HEAL_ABORTED reason=obligation_not_persisted name={obs.CandidateKey} connection_untouched=true");
                return;
            }

            _healStateDirty = false;
            _healCapturedOptions = options;
            _healDeadSet = new HashSet<string>(dead ?? new List<string>(), StringComparer.OrdinalIgnoreCase);
            LogHealEvent($"FEED_SELF_HEAL_HEAL_STARTED trigger={RalphFeedSelfHeal.HealCore.DetectionTrigger(obs)} name={obs.CandidateKey} eligible={obs.EligibleCount} dead_cluster={obs.DeadClusterCount} fresh_peers={obs.FreshPeerCount} heals_today={_healMemory.HealsToday} dead=[{string.Join(",", _healDeadSet)}]");
            try
            {
                candidate.Disconnect();
            }
            catch (Exception ex)
            {
                // The obligation is already durable: Disconnecting times out into
                // Reconnecting, which restores (or verifies) the connection.
                LogHealEvent($"FEED_SELF_HEAL_DISCONNECT_FAILED name={obs.CandidateKey} err={ex.Message}");
            }
        }

        // Detection: group in-session active fronts by the IBKR connection that
        // owns their market-data stream, and report the first group (ordered by
        // name) that satisfies HealCore.DetectionHolds.
        private Connection ObserveDetection(List<FeedInstrumentSnapshot> snapshots, double nowMono,
            RalphFeedSelfHeal.HealObservation obs, out List<string> deadNames)
        {
            deadNames = null;
            var groups = new Dictionary<string, FeedConnectionGroup>(StringComparer.OrdinalIgnoreCase);
            foreach (FeedInstrumentSnapshot snapshot in snapshots)
            {
                if (snapshot.LastArrivalMono < 0)
                    continue; // never observed -> unknown, not dead
                if (!IsActiveFrontInstrument(snapshot))
                    continue;
                Connection connection;
                string provider;
                if (!TryResolveInstrumentConnection(snapshot.FullName, out connection, out provider) ||
                    !FEED_SELF_HEAL_PROVIDERS.Contains(provider))
                    continue;
                string key = ConnectionKey(connection);
                if (key == null || !IsSafeConnectionName(key))
                    continue;
                if (!IsInSessionForDeadFeedWindow(snapshot))
                    continue;
                FeedConnectionGroup group;
                if (!groups.TryGetValue(key, out group))
                {
                    group = new FeedConnectionGroup { Connection = connection };
                    groups[key] = group;
                }
                group.Instruments.Add(snapshot);
            }

            var keys = new List<string>(groups.Keys);
            keys.Sort(StringComparer.OrdinalIgnoreCase);
            foreach (string key in keys)
            {
                FeedConnectionGroup group = groups[key];
                var deadArrivals = new List<double>();
                var names = new List<string>();
                int fresh = 0;
                int allDeadWindowEligible = 0;
                double freshestDeadAge = -1;
                foreach (FeedInstrumentSnapshot instrument in group.Instruments)
                {
                    double ageSeconds = nowMono - instrument.LastArrivalMono;
                    if (ageSeconds >= DEAD_FEED_THRESHOLD.TotalSeconds)
                    {
                        deadArrivals.Add(instrument.LastArrivalMono);
                        names.Add(instrument.FullName);
                        if (freshestDeadAge < 0 || ageSeconds < freshestDeadAge)
                            freshestDeadAge = ageSeconds;
                    }
                    else if (ageSeconds >= 0 && ageSeconds <= FRESH_PEER_MAX_AGE.TotalSeconds)
                        fresh++;
                    if (IsInSessionForWindow(instrument, RalphFeedSelfHeal.HealCore.AllDeadThreshold))
                        allDeadWindowEligible++;
                }

                bool connected;
                bool priceConnected;
                try
                {
                    connected = group.Connection.Status == ConnectionStatus.Connected;
                    priceConnected = group.Connection.PriceStatus == ConnectionStatus.Connected;
                }
                catch (Exception ex)
                {
                    Log($"FEED_SELF_HEAL_STATUS_FAILED name={key} err={ex.Message}");
                    continue;
                }

                var probe = new RalphFeedSelfHeal.HealObservation
                {
                    CandidateKey = key,
                    CandidateLink = connected ? RalphFeedSelfHeal.LinkState.Connected : RalphFeedSelfHeal.LinkState.Transitional,
                    CandidatePriceConnected = priceConnected,
                    EligibleCount = group.Instruments.Count,
                    DeadCount = names.Count,
                    AllDeadWindowEligibleCount = allDeadWindowEligible,
                    FreshestDeadAgeSeconds = freshestDeadAge,
                    DeadClusterCount = RalphFeedSelfHeal.HealCore.LargestCluster(deadArrivals, RalphFeedSelfHeal.HealCore.DeadClusterWindow.TotalSeconds),
                    FreshPeerCount = fresh,
                };
                if (!RalphFeedSelfHeal.HealCore.DetectionHolds(probe))
                    continue;

                obs.CandidateKey = probe.CandidateKey;
                obs.CandidateLink = probe.CandidateLink;
                obs.CandidatePriceConnected = probe.CandidatePriceConnected;
                obs.EligibleCount = probe.EligibleCount;
                obs.DeadClusterCount = probe.DeadClusterCount;
                obs.FreshPeerCount = probe.FreshPeerCount;
                obs.DeadCount = probe.DeadCount;
                obs.AllDeadWindowEligibleCount = probe.AllDeadWindowEligibleCount;
                obs.FreshestDeadAgeSeconds = probe.FreshestDeadAgeSeconds;
                deadNames = names;
                return group.Connection;
            }
            return null;
        }

        // Aggregate status of every IBKR connection carrying the obligation's
        // options name. Any Connected wins; any other non-Disconnected state is
        // Transitional (never Connect into it); none found = Disconnected.
        private static void ObserveTarget(string name, out RalphFeedSelfHeal.LinkState link, out bool priceConnected)
        {
            link = RalphFeedSelfHeal.LinkState.Unknown;
            priceConnected = false;
            if (string.IsNullOrWhiteSpace(name))
                return;
            try
            {
                bool anyConnected = false;
                bool anyGreen = false;
                bool anyTransitional = false;
                foreach (Connection connection in Connection.Connections)
                {
                    if (connection == null || connection.Options == null ||
                        connection.Options.Provider != Provider.InteractiveBrokers ||
                        !string.Equals(ConnectionKey(connection), name, StringComparison.OrdinalIgnoreCase))
                        continue;
                    ConnectionStatus status = connection.Status;
                    if (status == ConnectionStatus.Connected)
                    {
                        anyConnected = true;
                        if (connection.PriceStatus == ConnectionStatus.Connected)
                            anyGreen = true;
                    }
                    else if (status != ConnectionStatus.Disconnected)
                        anyTransitional = true;
                }
                if (anyConnected)
                {
                    link = RalphFeedSelfHeal.LinkState.Connected;
                    priceConnected = anyGreen;
                }
                else if (anyTransitional)
                    link = RalphFeedSelfHeal.LinkState.Transitional;
                else
                    link = RalphFeedSelfHeal.LinkState.Disconnected;
            }
            catch (Exception ex)
            {
                link = RalphFeedSelfHeal.LinkState.Unknown;
                Log($"FEED_SELF_HEAL_TARGET_STATUS_FAILED name={name} err={ex.Message}");
            }
        }

        // Of the fronts that were dead when the heal started, count those still
        // in session now and those that delivered data after the connection
        // turned green. A resumed obligation has no dead set -> inconclusive.
        private void ObserveVerification(List<FeedInstrumentSnapshot> snapshots, double greenSinceMono,
            RalphFeedSelfHeal.HealObservation obs)
        {
            if (_healDeadSet == null || _healDeadSet.Count == 0 || greenSinceMono < 0)
                return;
            foreach (FeedInstrumentSnapshot snapshot in snapshots)
            {
                if (!_healDeadSet.Contains(snapshot.FullName))
                    continue;
                if (!IsActiveFrontInstrument(snapshot) || !IsInSessionNow(snapshot))
                    continue;
                obs.VerifyEligibleCount++;
                if (snapshot.LastArrivalMono > greenSinceMono)
                    obs.VerifyRecoveredCount++;
            }
        }

        private void ConnectObligationTarget(string name, int attempt)
        {
            ConnectOptions options = ResolveConnectOptions(name);
            if (options == null)
            {
                LogHealEvent($"FEED_SELF_HEAL_CONNECT_OPTIONS_UNRESOLVED_CRITICAL name={name} attempt={attempt}");
                return;
            }
            try
            {
                Connection.Connect(options);
                LogHealEvent($"FEED_SELF_HEAL_CONNECT_ATTEMPT name={name} attempt={attempt}");
            }
            catch (Exception ex)
            {
                LogHealEvent($"FEED_SELF_HEAL_CONNECT_FAILED name={name} attempt={attempt} err={ex.Message}");
            }
        }

        // The configured IBKR ConnectOptions with exactly this name. Falls back to
        // the options captured at heal start (same process). Ambiguity -> null.
        private ConnectOptions ResolveConnectOptions(string name)
        {
            if (string.IsNullOrWhiteSpace(name))
                return null;
            ConnectOptions match = null;
            int count = 0;
            try
            {
                foreach (ConnectOptions options in NinjaTrader.Core.Globals.ConnectOptions)
                {
                    if (options == null || options.Provider != Provider.InteractiveBrokers ||
                        !string.Equals((options.Name ?? "").Trim(), name, StringComparison.OrdinalIgnoreCase))
                        continue;
                    match = options;
                    count++;
                }
            }
            catch (Exception ex)
            {
                Log($"FEED_SELF_HEAL_OPTIONS_LOOKUP_FAILED name={name} err={ex.Message}");
                count = 0;
                match = null;
            }
            if (count == 1)
                return match;
            if (count == 0 && _healCapturedOptions != null)
            {
                string captured = null;
                try { captured = (_healCapturedOptions.Name ?? "").Trim(); }
                catch (Exception) { captured = null; }
                if (string.Equals(captured, name, StringComparison.OrdinalIgnoreCase))
                    return _healCapturedOptions;
            }
            return null;
        }

        private static string ConnectionKey(Connection connection)
        {
            try
            {
                string name = connection == null || connection.Options == null ? null : connection.Options.Name;
                return string.IsNullOrWhiteSpace(name) ? null : name.Trim();
            }
            catch (Exception)
            {
                return null;
            }
        }

        private void LogHealDecision(RalphFeedSelfHeal.HealDecision decision,
            RalphFeedSelfHeal.HealMemory memory, RalphFeedSelfHeal.HealObservation obs, DateTime nowUtc)
        {
            if (decision.Event == null || decision.Event == "CONNECT_ATTEMPT")
                return; // CONNECT_ATTEMPT is logged with its outcome.
            if (decision.Event == "SUPPRESSED_DAILY_CAP" || decision.Event == "SUPPRESSED_LOCKOUT")
            {
                if (_healLastSuppressLogDay == nowUtc.Date)
                    return;
                _healLastSuppressLogDay = nowUtc.Date;
            }
            if (decision.Event == "OBLIGATION_EXPIRED")
                return; // reported by the hourly outstanding log below

            string suffix = decision.Event == "INEFFECTIVE" ? "_CRITICAL" : "";
            LogHealEvent($"FEED_SELF_HEAL_{decision.Event}{suffix} name={memory.ObligationName ?? obs.CandidateKey} phase={memory.Phase} attempts={memory.ConnectAttempts} heals_today={memory.HealsToday} verify={obs.VerifyRecoveredCount}/{obs.VerifyEligibleCount}");
        }

        private void LogObligationOutstandingIfDue(RalphFeedSelfHeal.HealMemory memory, DateTime nowUtc)
        {
            if (!memory.ObligationActive || memory.Phase != RalphFeedSelfHeal.HealPhase.Reconnecting)
                return;
            TimeSpan age = TimeSpan.FromSeconds(RalphFeedSelfHeal.HealCore.ObligationAgeSeconds(
                memory, new RalphFeedSelfHeal.HealObservation { MonoSeconds = FEED_SELF_HEAL_MONO.Elapsed.TotalSeconds }));
            if (age < TimeSpan.FromMinutes(15))
                return;
            if (_healLastOutstandingLogUtc != DateTime.MinValue &&
                nowUtc - _healLastOutstandingLogUtc < TimeSpan.FromHours(1))
                return;
            _healLastOutstandingLogUtc = nowUtc;
            bool expired = age >= RalphFeedSelfHeal.HealCore.ObligationMaxAge;
            LogHealEvent($"FEED_SELF_HEAL_OBLIGATION_OUTSTANDING_CRITICAL name={memory.ObligationName} age_s={(long)age.TotalSeconds} attempts={memory.ConnectAttempts} connect_attempts_stopped={expired} state={FeedSelfHealStatePath()} action=reconnect IBKR in Control Center");
        }

        // ── Self-heal persistence ──────────────────────────────────────────────

        private static string FeedSelfHealDirectory()
        {
            return Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "RalphNT");
        }

        private static string FeedSelfHealStatePath()
        {
            return Path.Combine(FeedSelfHealDirectory(), "feed-self-heal.json");
        }

        private static string FeedSelfHealEventLogPath()
        {
            return Path.Combine(FeedSelfHealDirectory(), "feed-self-heal-events.log");
        }

        // Missing file = fresh state. An unreadable file means a reconnect
        // obligation may exist that this instance cannot see, so the self-heal
        // takes NO action (no heal, no Connect, no write) until a re-read succeeds;
        // EvaluateFeedSelfHeal retries every tick. Logged CRITICAL at most hourly.
        private bool LoadFeedSelfHealState()
        {
            string path = FeedSelfHealStatePath();
            var loaded = new RalphFeedSelfHeal.HealMemory();
            try
            {
                // Read directly: File.Exists returns false on access/I-O errors,
                // which would silently turn an unreachable obligation into "none".
                // Only a genuinely absent file or directory means fresh state.
                string json = null;
                try { json = ReadBoundedStateText(path); }
                catch (FileNotFoundException) { json = null; }
                catch (DirectoryNotFoundException) { json = null; }
                if (json != null)
                {
                    PersistedHealState state = JsonConvert.DeserializeObject<PersistedHealState>(json);
                    if (state == null || state.version != 1)
                        throw new InvalidDataException("unexpected state version");
                    loaded.UtcDay = ParseUtcDay(state.utc_day);
                    loaded.HealsToday = Math.Max(0, state.heals_today);
                    loaded.LockoutUtcDay = ParseUtcDay(state.lockout_utc_day);
                    if (!string.IsNullOrWhiteSpace(state.obligation_name))
                    {
                        string name = state.obligation_name.Trim();
                        if (!IsSafeConnectionName(name))
                            throw new InvalidDataException("invalid obligation_name");
                        DateTime since;
                        loaded.ObligationActive = true;
                        loaded.ObligationName = name;
                        loaded.ObligationSinceUtc = DateTime.TryParse(state.obligation_since_utc,
                            CultureInfo.InvariantCulture,
                            DateTimeStyles.AssumeUniversal | DateTimeStyles.AdjustToUniversal, out since)
                            ? since : DateTime.UtcNow;
                        // Wall-clock age is measured ONCE, here; from now on the
                        // core ages the obligation on the monotonic clock.
                        loaded.ObligationAgeBaseSeconds = Math.Max(0, (DateTime.UtcNow - loaded.ObligationSinceUtc).TotalSeconds);
                        loaded.ObligationMonoStart = -1;
                    }
                }
            }
            catch (Exception ex)
            {
                _healStateReadable = false;
                DateTime nowUtc = DateTime.UtcNow;
                if (_healLastStateReadFailLogUtc == DateTime.MinValue ||
                    nowUtc - _healLastStateReadFailLogUtc >= TimeSpan.FromHours(1))
                {
                    _healLastStateReadFailLogUtc = nowUtc;
                    LogHealEvent($"FEED_SELF_HEAL_STATE_UNREADABLE_CRITICAL path={path} err={ex.Message} self_heal_paused=true retry=every_tick");
                }
                return false;
            }

            bool wasUnreadable = !_healStateReadable;
            _healMemory = loaded;
            _healStateReadable = true;
            _healStateDirty = false;
            if (loaded.ObligationActive)
                LogHealEvent($"FEED_SELF_HEAL_OBLIGATION_LOADED name={loaded.ObligationName} since={loaded.ObligationSinceUtc:o} age_s={(long)loaded.ObligationAgeBaseSeconds} path={path}");
            if (wasUnreadable)
                LogHealEvent($"FEED_SELF_HEAL_STATE_READABLE_AGAIN path={path}");
            return true;
        }

        // The state file is tiny; anything larger is treated as unreadable so a
        // tampered or corrupt file cannot stall NT's main thread (#2115 v2 security).
        private const int FEED_SELF_HEAL_STATE_MAX_BYTES = 64 * 1024;

        private static string ReadBoundedStateText(string path)
        {
            // A redirected state file is not trusted (reading it could forge or
            // hide an obligation): refuse it as unreadable.
            // Missing directory/file propagate as Directory/FileNotFound (= fresh).
            if (IsReparsePoint(FeedSelfHealDirectory()) || IsReparsePoint(path))
                throw new IOException("state file or RalphNT directory is a reparse point; refusing to read");
            using (var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read))
            {
                if (stream.Length > FEED_SELF_HEAL_STATE_MAX_BYTES)
                    throw new InvalidDataException("state file exceeds " + FEED_SELF_HEAL_STATE_MAX_BYTES + " bytes");
                var buffer = new byte[FEED_SELF_HEAL_STATE_MAX_BYTES + 1];
                int total = 0;
                int read;
                while ((read = stream.Read(buffer, total, buffer.Length - total)) > 0)
                {
                    total += read;
                    if (total > FEED_SELF_HEAL_STATE_MAX_BYTES)
                        throw new InvalidDataException("state file exceeds " + FEED_SELF_HEAL_STATE_MAX_BYTES + " bytes");
                }
                return Encoding.UTF8.GetString(buffer, 0, total);
            }
        }

        // Connection names are short labels ("IBKR"). Reject anything that could
        // inject log lines or is implausibly long.
        private static bool IsSafeConnectionName(string name)
        {
            if (string.IsNullOrEmpty(name) || name.Length > 64)
                return false;
            foreach (char ch in name)
                if (char.IsControl(ch))
                    return false;
            return true;
        }

        // True when the path exists and is a symlink/junction (reparse point).
        // FileNotFound/DirectoryNotFound propagate to the caller unchanged.
        private static bool IsReparsePoint(string path)
        {
            FileAttributes attributes = File.GetAttributes(path);
            return (attributes & FileAttributes.ReparsePoint) != 0;
        }

        // Refuse to write through a redirected (junction/symlink) RalphNT folder.
        private static bool FeedSelfHealDirectoryIsSafe()
        {
            var dir = new DirectoryInfo(FeedSelfHealDirectory());
            if (!dir.Exists)
                dir.Create();
            dir.Refresh();
            return (dir.Attributes & FileAttributes.ReparsePoint) == 0;
        }

        private static DateTime ParseUtcDay(string value)
        {
            if (string.IsNullOrWhiteSpace(value))
                return DateTime.MinValue;
            return DateTime.ParseExact(value.Trim(), "yyyy-MM-dd", CultureInfo.InvariantCulture,
                DateTimeStyles.AssumeUniversal | DateTimeStyles.AdjustToUniversal).Date;
        }

        // Atomic replace. Returns false (and logs) on any failure. Never writes over
        // a state file this instance could not read.
        private bool WriteFeedSelfHealState()
        {
            if (!_healStateReadable)
                return false;
            string path = FeedSelfHealStatePath();
            // Unique temp name created with CreateNew: a pre-created file or link at
            // a predictable path can never be followed or truncated.
            string temp = path + "." + Guid.NewGuid().ToString("N") + ".tmp";
            try
            {
                if (!FeedSelfHealDirectoryIsSafe())
                    throw new IOException("RalphNT directory is a reparse point; refusing to write");
                RalphFeedSelfHeal.HealMemory memory = _healMemory;
                var state = new PersistedHealState
                {
                    version = 1,
                    utc_day = memory.UtcDay == DateTime.MinValue ? null : memory.UtcDay.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture),
                    heals_today = memory.HealsToday,
                    lockout_utc_day = memory.LockoutUtcDay == DateTime.MinValue ? null : memory.LockoutUtcDay.ToString("yyyy-MM-dd", CultureInfo.InvariantCulture),
                    obligation_name = memory.ObligationActive ? memory.ObligationName : null,
                    obligation_since_utc = memory.ObligationActive
                        ? DateTime.SpecifyKind(memory.ObligationSinceUtc, DateTimeKind.Utc).ToString("o", CultureInfo.InvariantCulture)
                        : null,
                };
                byte[] bytes = Encoding.UTF8.GetBytes(JsonConvert.SerializeObject(state));
                using (var stream = new FileStream(temp, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                    stream.Write(bytes, 0, bytes.Length);
                // No File.Exists probe (it hides access errors): replace, and only
                // a genuinely missing destination falls back to a first-time move.
                try { File.Replace(temp, path, null); }
                catch (FileNotFoundException) { File.Move(temp, path); }
                return true;
            }
            catch (Exception ex)
            {
                try { File.Delete(temp); } catch (Exception) { }
                DateTime nowUtc = DateTime.UtcNow;
                if (_healLastStateWriteFailLogUtc == DateTime.MinValue ||
                    nowUtc - _healLastStateWriteFailLogUtc >= TimeSpan.FromHours(1))
                {
                    _healLastStateWriteFailLogUtc = nowUtc;
                    LogHealEvent($"FEED_SELF_HEAL_STATE_WRITE_FAILED_CRITICAL path={path} err={ex.Message} retry=every_tick");
                }
                return false;
            }
        }

        // Output-tab text is not persisted by NT, so self-heal events are also
        // appended to a bounded local file readable over ssh.
        private static void LogHealEvent(string msg)
        {
            Log(msg);
            try
            {
                string path = FeedSelfHealEventLogPath();
                if (!FeedSelfHealDirectoryIsSafe())
                    return;
                bool logIsLink = false;
                try { logIsLink = IsReparsePoint(path); }
                catch (FileNotFoundException) { logIsLink = false; }
                if (logIsLink)
                    return; // never append through a linked log file
                if (File.Exists(path) && new FileInfo(path).Length > 1024 * 1024)
                {
                    string rotated = path + ".1";
                    if (File.Exists(rotated)) File.Delete(rotated);
                    File.Move(path, rotated);
                }
                File.AppendAllText(path,
                    DateTime.UtcNow.ToString("o", CultureInfo.InvariantCulture) + " " + msg + Environment.NewLine);
            }
            catch (Exception) { }
        }

        // ── Instrument evidence ────────────────────────────────────────────────

        private List<FeedInstrumentSnapshot> SnapshotFeedInstruments()
        {
            var instruments = new List<FeedInstrumentSnapshot>();
            lock (_mdLock)
            {
                foreach (var item in _mdInstruments)
                {
                    instruments.Add(new FeedInstrumentSnapshot
                    {
                        FullName = item.Key,
                        Instrument = item.Value,
                    });
                }
            }

            // Only copy local state while locked. Instrument/connection APIs run
            // after this lock is released so the market-data event handler is never
            // delayed by a potentially blocking NT API call.
            lock (_tickLock)
            {
                foreach (FeedInstrumentSnapshot instrument in instruments)
                {
                    TickState state;
                    if (_ticks.TryGetValue(instrument.FullName, out state))
                        instrument.LastArrivalMono = state.LastArrivalMono;
                }
            }
            return instruments;
        }

        // A front counts only when ONE contiguous session of its own TradingHours
        // covers the whole dead-feed window [now-10m, now] and it is in session
        // now. This excludes holidays, early closes, daily breaks and halts that
        // the TradingHours template models as session boundaries. NT's
        // SessionIterator is forward-only, so every query uses a fresh iterator.
        // NT takes local PC time (parameter timeLocal) and converts it into the
        // TradingHours zone; ActualSessionBegin/End are returned in local time.
        // Any exception fails closed (ineligible).
        private static bool IsInSessionForDeadFeedWindow(FeedInstrumentSnapshot snapshot)
        {
            return IsInSessionForWindow(snapshot, DEAD_FEED_THRESHOLD);
        }

        private static bool IsInSessionForWindow(FeedInstrumentSnapshot snapshot, TimeSpan window)
        {
            if (snapshot == null || snapshot.Instrument == null ||
                string.IsNullOrWhiteSpace(snapshot.FullName))
                return false;

            try
            {
                TradingHours tradingHours = snapshot.Instrument.MasterInstrument.TradingHours;
                if (tradingHours == null)
                    return false;

                DateTime nowLocal = DateTime.Now;
                DateTime windowStartLocal = nowLocal - window;

                SessionIterator windowIterator = new SessionIterator(tradingHours);
                windowIterator.GetNextSession(windowStartLocal, true);
                if (!(windowIterator.ActualSessionBegin <= windowStartLocal &&
                      windowIterator.ActualSessionEnd > nowLocal))
                    return false;

                SessionIterator nowIterator = new SessionIterator(tradingHours);
                return nowIterator.IsInSession(nowLocal, false, true);
            }
            catch (Exception ex)
            {
                Log($"FEED_SELF_HEAL_SESSION_ELIGIBILITY_FAILED instrument={snapshot.FullName} err={ex.Message}");
                return false;
            }
        }

        private static bool IsInSessionNow(FeedInstrumentSnapshot snapshot)
        {
            try
            {
                TradingHours tradingHours = snapshot.Instrument.MasterInstrument.TradingHours;
                if (tradingHours == null)
                    return false;
                return new SessionIterator(tradingHours).IsInSession(DateTime.Now, false, true);
            }
            catch (Exception)
            {
                return false;
            }
        }

        private static bool IsActiveFrontInstrument(FeedInstrumentSnapshot snapshot)
        {
            try
            {
                Instrument instrument = snapshot.Instrument;
                if (instrument == null || instrument.MasterInstrument == null)
                    return false;
                return instrument.Expiry ==
                    instrument.MasterInstrument.GetNextExpiry(DateTime.Now);
            }
            catch (Exception ex)
            {
                Log($"FEED_SELF_HEAL_FRONT_CONTRACT_FAILED instrument={snapshot.FullName} err={ex.Message}");
                return false;
            }
        }

        // Uses the same exact MarketDataStreams ownership inspection as provider
        // attribution. Ambiguous or malformed ownership fails closed: reconnecting
        // the wrong connection would be riskier than leaving a suspect feed alone.
        private static bool TryResolveInstrumentConnection(
            string instrumentFullName,
            out Connection resolvedConnection,
            out string provider)
        {
            resolvedConnection = null;
            provider = null;
            if (string.IsNullOrWhiteSpace(instrumentFullName))
                return false;

            try
            {
                foreach (Connection connection in Connection.Connections)
                {
                    if (connection == null) continue;
                    bool malformed = false;
                    if (ConnectionOwnsInstrument(connection, instrumentFullName, ref malformed))
                    {
                        if (resolvedConnection != null)
                            return false;
                        resolvedConnection = connection;
                    }
                    if (malformed)
                        return false;
                }

                if (resolvedConnection == null)
                    return false;
                provider = ProviderLabel(resolvedConnection.Options.Provider);
                return !string.IsNullOrEmpty(provider);
            }
            catch (Exception ex)
            {
                Log($"FEED_SELF_HEAL_CONNECTION_RESOLVE_FAILED instrument={instrumentFullName} err={ex.Message}");
                resolvedConnection = null;
                provider = null;
                return false;
            }
        }

        // Issue #1590 ISC-18: resolve the NT connection provider that actually OWNS
        // the instrument's market-data stream so heartbeat evidence identifies the
        // data source (IBKR, Rithmic, Provider31, ...) rather than the first
        // configured connection name. NT 8.1.8.1 keeps a non-public per-connection
        // Dictionary of market-data streams; we inspect it with narrowly scoped
        // reflection and match the exact Instrument.FullName. Returns "unknown" when
        // the owner is absent, ambiguous (multiple providers), the instrument is
        // null/empty, or the reflection fails — never an inference from config
        // preference or connection-green state alone.
        private string ResolveProvider(string instrumentFullName)
        {
            if (string.IsNullOrWhiteSpace(instrumentFullName))
                return "unknown";

            HashSet<string> owners = null;
            bool reflectionFailed = false;
            try
            {
                owners = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                // Connection.Connections is a static List<Connection> of all
                // configured connections (IB, Rithmic, Tradovate, etc.).
                foreach (Connection conn in Connection.Connections)
                {
                    if (conn == null) continue;

                    bool malformed = false;
                    if (ConnectionOwnsInstrument(conn, instrumentFullName, ref malformed))
                    {
                        // Attribute by provider enum, never by connection name.
                        // A connection named "IBKR" that is configured for another
                        // provider must NOT report IBKR.
                        string provider = ProviderLabel(conn.Options.Provider);
                        if (!string.IsNullOrEmpty(provider))
                            owners.Add(provider);
                    }
                    if (malformed)
                        reflectionFailed = true;
                }
            }
            catch (Exception ex)
            {
                Log($"RESOLVE_PROVIDER_FAILED instrument={instrumentFullName} err={ex.Message}");
                return "unknown";
            }

            if (reflectionFailed)
            {
                Log($"RESOLVE_PROVIDER_REFLECTION_FAILED instrument={instrumentFullName} — provider=unknown");
                return "unknown";
            }
            if (owners == null || owners.Count == 0)
            {
                Log($"RESOLVE_PROVIDER_UNATTRIBUTED instrument={instrumentFullName} — no connection owns this market-data stream; provider=unknown");
                return "unknown";
            }
            if (owners.Count > 1)
            {
                Log($"RESOLVE_PROVIDER_AMBIGUOUS instrument={instrumentFullName} owners=[{string.Join(",", owners)}] — provider=unknown");
                return "unknown";
            }
            foreach (string owner in owners)
                return owner;
            return "unknown";
        }

        // Canonical attribution: NT's InteractiveBrokers provider is reported as
        // the exact string "IBKR" (the executor's IBKRFeed/health gates match on
        // this string). Any other unique provider is reported by its enum name
        // (e.g. "Rithmic", "Provider31") so downstream evidence stays provider-exact.
        private static string ProviderLabel(Provider provider)
        {
            return provider == Provider.InteractiveBrokers ? "IBKR" : provider.ToString();
        }

        // Narrowly scoped reflection: instance member named exactly
        // "MarketDataStreams" (non-public per-connection dictionary on NT 8.1.8.1).
        // Property first, then field; never walks arbitrary members. A null value
        // is a valid empty stream collection. A missing member or failed getter is
        // a reflection error, which makes attribution fail closed.
        private static bool TryGetMarketDataStreams(Connection conn, out object streams)
        {
            streams = null;
            const System.Reflection.BindingFlags flags =
                System.Reflection.BindingFlags.Instance |
                System.Reflection.BindingFlags.NonPublic |
                System.Reflection.BindingFlags.Public;

            try
            {
                System.Reflection.PropertyInfo pi = conn.GetType().GetProperty("MarketDataStreams", flags);
                if (pi != null && pi.GetIndexParameters().Length == 0)
                {
                    streams = pi.GetValue(conn, null);
                    return true;
                }

                System.Reflection.FieldInfo fi = conn.GetType().GetField("MarketDataStreams", flags);
                if (fi != null)
                {
                    streams = fi.GetValue(conn);
                    return true;
                }
            }
            catch (Exception)
            {
                return false;
            }

            return false;
        }

        // Returns true when this connection's non-public MarketDataStreams
        // dictionary contains a stream whose instrument matches the exact
        // FullName. Sets reflectionError=true when the member is missing, has an
        // unexpected shape, or any reflection operation fails so the caller
        // returns "unknown" rather than making a partial attribution.
        private static bool ConnectionOwnsInstrument(Connection conn, string instrumentFullName, ref bool reflectionError)
        {
            try
            {
                object streams;
                if (!TryGetMarketDataStreams(conn, out streams))
                {
                    reflectionError = true;
                    return false;
                }
                if (streams == null)
                    return false; // a present-but-empty stream collection

                var enumerable = streams as System.Collections.IEnumerable;
                if (enumerable == null)
                {
                    reflectionError = true;
                    return false;
                }

                foreach (object entry in enumerable)
                {
                    // Dictionary entries enumerate as KeyValuePair<,>; the KEY
                    // carries the Instrument on NT 8.1.x. We check both the key
                    // and the value so a build that changes the dictionary shape
                    // still attributes correctly instead of returning unknown.
                    System.Type entryType = entry == null ? null : entry.GetType();
                    if (entryType == null || !entryType.IsGenericType ||
                        entryType.GetGenericTypeDefinition() != typeof(KeyValuePair<,>))
                    {
                        reflectionError = true;
                        return false;
                    }

                    object key = entryType.GetProperty("Key").GetValue(entry, null);
                    object value = entryType.GetProperty("Value").GetValue(entry, null);
                    if (IsInstrumentMatch(key, instrumentFullName, ref reflectionError) ||
                        IsInstrumentMatch(value, instrumentFullName, ref reflectionError))
                        return true;
                    if (reflectionError)
                        return false;
                }

                return false;
            }
            catch (Exception)
            {
                reflectionError = true;
                return false;
            }
        }

        // Checks whether a candidate object (key or value from the stream
        // dictionary) carries an Instrument matching the given FullName.
        // Handles: Instrument directly, string key, and a wrapper value that
        // exposes an Instrument property.
        private static bool IsInstrumentMatch(object candidate, string instrumentFullName, ref bool reflectionError)
        {
            if (candidate == null) return false;

            if (candidate is Instrument inst)
                return string.Equals(inst.FullName, instrumentFullName, StringComparison.Ordinal);

            string s = candidate as string;
            if (s != null)
                return string.Equals(s, instrumentFullName, StringComparison.Ordinal);

            // The stream value may be a wrapper object exposing an Instrument property.
            try
            {
                System.Reflection.PropertyInfo pi = candidate.GetType().GetProperty("Instrument");
                if (pi == null)
                    return false;
                object inner = pi.GetValue(candidate, null);
                if (inner is Instrument innerInst)
                    return string.Equals(innerInst.FullName, instrumentFullName, StringComparison.Ordinal);
                return false;
            }
            catch (Exception)
            {
                reflectionError = true;
                return false;
            }
        }

        private async Task PostHeartbeatAsync(string json, string instrument, long startMs)
        {
            string url = HEARTBEAT_PRIMARY;
            try
            {
                using (var content = new StringContent(json, Encoding.UTF8, "application/json"))
                using (var response = await _http.PostAsync(url, content).ConfigureAwait(false))
                {
                    response.EnsureSuccessStatusCode();
                    long ms = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() - startMs;
                    Log($"HEARTBEAT_POSTED instrument={instrument} status={(int)response.StatusCode} latency={ms}ms url={url}");
                }
                return;
            }
            catch (Exception ex)
            {
                Log($"HEARTBEAT_POST_RETRY instrument={instrument} primary_err={ex.Message} trying fallback");
            }

            url = HEARTBEAT_FALLBACK;
            try
            {
                using (var content = new StringContent(json, Encoding.UTF8, "application/json"))
                using (var response = await _http.PostAsync(url, content).ConfigureAwait(false))
                {
                    response.EnsureSuccessStatusCode();
                    long ms = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() - startMs;
                    Log($"HEARTBEAT_POSTED(fallback) instrument={instrument} status={(int)response.StatusCode} latency={ms}ms url={url}");
                }
            }
            catch (Exception ex)
            {
                Log($"HEARTBEAT_POST_FAILED instrument={instrument} err={ex.Message} — heartbeat dropped");
            }
        }

        // ── Helpers ───────────────────────────────────────────────────────────

        private static string ConfigReceiptPath()
        {
            string localAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            int ntPid = Process.GetCurrentProcess().Id;
            return Path.Combine(
                localAppData,
                "Ralph",
                "TickHeartbeat",
                $"heartbeat-config-{ntPid}.json");
        }

        // This receipt is intentionally non-secret runtime evidence for the
        // deployment checker. Keep it tiny and replace it atomically so a reader
        // never accepts a partially-written startup state. Receipt I/O is
        // diagnostic: a failure must not stop an otherwise healthy exporter.
        private static void WriteConfigReceipt(bool configured)
        {
            string temporaryPath = null;
            try
            {
                Process process = Process.GetCurrentProcess();
                DateTime startUtc = process.StartTime.ToUniversalTime();
                long ntStartUnixSeconds = (long)Math.Floor(
                    (startUtc - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)).TotalSeconds);
                string path = ConfigReceiptPath();
                string directory = Path.GetDirectoryName(path);
                Directory.CreateDirectory(directory);
                temporaryPath = path + ".tmp-" + Guid.NewGuid().ToString("N");
                var receipt = new Dictionary<string, object>
                {
                    ["addonVersion"] = ADDON_VERSION,
                    ["ntPid"] = process.Id,
                    ["ntStartUnixSeconds"] = ntStartUnixSeconds,
                    ["configured"] = configured,
                };
                File.WriteAllText(temporaryPath, JsonConvert.SerializeObject(receipt));
                if (File.Exists(path))
                    File.Replace(temporaryPath, path, null);
                else
                    File.Move(temporaryPath, path);
                temporaryPath = null;
            }
            catch (Exception)
            {
                if (!string.IsNullOrEmpty(temporaryPath))
                {
                    try { File.Delete(temporaryPath); }
                    catch (Exception) { }
                }
                Log($"CONFIG_RECEIPT_WRITE_FAILED configured={configured}");
            }
        }

        // Feed self-heal defaults to the compiled constant but can be disabled
        // without a source change. The trimmed, case-insensitive values 0, false,
        // off, and no are all kill-switch values; other values retain the default.
        private static bool ReadFeedSelfHealEnabled()
        {
            if (!FEED_SELF_HEAL_ENABLED)
                return false;

            try
            {
                string value = Environment.GetEnvironmentVariable(
                    FEED_SELF_HEAL_ENV,
                    EnvironmentVariableTarget.User);
                if (value == null)
                    return true;

                string normalized = value.Trim();
                return !string.Equals(normalized, "0", StringComparison.OrdinalIgnoreCase) &&
                    !string.Equals(normalized, "false", StringComparison.OrdinalIgnoreCase) &&
                    !string.Equals(normalized, "off", StringComparison.OrdinalIgnoreCase) &&
                    !string.Equals(normalized, "no", StringComparison.OrdinalIgnoreCase);
            }
            catch (Exception)
            {
                // An inaccessible User environment cannot prove that an operator
                // did not set the kill switch, so fail safe by disabling recovery.
                Log("FEED_SELF_HEAL_DISABLED reason=user_environment_unreadable");
                return false;
            }
        }

        // Resolve the same User-scoped value that a restarted NinjaTrader process
        // receives. Process/environment-machine fallbacks would make source parity
        // depend on how NT was launched and could silently select another secret.
        // Return null for every unusable value so Configure fails closed without
        // ever placing the credential in logs.
        private static string ReadUserAuthToken()
        {
            string token;
            try
            {
                token = Environment.GetEnvironmentVariable(
                    AUTH_TOKEN_ENV,
                    EnvironmentVariableTarget.User);
            }
            catch (Exception)
            {
                // Environment access failures are configuration failures. Keep
                // the exception (and any platform detail) out of NT output.
                return null;
            }

            if (string.IsNullOrWhiteSpace(token))
                return null;

            token = token.Trim();
            if (token.Equals("REPLACE_WITH_RALPH_NT_WEBHOOK_TOKEN", StringComparison.Ordinal) ||
                token.Equals("your-token-here", StringComparison.OrdinalIgnoreCase) ||
                token.Equals("placeholder", StringComparison.OrdinalIgnoreCase))
                return null;

            // AuthenticationHeaderValue rejects control characters, but reject
            // them explicitly before header construction so malformed User
            // environment input always follows the same inactive path.
            foreach (char ch in token)
                if (char.IsControl(ch))
                    return null;

            return token;
        }

        private static void Log(string msg) =>
            NinjaTrader.Code.Output.Process($"[RalphTickHeartbeatExporter] {msg}", PrintTo.OutputTab1);
    }
}

// ===== FEED_SELF_HEAL_CORE_BEGIN =====
// Pure decision core for the IBKR feed self-heal (#2115 v2). It references no
// NinjaTrader type, performs no I/O and reads no clock: the AddOn adapter
// supplies an observation, applies the returned action, and persists memory.
// scripts/__tests__/nt_feed_self_heal_core.test.sh extracts this block verbatim
// and compiles it with mono against executable unit tests.
//
// Design invariants:
//   1. One owner. Step() is the only source of Disconnect and Connect, and it
//      returns at most one action per evaluation.
//   2. Durable obligation. A heal persists ObligationActive BEFORE Disconnect.
//      While it is set, the machine keeps restoring the named IBKR connection
//      (Disconnecting -> Reconnecting -> Verifying) across failed attempts, UTC
//      day changes, kill-switch changes, and addon reloads (a fresh instance
//      loads the obligation and resumes in Reconnecting). It clears only after
//      the connection has been continuously Connected+PriceConnected for
//      VerifyGreenDuration.
//   3. No duplicate sessions. Connect is issued only when the named connection
//      is observed fully Disconnected (or absent); Transitional, Unknown, and
//      Connected-without-price all wait.
//   4. Conservative detection. A heal starts only on a green connection whose
//      dead active fronts went silent together (a clustered subscription loss,
//      not staggered natural quiet), with a fresh same-connection peer, for
//      two consecutive evaluations, within a persisted per-UTC-day cap.
namespace NinjaTrader.NinjaScript.AddOns.RalphFeedSelfHeal
{
    using System;
    using System.Collections.Generic;

    public enum HealPhase { Idle = 0, Disconnecting = 1, Reconnecting = 2, Verifying = 3 }

    // Observed state of the named IBKR connection(s). Transitional covers
    // Connecting, ConnectionLost (NT's own retry), and Disconnecting.
    public enum LinkState { Unknown = 0, Disconnected = 1, Transitional = 2, Connected = 3 }

    public enum HealAction { None = 0, PersistAndDisconnect = 1, Connect = 2 }

    public sealed class HealMemory
    {
        // In-memory machine state. Durations use the adapter's MONOTONIC clock
        // (seconds; < 0 means "not set") so a wall-clock correction can neither
        // skip nor shorten a deadline. GreenSinceUtc is informational only; the
        // adapter verifies recovery against monotonic arrival stamps.
        public HealPhase Phase = HealPhase.Idle;
        public double PhaseStartedMono = -1;
        public string SuspectKey;
        public int SuspectCount;
        public int ConnectAttempts;
        public double LastConnectMono = -1;
        public double GreenSinceMono = -1;
        public DateTime GreenSinceUtc = DateTime.MinValue;
        // Obligation age = wall-clock age when this instance took it over
        // (ObligationAgeBaseSeconds, measured once) + monotonic time since then.
        public double ObligationMonoStart = -1;
        public double ObligationAgeBaseSeconds;

        // Persisted state (the adapter writes these to disk).
        public DateTime UtcDay = DateTime.MinValue;
        public int HealsToday;
        public DateTime LockoutUtcDay = DateTime.MinValue;
        public bool ObligationActive;
        public string ObligationName;
        public DateTime ObligationSinceUtc = DateTime.MinValue;

        public HealMemory Clone()
        {
            return (HealMemory)MemberwiseClone();
        }
    }

    public sealed class HealObservation
    {
        public DateTime NowUtc;       // wall clock: UTC day + arrival comparisons only
        public double MonoSeconds;    // monotonic clock: every duration
        public double SecondsSinceStartup;
        public bool Terminating;
        public bool HealEnabled;      // kill switch; gates only NEW heals
        public bool StateReadable;    // persisted state loaded (missing file = readable)

        // Detection evidence for the best IBKR candidate connection (Idle only).
        public string CandidateKey;   // connection options name, null when none
        public LinkState CandidateLink;
        public bool CandidatePriceConnected;
        public int EligibleCount;     // in-session active fronts with a known arrival
        public int DeadCount;         // eligible fronts silent >= the dead threshold
        public int DeadClusterCount;  // largest set of dead fronts silent together
        public int FreshPeerCount;
        // All-dead branch (#2156): eligible fronts also in one session across the
        // whole AllDeadThreshold window, and the age of the FRESHEST dead arrival.
        public int AllDeadWindowEligibleCount;
        public double FreshestDeadAgeSeconds = -1;

        // The obligation's named connection (Disconnecting/Reconnecting/Verifying).
        public LinkState TargetLink;
        public bool TargetPriceConnected;

        // Verification evidence: previously-dead fronts still session-eligible,
        // and how many of them delivered data after the connection turned green.
        public int VerifyEligibleCount;
        public int VerifyRecoveredCount;
    }

    public sealed class HealDecision
    {
        public HealAction Action = HealAction.None;
        public string Event;          // null = nothing to log
        public bool PersistNeeded;
    }

    public static class HealCore
    {
        public const int RequiredEvaluations = 2;
        public const int MaxHealsPerUtcDay = 2;
        public const int MinDeadCount = 3;
        public const int FastRetryAttempts = 4;
        public static readonly TimeSpan DeadClusterWindow = TimeSpan.FromSeconds(180);
        // All-dead branch threshold: 2 x the 10-minute dead threshold (#2156).
        public static readonly TimeSpan AllDeadThreshold = TimeSpan.FromMinutes(20);
        public static readonly TimeSpan DisconnectObserveTimeout = TimeSpan.FromSeconds(120);
        public static readonly TimeSpan StartupGrace = TimeSpan.FromSeconds(90);
        public static readonly TimeSpan FastRetryInterval = TimeSpan.FromSeconds(90);
        public static readonly TimeSpan SlowRetryInterval = TimeSpan.FromMinutes(5);
        public static readonly TimeSpan VerifyGreenDuration = TimeSpan.FromMinutes(5);
        public static readonly TimeSpan ObligationMaxAge = TimeSpan.FromHours(24);

        // Largest number of arrival times that fit inside one window. A dead
        // subscription silences its instruments together (2026-10-08: 18 fronts
        // within 36s at the 09:00 UTC IBKR reset); natural quiet is staggered.
        public static int LargestCluster(IList<DateTime> arrivals, TimeSpan window)
        {
            if (arrivals == null || arrivals.Count == 0) return 0;
            var sorted = new List<DateTime>(arrivals);
            sorted.Sort();
            int best = 0;
            int start = 0;
            for (int end = 0; end < sorted.Count; end++)
            {
                while (sorted[end] - sorted[start] > window) start++;
                int size = end - start + 1;
                if (size > best) best = size;
            }
            return best;
        }

        // Same rule on monotonic seconds (what the adapter uses).
        public static int LargestCluster(IList<double> arrivalSeconds, double windowSeconds)
        {
            if (arrivalSeconds == null || arrivalSeconds.Count == 0) return 0;
            var sorted = new List<double>(arrivalSeconds);
            sorted.Sort();
            int best = 0;
            int start = 0;
            for (int end = 0; end < sorted.Count; end++)
            {
                while (sorted[end] - sorted[start] > windowSeconds) start++;
                int size = end - start + 1;
                if (size > best) best = size;
            }
            return best;
        }

        public static bool DetectionHolds(HealObservation o)
        {
            return DetectionTrigger(o) != null;
        }

        // "peer": a clustered dead set (>= 3 and >= 50% of eligible fronts) while a
        //   fresh same-connection peer proves the connection still delivers data.
        // "all_dead": EVERY eligible front (>= 3) is dead, all of them in one
        //   session across the whole AllDeadThreshold window, and even the freshest
        //   dead arrival is AllDeadThreshold old. IB re-subscriptions after a
        //   price-feed reset sometimes leave every front dead (2026-10-08 7.8h,
        //   2026-10-09 10 min), when no fresh peer can exist (#2156).
        // Both require a green connection and price feed.
        public static string DetectionTrigger(HealObservation o)
        {
            if (o == null || string.IsNullOrEmpty(o.CandidateKey) ||
                o.CandidateLink != LinkState.Connected || !o.CandidatePriceConnected ||
                o.EligibleCount <= 0)
                return null;
            if (o.FreshPeerCount >= 1 &&
                o.DeadClusterCount >= MinDeadCount &&
                o.DeadClusterCount * 2 >= o.EligibleCount)
                return "peer";
            if (o.FreshPeerCount == 0 &&
                o.EligibleCount >= MinDeadCount &&
                o.DeadCount == o.EligibleCount &&
                o.AllDeadWindowEligibleCount == o.EligibleCount &&
                o.FreshestDeadAgeSeconds >= AllDeadThreshold.TotalSeconds)
                return "all_dead";
            return null;
        }

        public static HealDecision Step(HealMemory m, HealObservation o)
        {
            var d = new HealDecision();
            if (m == null || o == null || o.Terminating)
                return d; // Never act during teardown; a persisted obligation resumes in the next instance.

            DateTime now = o.NowUtc;
            if (m.UtcDay != now.Date)
            {
                m.UtcDay = now.Date;
                m.HealsToday = 0;
                d.PersistNeeded = true;
            }

            switch (m.Phase)
            {
                case HealPhase.Idle:
                    StepIdle(m, o, d);
                    break;
                case HealPhase.Disconnecting:
                    if (o.TargetLink == LinkState.Disconnected)
                    {
                        EnterReconnecting(m, o);
                        d.Event = "DISCONNECT_OBSERVED";
                    }
                    else if (Elapsed(o.MonoSeconds, m.PhaseStartedMono) >= DisconnectObserveTimeout.TotalSeconds)
                    {
                        // Never strand: whatever the old instance reports, the
                        // obligation continues and Reconnecting owns the outcome.
                        EnterReconnecting(m, o);
                        d.Event = "DISCONNECT_UNOBSERVED";
                    }
                    break;
                case HealPhase.Reconnecting:
                    StepReconnecting(m, o, d);
                    break;
                case HealPhase.Verifying:
                    StepVerifying(m, o, d);
                    break;
            }
            return d;
        }

        private static void StepIdle(HealMemory m, HealObservation o, HealDecision d)
        {
            DateTime now = o.NowUtc;
            if (m.ObligationActive)
            {
                EnterReconnecting(m, o);
                d.Event = "OBLIGATION_RESUMED";
                return;
            }

            if (!o.StateReadable || !o.HealEnabled || !DetectionHolds(o))
            {
                m.SuspectKey = null;
                m.SuspectCount = 0;
                return;
            }

            if (string.Equals(m.SuspectKey, o.CandidateKey, StringComparison.OrdinalIgnoreCase))
                m.SuspectCount++;
            else
            {
                m.SuspectKey = o.CandidateKey;
                m.SuspectCount = 1;
            }
            if (m.SuspectCount < RequiredEvaluations)
                return;

            if (m.LockoutUtcDay == now.Date)
            {
                d.Event = "SUPPRESSED_LOCKOUT";
                return;
            }
            if (m.HealsToday >= MaxHealsPerUtcDay)
            {
                d.Event = "SUPPRESSED_DAILY_CAP";
                return;
            }

            m.HealsToday++;
            m.ObligationActive = true;
            m.ObligationName = o.CandidateKey;
            m.ObligationSinceUtc = now;
            m.ObligationMonoStart = o.MonoSeconds;
            m.ObligationAgeBaseSeconds = 0;
            m.SuspectKey = null;
            m.SuspectCount = 0;
            Enter(m, HealPhase.Disconnecting, o);
            d.Action = HealAction.PersistAndDisconnect;
            d.PersistNeeded = true;
            d.Event = "HEAL_STARTED";
        }

        private static void StepReconnecting(HealMemory m, HealObservation o, HealDecision d)
        {
            DateTime now = o.NowUtc;
            if (o.TargetLink == LinkState.Connected && o.TargetPriceConnected)
            {
                Enter(m, HealPhase.Verifying, o);
                m.GreenSinceMono = o.MonoSeconds;
                m.GreenSinceUtc = now;
                d.Event = "RECONNECTED";
                return;
            }

            // After the obligation's maximum age, stop issuing Connect but keep
            // the obligation: it still clears once the connection is healthy.
            if (ObligationAgeSeconds(m, o) >= ObligationMaxAge.TotalSeconds)
            {
                d.Event = "OBLIGATION_EXPIRED";
                return;
            }

            // Only a fully Disconnected (or absent) connection may receive
            // Connect. Anything else may already own a session.
            if (o.TargetLink != LinkState.Disconnected)
                return;
            if (o.SecondsSinceStartup < StartupGrace.TotalSeconds)
                return; // NT's own ConnectOnStartup may still be reconnecting.

            TimeSpan interval = m.ConnectAttempts < FastRetryAttempts ? FastRetryInterval : SlowRetryInterval;
            if (m.LastConnectMono >= 0 && Elapsed(o.MonoSeconds, m.LastConnectMono) < interval.TotalSeconds)
                return;

            m.ConnectAttempts++;
            m.LastConnectMono = o.MonoSeconds;
            d.Action = HealAction.Connect;
            d.Event = "CONNECT_ATTEMPT";
        }

        private static void StepVerifying(HealMemory m, HealObservation o, HealDecision d)
        {
            DateTime now = o.NowUtc;
            if (!(o.TargetLink == LinkState.Connected && o.TargetPriceConnected))
            {
                // Keep the attempt history so retries stay rate-limited.
                m.Phase = HealPhase.Reconnecting;
                m.PhaseStartedMono = o.MonoSeconds;
                m.GreenSinceMono = -1;
                m.GreenSinceUtc = DateTime.MinValue;
                d.Event = "VERIFY_LOST_GREEN";
                return;
            }
            if (Elapsed(o.MonoSeconds, m.GreenSinceMono) < VerifyGreenDuration.TotalSeconds)
                return;

            m.ObligationActive = false;
            m.ObligationName = null;
            m.ObligationSinceUtc = DateTime.MinValue;
            m.ObligationMonoStart = -1;
            m.ObligationAgeBaseSeconds = 0;
            d.PersistNeeded = true;
            if (o.VerifyEligibleCount <= 0)
                d.Event = "VERIFY_INCONCLUSIVE";
            else if (o.VerifyRecoveredCount >= o.VerifyEligibleCount)
                d.Event = "RECOVERED";
            else
            {
                m.LockoutUtcDay = now.Date;
                d.Event = "INEFFECTIVE";
            }
            Enter(m, HealPhase.Idle, o);
        }

        private static void EnterReconnecting(HealMemory m, HealObservation o)
        {
            Enter(m, HealPhase.Reconnecting, o);
            m.ConnectAttempts = 0;
            m.LastConnectMono = -1;
            // An obligation resumed from disk starts its monotonic age clock here;
            // the adapter set ObligationAgeBaseSeconds from the persisted time.
            if (m.ObligationActive && m.ObligationMonoStart < 0)
                m.ObligationMonoStart = o.MonoSeconds;
        }

        private static void Enter(HealMemory m, HealPhase phase, HealObservation o)
        {
            m.Phase = phase;
            m.PhaseStartedMono = o.MonoSeconds;
            if (phase != HealPhase.Verifying)
            {
                m.GreenSinceMono = -1;
                m.GreenSinceUtc = DateTime.MinValue;
            }
        }

        public static double ObligationAgeSeconds(HealMemory m, HealObservation o)
        {
            if (!m.ObligationActive) return 0;
            double inProcess = m.ObligationMonoStart < 0 ? 0 : Math.Max(0, o.MonoSeconds - m.ObligationMonoStart);
            return Math.Max(0, m.ObligationAgeBaseSeconds) + inProcess;
        }

        // Monotonic elapsed seconds; an unset start (< 0) reads as "long ago".
        private static double Elapsed(double nowMono, double sinceMono)
        {
            if (sinceMono < 0) return double.MaxValue;
            return Math.Max(0, nowMono - sinceMono);
        }
    }
}
// ===== FEED_SELF_HEAL_CORE_END =====
