// RalphAccountSync.cs — NinjaTrader 8 AddOn
//
// Closes ralph-trades-v3 issues #123 (auto balance sync) and #124 (auto NT
// session log export). One add-on, two jobs:
//
//   1. BALANCE SYNC (#123): every 5 minutes during the trading day, plus once
//      at session close, POST each connected prop-firm account's CashValue to
//      the Ralph API balance endpoint.
//
//          PATCH http://ralph-live:4000/api/prop-farm/accounts/{id}/balance
//          { "current_balance": <CashValue> }
//
//   2. SESSION LOG (#124): once at ~16:35 ET, walk SystemPerformance.RealTimeTrades
//      for the day and POST a per-account summary so PostMarketCheck has the
//      NT-side ground truth without a manual export step.
//
//          POST http://ralph-live:4000/api/live/nt-session-log
//          { "session_date": "...", "account": "...", "firm": "...",
//            "trades": [...], "session_pnl": ..., "session_trades": ... }
//
// SETUP (one time):
//   1. Set AUTH_TOKEN below to the value of RALPH_API_INTERNAL_SECRET from
//      ralph-live:~/live/ralph-trades-v3/api/.env (NOT the nt-webhook token — that
//      one is for the fills exporter only).
//   2. Confirm the ACCOUNT_TO_ID dictionary matches the current
//      prop_farm_accounts.id mapping (keep in sync with issue #123).
//   3. Copy this file to:
//        %USERPROFILE%\Documents\NinjaTrader 8\bin\Custom\AddOns\RalphAccountSync.cs
//   4. In NinjaScript Editor press F5 to compile.
//   5. Enable: Tools > Add Ons > RalphAccountSync > Enable
//
// HOW IT'S WIRED:
//   - Reaches the Ralph API over Tailscale (http://ralph-live:4000) so we don't
//     traverse the public internet or hit the Cloudflare Access boundary on
//     ralph.rhds.dev. Falls back to the Tailscale IP if MagicDNS isn't routing.
//   - Bearer auth uses RALPH_API_INTERNAL_SECRET — the same token the API
//     middleware (api/src/middleware/auth.ts) gates mutating routes with.
//   - Fire-and-forget POSTs run on the threadpool; we never block the NT UI
//     thread. Mirrors the pattern in RalphFillsExporter.cs.
//
// FALLBACK BEHAVIOUR:
//   - If this AddOn is disabled or NT is offline, the manual ✎ balance-edit
//     button on the dashboard still works (PR #122). PostMarketCheck still
//     reads whatever the user manually exported.
//   - On API failures, we log and keep going. We do not retry indefinitely;
//     the next timer tick will pick up the missed sync.
//
// DEPLOY NOTES:
//   - Do not commit AUTH_TOKEN to git. This file is the template; fill in the
//     token locally before saving onto the NT machine.
//   - After any code change: F5 in NinjaScript Editor, then
//     Tools > Add Ons > Disable > Enable to reload.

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
    public class RalphAccountSync : AddOnBase
    {
        // ── Configuration ──────────────────────────────────────────────────────
        // TODO: replace with value of RALPH_API_INTERNAL_SECRET from ralph-live:~/live/ralph-trades-v3/api/.env
        private const string AUTH_TOKEN     = "REPLACE_WITH_RALPH_API_INTERNAL_SECRET";
        // NOTE (2026-08-08, PR #1504 review): endpoints retargeted from the
        // RETIRED dora box (100.82.174.29) to ralph-live. This add-on is NOT
        // currently deployed on ninjatrader-jdr (absent from the AddOns dir) —
        // the placeholder AUTH_TOKEN was never provisioned — but a future
        // deploy of the old constants would have silently dropped every POST.
        private const string API_PRIMARY    = "http://ralph-live:4000";    // Tailscale MagicDNS
        private const string API_FALLBACK   = "http://100.92.182.40:4000"; // Tailscale IP

        // Balance sync timer (5 minutes during the trading day).
        private static readonly TimeSpan BALANCE_INTERVAL = TimeSpan.FromMinutes(5);

        // Session-end window. We fire a one-shot session-log POST the first time
        // the wall clock crosses this time-of-day in ET. 16:35 ET catches the
        // 16:00 close plus a 35-minute settlement margin (matches the executor's
        // post-session sweep and PostMarketCheck's >20:30 UTC minimum runtime).
        private static readonly TimeSpan SESSION_END_ET = new TimeSpan(16, 35, 0);

        // Only sync accounts we know how to map back to prop_farm_accounts.id.
        // Keep this in lock-step with the table in issue #123 and the live
        // prop_farm_accounts rows. Accounts not in this map are skipped.
        private static readonly Dictionary<string, int> ACCOUNT_TO_ID = new Dictionary<string, int>
        {
            { "LTE05074625520001",   7 }, // Lucid
            { "MFFUEVFLX582687001",  6 }, // MFFU
            { "TDFYSL50213667410",   4 }, // Tradeify (Electric Hawk MNQ)
            { "TDFYSL50386091176",   3 }, // Tradeify (Electric Avenger RTY)
            { "BX103090-01",        10 }, // Bulenox
        };

        // Firm label sent with the session log. Keep in lock-step with
        // engine/src/core/firm_configs.py firm names.
        private static readonly Dictionary<string, string> ACCOUNT_TO_FIRM = new Dictionary<string, string>
        {
            { "LTE05074625520001",   "lucid" },
            { "MFFUEVFLX582687001",  "mffu" },
            { "TDFYSL50213667410",   "tradeify" },
            { "TDFYSL50386091176",   "tradeify" },
            { "BX103090-01",         "bulenox" },
        };
        // ───────────────────────────────────────────────────────────────────────

        private HttpClient _http;
        private Timer _balanceTimer;
        private Timer _sessionEndTimer;
        private readonly object _csvLock = new object();
        private DateTime _lastSessionLogDateEt = DateTime.MinValue;  // YYYY-MM-DD only
        private TimeZoneInfo _etZone;

        // ── AddOn lifecycle ────────────────────────────────────────────────────

        protected override void OnStateChange()
        {
            if (State == State.SetDefaults)
            {
                Name        = "RalphAccountSync";
                Description = "POSTs prop-firm account balances + post-session trade logs to Ralph API (issues #123, #124)";
            }
            else if (State == State.Configure)
            {
                _http = new HttpClient { Timeout = TimeSpan.FromSeconds(15) };
                _http.DefaultRequestHeaders.Authorization =
                    new AuthenticationHeaderValue("Bearer", AUTH_TOKEN);

                EnsureOutputDir();
                _etZone = ResolveEasternZone();

                // Balance sync: fire one immediately so the dashboard reflects
                // current balances within seconds of the AddOn starting, then
                // every BALANCE_INTERVAL.
                _balanceTimer = new Timer(
                    _ => SafeSyncAllBalances("scheduled"),
                    null,
                    TimeSpan.FromSeconds(5),
                    BALANCE_INTERVAL);

                // Session-end: poll once a minute. When wall clock in ET crosses
                // SESSION_END_ET and we haven't fired today yet, run the session
                // log POST + a final balance sync, then mark today done.
                _sessionEndTimer = new Timer(
                    _ => SafeMaybeFireSessionEnd(),
                    null,
                    TimeSpan.FromMinutes(1),
                    TimeSpan.FromMinutes(1));

                Log($"Started — balance every {(int)BALANCE_INTERVAL.TotalMinutes}m, session-end at {SESSION_END_ET} ET. Mapped accounts: {string.Join(", ", ACCOUNT_TO_ID.Keys)}");
            }
            else if (State == State.Terminated)
            {
                _balanceTimer?.Dispose();
                _balanceTimer = null;
                _sessionEndTimer?.Dispose();
                _sessionEndTimer = null;
                _http?.Dispose();
                _http = null;
                Log("Terminated — timers disposed");
            }
        }

        // ── Balance sync (#123) ────────────────────────────────────────────────

        private void SafeSyncAllBalances(string trigger)
        {
            try { SyncAllBalances(trigger); }
            catch (Exception ex) { Log($"BALANCE_SYNC_FAILED trigger={trigger} err={ex.Message}"); }
        }

        private void SyncAllBalances(string trigger)
        {
            foreach (Account acct in Account.All)
            {
                int accountId;
                if (!ACCOUNT_TO_ID.TryGetValue(acct.Name, out accountId)) continue;

                double cash;
                try
                {
                    // CashValue is the canonical "what's in the account right now"
                    // figure NT exposes for futures sim/live accounts. It tracks
                    // realized P&L; intraday open positions move it through
                    // unrealized P&L roll-up at the firm level, which is what
                    // the prop firm dashboards show.
                    cash = acct.Get(AccountItem.CashValue, Currency.UsDollar);
                }
                catch (Exception ex)
                {
                    Log($"BALANCE_READ_FAILED account={acct.Name} err={ex.Message}");
                    continue;
                }

                // Drop NaN/Inf rather than POSTing nonsense.
                if (double.IsNaN(cash) || double.IsInfinity(cash))
                {
                    Log($"BALANCE_INVALID account={acct.Name} value={cash}");
                    continue;
                }

                string payload = JsonConvert.SerializeObject(new Dictionary<string, object>
                {
                    ["current_balance"] = Math.Round(cash, 2),
                });

                Log($"BALANCE_SYNC account={acct.Name} id={accountId} value={cash:F2} trigger={trigger}");
                AppendBalanceCsv(acct.Name, cash, trigger);

                long startMs = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
                int idCopy = accountId;
                string nameCopy = acct.Name;
                Task.Run(async () =>
                    await PatchBalanceAsync(idCopy, nameCopy, payload, startMs).ConfigureAwait(false));
            }
        }

        private async Task PatchBalanceAsync(int accountId, string accountName, string json, long startMs)
        {
            string path = $"/api/prop-farm/accounts/{accountId}/balance";

            if (await SendAsync(HttpMethod.Patch, API_PRIMARY + path, json, accountName, "balance", startMs).ConfigureAwait(false))
                return;

            // Primary failed — try the Tailscale IP directly.
            await SendAsync(HttpMethod.Patch, API_FALLBACK + path, json, accountName, "balance(fallback)", startMs).ConfigureAwait(false);
        }

        // ── Session log (#124) ─────────────────────────────────────────────────

        private void SafeMaybeFireSessionEnd()
        {
            try { MaybeFireSessionEnd(); }
            catch (Exception ex) { Log($"SESSION_END_CHECK_FAILED err={ex.Message}"); }
        }

        private void MaybeFireSessionEnd()
        {
            DateTime nowEt = TimeZoneInfo.ConvertTimeFromUtc(DateTime.UtcNow, _etZone);
            // Skip weekends — no session, nothing to log.
            if (nowEt.DayOfWeek == DayOfWeek.Saturday || nowEt.DayOfWeek == DayOfWeek.Sunday) return;
            if (nowEt.TimeOfDay < SESSION_END_ET) return;
            if (_lastSessionLogDateEt.Date == nowEt.Date) return;  // already fired today

            _lastSessionLogDateEt = nowEt.Date;
            Log($"SESSION_END_TRIGGER nowEt={nowEt:yyyy-MM-dd HH:mm} firing session-log + final balance sync");

            // One last balance refresh so the dashboard shows the close-of-day
            // figure, then the per-account session log.
            SafeSyncAllBalances("session_end");
            FireSessionLogs(nowEt.Date);
        }

        private void FireSessionLogs(DateTime sessionDateEt)
        {
            string sessionDate = sessionDateEt.ToString("yyyy-MM-dd");

            foreach (Account acct in Account.All)
            {
                int accountId;
                if (!ACCOUNT_TO_ID.TryGetValue(acct.Name, out accountId)) continue;

                List<Dictionary<string, object>> tradeRows;
                double sessionPnl;
                int sessionTrades;
                try
                {
                    BuildTradeRows(acct, sessionDateEt, out tradeRows, out sessionPnl, out sessionTrades);
                }
                catch (Exception ex)
                {
                    Log($"SESSION_LOG_BUILD_FAILED account={acct.Name} err={ex.Message}");
                    continue;
                }

                string firm;
                ACCOUNT_TO_FIRM.TryGetValue(acct.Name, out firm);

                string payload = JsonConvert.SerializeObject(new Dictionary<string, object>
                {
                    ["session_date"]   = sessionDate,
                    ["account"]        = acct.Name,
                    ["firm"]           = firm ?? "unknown",
                    ["trades"]         = tradeRows,
                    ["session_pnl"]    = Math.Round(sessionPnl, 2),
                    ["session_trades"] = sessionTrades,
                });

                Log($"SESSION_LOG_POST account={acct.Name} session_date={sessionDate} trades={sessionTrades} pnl={sessionPnl:F2}");

                long startMs = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
                string nameCopy = acct.Name;
                Task.Run(async () =>
                    await PostSessionLogAsync(payload, nameCopy, startMs).ConfigureAwait(false));
            }
        }

        private void BuildTradeRows(
            Account acct,
            DateTime sessionDateEt,
            out List<Dictionary<string, object>> rows,
            out double sessionPnl,
            out int sessionTrades)
        {
            rows = new List<Dictionary<string, object>>();
            sessionPnl = 0.0;
            sessionTrades = 0;

            // Account.SystemPerformance.RealTimeTrades is the canonical "what
            // happened today on this account" collection. AllTrades on
            // Account.SystemPerformance.AllTrades blends in historic backtest
            // trades for the chart that loaded, which we do not want here.
            // We still defensively filter by entry-time-in-ET-on-sessionDate so
            // a wonky data state can't smuggle yesterday's fills into today's
            // log.
            var trades = acct.SystemPerformance != null
                ? acct.SystemPerformance.RealTimeTrades
                : null;
            if (trades == null) return;

            foreach (Trade t in trades)
            {
                if (t == null) continue;
                DateTime entryEt = TimeZoneInfo.ConvertTimeFromUtc(
                    DateTime.SpecifyKind(t.Entry.Time, DateTimeKind.Utc), _etZone);
                if (entryEt.Date != sessionDateEt) continue;

                string side = t.Entry.MarketPosition == MarketPosition.Long ? "Long" : "Short";
                double pnl = t.ProfitCurrency;

                rows.Add(new Dictionary<string, object>
                {
                    ["instrument"]  = t.Instrument != null ? t.Instrument.FullName : "unknown",
                    ["entry_time"]  = DateTime.SpecifyKind(t.Entry.Time, DateTimeKind.Utc).ToString("o"),
                    ["exit_time"]   = t.Exit != null
                        ? DateTime.SpecifyKind(t.Exit.Time, DateTimeKind.Utc).ToString("o")
                        : null,
                    ["side"]        = side,
                    ["quantity"]    = t.Quantity,
                    ["entry_price"] = t.Entry.Price,
                    ["exit_price"]  = t.Exit != null ? (object)t.Exit.Price : null,
                    ["pnl"]         = Math.Round(pnl, 2),
                });

                sessionPnl += pnl;
                sessionTrades += 1;
            }
        }

        private async Task PostSessionLogAsync(string json, string accountName, long startMs)
        {
            string path = "/api/live/nt-session-log";

            if (await SendAsync(HttpMethod.Post, API_PRIMARY + path, json, accountName, "session_log", startMs).ConfigureAwait(false))
                return;

            await SendAsync(HttpMethod.Post, API_FALLBACK + path, json, accountName, "session_log(fallback)", startMs).ConfigureAwait(false);
        }

        // ── HTTP plumbing ──────────────────────────────────────────────────────

        private async Task<bool> SendAsync(HttpMethod method, string url, string json, string accountName, string label, long startMs)
        {
            try
            {
                var content = new StringContent(json, Encoding.UTF8, "application/json");
                using (var req = new HttpRequestMessage(method, url) { Content = content })
                using (var response = await _http.SendAsync(req).ConfigureAwait(false))
                {
                    long ms = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() - startMs;
                    int status = (int)response.StatusCode;
                    if (status >= 200 && status < 300)
                    {
                        Log($"{label.ToUpperInvariant()}_POSTED account={accountName} status={status} latency={ms}ms url={url}");
                        return true;
                    }
                    string body = string.Empty;
                    try { body = await response.Content.ReadAsStringAsync().ConfigureAwait(false); } catch { }
                    Log($"{label.ToUpperInvariant()}_HTTP_ERR account={accountName} status={status} latency={ms}ms url={url} body={Truncate(body, 200)}");
                    return false;
                }
            }
            catch (Exception ex)
            {
                long ms = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() - startMs;
                Log($"{label.ToUpperInvariant()}_NET_ERR account={accountName} latency={ms}ms url={url} err={ex.Message}");
                return false;
            }
        }

        // ── Helpers ───────────────────────────────────────────────────────────

        private void AppendBalanceCsv(string account, double balance, string trigger)
        {
            string dir  = Path.Combine(Globals.UserDataDir, "outputs");
            string file = Path.Combine(dir, $"RalphBalances-{DateTime.UtcNow:yyyyMMdd}.csv");
            string ts   = DateTime.UtcNow.ToString("o");
            string line = $"{ts},{account},{balance.ToString("F2", CultureInfo.InvariantCulture)},{trigger}{Environment.NewLine}";
            lock (_csvLock)
            {
                File.AppendAllText(file, line, Encoding.UTF8);
            }
        }

        private void EnsureOutputDir()
        {
            string dir = Path.Combine(Globals.UserDataDir, "outputs");
            if (!Directory.Exists(dir)) Directory.CreateDirectory(dir);
        }

        // Windows ships ET as "Eastern Standard Time"; that ID covers DST too.
        // Fall back to UTC if the zone isn't found (extremely unlikely on a
        // Windows NT VPS, but keeps the AddOn from crashing).
        private TimeZoneInfo ResolveEasternZone()
        {
            try { return TimeZoneInfo.FindSystemTimeZoneById("Eastern Standard Time"); }
            catch (Exception ex)
            {
                Log($"ET_ZONE_FALLBACK err={ex.Message} — using UTC; session-end will misfire");
                return TimeZoneInfo.Utc;
            }
        }

        private static string Truncate(string s, int max)
        {
            if (string.IsNullOrEmpty(s)) return s;
            return s.Length <= max ? s : s.Substring(0, max);
        }

        private static void Log(string msg) =>
            NinjaTrader.Code.Output.Process($"[RalphAccountSync] {msg}", PrintTo.OutputTab1);
    }
}
