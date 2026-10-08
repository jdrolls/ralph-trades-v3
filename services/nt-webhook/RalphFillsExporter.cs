// RalphFillsExporter.cs — NinjaTrader 8 AddOn
//
// SETUP (one time):
//   1. Set AUTH_TOKEN below to the value of RALPH_NT_WEBHOOK_TOKEN from
//      ralph-live:~/live/ralph-trades-v3/services/nt-webhook/.env
//   2. Copy this file to:
//      %USERPROFILE%\Documents\NinjaTrader 8\bin\Custom\AddOns\RalphFillsExporter.cs
//   3. In NinjaScript Editor press F5 to compile, then restart NinjaTrader.
//      AddOns auto-load on startup — no Tools menu enable step required.
//
// WHAT IT DOES:
//   - Subscribes to Account.ExecutionUpdate for EVERY account (no filtering).
//   - On each fill: logs to NT Output tab, appends to local CSV, POSTs JSON
//     to ralph-live:8900/fills over Tailscale. Primary URL uses MagicDNS; falls
//     back to Tailscale IP if DNS fails.
//   - Subscribes to Account.AccountItemUpdate for cash/net-liq/PnL fields,
//     buffers latest values per account, POSTs an /account_snapshot every
//     60s. Drives prop_farm_accounts.current_balance from broker truth
//     (issue #201) instead of sim-master P&L (gotcha #83).
//   - Subscribes to Account.OrderUpdate (issue #752) and POSTs each order-state
//     transition (submit/accept of the bracket stop/TP legs) to /order_update,
//     deduped per (order_id, state). Read-only — never mutates an order. Lets the
//     entry-fill → stop-placement gap be measured directly (AC-5 follow-up to #654).
//   - CSV audit trail: Documents\NinjaTrader 8\outputs\RalphFills-YYYYMMDD.csv
//   - Auto-exports an NT Grid CSV at session close (16:05 ET) to
//     %USERPROFILE%\Documents\backtests\ (Syncthing-watched) for post-market audit.
//
// DEPLOY NOTES:
//   - Do not commit AUTH_TOKEN to git. This file lives in the repo as a
//     template; fill in the token locally before saving to the NT machine.
//   - After any code change: F5 in NinjaScript Editor, then restart NinjaTrader.

#region Using declarations
using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using NinjaTrader.Cbi;
using NinjaTrader.Core;
using NinjaTrader.NinjaScript;
using Newtonsoft.Json;
#endregion

namespace NinjaTrader.NinjaScript.AddOns
{
    public class RalphFillsExporter : AddOnBase
    {
        // ── Configuration ──────────────────────────────────────────────────────
        // Bump ADDON_VERSION on every recompile so the deploy step can visually
        // confirm the new DLL loaded (look for the version string in NT Output).
        private const string ADDON_VERSION   = "v2026-10-08-issue2100-native-reason";
        // TODO: replace with value of RALPH_NT_WEBHOOK_TOKEN from ralph-live .env
        private const string AUTH_TOKEN      = "ba73e9204e28040cae9de0903aa8fdd55760c6e6cabb99e9f8c7a45ced8f10a1";
        // Endpoints target ralph-live (money-path box since the dora split).
        // The old dora hostnames/IP (100.82.174.29) point at the RETIRED box —
        // deploying them would silently drop every fill/snapshot/order event
        // (drift caught 2026-08-07, issue #1500).
        private const string WEBHOOK_PRIMARY = "http://ralph-live:8900/fills";
        private const string WEBHOOK_FALLBACK= "http://100.92.182.40:8900/fills";
        // Account snapshot endpoints (issue #201) — same Bearer auth as /fills.
        private const string SNAPSHOT_PRIMARY  = "http://ralph-live:8900/account_snapshot";
        private const string SNAPSHOT_FALLBACK = "http://100.92.182.40:8900/account_snapshot";
        // Order-event endpoints (issue #752) — captures OrderUpdate state
        // transitions (submit/accept of the bracket stop/TP legs) so the
        // entry-fill → stop-placement gap is measured directly. Same Bearer auth.
        private const string ORDER_PRIMARY   = "http://ralph-live:8900/order_update";
        private const string ORDER_FALLBACK  = "http://100.92.182.40:8900/order_update";
        // ───────────────────────────────────────────────────────────────────────

        // Session-end grid export at 16:05 ET
        private static readonly TimeSpan GRID_EXPORT_ET = new TimeSpan(16, 5, 0);

        // Account snapshot push cadence (issue #201) — every 60s, all subscribed accounts.
        private static readonly TimeSpan SNAPSHOT_INTERVAL = TimeSpan.FromSeconds(60);

        // Per-account staleness guard (issue #253). If `AccountItemUpdate` stops
        // firing for an account but the buffered values remain populated, the
        // addon used to ship the same `observed_at` forever. Skip the POST and
        // emit `SNAPSHOT_STALE` when `LastUpdateUtc` is older than this window;
        // operator can grep `journalctl -u ralph-live` for the log line and the
        // dashboard falls back to em-dash (graceful degradation per #240A).
        private static readonly TimeSpan SNAPSHOT_STALE_THRESHOLD = TimeSpan.FromMinutes(5);

        private struct ExecRow
        {
            public DateTime TimeUtc;
            public string ExecId;     // use ex.ExecutionId (NT native UUID)
            public string Instrument; // ex.Instrument.FullName e.g. "MES JUN26"
            public string Account;
            public double Price;
            public int Quantity;
            public MarketPosition Position;
            public string OrderId;
        }

        private HttpClient _http;
        private readonly object _csvLock = new object();
        private readonly HashSet<Account> _subscribed = new HashSet<Account>();

        // Grid CSV export folder (issue #258). Resolved at Configure time so
        // the value is computed once per addon lifecycle and reused in
        // EnsureBacktestsDir() and FireGridExport(). Points at
        // %USERPROFILE%\Documents\backtests — the actual Syncthing-watched
        // folder on this Windows host (gotcha #80 + #89).
        private string _gridExportDir;

        private readonly List<ExecRow> _execBuffer = new List<ExecRow>();
        private readonly object _bufferLock = new object();
        private Timer _gridTimer;
        private TimeZoneInfo _etZone;
        private DateTime _lastGridExportDateEt = DateTime.MinValue;

