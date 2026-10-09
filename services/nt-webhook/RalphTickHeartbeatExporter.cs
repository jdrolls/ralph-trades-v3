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
// BOUNDED SELF-HEAL: this addon exports liveness and, when an IBKR connection
//   remains green while only a subset of active-front subscriptions goes silent,
//   can perform one bounded corrective reconnect. It is IBKR-only, rate-limited,
//   evaluates and recovers only on NT's main thread, and has the RALPH_NT_FEED_SELF_HEAL kill switch
//   (0, false, off, or no).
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
        private const string ADDON_VERSION = "v2026-10-09-tracked-roots";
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

        // Self-heal only when one active front contract is quiet while a peer on
        // the same otherwise-green connection is still updating. This avoids
        // reconnecting a market that is collectively closed or halted.
        private static readonly TimeSpan DEAD_FEED_THRESHOLD = TimeSpan.FromMinutes(10);
        // Every eligible front dead, with no fresh peer to prove the feed is
        // otherwise alive, waits twice as long before healing (#2156).
        private static readonly TimeSpan ALL_DEAD_FEED_THRESHOLD = TimeSpan.FromTicks(DEAD_FEED_THRESHOLD.Ticks * 2);
        private static readonly TimeSpan FRESH_PEER_MAX_AGE = TimeSpan.FromMinutes(2);
        private static readonly TimeSpan FEED_SELF_HEAL_DISCONNECT_TIMEOUT = TimeSpan.FromSeconds(120);
        private static readonly TimeSpan FEED_SELF_HEAL_CONNECT_TIMEOUT = TimeSpan.FromSeconds(90);
        private static readonly TimeSpan FEED_SELF_HEAL_INEFFECTIVE_CHECK_DELAY = TimeSpan.FromMinutes(5);
        // Every non-terminal phase is bounded by elapsed real time, measured on a
        // monotonic clock so a wall-clock step cannot stall a deadline (#2115 r5).
        // CONNECTING consumes one attempt per FEED_SELF_HEAL_CONNECT_TIMEOUT even
        // while a matching connection is still Connecting (or Connected without
        // price), so it reaches STUCK after at most MAX_CONNECT_ATTEMPTS timeouts.
        // MAX_DURATION is an independent backstop over the whole recovery:
        // 120s disconnect + 4 x 90s connect + 300s verify = 780s < 900s.
        private const int FEED_SELF_HEAL_MAX_CONNECT_ATTEMPTS = 4;
        private static readonly TimeSpan FEED_SELF_HEAL_MAX_DURATION = TimeSpan.FromMinutes(15);
        private static readonly Stopwatch FEED_SELF_HEAL_CLOCK = Stopwatch.StartNew();
        private const int FEED_SELF_HEAL_REQUIRED_EVALUATIONS = 2;
        private const int FEED_SELF_HEAL_MAX_RECONNECTS_PER_UTC_DAY = 2;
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
            public DateTime LastMarketDataArrivalUtc;
        }

        private class FeedConnectionEvidence
        {
            public Connection Connection;
            public string Provider;
            public readonly List<FeedInstrumentSnapshot> ActiveFrontInstruments =
                new List<FeedInstrumentSnapshot>();
        }

        private enum FeedSelfHealPhase
        {
            Idle,
            Disconnecting,
            Connecting,
            Verifying,
            Stuck,
        }

        private enum FeedSelfHealAction
        {
            None,
            Disconnect,
            Connect,
            ResultOk,
            DisconnectUnobservedCritical,
            ReconnectFailedCritical,
            IneffectiveCritical,
            Recovered,
            AbortedTerminating,
            ConnectAttemptTimedOut,
            ConnectSuppressedMatchingActive,
            HealDeadlineCritical,
        }

        private class FeedSelfHealTransition
        {
            public FeedSelfHealPhase NextPhase;
            public FeedSelfHealAction Action;
            public int NextAttempts;
        }

        // All recovery state is global: only IBKR is eligible, and connection-name
        // keys can change as NT replaces a connection during reconnect. Never call
        // a NinjaTrader API while this lock is held.
        private readonly object _feedSelfHealLock = new object();
        private FeedSelfHealPhase _feedSelfHealPhase = FeedSelfHealPhase.Idle;
        private bool _healInFlight;
        private Connection _healConnection;
        private ConnectOptions _healOptions;
        private DateTime _healPhaseStartedUtc;
        // Monotonic seconds (FEED_SELF_HEAL_CLOCK) for deadlines only; the UTC
        // phase start above is kept for comparison with tick-arrival times.
        private double _healPhaseStartedMono;
        private double _healStartedMono;
        // Incremented on every phase write so a stale evaluation can never apply
        // a transition computed against an older phase instance.
        private long _healGeneration;
        private int _healConnectAttempts;
        private HashSet<string> _healDeadInstruments;
        private int _consecutiveSuspectEvaluations;
        private ConnectOptions _suspectOptions;
        private DateTime _healUtcDay;
        private int _healsToday;
        private bool _dailyCapSuppressedLogged;
        private DateTime _ineffectiveLockoutUtcDay;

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

                string authToken = ReadUserAuthToken();
                if (authToken == null)
                {
                    Log($"Configure blocked version={ADDON_VERSION} — {AUTH_TOKEN_ENV} is absent, empty, or a placeholder in the Windows User environment; exporter inactive");
                    return;
                }

                _http = new HttpClient { Timeout = TimeSpan.FromSeconds(10) };
                _http.DefaultRequestHeaders.Authorization =
                    new AuthenticationHeaderValue("Bearer", authToken);
                _isTerminating = false;
                _feedSelfHealEnabled = ReadFeedSelfHealEnabled();

                // First heartbeat 30s after init so subscriptions can populate.
                _heartbeatTimer = new Timer(
                    _ => SafeFireHeartbeats(),
                    null,
                    TimeSpan.FromSeconds(30),
                    HEARTBEAT_INTERVAL);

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
                // The heartbeat timer is disposed below, so no later watchdog
                // evaluation is guaranteed to observe _isTerminating. Clear any
                // in-flight recovery here, directly, on every termination (#2115 r5).
                AbortFeedSelfHealForTermination();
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
                        st.LastMarketDataArrivalUtc = arrivalUtc;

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

                        try { EvaluateFeedSelfHeal(); }
                        catch (Exception ex)
                        {
                            Log($"FEED_SELF_HEAL_WATCHDOG_FAILED err={ex.Message}");
                            // Backstop: an unexpected failure never leaves a
                            // recovery in flight with no owner.
                            FailInFlightFeedSelfHealClosed("watchdog_exception");
                        }
                        finally { Interlocked.Exchange(ref _feedSelfHealEvaluationInFlight, 0); }
                    });
                }
                catch (Exception ex)
                {
                    Interlocked.Exchange(ref _feedSelfHealEvaluationInFlight, 0);
                    Log($"FEED_SELF_HEAL_WATCHDOG_POST_FAILED err={ex.Message}");
                }
            }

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

        // ── IBKR dead-subscription self-heal (runs on heartbeat timer) ────────

        // Pure decision rule for review: only a green connection with a fresh
        // same-connection peer may heal. Upstream, eligibleCount/deadCount/freshPeerCount
        // include only active fronts that were in session at both local now and
        // now-DEAD_FEED_THRESHOLD; a no-arrival subscription remains UNKNOWN.
        // Of those in-session eligible fronts, at least three and at least 50%
        // must be dead for two consecutive evaluations. Calibration (2026-10-08):
        // heals an 18-of-20 failure, but not a one-instrument grain session break.
        //
        // The peer branch can never fire when EVERY front is dead: no fresh peer
        // exists. That was the item-7 root cause (#2156). Every front froze on
        // 2026-10-08 from 09:00 to 16:47 UTC (7.8 h) and on 2026-10-09 from 04:02
        // to 04:12 UTC, with IBKR connection and price status green; an IB
        // re-subscription after a price-feed reset leaves a random subset dead,
        // sometimes all of it. ShouldSelfHealAllDead covers that case under a
        // stricter rule. Its trigger is logged as trigger=peer|all_dead.
        private static bool ShouldSelfHeal(
            DateTime nowUtc,
            DateTime oldestDeadArrivalUtc,
            DateTime freshestPeerArrivalUtc,
            bool connectionConnected,
            bool priceConnected,
            int deadCount,
            int eligibleCount,
            int freshPeerCount,
            int consecutiveSuspectEvaluations)
        {
            bool hasDeadArrival = oldestDeadArrivalUtc != DateTime.MinValue &&
                oldestDeadArrivalUtc <= nowUtc &&
                nowUtc - oldestDeadArrivalUtc >= DEAD_FEED_THRESHOLD;
            bool hasFreshPeer = freshestPeerArrivalUtc != DateTime.MinValue &&
                freshestPeerArrivalUtc <= nowUtc &&
                nowUtc - freshestPeerArrivalUtc <= FRESH_PEER_MAX_AGE;
            bool deadSetIsLargeEnough = deadCount >= 3 &&
                eligibleCount > 0 &&
                deadCount * 2 >= eligibleCount;

            return connectionConnected &&
                priceConnected &&
                deadSetIsLargeEnough &&
                freshPeerCount > 0 &&
                hasDeadArrival &&
                hasFreshPeer &&
                consecutiveSuspectEvaluations >= FEED_SELF_HEAL_REQUIRED_EVALUATIONS;
        }

        // Stricter all-dead rule (#2156): a green connection and price feed, at
        // least three in-session eligible fronts, ALL of them dead, every one of
        // them in session across the whole ALL_DEAD_FEED_THRESHOLD window, and the
        // FRESHEST dead arrival at least ALL_DEAD_FEED_THRESHOLD (2x
        // DEAD_FEED_THRESHOLD) old, for the same required consecutive evaluations.
        // Measuring from the freshest arrival means the whole fleet has been
        // silent for the full window, not just its oldest member (Sol r1). The daily cap,
        // ineffective lockout, single-flight, kill switch and session filter
        // apply exactly as for the peer branch.
        private static bool ShouldSelfHealAllDead(
            DateTime nowUtc,
            DateTime freshestDeadArrivalUtc,
            bool connectionConnected,
            bool priceConnected,
            int deadCount,
            int eligibleCount,
            int allDeadWindowEligibleCount,
            int consecutiveSuspectEvaluations)
        {
            bool allDeadLongEnough = freshestDeadArrivalUtc != DateTime.MinValue &&
                freshestDeadArrivalUtc <= nowUtc &&
                nowUtc - freshestDeadArrivalUtc >= ALL_DEAD_FEED_THRESHOLD;

            return connectionConnected &&
                priceConnected &&
                eligibleCount >= 3 &&
                deadCount == eligibleCount &&
                allDeadWindowEligibleCount == eligibleCount &&
                allDeadLongEnough &&
                consecutiveSuspectEvaluations >= FEED_SELF_HEAL_REQUIRED_EVALUATIONS;
        }

        // Runs only from Globals.MainThreadDispatcher. The timer merely posts it;
        // therefore all connection, ownership, session, expiry, and status reads
        // below occur on NT's main thread. Calibration (2026-10-08) is unchanged.
        private void EvaluateFeedSelfHeal()
        {
            DateTime nowUtc = DateTime.UtcNow;
            ResetFeedSelfHealDayIfNeeded(nowUtc);

            FeedSelfHealPhase phase;
            lock (_feedSelfHealLock)
                phase = _feedSelfHealPhase;

            // A started recovery advances independently of current detection
            // evidence. VERIFYING still needs a lock-safe tick-arrival snapshot.
            if (phase != FeedSelfHealPhase.Idle)
            {
                AdvanceFeedSelfHealState(nowUtc, SnapshotFeedInstruments());
                return;
            }

            if (!_feedSelfHealEnabled || _isTerminating)
                return;

            FeedConnectionEvidence candidate = null;
            foreach (FeedInstrumentSnapshot instrument in SnapshotFeedInstruments())
            {
                if (!IsActiveFrontInstrument(instrument))
                    continue;

                Connection connection;
                string provider;
                if (!TryResolveInstrumentConnection(instrument.FullName, out connection, out provider) ||
                    !FEED_SELF_HEAL_PROVIDERS.Contains(provider))
                    continue;

                // A global machine has one candidate at a time. Keep the first
                // connection encountered for this fast evaluation.
                if (candidate == null)
                    candidate = new FeedConnectionEvidence { Connection = connection, Provider = provider };
                if (ReferenceEquals(candidate.Connection, connection))
                    candidate.ActiveFrontInstruments.Add(instrument);
            }

            if (candidate == null)
            {
                ResetSuspectEvaluations();
                return;
            }
            EvaluateIdleFeedSelfHeal(candidate, nowUtc);
        }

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
                        instrument.LastMarketDataArrivalUtc = state.LastMarketDataArrivalUtc;
                }
            }
            return instruments;
        }

        // A front is counted only when its own TradingHours says it is in an
        // intraday session both now and one complete dead-feed window ago. This
        // excludes holidays, early closes, and session boundaries from dead, fresh,
        // and denominator evidence. SessionIterator exceptions fail closed.
        //
        // SessionIterator is stateful and forward-only: once it has advanced to
        // the session containing `now`, a query for an EARLIER time is not
        // reliable. Each query therefore gets its own freshly constructed
        // iterator (never cached, never shared), and the older instant is
        // queried first (#2115 r5). NT8 signature is
        // IsInSession(DateTime timeLocal, bool includesEndTimeStamp, bool isIntraDay):
        // both instants are local DateTime.Now-based, the session end timestamp
        // is excluded (false), and only intraday sessions count (true).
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

                SessionIterator windowStartIterator = new SessionIterator(tradingHours);
                if (!windowStartIterator.IsInSession(windowStartLocal, false, true))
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

        // IDLE detection retains the calibrated rule above; this method only makes
        // the global, two-consecutive-evaluation decision and starts one recovery.
        private void EvaluateIdleFeedSelfHeal(FeedConnectionEvidence evidence, DateTime nowUtc)
        {
            var dead = new List<string>();
            var freshPeers = new List<string>();
            int eligibleCount = 0;
            int allDeadWindowEligibleCount = 0;
            DateTime oldestDead = DateTime.MinValue;
            DateTime freshestDead = DateTime.MinValue;
            DateTime freshestPeer = DateTime.MinValue;
            foreach (FeedInstrumentSnapshot instrument in evidence.ActiveFrontInstruments)
            {
                if (!IsInSessionForDeadFeedWindow(instrument) ||
                    instrument.LastMarketDataArrivalUtc == DateTime.MinValue)
                    continue;
                DateTime arrival = instrument.LastMarketDataArrivalUtc;
                eligibleCount++;
                // The all-dead branch needs session coverage across its longer
                // window too, so a session boundary inside it cannot fake a freeze.
                if (IsInSessionForWindow(instrument, ALL_DEAD_FEED_THRESHOLD))
                    allDeadWindowEligibleCount++;
                if (arrival <= nowUtc && nowUtc - arrival >= DEAD_FEED_THRESHOLD)
                {
                    dead.Add(instrument.FullName);
                    if (oldestDead == DateTime.MinValue || arrival < oldestDead) oldestDead = arrival;
                    if (arrival > freshestDead) freshestDead = arrival;
                }
                if (arrival <= nowUtc && nowUtc - arrival <= FRESH_PEER_MAX_AGE)
                {
                    freshPeers.Add(instrument.FullName);
                    if (arrival > freshestPeer) freshestPeer = arrival;
                }
            }

            bool connected;
            bool priceConnected;
            ConnectOptions options;
            try
            {
                connected = evidence.Connection.Status == ConnectionStatus.Connected;
                priceConnected = evidence.Connection.PriceStatus == ConnectionStatus.Connected;
                options = evidence.Connection.Options;
            }
            catch (Exception ex)
            {
                ResetSuspectEvaluations();
                Log($"FEED_SELF_HEAL_STATUS_FAILED provider=IBKR err={ex.Message}");
                return;
            }

            string trigger = null;
            if (ShouldSelfHeal(nowUtc, oldestDead, freshestPeer, connected,
                    priceConnected, dead.Count, eligibleCount, freshPeers.Count,
                    FEED_SELF_HEAL_REQUIRED_EVALUATIONS))
                trigger = "peer";
            else if (ShouldSelfHealAllDead(nowUtc, freshestDead, connected,
                    priceConnected, dead.Count, eligibleCount, allDeadWindowEligibleCount,
                    FEED_SELF_HEAL_REQUIRED_EVALUATIONS))
                trigger = "all_dead";
            bool condition = trigger != null;
            bool suppressDailyCap = false;
            int healsToday = 0;
            bool start = false;
            lock (_feedSelfHealLock)
            {
                if (!condition)
                {
                    _consecutiveSuspectEvaluations = 0;
                    _suspectOptions = null;
                    return;
                }
                if (!OptionsMatch(options, _suspectOptions))
                {
                    _suspectOptions = options;
                    _consecutiveSuspectEvaluations = 1;
                }
                else
                    _consecutiveSuspectEvaluations++;

                // Re-check the phase under the lock: only an IDLE, not-in-flight
                // machine may dispatch Disconnect, so a recovery can never be
                // started twice (single-flight).
                if (_consecutiveSuspectEvaluations < FEED_SELF_HEAL_REQUIRED_EVALUATIONS ||
                    _healInFlight || _feedSelfHealPhase != FeedSelfHealPhase.Idle ||
                    _isTerminating || _ineffectiveLockoutUtcDay == nowUtc.Date)
                    return;
                if (_healsToday >= FEED_SELF_HEAL_MAX_RECONNECTS_PER_UTC_DAY)
                {
                    if (!_dailyCapSuppressedLogged)
                    {
                        _dailyCapSuppressedLogged = true;
                        suppressDailyCap = true;
                        healsToday = _healsToday;
                    }
                }
                else
                {
                    FeedSelfHealTransition transition = NextHealState(FeedSelfHealPhase.Idle,
                        true, null, null, false, false, 0, 0, 0, false);
                    SetHealPhaseLocked(transition.NextPhase, nowUtc);
                    _healStartedMono = _healPhaseStartedMono;
                    _healConnection = evidence.Connection;
                    _healOptions = options;
                    _healConnectAttempts = transition.NextAttempts;
                    _healDeadInstruments = new HashSet<string>(dead, StringComparer.OrdinalIgnoreCase);
                    _consecutiveSuspectEvaluations = 0;
                    _healsToday++;
                    start = true;
                }
            }
            if (suppressDailyCap)
            {
                Log($"FEED_SELF_HEAL_SUPPRESSED provider=IBKR reason=daily_cap reconnects_today={healsToday}");
                return;
            }
            if (!start) return;

            try
            {
                Log($"FEED_SELF_HEAL_RECONNECT provider=IBKR trigger={trigger} dead=[{string.Join(",", dead)}] fresh_peers=[{string.Join(",", freshPeers)}]");
                evidence.Connection.Disconnect();
            }
            catch (Exception ex)
            {
                SetFeedSelfHealStuck();
                Log($"FEED_SELF_HEAL_DISCONNECT_FAILED_CRITICAL provider=IBKR err={ex.Message}");
            }
        }

        private void AdvanceFeedSelfHealState(DateTime nowUtc, List<FeedInstrumentSnapshot> snapshots)
        {
            // Every exit from this method leaves the machine either unchanged
            // (bounded by its deadlines) or in a phase written by
            // SetHealPhaseLocked. An unexpected exception fails closed to STUCK so
            // _healInFlight can never be orphaned (#2115 r5).
            try
            {
                AdvanceFeedSelfHealStateCore(nowUtc, snapshots);
            }
            catch (Exception ex)
            {
                FailInFlightFeedSelfHealClosed("advance_exception");
                Log($"FEED_SELF_HEAL_ADVANCE_FAILED_CRITICAL provider=IBKR err={ex.Message}");
            }
        }

        private void AdvanceFeedSelfHealStateCore(DateTime nowUtc, List<FeedInstrumentSnapshot> snapshots)
        {
            FeedSelfHealPhase phase;
            Connection connection;
            ConnectOptions options;
            DateTime startedUtc;
            double phaseStartedMono;
            double healStartedMono;
            long generation;
            int attempts;
            HashSet<string> dead;
            lock (_feedSelfHealLock)
            {
                phase = _feedSelfHealPhase;
                connection = _healConnection;
                options = _healOptions;
                startedUtc = _healPhaseStartedUtc;
                phaseStartedMono = _healPhaseStartedMono;
                healStartedMono = _healStartedMono;
                generation = _healGeneration;
                attempts = _healConnectAttempts;
                dead = _healDeadInstruments == null ? null : new HashSet<string>(_healDeadInstruments, StringComparer.OrdinalIgnoreCase);
            }
            if (!IsHealInFlightPhase(phase))
                return;

            ConnectionStatus? status = null;
            ConnectionStatus? priceStatus = null;
            bool matchingActive = false;
            bool recoveredArrival = false;
            try
            {
                if (phase == FeedSelfHealPhase.Disconnecting && connection != null)
                {
                    status = connection.Status;
                    // The first Connect uses the same duplicate guard as retries:
                    // once the original connection is Disconnected, a matching
                    // IBKR connection that is already active (e.g. NT's own
                    // reconnect) must not receive a second Connect (#2115 r6).
                    if (status == ConnectionStatus.Disconnected)
                    {
                        ConnectionStatus? ignoredStatus;
                        ConnectionStatus? ignoredPriceStatus;
                        ReadMatchingConnectionStatus(options, out ignoredStatus, out ignoredPriceStatus, out matchingActive);
                    }
                }
                else if (phase == FeedSelfHealPhase.Connecting)
                    ReadMatchingConnectionStatus(options, out status, out priceStatus, out matchingActive);
                else if (phase == FeedSelfHealPhase.Verifying)
                    recoveredArrival = HasRecoveredArrival(dead, startedUtc, snapshots);
            }
            catch (Exception ex)
            {
                // Unknown status never authorizes a duplicate Connect. It still
                // consumes attempts at each connect timeout, and a missing
                // Disconnected observation still reaches its 120s STUCK boundary.
                if (phase == FeedSelfHealPhase.Connecting)
                {
                    status = null;
                    priceStatus = null;
                    matchingActive = true;
                }
                else if (phase == FeedSelfHealPhase.Disconnecting)
                    matchingActive = true;
                Log($"FEED_SELF_HEAL_STATUS_FAILED provider=IBKR phase={phase} err={ex.Message}");
            }

            double nowMono = MonotonicSeconds();
            double phaseElapsed = Math.Max(0, nowMono - phaseStartedMono);
            double totalElapsed = Math.Max(0, nowMono - healStartedMono);
            FeedSelfHealTransition transition = NextHealState(phase, false, status, priceStatus,
                matchingActive, recoveredArrival, phaseElapsed, totalElapsed, attempts, _isTerminating);
            if (transition.Action == FeedSelfHealAction.None &&
                transition.NextPhase == phase &&
                transition.NextAttempts == attempts)
                return;

            lock (_feedSelfHealLock)
            {
                // Compare-and-set: apply only to the exact phase instance that was
                // read above. A concurrent termination or a later evaluation bumps
                // the generation, so a stale transition can never be applied.
                if (_feedSelfHealPhase != phase || _healGeneration != generation)
                    return;
                _healConnectAttempts = transition.NextAttempts;
                SetHealPhaseLocked(transition.NextPhase, nowUtc);
            }

            if (transition.Action == FeedSelfHealAction.Connect)
            {
                // Never dispatch a reconnect into a terminating AddOn instance.
                if (_isTerminating)
                    Log($"FEED_SELF_HEAL_ABORTED_TERMINATING provider=IBKR phase={phase} connect_suppressed=true");
                else
                {
                    try { Connection.Connect(options); }
                    catch (Exception ex) { Log($"FEED_SELF_HEAL_CONNECT_ATTEMPT_FAILED provider=IBKR attempt={transition.NextAttempts} err={ex.Message}"); }
                }
            }
            else if (transition.Action == FeedSelfHealAction.ConnectSuppressedMatchingActive)
                Log("FEED_SELF_HEAL_CONNECT_SUPPRESSED provider=IBKR attempt=1 reason=matching_connection_active");
            else if (transition.Action == FeedSelfHealAction.ConnectAttemptTimedOut)
                Log($"FEED_SELF_HEAL_CONNECT_ATTEMPT_TIMEOUT provider=IBKR attempt={transition.NextAttempts} matching_connection_active=true connect_suppressed=true");
            else if (transition.Action == FeedSelfHealAction.ResultOk)
                Log("FEED_SELF_HEAL_RESULT provider=IBKR status=Connected price_status=Connected");
            else if (transition.Action == FeedSelfHealAction.DisconnectUnobservedCritical)
                Log("FEED_SELF_HEAL_DISCONNECT_UNOBSERVED_CRITICAL provider=IBKR");
            else if (transition.Action == FeedSelfHealAction.ReconnectFailedCritical)
                Log($"FEED_SELF_HEAL_RECONNECT_FAILED_CRITICAL provider=IBKR attempts={attempts} status={status} price_status={priceStatus}");
            else if (transition.Action == FeedSelfHealAction.HealDeadlineCritical)
                Log($"FEED_SELF_HEAL_DEADLINE_CRITICAL provider=IBKR phase={phase} elapsed_s={(int)totalElapsed}");
            else if (transition.Action == FeedSelfHealAction.IneffectiveCritical)
            {
                lock (_feedSelfHealLock) _ineffectiveLockoutUtcDay = nowUtc.Date;
                Log($"FEED_SELF_HEAL_INEFFECTIVE_CRITICAL provider=IBKR dead=[{string.Join(",", dead ?? new HashSet<string>())}]");
            }
            else if (transition.Action == FeedSelfHealAction.Recovered)
                Log("FEED_SELF_HEAL_RESULT provider=IBKR recovered=true");
            else if (transition.Action == FeedSelfHealAction.AbortedTerminating)
                Log($"FEED_SELF_HEAL_ABORTED_TERMINATING provider=IBKR phase={phase}");
        }

        // Pure and intentionally NT-object-free transition table. Calibration
        // (2026-10-08): preserve the two-evaluation, >=3 and >=50% dead rule;
        // transitions only sequence its bounded IBKR recovery safely.
        //
        // Liveness invariant (#2115 r5): from every in-flight phase
        // (Disconnecting, Connecting, Verifying) there is a time bound after
        // which the result leaves that phase or strictly increases attempts:
        //   - termination                  -> Idle (any in-flight phase)
        //   - totalElapsed >= MAX_DURATION -> Stuck (backstop over everything)
        //   - Disconnecting >= 120s        -> Stuck
        //   - Connecting >= 90s            -> attempts+1 (Connect only when no
        //                                     matching connection is active), or
        //                                     Stuck at the attempt cap
        //   - Verifying >= 300s            -> Idle
        private static FeedSelfHealTransition NextHealState(FeedSelfHealPhase state,
            bool shouldSelfHeal, ConnectionStatus? status, ConnectionStatus? priceStatus,
            bool matchingConnectionActive, bool previouslyDeadHaveNewArrival,
            double phaseElapsedSeconds, double totalElapsedSeconds, int attempts, bool isTerminating)
        {
            var result = new FeedSelfHealTransition { NextPhase = state, Action = FeedSelfHealAction.None, NextAttempts = attempts };
            if (isTerminating)
            {
                if (IsHealInFlightPhase(state))
                {
                    result.NextPhase = FeedSelfHealPhase.Idle;
                    result.Action = FeedSelfHealAction.AbortedTerminating;
                }
                return result;
            }
            if (IsHealInFlightPhase(state) &&
                totalElapsedSeconds >= FEED_SELF_HEAL_MAX_DURATION.TotalSeconds)
            {
                result.NextPhase = FeedSelfHealPhase.Stuck;
                result.Action = FeedSelfHealAction.HealDeadlineCritical;
                return result;
            }
            if (state == FeedSelfHealPhase.Idle && shouldSelfHeal)
            {
                result.NextPhase = FeedSelfHealPhase.Disconnecting;
                result.Action = FeedSelfHealAction.Disconnect;
            }
            else if (state == FeedSelfHealPhase.Disconnecting)
            {
                if (status == ConnectionStatus.Disconnected)
                {
                    // Enter CONNECTING either way; attempt 1 is either our
                    // Connect or the already-active matching connection. The
                    // CONNECTING guards then verify or time it out as usual.
                    result.NextPhase = FeedSelfHealPhase.Connecting;
                    result.Action = matchingConnectionActive
                        ? FeedSelfHealAction.ConnectSuppressedMatchingActive
                        : FeedSelfHealAction.Connect;
                    result.NextAttempts = 1;
                }
                else if (phaseElapsedSeconds >= FEED_SELF_HEAL_DISCONNECT_TIMEOUT.TotalSeconds)
                {
                    result.NextPhase = FeedSelfHealPhase.Stuck;
                    result.Action = FeedSelfHealAction.DisconnectUnobservedCritical;
                }
            }
            else if (state == FeedSelfHealPhase.Connecting)
            {
                if (status == ConnectionStatus.Connected && priceStatus == ConnectionStatus.Connected)
                {
                    result.NextPhase = FeedSelfHealPhase.Verifying;
                    result.Action = FeedSelfHealAction.ResultOk;
                }
                else if (phaseElapsedSeconds >= FEED_SELF_HEAL_CONNECT_TIMEOUT.TotalSeconds)
                {
                    if (attempts >= FEED_SELF_HEAL_MAX_CONNECT_ATTEMPTS)
                    {
                        result.NextPhase = FeedSelfHealPhase.Stuck;
                        result.Action = FeedSelfHealAction.ReconnectFailedCritical;
                    }
                    else if (!matchingConnectionActive)
                    {
                        result.Action = FeedSelfHealAction.Connect;
                        result.NextAttempts = attempts + 1;
                    }
                    else
                    {
                        // A matching connection is still Connecting, or Connected
                        // without price. Do not dispatch a duplicate Connect, but
                        // consume the attempt so this phase cannot livelock.
                        result.Action = FeedSelfHealAction.ConnectAttemptTimedOut;
                        result.NextAttempts = attempts + 1;
                    }
                }
            }
            else if (state == FeedSelfHealPhase.Verifying &&
                phaseElapsedSeconds >= FEED_SELF_HEAL_INEFFECTIVE_CHECK_DELAY.TotalSeconds)
            {
                result.NextPhase = FeedSelfHealPhase.Idle;
                result.Action = previouslyDeadHaveNewArrival
                    ? FeedSelfHealAction.Recovered : FeedSelfHealAction.IneffectiveCritical;
            }
            return result;
        }

        private static bool IsHealInFlightPhase(FeedSelfHealPhase phase)
        {
            return phase == FeedSelfHealPhase.Disconnecting ||
                phase == FeedSelfHealPhase.Connecting ||
                phase == FeedSelfHealPhase.Verifying;
        }

        private static double MonotonicSeconds()
        {
            return FEED_SELF_HEAL_CLOCK.Elapsed.TotalSeconds;
        }

        // The ONLY writer of _feedSelfHealPhase and _healInFlight. Caller holds
        // _feedSelfHealLock. _healInFlight is derived from the phase, so the two
        // can never disagree, and every non-in-flight phase drops its references.
        private void SetHealPhaseLocked(FeedSelfHealPhase next, DateTime nowUtc)
        {
            _feedSelfHealPhase = next;
            _healInFlight = IsHealInFlightPhase(next);
            _healGeneration++;
            _healPhaseStartedUtc = nowUtc;
            _healPhaseStartedMono = MonotonicSeconds();
            if (!_healInFlight)
            {
                _healConnection = null;
                _healOptions = null;
                _healDeadInstruments = null;
                _healConnectAttempts = 0;
            }
        }

        private void ResetFeedSelfHealDayIfNeeded(DateTime nowUtc)
        {
            lock (_feedSelfHealLock)
            {
                if (_healUtcDay == nowUtc.Date) return;
                _healUtcDay = nowUtc.Date;
                _healsToday = 0;
                _dailyCapSuppressedLogged = false;
                _ineffectiveLockoutUtcDay = DateTime.MinValue;
                if (_feedSelfHealPhase == FeedSelfHealPhase.Stuck)
                    SetHealPhaseLocked(FeedSelfHealPhase.Idle, nowUtc);
            }
        }

        private void ResetSuspectEvaluations()
        {
            lock (_feedSelfHealLock)
            {
                _consecutiveSuspectEvaluations = 0;
                _suspectOptions = null;
            }
        }

        private void SetFeedSelfHealStuck()
        {
            lock (_feedSelfHealLock)
                SetHealPhaseLocked(FeedSelfHealPhase.Stuck, DateTime.UtcNow);
        }

        // Exception backstop: only an in-flight recovery is moved, and it moves to
        // STUCK (no further automatic Connect/Disconnect this UTC day).
        private void FailInFlightFeedSelfHealClosed(string reason)
        {
            FeedSelfHealPhase phase = FeedSelfHealPhase.Idle;
            bool failed = false;
            try
            {
                lock (_feedSelfHealLock)
                {
                    phase = _feedSelfHealPhase;
                    if (IsHealInFlightPhase(phase))
                    {
                        SetHealPhaseLocked(FeedSelfHealPhase.Stuck, DateTime.UtcNow);
                        failed = true;
                    }
                }
                if (failed)
                    Log($"FEED_SELF_HEAL_FAILED_CLOSED_CRITICAL provider=IBKR phase={phase} reason={reason}");
            }
            catch (Exception) { }
        }

        // Called from OnStateChange(Terminated). Clears every recovery state,
        // including STUCK, and never calls a NinjaTrader connection API. An abort
        // while Disconnecting/Connecting may leave IBKR disconnected, so it is
        // logged for a manual reconnect check.
        private void AbortFeedSelfHealForTermination()
        {
            FeedSelfHealPhase phase = FeedSelfHealPhase.Idle;
            try
            {
                lock (_feedSelfHealLock)
                {
                    phase = _feedSelfHealPhase;
                    SetHealPhaseLocked(FeedSelfHealPhase.Idle, DateTime.UtcNow);
                    _consecutiveSuspectEvaluations = 0;
                    _suspectOptions = null;
                }
                if (IsHealInFlightPhase(phase))
                    Log($"FEED_SELF_HEAL_ABORTED_TERMINATING provider=IBKR phase={phase} manual_reconnect_check={(phase == FeedSelfHealPhase.Verifying ? "false" : "true")}");
            }
            catch (Exception ex)
            {
                Log($"FEED_SELF_HEAL_TERMINATION_RESET_FAILED err={ex.Message}");
            }
        }

        private static bool HasRecoveredArrival(HashSet<string> dead, DateTime sinceUtc,
            List<FeedInstrumentSnapshot> snapshots)
        {
            if (dead == null || dead.Count == 0) return false;
            foreach (FeedInstrumentSnapshot snapshot in snapshots)
                if (dead.Contains(snapshot.FullName) && snapshot.LastMarketDataArrivalUtc > sinceUtc)
                    return true;
            return false;
        }

        private static void ReadMatchingConnectionStatus(ConnectOptions options,
            out ConnectionStatus? status, out ConnectionStatus? priceStatus, out bool active)
        {
            status = null;
            priceStatus = null;
            active = false;
            foreach (Connection candidate in Connection.Connections)
            {
                if (candidate == null || !OptionsMatch(candidate.Options, options) ||
                    candidate.Options.Provider != Provider.InteractiveBrokers)
                    continue;
                ConnectionStatus candidateStatus = candidate.Status;
                // Any matching connection that is not fully Disconnected (Connecting,
                // Connected, ConnectionLost while NT auto-reconnects, Disconnecting)
                // still owns the session: a second Connect would double-dispatch.
                if (candidateStatus != ConnectionStatus.Disconnected)
                    active = true;
                if (candidateStatus == ConnectionStatus.Connected)
                {
                    status = candidateStatus;
                    priceStatus = candidate.PriceStatus;
                    if (priceStatus == ConnectionStatus.Connected) return;
                }
            }
        }

        // Prefer reference identity. Name reflection is only a compatibility
        // fallback for NT replacing a Connection while retaining its options name.
        private static bool OptionsMatch(ConnectOptions left, ConnectOptions right)
        {
            if (ReferenceEquals(left, right)) return left != null;
            if (left == null || right == null) return false;
            try
            {
                var property = left.GetType().GetProperty("Name");
                string leftName = property == null ? null : property.GetValue(left, null) as string;
                string rightName = property == null ? null : property.GetValue(right, null) as string;
                return !string.IsNullOrWhiteSpace(leftName) &&
                    string.Equals(leftName, rightName, StringComparison.OrdinalIgnoreCase);
            }
            catch (Exception) { return false; }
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
