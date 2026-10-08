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
//     is placed), plus any FullNames listed in SEED_INSTRUMENTS.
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
//   runs off NT event/UI threads, and has the RALPH_NT_FEED_SELF_HEAL kill switch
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
        private const string ADDON_VERSION = "v2026-10-08-issue2115-feed-self-heal-r3";
        private const string AUTH_TOKEN_ENV = "RALPH_NT_WEBHOOK_TOKEN";
        private const bool FEED_SELF_HEAL_ENABLED = true;
        private const string FEED_SELF_HEAL_ENV = "RALPH_NT_FEED_SELF_HEAL";
        private const string HEARTBEAT_PRIMARY  = "http://ralph-live:8900/tick_heartbeat";
        private const string HEARTBEAT_FALLBACK = "http://100.92.182.40:8900/tick_heartbeat";
        // ───────────────────────────────────────────────────────────────────────

        // Heartbeat push cadence — POST every tracked instrument's latest tick time.
        private static readonly TimeSpan HEARTBEAT_INTERVAL = TimeSpan.FromSeconds(15);

        // Self-heal only when one active front contract is quiet while a peer on
        // the same otherwise-green connection is still updating. This avoids
        // reconnecting a market that is collectively closed or halted.
        private static readonly TimeSpan DEAD_FEED_THRESHOLD = TimeSpan.FromMinutes(10);
        private static readonly TimeSpan FRESH_PEER_MAX_AGE = TimeSpan.FromMinutes(2);
        private static readonly TimeSpan FEED_SELF_HEAL_RECONNECT_MIN_INTERVAL = TimeSpan.FromMinutes(30);
        private static readonly TimeSpan FEED_SELF_HEAL_DISCONNECT_TIMEOUT = TimeSpan.FromSeconds(30);
        private static readonly TimeSpan FEED_SELF_HEAL_CONNECT_TIMEOUT = TimeSpan.FromSeconds(60);
        private static readonly TimeSpan FEED_SELF_HEAL_INEFFECTIVE_CHECK_DELAY = TimeSpan.FromMinutes(5);
        private const int FEED_SELF_HEAL_REQUIRED_EVALUATIONS = 2;
        private const int FEED_SELF_HEAL_MAX_RECONNECTS_PER_UTC_DAY = 2;
        private static readonly HashSet<string> FEED_SELF_HEAL_PROVIDERS =
            new HashSet<string>(new string[] { "IBKR" }, StringComparer.OrdinalIgnoreCase);

        // Restart-safe early-subscribe list of instrument FullNames. This preserves
        // liveness coverage after a clean NT restart, before a new order event can
        // rediscover the account's active instruments.
        private static readonly string[] SEED_INSTRUMENTS = new string[]
        {
            "ES SEP26",
            "GC DEC26",
            "HG SEP26",
            "M2K SEP26",
            "MCL SEP26",
            "MGC DEC26",
            "MNQ SEP26",
            "MYM SEP26",
            "NG SEP26",
            "NQ SEP26",
            "PL OCT26",
            "RTY SEP26",
            "SI SEP26",
            "UB SEP26",
            "YM SEP26",
            "ZB SEP26",
        };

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

        private class FeedSelfHealState
        {
            public int ConsecutiveSuspectEvaluations;
            public bool ReconnectInFlight;
            public DateTime LastReconnectUtc;
            public DateTime ReconnectDayUtc;
            public int ReconnectsToday;
            public bool DailyCapSuppressedLogged;
            // A successful reconnect must restore the originally dead streams.
            // Keep this evidence until it is checked five minutes later.
            public DateTime ReconnectCompletedUtc;
            public DateTime ReconnectStartedUtc;
            public HashSet<string> DeadInstrumentsAtReconnect;
            public DateTime HealsSuppressedUtcDay;
        }

        // SessionIterator is stateful and is therefore used only under this lock.
        // An iterator failure is discarded; the affected instrument is ineligible
        // for that watchdog evaluation rather than risking a cross-session heal.
        private readonly Dictionary<string, SessionIterator> _sessionIterators =
            new Dictionary<string, SessionIterator>(StringComparer.OrdinalIgnoreCase);
        private readonly object _sessionIteratorLock = new object();

        // Recovery state is accessed from timer and background recovery threads.
        // Never call a NinjaTrader API while this lock is held.
        private readonly Dictionary<string, FeedSelfHealState> _feedSelfHealStates =
            new Dictionary<string, FeedSelfHealState>(StringComparer.OrdinalIgnoreCase);
        private readonly object _feedSelfHealLock = new object();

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
                // Early-subscribe any seed instruments.
                foreach (string full in SEED_INSTRUMENTS)
                    TrySubscribeInstrumentByName(full);
                Log($"Active — subscribed to {_subscribed.Count} account(s), {_mdSubscribed.Count} market-data instrument(s)");
            }
            else if (State == State.Terminated)
            {
                _isTerminating = true;
                _configured = false;
                _feedSelfHealEnabled = false;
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
            // A slow reflection/connection snapshot must not overlap with the next
            // timer callback and accidentally count as two watchdog evaluations.
            if (Interlocked.CompareExchange(ref _feedSelfHealEvaluationInFlight, 1, 0) == 0)
            {
                try { EvaluateFeedSelfHealWatchdog(); }
                catch (Exception ex) { Log($"FEED_SELF_HEAL_WATCHDOG_FAILED err={ex.Message}"); }
                finally { Interlocked.Exchange(ref _feedSelfHealEvaluationInFlight, 0); }
            }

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

        private void EvaluateFeedSelfHealWatchdog()
        {
            if (!_feedSelfHealEnabled || _isTerminating)
                return;

            DateTime nowUtc = DateTime.UtcNow;
            var evidenceByConnection = new Dictionary<Connection, FeedConnectionEvidence>();
            foreach (FeedInstrumentSnapshot instrument in SnapshotFeedInstruments())
            {
                if (!IsActiveFrontInstrument(instrument))
                    continue;

                Connection connection;
                string provider;
                if (!TryResolveInstrumentConnection(instrument.FullName, out connection, out provider) ||
                    !FEED_SELF_HEAL_PROVIDERS.Contains(provider))
                    continue;

                FeedConnectionEvidence evidence;
                if (!evidenceByConnection.TryGetValue(connection, out evidence))
                {
                    evidence = new FeedConnectionEvidence
                    {
                        Connection = connection,
                        Provider = provider,
                    };
                    evidenceByConnection[connection] = evidence;
                }
                evidence.ActiveFrontInstruments.Add(instrument);
            }

            // A condition cannot be consecutive through an evaluation where its
            // connection had no eligible active-front subscription.
            var evaluatedConnectionNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (FeedConnectionEvidence evidence in evidenceByConnection.Values)
                evaluatedConnectionNames.Add(ConnectionName(evidence.Connection));
            lock (_feedSelfHealLock)
            {
                foreach (var state in _feedSelfHealStates)
                    if (!evaluatedConnectionNames.Contains(state.Key))
                        state.Value.ConsecutiveSuspectEvaluations = 0;
            }

            foreach (FeedConnectionEvidence evidence in evidenceByConnection.Values)
                EvaluateFeedSelfHealConnection(evidence, nowUtc);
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
        // and denominator evidence. SessionIterator exceptions fail closed and
        // invalidate the cached iterator so a later evaluation can recreate it.
        private bool IsInSessionForDeadFeedWindow(FeedInstrumentSnapshot snapshot)
        {
            if (snapshot == null || snapshot.Instrument == null ||
                string.IsNullOrWhiteSpace(snapshot.FullName))
                return false;

            try
            {
                lock (_sessionIteratorLock)
                {
                    SessionIterator iterator;
                    if (!_sessionIterators.TryGetValue(snapshot.FullName, out iterator))
                    {
                        iterator = new SessionIterator(
                            snapshot.Instrument.MasterInstrument.TradingHours);
                        _sessionIterators[snapshot.FullName] = iterator;
                    }

                    DateTime nowLocal = DateTime.Now;
                    return iterator.IsInSession(nowLocal, false, true) &&
                        iterator.IsInSession(nowLocal - DEAD_FEED_THRESHOLD, false, true);
                }
            }
            catch (Exception ex)
            {
                lock (_sessionIteratorLock)
                    _sessionIterators.Remove(snapshot.FullName);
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

        // Five minutes after a completed reconnect, fail closed if every front
        // that was dead when recovery started remains eligible and has produced
        // no market-data arrival since that reconnect. A changed/closed front
        // defers this determination rather than converting a session transition
        // into a false critical incident.
        private bool SuppressIfReconnectIneffective(
            FeedConnectionEvidence evidence, string connectionName, string provider, DateTime nowUtc)
        {
            DateTime completedUtc = DateTime.MinValue;
            DateTime reconnectStartedUtc = DateTime.MinValue;
            HashSet<string> recordedDead = null;
            lock (_feedSelfHealLock)
            {
                FeedSelfHealState state;
                if (!_feedSelfHealStates.TryGetValue(connectionName, out state) ||
                    state.ReconnectCompletedUtc == DateTime.MinValue ||
                    nowUtc - state.ReconnectCompletedUtc < FEED_SELF_HEAL_INEFFECTIVE_CHECK_DELAY)
                    return false;
                completedUtc = state.ReconnectCompletedUtc;
                reconnectStartedUtc = state.ReconnectStartedUtc == DateTime.MinValue
                    ? completedUtc : state.ReconnectStartedUtc;
                if (state.DeadInstrumentsAtReconnect != null)
                    recordedDead = new HashSet<string>(state.DeadInstrumentsAtReconnect,
                        StringComparer.OrdinalIgnoreCase);
            }

            if (recordedDead == null || recordedDead.Count == 0)
                return false;

            var byName = new Dictionary<string, FeedInstrumentSnapshot>(StringComparer.OrdinalIgnoreCase);
            foreach (FeedInstrumentSnapshot snapshot in evidence.ActiveFrontInstruments)
                byName[snapshot.FullName] = snapshot;

            bool allStillDead = true;
            foreach (string fullName in recordedDead)
            {
                FeedInstrumentSnapshot snapshot;
                if (!byName.TryGetValue(fullName, out snapshot) ||
                    !IsInSessionForDeadFeedWindow(snapshot))
                {
                    // Do not judge a changed front or a closed market as an
                    // ineffective reconnect; keep the check pending.
                    return false;
                }
                // A tick can arrive after Connect has begun but just before it
                // returns. Count that as recovery evidence even though the five
                // minute assessment starts at completedUtc.
                if (snapshot.LastMarketDataArrivalUtc > reconnectStartedUtc)
                    allStillDead = false;
            }

            lock (_feedSelfHealLock)
            {
                FeedSelfHealState state;
                if (!_feedSelfHealStates.TryGetValue(connectionName, out state) ||
                    state.ReconnectCompletedUtc != completedUtc)
                    return false;

                // Any arrival proves this recovery was not ineffective for the
                // recorded dead set; it needs no later re-evaluation.
                state.ReconnectCompletedUtc = DateTime.MinValue;
                state.ReconnectStartedUtc = DateTime.MinValue;
                state.DeadInstrumentsAtReconnect = null;
                if (!allStillDead)
                    return false;

                state.HealsSuppressedUtcDay = nowUtc.Date;
                state.ConsecutiveSuspectEvaluations = 0;
            }

            Log($"FEED_SELF_HEAL_INEFFECTIVE_CRITICAL connection={connectionName} provider={provider} dead=[{string.Join(",", recordedDead)}] reconnect_completed_utc={completedUtc:o}");
            return true;
        }

        private void EvaluateFeedSelfHealConnection(FeedConnectionEvidence evidence, DateTime nowUtc)
        {
            var dead = new List<string>();
            var freshPeers = new List<string>();
            int eligibleCount = 0;
            DateTime oldestDeadArrivalUtc = DateTime.MinValue;
            DateTime freshestPeerArrivalUtc = DateTime.MinValue;

            foreach (FeedInstrumentSnapshot instrument in evidence.ActiveFrontInstruments)
            {
                if (!IsInSessionForDeadFeedWindow(instrument))
                    continue;

                DateTime arrivalUtc = instrument.LastMarketDataArrivalUtc;

                // A subscription with no observed event has unknown liveness. It
                // cannot justify reconnecting and cannot be the live peer that
                // proves a partial feed failure.
                if (arrivalUtc == DateTime.MinValue)
                    continue;

                eligibleCount++;
                bool isDead = arrivalUtc <= nowUtc &&
                    nowUtc - arrivalUtc >= DEAD_FEED_THRESHOLD;
                bool isFresh = arrivalUtc <= nowUtc &&
                    nowUtc - arrivalUtc <= FRESH_PEER_MAX_AGE;

                if (isDead)
                {
                    dead.Add(instrument.FullName);
                    if (oldestDeadArrivalUtc == DateTime.MinValue ||
                        arrivalUtc < oldestDeadArrivalUtc)
                        oldestDeadArrivalUtc = arrivalUtc;
                }
                if (isFresh)
                {
                    freshPeers.Add(instrument.FullName);
                    if (arrivalUtc > freshestPeerArrivalUtc)
                        freshestPeerArrivalUtc = arrivalUtc;
                }
            }

            bool connectionConnected;
            bool priceConnected;
            try
            {
                connectionConnected = evidence.Connection.Status == ConnectionStatus.Connected;
                priceConnected = evidence.Connection.PriceStatus == ConnectionStatus.Connected;
            }
            catch (Exception ex)
            {
                string failedConnectionName = ConnectionName(evidence.Connection);
                lock (_feedSelfHealLock)
                {
                    FeedSelfHealState failedState;
                    if (_feedSelfHealStates.TryGetValue(failedConnectionName, out failedState))
                        failedState.ConsecutiveSuspectEvaluations = 0;
                }
                Log($"FEED_SELF_HEAL_STATUS_FAILED connection={failedConnectionName} err={ex.Message}");
                return;
            }

            string connectionName = ConnectionName(evidence.Connection);
            if (SuppressIfReconnectIneffective(evidence, connectionName, evidence.Provider, nowUtc))
                return;

            // Pass the required count as a hypothetical value to test only this
            // evaluation's pure evidence predicates; the stateful call below
            // supplies the actual consecutive count.
            bool currentCondition = ShouldSelfHeal(
                nowUtc, oldestDeadArrivalUtc, freshestPeerArrivalUtc,
                connectionConnected, priceConnected, dead.Count, eligibleCount,
                freshPeers.Count, FEED_SELF_HEAL_REQUIRED_EVALUATIONS);
            bool startReconnect = false;
            bool dailyCapSuppressed = false;
            int reconnectsToday = 0;

            lock (_feedSelfHealLock)
            {
                FeedSelfHealState state;
                if (!_feedSelfHealStates.TryGetValue(connectionName, out state))
                {
                    state = new FeedSelfHealState();
                    _feedSelfHealStates[connectionName] = state;
                }

                state.ConsecutiveSuspectEvaluations = currentCondition
                    ? state.ConsecutiveSuspectEvaluations + 1
                    : 0;
                if (!ShouldSelfHeal(
                    nowUtc, oldestDeadArrivalUtc, freshestPeerArrivalUtc,
                    connectionConnected, priceConnected, dead.Count, eligibleCount,
                    freshPeers.Count, state.ConsecutiveSuspectEvaluations))
                    return;

                DateTime todayUtc = nowUtc.Date;
                if (state.ReconnectDayUtc != todayUtc)
                {
                    state.ReconnectDayUtc = todayUtc;
                    state.ReconnectsToday = 0;
                    state.DailyCapSuppressedLogged = false;
                }

                if (state.HealsSuppressedUtcDay == todayUtc)
                {
                    // FEED_SELF_HEAL_INEFFECTIVE_CRITICAL already recorded why
                    // this connection is locked out for the UTC day.
                    return;
                }
                if (state.ReconnectsToday >= FEED_SELF_HEAL_MAX_RECONNECTS_PER_UTC_DAY)
                {
                    if (!state.DailyCapSuppressedLogged)
                    {
                        state.DailyCapSuppressedLogged = true;
                        dailyCapSuppressed = true;
                        reconnectsToday = state.ReconnectsToday;
                    }
                }
                else if (!state.ReconnectInFlight &&
                    (state.LastReconnectUtc == DateTime.MinValue ||
                     nowUtc - state.LastReconnectUtc >= FEED_SELF_HEAL_RECONNECT_MIN_INTERVAL))
                {
                    state.ReconnectInFlight = true;
                    state.LastReconnectUtc = nowUtc;
                    state.ReconnectsToday++;
                    state.ConsecutiveSuspectEvaluations = 0;
                    startReconnect = true;
                }
            }

            if (dailyCapSuppressed)
            {
                Log($"FEED_SELF_HEAL_SUPPRESSED connection={connectionName} provider={evidence.Provider} reason=daily_cap reconnects_today={reconnectsToday}");
                return;
            }
            if (!startReconnect)
                return;

            if (_isTerminating)
            {
                CompleteFeedSelfHealAttempt(connectionName);
                Log($"FEED_SELF_HEAL_ABORTED_TERMINATING connection={connectionName} provider={evidence.Provider} phase=before_start");
                return;
            }

            Log($"FEED_SELF_HEAL_RECONNECT connection={connectionName} provider={evidence.Provider} dead=[{string.Join(",", dead)}] fresh_peers=[{string.Join(",", freshPeers)}]");
            try
            {
                Task.Run(() => ReconnectFeedConnection(
                    evidence.Connection, connectionName, evidence.Provider, dead));
            }
            catch (Exception ex)
            {
                CompleteFeedSelfHealAttempt(connectionName);
                Log($"FEED_SELF_HEAL_FAILED connection={connectionName} provider={evidence.Provider} err={ex.Message}");
            }
        }

        private void ReconnectFeedConnection(
            Connection connection, string connectionName, string provider, IList<string> deadAtStart)
        {
            try
            {
                if (_isTerminating)
                {
                    Log($"FEED_SELF_HEAL_ABORTED_TERMINATING connection={connectionName} provider={provider} phase=before_disconnect");
                    return;
                }

                // Capture options before Disconnect: NT may invalidate the live
                // connection object during teardown. Both mutating connection API
                // calls themselves are dispatched to NinjaTrader's main thread.
                ConnectOptions options = connection.Options;
                if (!TryDisconnectFeedOnMainThread(connection, connectionName, provider))
                    return;
                WaitForFeedDisconnect(connection, connectionName, provider);

                if (_isTerminating)
                {
                    Log($"FEED_SELF_HEAL_ABORTED_TERMINATING connection={connectionName} provider={provider} phase=after_disconnect");
                    return;
                }

                ReconnectAfterDisconnect(options, connectionName, provider, deadAtStart);
            }
            catch (Exception ex)
            {
                Log($"FEED_SELF_HEAL_RECONNECT_FAILED_CRITICAL connection={connectionName} provider={provider} err={ex.Message}");
            }
            finally
            {
                // This is deliberately unconditional: a dispatcher timeout,
                // termination race, or any unexpected exception must not wedge
                // the per-connection recovery guard.
                CompleteFeedSelfHealAttempt(connectionName);
            }
        }

        private bool TryDisconnectFeedOnMainThread(
            Connection connection, string connectionName, string provider)
        {
            try
            {
                var operation = NinjaTrader.Core.Globals.MainThreadDispatcher.InvokeAsync(
                    () => connection.Disconnect());
                if (!operation.Task.Wait(FEED_SELF_HEAL_DISCONNECT_TIMEOUT))
                {
                    Log($"FEED_SELF_HEAL_DISCONNECT_TIMEOUT connection={connectionName} provider={provider} phase=dispatcher");
                    return false;
                }
                return true;
            }
            catch (Exception ex)
            {
                Log($"FEED_SELF_HEAL_DISCONNECT_PHASE_FAILED connection={connectionName} provider={provider} err={ex.Message}");
                return false;
            }
        }

        // Status reads are diagnostic-only and remain on the background recovery
        // task. Termination after Disconnect deliberately prevents reconnecting.
        private void WaitForFeedDisconnect(Connection connection, string connectionName, string provider)
        {
            DateTime deadlineUtc = DateTime.UtcNow + FEED_SELF_HEAL_DISCONNECT_TIMEOUT;
            while (true)
            {
                if (_isTerminating)
                    return;

                try
                {
                    if (connection.Status == ConnectionStatus.Disconnected)
                        return;
                }
                catch (Exception ex)
                {
                    Log($"FEED_SELF_HEAL_DISCONNECT_STATUS_FAILED connection={connectionName} provider={provider} err={ex.Message}");
                    return;
                }

                if (DateTime.UtcNow >= deadlineUtc)
                {
                    Log($"FEED_SELF_HEAL_DISCONNECT_TIMEOUT connection={connectionName} provider={provider} phase=status_poll");
                    return;
                }
                Thread.Sleep(250);
            }
        }

        // There are at most four dispatcher-bound Connect attempts: immediately,
        // then after termination-cancellable 30s, 60s, and 120s delays.
        private void ReconnectAfterDisconnect(
            ConnectOptions options, string connectionName, string provider, IList<string> deadAtStart)
        {
            int[] retryDelaysSeconds = new int[] { 0, 30, 60, 120 };
            string lastError = null;
            for (int attempt = 0; attempt < retryDelaysSeconds.Length; attempt++)
            {
                if (attempt > 0 && !WaitForReconnectRetryDelay(retryDelaysSeconds[attempt]))
                {
                    Log($"FEED_SELF_HEAL_ABORTED_TERMINATING connection={connectionName} provider={provider} phase=retry_delay");
                    return;
                }
                if (_isTerminating)
                {
                    Log($"FEED_SELF_HEAL_ABORTED_TERMINATING connection={connectionName} provider={provider} phase=before_connect");
                    return;
                }

                Connection reconnected;
                string error;
                DateTime connectAttemptStartedUtc = DateTime.UtcNow;
                if (TryConnectFeed(options, connectionName, provider, out reconnected, out error))
                {
                    RecordCompletedReconnect(connectionName, deadAtStart, connectAttemptStartedUtc);
                    LogFeedSelfHealResult(reconnected, connectionName, provider);
                    return;
                }
                lastError = error;
                Log($"FEED_SELF_HEAL_CONNECT_ATTEMPT_FAILED connection={connectionName} provider={provider} attempt={attempt + 1} err={error}");
            }

            Log($"FEED_SELF_HEAL_RECONNECT_FAILED_CRITICAL connection={connectionName} provider={provider} attempts=4 err={lastError}");
        }

        // Wait for the DispatcherOperation itself; Connection.Connect never runs
        // from this background recovery task. A 60s dispatcher timeout is a failed
        // attempt, so the bounded retry loop may continue after its backoff.
        private bool TryConnectFeed(
            ConnectOptions options, string connectionName, string provider,
            out Connection reconnected, out string error)
        {
            reconnected = null;
            error = null;
            try
            {
                Connection connected = null;
                var operation = NinjaTrader.Core.Globals.MainThreadDispatcher.InvokeAsync(
                    () => { connected = Connection.Connect(options); });
                if (!operation.Task.Wait(FEED_SELF_HEAL_CONNECT_TIMEOUT))
                {
                    error = "dispatcher_connect_timeout";
                    Log($"FEED_SELF_HEAL_CONNECT_TIMEOUT connection={connectionName} provider={provider}");
                    return false;
                }
                reconnected = connected;
                if (reconnected != null)
                    return true;
                error = "connect_returned_null";
                return false;
            }
            catch (Exception ex)
            {
                error = string.IsNullOrEmpty(ex.Message) ? ex.GetType().Name : ex.Message;
                return false;
            }
        }

        private bool WaitForReconnectRetryDelay(int seconds)
        {
            DateTime deadlineUtc = DateTime.UtcNow + TimeSpan.FromSeconds(seconds);
            while (DateTime.UtcNow < deadlineUtc)
            {
                if (_isTerminating)
                    return false;
                Thread.Sleep(250);
            }
            return !_isTerminating;
        }

        private void RecordCompletedReconnect(
            string connectionName, IList<string> deadAtStart, DateTime connectAttemptStartedUtc)
        {
            lock (_feedSelfHealLock)
            {
                FeedSelfHealState state;
                if (!_feedSelfHealStates.TryGetValue(connectionName, out state))
                    return;
                state.ReconnectCompletedUtc = DateTime.UtcNow;
                state.ReconnectStartedUtc = connectAttemptStartedUtc;
                state.DeadInstrumentsAtReconnect = new HashSet<string>(deadAtStart,
                    StringComparer.OrdinalIgnoreCase);
            }
        }

        private void LogFeedSelfHealResult(Connection reconnected, string connectionName, string provider)
        {
            try
            {
                Log($"FEED_SELF_HEAL_RESULT connection={connectionName} provider={provider} status={reconnected.Status} price_status={reconnected.PriceStatus}");
            }
            catch (Exception ex)
            {
                // Connect succeeded; inability to inspect its immediately following
                // status is diagnostic only and must not trigger a duplicate connect.
                Log($"FEED_SELF_HEAL_RESULT_STATUS_FAILED connection={connectionName} provider={provider} err={ex.Message}");
            }
        }

        private void CompleteFeedSelfHealAttempt(string connectionName)
        {
            lock (_feedSelfHealLock)
            {
                FeedSelfHealState state;
                if (_feedSelfHealStates.TryGetValue(connectionName, out state))
                    state.ReconnectInFlight = false;
            }
        }

        // Connection.Name is not part of the minimum verified API surface for this
        // issue, so read it defensively. A stable name keeps rate limits intact if
        // Connection.Connect returns a replacement Connection instance. If a build
        // lacks Name, use the provider as a deliberately conservative shared key:
        // multiple unknown IBKR connections then share, rather than evade, a cap.
        private static string ConnectionName(Connection connection)
        {
            if (connection == null)
                return "unknown";
            try
            {
                var property = connection.GetType().GetProperty("Name");
                string name = property == null ? null : property.GetValue(connection, null) as string;
                if (!string.IsNullOrWhiteSpace(name))
                    return name;
            }
            catch (Exception) { }
            try
            {
                return "provider-" + ProviderLabel(connection.Options.Provider);
            }
            catch (Exception)
            {
                return "unknown";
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