        // Account-item snapshot state (issue #201). Fields tracked:
        // CashValue, NetLiquidation, RealizedProfitLoss, UnrealizedProfitLoss,
        // BuyingPower. Latest value per account, POSTed every SNAPSHOT_INTERVAL.
        private class AccountSnapshot
        {
            public double? CashValue;
            public double? NetLiquidation;
            public double? RealizedPnL;
            public double? UnrealizedPnL;
            public double? BuyingPower;
            public DateTime LastUpdateUtc;
            // issue #1500: time of the last REAL AccountItemUpdate (never set by
            // the Get()-driven refresh). The frozen-feed gate compares this
            // against fill activity to keep the #253 staleness guard honest.
            public DateTime LastEventUtc;
        }
        // issue #1500 frozen-feed detection state: last fill time per account,
        // once-per-account log dedupe sets, and the activity-vs-event grace.
        private static readonly TimeSpan FROZEN_FEED_GRACE = TimeSpan.FromMinutes(2);
        private readonly Dictionary<string, DateTime> _lastActivityUtc =
            new Dictionary<string, DateTime>(StringComparer.OrdinalIgnoreCase);
        private readonly HashSet<string> _seedZeroLogged   = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        private readonly HashSet<string> _frozenFeedLogged = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        private readonly Dictionary<string, AccountSnapshot> _snapshots =
            new Dictionary<string, AccountSnapshot>(StringComparer.OrdinalIgnoreCase);
        private readonly object _snapshotLock = new object();
        private Timer _snapshotTimer;

        // Order-event de-dup (issue #752). Account.OrderUpdate fires on every
        // order-state change AND on price/qty modifications (e.g. a trailing
        // stop re-emits "Working" on each move). We only care about the FIRST
        // time each (order_id, order_state) is seen — the placement analyzer
        // wants the earliest Submitted/Accepted per leg — so a HashSet on
        // "orderId|state" collapses the modification churn to one POST per
        // transition. The set is per-addon-lifecycle (NT restarts daily) and
        // bounded by orders × states, so it never grows unbounded in practice.
        private readonly HashSet<string> _orderEventSeen = new HashSet<string>();
        private readonly object _orderSeenLock = new object();

        // Fill-identity de-dup (issue #1354). Account.ExecutionUpdate re-fires the
        // session's executions when a broker connection is re-established, and on
        // that replay ex.Order is DETACHED. Native ExecutionId keeps the posted
        // execution_id stable across that detach when NT supplies it; this guard
        // remains the fallback for older/unusable native IDs.
        // Keyed on the PHYSICAL fill identity (account|instrument|side|qty|price|ms),
        // which survives the detach. Per-addon-lifecycle and bounded by fills/day
        // (~1k), same growth profile as _orderEventSeen above.
        private readonly HashSet<string> _fillIdentitySeen = new HashSet<string>();
        private readonly object _fillSeenLock = new object();

        // ── AddOn lifecycle ────────────────────────────────────────────────────

        protected override void OnStateChange()
        {
            if (State == State.SetDefaults)
            {
                Name        = "RalphFillsExporter";
                Description = "POSTs every NT execution to ralph-live:8900/fills for Ralph P&L reconciliation";
            }
            else if (State == State.Configure)
            {
                _http = new HttpClient { Timeout = TimeSpan.FromSeconds(10) };
                _http.DefaultRequestHeaders.Authorization =
                    new AuthenticationHeaderValue("Bearer", AUTH_TOKEN);

                EnsureOutputDir();
                _etZone = ResolveEasternZone();
                _gridExportDir = ResolveGridExportDir();
                EnsureBacktestsDir();
                _gridTimer = new Timer(
                    _ => SafeMaybeFireGridExport(),
                    null,
                    TimeSpan.FromMinutes(1),
                    TimeSpan.FromMinutes(1));

                // Account snapshot push timer (issue #201). Fires every 60s, posts
                // one /account_snapshot per subscribed account using buffered
                // AccountItemUpdate values. First fire 30s after init so we don't
                // race subscription setup.
                _snapshotTimer = new Timer(
                    _ => SafeFireAccountSnapshots(),
                    null,
                    TimeSpan.FromSeconds(30),
                    SNAPSHOT_INTERVAL);

                // Subscribe to AccountStatusUpdate to catch accounts as they come online.
                // Do NOT enumerate Account.All here — it races with NT's account init thread
                // and causes "Object reference not set to an instance of an object" NRE on startup.
                Account.AccountStatusUpdate += OnAccountStatusUpdate;
                Log($"Configure complete version={ADDON_VERSION} grid_export_dir={_gridExportDir} — waiting for accounts");
            }
            else if (State == State.Active)
            {
                // Safe to enumerate Account.All here — platform is fully initialized.
                // Also catches any accounts that came online before AccountStatusUpdate fired.
                lock (Account.All)
                {
                    foreach (Account acct in Account.All)
                        TrySubscribeAccount(acct);
                }
                Log($"Active — subscribed to {_subscribed.Count} account(s)");
            }
            else if (State == State.Terminated)
            {
                Account.AccountStatusUpdate -= OnAccountStatusUpdate;
                lock (_subscribed)
                {
                    foreach (Account acct in _subscribed)
                    {
                        acct.ExecutionUpdate    -= OnAccountExecution;
                        acct.AccountItemUpdate  -= OnAccountItemUpdate;
                        acct.OrderUpdate        -= OnAccountOrder;   // issue #752
                    }
                    _subscribed.Clear();
                }
                lock (_fillSeenLock) { _fillIdentitySeen.Clear(); }   // issue #1354
                _gridTimer?.Dispose();
                _gridTimer = null;
                _snapshotTimer?.Dispose();
                _snapshotTimer = null;
                _http?.Dispose();
                _http = null;
                Log("Terminated — all account subscriptions removed");
            }
        }

        // ── Account subscription helpers ──────────────────────────────────────

        private void OnAccountStatusUpdate(object sender, AccountStatusEventArgs e)
        {
            TrySubscribeAccount(e.Account);
        }

        private void TrySubscribeAccount(Account acct)
        {
            if (acct == null) return;
            lock (_subscribed)
            {
                if (_subscribed.Add(acct))
                {
                    acct.ExecutionUpdate   += OnAccountExecution;
                    acct.AccountItemUpdate += OnAccountItemUpdate;  // issue #201
                    acct.OrderUpdate       += OnAccountOrder;       // issue #752
                    Log($"Subscribed account={acct.Name}");
                }
            }
            // issue #1500: seeding deliberately does NOT happen here. State.Active
            // calls this inside lock(Account.All), and running Account.Get() under
            // that platform lock risks deadlocking NT at startup (PR #1504 review).
            // The snapshot timer's seed pass (first fire 30s post-init, outside
            // any platform lock) owns all seeding and refreshing.
        }

        // issue #1500 (rev 2, PR #1504 review): Get()-driven seed/refresh for
        // accounts the event stream leaves dark — an account that never fires
        // AccountItemUpdate never enters _snapshots and the 60s timer never
        // posts it (observed: APEX 0059 dark 645 min on 2026-08-07 across three
        // NT restarts while active peers resumed). Called ONLY from the snapshot
        // timer tick. Guards, in order:
        //   1. Connection gate: skip only when a connection EXISTS and reports
        //      non-Connected. Null Connection is allowed through — blocking it
        //      silently re-creates the idle-darkness this fix cures.
        //   2. Frozen-feed gate (#253 preserved): fills advancing while
        //      AccountItemUpdate stays silent is the provable frozen-feed tell
        //      (the BX103090-04 mode) — do NOT refresh-stamp; let SNAPSHOT_STALE
        //      fire. A truly idle account refreshes freely: with no activity its
        //      Get() values cannot be meaningfully stale.
        //   3. Zero gate: refuse only when cash AND netLiq BOTH read 0.0 (a
        //      not-ready connection); a $0 snapshot on a funded account would
        //      read as blown broker truth. Logged once per account.
        //   4. CAS gate: the caller passes the LastUpdateUtc it observed; if an
        //      event-driven update landed in between, the refresh yields —
        //      older Get() reads must never overwrite fresher event values.
        private void TrySeedSnapshot(Account acct, DateTime? observedLastUpdateUtc)
        {
            if (acct == null || string.IsNullOrEmpty(acct.Name)) return;
            try
            {
                var connStatus = acct.Connection?.Status;
                if (connStatus.HasValue && connStatus.Value != ConnectionStatus.Connected)
                    return;

                DateTime lastEvent;
                DateTime lastActivity;
                lock (_snapshotLock)
                {
                    lastEvent = _snapshots.TryGetValue(acct.Name, out AccountSnapshot cur)
                        ? cur.LastEventUtc : DateTime.MinValue;
                    _lastActivityUtc.TryGetValue(acct.Name, out lastActivity);
                }
                if (lastActivity != default(DateTime) && lastActivity > lastEvent + FROZEN_FEED_GRACE)
                {
                    if (_frozenFeedLogged.Add(acct.Name))
                        Log($"SNAPSHOT_REFRESH_SUPPRESSED account={acct.Name} reason=fills_advancing_without_item_updates — leaving #253 staleness guard armed (issue #1500)");
                    return;
                }

                double cash   = acct.Get(AccountItem.CashValue,      Currency.UsDollar);
                double netLiq = acct.Get(AccountItem.NetLiquidation, Currency.UsDollar);
                if (cash == 0.0 && netLiq == 0.0)
                {
                    if (_seedZeroLogged.Add(acct.Name))
                        Log($"SNAPSHOT_SEED_ZERO account={acct.Name} — Get() reads 0/0 (connection not ready?); retrying every tick (issue #1500)");
                    return;
                }
                double realized   = acct.Get(AccountItem.RealizedProfitLoss,   Currency.UsDollar);
                double unrealized = acct.Get(AccountItem.UnrealizedProfitLoss, Currency.UsDollar);
                double buyingPwr  = acct.Get(AccountItem.BuyingPower,          Currency.UsDollar);
                bool seededNew;
                lock (_snapshotLock)
                {
                    bool exists = _snapshots.TryGetValue(acct.Name, out AccountSnapshot snap);
                    // CAS: yield to any event-driven update that landed after the
                    // caller sampled LastUpdateUtc.
                    if (exists != observedLastUpdateUtc.HasValue) return;
                    if (exists && snap.LastUpdateUtc != observedLastUpdateUtc.Value) return;
                    seededNew = !exists;
                    if (seededNew)
                    {
                        snap = new AccountSnapshot();
                        _snapshots[acct.Name] = snap;
                    }
                    snap.CashValue      = cash;
                    snap.NetLiquidation = netLiq;
                    snap.RealizedPnL    = realized;
                    snap.UnrealizedPnL  = unrealized;
                    // Trusted once the zero gate passed — a genuine $0 buying
                    // power must ship (PR #1504 review: the old falsy-zero guard
                    // kept a stale non-zero value alive forever).
                    snap.BuyingPower    = buyingPwr;
                    snap.LastUpdateUtc  = DateTime.UtcNow;
                    // LastEventUtc deliberately untouched — it tracks only real
                    // AccountItemUpdate arrivals, which the frozen-feed gate reads.
                }
                // Log seeds (rare, diagnostic); refreshes are silent — they fire
                // every tick for every idle account and would flood the log.
                if (seededNew)
                    Log($"Seeded snapshot account={acct.Name} cash={cash} netLiq={netLiq} (issue #1500)");
            }
            catch (Exception ex)
            {
                Log($"SNAPSHOT_SEED_FAILED account={acct?.Name} err={ex.Message}");
            }
        }

        // ── Execution handler ─────────────────────────────────────────────────

        private void OnAccountExecution(object sender, ExecutionEventArgs e)
        {
            Execution ex = e.Execution;
            if (ex == null) return;

            // issue #1500: record per-account fill activity. Fills advancing while
            // AccountItemUpdate stays silent is the provable frozen-feed tell the
            // snapshot refresh uses to keep the #253 staleness guard armed.
            if (ex.Account != null && !string.IsNullOrEmpty(ex.Account.Name))
                lock (_snapshotLock) { _lastActivityUtc[ex.Account.Name] = DateTime.UtcNow; }

            string account   = ex.Account?.Name ?? "unknown";
            string instrument= ex.Instrument?.FullName ?? "unknown";  // e.g. "GC 06-26"
            string side      = ex.MarketPosition == MarketPosition.Long ? "Long" : "Short";
            double price     = ex.Price;
            int    quantity  = ex.Quantity;
            string orderId   = ex.Order?.OrderId ?? "";
            string timestamp = DateTime.SpecifyKind(ex.Time, DateTimeKind.Utc).ToString("o");  // force UTC regardless of NT's DateTimeKind

            // issue #2001: NT's native ExecutionId distinguishes separate executions
            // of the same order even when they share a timestamp millisecond. Prefix
            // the account length to namespace the broker ID without ambiguous joins.
            // Retain the historical composite only when NT omits its native ID.
            string nativeExecutionId = ex.ExecutionId;
            string legacyExecutionId = $"{account}_{orderId}_{ex.Time:yyyyMMddHHmmssfff}";
            bool useNativeExecutionId = !string.IsNullOrWhiteSpace(nativeExecutionId);
            string executionId = useNativeExecutionId
                ? $"nt:{account.Length}:{account}:{nativeExecutionId}"
                : legacyExecutionId;

            // ── issue #1354: suppress broker-reconnect execution replay ──────────
            // NT re-fires ExecutionUpdate for the session's executions when a broker
            // connection is re-established, and on that replay `ex.Order` is DETACHED.
            // Without a native ID the legacy key degrades to `ACCOUNT__<ts>`, a
            // DIFFERENT key for the SAME physical fill. Keep the physical identity
            // guard for that fallback and for NT replays missing native IDs.
            // (2026-07-29: Bulenox-Rithmic reconnected at 20:54:54.726Z; the six
            // 13:3x MNQ fills were re-emitted at 20:54:54 with an empty order_id.)
            //
            // Dedupe on the PHYSICAL fill identity — which does not depend on
            // ex.Order — in the spirit of the OrderUpdate handler's
            // (order_id, order_state) dedupe below. Session-scoped, so an NT
            // restart's replay is caught by the server-side fill-identity guard
            // instead (services/nt-webhook/server.py FILL_IDENTITY_INSERT_SQL);
            // that guard is the durable layer, this one stops the POST at the source.
            //
            // EVERY fill is RECORDED in the set, but only a fill with an
            // UNRESOLVABLE OrderId is ever suppressed by it — the same scoping the
            // server-side guard uses. Two genuine partial fills of a multi-lot
            // order can share account, order, price and millisecond; #2001 is a
            // production example. Suppressing either populated-order event would
            // lose a real fill. Only the detached-Order replay is dropped.
            string identityKey = string.Join("|",
                account,
                instrument,
                side,
                quantity.ToString(CultureInfo.InvariantCulture),
                price.ToString("R", CultureInfo.InvariantCulture),
                ex.Time.ToString("yyyyMMddHHmmssfff", CultureInfo.InvariantCulture));
            bool identityAlreadySeen;
            lock (_fillSeenLock)
            {
                identityAlreadySeen = !_fillIdentitySeen.Add(identityKey);
            }
            if (string.IsNullOrEmpty(orderId) && !useNativeExecutionId)
            {
                // Never silent: without a native ExecutionId, an unresolvable OrderId
                // means this fill's execution_id cannot collide with its own duplicate,
                // so the identity guards are the only defense against a phantom row.
                const string identityStatus = "native ExecutionId unavailable; fallback execution_id is NOT collision-stable";
                Log($"FILL_ORDER_UNRESOLVED account={account} instrument={instrument} " +
                    $"side={side} qty={quantity} px={price} exec_id={executionId} — " +
                    $"ex.Order detached; {identityStatus} (issue #1354)");
                if (identityAlreadySeen)
                {
                    Log($"FILL_REPLAY_SUPPRESSED account={account} instrument={instrument} " +
                        $"side={side} qty={quantity} px={price} identity={identityKey} — " +
                        "already exported this session (issue #1354)");
                    return;
                }
            }

            // Fills before 14:30 UTC (09:30 ET) are NT connectivity tests — not Ralph orders.
            // The reconciler classifies them as pre_session_test; flag here for NT Output visibility.
            DateTime utcTime   = DateTime.SpecifyKind(ex.Time, DateTimeKind.Utc);
            bool isPreSession  = utcTime.Hour * 60 + utcTime.Minute < 14 * 60 + 30;

            // Log BEFORE the async POST so we always see what fired, even if POST hangs
            if (isPreSession)
                Log($"PRESESSION_FILL account={account} instrument={instrument} side={side} qty={quantity} px={price} exec_id={executionId}");
            else
                Log($"FILL account={account} instrument={instrument} side={side} qty={quantity} px={price} exec_id={executionId}");

            // Local CSV audit (synchronous, small write, mutex-safe)
            AppendCsv(timestamp, account, instrument, side, quantity, price, orderId, executionId);

            // Buffer for Grid CSV export at session close
            try
            {
                lock (_bufferLock)
                {
                    _execBuffer.Add(new ExecRow
                    {
                        TimeUtc    = DateTime.SpecifyKind(ex.Time, DateTimeKind.Utc),
                        ExecId     = ex.ExecutionId ?? executionId,
                        Instrument = ex.Instrument?.FullName ?? "unknown",
                        Account    = account,
                        Price      = price,
                        Quantity   = quantity,
                        Position   = ex.MarketPosition,
                        OrderId    = orderId,
                    });
                }
            }
            catch (Exception bufEx)
            {
                Log($"BUFFER_APPEND_FAILED err={bufEx.Message}");
            }

            // Fire-and-forget HTTP POST — NEVER await on the NT event thread
            var payload = JsonConvert.SerializeObject(new Dictionary<string, object>
            {
                ["execution_id"]  = executionId,
                ["legacy_execution_id"] = legacyExecutionId,
                ["order_id"]      = orderId,
                ["account"]       = account,
                ["instrument"]    = instrument,
                ["side"]          = side,
                ["price"]         = price,
                ["quantity"]      = quantity,
                ["timestamp"]     = timestamp,
                ["is_pre_session"] = isPreSession,
            });

            long startMs = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
            Task.Run(async () => await PostFillAsync(payload, account, instrument, startMs).ConfigureAwait(false));
        }

        // ── Order-update handler (issue #752) ─────────────────────────────────
        // Captures every order-state transition so the entry-fill → bracket-stop
        // PLACEMENT gap can be measured directly (AC-5 follow-up to #654/#661).
        // Read-only: it never mutates or cancels an order. Fire-and-forget POST,
        // exactly like OnAccountExecution — NEVER block or throw on the NT event
        // thread (an exception here would break NT's order-event dispatch).
        private void OnAccountOrder(object sender, OrderEventArgs e)
        {
            try
            {
                Order ord = e.Order;
                if (ord == null) return;

                string orderState = e.OrderState.ToString();
                string orderId    = ord.OrderId ?? e.OrderId ?? "";
                if (string.IsNullOrEmpty(orderId)) return;

                // De-dup per (order_id, state): a trailing stop re-emits "Working"
                // on every price move — we only want the first sighting of each
                // transition (earliest Submitted/Accepted drives placement latency).
                string seenKey = orderId + "|" + orderState;
                lock (_orderSeenLock)
                {
                    if (!_orderEventSeen.Add(seenKey))
                        return;
                }

                string account    = ord.Account?.Name ?? "unknown";
                string instrument = ord.Instrument?.FullName ?? "unknown";
                string orderName  = ord.Name ?? "";
                string orderType  = ord.OrderType.ToString();     // Market / Limit / StopMarket / StopLimit / ...
                string orderAction= ord.OrderAction.ToString();   // Buy / Sell / BuyToCover / SellShort
                string ocoId      = ord.Oco ?? "";
                // e.Time is the state-transition instant; force UTC regardless of
                // NT's DateTimeKind (mirrors the fill handler's timestamp).
                string timestamp  = DateTime.SpecifyKind(e.Time, DateTimeKind.Utc).ToString("o");

                // Issue #2100: the broker's native rejection text (e.g. "Order can be
                // placed by administrators only" = gotcha #87 blown/locked account) was
                // never exported, so nt_order_events.native_reason stayed NULL and the
                // restriction detector had nothing to classify. Read both fields in
                // their own guard — a failure here must never drop the order event.
                string nativeError = null;
                string errorCode   = null;
                try
                {
                    nativeError = e.Comment;  // NT8 OrderEventArgs has no NativeError; the log's "Native error=" is Comment
                    errorCode   = e.Error.ToString();
                }
                catch (Exception exErr)
                {
                    Log($"ORDER_NATIVE_ERROR_READ_FAILED order_id={orderId} err={exErr.Message}");
                }

                Log($"ORDER account={account} instrument={instrument} name={orderName} type={orderType} " +
                    $"action={orderAction} state={orderState} oco={ocoId} order_id={orderId}" +
                    (string.IsNullOrWhiteSpace(nativeError) ? "" : $" native_error='{nativeError}'"));

                var fields = new Dictionary<string, object>
                {
                    ["order_id"]     = orderId,
                    ["account"]      = account,
                    ["instrument"]   = instrument,
                    ["order_name"]   = orderName,
                    ["order_type"]   = orderType,
                    ["order_action"] = orderAction,
                    ["order_state"]  = orderState,
                    ["oco_id"]       = ocoId,
                    ["quantity"]     = e.Quantity,
                    ["limit_price"]  = e.LimitPrice,
                    ["stop_price"]   = e.StopPrice,
                    ["timestamp"]    = timestamp,
                };
                if (!string.IsNullOrEmpty(errorCode))
                    fields["error_code"] = errorCode;
                // Omit the key when blank: server.py's normalized_native_reason takes the
                // first PRESENT key, so an empty string must not be sent as evidence.
                if (!string.IsNullOrWhiteSpace(nativeError))
                    fields["native_reason"] = nativeError;
                var payload = JsonConvert.SerializeObject(fields);

                long startMs = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
                Task.Run(async () => await PostOrderEventAsync(payload, account, orderId, startMs).ConfigureAwait(false));
            }
            catch (Exception ex)
            {
                // Never let an order-capture error propagate onto NT's event thread.
                Log($"ORDER_HANDLER_FAILED err={ex.Message}");
            }
        }

        // ── Account-item update handler (issue #201) ──────────────────────────

        private void OnAccountItemUpdate(object sender, AccountItemEventArgs e)
        {
            if (e == null || e.Account == null) return;

            string accountName = e.Account.Name ?? "unknown";
            double value       = e.Value;
            AccountItem item   = e.AccountItem;

            lock (_snapshotLock)
            {
                if (!_snapshots.TryGetValue(accountName, out AccountSnapshot snap))
                {
                    snap = new AccountSnapshot();
                    _snapshots[accountName] = snap;
                }
                // Track only the fields the dora /account_snapshot endpoint
                // expects. Other AccountItem updates are ignored.
                switch (item)
                {
                    case AccountItem.CashValue:           snap.CashValue       = value; break;
                    case AccountItem.NetLiquidation:      snap.NetLiquidation  = value; break;
                    case AccountItem.RealizedProfitLoss:  snap.RealizedPnL     = value; break;
                    case AccountItem.UnrealizedProfitLoss:snap.UnrealizedPnL   = value; break;
                    case AccountItem.BuyingPower:         snap.BuyingPower     = value; break;
                    default: return;
                }
                snap.LastUpdateUtc = DateTime.UtcNow;
                // issue #1500: LastEventUtc records REAL item-update arrivals only
                // (the refresh path never writes it); recovering events also
                // re-arm the frozen-feed log for a future freeze.
                snap.LastEventUtc  = snap.LastUpdateUtc;
                _frozenFeedLogged.Remove(accountName);
            }
        }

        // PR #1504 review: a 401/403 is a normal HTTP response, not an exception —
        // it takes neither the fallback path nor any retry, so a token mismatch
        // silently kills all telemetry while logs look routine. Make it greppable.
        private void WarnIfAuthFailure(int status, string surface)
        {
            if (status == 401 || status == 403)
                Log($"AUTH_FAILED surface={surface} status={status} — RALPH_NT_WEBHOOK_TOKEN mismatch with receiver? {surface} POSTs are being dropped.");
        }

        private static void WarnIfAmbiguousCutover(int status, string account, string instrument)
        {
            if (status == 409)
                Log($"FILL_REJECTED_AMBIGUOUS_CUTOVER account={account} instrument={instrument} status=409 — legacy/native identity collision; operator review required");
        }

        private void SafeFireAccountSnapshots()
        {
            try { FireAccountSnapshots(); }
            catch (Exception ex) { Log($"SNAPSHOT_TICK_FAILED err={ex.Message}"); }
        }

        // Snapshots are required to carry both CashValue and NetLiquidation —
        // dora's nt_account_snapshots schema marks both NOT NULL. Realized,
        // unrealized, and BuyingPower are nullable and may be omitted.
        private void FireAccountSnapshots()
        {
            // issue #1500: before building rows, seed accounts that have never
            // fired an AccountItemUpdate and refresh quiet accounts whose values
            // are older than ~1.5 ticks. Active accounts stay event-driven; the
            // #253 staleness skip below fires only when TrySeedSnapshot's own
            // guards (frozen feed / disconnected / zero reads) keep refusing —
            // a genuinely dead feed. The observed LastUpdateUtc rides along as
            // a CAS token so a refresh can never clobber a fresher event update.
            List<Account> subscribedCopy;
            lock (_subscribed) { subscribedCopy = new List<Account>(_subscribed); }
            foreach (Account acct in subscribedCopy)
            {
                if (acct == null || string.IsNullOrEmpty(acct.Name)) continue;
                DateTime? observed = null;
                bool needsSeedOrRefresh;
                lock (_snapshotLock)
                {
                    if (_snapshots.TryGetValue(acct.Name, out AccountSnapshot s))
                    {
                        observed = s.LastUpdateUtc;
                        needsSeedOrRefresh = (DateTime.UtcNow - s.LastUpdateUtc) > TimeSpan.FromSeconds(90);
                    }
                    else
                    {
                        needsSeedOrRefresh = true;
                    }
                }
                if (needsSeedOrRefresh) TrySeedSnapshot(acct, observed);
            }

            // Take a copy under lock so the POST loop never holds it.
            List<KeyValuePair<string, AccountSnapshot>> rows;
            lock (_snapshotLock)
            {
                rows = new List<KeyValuePair<string, AccountSnapshot>>(_snapshots.Count);
                foreach (var kv in _snapshots)
                {
                    rows.Add(new KeyValuePair<string, AccountSnapshot>(
                        kv.Key,
                        // Shallow clone so subsequent updates don't mutate
                        // the row mid-serialization.
                        new AccountSnapshot
                        {
                            CashValue       = kv.Value.CashValue,
                            NetLiquidation  = kv.Value.NetLiquidation,
                            RealizedPnL     = kv.Value.RealizedPnL,
                            UnrealizedPnL   = kv.Value.UnrealizedPnL,
                            BuyingPower     = kv.Value.BuyingPower,
                            LastUpdateUtc   = kv.Value.LastUpdateUtc,
                        }));
                }
            }

            if (rows.Count == 0)
            {
                Log("SNAPSHOT_TICK no_accounts_subscribed");
                return;
            }

            int posted  = 0;
            int skipped = 0;
            foreach (var kv in rows)
            {
                string accountName = kv.Key;
                AccountSnapshot snap = kv.Value;

                // Don't ship rows missing the NOT NULL fields — server would
                // reject and we'd waste an HTTP round-trip. NT delivers all
                // tracked AccountItems within a few seconds of subscription.
                if (snap.CashValue == null || snap.NetLiquidation == null)
                {
                    skipped++;
                    continue;
                }

                // Per-account staleness guard (issue #253). If NT silently stops
                // firing AccountItemUpdate for one account (observed on
                // BX103090-04 stalled 487 min while addon kept POSTing the same
                // observed_at), the buffered values remain populated but
                // LastUpdateUtc never advances. Skip the POST so the dashboard
                // falls back to em-dash (graceful degradation per #240A) and
                // operators get a greppable log line for triage. Operator
                // workaround: restart NinjaTrader to force re-subscription via
                // the State.Active block's Account.All enumeration.
                TimeSpan staleness = DateTime.UtcNow - snap.LastUpdateUtc;
                if (staleness > SNAPSHOT_STALE_THRESHOLD)
                {
                    Log($"SNAPSHOT_STALE account={accountName} staleness_min={staleness.TotalMinutes:F1} threshold_min={SNAPSHOT_STALE_THRESHOLD.TotalMinutes:F1} skipping_post");
                    skipped++;
                    continue;
                }

                string observedAtIso = DateTime.SpecifyKind(snap.LastUpdateUtc, DateTimeKind.Utc).ToString("o");
                var payloadDict = new Dictionary<string, object>
                {
                    ["account"]         = accountName,
                    ["cash_value"]      = snap.CashValue.Value,
                    ["net_liquidation"] = snap.NetLiquidation.Value,
                    ["observed_at"]     = observedAtIso,
                };
                if (snap.RealizedPnL    != null) payloadDict["realized_pnl"]   = snap.RealizedPnL.Value;
                if (snap.UnrealizedPnL  != null) payloadDict["unrealized_pnl"] = snap.UnrealizedPnL.Value;
                if (snap.BuyingPower    != null) payloadDict["buying_power"]   = snap.BuyingPower.Value;

                string payload = JsonConvert.SerializeObject(payloadDict);

                long startMs = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
                Task.Run(async () => await PostAccountSnapshotAsync(payload, accountName, startMs).ConfigureAwait(false));
                posted++;
            }

            Log($"SNAPSHOT_TICK posted={posted} skipped={skipped} subscribed={rows.Count}");
        }

        private async Task PostAccountSnapshotAsync(string json, string account, long startMs)
        {
            string url = SNAPSHOT_PRIMARY;
            try
            {
                var content  = new StringContent(json, Encoding.UTF8, "application/json");
                var response = await _http.PostAsync(url, content).ConfigureAwait(false);
                long ms      = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() - startMs;
                Log($"SNAPSHOT_POSTED account={account} status={(int)response.StatusCode} latency={ms}ms url={url}");
                WarnIfAuthFailure((int)response.StatusCode, "account_snapshot");
                return;
            }
            catch (Exception ex)
            {
                Log($"SNAPSHOT_POST_RETRY account={account} primary_err={ex.Message} trying fallback");
            }

            url = SNAPSHOT_FALLBACK;
            try
            {
                var content  = new StringContent(json, Encoding.UTF8, "application/json");
                var response = await _http.PostAsync(url, content).ConfigureAwait(false);
                long ms      = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() - startMs;
                Log($"SNAPSHOT_POSTED(fallback) account={account} status={(int)response.StatusCode} latency={ms}ms url={url}");
                WarnIfAuthFailure((int)response.StatusCode, "account_snapshot");
            }
            catch (Exception ex)
            {
                Log($"SNAPSHOT_POST_FAILED account={account} err={ex.Message} — snapshot dropped");
            }
        }

        // ── HTTP POST (runs on threadpool) ────────────────────────────────────

        private async Task PostFillAsync(string json, string account, string instrument, long startMs)
        {
            int status = await PostCriticalWithRetryAsync(
                "POST", WEBHOOK_PRIMARY, WEBHOOK_FALLBACK, json,
                $"account={account} instrument={instrument}", startMs).ConfigureAwait(false);
            WarnIfAmbiguousCutover(status, account, instrument);
            WarnIfAuthFailure(status, "fills");
            if (status < 0 || IsRetryableStatus(status))
                Log($"POST_FAILED account={account} instrument={instrument} final_status={status} — fill is in CSV only; " +
                    "backfill with scripts/backfill_nt_fills_from_csv.py (issue #2097)");
        }

        // ── Critical POST retry (issue #2097, runs on threadpool) ─────────────
        // The webhook sheds load with 503 (and 408 on slow reads). A 503 is a
        // normal HTTP response, not an exception, so the old code logged
        // "POSTED status=503" and dropped the fill forever. Retry 408/429/5xx with
        // bounded jittered backoff on the primary (~7.75s nominal), then one last
        // try on the fallback URL. A network exception switches the remaining
        // attempts to the fallback immediately (old MagicDNS behaviour).
        // Idempotent server-side: /fills is unique on execution_id (native
        // nt:{len}:{account}:{ExecutionId}); /order_update on
        // (account, order_id, order_state, nt_time). Pure async — Task.Delay,
        // never Thread.Sleep — and only ever reached via Task.Run, so NT's event
        // thread is never blocked.
        private static readonly int[] CRITICAL_RETRY_DELAYS_MS = { 0, 250, 500, 1000, 2000, 4000 };
        private const int CRITICAL_FALLBACK_DELAY_MS = 2000;
        private static readonly Random _retryJitter = new Random();
        private static readonly object _retryJitterLock = new object();

        private static bool IsRetryableStatus(int status)
        {
            return status == 408 || status == 429 || (status >= 500 && status <= 599);
        }

        private static int Jittered(int delayMs)
        {
            if (delayMs <= 0) return 0;
            lock (_retryJitterLock)
            {
                // ±25% so the :41 snapshot-burst victims do not retry in lockstep.
                return (int)(delayMs * (0.75 + 0.5 * _retryJitter.NextDouble()));
            }
        }

        // Returns the final HTTP status, or -1 if every attempt threw.
        private async Task<int> PostCriticalWithRetryAsync(
            string tag, string primaryUrl, string fallbackUrl, string json, string context, long startMs)
        {
            string url = primaryUrl;
            int status = -1;
            for (int attempt = 0; attempt < CRITICAL_RETRY_DELAYS_MS.Length; attempt++)
            {
                if (attempt > 0)
                    await Task.Delay(Jittered(CRITICAL_RETRY_DELAYS_MS[attempt])).ConfigureAwait(false);
                status = await TryPostOnceAsync(tag, url, json, context, startMs, attempt).ConfigureAwait(false);
                if (status >= 0 && !IsRetryableStatus(status)) return status;
                if (status < 0) url = fallbackUrl;
            }
            if (url != fallbackUrl)
            {
                await Task.Delay(Jittered(CRITICAL_FALLBACK_DELAY_MS)).ConfigureAwait(false);
                status = await TryPostOnceAsync(tag, fallbackUrl, json, context, startMs,
                                                CRITICAL_RETRY_DELAYS_MS.Length).ConfigureAwait(false);
            }
            return status;
        }

        private async Task<int> TryPostOnceAsync(string tag, string url, string json, string context, long startMs, int attempt)
        {
            try
            {
                using (var content = new StringContent(json, Encoding.UTF8, "application/json"))
                using (var response = await _http.PostAsync(url, content).ConfigureAwait(false))
                {
                    int status = (int)response.StatusCode;
                    long ms = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() - startMs;
                    string suffix = url == WEBHOOK_FALLBACK || url == ORDER_FALLBACK ? "(fallback)" : "";
                    string verb = IsRetryableStatus(status) ? $"{tag}_RETRYABLE" : $"{tag}ED{suffix}";
                    Log($"{verb} {context} status={status} attempt={attempt} latency={ms}ms url={url}");
                    return status;
                }
            }
            catch (Exception ex)
            {
                Log($"{tag}_RETRY {context} attempt={attempt} err={ex.Message} url={url} switching to fallback");
                return -1;
            }
        }

        // ── Order-event POST (issue #752, runs on threadpool) ─────────────────

        private async Task PostOrderEventAsync(string json, string account, string orderId, long startMs)
        {
            int status = await PostCriticalWithRetryAsync(
                "ORDER_POST", ORDER_PRIMARY, ORDER_FALLBACK, json,
                $"account={account} order_id={orderId}", startMs).ConfigureAwait(false);
            WarnIfAuthFailure(status, "order_update");
            if (status < 0 || IsRetryableStatus(status))
                Log($"ORDER_POST_FAILED account={account} order_id={orderId} final_status={status} — order event dropped");
        }

        // ── Helpers ───────────────────────────────────────────────────────────

        private void AppendCsv(string timestamp, string account, string instrument, string side,
                                int quantity, double price, string orderId, string executionId)
        {
            string dir  = Path.Combine(Globals.UserDataDir, "outputs");
            string file = Path.Combine(dir, $"RalphFills-{DateTime.UtcNow:yyyyMMdd}.csv");
            string line = $"{timestamp},{account},{instrument},{side},{quantity},{price},{orderId},{executionId}{Environment.NewLine}";
            lock (_csvLock)
            {
                File.AppendAllText(file, line, Encoding.UTF8);
            }
        }

        // ── Grid CSV export (runs at session close) ────────────────────────

        private void SafeMaybeFireGridExport()
        {
            try { MaybeFireGridExport(); }
            catch (Exception ex) { Log($"GRID_EXPORT_CHECK_FAILED err={ex.Message}"); }
        }

        private void MaybeFireGridExport()
        {
            DateTime nowEt = TimeZoneInfo.ConvertTimeFromUtc(DateTime.UtcNow, _etZone);
            if (nowEt.DayOfWeek == DayOfWeek.Saturday || nowEt.DayOfWeek == DayOfWeek.Sunday) return;
            if (nowEt.TimeOfDay < GRID_EXPORT_ET) return;
            if (_lastGridExportDateEt.Date == nowEt.Date) return;

            Log($"GRID_EXPORT_TRIGGER nowEt={nowEt:yyyy-MM-dd HH:mm}");
            FireGridExport(nowEt.Date);  // sets _lastGridExportDateEt inside on success
        }

        private void FireGridExport(DateTime sessionDateEt)
        {
            List<ExecRow> snapshot;
            lock (_bufferLock)
            {
                snapshot = new List<ExecRow>(_execBuffer);
            }

            // %USERPROFILE%\Documents\backtests is the actual Syncthing-watched
            // folder on this Windows host (gotcha #80 + #89, issue #258).
            // The previous target C:\backtests was NOT under Syncthing's watched
            // set — exports landed there and stranded on the box until a Windows
            // scheduled task copied them across. Writing direct to
            // Documents\backtests removes the scheduled-task hop entirely.
            string dir = _gridExportDir;

            DateTime nowEt = TimeZoneInfo.ConvertTimeFromUtc(DateTime.UtcNow, _etZone);
            string timeStr = nowEt.ToString("hh-mm", CultureInfo.InvariantCulture);
            string ampm    = nowEt.Hour < 12 ? "AM" : "PM";
            string filename = $"NinjaTrader Grid {sessionDateEt:yyyy-MM-dd} {timeStr} {ampm}.csv";
            string path     = Path.Combine(dir, filename);

            var sb = new StringBuilder();
            sb.AppendLine("Time,Category,Message,");

            int rowCount = 0;
            foreach (ExecRow row in snapshot)
            {
                DateTime rowEt = TimeZoneInfo.ConvertTimeFromUtc(row.TimeUtc, _etZone);
                if (rowEt.Date != sessionDateEt) continue;

                // Timestamp: "M/d/yyyy h:mm:ss tt" (non-padded, UTC since NT clock = UTC)
                string ts   = row.TimeUtc.ToString("M/d/yyyy h:mm:ss tt", CultureInfo.InvariantCulture);
                // Short time for trailing Time field
                string tsShort = row.TimeUtc.ToString("M/d/yyyy h:mm tt", CultureInfo.InvariantCulture);
                string pos  = row.Position == MarketPosition.Long ? "Long" : "Short";
                string priceStr = row.Price.ToString("G", CultureInfo.InvariantCulture);
                string msg  = $"Execution='{row.ExecId}' Instrument='{row.Instrument}' Account='{row.Account}' " +
                              $"Exchange=Default Price={priceStr} Quantity={row.Quantity} " +
                              $"Market position={pos} Operation=Operation_Add Order='{row.OrderId}' " +
                              $"Time='{tsShort}'";

                sb.AppendLine($"{ts},Execution,{msg},");
                rowCount++;
            }

            lock (_csvLock)
            {
                File.WriteAllText(path, sb.ToString(), Encoding.UTF8);
            }

            _lastGridExportDateEt = sessionDateEt;  // mark done AFTER successful write
            Log($"GRID_EXPORT_DONE file={filename} rows={rowCount} session_date={sessionDateEt:yyyy-MM-dd} dir={dir} version={ADDON_VERSION}");
        }

        private void EnsureBacktestsDir()
        {
            try
            {
                if (!Directory.Exists(_gridExportDir))
                    Directory.CreateDirectory(_gridExportDir);
            }
            catch (Exception ex)
            {
                Log($"GRID_DIR_FAILED dir={_gridExportDir} err={ex.Message}");
            }
        }

        // Resolve the Syncthing-watched export folder for this host (issue #258).
        // Uses %USERPROFILE%\Documents\backtests via Environment.GetFolderPath so
        // the path is correct regardless of which Windows user runs the addon.
        // Falls back to a literal Administrator path if MyDocuments resolves to
        // an empty string (rare — e.g. corrupted user profile) so the export
        // never silently writes to the current-working-directory.
        private string ResolveGridExportDir()
        {
            try
            {
                string docs = Environment.GetFolderPath(Environment.SpecialFolder.MyDocuments);
                if (string.IsNullOrWhiteSpace(docs))
                {
                    Log("GRID_DIR_RESOLVE_FALLBACK MyDocuments=empty — using C:\\Users\\Administrator\\Documents\\backtests");
                    return @"C:\Users\Administrator\Documents\backtests";
                }
                return Path.Combine(docs, "backtests");
            }
            catch (Exception ex)
            {
                Log($"GRID_DIR_RESOLVE_FAILED err={ex.Message} — falling back to C:\\Users\\Administrator\\Documents\\backtests");
                return @"C:\Users\Administrator\Documents\backtests";
            }
        }

        private TimeZoneInfo ResolveEasternZone()
        {
            try { return TimeZoneInfo.FindSystemTimeZoneById("Eastern Standard Time"); }
            catch (Exception ex)
            {
                Log($"ET_ZONE_FALLBACK err={ex.Message} — using UTC; grid export will fire at 22:05 UTC");
                return TimeZoneInfo.Utc;
            }
        }

        private void EnsureOutputDir()
        {
            string dir = Path.Combine(Globals.UserDataDir, "outputs");
            if (!Directory.Exists(dir))
                Directory.CreateDirectory(dir);
        }

        private static void Log(string msg) =>
            NinjaTrader.Code.Output.Process($"[RalphFillsExporter] {msg}", PrintTo.OutputTab1);
    }
}
